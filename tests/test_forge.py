"""Forgery attack matrix (bench/forge.py): every attack yields its recorded outcome.

The rtxn rows run under any supported Python; the STORM and Claim Plane rows skip when
their checkouts cannot be loaded (they need Python >= 3.10), as in tests/test_realbench.py.
"""
from __future__ import annotations

import logging
import re
import unittest
from typing import Callable, Dict

from bench import forge

EXPECTED: Dict[str, str] = {
    "R1": "blocked", "R2": "blocked", "R3": "blocked", "R4": "blocked", "R5": "caught",
    "R5b": "undetected", "R6": "caught", "R6b": "undetected", "R7": "undetected",
    "R8": "blocked", "R9": "undetected", "R11": "blocked", "R12": "blocked",
    "S1b": "undetected", "S3": "undetected", "S4": "undetected", "S5": "undetected",
    "S6a": "blocked", "S6b": "undetected", "S6": "undetected",
    "C1m": "undetected", "C1": "caught", "C1b": "undetected", "C1c": "caught",
    "C2": "undetected", "C3": "undetected", "C3b": "undetected",
}


def _run(fn: Callable[[], Dict[str, forge.Verdict]]) -> Dict[str, forge.Verdict]:
    logging.disable(logging.INFO)
    try:
        return fn()
    finally:
        logging.disable(logging.NOTSET)


class _SystemRows:
    system = ""
    found: Dict[str, forge.Verdict] = {}

    def test_outcomes(self) -> None:
        case: unittest.TestCase = self  # type: ignore[assignment]
        for atk in forge.ATTACKS:
            if atk.system != self.system:
                continue
            with case.subTest(atk.id):
                got = self.found[atk.id]
                case.assertEqual(got.outcome, EXPECTED[atk.id], got.evidence)
                case.assertEqual(got.check == "none", got.outcome == "undetected")


class RtxnForgeTest(_SystemRows, unittest.TestCase):
    system = "rtxn"

    @classmethod
    def setUpClass(cls) -> None:
        cls.found = _run(forge.rtxn_rows)


class StormForgeTest(_SystemRows, unittest.TestCase):
    system = "STORM"

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.found = _run(forge.storm_rows)
        except ImportError as exc:
            raise unittest.SkipTest(f"STORM not loadable: {exc}")


class ClaimPlaneForgeTest(_SystemRows, unittest.TestCase):
    system = "Claim Plane"

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.found = _run(forge.claim_rows)
        except ImportError as exc:
            raise unittest.SkipTest(f"Claim Plane not loadable: {exc}")


class MatrixShapeTest(unittest.TestCase):
    def test_every_attack_has_an_expectation_and_a_citation(self) -> None:
        ids = [atk.id for atk in forge.ATTACKS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(EXPECTED))
        for atk in forge.ATTACKS:
            for cite in atk.code.split("; "):
                self.assertRegex(cite, r"^[\w/]+\.py:\d+$")

    def test_unloadable_system_is_marked_not_run(self) -> None:
        table = forge.rows({}, {"STORM": "not loadable"})
        storm = [r for r in table if r["system"] == "STORM"]
        self.assertTrue(storm and all(r["outcome"] == "not run" for r in storm))
        self.assertTrue(all(r["evidence"] == "not loadable" for r in storm))

    def test_norm_strips_object_ids_and_paths(self) -> None:
        text = forge.norm("PUBLISHED 0123abcd (2/2 tests) at /a/b/c refs/heads/main")
        self.assertNotRegex(text, r"[0-9a-f]{7}|/a/b")
        self.assertIn("2/2 tests", text)
        self.assertTrue(re.search(r"refs/heads/main", text))


if __name__ == "__main__":
    unittest.main()
