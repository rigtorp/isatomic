#!/usr/bin/env python3
"""Unit tests for results/update.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

RESULTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(RESULTS_DIR))

import update  # noqa: E402


def _make_payload(
    *,
    brand: str = "Intel(R) Xeon(R) Platinum 8488C",
    vendor: str = "GenuineIntel",
    family: int = 6,
    model: int = 143,
    stepping: int = 8,
    t128s_result: str = "ATOMIC",
    t128s_rate: float = 0.0,
) -> dict:
    t128s: dict = {
        "name": "128s",
        "description": "16B cacheline split (crosses 64B)",
        "result": t128s_result,
        "torn": 10 if t128s_result == "TORN" else 0,
        "samples": 4000000,
        "pairs_torn": 1 if t128s_result == "TORN" else 0,
        "pairs_total": 4,
    }
    if t128s_result == "TORN":
        t128s["worst_pair"] = [0, 1]
        t128s["worst_rate"] = t128s_rate
    return {
        "cpu": {
            "brand": brand,
            "vendor": vendor,
            "family": family,
            "model": model,
            "stepping": stepping,
        },
        "cpus": 4,
        "pairs": 4,
        "mode": "rw",
        "iters": 1000000,
        "tests": [
            {
                "name": "128",
                "description": "16B aligned",
                "result": "ATOMIC",
                "torn": 0,
                "samples": 4000000,
                "pairs_torn": 0,
                "pairs_total": 4,
            },
            t128s,
        ],
    }


class ResultsUpdateTests(unittest.TestCase):
    def test_canonical_filename(self) -> None:
        self.assertEqual(
            update.canonical_filename(
                {
                    "vendor": "GenuineIntel",
                    "brand": "Intel(R) Xeon(R) Platinum 8124M CPU @ 3.00GHz",
                    "family": 6,
                    "model": 85,
                    "stepping": 4,
                }
            ),
            "intel-f6-m85-s4-xeon-platinum-8124m.json",
        )
        self.assertEqual(
            update.canonical_filename(
                {
                    "vendor": "AuthenticAMD",
                    "brand": "AMD Ryzen 9 3900X 12-Core Processor",
                    "family": 23,
                    "model": 113,
                    "stepping": 0,
                }
            ),
            "amd-f23-m113-s0-ryzen-9-3900x.json",
        )

    def test_deduplicate_and_merge_torn_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "results"
            readme = Path(tmp) / "README.md"
            readme.write_text(
                "# Test\n\n<!-- RESULTS_TABLE_START -->\n<!-- RESULTS_TABLE_END -->\n",
                encoding="utf-8",
            )

            p1 = update.ingest_payload(
                _make_payload(t128s_result="ATOMIC"),
                results_dir=rdir,
                source="aws:c7i.xlarge",
            )
            p2 = update.ingest_payload(
                _make_payload(t128s_result="TORN", t128s_rate=0.0002),
                results_dir=rdir,
                source="aws:r7i.xlarge",
            )
            self.assertEqual(p1, p2)
            saved = json.loads(p1.read_text(encoding="utf-8"))
            self.assertEqual(
                saved["sources"], ["aws:c7i.xlarge", "aws:r7i.xlarge"]
            )
            t128s = next(t for t in saved["tests"] if t["name"] == "128s")
            self.assertEqual(t128s["result"], "TORN")

            # Generate and verify --check passes
            self.assertEqual(
                update.main(["--results-dir", str(rdir), "--readme", str(readme)]), 0
            )
            self.assertIn("TORN (<0.1%)", readme.read_text(encoding="utf-8"))
            self.assertEqual(
                update.main(
                    ["--results-dir", str(rdir), "--readme", str(readme), "--check"]
                ),
                0,
            )

            # Mutating README.md table must fail --check
            readme.write_text(
                "# Test\n\n<!-- RESULTS_TABLE_START -->\nstale\n<!-- RESULTS_TABLE_END -->\n",
                encoding="utf-8",
            )
            self.assertEqual(
                update.main(
                    ["--results-dir", str(rdir), "--readme", str(readme), "--check"]
                ),
                1,
            )

    def test_misnamed_file_fails_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "results"
            rdir.mkdir()
            (rdir / "wrong-name.json").write_text(
                json.dumps(_make_payload()) + "\n", encoding="utf-8"
            )
            records, errors = update.load_all_results(rdir)
            self.assertEqual(records, [])
            self.assertTrue(any("filename should be" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
