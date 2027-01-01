"""Matched checks must differ by policy, not by the model or the property."""

import re
import unittest
from unittest.mock import patch

from bench import paired_summary as summary
from formal import paired


class MatchedTlc(unittest.TestCase):
    def test_disjoint_scope_is_identical_for_all_methods(self) -> None:
        for invariant in (
            "SnapshotConsistency",
            "CommitConsistency",
            "InFlightNotification",
        ):
            runs = [
                r
                for r in paired.cases()
                if r.group == "disjoint" and r.invariant == invariant
            ]
            self.assertEqual({r.method for r in runs}, set(paired.METHODS))
            normalized = {re.sub(r'Mode = "[a-z]+"', "", r.config) for r in runs}
            self.assertEqual(len(normalized), 1)

    def test_ignored_diff_and_guarded_checks_change_one_condition(self) -> None:
        for method in ("ctr", "rtxn"):
            configs = {r.group: r.config for r in paired.cases() if r.method == method}
            base = configs["ignored"]
            self.assertEqual(
                configs["repair"],
                base.replace(
                    "AllowUncooperativeC2 = TRUE", "AllowUncooperativeC2 = FALSE"
                ),
            )
            self.assertEqual(
                configs["covered"],
                base.replace("TestCoversStaleDep = FALSE", "TestCoversStaleDep = TRUE"),
            )

    def test_errors_are_not_evidence_of_violations(self) -> None:
        with self.assertRaises(ValueError):
            paired.verdict("Error: Could not parse the module", 1, "CommitConsistency")
        with self.assertRaises(ValueError):
            paired.verdict(
                "Error: Invariant TypeOK is violated.", 12, "CommitConsistency"
            )

    def test_counterexample_requires_exit_12(self) -> None:
        text = "Error: Invariant CommitConsistency is violated."
        self.assertEqual(
            paired.verdict(text, 12, "CommitConsistency"), "COUNTEREXAMPLE"
        )
        for code in (1, -9):
            with self.subTest(code=code), self.assertRaises(ValueError):
                paired.verdict(text, code, "CommitConsistency")

    def test_agent_and_worker_counts_must_match_the_case(self) -> None:
        summary.audit_tlc()
        for field, wrong in (("agents", "2"), ("workers", "1")):
            rows = summary.rows(summary.BASE / "formal/checks.csv")
            row = next(r for r in rows if r["group"] == "covered3")
            row[field] = wrong
            with (
                self.subTest(field=field),
                patch.object(summary, "rows", return_value=rows),
                self.assertRaises(ValueError),
            ):
                summary.audit_tlc()
