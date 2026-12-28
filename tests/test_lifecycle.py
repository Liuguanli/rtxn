"""End-to-end checks for the separate contract and recovery experiments."""

from __future__ import annotations

import unittest

from bench.lifecycle import checked_slots, stream


class LifecycleTests(unittest.TestCase):
    def test_slot_operation_uses_the_request_and_not_the_expected_answer(self) -> None:
        def item(key: str, value: str) -> dict[str, str]:
            return {"entity": "x", "attribute": key, "value": value}

        def write(actor: str, key: str, value: str) -> dict[str, object]:
            return {"agent": actor, "op": "write_memory", "extracted_memory": [item(key, value)]}

        initial = [{**item("state", "old"), "memory_id": "m"}]
        events: list[dict[str, object]] = [
            {"agent": "B", "op": "read_memory"},
            write("A", "state", "new"),
            {"agent": "A", "op": "commit"},
            write("B", "owner", "new owner"),
            {"agent": "B", "op": "commit"},
        ]
        literal = "Stage the change (entity='x', attribute='owner', value='new owner')."
        view, status = checked_slots(initial, events, ["m"], literal)
        self.assertIn(item("owner", "new owner"), view)
        self.assertEqual(status, "PUBLISHED/PUBLISHED")
        derived = "Stage (entity='x', attribute='owner', value=<derived from state>)."
        view, status = checked_slots(initial, events, ["m"], derived)
        self.assertNotIn(item("owner", "new owner"), view)
        self.assertEqual(status, "PUBLISHED/STALE")
        wrong = [*events[:3], write("B", "owner", "another owner"), events[-1]]
        view, status = checked_slots(initial, wrong, ["m"], literal)
        self.assertNotIn(item("owner", "another owner"), view)
        self.assertNotEqual(status, "PUBLISHED/PUBLISHED")
        conflict = [*events[:3], write("B", "state", "old"), events[-1]]
        fixed = "Stage the change (entity='x', attribute='state', value='old')."
        view, status = checked_slots(initial, conflict, ["m"], fixed)
        self.assertNotIn(item("state", "old"), view)
        self.assertEqual(status, "PUBLISHED/STALE")
        with self.assertRaises(ValueError):
            checked_slots(initial, events[:-1], ["m"], literal)
        with self.assertRaises(ValueError):
            checked_slots(initial, [*events[:-1], {"agent": "A", "op": "commit"}], ["m"], literal)

    def test_repeated_changes_with_restart_gc_and_ignored_diffs(self) -> None:
        rows = list(stream(4, checked=True, crash_every=2))
        gates = [r.observed for r in rows if r.suite.startswith("gate-")]
        self.assertEqual(gates, ["publish", "block", "publish", "block"])
        self.assertTrue(all(r.expected == r.observed for r in rows))
        self.assertTrue(any(r.suite == "recovery" for r in rows))
        baseline = list(stream(4, checked=False, crash_every=2))
        self.assertEqual(
            [r.observed for r in baseline if r.suite.startswith("gate-")],
            ["block", "block", "block", "publish"],
        )
