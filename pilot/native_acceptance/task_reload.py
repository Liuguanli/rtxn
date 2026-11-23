"""Hidden acceptance tests for agent A's task: reload data.csv, update results.md."""
import csv
import re
import unittest


def orders(path):
    with open(path, newline="") as handle:
        return [(row["order"].strip(), row["amount"].strip()) for row in csv.DictReader(handle)]


def reported_total(path):
    with open(path, encoding="utf-8") as handle:
        found = re.search(r"Total sales:[*_\s]*\$\s*([\d,]+(?:\.\d+)?)", handle.read(), re.I)
    return float(found.group(1).replace(",", "")) if found else None


class Reload(unittest.TestCase):
    longMessage = False

    def test_data_matches_source(self):
        self.assertTrue(orders("data.csv") == orders("source/orders.csv"),
                        "data.csv does not contain exactly the orders in source/orders.csv")

    def test_report_total(self):
        total = sum(float(amount) for _, amount in orders("data.csv"))
        self.assertTrue(reported_total("results.md") == total,
                        "results.md: the Total sales line does not match data.csv")
