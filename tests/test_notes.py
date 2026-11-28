"""Persistent note holders: recorded read sets, publish-time flags, GC pinning, and hooks."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from typing import Dict
from unittest import mock

from rtxn import gc, hooks, notes
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.deps import DELTA, FULL, DependencyTracker
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF

SEED: Dict[str, str] = {
    "results.csv": "index,us_per_query\nbtree,210\nours,100\n",
    "abstract.tex": "Our index is 2.1x faster than a B-tree.\n",
    "README.md": "# Benchmark Project\n",
}
UPDATED_RESULTS = "index,us_per_query\nbtree,130\nours,100\n"
STALE_NOTE = (
    "# Project Notes\n"
    "Last verified: 2026-11-27 (commit S0)\n\n"
    "- `results.csv`: ours 100 us/query vs. B-tree 210 us/query (2.1x speedup).\n"
)
FRESH_NOTE = (
    "# Project Notes\n"
    "Last verified: 2026-11-28 (commit S2)\n\n"
    "- `results.csv`: ours 100 us/query vs. B-tree 130 us/query (1.3x speedup).\n"
)


def _write_checks(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    for task in ("note_task", "rerun", "unrelated", "eval", "fix_note"):
        with open(os.path.join(path, f"task_{task}.py"), "w", encoding="utf-8") as handle:
            handle.write("import unittest\nclass T(unittest.TestCase):\n"
                         "    def test_ok(self):\n        self.assertTrue(True)\n")
    return path


class TestNotes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self._tmp.name, "env")
        self.checks = _write_checks(os.path.join(self._tmp.name, "checks"))
        os.makedirs(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_note_recorded_at_commit_and_flagged_when_source_changes(self) -> None:
        env = bootstrap(self.root, SEED, self.checks)
        try:
            coord = Coordinator(env, REACTIVE)
            b = Session(env, coord, "B")
            b.begin("note_task")
            b.read("results.csv")
            b.write("AGENTS.md", STALE_NOTE)
            self.assertEqual(b.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])

            holder = notes.note_id("AGENTS.md")
            row = env.store.conn.execute("SELECT state FROM txn WHERE id=?", (holder,)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["state"], "NOTE")

            a = Session(env, coord, "A")
            a.begin("rerun")
            a.read("results.csv")
            a.write("results.csv", UPDATED_RESULTS)
            a.write("abstract.tex", "Our index is 1.3x faster than a B-tree.\n")
            outcome = a.commit()
            self.assertEqual(outcome.status, "PUBLISHED")

            flagged = notes.stale_notes(env)
            self.assertEqual(len(flagged), 1)
            self.assertEqual(flagged[0].path, "AGENTS.md")
            self.assertEqual([d.target for d in flagged[0].deltas], ["results.csv"])
            self.assertIn("-btree,210", flagged[0].deltas[0].diff)
            self.assertIn("+btree,130", flagged[0].deltas[0].diff)
        finally:
            env.store.close()

    def test_unrelated_commit_emits_no_note_flag(self) -> None:
        env = bootstrap(self.root, SEED, self.checks)
        try:
            coord = Coordinator(env, REACTIVE)
            b = Session(env, coord, "B")
            b.begin("note_task")
            b.read("results.csv")
            b.write("AGENTS.md", STALE_NOTE)
            self.assertEqual(b.commit().status, "PUBLISHED")

            a = Session(env, coord, "A")
            a.begin("unrelated")
            a.write("README.md", "# Benchmark Project\n\nUpdated formatting.\n")
            self.assertEqual(a.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])
        finally:
            env.store.close()

    def test_gc_keeps_note_dependencies_and_collects_finished_txns(self) -> None:
        env = bootstrap(self.root, SEED, self.checks)
        try:
            coord = Coordinator(env, REACTIVE)
            b = Session(env, coord, "B")
            b.begin("note_task")
            b.read("results.csv")
            b.write("AGENTS.md", STALE_NOTE)
            self.assertEqual(b.commit().status, "PUBLISHED")

            a = Session(env, coord, "A")
            a.begin("rerun")
            a.write("results.csv", UPDATED_RESULTS)
            self.assertEqual(a.commit().status, "PUBLISHED")

            report = gc.collect(env)
            self.assertGreater(report.rows["read_set"], 0)
            flagged = notes.stale_notes(env)
            self.assertEqual(len(flagged), 1)
            self.assertEqual(flagged[0].path, "AGENTS.md")
        finally:
            env.store.close()

    def test_rewriting_or_deleting_note_updates_or_clears_flag(self) -> None:
        env = bootstrap(self.root, SEED, self.checks)
        try:
            coord = Coordinator(env, REACTIVE)
            b = Session(env, coord, "B")
            b.begin("note_task")
            b.read("results.csv")
            b.write("AGENTS.md", STALE_NOTE)
            self.assertEqual(b.commit().status, "PUBLISHED")

            a = Session(env, coord, "A")
            a.begin("rerun")
            a.write("results.csv", UPDATED_RESULTS)
            self.assertEqual(a.commit().status, "PUBLISHED")
            self.assertEqual(len(notes.stale_notes(env)), 1)

            c = Session(env, coord, "C")
            c.begin("fix_note")
            c.read("results.csv")
            c.write("AGENTS.md", FRESH_NOTE)
            self.assertEqual(c.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])

            # Deleting a tracked note in a published tree removes its holder via sync_published_notes.
            old_head = env.repo.resolve(MAIN_REF)
            no_note_blobs = {p: oid for p, oid in env.repo.tree_map(old_head).items()
                             if p != "AGENTS.md"}
            del_oid = env.repo.build_commit(None, no_note_blobs, "remove AGENTS.md")
            with env.store.tx() as conn:
                notes.sync_published_notes(conn, env, "admin", old_head, del_oid)
            row = env.store.conn.execute(
                "SELECT id FROM txn WHERE id=?", (notes.note_id("AGENTS.md"),)).fetchone()
            self.assertIsNone(row)

            # .github/copilot-instructions.md is also writable as a tracked note path.
            e = Session(env, coord, "E")
            e.begin("note_task")
            e.read("results.csv")
            e.write(".github/copilot-instructions.md", FRESH_NOTE)
            self.assertEqual(e.commit().status, "PUBLISHED")
            row_ci = env.store.conn.execute(
                "SELECT state FROM txn WHERE id=?",
                (notes.note_id(".github/copilot-instructions.md"),),
            ).fetchone()
            self.assertIsNotNone(row_ci)
            self.assertEqual(row_ci["state"], "NOTE")
        finally:
            env.store.close()

    def test_session_start_hook_warns_with_diff_when_note_is_stale(self) -> None:
        env = bootstrap(self.root, dict(SEED, **{"AGENTS.md": STALE_NOTE}), self.checks)
        try:
            s0 = env.repo.resolve(MAIN_REF)
            notes.record_note(env, "AGENTS.md", ["results.csv"], snapshot=s0)
            coord = Coordinator(env, REACTIVE)
            a = Session(env, coord, "A")
            a.begin("rerun")
            a.write("results.csv", UPDATED_RESULTS)
            self.assertEqual(a.commit().status, "PUBLISHED")
            c = Session(env, coord, "C")
            c.begin("eval")
        finally:
            env.store.close()

        out = io.StringIO()
        argv = ["start", "--root", self.root, "--agent", "C", "--task", "eval",
                "--acceptance", self.checks]
        with mock.patch("sys.stdin", io.StringIO("{}")), mock.patch("sys.stdout", out):
            hooks.main(argv)
        reply = json.loads(out.getvalue())
        self.assertIn("additionalContext", reply)
        self.assertIn("AGENTS.md", reply["additionalContext"])
        self.assertIn("results.csv", reply["additionalContext"])
        self.assertIn("+btree,130", reply["additionalContext"])

        # Re-check on a second session before the note itself is updated: still warns!
        env2 = open_environment(self.root, self.checks)
        try:
            self.assertEqual(len(notes.stale_notes(env2)), 1)
        finally:
            env2.store.close()

    def test_partial_note_edit_preserves_unreread_stale_dependencies(self) -> None:
        env = bootstrap(self.root, SEED, self.checks)
        try:
            coord = Coordinator(env, REACTIVE)
            b = Session(env, coord, "B")
            b.begin("note_task")
            b.read("results.csv")
            b.write("AGENTS.md", STALE_NOTE)
            self.assertEqual(b.commit().status, "PUBLISHED")

            a = Session(env, coord, "A")
            a.begin("rerun")
            a.write("results.csv", UPDATED_RESULTS)
            self.assertEqual(a.commit().status, "PUBLISHED")
            self.assertEqual(len(notes.stale_notes(env)), 1)

            # Session D appends an unrelated rule to AGENTS.md without rereading results.csv:
            # the unresolved stale warning on results.csv must remain intact, while README.md
            # joins the note's dependency set.
            d = Session(env, coord, "D")
            d.begin("unrelated")
            d.read("AGENTS.md")
            d.read("README.md")
            d.write("AGENTS.md", STALE_NOTE + "\n- Style: follow PEP 8.\n")
            self.assertEqual(d.commit().status, "PUBLISHED")

            flagged = notes.stale_notes(env)
            self.assertEqual(len(flagged), 1)
            self.assertEqual([x.target for x in flagged[0].deltas], ["results.csv"])

            # Once Session C actually rereads results.csv and updates AGENTS.md, the flag clears.
            c = Session(env, coord, "C")
            c.begin("fix_note")
            c.read("results.csv")
            c.write("AGENTS.md", FRESH_NOTE + "\n- Style: follow PEP 8.\n")
            self.assertEqual(c.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])
        finally:
            env.store.close()

    def test_full_and_delta_strategies_agree_on_note_holders(self) -> None:
        env = bootstrap(self.root, dict(SEED, **{"AGENTS.md": STALE_NOTE}), self.checks)
        try:
            s0 = env.repo.resolve(MAIN_REF)
            notes.record_note(env, "AGENTS.md", ["results.csv"], snapshot=s0)
            coord = Coordinator(env, REACTIVE)
            a = Session(env, coord, "A")
            a.begin("rerun")
            a.write("results.csv", UPDATED_RESULTS)
            self.assertEqual(a.commit().status, "PUBLISHED")
            main = env.repo.resolve(MAIN_REF)
            holder = notes.note_id("AGENTS.md")
            full_deps = DependencyTracker(env.repo, FULL).stale(env.store.conn, holder, main)
            delta_deps = DependencyTracker(env.repo, DELTA).stale(env.store.conn, holder, main)
            self.assertEqual(full_deps, delta_deps)
            self.assertEqual(len(delta_deps), 1)
        finally:
            env.store.close()


if __name__ == "__main__":
    unittest.main()
