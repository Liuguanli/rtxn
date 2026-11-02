"""End-to-end tests: ``python3 -B -m unittest discover -s demo -p 'test_demo*.py'``."""
from __future__ import annotations

import tempfile
import unittest

from schedules import RUNNERS, ModeResult


def run(mode: str) -> ModeResult:
    with tempfile.TemporaryDirectory(prefix=f"rtxn-test-{mode}-") as root:
        return RUNNERS[mode](root)


class DemoScenarios(unittest.TestCase):
    def test_every_mode_meets_its_expected_outcomes(self) -> None:
        for mode in RUNNERS:
            with self.subTest(mode=mode):
                failed = [desc for desc, ok in run(mode).checks if not ok]
                self.assertEqual(failed, [])

    def test_repair_converges_to_the_retry_result_without_redoing_work(self) -> None:
        occ, reactive, naive = run("occ"), run("reactive"), run("naive")
        self.assertEqual(reactive.final_tree, occ.final_tree)
        self.assertNotEqual(naive.final_tree, occ.final_tree)
        self.assertEqual((occ.aborts, reactive.aborts), (1, 0))
        self.assertLess(reactive.lines_written, occ.lines_written)

    def test_execution_is_deterministic(self) -> None:
        first, second = run("reactive"), run("reactive")
        self.assertEqual([r.render() for r in first.trace], [r.render() for r in second.trace])
        self.assertEqual(first.final_tree, second.final_tree)


if __name__ == "__main__":
    unittest.main()
