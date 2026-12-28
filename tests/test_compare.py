"""Reproduction check: rows of every result file are matched by a unique key."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location(
    "compare_results", os.path.join(ROOT, "scripts", "compare_results.py"))
compare_results = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(compare_results)


class CompareResultsTest(unittest.TestCase):
    def test_committed_results_match_themselves(self) -> None:
        results = os.path.join(ROOT, "results")
        for directory in (results, os.path.join(results, "section4")):
            with self.subTest(directory=directory):
                _, problems = compare_results.report(directory, directory)
                self.assertEqual(problems, [])

    def test_repeated_key_fails(self) -> None:
        with tempfile.TemporaryDirectory() as expected, \
                tempfile.TemporaryDirectory() as actual:
            for directory in (expected, actual):
                with open(os.path.join(directory, "sweep.csv"), "w",
                          encoding="utf-8") as handle:
                    handle.write("deps,strategy,calls\n1,serial,208\n1,rtxn,212\n")
            _, problems = compare_results.report(expected, actual)
        self.assertEqual(
            problems,
            ["sweep.csv: key ('deps',) repeats in the expected and actual rows"])

    def test_seconds_column_is_a_timing(self) -> None:
        with tempfile.TemporaryDirectory() as expected, \
                tempfile.TemporaryDirectory() as actual:
            for directory, seconds in ((expected, "1.5"), (actual, "4.0")):
                with open(os.path.join(directory, "replay.csv"), "w",
                          encoding="utf-8") as handle:
                    handle.write(f"run,makespan,seconds\na,50,{seconds}\n")
            _, problems = compare_results.report(expected, actual)
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
