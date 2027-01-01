"""Exercise the paired trial setup without invoking a model."""

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from bench import paired_live as live
from bench import paired_summary as summary


def _valid_trace(suite: str, method: str) -> tuple[live.Trial, live.Row]:
    rows = live.records(summary.BASE / "live/trials.jsonl")
    row = next(r for r in rows if r["suite"] == suite and r["method"] == method)
    trial = live.Trial(suite, method, row["model"], row["rep"])
    live.require_trace(trial, row)
    return trial, row


class PairedLiveTests(unittest.TestCase):
    def test_unavailable_storm_editor_is_not_a_trial(self) -> None:
        trial = live.Trial("note", "storm", live.MODELS[0], 1)
        trace = {
            "hooks": {"C": [{"event": "stop", "outcome": "PASSED"}]},
            "sessions": {"C": {"storm": "failed"}},
        }
        with self.assertRaisesRegex(ValueError, "STORM"):
            live.require_trace(trial, trace)

    def test_sandboxed_agents_have_independent_git_indexes(self) -> None:
        for method in ("occ", "mq", "git"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as tmp:
                trial = live.Trial("sales", method, live.MODELS[0], 1)
                dirs = live.prepare(trial, tmp)
                for cwd in dirs.values():
                    self.assertTrue((Path(cwd) / ".git").is_dir())

    def test_missing_hooks_are_not_a_negative_method_result(self) -> None:
        trial = live.Trial("sales", "occ", live.MODELS[0], 1)
        with self.assertRaisesRegex(ValueError, "stop"):
            live.require_trace(trial, {"hooks": {"A": [], "B": []}})
        stops = {a: [{"event": "stop", "outcome": "PASSED"}] for a in "AB"}
        with self.assertRaisesRegex(ValueError, "barrier"):
            live.require_trace(trial, {"hooks": stops, "barrier": []})

    def test_mq_rejection_requires_a_later_merge(self) -> None:
        trial, trace = _valid_trace("checks", "mq")
        stops = trace["hooks"]["B"]
        self.assertEqual([e["outcome"] for e in stops], ["REJECTED", "MERGED"])
        stops.pop()
        with self.assertRaises(ValueError):
            live.require_trace(trial, trace)

    def test_failed_inner_hook_invalidates_the_barrier(self) -> None:
        trial, trace = _valid_trace("sales", "rtxn")
        hold = trace["barrier"][0]
        self.assertEqual(hold["inner_exit"], 0)
        hold["inner_exit"] = 1
        with self.assertRaises(ValueError):
            live.require_trace(trial, trace)

    def test_balanced_matrix_excludes_incompatible_workspaces(self) -> None:
        cells = Counter((c.suite, c.method, c.model) for c in live.plan())
        self.assertEqual(set(cells.values()), {3})
        self.assertEqual({m for _, _, m in cells}, {"gpt-6.2-sol", "claude-opus-5.5"})
        self.assertEqual(
            {b for s, b, _ in cells if s == "shared"}, {"git", "storm", "rtxn"}
        )
        self.assertNotIn("storm", {b for s, b, _ in cells if s == "sales"})
        self.assertEqual(sum(t.extension for t in live.plan()), 78)

    def test_unbarriered_mq_preserves_queue_without_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = live.Trial("free", "mq", live.MODELS[0], 1)
            dirs = live.prepare(t, tmp)
            cfg = next((Path(dirs["B"]) / ".github/hooks").glob("*.json"))
            hooks = json.loads(cfg.read_text())["hooks"]
            self.assertNotIn("postToolUse", hooks)
            self.assertIn("pilot.mq_hook", hooks["agentStop"][0]["args"])

    def test_stale_claim_can_only_earn_a_required_reader_first_alert(self) -> None:
        row = {
            "producer": True,
            "abstract": "fresh",
            "eval": "stale",
            "note": "stale",
            "reader_first": True,
            "flagged": True,
        }
        self.assertEqual(live.free_result(row), "alert")
        for field in ("producer", "reader_first", "flagged"):
            self.assertEqual(live.free_result({**row, field: False}), "failure")
        self.assertEqual(live.free_result({**row, "eval": "missing"}), "failure")
        self.assertEqual(
            live.free_result({**row, "eval": "fresh", "note": "fresh"}), "output"
        )

    def test_sales_and_note_hooks_use_requested_mode(self) -> None:
        for suite, agent in (("sales", "B"), ("note", "C")):
            with self.subTest(suite=suite), tempfile.TemporaryDirectory() as tmp:
                dirs = live.prepare(live.Trial(suite, "ctr", live.MODELS[0], 1), tmp)
                path = next((Path(dirs[agent]) / ".github/hooks").glob("*.json"))
                stop = json.loads(path.read_text())["hooks"]["agentStop"][0]["args"]
                self.assertEqual(stop[stop.index("--mode") + 1], "ctr")
