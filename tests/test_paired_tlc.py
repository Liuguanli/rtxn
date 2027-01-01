"""Matched checks must differ by policy, not by the model or the property."""

import re
import unittest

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
