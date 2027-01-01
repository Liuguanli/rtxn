"""rtxn's shared-directory mode: two agents in one directory, driven through the hooks."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from typing import Any, Dict, List
from unittest.mock import patch

from rtxn import cli, shared
from rtxn.gitstore import git

SEED = {
    "README.md": "# Sales\n\nThe sales target is $500.\n",
    "data.csv": "order,amount\n1,100\n2,200\n",
    "source/orders.csv": "order,amount\n1,100\n2,200\n3,300\n",
    "results.md": "# Sales report\n\nTotal sales: $300\n",
    "tests/__init__.py": "",
    "tests/test_data.py": "import unittest\n\n\nclass Data(unittest.TestCase):\n"
                          "    def test_exists(self):\n"
                          "        self.assertTrue(open('data.csv').read())\n",
}
# B's hidden check: the analysis states the total of data.csv.
ANALYSIS_CHECK = """import csv
import unittest


class Analysis(unittest.TestCase):
    def test_total(self):
        with open("data.csv", newline="") as handle:
            total = sum(int(row["amount"]) for row in csv.DictReader(handle))
        with open("analysis.md", encoding="utf-8") as handle:
            self.assertIn(f"Total sales: ${total}", handle.read())
"""
PASS = "import unittest\n\n\nclass Ok(unittest.TestCase):\n    def test_ok(self):\n        pass\n"


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


class SharedDirectoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(self.tmp.name)
        self.ws, self.root = os.path.join(base, "ws"), os.path.join(base, "state")
        self.acceptance = os.path.join(base, "acceptance")
        git(["init", "-q", "-b", "main", self.ws])
        for path, content in SEED.items():
            _write(os.path.join(self.ws, path), content)
        git(["add", "-A"], cwd=self.ws)
        git(["commit", "-q", "-m", "S0"], cwd=self.ws)
        _write(os.path.join(self.ws, ".git", "info", "exclude"),
               ".github/hooks/\n__pycache__/\n*.pyc\n")
        _write(os.path.join(self.acceptance, "task_reload.py"), PASS)
        _write(os.path.join(self.acceptance, "task_analysis.py"), ANALYSIS_CHECK)
        shared.init(self.root, self.ws, [("A", "reload"), ("B", "analysis")])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_explicit_transaction_id_can_pause_and_resume(self) -> None:
        target = cli.resolve_target(root=self.root)
        assert target is not None
        for action, state in (("pause", "PAUSED"), ("resume", "ACTIVE")):
            cli.change_session_state(target, action, "T1-A", False)
            states = dict(self.rows("SELECT id, state FROM txn"))
            self.assertEqual(states, {"T1-A": state, "T2-B": "ACTIVE"})

    # helpers -----------------------------------------------------------------
    def hook(self, event: str, agent: str, tool: str = "", **args: Any) -> Dict[str, Any]:
        task = {"A": "reload", "B": "analysis"}[agent]
        payload = {"toolName": tool, "toolArgs": args, "toolResult": {"textResultForLlm": ""}}
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload) if tool else "")), \
                patch("sys.stdout", out):
            shared.main([event, "--root", self.root, "--workspace", self.ws, "--acceptance",
                         self.acceptance, "--agent", agent, "--task", task])
        return json.loads(out.getvalue())

    def edit(self, path: str, content: str) -> None:
        _write(os.path.join(self.ws, path), content)

    def rows(self, sql: str, *params: Any) -> List[sqlite3.Row]:
        conn = sqlite3.connect(os.path.join(self.root, shared.STORE_FILE))
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def figure1_until_a_reloads(self) -> None:
        """B reads the old data and writes its analysis; then A reloads the data."""
        self.assertEqual(self.hook("post", "B", "view", path=os.path.join(self.ws, "data.csv")), {})
        self.edit("analysis.md", "Total sales: $300\nStatus: below target\n")
        self.hook("post", "B", "create", path=os.path.join(self.ws, "analysis.md"))
        self.edit("data.csv", SEED["source/orders.csv"])
        self.edit("results.md", "# Sales report\n\nTotal sales: $600\n")
        self.assertEqual(self.hook("post", "A", "bash", command="cp source/orders.csv data.csv"),
                         {})

    # tests -------------------------------------------------------------------
    def test_a_change_to_a_file_the_agent_read_is_shown_on_its_next_tool_result(self) -> None:
        self.figure1_until_a_reloads()
        writes = {(r["txn"], r["path"]) for r in self.rows("SELECT * FROM write_set")}
        self.assertEqual(writes, {("T2-B", "analysis.md"), ("T1-A", "data.csv"),
                                  ("T1-A", "results.md")})
        [note] = self.rows("SELECT * FROM notification")
        self.assertEqual((note["txn"], note["cause"], note["target"], note["delivered"]),
                         ("T2-B", "T1-A", "data.csv", 0))
        self.assertEqual(self.rows("SELECT state FROM txn WHERE id='T2-B'")[0][0], "REPAIR")
        reply = self.hook("post", "B", "view", path=os.path.join(self.ws, "analysis.md"))
        context = reply["additionalContext"]
        self.assertIn("data.csv changed by agent A", context)
        self.assertIn("+3,300", context)
        self.assertEqual(self.rows("SELECT delivered FROM notification")[0][0], 1)
        self.assertEqual(self.rows("SELECT state FROM txn WHERE id='T2-B'")[0][0], "ACTIVE")

    def test_a_stop_waits_until_the_agent_was_shown_the_change(self) -> None:
        self.figure1_until_a_reloads()
        self.assertEqual(self.hook("stop", "A"), {})  # A's own checks pass: admitted
        first = self.hook("stop", "B")
        self.assertEqual(first["decision"], "block")
        self.assertIn("another agent changed files you used", first["reason"])
        self.assertIn("data.csv changed by agent A", first["reason"])
        self.edit("analysis.md", "Total sales: $600\nStatus: above target\n")
        self.assertEqual(self.hook("stop", "B"), {})
        states = {r["id"]: r["state"] for r in self.rows("SELECT id, state FROM txn")}
        self.assertEqual(states, {"T1-A": "COMMITTED", "T2-B": "COMMITTED"})
        self.assertEqual(len(self.rows("SELECT * FROM publication WHERE state='PUBLISHED'")), 2)

    def test_prompt_detects_idle_edits_without_crediting_the_reader(self) -> None:
        self.hook("post", "B", "view", path=os.path.join(self.ws, "data.csv"))
        for path, change in [
            ("source/orders.csv", "+3,300"),
            ("data.csv", "-3,300"),
            ("source/orders.csv", "+3,300"),
        ]:
            self.edit("data.csv", SEED[path])
            reply = self.hook("prompt", "B")
            self.assertIn(change, reply["additionalContext"])
            self.assertEqual(self.rows("SELECT path FROM write_set"), [])
            self.assertEqual(self.hook("post", "B", "bash", command="ls"), {})

    def test_prompt_drops_pending_notice_if_source_has_reverted(self) -> None:
        self.figure1_until_a_reloads()
        self.edit("data.csv", SEED["data.csv"])
        self.assertEqual(self.hook("prompt", "B"), {})
        pending = self.rows("SELECT txn, target FROM notification WHERE delivered=0")
        self.assertEqual([tuple(row) for row in pending], [("T1-A", "data.csv")])

    def test_reader_wakes_after_another_hook_scans_during_pause(self) -> None:
        self.hook("post", "B", "view", path=os.path.join(self.ws, "data.csv"))
        db = os.path.join(self.root, shared.STORE_FILE)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE txn SET state='PAUSED' WHERE id='T2-B'")
        self.edit("data.csv", SEED["source/orders.csv"])
        self.hook("post", "A", "edit", path=os.path.join(self.ws, "data.csv"))
        self.assertEqual(self.rows("SELECT state FROM txn WHERE id='T2-B'")[0][0], "PAUSED")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE txn SET state='ACTIVE' WHERE id='T2-B'")
        ctx = self.hook("prompt", "B")["additionalContext"]
        self.assertIn("changed by agent A", ctx)
        self.assertIn("+3,300", ctx)

    def test_failed_checks_block_the_stop(self) -> None:
        self.figure1_until_a_reloads()
        self.hook("post", "B", "view", path=os.path.join(self.ws, "data.csv"))  # sees the change
        blocked = self.hook("stop", "B")
        self.assertEqual(blocked["decision"], "block")
        self.assertIn("checks failed", blocked["reason"])
        self.edit("analysis.md", "Total sales: $600\nStatus: above target\n")
        self.assertEqual(self.hook("stop", "B"), {})

    def test_runtime_and_hook_files_are_not_writes(self) -> None:
        self.edit(".github/hooks/rtxn.json", "{}")
        self.edit("__pycache__/x.pyc", "x")
        self.hook("post", "A", "bash", command="python -m unittest")
        self.assertEqual(self.rows("SELECT * FROM write_set"), [])

    def test_an_agent_is_not_notified_of_its_own_change(self) -> None:
        self.hook("post", "A", "view", path=os.path.join(self.ws, "data.csv"))
        self.edit("data.csv", SEED["source/orders.csv"])
        self.assertEqual(self.hook("post", "A", "bash", command="cp source/orders.csv data.csv"),
                         {})
        self.assertEqual(self.rows("SELECT * FROM notification"), [])
        self.assertEqual(self.hook("stop", "A"), {})


if __name__ == "__main__":
    unittest.main()
