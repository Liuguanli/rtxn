"""Hand off an ordinary output's inputs to a persistent note holder."""

from __future__ import annotations

import argparse
import unittest
from unittest.mock import patch

from bench import handoff
from bench.consistency import contents, publish, workspace
from rtxn import gc, hooks, mcp_server, notes
from rtxn.coordinator import OCC, REACTIVE, Coordinator, SimulatedCrash
from rtxn.env import Environment, open_environment
from rtxn.gateway import ProtocolError, Session
from rtxn.gitstore import MAIN_REF, Repo
from rtxn.validator import ValidationReport

SOURCE, VIEW = "results.csv", "conclusion.tex"
SEED = {SOURCE: "v1\n"}
HOLDER = notes.note_id(VIEW)


def holders(env: Environment) -> dict[str, str]:
    return dict(env.store.conn.execute("SELECT id, snapshot FROM txn WHERE state='NOTE'"))


def change_source(env: Environment, text: str = "v2\n") -> None:
    writer = Session(env, Coordinator(env, REACTIVE), "P")
    writer.begin("P")
    writer.write(SOURCE, text)
    publish(writer)


class HandoffTests(unittest.TestCase):
    def draft(self, env: Environment, *, capture: bool = False) -> Session:
        txn = Session(env, Coordinator(env, REACTIVE), "C").begin("C", views=(VIEW,))
        self.assertEqual(holders(env), {})
        # Resume before the first write: the declaration must outlive the client.
        editor = Session(env, Coordinator(env, REACTIVE), "C", txn)
        text = "Result: " + editor.read(SOURCE)
        if capture:
            self.assertTrue(editor.capture(VIEW, text))
        else:
            editor.write(VIEW, text)
        self.assertEqual(holders(env), {})
        return editor

    def assert_pinned(self, env: Environment, publication: str) -> None:
        self.assertEqual(holders(env), {HOLDER: publication})
        pins = env.store.conn.execute("SELECT path, blob FROM read_set WHERE txn=?", (HOLDER,))
        self.assertEqual(dict(pins), {SOURCE: env.repo.blob_at(publication, SOURCE)})

    def assert_warns(self, env: Environment) -> None:
        # Pull can reconstruct a warning even if the publisher never queued it.
        with self.subTest(check="queue"):
            rows = env.store.conn.execute(
                "SELECT kind, target, delivered, old_value, new_value "
                "FROM notification WHERE txn=?",
                (HOLDER,),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            kind, path, delivered, old, new = rows[0]
            self.assertEqual((kind, path, delivered), ("file", SOURCE, 0))
            self.assertEqual((env.repo.get_blob(old), env.repo.get_blob(new)), ("v1\n", "v2\n"))
        with self.subTest(check="pull"):
            stale = notes.stale_notes(env)
            self.assertEqual([n.path for n in stale], [VIEW])
            self.assertEqual([d.target for d in stale[0].deltas], [SOURCE])
            self.assertIn("-v1\n+v2", notes.render_note_warnings(stale))

    def assert_publication(self, env: Environment) -> None:
        self.assertEqual(contents(env)[VIEW], "Result: v1\n")
        self.assert_pinned(env, env.repo.resolve(MAIN_REF))
        self.assertEqual(notes.stale_notes(env), [])
        self.assertEqual(gc.collect(env).rows["publication"], 1)
        change_source(env)
        self.assert_warns(env)

    def test_abort_or_discard_leaves_no_holder(self) -> None:
        for action in ("abort", "discard"):
            with self.subTest(action=action), workspace(SEED) as env:
                editor = self.draft(env)
                if action == "abort":
                    editor.abort()
                else:
                    editor.discard(VIEW)
                    editor.write("other.tex", "unrelated\n")
                    publish(editor)
                self.assertNotIn(VIEW, contents(env))
                self.assertEqual(holders(env), {})

    def test_publication_pins_declared_output_across_gc(self) -> None:
        for capture in (False, True):
            with self.subTest(capture=capture), workspace(SEED) as env:
                publish(self.draft(env, capture=capture))
                self.assert_publication(env)

    def test_discard_during_validation_cannot_publish_the_old_candidate(self) -> None:
        with workspace(SEED) as env:
            editor = self.draft(env)
            second = Session(env, Coordinator(env, REACTIVE), "C", editor.txn)
            validate = env.validator.validate

            def discard(repo: Repo, candidate: str, tasks: list[str]) -> ValidationReport:
                second.discard(VIEW)
                return validate(repo, candidate, tasks)

            with patch.object(env.validator, "validate", discard):
                self.assertEqual(editor.commit().status, "REJECTED")
            self.assertNotIn(VIEW, contents(env))
            self.assertEqual(holders(env), {})

    def test_registration_over_an_open_draft_requires_a_rewrite_after_refresh(self) -> None:
        with workspace(SEED) as env:
            editor = Session(env, Coordinator(env, REACTIVE), "C")
            editor.begin("C")
            editor.write(VIEW, editor.read(SOURCE))
            notes.record_note(env, VIEW, [SOURCE])
            change_source(env)
            editor.refresh()
            self.assertEqual(editor.commit().status, "REJECTED")
            self.assert_warns(env)
            editor.write(VIEW, editor.read(SOURCE))
            publish(editor)
            self.assertEqual(notes.stale_notes(env), [])

    def test_identical_c2_output_does_not_revert_to_git_content_history(self) -> None:
        with workspace({**SEED, VIEW: "same"}) as env:
            editor = Session(env, Coordinator(env, REACTIVE), "C")
            editor.begin("C", views=(VIEW,))
            editor.read(SOURCE)
            editor.write(VIEW, "same")
            change_source(env)
            editor.refresh()
            publish(editor)
            gc.collect(env)
            with self.assertRaises(ValueError):
                notes.record_note(env, VIEW, [SOURCE])
            self.assert_warns(env)

    def test_mcp_occ_retry_after_reconnect_keeps_the_declaration(self) -> None:
        with workspace(SEED) as env:
            editor = Session(env, Coordinator(env, OCC), "C")
            for name in ("old-note", "other-note"):
                notes.record_note(env, name, [SOURCE], agent="C")
            editor.begin("C")
            editor.abort()
            for name in ("old-note", "other-note"):
                notes.remove_note(env, name)
            editor.begin("C", views=(VIEW,))
            editor.write(VIEW, editor.read(SOURCE))
            change_source(env)
            self.assertEqual(editor.commit().status, "ABORTED")
            notes.record_note(env, "other-note", [SOURCE], agent="C")
            client = mcp_server.Server(env, mcp_server.open_session(env, OCC, "C"), "C")
            client._tool_begin()
            notes.remove_note(env, "other-note")
            client.session.write(VIEW, client.session.read(SOURCE))
            publish(client.session)
            self.assert_pinned(env, env.repo.resolve(MAIN_REF))

    def test_unchanged_registered_rewrite_does_not_lose_intermediate_read(self) -> None:
        with workspace({**SEED, VIEW: "same"}) as env:
            notes.record_note(env, VIEW, [SOURCE])
            change_source(env)
            editor = Session(env, Coordinator(env, REACTIVE), "C")
            editor.begin("C")
            editor.read(SOURCE)
            editor.write(VIEW, "same")
            change_source(env, SEED[SOURCE])
            editor.refresh()
            publish(editor)
            warning = notes.render_note_warnings(notes.stale_notes(env))
            self.assertIn("-v2\n+v1", warning)
            with self.assertRaises(ValueError):
                notes.record_note(env, VIEW, [SOURCE])

    def test_rewrite_replaces_an_already_stale_pin_and_notice(self) -> None:
        with workspace({**SEED, VIEW: "same"}) as env:
            notes.record_note(env, VIEW, [SOURCE])
            change_source(env)
            editor = Session(env, Coordinator(env, REACTIVE), "C")
            editor.begin("C")
            editor.read(SOURCE)
            editor.write(VIEW, "same")
            change_source(env, "v3\n")
            editor.refresh()
            publish(editor)
            old = env.store.conn.execute(
                "SELECT old_value FROM notification WHERE txn=?", (HOLDER,)
            ).fetchone()[0]
            self.assertEqual(env.repo.get_blob(old), "v2\n")
            change_source(env, SEED[SOURCE])
            self.assertIn("-v2\n+v1", notes.render_note_warnings(notes.stale_notes(env)))

    def test_probe_does_not_credit_a_dropped_intent(self) -> None:
        with patch.object(Coordinator, "recover", side_effect=[["dropped"], []]):
            with self.assertRaisesRegex(RuntimeError, "Expected publication"):
                handoff.probe("declared", "after_intent")

    def test_pending_publication_is_frozen_and_recovers_once(self) -> None:
        for point in ("after_intent", "after_ref"):
            with self.subTest(point=point), workspace(SEED) as env:
                editor = self.draft(env)
                editor.coordinator.crash_at = point
                with self.assertRaises(SimulatedCrash):
                    editor.commit()
                self.assertEqual(VIEW in contents(env), point == "after_ref")
                fresh = open_environment(env.root, env.validator.acceptance_dir)
                with fresh.store:
                    coord = Coordinator(fresh, REACTIVE)
                    other = Session(fresh, coord, "P")
                    other.begin("P")
                    other.write(SOURCE, "v2\n")
                    self.assertEqual(other.commit().status, "PAUSED")
                    other.abort()
                    with self.assertRaises(RuntimeError):
                        notes.record_note(fresh, VIEW, [SOURCE])
                    resumed = Session(fresh, coord, "C", editor.txn)
                    self.assertRaises(ProtocolError, resumed.write, VIEW, "replacement")
                    self.assertRaises(ProtocolError, resumed.edit, VIEW, "v1", "v3")
                    self.assertRaises(ProtocolError, resumed.capture, VIEW, "replacement")
                    self.assertRaises(ProtocolError, resumed.discard, VIEW)
                    self.assertEqual(len(coord.recover()), 1)
                    self.assertEqual(coord.recover(), [])
                    self.assert_publication(fresh)

    def test_prompt_during_recovery_preserves_frozen_dependencies(self) -> None:
        with workspace(SEED) as env:
            editor = Session(env, Coordinator(env, REACTIVE, crash_at="after_ref"), "C")
            editor.begin("C", views=(VIEW,))
            change_source(env)
            editor.refresh()
            editor.write(VIEW, "draft")
            editor.write("extra", "one")
            with self.assertRaises(SimulatedCrash):
                editor.commit()
            opts = argparse.Namespace(agent="C", mode=REACTIVE, event="prompt", product="copilot")
            hooks.start(opts, env, {}, {}, {})
            coord = Coordinator(env, REACTIVE)
            coord.recover()
            other = Session(env, coord, "P")
            other.begin("P")
            other.write("extra", "two")
            publish(other)
            self.assertEqual([note.path for note in notes.stale_notes(env)], [VIEW])

    def test_identical_companion_write_after_draft_stays_pinned(self) -> None:
        with workspace({**SEED, "extra": "one"}) as env:
            editor = self.draft(env)
            editor.write("extra", "one")
            publish(editor)
            other = Session(env, Coordinator(env, REACTIVE), "P")
            other.begin("P")
            other.write("extra", "two")
            publish(other)
            self.assertEqual([n.path for n in notes.stale_notes(env)], [VIEW])

    def test_ignored_refresh_still_flags_the_original_input(self) -> None:
        for capture in (False, True):
            with self.subTest(capture=capture), workspace(SEED) as env:
                editor = self.draft(env, capture=capture)
                change_source(env)
                self.assertEqual(editor.commit().status, "STALE")
                self.assertEqual([d.target for d in editor.refresh().deltas], [SOURCE])
                publish(editor)  # No reread or rewrite.
                self.assert_warns(env)

    def test_late_registration_catches_up_from_the_c1_publication(self) -> None:
        for mode in ("implicit", "implicit_after_gc", "explicit"):
            with self.subTest(mode=mode), workspace(SEED) as env:
                editor = Session(env, Coordinator(env, REACTIVE), "C")
                editor.begin("C")
                editor.write(VIEW, "Result: " + editor.read(SOURCE))
                publish(editor)
                publication = env.repo.resolve(MAIN_REF)
                change_source(env, "interim\n")  # The output's publication is not HEAD's parent.
                change_source(env)
                self.assertEqual(holders(env), {})
                if mode == "implicit_after_gc":
                    self.assertEqual(gc.collect(env).rows["publication"], 3)
                if mode == "explicit":
                    notes.record_note(env, VIEW, [SOURCE], snapshot=publication)
                else:
                    notes.record_note(env, VIEW, [SOURCE])
                with self.subTest(check="pin"):
                    self.assert_pinned(env, publication)
                self.assert_warns(env)
