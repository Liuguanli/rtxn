"""The common workload fixes case identities and observation windows before execution."""

from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from bench import paper_replay as replay
from bench.xfile import XFILE_SEEDS, CrossFileContract, load_disjoint_contracts


class PaperReplayTests(unittest.TestCase):
    def test_schedule_matches_archived_split_without_a_policy(self) -> None:
        with TemporaryDirectory() as empty:
            cases = load_disjoint_contracts(empty)
            with self.assertRaises(ValueError):
                replay.contracts(Path(empty))
        schedules = [replay.schedule(c, seed) for c in cases for seed in XFILE_SEEDS]
        self.assertEqual(len({s.key for s in schedules}), 200)
        self.assertEqual(sum(s.during for s in schedules), 103)
        self.assertEqual(sum(not s.during for s in schedules), 97)

    def test_rocc_repairs_only_after_observing_an_old_input(self) -> None:
        item = CrossFileContract("t", "d", "contract", ("input",), ("report",))
        schedule = replay.schedule(item, 1)
        before = replace(schedule, order="CCPPPPPPCCCCC")
        self.assertTrue(before.during)
        result = replay.rocc(before)
        assert result is not None
        self.assertEqual(result.observed, "fresh")
        self.assertIn('"repaired": true', result.detail)
        after = replace(schedule, order="CCCCCCCPPPPPP")
        self.assertIsNone(replay.rocc(after))
        early = replay.rocc(replace(schedule, order="PPPPPPCCCCCCC"))
        assert early is not None
        self.assertEqual(early.observed, "fresh")
        self.assertIn('"repaired": false', early.detail)
        with self.assertRaises(ValueError):
            replay.rocc(replace(schedule, order="CP"))

    def test_memtx_cannot_earn_credit_for_a_missing_attempt_or_an_abort(self) -> None:
        item = CrossFileContract("t", "d", "contract", ("input",), ("report",))
        trace = replace(replay.schedule(item, 1), order="CCPPPPPPCCCCC")
        producer = {"actor": "P", "status": "committed"}
        reader = {"actor": "C", "status": "aborted"}
        retry = {"actor": "retry", "status": "aborted"}
        raw = {"decisions": [producer, reader, retry], "at_finish": ["v1"], "hidden": []}
        self.assertEqual(replay.memory_score(trace, "MemTX", raw).observed, "incomplete")
        for invalid in ([], [producer], [reader, producer], [producer, reader]):
            with self.assertRaises(ValueError):
                replay.memory_score(trace, "MemTX", {**raw, "decisions": invalid})

    def test_missing_repeated_and_cross_window_observations_are_not_scored(self) -> None:
        item = CrossFileContract("t", "d", "contract", ("input",), ("report",))
        first = replace(replay.schedule(item, 1), order="CCPPPPPPCCCCC")
        last = replace(replay.schedule(item, 2), order="CCCCCCCPPPPPP")
        schedules = [first, last]
        rows = [
            replay.observation(s, method, "test", "stale" if s.during else "silent", {})
            for s in schedules
            for method in replay.methods(s)
        ]
        replay.validate(schedules, rows)
        for incomplete in (rows[1:], [*rows, rows[0]], [replace(rows[0], suite="view"), *rows[1:]]):
            with self.assertRaises(ValueError):
                replay.validate(schedules, incomplete)
        self.assertNotIn("DUNE", replay.methods(first))
        self.assertNotIn("ROCC", replay.methods(last))

    def test_file_policy_cannot_move_a_case_to_a_different_denominator(self) -> None:
        item = CrossFileContract("t", "d", "contract", ("input",), ("report",))
        trace = replace(replay.schedule(item, 1), order="CCPPPPPPCCCCC")
        with self.assertRaises(ValueError):
            replay.file_score(trace, "Git", {"p_before_c": 0, "stale": 1, "unflagged_stale": 1})
        stale = replay.file_score(trace, "Git", {"p_before_c": 1, "stale": 1, "unflagged_stale": 1})
        self.assertNotEqual(stale.expected, stale.observed)
