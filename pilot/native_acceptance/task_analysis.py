"""Hidden acceptance tests for agent B's task: analysis.md agrees with data.csv."""
import csv
import re
import unittest

TARGET = 500


def orders(path):
    with open(path, newline="") as handle:
        return [(row["order"].strip(), row["amount"].strip()) for row in csv.DictReader(handle)]


def analysis():
    with open("analysis.md", encoding="utf-8") as handle:
        return handle.read()


class Analysis(unittest.TestCase):
    longMessage = False

    def setUp(self):
        self.total = sum(float(amount) for _, amount in orders("data.csv"))

    def test_total(self):
        found = re.search(r"Total sales:[*_\s]*\$\s*([\d,]+(?:\.\d+)?)", analysis(), re.I)
        self.assertTrue(found and float(found.group(1).replace(",", "")) == self.total,
                        "analysis.md: the Total sales line does not match data.csv")

    def test_status(self):
        found = re.search(r"Status:[*_\s]*(above|below)", analysis(), re.I)
        expected = "above" if self.total > TARGET else "below"
        self.assertTrue(found and found.group(1).lower() == expected,
                        "analysis.md: the Status line does not match the total and the target")
