#!/usr/bin/env python3
"""Manage deduplicated CPU results in results/*.json and generate RESULTS.md."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

RESULTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = RESULTS_DIR.parent
README_MD = REPO_ROOT / "README.md"
START_MARKER = "<!-- RESULTS_TABLE_START -->"
END_MARKER = "<!-- RESULTS_TABLE_END -->"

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

VALID_RESULTS = {"ATOMIC", "TORN", "SKIP"}
_VENDOR_SHORT = {
    "AuthenticAMD": "amd",
    "GenuineIntel": "intel",
}


def slugify(text: str) -> str:
    s = text.lower()
    s = re.sub(r"\(r\)|\(tm\)|\(c\)", "", s)
    s = re.sub(r"@\s*[0-9.]+\s*[gm]hz", "", s)
    s = re.sub(r"\b\d+-core\b", "", s)
    s = re.sub(r"\b(cpu|processor)\b", "", s)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "unknown"


def canonical_filename(cpu: dict[str, Any]) -> str:
    vendor = str(cpu["vendor"])
    vendor_short = _VENDOR_SHORT.get(vendor, slugify(vendor))
    brand = str(cpu.get("brand") or vendor)
    brand_slug = slugify(brand)
    if brand_slug.startswith(vendor_short + "-"):
        brand_slug = brand_slug[len(vendor_short) + 1 :]
    return (
        f"{vendor_short}-f{int(cpu['family'])}-m{int(cpu['model'])}"
        f"-s{int(cpu['stepping'])}-{brand_slug}.json"
    )


def validate_record(data: dict[str, Any], path: Path | None = None) -> list[str]:
    errors: list[str] = []
    prefix = f"{path.name}: " if path else ""
    cpu = data.get("cpu")
    if not isinstance(cpu, dict):
        return [f"{prefix}missing or invalid 'cpu' object"]
    for field in ("brand", "vendor", "family", "model", "stepping"):
        if field not in cpu:
            errors.append(f"{prefix}missing cpu.{field}")
    if data.get("mode") not in ("rw", "rmw"):
        errors.append(f"{prefix}invalid mode: {data.get('mode')!r}")
    tests = data.get("tests")
    if not isinstance(tests, list) or not tests:
        errors.append(f"{prefix}missing or empty 'tests' list")
    else:
        seen: set[str] = set()
        for entry in tests:
            if not isinstance(entry, dict):
                errors.append(f"{prefix}non-object test entry")
                continue
            name = entry.get("name")
            res = entry.get("result")
            if name not in TEST_ORDER:
                errors.append(f"{prefix}unknown test name: {name!r}")
            elif name in seen:
                errors.append(f"{prefix}duplicate test name: {name!r}")
            else:
                seen.add(name)
            if res not in VALID_RESULTS:
                errors.append(f"{prefix}invalid result for {name!r}: {res!r}")
    if not errors and path is not None:
        expected = canonical_filename(cpu)
        if path.name != expected:
            errors.append(
                f"{path.name}: filename should be '{expected}' for this CPUID"
            )
    return errors


def _merge_test(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    r_old, r_new = old.get("result"), new.get("result")
    # TORN always beats ATOMIC and SKIP
    if r_old == "TORN" and r_new != "TORN":
        return old
    if r_new == "TORN" and r_old != "TORN":
        return new
    if r_old == "TORN" and r_new == "TORN":
        old_key = (old.get("worst_rate", 0.0), old.get("samples", 0))
        new_key = (new.get("worst_rate", 0.0), new.get("samples", 0))
        return new if new_key > old_key else old
    # ATOMIC beats SKIP
    if r_old == "ATOMIC" and r_new == "SKIP":
        return old
    if r_new == "ATOMIC" and r_old == "SKIP":
        return new
    if r_old == "ATOMIC" and r_new == "ATOMIC":
        return new if new.get("samples", 0) > old.get("samples", 0) else old
    return new


def normalize_record(
    payload: dict[str, Any], source: str | None = None
) -> dict[str, Any]:
    sources: list[str] = []
    if isinstance(payload.get("sources"), list):
        sources.extend(str(s) for s in payload["sources"] if s)
    if source:
        sources.append(source)
    sources = sorted(set(sources))

    tests_by_name = {t["name"]: t for t in payload.get("tests", [])}
    ordered_tests = [
        tests_by_name[name] for name in TEST_ORDER if name in tests_by_name
    ]

    out: dict[str, Any] = {
        "cpu": {
            "brand": payload["cpu"]["brand"],
            "vendor": payload["cpu"]["vendor"],
            "family": int(payload["cpu"]["family"]),
            "model": int(payload["cpu"]["model"]),
            "stepping": int(payload["cpu"]["stepping"]),
        },
        "cpus": int(payload.get("cpus", 0)),
        "pairs": int(payload.get("pairs", 0)),
        "mode": payload.get("mode", "rw"),
        "iters": int(payload.get("iters", 0)),
    }
    if sources:
        out["sources"] = sources
    out["tests"] = ordered_tests
    return out


def merge_records(
    existing: dict[str, Any], incoming: dict[str, Any]
) -> dict[str, Any]:
    sources = sorted(
        set(existing.get("sources", [])) | set(incoming.get("sources", []))
    )
    old_tests = {t["name"]: t for t in existing.get("tests", [])}
    new_tests = {t["name"]: t for t in incoming.get("tests", [])}

    merged_tests: list[dict[str, Any]] = []
    for name in TEST_ORDER:
        if name in old_tests and name in new_tests:
            merged_tests.append(_merge_test(old_tests[name], new_tests[name]))
        elif name in new_tests:
            merged_tests.append(new_tests[name])
        elif name in old_tests:
            merged_tests.append(old_tests[name])

    merged = dict(existing)
    merged["cpus"] = max(existing.get("cpus", 0), incoming.get("cpus", 0))
    merged["pairs"] = max(existing.get("pairs", 0), incoming.get("pairs", 0))
    merged["iters"] = max(existing.get("iters", 0), incoming.get("iters", 0))
    if sources:
        merged["sources"] = sources
    merged["tests"] = merged_tests
    return merged


def ingest_payload(
    payload: dict[str, Any],
    results_dir: Path = RESULTS_DIR,
    source: str | None = None,
) -> Path:
    rec = normalize_record(payload, source=source)
    errs = validate_record(rec)
    if errs:
        raise ValueError("; ".join(errs))

    results_dir.mkdir(parents=True, exist_ok=True)
    dest = results_dir / canonical_filename(rec["cpu"])
    if dest.exists():
        existing = json.loads(dest.read_text(encoding="utf-8"))
        rec = merge_records(existing, rec)
    dest.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    return dest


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
        if test_entry.get("worst_rate") is not None:
            pct = float(test_entry["worst_rate"]) * 100.0
        elif test_entry.get("torn") is not None and test_entry.get("samples"):
            pct = (float(test_entry["torn"]) / float(test_entry["samples"])) * 100.0
        if pct is not None:
            if pct > 0.0 and pct < 0.05:
                return "TORN (<0.1%)"
            return f"TORN ({pct:.1f}%)"
        return "TORN"
    return str(res)


def load_all_results(
    results_dir: Path = RESULTS_DIR,
) -> tuple[list[tuple[Path, dict[str, Any]]], list[str]]:
    records: list[tuple[Path, dict[str, Any]]] = []
    errors: list[str] = []
    seen_keys: dict[str, str] = {}

    for path in sorted(results_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"{path.name}: invalid JSON ({exc})")
            continue
        errs = validate_record(data, path=path)
        if errs:
            errors.extend(errs)
            continue
        canon = canonical_filename(data["cpu"])
        if canon in seen_keys:
            errors.append(
                f"{path.name}: duplicate CPU entry (same key as {seen_keys[canon]})"
            )
            continue
        seen_keys[canon] = path.name
        records.append((path, data))

    records.sort(
        key=lambda item: (
            item[1]["cpu"]["vendor"],
            int(item[1]["cpu"]["family"]),
            int(item[1]["cpu"]["model"]),
            int(item[1]["cpu"]["stepping"]),
            item[1]["cpu"]["brand"],
        )
    )
    return records, errors


def render_table(records: list[tuple[Path, dict[str, Any]]]) -> str:
    lines = [
        "| CPU | CPUID (F/M/S) | Sources | " + " | ".join(TEST_ORDER) + " |",
        "| --- | --- | --- | " + " | ".join(["---"] * len(TEST_ORDER)) + " |",
    ]
    for path, data in records:
        cpu = data["cpu"]
        cpuid = f"{cpu['family']}/{cpu['model']}/{cpu['stepping']}"
        sources = ", ".join(f"`{s}`" for s in data.get("sources", [])) or "-"
        tests_by_name = {t["name"]: t for t in data.get("tests", [])}
        cells = [_short_cell(tests_by_name.get(tn)) for tn in TEST_ORDER]
        cpu_link = f"[{cpu['brand']}](results/{path.name})"
        lines.append(
            f"| {cpu_link} | `{cpuid}` | {sources} | " + " | ".join(cells) + " |"
        )
    return "\n".join(lines)


def splice_readme(readme_text: str, table: str) -> str:
    start_idx = readme_text.find(START_MARKER)
    end_idx = readme_text.find(END_MARKER)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        raise ValueError(
            f"Missing {START_MARKER} ... {END_MARKER} markers in README"
        )
    before = readme_text[: start_idx + len(START_MARKER)]
    after = readme_text[end_idx:]
    return f"{before}\n{table}\n{after}"


def import_cloud_dir(
    cloud_dir: Path, results_dir: Path = RESULTS_DIR
) -> list[Path]:
    meta_path = cloud_dir / "results.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"Missing {meta_path}")
    items = json.loads(meta_path.read_text(encoding="utf-8"))
    written: list[Path] = []
    for item in items:
        if item.get("status") != "ok":
            continue
        target = item.get("target", {})
        provider = target.get("provider", "")
        inst = target.get("instance_type") or target.get("machine_type", "")
        source = f"{provider}:{inst}" if provider and inst else target.get("name", "")
        runs = item.get("parsed", {}).get("runs", [])
        # Prefer rw runs for canonical comparison table
        rw_runs = [r for r in runs if r.get("mode") == "rw"] or runs
        for run in rw_runs:
            rm = run.get("run_meta", {})
            payload = {
                "cpu": run.get("cpu_info", {}),
                "cpus": rm.get("cpus", 0),
                "pairs": rm.get("pairs", 0),
                "mode": run.get("mode", "rw"),
                "iters": rm.get("iters", 0),
                "tests": list(run.get("tests", {}).values()),
            }
            written.append(ingest_payload(payload, results_dir=results_dir, source=source))
    return written


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ingest, deduplicate, and validate isatomic CPU results."
    )
    parser.add_argument(
        "--results-dir",
        type=Path,
        default=RESULTS_DIR,
        help="Directory containing per-CPU JSON files (default: results/)",
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=README_MD,
        help="Markdown file containing RESULTS_TABLE markers (default: README.md)",
    )
    parser.add_argument(
        "--ingest",
        nargs="?",
        const="-",
        help="Ingest JSON from FILE or stdin ('-') into results/",
    )
    parser.add_argument(
        "--source",
        help="Optional source tag when using --ingest (e.g. bare-metal, aws:c8a.xlarge)",
    )
    parser.add_argument(
        "--import-cloud",
        type=Path,
        help="Import all successful runs from a cloud/results/<run> directory",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate results/*.json and verify the table in README.md is up to date",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.ingest is not None:
        raw = (
            sys.stdin.read()
            if args.ingest == "-"
            else Path(args.ingest).read_text(encoding="utf-8")
        )
        payload = json.loads(raw)
        dest = ingest_payload(payload, results_dir=args.results_dir, source=args.source)
        print(f"Ingested {dest.name}")

    if args.import_cloud is not None:
        written = import_cloud_dir(args.import_cloud, results_dir=args.results_dir)
        print(f"Imported {len(written)} run(s) into {args.results_dir}")

    records, errors = load_all_results(args.results_dir)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if not args.readme.exists():
        print(f"ERROR: {args.readme} not found.", file=sys.stderr)
        return 1

    actual_readme = args.readme.read_text(encoding="utf-8")
    try:
        expected_readme = splice_readme(actual_readme, render_table(records))
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.check:
        if actual_readme != expected_readme:
            print(
                f"ERROR: results table in {args.readme} is out of date. "
                "Run `python3 results/update.py`.",
                file=sys.stderr,
            )
            return 1
        return 0

    args.readme.write_text(expected_readme, encoding="utf-8")
    print(f"Updated {args.readme} ({len(records)} unique CPUs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
