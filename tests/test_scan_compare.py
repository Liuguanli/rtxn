"""Unit tests for ``bench.scan_compare`` programmatic baselines and aggregation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from bench.realbench_agents import storm_manager
from bench.realbench_data import claim_plane
from bench.scan_compare import (
    StepRecord,
    _assistant_flagged_changed,
    _external_available,
    run_programmatic_baselines,
    summarize_records,
)


class ScanCompareTests(unittest.TestCase):
    def test_programmatic_baselines_and_summary(self) -> None:
        records = run_programmatic_baselines(reps=1, pg_url=None)
        step_rows, summary_rows = summarize_records(records)
        by_id = {r["method_id"]: r for r in summary_rows}

        for core in ("git", "mq", "coagent", "occ", "ctr", "rtxn-sqlite"):
            self.assertIn(core, by_id)

        missed_ids = ["git", "mq", "coagent"]
        if _external_available(storm_manager):
            self.assertIn("storm", by_id)
            missed_ids.append("storm")
        if _external_available(claim_plane):
            self.assertIn("claim", by_id)
            missed_ids.append("claim")

        for missed in missed_ids:
            self.assertEqual(by_id[missed]["caught_runs"], 0, missed)
            self.assertEqual(by_id[missed]["total_5step_credits"], 0.0)

        self.assertEqual(by_id["occ"]["caught_runs"], 1)
        self.assertEqual(by_id["occ"]["caught_step4_runs"], 0)
        self.assertEqual(by_id["ctr"]["caught_runs"], 1)
        self.assertEqual(by_id["ctr"]["caught_step4_runs"], 0)
        self.assertEqual(by_id["rtxn-sqlite"]["caught_runs"], 1)
        self.assertEqual(by_id["rtxn-sqlite"]["caught_step4_runs"], 1)
        self.assertEqual(by_id["rtxn-sqlite"]["pre_change_false_alarms"], 0)
        self.assertEqual(len(step_rows), len(by_id) * 5)

    def test_multi_rep_skewed_median_and_false_alarms(self) -> None:
        # Skewed values across 3 reps: 10, 20, 100 -> median must be 20 (not mean 43.3 or min 10)
        per_rep_ms = {1: 1000.0, 2: 2000.0, 3: 10000.0}
        per_rep_cr = {1: 1.0, 2: 3.0, 3: 20.0}
        synthetic = [
            StepRecord(
                method_id="scan-gpt-6.2-sol",
                method_label="GPT-6.2 Sol (scan)",
                family="llm_scan",
                rep=rep,
                step=step,
                check_ms=per_rep_ms[rep],
                cum_ms=per_rep_ms[rep] * step,
                tokens=40000 * rep,
                credits=per_rep_cr[rep],
                premium_req=1.0,
                detected_here=1 if step == 4 else 0,
                flagged_changed=1 if (step == 4 or (rep == 2 and step == 2)) else 0,
            )
            for rep in (1, 2, 3)
            for step in range(1, 6)
        ]
        step_rows, summary_rows = summarize_records(synthetic)
        self.assertEqual(len(summary_rows), 1)
        row = summary_rows[0]
        self.assertAlmostEqual(row["total_5step_s"], 10.0)
        self.assertAlmostEqual(row["total_5step_credits"], 15.0)
        self.assertEqual(row["caught_step4_runs"], 3)
        self.assertEqual(row["pre_change_false_alarms"], 1)
        self.assertEqual(row["pre_change_checks"], 9)

        step3 = [s for s in step_rows if s["step"] == 3][0]
        self.assertAlmostEqual(step3["cum_ms_median"], 6000.0)
        self.assertAlmostEqual(step3["cum_credits_median"], 9.0)

    def test_assistant_flagged_changed_parser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "events.jsonl")
            # Negated mention in body followed by final STATUS: CLEAN + truncated trailing line
            lines = [
                json.dumps({"type": "user.message", "data": {"content": "STATUS: CHANGED?"}}),
                json.dumps(
                    {
                        "type": "assistant.message",
                        "data": {
                            "content": "We do not report STATUS: CHANGED here.\nSTATUS: CLEAN"
                        },
                    }
                ),
                "{truncated-json-line",
            ]
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            self.assertEqual(_assistant_flagged_changed(path), 0)

            lines_changed = [
                json.dumps(
                    {
                        "type": "assistant.message",
                        "data": {"content": "Checked CSV.\n**STATUS: CHANGED (210 -> 130)**"},
                    }
                )
            ]
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines_changed) + "\n")
            self.assertEqual(_assistant_flagged_changed(path), 1)


if __name__ == "__main__":
    unittest.main()
