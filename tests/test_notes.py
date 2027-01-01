"""Persistent note holders: recorded read sets, publish-time flags, GC pinning, and hooks."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from rtxn import gc, hooks, notes
from rtxn.cli import inspect_status, resolve_target
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.deps import DELTA, FULL, DependencyTracker, StaleDep
from rtxn.env import Environment, bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo
from rtxn.store import is_postgres

SEED: dict[str, str] = {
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
    for task in (
        "note_task",
        "rerun",
        "unrelated",
        "eval",
        "fix_note",
        "bump_btree",
        "new_gemini_note",
        "edit_readme",
    ):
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

    @contextmanager
    def _registered_views(self, views: dict[str, list[str]]) -> Iterator[Environment]:
        seed = {path: f"{path}\n" for path in views}
        env = bootstrap(self.root, {**SEED, **seed}, self.checks)
        try:
            for path, reads in views.items():
                notes.record_note(env, path, reads)
            self.assertEqual(notes.stale_notes(env), [])
            yield env
        finally:
            env.store.close()

    def _publish_results(self, env: Environment, text: str = UPDATED_RESULTS) -> None:
        writer = Session(env, Coordinator(env, REACTIVE), "A")
        writer.begin("rerun")
        writer.write("results.csv", text)
        self.assertEqual(writer.commit().status, "PUBLISHED")

    def test_stale_notes_follow_registered_chain_and_clear_on_revert(self) -> None:
        chain = {"facts": ["results.csv"], "report": ["facts"], "brief": ["report"]}
        with self._registered_views({**chain, "other": ["README.md"]}) as env:
            self._publish_results(env)
            with self.subTest("only results.csv changed"):
                self.assertCountEqual([n.path for n in notes.stale_notes(env)], chain)
            self._publish_results(env, SEED["results.csv"])
            self.assertEqual(notes.stale_notes(env), [])

    def test_stale_notes_deduplicate_diamond_with_cycle(self) -> None:
        views = {
            "base": ["results.csv", "join"],
            "left": ["base"],
            "right": ["base"],
            "join": ["left", "right"],
        }
        with self._registered_views(views) as env:
            self._publish_results(env)
            flagged = notes.stale_notes(env)
            self.assertCountEqual([n.path for n in flagged], views)
            for note in flagged:
                self.assertEqual([d.target for d in note.deltas], ["results.csv"], note.path)

    def test_stale_notes_clear_on_upstream_reregistration(self) -> None:
        views = {"facts": ["results.csv"], "report": ["facts"]}
        with self._registered_views(views) as env:
            self._publish_results(env)
            with self.subTest("before re-registration"):
                self.assertCountEqual([n.path for n in notes.stale_notes(env)], views)
            notes.record_note(env, "facts", ["results.csv"], snapshot=env.repo.resolve(MAIN_REF))
            self.assertEqual(notes.stale_notes(env), [])

    def test_concurrent_registration_enters_the_next_scan_without_blocking(self) -> None:
        with self._registered_views({"facts": ["results.csv"]}) as env:
            self._publish_results(env)
            writer = open_environment(self.root, self.checks)
            original = env.tracker.stale

            def register(conn: Any, txn: str, head: str) -> list[StaleDep]:
                deps = original(conn, txn, head)
                notes.record_note(writer, "abstract.tex", ["facts"])
                return deps

            with writer.store, mock.patch.object(env.tracker, "stale", register):
                if is_postgres(writer.db_path):
                    writer.store.conn.execute("SET lock_timeout='1s'")
                else:
                    writer.store.conn.execute("PRAGMA busy_timeout=500")
                self.assertEqual([n.path for n in notes.stale_notes(env)], ["facts"])
            self.assertCountEqual(
                [n.path for n in notes.stale_notes(env)], ["facts", "abstract.tex"]
            )

    def test_status_checks_historical_pins_even_without_a_notification(self) -> None:
        with self._registered_views({}) as env:
            initial = env.repo.resolve(MAIN_REF)
            self._publish_results(env)
            notes.record_note(env, "abstract.tex", ["results.csv"], snapshot=initial)
            with env.store.tx() as conn:
                deleted = conn.execute(
                    "DELETE FROM notification WHERE txn=?", (notes.note_id("abstract.tex"),)
                )
                self.assertEqual(deleted.rowcount, 1)
            notes.record_note(env, "README.md", ["abstract.tex"])
            target = resolve_target(root=env.root)
            assert target is not None
            status = inspect_status(target)
            self.assertEqual(status["pending_notifications"], 0)
            self.assertCountEqual(
                [n["path"] for n in status["notes"] if n["stale"]], ["abstract.tex", "README.md"]
            )
            notes.record_note(
                env, "abstract.tex", ["results.csv"], snapshot=env.repo.resolve(MAIN_REF)
            )
            self.assertFalse(any(n["stale"] for n in inspect_status(target)["notes"]))

    def test_late_registration_cannot_infer_c2_or_pin_another_revision(self) -> None:
        with self._registered_views({}) as env:
            earlier = env.repo.resolve(MAIN_REF)
            editor = Session(env, Coordinator(env, REACTIVE), "C")
            editor.begin("eval")
            editor.read("results.csv")
            editor.write("claim.tex", "2.1x")
            self._publish_results(env)
            editor.refresh()
            self.assertEqual(editor.commit().status, "PUBLISHED")
            for snap in (None, earlier, "main"):
                with self.subTest(snapshot=snap), self.assertRaises(ValueError):
                    notes.record_note(env, "claim.tex", ["results.csv"], snapshot=snap)
            self.assertIsNone(
                env.store.conn.execute(
                    "SELECT 1 FROM txn WHERE id=?", (notes.note_id("claim.tex"),)
                ).fetchone()
            )

    def test_declarations_require_normalized_output_paths(self) -> None:
        with self._registered_views({}) as env:
            editor = Session(env, Coordinator(env, REACTIVE), "C")
            for views in ("claim.tex", ("../claim.tex",), ("",), ("tests/test_report.py",)):
                with self.subTest(views=views), self.assertRaises(ValueError):
                    editor.begin("eval", views=views)
            self.assertIsNone(editor.txn)

    def test_registration_after_head_capture_is_not_mixed_into_the_scan(self) -> None:
        with self._registered_views({}) as env:
            initial = env.repo.resolve(MAIN_REF)
            self._publish_results(env)
            writer = open_environment(self.root, self.checks)
            original = Repo.resolve

            def register(repo: Repo, ref: str) -> str:
                current = original(repo, ref)
                if repo is env.repo:
                    notes.record_note(writer, "abstract.tex", ["results.csv"], snapshot=initial)
                return current

            with writer.store, mock.patch.object(Repo, "resolve", register):
                self.assertEqual(notes.stale_notes(env), [])
            self.assertEqual([n.path for n in notes.stale_notes(env)], ["abstract.tex"])

    def test_read_of_tentative_parent_survives_another_write(self) -> None:
        with self._registered_views({"facts": ["results.csv"], "brief": []}) as env:
            agent = Session(env, Coordinator(env, REACTIVE), "A")
            agent.begin("note_task")
            agent.write("facts", "claim")
            agent.write("brief", agent.read("facts"))
            agent.write("facts", "claim\n")
            self.assertEqual(agent.commit().status, "PUBLISHED")
            self._publish_results(env)
            self.assertEqual(
                {n.path: n.via for n in notes.stale_notes(env)}, {"facts": None, "brief": "facts"}
            )

    def test_projected_parent_remains_an_input_after_cowrite(self) -> None:
        with self._registered_views({"facts.csv": ["results.csv"]}) as env:
            agent = Session(env, Coordinator(env, REACTIVE), "A")
            agent.begin("note_task")
            agent.write("facts.csv", "key,value\nours,100\n")
            self.assertEqual(agent.commit().status, "PUBLISHED")
            agent.begin("note_task")
            agent.read("facts.csv", projection="csv:ours")
            agent.write("AGENTS.md", "ours: 100")
            self.assertEqual(agent.commit().status, "PUBLISHED")
            agent.begin("note_task")
            agent.write("facts.csv", "key,value\nours,100\nother,50\n")
            agent.write("AGENTS.md", "# ours: 100")
            self.assertEqual(agent.commit().status, "PUBLISHED")
            self._publish_results(env)
            self.assertCountEqual(
                [n.path for n in notes.stale_notes(env)], ["facts.csv", "AGENTS.md"]
            )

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

            # Deleting a tracked note in a published tree removes its holder.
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

    def test_failed_input_edit_after_identical_note_write_preserves_warning(self) -> None:
        env = bootstrap(self.root, {**SEED, "AGENTS.md": STALE_NOTE}, self.checks)
        with env.store:
            notes.record_note(env, "AGENTS.md", ["results.csv"])
            self._publish_results(env)
            self.assertEqual([n.path for n in notes.stale_notes(env)], ["AGENTS.md"])

            editor = Session(env, Coordinator(env, REACTIVE), "B")
            editor.begin("fix_note")
            editor.write("AGENTS.md", STALE_NOTE)
            with self.assertRaisesRegex(ValueError, "anchor"):
                editor.edit("results.csv", "btree,210", "btree,120")
            self.assertEqual(editor.commit().status, "PUBLISHED")

            flagged = notes.stale_notes(env)
            self.assertEqual([n.path for n in flagged], ["AGENTS.md"])
            self.assertEqual([d.target for d in flagged[0].deltas], ["results.csv"])
            self.assertIn("-btree,210", flagged[0].deltas[0].diff)

    def test_partial_note_refresh_preserves_stale_row_b_when_row_a_reverts(self) -> None:
        env = bootstrap(self.root, {"results.csv": "k,v\na,1\nb,2\n"}, self.checks)
        with env.store:
            editor = Session(env, Coordinator(env, REACTIVE), "B")
            editor.begin("note_task")
            editor.read("results.csv", projection="csv:k=b")
            editor.write("AGENTS.md", "b = 2\n")
            self.assertEqual(editor.commit().status, "PUBLISHED")

            changed_b = "k,v\na,1\nb,3\n"
            self._publish_results(env, changed_b)
            self.assertEqual([n.path for n in notes.stale_notes(env)], ["AGENTS.md"])

            editor.begin("fix_note")
            editor.read("results.csv", projection="csv:k=a")
            editor.write("AGENTS.md", editor.read("AGENTS.md") + "a = 1\n")
            self._publish_results(env, "k,v\na,4\nb,3\n")
            self.assertEqual([d.target for d in editor.refresh().deltas], ["results.csv"])
            self.assertEqual(editor.commit().status, "PUBLISHED")

            self._publish_results(env, changed_b)  # Revert only a; b is still stale.
            flagged = notes.stale_notes(env)
            self.assertEqual([n.path for n in flagged], ["AGENTS.md"])
            self.assertEqual([d.target for d in flagged[0].deltas], ["results.csv"])
            self.assertIn("-b,2", flagged[0].deltas[0].diff)
            self.assertIn("+b,3", flagged[0].deltas[0].diff)

    def test_rewritten_row_supersedes_its_previous_projection(self) -> None:
        env = bootstrap(self.root, {"results.csv": "k,v\na,1\nb,1\n"}, self.checks)
        with env.store:
            editor = Session(env, Coordinator(env, REACTIVE), "B")
            editor.begin("note_task")
            editor.write("AGENTS.md", editor.read("results.csv", projection="csv:k=b"))
            self.assertEqual(editor.commit().status, "PUBLISHED")
            self._publish_results(env, "k,v\na,1\nb,2\n")
            editor.begin("fix_note")
            editor.write("AGENTS.md", editor.read("results.csv", projection="csv:k=b"))
            self._publish_results(env, "k,v\na,1\nb,3\n")
            editor.refresh()
            self.assertEqual(editor.commit().status, "PUBLISHED")
            self.assertEqual([n.path for n in notes.stale_notes(env)], ["AGENTS.md"])
            self._publish_results(env, "k,v\na,1\nb,2\n")
            self.assertEqual(notes.stale_notes(env), [])
            self._publish_results(env, "k,v\na,4\nb,2\n")
            self.assertEqual(notes.stale_notes(env), [])

    def test_declared_report_tracks_row_b_after_csv_key_fallback_and_restore(self) -> None:
        original = "k,v\na,1\nb,2\n"
        env = bootstrap(self.root, {"results.csv": original}, self.checks)
        with env.store:
            editor = Session(env, Coordinator(env, REACTIVE), "B")
            editor.begin("eval", views=("report.md",))
            row_b = editor.read("results.csv", projection="csv:k=b")
            editor.write("report.md", row_b)

            self._publish_results(env, "key,v\na,1\nb,2\n")  # No k column: whole-file fallback.
            self.assertEqual([d.target for d in editor.refresh().deltas], ["results.csv"])
            self._publish_results(env, original)
            self.assertEqual([d.target for d in editor.refresh().deltas], ["results.csv"])
            self.assertEqual(editor.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])

            self._publish_results(env, "k,v\na,1\nb,3\n")
            flagged = notes.stale_notes(env)
            self.assertEqual([n.path for n in flagged], ["report.md"])
            self.assertEqual([d.target for d in flagged[0].deltas], ["results.csv"])
            self.assertIn("-b,2", flagged[0].deltas[0].diff)
            self.assertIn("+b,3", flagged[0].deltas[0].diff)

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

            # Even if Session D2 read results.csv BEFORE A's update and then called refresh()
            # without rereading results.csv before editing AGENTS.md (or failed an edit after
            # rereading), the stale warning stays!
            a2 = Session(env, coord, "A")
            d2 = Session(env, coord, "D")
            a2.begin("rerun")
            d2.begin("unrelated")
            d2.read("results.csv")
            d2.write("AGENTS.md", FRESH_NOTE + "\n- Style: follow PEP 8 and ruff.\n")
            a2.write("results.csv", "index,us_per_query\nbtree,110\nours,100\n")
            self.assertEqual(a2.commit().status, "PUBLISHED")
            self.assertEqual(len(notes.stale_notes(env)), 1)
            d2.refresh()
            d2.read("results.csv")
            with self.assertRaises(ValueError):
                d2.edit("AGENTS.md", "nonexistent-anchor", "replacement")
            self.assertEqual(d2.commit().status, "PUBLISHED")
            self.assertEqual(len(notes.stale_notes(env)), 1)

            # Rereading whole-file results.csv AFTER refresh() and BEFORE write clears flag.
            a3 = Session(env, coord, "A")
            c2 = Session(env, coord, "C")
            a3.begin("rerun")
            c2.begin("fix_note")
            c2.read("results.csv")
            a3.write("results.csv", "index,us_per_query\nbtree,105\nours,100\n")
            self.assertEqual(a3.commit().status, "PUBLISHED")
            c2.refresh()
            c2.search("btree")
            c2.read("results.csv")
            c2.write("AGENTS.md", "# Project Notes\n- B-tree 105 us (1.05x).\n")
            self.assertEqual(c2.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])

            # Projection-backed note CLAUDE.md refreshed & reread with spaced col=val clears flag.
            notes.remove_note(env, "AGENTS.md")
            p_init = Session(env, coord, "B")
            p_init.begin("note_task")
            p_init.read("results.csv", projection="csv:index=btree")
            p_init.write("CLAUDE.md", "# Claude Notes\n- B-tree 105 us.\n")
            self.assertEqual(p_init.commit().status, "PUBLISHED")

            a4 = Session(env, coord, "A")
            c3 = Session(env, coord, "C")
            a4.begin("rerun")
            c3.begin("fix_note")
            c3.read("results.csv", projection="csv: index = btree ")
            a4.write("results.csv", "index,us_per_query\nbtree,102\nours,100\n")
            self.assertEqual(a4.commit().status, "PUBLISHED")
            self.assertEqual([n.path for n in notes.stale_notes(env)], ["CLAUDE.md"])
            c3.refresh()
            c3.read("results.csv", projection="CSV : index = btree ")
            c3.write("CLAUDE.md", "# Claude Notes\n- B-tree 102 us.\n")
            self.assertEqual(c3.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])
            notes.remove_note(env, "CLAUDE.md")

            # Brand-new note (GEMINI.md) written before refresh() from invalidated + unconflicted
            # sources and published without post-refresh reread seeds the stale notification AND
            # preserves the unconflicted dependency.
            a5 = Session(env, coord, "A")
            d1 = Session(env, coord, "D")
            a5.begin("bump_btree")
            d1.begin("new_gemini_note")
            d1.read("results.csv")
            d1.read("README.md")
            d1.write("GEMINI.md", "# Gemini Notes\n- B-tree 102 us; see README.\n")
            a5.write("results.csv", "index,us_per_query\nbtree,99\nours,100\n")
            self.assertEqual(a5.commit().status, "PUBLISHED")
            d1.refresh()
            self.assertEqual(d1.commit().status, "PUBLISHED")
            stale_by_path = {n.path: [x.target for x in n.deltas] for n in notes.stale_notes(env)}
            self.assertEqual(stale_by_path.get("GEMINI.md"), ["results.csv"])
            # Unconflicted README.md read before refresh() remains pinned on note:GEMINI.md!
            a6 = Session(env, coord, "A")
            a6.begin("edit_readme")
            a6.write("README.md", "# Updated README\n")
            self.assertEqual(a6.commit().status, "PUBLISHED")
            stale_by_path2 = {
                n.path: sorted(x.target for x in n.deltas) for n in notes.stale_notes(env)
            }
            self.assertEqual(stale_by_path2.get("GEMINI.md"), ["README.md", "results.csv"])

            # Multi-refresh: reread+rewrite after refresh #1 stays fresh across unrelated refresh #2
            d2 = Session(env, coord, "D")
            a7 = Session(env, coord, "A")
            a8 = Session(env, coord, "C")
            d2.begin("fix_note")
            a7.begin("bump_btree")
            a8.begin("unrelated")
            d2.read("results.csv")
            d2.read("README.md")
            a7.write("results.csv", "index,us_per_query\nbtree,95\nours,100\n")
            self.assertEqual(a7.commit().status, "PUBLISHED")
            d2.refresh()  # refresh #1 delivers results.csv
            d2.read("results.csv")
            d2.write("GEMINI.md", "# Gemini Notes\n- B-tree 95 us; see Updated README.\n")
            a8.write("users.py", "# unrelated\n")
            self.assertEqual(a8.commit().status, "PUBLISHED")
            d2.refresh()  # refresh #2 for unrelated commit must not drop reread of results.csv
            self.assertEqual(d2.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])

            # Multi-refresh revert on SAME target: reread at S_mid then reverted to S_old
            # without post-refresh #2 reread MUST still flag stale note!
            notes.remove_note(env, "GEMINI.md")
            d3 = Session(env, coord, "D")
            a9 = Session(env, coord, "A")
            a10 = Session(env, coord, "C")
            d3.begin("fix_note")
            a9.begin("bump_btree")
            d3.read("results.csv")  # pre-refresh #1 whole-file read at btree=95
            a9.write("results.csv", "index,us_per_query\nbtree,90\nours,100\n")
            self.assertEqual(a9.commit().status, "PUBLISHED")
            d3.refresh()  # refresh #1: btree changed (95->90), ours unchanged
            d3.read("results.csv", projection="csv:index=btree")
            d3.write("GEMINI.md", "# Gemini Notes\n- B-tree 90 us, ours 100 us.\n")
            a10.begin("rerun")
            a10.write("results.csv", "index,us_per_query\nbtree,95\nours,100\n")
            self.assertEqual(a10.commit().status, "PUBLISHED")
            d3.refresh()  # refresh #2: reverted back to 95 without reread!
            self.assertEqual(d3.commit().status, "PUBLISHED")
            self.assertEqual([n.path for n in notes.stale_notes(env)], ["GEMINI.md"])

            # Repairing projection-backed note via multi-projection (unchanged csv:ours kept)
            # + equivalent col0 query (csv:index=btree subsumes csv:btree)
            notes.remove_note(env, "GEMINI.md")
            p_gem = Session(env, coord, "B")
            p_gem.begin("note_task")
            p_gem.read("results.csv", projection="csv:btree")
            p_gem.read("results.csv", projection="csv:ours")
            p_gem.write("GEMINI.md", "# Gemini Notes\n- B-tree 95 us, ours 100 us.\n")
            self.assertEqual(p_gem.commit().status, "PUBLISHED")

            d4 = Session(env, coord, "D")
            a11 = Session(env, coord, "A")
            d4.begin("fix_note")
            a11.begin("bump_btree")
            d4.read("results.csv", projection="csv:btree")
            d4.read("results.csv", projection="csv:ours")
            a11.write("results.csv", "index,us_per_query\nbtree,88\nours,100\n")
            self.assertEqual(a11.commit().status, "PUBLISHED")
            d4.refresh()
            # Only btree reread via col0=val; unchanged csv:ours stays fresh without reread
            d4.read("results.csv", projection="csv:index=btree")
            d4.write("GEMINI.md", "# Gemini Notes\n- B-tree 88 us, ours 100 us.\n")
            self.assertEqual(d4.commit().status, "PUBLISHED")
            self.assertEqual(notes.stale_notes(env), [])
            # Malformed/NUL or padded CSV headers fail closed without crashing subsumption
            self.assertEqual(
                notes._subsumed_projection_queries(["csv:btree"], "csv:index=btree", "a\x00b\n"),
                [],
            )
            self.assertEqual(
                notes._subsumed_projection_queries(
                    ["csv:btree"], "csv:index=btree", '" index ",index\nbtree,x\n'
                ),
                [],
            )

            # Explicit C1 (refreshed=0) vs C2 (refreshed>=1) database tier column on txn
            c1_rows = env.store.conn.execute(
                "SELECT id, refreshed FROM txn WHERE state='COMMITTED' ORDER BY id"
            ).fetchall()
            tiers = {str(r["id"]): int(r["refreshed"]) for r in c1_rows}
            self.assertTrue(any(v == 0 for v in tiers.values()))
            self.assertTrue(any(v >= 2 for v in tiers.values()))

            # ABA repeated notification (r0 -> r1 [delivered] -> r0 [delivered] -> r1)
            # must NOT be dropped for either an active session or a pinned NOTE holder!
            aba_reader = Session(env, coord, "B")
            aba_reader.begin("eval")
            aba_reader.read("results.csv")
            w1 = Session(env, coord, "A")
            w1.begin("bump_btree")
            w1.write("results.csv", "index,us_per_query\nbtree,77\nours,100\n")
            self.assertEqual(w1.commit().status, "PUBLISHED")
            self.assertEqual(len(aba_reader.refresh().deltas), 1)
            self.assertEqual([n.path for n in notes.stale_notes(env)], ["GEMINI.md"])

            w2 = Session(env, coord, "A")
            w2.begin("bump_btree")
            w2.write("results.csv", "index,us_per_query\nbtree,88\nours,100\n")
            self.assertEqual(w2.commit().status, "PUBLISHED")
            self.assertEqual(len(aba_reader.refresh().deltas), 1)
            self.assertEqual(notes.stale_notes(env), [])

            w3 = Session(env, coord, "A")
            w3.begin("bump_btree")
            w3.write("results.csv", "index,us_per_query\nbtree,77\nours,100\n")
            self.assertEqual(w3.commit().status, "PUBLISHED")
            self.assertEqual(aba_reader.pending(), 1)
            self.assertEqual(len(aba_reader.refresh().deltas), 1)
            flagged_aba = notes.stale_notes(env)
            self.assertEqual([n.path for n in flagged_aba], ["GEMINI.md"])
            aba_reader.abort()

            # Second refresh() preserves write_set.conflict=1 until resolved by write/edit
            conf_sess = Session(env, coord, "B")
            conf_sess.begin("eval")
            conf_sess.write("README.md", "# Line 1 from B\n\nBody\n")
            cw1 = Session(env, coord, "A")
            cw1.begin("edit_readme")
            cw1.write("README.md", "# Line 1 from A1\n\nBody\n\nFooter v1\n")
            self.assertEqual(cw1.commit().status, "PUBLISHED")
            rep1 = conf_sess.refresh()
            self.assertEqual(rep1.conflicts, ("README.md",))
            cw2 = Session(env, coord, "A")
            cw2.begin("edit_readme")
            cw2.write("README.md", "# Line 1 from A1\n\nBody\n\nFooter v2\n")
            self.assertEqual(cw2.commit().status, "PUBLISHED")
            rep2 = conf_sess.refresh()
            self.assertEqual(rep2.conflicts, ("README.md",))
            self.assertEqual(conf_sess.commit().status, "CONFLICT")
            conf_sess.abort()

            # Refreshed C2 note write matching a recorded search("btree") must not self-flag
            notes.remove_note(env, "GEMINI.md")
            sc_b = Session(env, coord, "B")
            sc_a = Session(env, coord, "A")
            sc_b.begin("fix_note")
            sc_a.begin("bump_btree")
            sc_b.search("btree")
            sc_a.write("results.csv", "index,us_per_query\nbtree,72\nours,100\n")
            self.assertEqual(sc_a.commit().status, "PUBLISHED")
            sc_b.refresh()
            sc_b.search("btree")
            sc_b.read("results.csv")
            sc_b.write("GEMINI.md", "# Notes\n- btree is 72 us.\n")
            self.assertEqual(sc_b.commit().status, "PUBLISHED")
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
