"""Hidden acceptance check for A's rerun commit (``results/point_lookup.csv`` updated)."""
import csv
import unittest


class RerunSetup(unittest.TestCase):
    def test_results_updated(self) -> None:
        with open("results/point_lookup.csv", newline="", encoding="utf-8") as handle:
            rows = {r["index"].strip(): float(r["us_per_query"]) for r in csv.DictReader(handle)}
        self.assertEqual(rows["btree"], 130.0)
        self.assertEqual(rows["ours"], 100.0)
