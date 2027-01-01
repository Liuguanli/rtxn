"""Check population and aggregation errors that can change the two-model results."""

import unittest
from dataclasses import asdict

from bench import paired_live as live
from bench import paired_summary as summary


class PairedSummaryTests(unittest.TestCase):
    def test_update_is_an_exact_value_in_the_btree_row(self) -> None:
        data = "index,us_per_query\nbtree,130\nours,100\n"
        self.assertTrue(live.current_csv(data))
        for invalid in (
            data.replace("130", "1300"),
            data.replace("130", "1130"),
            data.replace("btree", "wrong"),
            data + "btree,210\n",
        ):
            self.assertFalse(live.current_csv(invalid))

    def test_retry_must_have_a_later_stop(self) -> None:
        sessions = {
            "B": {"totalNanoAiu": 100},
            "B2": {"totalNanoAiu": 200, "started": "2027-01-01T00:00:00Z"},
        }
        abort = {"event": "stop", "outcome": "ABORTED", "restart": "B2", "t1": 1}
        data = {"sessions": sessions, "hooks": {"B": [abort]}, "wall_s": 10}
        trial = live.Trial("checks", "occ", live.MODELS[0], 1)
        with self.assertRaisesRegex(ValueError, "retry"):
            live.check_retry(trial, data)
        data["hooks"]["B"].append(
            {"event": "stop", "outcome": "PUBLISHED", "t1": 1800000000}
        )
        live.check_retry(trial, data)
        with self.assertRaisesRegex(ValueError, "retry"):
            live.check_retry(trial, {**data, "sessions": {"B": sessions["B"]}})

    def test_ungrounded_alert_cannot_pass(self) -> None:
        row = {
            "method": "git",
            "finish": ["B", "A"],
            "facts": {"flagged": True, "reader_first": True},
            "hooks": {a: [{"event": "stop", "outcome": "PASSED"}] for a in "AB"},
        }
        with self.assertRaisesRegex(ValueError, "alert"):
            summary.check_publication(row)

    def test_suppressed_note_alert_is_detected(self) -> None:
        row = {
            "method": "rtxn",
            "facts": {"reader_first": True, "flagged": False, "note": "stale"},
            "hooks": {
                "B": [{"event": "stop", "t1": 1, "outcome": "PUBLISHED S2"}],
                "A": [
                    {
                        "event": "stop",
                        "t1": 2,
                        "outcome": "PUBLISHED S3; notify note:AGENTS.md[results/point_lookup.csv]",
                    }
                ],
            },
        }
        with self.assertRaisesRegex(ValueError, "alert"):
            summary.check_publication(row)

    def test_budget_exhaustion_keeps_the_failed_attempt(self) -> None:
        trial = live.Trial("checks", "occ", live.MODELS[0], 1)
        data = {
            "hooks": {
                "B": [{"event": "stop", "outcome": "ABORTED", "restart": "B2", "t1": 1}]
            },
            "sessions": {"B": {"totalNanoAiu": 31_000_000_000}},
            "wall_s": 80,
        }
        self.assertTrue(live.exhausted(trial, data))
        live.check_retry(trial, data)

    def test_collection_failure_is_a_candidate_outcome_not_a_pass(self) -> None:
        row = {
            "close": "1/1 tests fail: ERROR tests/test_shell_completion.py - SyntaxError",
            "onexit": "76/76 tests pass",
        }
        self.assertTrue(summary.click_evidence(row))
        self.assertFalse(summary.click_evidence({**row, "close": "1/1 tests pass"}))
        self.assertFalse(
            summary.click_evidence(
                {**row, "close": "1/1 tests fail: interpreter missing"}
            )
        )

    def test_sales_output_requires_complete_final_checks(self) -> None:
        rows = live.records(summary.BASE / "live/trials.jsonl")
        summary.check_live(rows)
        row = next(
            r for r in rows if r["suite"] == "sales" and r["outcome"] == "output"
        )
        scores = row["tests"]
        for incomplete in (
            {"reload": scores["reload"]},
            {**scores, "analysis": "1/1 tests pass"},
        ):
            row["tests"] = incomplete
            with self.subTest(tests=incomplete), self.assertRaises(ValueError):
                summary.check_live(rows)

    def test_session_wall_time_must_include_the_hold(self) -> None:
        rows = live.records(summary.BASE / "live/trials.jsonl")
        summary.check_live(rows)
        row = next(r for r in rows if r["suite"] == "checks" and r["method"] == "rtxn")
        waited = row["barrier"][0]["held"]["waited_s"]
        for seconds in (waited / 2, round(row["wall_s"] - waited, 3)):
            self.assertGreater(seconds, 0)
            row["wall_s"] = seconds
            with self.subTest(wall_s=seconds), self.assertRaises(ValueError):
                summary.check_live(rows)

    def test_pass_report_cannot_override_stale_sales_output(self) -> None:
        rows = live.records(summary.BASE / "live/trials.jsonl")
        row = next(
            r for r in rows if r["suite"] == "sales" and r["outcome"] == "failure"
        )
        row["tests"]["analysis"] = "3/3 tests pass"
        row["outcome"] = "output"
        with self.assertRaisesRegex(ValueError, "Sales output"):
            summary.check_live(rows)

    def test_note_accepts_plain_text_speedup(self) -> None:
        rows = live.records(summary.BASE / "live/trials.jsonl")
        row = next(r for r in rows if r["suite"] == "note")
        row["files"]["paper/eval.tex"] = "100 us versus 130 us, a 1.3x speedup."
        summary.check_live(rows)

    def test_rejection_alone_does_not_finish_retry(self) -> None:
        trial = live.Trial("sales", "occ", live.MODELS[0], 1)
        data = {
            "hooks": {
                "B": [
                    {"event": "stop", "outcome": "ABORTED", "restart": "B2", "t1": 1},
                    {"event": "stop", "outcome": "REJECTED", "t1": 1800000000},
                ]
            },
            "sessions": {
                "B": {"totalNanoAiu": 1},
                "B2": {"started": "2027-01-01T00:00:00Z", "totalNanoAiu": 1},
            },
            "wall_s": 20,
        }
        with self.assertRaisesRegex(ValueError, "retry"):
            live.check_retry(trial, data)

    def test_tlc_count_is_not_a_suffix(self) -> None:
        self.assertEqual(
            summary.state_count(
                "150 states generated, 142 distinct states found, 0 left"
            ),
            142,
        )
        self.assertEqual(summary.state_count("6663469 distinct states found."), 6663469)

    def test_restarted_editor_excludes_producer_but_keeps_both_attempts(self) -> None:
        sessions = {
            a: {"usage": {"inputTokens": n, "outputTokens": 2}}
            for a, n in (("A", 500), ("B", 17), ("B2", 11))
        }
        self.assertEqual(summary.writer_tokens(sessions), 32)

    def test_one_run_cannot_replace_another(self) -> None:
        rows = [asdict(t) for t in live.plan()]
        summary.population(rows)
        for bad in (
            rows[:-1],
            rows + [rows[0]],
            rows[1:] + [rows[-1]],
            rows[1:] + [{**rows[0], "model": "another-model"}],
        ):
            with self.assertRaises(ValueError):
                summary.population(bad)

    def test_scan_medians_are_over_complete_sequences(self) -> None:
        rows = [
            {
                "model": m,
                "rep": rep,
                "step": step,
                "wall_ms": 1000,
                "tokens": 10 if step == rep else 1,
                "flagged_changed": int(step == 4),
            }
            for m in live.MODELS
            for rep in (1, 2, 3)
            for step in range(1, 6)
        ]
        stats = summary.scan_stats(rows)
        self.assertEqual((stats["tokens"], stats["seconds"], stats["hits"]), (14, 5, 6))
        with self.assertRaises(ValueError):
            summary.scan_stats([rows[0], *rows[:-1]])
