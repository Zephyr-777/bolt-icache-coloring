#!/usr/bin/env python3
"""Offline regressions: synthetic perf reports and rows, no workload processes."""

import csv
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import plot_figures as plots
    from . import run_bench as bench
else:
    import plot_figures as plots
    import run_bench as bench


def perf_report():
    lines = ["# perf stat"]
    for event in bench.DEFAULT_EVENTS:
        if "load-misses" in event:  # legacy perf spelling
            event = event[:-2]
        lines.append(f"42,,{event},5678,100.00,,")
    return "\n".join(lines)


def completed(stdout=b"answer", stderr=b"", status=0):
    return subprocess.CompletedProcess([], status, stdout, stderr)


class PerfTests(unittest.TestCase):
    def test_all_events_and_zero_misses(self):
        report = perf_report().replace("42,,L1-icache", "0,,L1-icache")
        counters, pct = bench.parse_perf_csv(report)
        self.assertEqual(set(counters), set(bench.DEFAULT_EVENTS))
        self.assertEqual(counters["L1-icache-load-misses:u"], 0)
        self.assertEqual(pct, 100.0)

    def test_no_missing_duplicate_or_invalid_counters(self):
        valid = perf_report()
        for report in [
            "", valid.split("42,,idq.mite")[0], valid + "\n" + valid,
            valid.replace("42,,cycles", "<not counted>,,cycles"),
            valid.replace("42,,idq.mite", "<not supported>,,idq.mite"),
            valid.replace("42,,cycles", "0,,cycles"),
            valid.replace("42,,cycles", "nan,,cycles"),
            valid.replace("42,,idq.mite", "-1,,idq.mite"),
            valid.replace("5678,100.00", "0,100.00", 1),
            valid.replace("5678,100.00,,", "5678", 1),
            *(valid.replace("100.00", pct, 1) for pct in ("", "?", "nan", "99.99", "100.01")),
        ]:
            with self.subTest(report=report), self.assertRaises(RuntimeError):
                bench.parse_perf_csv(report)

    def test_workload_stderr_is_not_a_perf_report(self):
        def fake(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertIn("--no-big-num", cmd)
            Path(cmd[cmd.index("-o") + 1]).write_text(perf_report())
            return completed(stderr=b"1,,cycles:u,80,100.00,,")

        with patch.object(bench.subprocess, "run", side_effect=fake):
            _, _, pmu, pct = bench.run_once(["fake"], 8, bench.DEFAULT_EVENTS, True)
        self.assertEqual((pmu["cycles:u"], pct), (42, 100))
        with patch.object(bench.subprocess, "run", return_value=completed(stderr=perf_report().encode())):
            with self.assertRaisesRegex(RuntimeError, "event report"):
                bench.run_once(["fake"], 8, bench.DEFAULT_EVENTS, True)


class HarnessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.config = self.path / "configs.json"
        self.config.write_text(json.dumps({"bolt-default": ["a"], "color-hybrid": ["b"]}))

    def invoke(self, *args):
        argv = ["run_bench.py", "--name", "test", "--configs", str(self.config),
                "--out-dir", str(self.path), "--cpu", "3", "--no-perf", *args]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
            bench.main()

    def test_zero_warmup_full_digest_no_perf(self):
        with patch.object(bench.subprocess, "run", return_value=completed()) as run:
            self.invoke("--blocks", "2", "--warmup", "0")
        self.assertEqual(run.call_count, 4)
        self.assertEqual(run.call_args.args[0][:3], ["taskset", "-c", "3"])
        digest = hashlib.sha256(b"answer").hexdigest()
        with (self.path / "test_rounds.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([row["sha256"] for row in rows], [digest] * 4)
        self.assertTrue(all(row["pmu_min_active_pct"] == "" for row in rows))
        summary = json.loads((self.path / "test_summary.json").read_text())
        self.assertEqual(summary["ref_sha256"], digest)
        self.assertIsNone(summary["pmu_min_active_pct"])
        self.assertNotIn("cycles_ci95_pct", summary["configs"]["color-hybrid"])
        self.assertEqual(summary["bootstrap"]["resamples"], 10_000)
        self.assertEqual(summary["configs"]["bolt-default"]["wall_ci95_pct"], [0, 0])

    def test_mismatch_in_warmup_or_timed_run(self):
        for warmup in ("0", "1"):
            with self.subTest(warmup=warmup), patch.object(
                bench.subprocess, "run", side_effect=[completed(), completed(b"different")]
            ), self.assertRaises(RuntimeError):
                self.invoke("--warmup", warmup)
        self.assertFalse((self.path / "test_summary.json").exists())

    def test_check_file_must_be_fresh_and_recreated(self):
        output = self.path / "result"
        output.write_bytes(b"stale")
        with patch.object(bench.subprocess, "run", return_value=completed()) as run:
            with self.assertRaisesRegex(RuntimeError, "fresh"):
                bench.run_once(["fake"], 3, [], False, str(output))
            run.assert_not_called()
        self.assertEqual(output.read_bytes(), b"stale")
        fresh = self.path / "new-result"

        def create(*args, **kwargs):
            fresh.write_bytes(b"verified")
            return completed(b"")

        with patch.object(bench.subprocess, "run", side_effect=create):
            _, digest, _, _ = bench.run_once(["fake"], 3, [], False, str(fresh))
        self.assertEqual(digest, hashlib.sha256(b"verified").hexdigest())
        self.assertFalse(fresh.exists())
        with patch.object(bench.subprocess, "run", return_value=completed()):
            with self.assertRaisesRegex(RuntimeError, "Missing"):
                bench.run_once(["fake"], 3, [], False, str(fresh))

    def test_failed_or_empty_commands_stop(self):
        for result in [completed(status=1), completed(b"")]:
            with self.subTest(result=result), patch.object(
                bench.subprocess, "run", return_value=result
            ), self.assertRaises(RuntimeError):
                bench.run_once(["fake"], 3, [], False)


class StatisticsTests(unittest.TestCase):
    def test_paired_draws_retain_scale_under_drift(self):
        base = [10, 50, 200, 5000]
        self.assertEqual(bench.bootstrap_speedup_ci(base, [x / 2 for x in base]), (50, 50))
        self.assertIsNone(bench.bootstrap_speedup_ci([2], [1]))
        for invalid in ([], [1], [0, 2], [1, float("nan")]):
            with self.assertRaises(ValueError):
                bench.bootstrap_speedup_ci([1, 2], invalid)

    def test_block_alignment_and_noninferiority_boundary(self):
        rows = [
            {"config": "opt", "block": 1, "wall_ms": 1010},
            {"config": "bolt-default", "block": 0, "wall_ms": 100},
            {"config": "opt", "block": 0, "wall_ms": 101},
            {"config": "bolt-default", "block": 1, "wall_ms": 1000},
        ]
        names = ["opt", "bolt-default"]
        summary = bench.summarize_rows(rows, names, 2, [], 42)
        self.assertEqual(summary["noninferiority_margin_pct"], 1.0)
        opt = summary["configs"]["opt"]
        self.assertEqual(opt["wall_ci95_pct"], (-1, -1))
        self.assertFalse(opt["wall_noninferior"])
        self.assertTrue(summary["configs"]["bolt-default"]["wall_noninferior"])
        for bad in [rows[:-1], [*rows, rows[0]]]:
            with self.assertRaises(ValueError):
                bench.summarize_rows(bad, names, 2, [], 42)

    def test_single_block_and_dsb_delivery_share(self):
        # CSV imports keep all fields as strings.
        row = {e: "10" for e in bench.DEFAULT_EVENTS}
        row.update(config="bolt-default", block="0", wall_ms="1", pmu_min_active_pct="100.0")
        row["idq.dsb_uops:u"] = "30"
        row["iTLB-load-misses:u"] = "0"
        summary = bench.summarize_rows([row], ["bolt-default"], 1, bench.DEFAULT_EVENTS, 42)
        self.assertEqual(summary["pmu_min_active_pct"], 100.0)
        entry = summary["configs"]["bolt-default"]
        self.assertEqual(entry["dsb_share_pct"], 75)
        self.assertNotIn("dsb_hit_pct", entry)
        self.assertNotIn("iTLB-load-misses:u_change_pct", entry)
        self.assertIsNone(entry["cycles_ci95_pct"])
        self.assertIsNone(entry["cycles_noninferior"])
        row["pmu_min_active_pct"] = "99.99"
        with self.assertRaisesRegex(ValueError, "activity"):
            bench.summarize_rows([row], ["bolt-default"], 1, bench.DEFAULT_EVENTS, 42)


class PlotTests(unittest.TestCase):
    def render(self, cfg):
        data = {"lua": {"configs": {"color-hybrid": cfg}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.svg"
            result = []
            for plot in (plots.plot_fig1_overview, plots.plot_fig2_pmu, plots.plot_fig3_ablation):
                plot(data, path)
                root = ET.parse(path).getroot()
                result.append(" ".join(root.itertext()))
            return result

    def test_no_wall_time_substitution_or_stale_plot(self):
        main, pmu, ablation = self.render({"wall_reduction_vs_base_pct": 42, "wall_ci95_pct": [40, 44]})
        self.assertIn("cycles: N/A", main)
        self.assertIn("wall: +42.00%", main)
        for text in (pmu, ablation):
            self.assertIn("N/A", text)
            self.assertNotIn("42", text)

    def test_partial_pmu_and_real_zero_are_distinct(self):
        main, pmu, ablation = self.render({
            "cycles_reduction_vs_base_pct": 0, "cycles_ci95_pct": [-1, 1],
            "idq.mite_uops:u_change_pct": -20, "iTLB-load-misses:u_change_pct": 0,
        })
        self.assertIn("wall: N/A", main)
        self.assertIn("cycles: +0.00%", main)
        self.assertIn("MITE uops", pmu)
        self.assertNotIn("DSB Miss", pmu)
        self.assertIn("-20%", pmu)
        self.assertIn("+0%", pmu)
        self.assertEqual(ablation.count("+0.0%"), 1)
        self.assertGreaterEqual(ablation.count("N/A"), 3)


if __name__ == "__main__":
    unittest.main()
