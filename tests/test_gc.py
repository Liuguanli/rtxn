"""Garbage collection deletes only what no protocol step reads again.

A commits and C aborts while B is still active. Collection must remove A's and
C's records, worktrees, and logged calls (after archiving them), and leave B able
to be notified, refresh, and publish under A's hidden tests.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from rtxn.coordinator import REACTIVE, Coordinator, SimulatedCrash
from rtxn.env import bootstrap
from rtxn.gateway import ProtocolError, Session
from rtxn import gc

SEED = {"data.csv": "order,usd\n1,100\n2,200\n", "results.md": "Total sales: USD 300\n"}
HIDDEN = {
    "task_a.py": "import unittest\n\n\nclass A(unittest.TestCase):\n"
                 "    def test_results(self):\n"
                 "        self.assertIn('600', open('results.md').read())\n",
    "task_b.py": "import unittest\n\n\nclass B(unittest.TestCase):\n"
                 "    def test_analysis(self):\n"
                 "        self.assertTrue(open('analysis.md').read())\n",
    "task_c.py": "import unittest\n\n\nclass C(unittest.TestCase):\n"
                 "    def test_nothing(self):\n        pass\n",
    "task_d.py": "import unittest\n\n\nclass D(unittest.TestCase):\n"
                 "    def test_nothing(self):\n        pass\n",
}
A_DATA = "order,usd\n1,100\n2,200\n3,300\n"


class GcTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="rtxn-gc-")
        acceptance = os.path.join(self.root, "acceptance")
        os.makedirs(acceptance)
        for name, body in HIDDEN.items():
            with open(os.path.join(acceptance, name), "w", encoding="utf-8") as handle:
                handle.write(body)
        self.env = bootstrap(os.path.join(self.root, "env"), SEED, acceptance)
        self.coord = Coordinator(self.env, REACTIVE)

    def tearDown(self) -> None:
        self.env.store.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def session(self, agent: str) -> Session:
        return Session(self.env, self.coord, agent)

    def rows(self, table: str, txn: str) -> int:
        return self.env.store.conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE txn=?", (txn,)).fetchone()[0]

    def finish_a_and_c(self) -> Session:
        a, b, c = self.session("A"), self.session("B"), self.session("C")
        a.begin("a"); b.begin("b"); c.begin("c")
        b.read("data.csv")
        b.search("Total sales:")
        b.write("analysis.md", "Total sales: USD 300.\n")
        c.read("data.csv")
        c.write("results.md", "draft\n")
        c.abort()
        a.read("data.csv")
        a.write("data.csv", A_DATA)
        a.write("results.md", "Total sales: USD 600\n")
        self.assertEqual(a.commit().status, "PUBLISHED")
        return b

    def test_collects_finished_transactions_only(self) -> None:
        b = self.finish_a_and_c()
        workspaces = {t: self.env.store.conn.execute(
            "SELECT workspace FROM txn WHERE id=?", (t,)).fetchone()[0] for t in ("A1", "B1", "C1")}
        b_log = self.rows("event_log", "B1")
        before = self.env.store.conn.execute(
            "SELECT * FROM event_log WHERE txn IS NULL OR txn IN ('A1','C1') ORDER BY seq").fetchall()

        report = gc.collect(self.env)

        self.assertFalse(report.skipped)
        for table in gc.TABLES + ("publication", "event_log"):
            for txn in ("A1", "C1"):
                self.assertEqual(self.rows(table, txn), 0, (table, txn))
        self.assertEqual(self.rows("read_set", "B1"), 1)
        self.assertEqual(self.rows("predicate_read", "B1"), 1)
        self.assertEqual(self.rows("write_set", "B1"), 1)
        self.assertEqual(self.rows("event_log", "B1"), b_log)
        self.assertEqual(self.env.store.conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0], 3)
        self.assertFalse(os.path.exists(workspaces["A1"]))
        self.assertFalse(os.path.exists(workspaces["C1"]))
        self.assertTrue(os.path.isdir(workspaces["B1"]))
        archived = list(gc.read_archive(self.env.root))
        self.assertEqual([r["seq"] for r in archived], [r["seq"] for r in before])
        self.assertEqual([r["detail"] for r in archived], [r["detail"] for r in before])

        # B was notified before collection; it still repairs and publishes, and the
        # publication still runs A's hidden tests.
        self.assertEqual([d.target for d in b.notifications()], ["data.csv"])
        b.refresh()
        b.write("results.md", "Total sales: USD 300\n")  # breaks A's hidden test
        self.assertEqual(b.commit().status, "REJECTED")
        b.write("results.md", "Total sales: USD 600\n")
        b.write("analysis.md", "Total sales: USD 600.\n")
        outcome = b.commit()
        self.assertEqual(outcome.status, "PUBLISHED")
        self.assertIn("2/2 tests pass", outcome.detail)  # B's and A's hidden tests

        again = gc.collect(self.env)  # idempotent: only B's records are new garbage
        self.assertEqual((again.rows["read_set"], again.rows["predicate_read"],
                          again.rows["write_set"], again.rows["publication"]), (1, 1, 2, 1))
        self.assertEqual(sum(self.rows(t, "B1") for t in gc.TABLES), 0)
        self.assertEqual(gc.collect(self.env).rows["read_set"], 0)

    def test_active_dependency_still_detected_after_collection(self) -> None:
        a, b = self.session("A"), self.session("B")
        b.begin("b")
        b.read("data.csv")
        a.begin("a")
        a.write("results.md", "Total sales: USD 600\n")
        a.write("data.csv", A_DATA)
        gc.collect(self.env)  # nothing finished yet: B's and A's records stay
        self.assertEqual(self.rows("read_set", "B1"), 1)
        self.assertEqual(a.commit().status, "PUBLISHED")
        gc.collect(self.env)
        self.assertEqual(b.pending(), 1)
        b.write("analysis.md", "x\n")
        self.assertEqual(b.commit().status, "STALE")

    def test_finished_transaction_stays_finished(self) -> None:
        self.finish_a_and_c()
        gc.collect(self.env)
        zombie = Session(self.env, self.coord, "A", "A1")
        for call in (lambda: zombie.read("data.csv"), zombie.refresh,
                     lambda: zombie.write("x.md", "x\n"), zombie.commit):
            with self.assertRaises(ProtocolError):
                call()
            zombie.txn = "A1"
        state = self.env.store.conn.execute("SELECT state FROM txn WHERE id='A1'").fetchone()[0]
        self.assertEqual(state, "COMMITTED")
        self.assertEqual(self.rows("read_set", "A1"), 0)
        a = self.session("A")
        self.assertEqual(a.begin("a"), "A2")  # ids are never reused

    def test_skips_while_an_intent_awaits_recovery(self) -> None:
        a = Session(self.env, Coordinator(self.env, REACTIVE, crash_at="after_intent"), "A")
        a.begin("a")
        a.write("results.md", "Total sales: USD 600\n")
        with self.assertRaises(SimulatedCrash):
            a.commit()
        c = self.session("C")
        c.begin("c")
        c.read("data.csv")
        c.abort()
        report = gc.collect(self.env)
        self.assertTrue(report.skipped)
        self.assertEqual(self.rows("read_set", "C1"), 1)
        self.coord.recover()
        self.assertFalse(gc.collect(self.env).skipped)
        self.assertEqual(self.rows("read_set", "C1"), 0)
        self.assertEqual(self.rows("write_set", "A1"), 0)

    def test_dry_run_and_keep_log_delete_nothing_extra(self) -> None:
        self.finish_a_and_c()
        log = self.env.store.conn.execute("SELECT COUNT(*) FROM event_log").fetchone()[0]
        dry = gc.collect(self.env, dry_run=True)
        self.assertGreater(dry.rows["read_set"], 0)
        self.assertEqual(dry.worktrees, 2)
        self.assertEqual(self.rows("read_set", "A1"), 1)
        kept = gc.collect(self.env, keep_log=True)
        self.assertEqual(kept.rows["read_set"], dry.rows["read_set"])
        self.assertIsNone(kept.archive)
        self.assertGreaterEqual(
            self.env.store.conn.execute("SELECT COUNT(*) FROM event_log").fetchone()[0], log)

    def test_archive_duplicates_from_a_crash_are_read_once(self) -> None:
        self.finish_a_and_c()
        report = gc.collect(self.env)
        shutil.copy(report.archive, report.archive.replace(".jsonl", "-dup.jsonl"))
        seqs = [r["seq"] for r in gc.read_archive(self.env.root)]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertEqual(len(seqs), report.rows["event_log"])


if __name__ == "__main__":
    unittest.main()
