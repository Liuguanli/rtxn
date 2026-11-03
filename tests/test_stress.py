"""Stress cases of the protocol (``python3 -B -m example.stress``)."""
from __future__ import annotations

import csv
import os
import unittest
from typing import Dict, List

from example.stress import FIELDS, StressResult, run_all

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMITTED = os.path.join(ROOT, "results", "stress.csv")


class StressCases(unittest.TestCase):
    results: List[StressResult] = []

    @classmethod
    def setUpClass(cls) -> None:
        cls.results = run_all(["successive", "bad-repair", "crash"])

    def test_every_variant_meets_its_expected_outcomes(self) -> None:
        for r in self.results:
            with self.subTest(case=r.case, variant=r.variant):
                self.assertEqual([d for d, ok in r.checks if not ok], [])

    def test_variants_of_a_case_publish_the_same_tree(self) -> None:
        trees: Dict[str, set] = {}
        for r in self.results:
            trees.setdefault(r.case, set()).add(r.final_tree)
        self.assertTrue(all(len(t) == 1 for t in trees.values()), trees)

    def test_rows_match_the_committed_results(self) -> None:
        if not os.path.exists(COMMITTED):
            self.skipTest("results/stress.csv not generated yet (make stress)")
        with open(COMMITTED, newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            self.assertEqual(tuple(reader.fieldnames or ()), FIELDS)
            committed = list(reader)
        self.assertEqual(committed, [r.row for r in self.results])


if __name__ == "__main__":
    unittest.main()
