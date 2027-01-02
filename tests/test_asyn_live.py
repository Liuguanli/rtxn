"""Task selection and independent scoring, without a model or a benchmark download."""

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from bench import asyn_live as study
from bench import asyn_summary as summary
from bench import paired_live as live


def assignment(role: str, path: str) -> dict:
    return {
        "agent_id": role,
        "role": role,
        "writable_paths": [path],
        "primary_test_targets": [f"tests/test_{role}.py"],
    }


def receipt(model: str, charge: int) -> dict:
    return {
        "model": model,
        "credit_status": "complete",
        "totalNanoAiu": charge,
        "requests": 1,
        "usage": {"inputTokens": 15, "outputTokens": 3},
    }


class AsynLiveTests(unittest.TestCase):
    def test_timeout_only_covers_workers_still_running_at_deadline(self) -> None:
        t = next(study.plan())
        data = {"cutoff": "timeout", "wall_s": t.timeout, "running_at_deadline": ["B"]}
        with self.assertRaises(ValueError):
            study.cutoff_workers(t, {**data, "hooks": {"A": [], "B": []}})
        hooks = {"A": [{"event": "stop", "outcome": "MERGED"}], "B": []}
        self.assertEqual(study.cutoff_workers(t, {**data, "hooks": hooks}), ["B"])

    def test_credit_cutoff_cannot_excuse_an_unrelated_missing_stop(self) -> None:
        t = next(study.plan())
        sessions = {
            tag: receipt(t.model, cost)
            for tag, cost in (("A", 10), ("B", 60 * study.NANO))
        }
        completed = [{"event": "stop", "outcome": "MERGED"}]
        gave_up = [{"event": "stop", "outcome": "REJECTED", "gave_up": True}]
        data = {"cutoff": "credits", "sessions": sessions}
        with self.assertRaises(ValueError):
            study.cutoff_workers(t, {**data, "hooks": {"A": [], "B": gave_up}})
        self.assertEqual(
            study.cutoff_workers(t, {**data, "hooks": {"A": completed, "B": []}}), ["B"]
        )

    def test_partial_meter_is_not_an_available_balance(self) -> None:
        t = next(study.plan())
        first = receipt(t.model, 20)
        partial = {**first, "usage": {"inputTokens": 12}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / t.path
            path.parent.mkdir(parents=True)
            for sessions in ({"A": first}, {"A": first, "B": partial}):
                path.write_text(json.dumps({"sessions": sessions}))
                with self.assertRaises(ValueError):
                    study.spent(Path(tmp))

    def test_interrupted_pytest_is_not_a_broken_candidate(self) -> None:
        with self.assertRaises(ValueError):
            study.test_report(2, "KeyboardInterrupt\n1 passed in 1s", 3, {})
        result = study.test_report(
            2, "!!! Interrupted: 1 error during collection !!!\n1 error in 1s", 3, {}
        )
        self.assertTrue(result["collection_error"])

    def test_import_failure_is_not_a_missing_evaluator(self) -> None:
        report = study.test_report(
            4, "", 8, {}, "ImportError while loading conftest 'tests/conftest.py'."
        )
        self.assertTrue(report["collection_error"])
        self.assertFalse(report["passed"])
        with self.assertRaises(ValueError):
            study.test_report(4, "", 8, {}, "ERROR: file or directory not found: tests")

    def test_scope_and_count_are_independently_checked(self) -> None:
        spec = {
            "source": "v1",
            "paths": {"A": ["keys.py"], "B": ["func.py"]},
            "probes": ["key"],
            "tests": 2,
            "skipped": 0,
        }
        report = {
            "passed": True,
            "counts": {"passed": 2},
            "probes": {"key": True},
            "exit": 0,
        }
        row = {
            "source": "v1",
            "tests": report,
            "published": spec["paths"],
            "out_of_scope": {"A": [], "B": []},
            "hooks": {tag: [{"outcome": "MERGED"}] for tag in "AB"},
            "outcome": "output",
        }
        summary.check_output(row, spec)
        for change in (
            {"tests": {**report, "counts": {"passed": 1}}},
            {"published": {"A": ["func.py"], "B": ["keys.py"]}},
            {"tests": {**report, "probes": {"other": True}}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                summary.check_output({**row, **change}, spec)
        timeout = {"timeout": True, "passed": False, "counts": {}, "probes": {}}
        summary.check_output({**row, "outcome": "failure", "tests": timeout}, spec)

    def test_unreadable_receipt_blocks_paid_retry(self) -> None:
        trial = next(study.plan())
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)

            def interrupted(
                t: live.Trial, root: Path, dirs: dict, code: live.CodeTask
            ) -> None:
                (root / "A-usage.json").write_text("{")
                raise RuntimeError("incomplete")

            with (
                patch.object(study, "prepare", return_value={}),
                patch.object(live, "sessions", side_effect=interrupted),
            ):
                with self.assertRaisesRegex(RuntimeError, "incomplete"):
                    study.run(trial, out, Mock())
                with self.assertRaises(FileExistsError):
                    study.run(trial, out, Mock())
            self.assertTrue((out / trial.path).with_suffix(".diagnostic").is_file())

    def test_matched_cost_keeps_only_the_same_successful_runs(self) -> None:
        rows = [
            {
                "suite": "cachetools",
                "rep": rep,
                "model": "gpt-6.3-astra",
                "method": method,
                "outcome": "failure" if rep == 1 and method == "ctr" else "output",
                "wall_s": rep * 5,
                "sessions": {
                    tag: {
                        "usage": {"inputTokens": rep * 10, "outputTokens": 1},
                        "totalNanoAiu": study.NANO,
                    }
                    for tag in ("A", "B")
                },
            }
            for rep in (1, 2, 3)
            for method in study.METHODS
        ]
        cells = {r["method"]: r for r in summary.tabulate(rows)}
        self.assertEqual(cells["ctr"]["outputs"], 2)
        self.assertEqual(cells["ctr"]["credits_per_output"], 3.0)
        self.assertEqual(cells["rtxn"]["outputs"], 3)
        for cell in cells.values():
            self.assertEqual(cell["matched"], 2)
            self.assertEqual(cell["matched_tokens"], 52)
            self.assertEqual(cell["matched_wall_s"], 12.5)
            self.assertEqual(cell["tokens_median"], 42)
        self.assertIsNone(summary.tabulate(rows[:4])[0]["matched_tokens"])

    def test_incomplete_or_duplicate_population_cannot_be_packed(self) -> None:
        rows = [
            {"suite": t.suite, "method": t.method, "model": t.model, "rep": t.rep}
            for t in study.plan()
        ]
        for group in (rows[1:], [*rows[1:], rows[1]]):
            with self.assertRaisesRegex(ValueError, "population"):
                summary.check(group, {})

    def test_points_do_not_multiply_live_trials(self) -> None:
        trials = list(study.plan())
        self.assertEqual(len(trials), len({t.path for t in trials}))
        self.assertEqual(len(trials), 5 * 4 * 2 * 3)
        self.assertEqual(
            {t.model for t in trials}, {"claude-opus-5.6", "gpt-6.3-astra"}
        )
        self.assertEqual(
            Counter(t.suite for t in trials), dict.fromkeys(study.TASKS, 24)
        )
        self.assertEqual(
            {t.model for t in live.plan()}, {"claude-opus-5.5", "gpt-6.2-sol"}
        )

    def test_only_two_independent_assignments(self) -> None:
        left = assignment("key", "keys.py")
        right = assignment("factory", "func.py")
        a, b = study.assignments("Implement the APIs.", [left, right])
        self.assertIn("keys.py", a.prompt)
        self.assertIn("tests/test_factory.py", b.prompt)
        self.assertNotIn("tests/test_key.py", b.prompt)
        for invalid in (
            [left],
            [left, right, left],
            [left, left],
            [left, assignment("other", "../x")],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                study.assignments("Implement the APIs.", invalid)

    def test_queue_uses_real_seed_and_independent_private_checkouts(self) -> None:
        agents = study.assignments(
            "Implement the APIs.",
            [assignment("key", "keys.py"), assignment("factory", "func.py")],
        )
        with tempfile.TemporaryDirectory() as tmp:
            task = live.CodeTask(
                agents,
                {"keys.py": "pass\n", "func.py": "pass\n"},
                Path(tmp) / "python",
                ".",
            )
            trial = live.Trial("cachetools", "mq", "gpt-6.3-astra", 1)
            dirs = live.branches(trial, tmp, task)
            self.assertNotEqual(dirs["A"], dirs["B"])
            for name, role in (("A", "key"), ("B", "factory")):
                cwd = Path(dirs[name])
                self.assertTrue((cwd / ".git").is_dir())
                self.assertEqual((cwd / "keys.py").read_text(), "pass\n")
                hook = next((cwd / ".github/hooks").glob("*.json"))
                args = json.loads(hook.read_bytes())["hooks"]["agentStop"][0]["args"]
                self.assertEqual(args[args.index("--task") + 1], role)

    def test_merged_failures_and_parameterized_probes(self) -> None:
        output = (
            "PASSED tests/t.py::test_key\n"
            "PASSED tests/t.py::test_combined[1]\n"
            "FAILED tests/t.py::test_combined[2] - AssertionError\n"
            "1 failed, 2 passed in 0.12s\n"
        )
        probes = {
            "key": ["tests/t.py::test_key"],
            "both": ["tests/t.py::test_combined"],
        }
        result = study.test_report(1, output, 3, probes)
        self.assertEqual(result["probes"], {"key": True, "both": False})
        self.assertFalse(result["passed"])
        self.assertTrue(
            study.test_report(0, "2 passed, 1 skipped in 0.3s", 3, {})["passed"]
        )
        for text in ("no tests ran", "2 passed in 0.3s"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                study.test_report(0, text, 3, {})
        with self.assertRaises(ValueError):
            study.test_report(0, "3 passed in 0.3s", 3, probes)

    def test_billing_includes_all_sessions_and_never_replaces_a_failure(self) -> None:
        t = next(study.plan())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / t.path
            path.parent.mkdir(parents=True)
            row = {
                "outcome": "failure",
                "sessions": {"A": receipt(t.model, 8), "B": receipt(t.model, 11)},
            }
            path.write_text(json.dumps(row))
            self.assertEqual(study.spent(Path(tmp)), 19)
            self.assertNotIn(t, study.pending(Path(tmp)))
