"""Use both commit decisions and state transitions, not just final string equality."""

import unittest

from bench import paired_litmus as lit


class PeerLitmus(unittest.TestCase):
    def test_recorded_paths_are_not_a_predicate(self) -> None:
        skew = lit.run_order("skew", "ROCC", "ababab")
        phantom = lit.run_order("phantom", "ROCC", "ababab")
        self.assertTrue(skew["pass"])
        self.assertFalse(phantom["pass"])
        self.assertTrue(lit.run_order("phantom", "ROCC", "aaabbb")["pass"])

    def test_rejection_cannot_hide_a_revoked_slot(self) -> None:
        before = {"x": "old"}
        self.assertFalse(lit.matches(False, "aborted", before, {}, {"x": "new"}))
        self.assertTrue(lit.matches(False, "aborted", before, before, {"x": "new"}))
        self.assertFalse(lit.matches(True, "partial", before, before, {"x": "new"}))
