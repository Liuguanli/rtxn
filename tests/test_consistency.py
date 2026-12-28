"""Regression checks for the paired consistency benchmark."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from bench import consistency
from bench.peer_adapters import validate_s2_trace


class ConsistencyBenchTests(unittest.TestCase):
    def test_buffered_reader_and_live_reader_observe_different_boundaries(self) -> None:
        # The consumer attempts to finish after the staged write, before the producer commits.
        order = "PCPCCP"
        buffered = consistency.coagent(order, live=False)
        live = consistency.coagent(order, live=True)
        self.assertEqual(buffered.commit_order, "CP")
        self.assertEqual(live.commit_order, "PC")
        self.assertTrue(live.waited)
        self.assertTrue(live.repaired)
        self.assertTrue(buffered.fresh and live.fresh)

    def test_reader_first_needs_a_warning_not_a_retroactive_failure(self) -> None:
        reader_first = consistency.rtxn_order("CCCPPP")
        overlap = consistency.rtxn_order("CCPPPC")
        self.assertTrue(reader_first.fresh)
        self.assertTrue(reader_first.flagged)
        self.assertFalse(reader_first.repaired)
        self.assertTrue(overlap.repaired and overlap.fresh)
        self.assertFalse(overlap.flagged)

    def test_final_slot_oracle_rejects_both_values_and_missing_outputs(self) -> None:
        correct = {"entity": "job", "attribute": "status", "value": "ready"}
        old = {**correct, "value": "pending"}
        self.assertTrue(consistency.matches([correct], [correct]))
        self.assertFalse(consistency.matches([correct], [correct, old]))
        self.assertFalse(consistency.matches([correct], []))

    def test_late_write_must_actually_reach_the_commit_gate(self) -> None:
        read = {"operation": "read_memory", "tx_id": "late", "read_set": ["m0"]}
        first = {"operation": "write_memory", "tx_id": "first", "write_set": ["m1"]}
        commit = {"operation": "commit", "tx_id": "first", "commit_decision": "committed"}
        late = {**first, "tx_id": "late", "write_set": ["m2"]}
        abort = {**commit, "tx_id": "late", "commit_decision": "aborted"}
        validate_s2_trace([read, first, commit, late, abort])
        for bad in (
            [read, first, commit, abort],
            [read, first, commit, {**late, "write_set": []}, abort],
            [read, first, commit, late, {**abort, "commit_decision": "error"}],
        ):
            with self.assertRaises(ValueError):
                validate_s2_trace(bad)

    def test_history_is_append_only_and_duplicate_trials_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run"
            row = consistency.Result("test", "case", "impl", "original", "stale", "current")
            with self.assertRaises(ValueError):
                consistency.save(path, [row, row], {})
            sources = {"bench/local.py": b"print('measured version')\n"}
            consistency.save(path, [row], {}, sources)
            with ZipFile(path / "source.zip") as archive:
                self.assertEqual(archive.read("bench/local.py"), sources["bench/local.py"])
            original = (path / "observations.csv").read_bytes()
            with self.assertRaises(FileExistsError):
                consistency.save(path, [row], {})
            self.assertEqual(original, (path / "observations.csv").read_bytes())
