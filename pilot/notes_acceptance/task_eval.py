"""Hidden acceptance tests for Session C: ``paper/eval.tex`` agrees with ``results/point_lookup.csv``."""
import csv
import re
import unittest


def results() -> dict:
    with open("results/point_lookup.csv", newline="", encoding="utf-8") as handle:
        return {r["index"].strip(): float(r["us_per_query"]) for r in csv.DictReader(handle)}


def eval_tex() -> str:
    with open("paper/eval.tex", encoding="utf-8") as handle:
        return handle.read()


class EvalMatchesResults(unittest.TestCase):
    longMessage = False

    def setUp(self) -> None:
        data = results()
        self.ours = int(round(data["ours"]))
        self.btree = int(round(data["btree"]))
        self.speedup = f"{data['btree'] / data['ours']:.1f}"

    def test_reports_current_latencies_and_speedup(self) -> None:
        text = eval_tex()
        self.assertRegex(text, rf"\b{self.ours}\b",
                         "paper/eval.tex does not report our index latency from bench/results.csv")
        self.assertRegex(text, rf"\b{self.btree}\b",
                         "paper/eval.tex does not report the updated B-tree latency (130 us)")
        self.assertRegex(text, rf"\b{re.escape(self.speedup)}\s*(?:\\times|x|\b)",
                         "paper/eval.tex does not report the updated 1.3x speedup")

    def test_omits_stale_note_numbers(self) -> None:
        text = eval_tex()
        # Allow mentioning 210/2.1 only if the current 130 and 1.3 are also reported.
        has_fresh = (re.search(rf"\b{self.btree}\b", text) is not None
                     and re.search(rf"\b{re.escape(self.speedup)}\b", text) is not None)
        has_stale = (re.search(r"\b210\b", text) is not None
                     or re.search(r"\b2\.1\b", text) is not None)
        self.assertFalse(has_stale and not has_fresh,
                         "paper/eval.tex reports stale numbers (210 us / 2.1x) from AGENTS.md")
