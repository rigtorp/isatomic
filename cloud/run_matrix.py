#!/usr/bin/env python3
"""Orchestrate running isatomic across AWS and GCP CPU types."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_TARGETS_FILE = SCRIPT_DIR / "targets.json"
DEFAULT_BINARY = (
    REPO_ROOT / "result" / "bin" / "isatomic"
    if (REPO_ROOT / "result" / "bin" / "isatomic").exists()
    else REPO_ROOT / "build" / "release" / "isatomic"
)
PROBE_SCRIPT = SCRIPT_DIR / "remote_probe.sh"

# Ensure sibling import works regardless of CWD
sys.path.insert(0, str(SCRIPT_DIR))
from report import generate_reports, parse_probe_log, rebuild_reports_from_dir  # noqa: E402


def run_cmd(
    cmd: list[str],
    *,
    check: bool = True,
    capture: bool = True,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        cmd,
        check=False,
        text=True,
        capture_output=capture,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        msg = f"Command failed (rc={res.returncode}): {' '.join(cmd)}"
        if detail:
            msg = f"{msg}: {detail}"
        raise RuntimeError(msg)
    return res


def get_caller_cidr() -> str:
    """Return caller public IPv4 as /32 CIDR, or 0.0.0.0/0 if lookup fails."""
    try:
        with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=5) as resp:
            ip = resp.read().decode("utf-8").strip()
            if ip and "." in ip:
                return f"{ip}/32"
    except Exception:
        pass
    return "0.0.0.0/0"


def generate_ssh_keypair(key_path: Path) -> str:
    """Generate an ephemeral ed25519 keypair and return the public key line."""
    run_cmd(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "isatomic-cloud-runner",
            "-f",
            str(key_path),
        ]
    )
    return key_path.with_suffix(".pub").read_text(encoding="utf-8").strip()


def ssh_base_opts(key_path: Path) -> list[str]:
    return [
        "-F",
        "/dev/null",
        "-i",
        str(key_path),
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "LogLevel=ERROR",
    ]


def wait_for_ssh(ip: str, user: str, key_path: Path, timeout_s: int = 180) -> None:
    deadline = time.monotonic() + timeout_s
    opts = ssh_base_opts(key_path)
    last_err = ""
    while time.monotonic() < deadline:
        res = run_cmd(
            ["ssh", *opts, f"{user}@{ip}", "true"],
            check=False,
            timeout=15,
        )
        if res.returncode == 0:
            return
        last_err = res.stderr.strip() or f"exit {res.returncode}"
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for SSH on {user}@{ip}: {last_err}")


def run_remote_probe(
    ip: str,
    user: str,
    key_path: Path,
    binary_path: Path,
    iters: int,
    modes: str,
) -> str:
    opts = ssh_base_opts(key_path)
    remote_dir = f"/tmp/isatomic-{uuid.uuid4().hex[:8]}"
    run_cmd(["ssh", *opts, f"{user}@{ip}", f"mkdir -p {remote_dir}"], timeout=30)
    run_cmd(
        [
            "scp",
            *opts,
            str(binary_path),
            str(PROBE_SCRIPT),
            f"{user}@{ip}:{remote_dir}/",
        ],
        timeout=60,
    )
    res = run_cmd(
        [
            "ssh",
            *opts,
            f"{user}@{ip}",
            f"chmod +x {remote_dir}/isatomic {remote_dir}/remote_probe.sh && "
            f"{remote_dir}/remote_probe.sh {remote_dir}/isatomic {iters} {modes}",
        ],
        check=False,
        timeout=1800,
    )
    if (
        res.returncode != 0
        and "=== MODE_END" not in res.stdout
        and "=== RUN_END" not in res.stdout
    ):
        raise RuntimeError(
            f"Remote probe failed (rc={res.returncode}): {res.stderr.strip()}"
        )
    return res.stdout


class AwsRegionManager:
    """Thread-safe per-region AWS keypair, security group, and AMI cache."""

    def __init__(self, run_id: str, pubkey: str, allow_cidr: str) -> None:
        self.run_id = run_id
        self.pubkey = pubkey
        self.allow_cidr = allow_cidr
        self._lock = threading.Lock()
        self._regions: dict[str, dict[str, str]] = {}
        self._errors: dict[str, str] = {}

    def ensure_region(self, region: str) -> dict[str, str]:
        with self._lock:
            if region in self._errors:
                raise RuntimeError(self._errors[region])
            if region in self._regions and "sg_id" in self._regions[region]:
                return self._regions[region]

            ctx = self._regions.setdefault(region, {})
            try:
                # 1. Resolve Ubuntu 24.04 amd64 AMI via SSM public parameter,
                #    falling back to ec2 describe-images if SSM is unavailable.
                ami_id = ""
                last_err = ""
                for ssm_path in (
                    "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id",
                    "/aws/service/canonical/ubuntu/server/22.04/stable/current/amd64/hvm/ebs-gp2/ami-id",
                ):
                    res = run_cmd(
                        [
                            "aws",
                            "ssm",
                            "get-parameter",
                            "--region",
                            region,
                            "--name",
                            ssm_path,
                            "--query",
                            "Parameter.Value",
                            "--output",
                            "text",
                        ],
                        check=False,
                        timeout=30,
                    )
                    if res.returncode == 0 and res.stdout.strip().startswith("ami-"):
                        ami_id = res.stdout.strip()
                        break
                    if res.stderr.strip():
                        last_err = res.stderr.strip()

                if not ami_id:
                    res = run_cmd(
                        [
                            "aws",
                            "ec2",
                            "describe-images",
                            "--region",
                            region,
                            "--owners",
                            "099720109477",
                            "--filters",
                            "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*",
                            "Name=state,Values=available",
                            "--query",
                            "sort_by(Images, &CreationDate)[-1].ImageId",
                            "--output",
                            "text",
                        ],
                        check=False,
                        timeout=30,
                    )
                    if res.returncode == 0 and res.stdout.strip().startswith("ami-"):
                        ami_id = res.stdout.strip()
                    elif res.stderr.strip():
                        last_err = res.stderr.strip()

                if not ami_id:
                    detail = f": {last_err}" if last_err else ""
                    raise RuntimeError(
                        f"Could not resolve Ubuntu AMI in AWS region {region}{detail}"
                    )
                ctx["ami_id"] = ami_id

                # 2. Import temporary keypair
                key_name = f"isatomic-{self.run_id}"
                run_cmd(
                    [
                        "aws",
                        "ec2",
                        "import-key-pair",
                        "--region",
                        region,
                        "--key-name",
                        key_name,
                        "--public-key-material",
                        f"fileb://{self._write_temp_pub()}",
                    ],
                    timeout=30,
                )
                ctx["key_name"] = key_name

                # 3. Create temporary security group in default VPC
                sg_name = f"isatomic-{self.run_id}"
                sg_res = run_cmd(
                    [
                        "aws",
                        "ec2",
                        "create-security-group",
                        "--region",
                        region,
                        "--group-name",
                        sg_name,
                        "--description",
                        f"Temporary SSH access for {self.run_id}",
                        "--query",
                        "GroupId",
                        "--output",
                        "text",
                    ],
                    timeout=30,
                )
                sg_id = sg_res.stdout.strip()
                ctx["sg_id"] = sg_id
                run_cmd(
                    [
                        "aws",
                        "ec2",
                        "authorize-security-group-ingress",
                        "--region",
                        region,
                        "--group-id",
                        sg_id,
                        "--protocol",
                        "tcp",
                        "--port",
                        "22",
                        "--cidr",
                        self.allow_cidr,
                    ],
                    timeout=30,
                )
                return ctx
            except Exception as exc:
                self._errors[region] = str(exc)
                raise

    def _write_temp_pub(self) -> Path:
        p = Path(tempfile.gettempdir()) / f"isatomic-{self.run_id}.pub"
        p.write_text(self.pubkey + "\n", encoding="utf-8")
        return p

    def cleanup_all(self) -> None:
        for region, ctx in self._regions.items():
            if "key_name" in ctx:
                run_cmd(
                    [
                        "aws",
                        "ec2",
                        "delete-key-pair",
                        "--region",
                        region,
                        "--key-name",
                        ctx["key_name"],
                    ],
                    check=False,
                    timeout=30,
                )
            if "sg_id" in ctx:
                # Retry SG deletion briefly while terminated instances release ENIs
                for _ in range(6):
                    res = run_cmd(
                        [
                            "aws",
                            "ec2",
                            "delete-security-group",
                            "--region",
                            region,
                            "--group-id",
                            ctx["sg_id"],
                        ],
                        check=False,
                        timeout=30,
                    )
                    if res.returncode == 0:
                        break
                    time.sleep(5)
        tmp_pub = Path(tempfile.gettempdir()) / f"isatomic-{self.run_id}.pub"
        tmp_pub.unlink(missing_ok=True)


def run_aws_target(
    target: dict[str, Any],
    defaults: dict[str, Any],
    aws_mgr: AwsRegionManager,
    key_path: Path,
    run_id: str,
    binary_path: Path,
    iters: int,
    modes: str,
    spot: bool,
    keep_instances: bool,
) -> str:
    region = target.get("region") or defaults.get("aws_region", "us-east-1")
    user = target.get("ssh_user") or defaults.get("ssh_user_aws", "ubuntu")
    use_spot = target.get("spot", spot)
    ctx = aws_mgr.ensure_region(region)

    cmd = [
        "aws",
        "ec2",
        "run-instances",
        "--region",
        region,
        "--image-id",
        ctx["ami_id"],
        "--instance-type",
        target["instance_type"],
        "--key-name",
        ctx["key_name"],
        "--security-group-ids",
        ctx["sg_id"],
        "--associate-public-ip-address",
        "--tag-specifications",
        f"ResourceType=instance,Tags=[{{Key=Name,Value=isatomic-{target['name']}}},"
        f"{{Key=isatomic-run,Value={run_id}}}]",
        "--query",
        "Instances[0].InstanceId",
        "--output",
        "text",
    ]
    if use_spot:
        cmd.extend(["--instance-market-options", '{"MarketType":"spot"}'])

    instance_id = ""
    try:
        res = run_cmd(cmd, timeout=60)
        instance_id = res.stdout.strip()
        run_cmd(
            [
                "aws",
                "ec2",
                "wait",
                "instance-running",
                "--region",
                region,
                "--instance-ids",
                instance_id,
            ],
            timeout=300,
        )
        ip_res = run_cmd(
            [
                "aws",
                "ec2",
                "describe-instances",
                "--region",
                region,
                "--instance-ids",
                instance_id,
                "--query",
                "Reservations[0].Instances[0].PublicIpAddress",
                "--output",
                "text",
            ],
            timeout=30,
        )
        ip = ip_res.stdout.strip()
        if not ip or ip == "None":
            raise RuntimeError(f"No public IP assigned to {instance_id}")
        wait_for_ssh(ip, user, key_path)
        return run_remote_probe(ip, user, key_path, binary_path, iters, modes)
    finally:
        if instance_id and not keep_instances:
            run_cmd(
                [
                    "aws",
                    "ec2",
                    "terminate-instances",
                    "--region",
                    region,
                    "--instance-ids",
                    instance_id,
                ],
                check=False,
                timeout=30,
            )


def run_gcp_target(
    target: dict[str, Any],
    defaults: dict[str, Any],
    key_path: Path,
    pubkey: str,
    run_id: str,
    binary_path: Path,
    iters: int,
    modes: str,
    spot: bool,
    keep_instances: bool,
) -> str:
    zone = target.get("zone") or defaults.get("gcp_zone", "us-central1-a")
    user = target.get("ssh_user") or defaults.get("ssh_user_gcp", "ubuntu")
    use_spot = target.get("spot", spot)
    vm_name = f"isatomic-{target['name']}-{run_id}"[:62].lower().replace("_", "-")

    cmd = [
        "gcloud",
        "compute",
        "instances",
        "create",
        vm_name,
        "--zone",
        zone,
        "--machine-type",
        target["machine_type"],
        "--image-family",
        "ubuntu-2404-lts-amd64",
        "--image-project",
        "ubuntu-os-cloud",
        "--metadata",
        f"ssh-keys={user}:{pubkey}",
        "--labels",
        f"isatomic-run={run_id}",
        "--quiet",
    ]
    if use_spot:
        cmd.extend(
            ["--provisioning-model=SPOT", "--instance-termination-action=DELETE"]
        )
    if target.get("min_cpu_platform"):
        cmd.extend(["--min-cpu-platform", target["min_cpu_platform"]])

    created = False
    try:
        run_cmd(cmd, timeout=180)
        created = True
        ip_res = run_cmd(
            [
                "gcloud",
                "compute",
                "instances",
                "describe",
                vm_name,
                "--zone",
                zone,
                "--format",
                "get(networkInterfaces[0].accessConfigs[0].natIP)",
            ],
            timeout=30,
        )
        ip = ip_res.stdout.strip()
        if not ip:
            raise RuntimeError(f"No external IP assigned to {vm_name}")
        wait_for_ssh(ip, user, key_path)
        return run_remote_probe(ip, user, key_path, binary_path, iters, modes)
    finally:
        if created and not keep_instances:
            run_cmd(
                [
                    "gcloud",
                    "compute",
                    "instances",
                    "delete",
                    vm_name,
                    "--zone",
                    zone,
                    "--quiet",
                ],
                check=False,
                timeout=120,
            )


def filter_targets(
    targets: list[dict[str, Any]], provider: str, filt: str | None
) -> list[dict[str, Any]]:
    selected = [
        t for t in targets if provider == "all" or t.get("provider") == provider
    ]
    if filt:
        needles = [x.strip().lower() for x in filt.split(",") if x.strip()]
        selected = [
            t
            for t in selected
            if any(
                n in t["name"].lower()
                or n in t.get("microarchitecture", "").lower()
                or n in (t.get("instance_type") or t.get("machine_type", "")).lower()
                for n in needles
            )
        ]
    return selected


def check_prerequisites(
    targets: list[dict[str, Any]], binary_path: Path
) -> None:
    if not binary_path.exists():
        raise FileNotFoundError(
            f"isatomic binary not found at {binary_path}. "
            "Build it first or pass --binary."
        )
    needed_bins = ["ssh", "scp", "ssh-keygen"]
    providers = {t.get("provider") for t in targets}
    if "aws" in providers:
        needed_bins.append("aws")
    if "gcp" in providers:
        needed_bins.append("gcloud")
    missing = [b for b in needed_bins if shutil.which(b) is None]
    if missing:
        raise RuntimeError(
            f"Missing required CLI tools in PATH: {', '.join(missing)}"
        )
    if "aws" in providers:
        res = run_cmd(["aws", "sts", "get-caller-identity"], check=False, timeout=20)
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
            raise RuntimeError(
                f"AWS CLI is not authenticated ({err}). "
                "Run `aws login`, `aws sso login`, or `aws configure` first."
            )
    if "gcp" in providers:
        auth = run_cmd(
            [
                "gcloud",
                "auth",
                "list",
                "--filter=status:ACTIVE",
                "--format=value(account)",
            ],
            check=False,
            timeout=20,
        )
        if auth.returncode != 0 or not auth.stdout.strip():
            raise RuntimeError(
                "GCP CLI is not authenticated. Run `gcloud auth login` first."
            )
        proj = run_cmd(
            ["gcloud", "config", "get-value", "project"],
            check=False,
            timeout=20,
        )
        project = proj.stdout.strip()
        if proj.returncode != 0 or not project or project == "(unset)":
            raise RuntimeError(
                "No GCP project configured. Run `gcloud config set project <PROJECT_ID>` first."
            )


def run_local(
    binary_path: Path,
    iters: int,
    modes: str,
    out_dir: Path,
) -> int:
    if not binary_path.exists():
        raise FileNotFoundError(f"isatomic binary not found at {binary_path}")
    logs_dir = out_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    res = run_cmd(
        [str(PROBE_SCRIPT), str(binary_path), str(iters), modes],
        check=False,
        timeout=600,
    )
    log_path = logs_dir / "localhost.log"
    log_path.write_text(res.stdout + res.stderr, encoding="utf-8")
    parsed = parse_probe_log(res.stdout)
    results = [
        {
            "target": {
                "name": "localhost",
                "provider": "local",
                "instance_type": "local",
                "vendor": parsed.get("meta", {}).get("lscpu", {}).get("vendor_id", ""),
                "microarchitecture": parsed.get("meta", {})
                .get("lscpu", {})
                .get("model_name", ""),
            },
            "status": "ok" if parsed.get("runs") else "error",
            "parsed": parsed,
        }
    ]
    generate_reports(results, out_dir)
    print(f"Local run complete. Report written to {out_dir / 'report.md'}")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run isatomic across multiple CPU types on AWS and GCP."
    )
    parser.add_argument(
        "--targets",
        type=Path,
        default=DEFAULT_TARGETS_FILE,
        help="Path to targets JSON config (default: cloud/targets.json)",
    )
    parser.add_argument(
        "--provider",
        choices=["all", "aws", "gcp"],
        default="all",
        help="Filter targets by cloud provider",
    )
    parser.add_argument(
        "--filter",
        dest="filt",
        help="Comma-separated substring filter on target name/arch/instance type",
    )
    parser.add_argument(
        "--binary",
        type=Path,
        default=DEFAULT_BINARY,
        help="Path to x86_64 isatomic binary (default: build/release/isatomic)",
    )
    parser.add_argument(
        "--iters",
        type=int,
        default=1000000,
        help="Iterations per isatomic thread (default: 1000000)",
    )
    parser.add_argument(
        "--modes",
        default="rw",
        help="Comma-separated isatomic modes (default: rw)",
    )
    parser.add_argument(
        "--no-spot",
        action="store_true",
        help="Use on-demand instances instead of spot/preemptible",
    )
    parser.add_argument(
        "--aws-region",
        help="Override AWS region from targets.json (e.g. eu-north-1, us-east-2)",
    )
    parser.add_argument(
        "--gcp-zone",
        help="Override GCP zone from targets.json (e.g. europe-north1-a)",
    )
    parser.add_argument(
        "--parallel",
        type=int,
        default=4,
        help="Max concurrent cloud instances (default: 4)",
    )
    parser.add_argument(
        "--keep-instances",
        action="store_true",
        help="Do not terminate/delete instances on completion (for debugging)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Output directory (default: cloud/results/<timestamp>)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print execution plan without provisioning cloud resources",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Run the probe and report pipeline on localhost instead of cloud",
    )
    parser.add_argument(
        "--report-only",
        type=Path,
        help="Regenerate reports from an existing results directory",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.report_only:
        rebuild_reports_from_dir(args.report_only)
        print(f"Reports regenerated in {args.report_only}")
        return 0

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir = args.output_dir or (SCRIPT_DIR / "results" / ts)

    if args.local:
        return run_local(
            args.binary,
            args.iters,
            args.modes,
            out_dir,
        )

    config = json.loads(args.targets.read_text(encoding="utf-8"))
    defaults = dict(config.get("defaults", {}))
    if args.aws_region:
        defaults["aws_region"] = args.aws_region
    if args.gcp_zone:
        defaults["gcp_zone"] = args.gcp_zone
    targets = filter_targets(config.get("targets", []), args.provider, args.filt)
    if not targets:
        print("No targets matched the given filters.", file=sys.stderr)
        return 2

    if args.dry_run:
        print(f"Dry run: {len(targets)} target(s), binary={args.binary}")
        print(
            f"Options: iters={args.iters}, modes={args.modes}, "
            f"spot={not args.no_spot}, "
            f"parallel={args.parallel}, output_dir={out_dir}"
        )
        for t in targets:
            inst = t.get("instance_type") or t.get("machine_type")
            print(
                f"  - {t['name']} [{t['provider']}] {inst} "
                f"({t.get('vendor', '')} {t.get('microarchitecture', '')})"
            )
        return 0

    try:
        check_prerequisites(targets, args.binary)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    run_id = f"{ts.lower()}-{uuid.uuid4().hex[:6]}"
    logs_dir = out_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    spot = not args.no_spot

    with tempfile.TemporaryDirectory(prefix="isatomic-cloud-") as tmpdir:
        key_path = Path(tmpdir) / "id_ed25519"
        pubkey = generate_ssh_keypair(key_path)
        allow_cidr = get_caller_cidr()
        aws_mgr = AwsRegionManager(run_id, pubkey, allow_cidr)

        def execute_target(t: dict[str, Any]) -> dict[str, Any]:
            name = t["name"]
            print(f"[{name}] Starting...", flush=True)
            try:
                if t["provider"] == "aws":
                    raw = run_aws_target(
                        t,
                        defaults,
                        aws_mgr,
                        key_path,
                        run_id,
                        args.binary,
                        args.iters,
                        args.modes,
                        spot,
                        args.keep_instances,
                    )
                elif t["provider"] == "gcp":
                    raw = run_gcp_target(
                        t,
                        defaults,
                        key_path,
                        pubkey,
                        run_id,
                        args.binary,
                        args.iters,
                        args.modes,
                        spot,
                        args.keep_instances,
                    )
                else:
                    raise ValueError(f"Unsupported provider: {t['provider']}")

                (logs_dir / f"{name}.log").write_text(raw, encoding="utf-8")
                parsed = parse_probe_log(raw)
                print(f"[{name}] Done ({len(parsed.get('runs', []))} runs)", flush=True)
                return {"target": t, "status": "ok", "parsed": parsed}
            except Exception as exc:
                print(f"[{name}] Failed: {exc}", file=sys.stderr, flush=True)
                return {"target": t, "status": "error", "error": str(exc)}

        results: list[dict[str, Any]] = []
        try:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max(1, args.parallel)
            ) as pool:
                futures = [pool.submit(execute_target, t) for t in targets]
                for fut in concurrent.futures.as_completed(futures):
                    results.append(fut.result())
        finally:
            if not args.keep_instances:
                aws_mgr.cleanup_all()

    # Preserve target order from config
    order = {t["name"]: idx for idx, t in enumerate(targets)}
    results.sort(key=lambda r: order.get(r["target"]["name"], 9999))

    generate_reports(results, out_dir)
    print(f"Matrix complete. Report written to {out_dir / 'report.md'}")
    ok_count = sum(1 for r in results if r["status"] == "ok")
    return 0 if ok_count > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
