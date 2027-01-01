"""A stale observation is not a license to ignore an unverified edit."""

from __future__ import annotations

import unittest
from fractions import Fraction
from unittest.mock import patch

from bench.consistency import contents, publish, workspace
from rtxn import notes
from rtxn.cli import inspect_status, resolve_target
from rtxn.coordinator import REACTIVE, CheckedOutput, Coordinator, SimulatedCrash
from rtxn.env import Environment
from rtxn.gateway import ProtocolError, Session
from rtxn.gitstore import Repo
from rtxn.mcp_server import open_session
from rtxn.validator import ValidationReport


def ratio(text: str) -> str:
    a, b = map(int, text.split())
    return str(Fraction(a, b))


class CheckedOutputTests(unittest.TestCase):
    def draft(self, env: Environment) -> Session:
        check = CheckedOutput("claim", ("latencies",), ratio, "ratio-v1")
        editor = Session(env, Coordinator(env, REACTIVE, checks={"C": check}), "editor")
        editor.begin("C")
        editor.write("claim", ratio(editor.read("latencies")))
        return editor

    def update(self, env: Environment, path: str, value: str) -> None:
        other = Session(env, Coordinator(env, REACTIVE), "writer")
        other.begin("P")
        other.write(path, value)
        publish(other)

    def test_equal_derived_value_does_not_require_an_agent_retry(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            self.update(env, "latencies", "546 260")
            self.assertEqual(editor.commit().status, "PUBLISHED")
            self.assertEqual(contents(env)["claim"], "21/10")

    def test_refresh_does_not_certify_old_reasoning(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            self.update(env, "latencies", "273 78")
            self.assertEqual(editor.commit().status, "STALE")
            editor.refresh()
            self.assertEqual(editor.commit().status, "REJECTED")
            self.assertNotIn("claim", contents(env))
            editor.write("claim", ratio(editor.read("latencies")))
            self.assertEqual(editor.commit().status, "PUBLISHED")

    def test_delayed_stale_check_cannot_reopen_a_published_transaction(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            self.update(env, "latencies", "273 78")
            retry = Session(env, editor.coordinator, "editor", editor.txn)
            original = CheckedOutput.mismatch

            def delayed(
                check: CheckedOutput, repo: Repo, head: str, writes: dict[str, str]
            ) -> str | None:
                problem = original(check, repo, head, writes)
                with patch.object(CheckedOutput, "mismatch", original):
                    retry.refresh()
                    retry.write("claim", ratio(retry.read("latencies")))
                    publish(retry)
                return problem

            with patch.object(CheckedOutput, "mismatch", delayed):
                outcome = editor.commit()
            self.assertEqual(outcome.status, "REJECTED")
            self.assertIsNone(open_session(env, REACTIVE, "editor").txn)
            self.assertEqual(contents(env)["claim"], "7/2")

    def test_matching_output_never_bypasses_another_write_or_a_changed_base(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            editor.write("other", "unverified")
            self.assertEqual(editor.commit().status, "REJECTED")
            editor.discard("other")
            self.update(env, "claim", "another writer")
            self.assertEqual(editor.commit().status, "STALE")
            self.assertEqual(contents(env)["claim"], "another writer")

    def test_unchecked_input_remains_protected(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = Session(env, Coordinator(env, REACTIVE), "editor")
            editor.begin("C")
            editor.write("claim", ratio(editor.read("latencies")))
            self.update(env, "latencies", "546 260")
            self.assertEqual(editor.commit().status, "STALE")

    def test_resume_requires_the_original_rule(self) -> None:
        with workspace({"status": "old"}) as env:
            request = CheckedOutput.assignment("owner", "alice")
            editor = Session(env, Coordinator(env, REACTIVE, checks={"C": request}), "editor")
            txn = editor.begin("C")
            editor.write("owner", "bob")
            self.assertEqual(editor.commit().status, "REJECTED")
            self.assertEqual(open_session(env, REACTIVE, "editor").commit().status, "REJECTED")
            other = CheckedOutput.assignment("owner", "bob")
            wrong = Coordinator(env, REACTIVE, checks={"C": other})
            self.assertEqual(wrong.commit(txn).status, "REJECTED")
            self.assertNotIn("owner", contents(env))
            editor.write("owner", "alice")
            restored = CheckedOutput.assignment("owner", "alice")
            retry = Coordinator(env, REACTIVE, checks={"C": restored})
            self.assertEqual(retry.commit(txn).status, "PUBLISHED")

    def test_recovery_preserves_checked_tier_and_observed_version(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            txn = editor.txn
            self.update(env, "latencies", "546 260")
            target = resolve_target(root=env.root)
            assert target is not None
            self.assertEqual(inspect_status(target)["sessions"][0]["tier"], "CHECKED")
            editor.coordinator.crash_at = "after_intent"
            with self.assertRaises(SimulatedCrash):
                editor.commit()
            with self.assertRaises(ProtocolError):
                open_session(env, REACTIVE, "editor").discard("claim")
            # Registration must depend on the durable rule, not a surviving scratch row.
            with env.store.tx() as conn:
                conn.execute("DELETE FROM write_set WHERE txn=?", (txn,))
            with self.assertRaises(RuntimeError):
                notes.record_note(env, "claim", ["latencies"])
            self.assertEqual(len(Coordinator(env, REACTIVE).recover()), 1)
            self.assertEqual(contents(env)["claim"], "21/10")
            row = env.store.conn.execute(
                "SELECT t.output_rule, r.blob, p.old_oid, e.detail FROM txn t "
                "JOIN read_set r ON t.id=r.txn JOIN publication p ON t.id=p.txn "
                "JOIN event_log e ON t.id=e.txn WHERE t.id=? AND e.kind='output_check'",
                (txn,),
            ).fetchone()
            self.assertIn("latencies", row["output_rule"])
            self.assertEqual(env.repo.get_blob(row["blob"]), "273 130")
            self.assertIn(row["old_oid"], row["detail"])

    def test_checked_output_cannot_bypass_registered_provenance(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            check = CheckedOutput("claim", ("latencies",), ratio, "ratio-v1")
            editor = Session(env, Coordinator(env, REACTIVE, checks={"C": check}), "editor")
            with self.assertRaises(ValueError):
                editor.begin("C", views=("claim",))
            self.assertIsNone(editor.txn)
        with workspace({"latencies": "273 130"}) as env:
            check = CheckedOutput("AGENTS.md", ("latencies",), ratio, "ratio-v1")
            editor = Session(env, Coordinator(env, REACTIVE, checks={"C": check}), "editor")
            editor.begin("C")
            editor.write("AGENTS.md", "21/10")
            self.assertEqual(editor.commit().status, "REJECTED")
            self.assertNotIn("AGENTS.md", contents(env))
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            self.update(env, "latencies", "546 260")
            original = env.validator.validate

            def register(repo: Repo, commit: str, tasks: list[str]) -> ValidationReport:
                notes.record_note(env, "claim", ["latencies"])
                return original(repo, commit, tasks)

            with patch.object(env.validator, "validate", register):
                self.assertEqual(editor.commit().status, "REJECTED")
            self.assertNotIn("claim", contents(env))

    def test_check_failure_does_not_publish_or_disable_validation(self) -> None:
        def broken(text: str) -> str:
            raise RuntimeError("renderer offline")

        with workspace({"input": "1"}) as env:
            check = CheckedOutput("report", ("input",), broken, "broken-v1")
            editor = Session(env, Coordinator(env, REACTIVE, checks={"C": check}), "editor")
            editor.begin("C")
            editor.write("report", "1")
            self.assertEqual(editor.commit().status, "REJECTED")
            self.assertNotIn("report", contents(env))
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            self.update(env, "latencies", "546 260")
            fail = ValidationReport(False, 1, 1, "unrelated acceptance failure")
            with patch.object(env.validator, "validate", return_value=fail):
                self.assertEqual(editor.commit().status, "REJECTED")
            self.assertNotIn("claim", contents(env))

    def test_unparseable_data_and_changed_predicates_fail_closed(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            self.update(env, "latencies", "not numbers")
            self.assertEqual(editor.commit().status, "STALE")
            editor.refresh()
            self.assertEqual(editor.commit().status, "REJECTED")
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            editor.search("extra")
            self.update(env, "appendix", "extra")
            self.assertEqual(editor.commit().status, "STALE")

    def test_race_after_recomputation_revalidates_on_the_next_head(self) -> None:
        with workspace({"latencies": "273 130"}) as env:
            editor = self.draft(env)
            self.update(env, "latencies", "546 260")
            original = env.validator.validate

            def race(repo: Repo, commit: str, tasks: list[str]) -> ValidationReport:
                with patch.object(env.validator, "validate", original):
                    self.update(env, "latencies", "273 78")
                return original(repo, commit, tasks)

            with patch.object(env.validator, "validate", race):
                self.assertEqual(editor.commit().status, "STALE")
            self.assertNotIn("claim", contents(env))
