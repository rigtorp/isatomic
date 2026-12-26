#!/usr/bin/env python3
"""Parse isatomic cloud probe logs (JSON output) and generate reports."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

TEST_ORDER = [
    "128",
    "128u",
    "128s",
    "128p",
    "256",
    "256u",
    "256s",
    "256p",
    "512",
    "512s",
    "512p",
]

_MODE_START_RE = re.compile(r"^=== MODE_START mode=(?P<mode>\S+) ===$")
_MODE_END_RE = re.compile(
    r"^=== MODE_END mode=(?P<mode>\S+) exit_code=(?P<exit_code>-?\d+) ===$"
)


def parse_lscpu_block(lines: list[str]) -> dict[str, Any]:
    """Extract key fields from lscpu output."""
    info: dict[str, Any] = {}
    for line in lines:
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()
        if k == "model name":
            info["model_name"] = v
        elif k == "vendor id":
            info["vendor_id"] = v
        elif k == "cpu(s)":
            info["cpus"] = v
        elif k == "thread(s) per core":
            info["threads_per_core"] = v
        elif k == "core(s) per socket":
            info["cores_per_socket"] = v
        elif k == "socket(s)":
            info["sockets"] = v
    return info


def parse_isatomic_json(text: str) -> dict[str, Any]:
    """Parse JSON emitted by `isatomic -j` into normalized run data."""
    payload = json.loads(text)
    tests_by_name: dict[str, dict[str, Any]] = {}
    for entry in payload.get("tests", []):
        name = entry["name"]
        tests_by_name[name] = entry
    return {
        "cpu_info": payload.get("cpu", {}),
        "run_meta": {
            "cpus": payload.get("cpus"),
            "pairs": payload.get("pairs"),
            "mode": payload.get("mode"),
            "iters": payload.get("iters"),
        },
        "tests": tests_by_name,
    }


def parse_probe_log(log_text: str) -> dict[str, Any]:
    """Parse a full remote_probe.sh log containing metadata and JSON runs."""
    meta: dict[str, Any] = {}
    runs: list[dict[str, Any]] = []

    in_meta = False
    in_lscpu = False
    lscpu_lines: list[str] = []

    current_mode: str | None = None
    run_lines: list[str] = []

    for line in log_text.splitlines():
        if line == "=== META_START ===":
            in_meta = True
            in_lscpu = False
            continue
        if line == "=== META_END ===":
            meta["lscpu"] = parse_lscpu_block(lscpu_lines)
            in_meta = False
            in_lscpu = False
            continue
        if in_meta:
            if line == "--- LSCPU ---":
                in_lscpu = True
                continue
            if in_lscpu:
                lscpu_lines.append(line)
            elif line.startswith("KERNEL="):
                meta["kernel"] = line.split("=", 1)[1]
            elif line.startswith("OS="):
                meta["os"] = line.split("=", 1)[1]
            continue

        m_mode_start = _MODE_START_RE.match(line)
        if m_mode_start:
            current_mode = m_mode_start.group("mode")
            run_lines = []
            continue

        m_mode_end = _MODE_END_RE.match(line)
        if m_mode_end and current_mode is not None:
            parsed = parse_isatomic_json("\n".join(run_lines))
            runs.append(
                {
                    "mode": current_mode,
                    "exit_code": int(m_mode_end.group("exit_code")),
                    **parsed,
                }
            )
            current_mode = None
            run_lines = []
            continue

        if current_mode is not None:
            run_lines.append(line)

    return {"meta": meta, "runs": runs}


def _short_cell(test_entry: dict[str, Any] | None) -> str:
    if not test_entry:
        return "-"
    res = test_entry.get("result", "-")
    if res == "ATOMIC":
        return "ATOMIC"
    if res == "SKIP":
        return "SKIP"
    if res == "TORN":
        pct: float | None = None
        worst_rate = test_entry.get("worst_rate")
        if worst_rate is not None:
            pct = worst_rate * 100.0
        else:
            torn = test_entry.get("torn")
            samples = test_entry.get("samples")
            if torn is not None and samples:
                pct = (torn / samples) * 100.0
        if pct is not None:
            if pct > 0.0 and pct < 0.05:
                return "TORN (<0.1%)"
            return f"TORN ({pct:.1f}%)"
        return "TORN"
    return res


def generate_reports(results: list[dict[str, Any]], out_dir: Path) -> None:
    """Write results.json, results.csv, and report.md into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. JSON
    json_path = out_dir / "results.json"
    json_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    # 2. CSV
    csv_path = out_dir / "results.csv"
    fieldnames = [
        "target",
        "provider",
        "instance_type",
        "vendor",
        "microarchitecture",
        "status",
        "cpu_brand",
        "mode",
        "cpus",
        "pairs",
        "test",
        "result",
        "torn",
        "samples",
        "pairs_torn",
        "pairs_total",
        "worst_pair",
        "worst_rate",
        "example_masks",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for item in results:
            t = item["target"]
            base = {
                "target": t["name"],
                "provider": t.get("provider", ""),
                "instance_type": t.get("instance_type") or t.get("machine_type", ""),
                "vendor": t.get("vendor", ""),
                "microarchitecture": t.get("microarchitecture", ""),
                "status": item.get("status", ""),
            }
            runs = item.get("parsed", {}).get("runs", [])
            if not runs:
                writer.writerow(base)
                continue
            for run in runs:
                cpu_brand = run.get("cpu_info", {}).get("brand", "")
                rm = run.get("run_meta", {})
                for test_name in TEST_ORDER:
                    te = run.get("tests", {}).get(test_name)
                    if not te:
                        continue
                    wp = te.get("worst_pair")
                    row = dict(base)
                    row.update(
                        {
                            "cpu_brand": cpu_brand,
                            "mode": run.get("mode", ""),
                            "cpus": rm.get("cpus", ""),
                            "pairs": rm.get("pairs", ""),
                            "test": test_name,
                            "result": te.get("result", ""),
                            "torn": te.get("torn", ""),
                            "samples": te.get("samples", ""),
                            "pairs_torn": te.get("pairs_torn", ""),
                            "pairs_total": te.get("pairs_total", ""),
                            "worst_pair": f"{wp[0]},{wp[1]}" if wp else "",
                            "worst_rate": te.get("worst_rate", ""),
                            "example_masks": ";".join(te.get("example_masks", [])),
                        }
                    )
                    writer.writerow(row)

    # 3. Markdown
    md_lines: list[str] = [
        "# `isatomic` Cloud CPU Matrix Report",
        "",
        "## Summary Matrix",
        "",
        "| Target | Provider | Instance | Detected CPU | Mode | Pairs | "
        + " | ".join(TEST_ORDER)
        + " |",
        "| --- | --- | --- | --- | --- | --- | "
        + " | ".join(["---"] * len(TEST_ORDER))
        + " |",
    ]

    failures: list[dict[str, Any]] = []
    for item in results:
        t = item["target"]
        inst = t.get("instance_type") or t.get("machine_type", "")
        if item.get("status") != "ok":
            failures.append(item)
            continue
        runs = item.get("parsed", {}).get("runs", [])
        for run in runs:
            brand = run.get("cpu_info", {}).get("brand") or t.get(
                "microarchitecture", ""
            )
            pairs = run.get("run_meta", {}).get("pairs", "")
            cells = [
                _short_cell(run.get("tests", {}).get(tn)) for tn in TEST_ORDER
            ]
            md_lines.append(
                f"| {t['name']} | {t.get('provider', '')} | `{inst}` | {brand} | "
                f"{run.get('mode', '')} | {pairs} | " + " | ".join(cells) + " |"
            )

    if failures:
        md_lines.extend(["", "## Failed / Skipped Targets", ""])
        for item in failures:
            t = item["target"]
            err = item.get("error", "unknown error")
            md_lines.append(f"- **{t['name']}** (`{item.get('status')}`): {err}")

    md_path = out_dir / "report.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")


def rebuild_reports_from_dir(results_dir: Path) -> None:
    """Re-parse logs in results_dir/logs and regenerate reports."""
    meta_file = results_dir / "results.json"
    if not meta_file.exists():
        raise FileNotFoundError(f"Missing {meta_file}")
    results = json.loads(meta_file.read_text(encoding="utf-8"))
    logs_dir = results_dir / "logs"
    for item in results:
        name = item["target"]["name"]
        log_path = logs_dir / f"{name}.log"
        if log_path.exists() and item.get("status") == "ok":
            item["parsed"] = parse_probe_log(log_path.read_text(encoding="utf-8"))
    generate_reports(results, results_dir)
