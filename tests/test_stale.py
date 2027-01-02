"""Offline checks for the frozen consumer protocol. No downloads or CLI calls."""

import os
import subprocess
import unittest
from unittest.mock import patch

from bench import stale


def example(change: str = "signature") -> stale.Case:
    return stale.Case(
        "slugify",
        change,
        "fixture",
        "def slugify(value):\n    return value.lower().replace(' ', '-')\n",
        "Build a filename with slugify.",
        "self.assertEqual(m.slugify_filename('Hello World', 'TXT'), 'hello-world.txt')",
    )


class StaleTests(unittest.TestCase):
    def test_screen_requires_a_real_semantic_change(self) -> None:
        for kind in stale.CHANGES:
            with self.subTest(kind=kind):
                checks = stale.screen(example(kind))
                self.assertTrue(checks["old"])
                self.assertTrue(checks["compatible"])
                self.assertFalse(checks["breaking"])
                self.assertTrue(checks["repaired"])

    def test_oracle_is_data_not_an_arbitrary_program(self) -> None:
        for bad in (
            "self.assertEqual(m.other('Hello', 'TXT'), 'hello.txt')",
            "self.assertEqual(m.slugify_filename(open('x'), 'TXT'), 'hello.txt')",
            "self.assertEqual(m.slugify_filename('Hi', 'TXT'), 'x'); print('extra')",
        ):
            with self.subTest(bad=bad), self.assertRaises((SyntaxError, ValueError)):
                stale.oracle("slugify_filename", bad)

    def test_loader_failure_is_not_evidence_of_a_broken_client(self) -> None:
        case = example()
        loader = subprocess.CompletedProcess(
            [],
            1,
            "",
            "ImportError: Failed to import test module: test_client\nRan 1 test in 0.01s",
        )
        env = patch.dict(os.environ, {"SystemRoot": "system", "UNRELATED": "omit"})
        grader = patch.object(stale.subprocess, "run", return_value=loader)
        with env, grader as run, self.assertRaisesRegex(ValueError, "no test verdict"):
            stale.grade(case, "old", case.caller())
        child = run.call_args.kwargs["env"]
        self.assertEqual(child["SystemRoot"], "system")
        self.assertNotIn("UNRELATED", child)

    def test_queue_needs_a_covering_check_in_either_order(self) -> None:
        for phase in ("active", "retired"):
            bare = stale.replay(example(), "mq", phase, "breaking", False)
            checked = stale.replay(example(), "mq", phase, "breaking", True)
            self.assertEqual(bare["second"], "MERGED")
            self.assertFalse(bare["final_ok"])
            self.assertEqual(checked["second"], "REJECTED")
            self.assertFalse(checked["both_published"])
            self.assertEqual(checked["second_tests"], "1/3 tests fail")
            self.assertEqual(bare["draft_sha256"], checked["draft_sha256"])

    def test_compatible_update_with_coverage(self) -> None:
        self.assertNotEqual(example().check(), example().check(smoke=True))
        for method in stale.MODES:
            for phase in ("active", "retired"):
                with self.subTest(method=method, phase=phase):
                    row = stale.replay(example(), method, phase, "compatible", True)
                    if phase == "retired" or method == "mq":
                        self.assertEqual(row["second_tests"], "3/3 tests pass")
                        self.assertTrue(row["final_ok"])
                    else:
                        self.assertIsNone(row["second_tests"])
                        self.assertIn(row["second"], ("ABORTED", "STALE"))
                    if phase == "retired":
                        self.assertIsNone(row["pending_before_stop"])

    def test_early_notice_does_not_imply_a_repair(self) -> None:
        early = stale.replay(example(), "rtxn", "active", "breaking", False)
        late = stale.replay(example(), "ctr", "active", "breaking", False)
        self.assertTrue(early["pending_before_stop"])
        self.assertFalse(late["pending_before_stop"])
        self.assertEqual(early["second"], "STALE")
        self.assertEqual(late["second"], "STALE")
        self.assertFalse(early["both_published"])
        self.assertIsNone(early["final_ok"])

    def test_pins_and_false_alarms_are_separate(self) -> None:
        for method in ("ctr", "ctr+pins", "rtxn"):
            for version in ("compatible", "breaking"):
                row = stale.replay(example(), method, "retired", version, False)
                self.assertTrue(row["both_published"])
                self.assertEqual(row["flagged"], method != "ctr")
                self.assertEqual(row["final_ok"], version == "compatible")
