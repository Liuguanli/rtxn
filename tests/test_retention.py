"""Retained warnings must cover individual outputs and edges, not just a schedule."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from typing import Any

from bench import retention
from bench.paper_replay import schedule
from bench.xfile import CrossFileContract


class RetentionTests(unittest.TestCase):
    contract = CrossFileContract("t", "handoff", "contract", ("a", "b"), ("x", "y"))

    def test_same_reads_with_and_without_retention(self) -> None:
        trace = schedule(self.contract, 2)
        self.assertFalse(trace.during)
        results = retention.replay_one(trace)
        self.assertEqual(len(results), 6)
        for off, on in zip(results[::2], results[1::2]):
            self.assertEqual(json.loads(off.detail)["trace"], json.loads(on.detail)["trace"])
        changed = json.loads(results[1].detail)
        changed["trace"] = changed["trace"][1:]
        with self.assertRaisesRegex(ValueError, "execution"):
            retention.check_execution(
                [results[0], replace(results[1], detail=json.dumps(changed)), *results[2:]]
            )
        with self.assertRaisesRegex(ValueError, "criterion"):
            retention.check_execution([replace(results[0], expected="silent"), *results[1:]])
        shortened = []
        for row in results:
            data = json.loads(row.detail)
            data["outputs"] = data["outputs"][:1]
            shortened.append(replace(row, detail=json.dumps(data)))
        with self.assertRaisesRegex(ValueError, "population"):
            retention.check_execution(shortened)
        for row in results:
            detail = json.loads(row.detail)
            if detail["retained"]:
                self.assertEqual(row.observed, "signal")
                self.assertEqual(sorted(detail["flagged"]), ["x", "y"])
                self.assertEqual(len(detail["queued"]), 4)
            else:
                self.assertEqual(row.observed, "silent")
                self.assertEqual(detail["flagged"], [])
                self.assertEqual(detail["queued"], [])

    def test_partial_extra_or_duplicate_warnings_do_not_pass(self) -> None:
        pairs = [["a", "x"], ["b", "x"]]
        data: dict[str, Any] = {
            "sources": ["a", "b"],
            "outputs": ["x"],
            "flagged": ["x"],
            "direct": pairs,
            "versions": {"a": ["a0", "a1"], "b": ["b0", "b1"]},
            "pins": [["a", "x", "a0"], ["b", "x", "b0"]],
            "queued": [["a", "x", "a0", "a1", True], ["b", "x", "b0", "b1", True]],
        }
        self.assertEqual(retention.signal(data), "signal")
        for key in ("queued", "direct", "pins"):
            values = data[key]
            for incorrect in (values[:1], values + [["a", "y"]], values + values[:1]):
                with self.subTest(key=key, incorrect=incorrect):
                    self.assertNotEqual(retention.signal({**data, key: incorrect}), "signal")
        for key in ("queued", "pins"):
            wrong = [*data[key][0]]
            wrong[2] = "different-blob"
            self.assertNotEqual(retention.signal({**data, key: [wrong, data[key][1]]}), "signal")
        self.assertNotEqual(retention.signal({**data, "flagged": ["x", "y"]}), "signal")

    def test_fresh_control_is_not_a_stale_view_success(self) -> None:
        single = CrossFileContract("t", "handoff", "contract", ("a",), ("x",))
        trace = schedule(single, 1)
        self.assertTrue(trace.during)
        for row in retention.replay_one(trace):
            detail = json.loads(row.detail)
            self.assertEqual(row.observed, "fresh")
            self.assertEqual(detail["queued"], [])
            self.assertEqual(detail["flagged"], [])

    def test_fresh_marker_does_not_hide_an_unreread_input(self) -> None:
        case = CrossFileContract("t", "handoff", "contract", ("a", "b"), ("x",))
        results = {r.method: r for r in retention.replay_one(schedule(case, 1))}
        for method in ("CTR+retain", "rtxn"):
            detail = json.loads(results[method].detail)
            self.assertEqual(detail["at_commit"]["x"], "v1")
            self.assertEqual([e[:2] for e in detail["queued"]], [["b", "x"]])
            self.assertEqual(detail["flagged"], ["x"])
            self.assertEqual(results[method].observed, "fresh")
        self.assertEqual(results["OCC+retain"].observed, "fresh")
