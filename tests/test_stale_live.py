import json
import tempfile
import unittest
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from bench import paired_live as live
from bench import stale, stale_live
from tests.test_asyn_live import receipt
from tests.test_stale import example


class LiveTests(unittest.TestCase):
    def test_pilot_uses_structure_not_observed_outcomes(self) -> None:
        ordered = [example(change) for change in stale.CHANGES]
        cases = [
            stale.Case(name, c.change, "fixture", "", "", "")
            for name in sorted(stale.CALLERS)
            for c in ordered
        ]
        selected = stale_live.select(cases)
        self.assertEqual({c.name for c in selected}, set(stale.CALLERS))
        self.assertEqual(
            Counter(c.change for c in selected), dict.fromkeys(stale.CHANGES, 4)
        )
        plan = list(stale_live.plan(selected))
        self.assertEqual(len(plan), 96)
        self.assertEqual(len(set(plan)), len(plan))
        for i in range(0, len(plan), 4):
            group = plan[i : i + 4]
            self.assertEqual({t.method for t in group}, set(stale.GATES))
            self.assertEqual(len({(t.suite, t.model) for t in group}), 1)

    def test_opt_out_does_not_change_the_other_cli_settings(self) -> None:
        case = example()
        trial = live.Trial(case.key, "ctr", "claude-opus-5.5", 1)
        commands = []
        for cap in (live.SESSION_CREDITS, None):
            with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                code = case.code()
                with patch.object(live.subprocess, "Popen") as start:
                    live.launch(
                        trial,
                        Path(tmp),
                        code.agents[1],
                        "B",
                        tmp,
                        stack,
                        code,
                        session_credits=cap,
                    )
                commands.append(start.call_args.args[0])
        self.assertIn("--max-ai-credits", commands[0])
        self.assertNotIn("--max-ai-credits", commands[1])
        for flag in ("--usage-output-file", "--sandbox", "--deny-tool=url"):
            self.assertIn(flag, commands[1])

    def test_budget_and_interruption_stop_before_new_launches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with self.assertRaises(ValueError):
                stale_live.reserve(out, 1, 4)
            with self.assertRaises(ValueError):
                stale_live.reserve(out, 3001, 1)
            (out / "unfinished.pending").write_text("in flight")
            with self.assertRaises(ValueError):
                stale_live.reserve(out, 3000, 4)

    def test_off_plan_receipt_does_not_authorize_extra_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            extra = out / "case" / "mq" / "legacy-model" / "r1.json"
            extra.parent.mkdir(parents=True)
            extra.write_text("{}")
            with self.assertRaisesRegex(ValueError, "unplanned"):
                stale_live.check_scope(out, [])

    def test_grader_failure_preserves_worker_and_original_client(self) -> None:
        case = example()
        t = live.Trial(case.key, "mq", "gpt-6.3-astra", 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / t.path
            target.parent.mkdir(parents=True)
            marker = target.with_suffix(".pending")
            marker.write_text(json.dumps({"trial": asdict(t), "totalNanoAiu": 10}))
            client = case.caller(True)
            row = {
                **asdict(t),
                "hooks": {
                    "B": [{"event": "stop", "outcome": "MERGED", "t0": 1, "t1": 2}]
                },
                "wall_s": 3,
                "sessions": {
                    "B": {**receipt(t.model, 10), "started": "1970-01-01T00:00:00Z"}
                },
                "changed": ["client.py"],
                "published_client_sha256": stale.digest(client),
            }
            timeout = patch.object(stale, "grade", side_effect=TimeoutError)
            with timeout, self.assertRaises(TimeoutError):
                stale_live.save_and_grade(target, case, row, client)
            self.assertFalse(target.exists())
            self.assertTrue(target.with_suffix(".worker").is_file())
            self.assertEqual(target.with_suffix(".client").read_text(), client)
            with self.assertRaisesRegex(ValueError, "unresolved"):
                stale_live.reserve(root, 3000, 4)
            stale_live.rescore(target, case)
            self.assertIn('"outcome": "output"', target.read_text())
            self.assertFalse(marker.exists())
            stale_live.check_scope(root, [t])
            self.assertEqual(stale_live.reserve(root, 3000, 4), 10)
