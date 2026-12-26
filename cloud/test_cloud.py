#!/usr/bin/env python3
"""Unit tests for cloud/report.py and cloud/run_matrix.py."""

from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

CLOUD_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CLOUD_DIR))

import report  # noqa: E402
import run_matrix  # noqa: E402

SAMPLE_JSON_LOG = """\
=== META_START ===
KERNEL=Linux 6.8.0-45-generic x86_64
OS=Ubuntu 24.04.1 LTS
--- LSCPU ---
Architecture:        x86_64
CPU(s):              4
Thread(s) per core:  2
Core(s) per socket:  2
Socket(s):           1
Vendor ID:           AuthenticAMD
Model name:          AMD EPYC 9R14 96-Core Processor
=== META_END ===
=== MODE_START mode=rw ===
{
  "cpu": {"brand": "AMD EPYC 9R14 96-Core Processor", "vendor": "AuthenticAMD", "family": 25, "model": 17, "stepping": 1},
  "cpus": 4,
  "pairs": 4,
  "mode": "rw",
  "iters": 10000,
  "tests": [
    {"name": "128", "description": "16B aligned", "result": "ATOMIC", "torn": 0, "samples": 40000, "pairs_torn": 0, "pairs_total": 4},
    {"name": "128u", "description": "16B unaligned (crosses 32B)", "result": "TORN", "torn": 12460, "samples": 40000, "pairs_torn": 4, "pairs_total": 4, "worst_pair": [0, 2], "worst_rate": 0.623000, "example_masks": ["0x0fff", "0xf000"]},
    {"name": "128p", "description": "16B page split (crosses 4KiB)", "result": "TORN", "torn": 2, "samples": 40000, "pairs_torn": 1, "pairs_total": 4, "worst_pair": [0, 1], "worst_rate": 0.000200, "example_masks": ["0x00ff"]},
    {"name": "512", "description": "64B aligned", "result": "SKIP", "requires": "AVX-512F + AVX-512BW"}
  ]
}
=== MODE_END mode=rw exit_code=1 ===
"""


class CloudToolingTests(unittest.TestCase):
    def test_parse_probe_log(self) -> None:
        parsed = report.parse_probe_log(SAMPLE_JSON_LOG)
        self.assertEqual(parsed["meta"]["os"], "Ubuntu 24.04.1 LTS")
        self.assertEqual(parsed["meta"]["lscpu"]["vendor_id"], "AuthenticAMD")
        self.assertEqual(len(parsed["runs"]), 1)

        run = parsed["runs"][0]
        self.assertEqual(run["mode"], "rw")
        self.assertEqual(run["exit_code"], 1)
        self.assertEqual(run["cpu_info"]["family"], 25)
        self.assertEqual(run["run_meta"]["pairs"], 4)
        self.assertEqual(run["tests"]["128"]["result"], "ATOMIC")
        self.assertEqual(run["tests"]["128u"]["result"], "TORN")
        self.assertEqual(run["tests"]["128u"]["torn"], 12460)
        self.assertEqual(run["tests"]["128u"]["samples"], 40000)
        self.assertEqual(run["tests"]["128u"]["worst_pair"], [0, 2])
        self.assertAlmostEqual(run["tests"]["128u"]["worst_rate"], 0.623)
        self.assertEqual(run["tests"]["128u"]["example_masks"], ["0x0fff", "0xf000"])
        self.assertEqual(run["tests"]["512"]["result"], "SKIP")

    def test_generate_reports(self) -> None:
        parsed = report.parse_probe_log(SAMPLE_JSON_LOG)
        results = [
            {
                "target": {
                    "name": "aws-amd-genoa-c7a",
                    "provider": "aws",
                    "instance_type": "c7a.xlarge",
                    "vendor": "AMD",
                    "microarchitecture": "Zen 4 (EPYC 9R14 Genoa)",
                },
                "status": "ok",
                "parsed": parsed,
            },
            {
                "target": {
                    "name": "gcp-intel-graniterapids-c4",
                    "provider": "gcp",
                    "machine_type": "c4-standard-4",
                    "vendor": "Intel",
                    "microarchitecture": "Granite Rapids",
                },
                "status": "error",
                "error": "Quota exceeded",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            report.generate_reports(results, out)
            self.assertTrue((out / "results.json").exists())
            self.assertTrue((out / "results.csv").exists())
            self.assertTrue((out / "report.md").exists())

            md = (out / "report.md").read_text(encoding="utf-8")
            self.assertIn("aws-amd-genoa-c7a", md)
            self.assertIn("TORN (62.3%)", md)
            self.assertIn("TORN (<0.1%)", md)
            self.assertIn("Quota exceeded", md)

            with (out / "results.csv").open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertGreater(len(rows), 1)
            row_128u = next(r for r in rows if r["test"] == "128u")
            self.assertEqual(row_128u["worst_pair"], "0,2")

    def test_filter_targets(self) -> None:
        cfg = json.loads(
            (CLOUD_DIR / "targets.json").read_text(encoding="utf-8")
        )
        targets = cfg["targets"]
        aws_only = run_matrix.filter_targets(targets, "aws", None)
        self.assertTrue(all(t["provider"] == "aws" for t in aws_only))
        genoa = run_matrix.filter_targets(targets, "all", "genoa")
        self.assertEqual(len(genoa), 2)


if __name__ == "__main__":
    unittest.main()
