"""Agent-product hooks: native tool calls become reads, writes, and commits."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from pilot.native_tasks import ACCEPTANCE, SEED
from rtxn import hooks
from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF

TASKS = {"A": "reload", "B": "analysis"}
NEW_DATA = SEED["source/orders.csv"]
STALE = "# Analysis\n\nTotal sales: $300\nStatus: below target\n\nSales fell short.\n"
FIXED = "# Analysis\n\nTotal sales: $600\nStatus: above target\n\nSales beat the target.\n"


class Harness:
    """A bootstrapped environment with one open transaction (and worktree) per agent."""

    def __init__(self, root: str, mode: str, views: tuple[str, ...] = ()) -> None:
        self.root, self.mode = root, mode
        env = bootstrap(root, SEED, ACCEPTANCE)
        try:
            self.ws = {}
            for agent, task in TASKS.items():
                session = Session(env, Coordinator(env, mode), agent)
                session.begin(task, views=views if agent == "B" else ())
                self.ws[agent] = session.workspace
        finally:
            env.store.close()

    def hook(self, event: str, agent: str, payload: Optional[Dict[str, Any]] = None,
             *extra: str) -> Dict[str, Any]:
        argv = [event, "--root", self.root, "--agent", agent, "--task", TASKS[agent],
                "--acceptance", ACCEPTANCE, "--mode", self.mode, *extra]
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload or {}))), \
                mock.patch("sys.stdout", out):
            hooks.main(argv)
        error = self.events(agent)[-1].get("error")
        if error:  # hooks fail open; a test must not mistake that for success
            raise AssertionError(error)
        return json.loads(out.getvalue())

    def tool(self, agent: str, name: str, *extra: str, **args: Any) -> Dict[str, Any]:
        payload = {"toolName": name, "toolArgs": json.dumps(args),
                   "toolResult": {"resultType": "success", "textResultForLlm": ""}}
        return self.hook("post", agent, payload, *extra)

    def path(self, agent: str, rel: str) -> str:
        return os.path.join(self.ws[agent], *rel.split("/"))

    def write(self, agent: str, rel: str, content: str) -> str:
        with open(self.path(agent, rel), "w", encoding="utf-8") as handle:
            handle.write(content)
        return self.path(agent, rel)

    def read(self, agent: str, rel: str) -> str:
        with open(self.path(agent, rel), encoding="utf-8") as handle:
            return handle.read()

    def rows(self, sql: str, *params: Any) -> List[tuple]:
        env = open_environment(self.root, ACCEPTANCE)
        try:
            return [tuple(r) for r in env.store.conn.execute(sql, params)]
        finally:
            env.store.close()

    def main_file(self, rel: str) -> str:
        env = open_environment(self.root, ACCEPTANCE)
        try:
            return env.repo.get_blob(env.repo.blob_at(env.repo.resolve(MAIN_REF), rel))
        finally:
            env.store.close()

    def events(self, agent: str) -> List[Dict[str, Any]]:
        with open(os.path.join(self.root, "hooks", f"{agent}.events.jsonl"),
                  encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def consumer_writes_stale(self) -> Dict[str, Any]:
        self.tool("B", "view", path=self.path("B", "data.csv"))
        return self.tool("B", "create", path=self.write("B", "analysis.md", STALE),
                         file_text=STALE)

    def provider_publishes(self, *extra: str) -> Dict[str, Any]:
        self.tool("A", "view", path=self.path("A", "source/orders.csv"))
        self.tool("A", "edit", path=self.write("A", "data.csv", NEW_DATA), old_str="",
                  new_str="3,300\n")
        self.write("A", "results.md", "# Sales report\n\nTotal sales: $600\n")
        self.tool("A", "edit", path=self.path("A", "results.md"), old_str="$300",
                  new_str="$600")
        return self.hook("stop", "A", {}, *extra)


class HookTest(unittest.TestCase):
    def harness(self, mode: str, views: tuple[str, ...] = ()) -> Harness:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.join(tmp.name, "env")
        os.makedirs(root)
        return Harness(root, mode, views)

    def test_tool_calls_record_reads_and_writes_and_protect_tests(self):
        h = self.harness(REACTIVE)
        self.assertEqual(h.consumer_writes_stale(), {})
        self.assertEqual(h.rows("SELECT txn, path FROM read_set"), [("B1", "data.csv")])
        self.assertEqual(h.rows("SELECT txn, path FROM write_set"), [("B1", "analysis.md")])
        h.write("B", "tests/test_data.py", "import unittest\n")
        reply = h.tool("B", "edit", path=h.path("B", "tests/test_data.py"))
        self.assertIn("tests/test_data.py is protected", reply["additionalContext"])
        self.assertEqual(h.read("B", "tests/test_data.py"), SEED["tests/test_data.py"])
        self.assertEqual(h.rows("SELECT path FROM write_set"), [("analysis.md",)])

    def test_reactive_notifies_on_the_next_tool_result(self):
        h = self.harness(REACTIVE)
        h.consumer_writes_stale()
        self.assertEqual(h.provider_publishes(), {})
        context = h.tool("B", "bash", command="ls")["additionalContext"]
        self.assertIn("data.csv changed in S1", context)
        self.assertIn("+3,300", context)
        self.assertEqual(h.read("B", "data.csv"), NEW_DATA)  # worktree moved to S1
        self.assertEqual(h.read("B", "analysis.md"), STALE)  # own edit kept
        h.tool("B", "edit", path=h.write("B", "analysis.md", FIXED))
        self.assertEqual(h.hook("stop", "B"), {})
        self.assertEqual(h.main_file("analysis.md"), FIXED)

    def test_prompt_detects_a_missed_notice_without_overwriting_the_worktree(self) -> None:
        h = self.harness(REACTIVE)
        h.consumer_writes_stale()
        h.provider_publishes()
        env = open_environment(h.root, ACCEPTANCE)
        try:
            with env.store.tx() as conn:
                conn.execute("DELETE FROM notification WHERE txn='B1'")
        finally:
            env.store.close()
        draft = STALE + "Uncaptured edit.\n"
        h.write("B", "analysis.md", draft)
        reply = h.hook("prompt", "B", {}, "--product", "claude")
        context = reply["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "UserPromptSubmit")
        self.assertIn("data.csv", context["additionalContext"])
        self.assertEqual(h.read("B", "analysis.md"), draft)
        self.assertIn("+3,300", h.tool("B", "bash", command="ls")["additionalContext"])
        self.assertEqual(h.read("B", "analysis.md"), draft)
        self.assertEqual(h.hook("prompt", "B"), {})

    def test_ctr_blocks_the_stop_with_the_diff(self):
        h = self.harness(CTR)
        h.consumer_writes_stale()
        h.provider_publishes()
        self.assertEqual(h.tool("B", "bash", command="ls"), {})
        reply = h.hook("stop", "B")
        self.assertEqual(reply["decision"], "block")
        self.assertIn("not published", reply["reason"])
        self.assertIn("+3,300", reply["reason"])
        self.assertEqual(h.read("B", "data.csv"), NEW_DATA)
        self.assertEqual(h.read("B", "analysis.md"), STALE)
        h.tool("B", "edit", path=h.write("B", "analysis.md", FIXED))
        self.assertEqual(h.hook("stop", "B"), {})
        self.assertEqual(h.main_file("analysis.md"), FIXED)

    def test_occ_restarts_in_the_same_worktree(self):
        h = self.harness(OCC, views=("analysis.md",))
        h.consumer_writes_stale()
        h.provider_publishes()
        reply = h.hook("stop", "B")
        self.assertIn("discarded", reply["reason"])
        self.assertFalse(os.path.exists(h.path("B", "analysis.md")))
        self.assertEqual(h.read("B", "data.csv"), NEW_DATA)
        self.assertEqual(h.rows("SELECT id, state, workspace FROM txn WHERE agent='B'"),
                         [("B1", "ABORTED", h.ws["B"]), ("B2", "ACTIVE", h.ws["B"])])
        h.tool("B", "view", path=h.path("B", "data.csv"))
        h.tool("B", "create", path=h.write("B", "analysis.md", FIXED), file_text=FIXED)
        self.assertEqual(h.hook("stop", "B"), {})
        self.assertEqual(
            h.rows("SELECT path FROM read_set WHERE txn='note:analysis.md'"),
            [("data.csv",)],
        )

    def test_failed_checks_block_until_the_limit(self):
        h = self.harness(REACTIVE)
        h.consumer_writes_stale()  # $300 is right at S0, but the status line is checked too
        h.tool("B", "edit", path=h.write("B", "analysis.md", "Total sales: $1\n"))
        reply = h.hook("stop", "B", {}, "--max-blocks", "1")
        self.assertIn("checks failed", reply["reason"])
        self.assertNotIn("$300", reply["reason"])  # hidden checks do not leak the answer
        self.assertEqual(h.hook("stop", "B", {}, "--max-blocks", "1"), {})
        self.assertTrue(h.events("B")[-1]["gave_up"])

    def test_barrier_orders_the_provider_after_the_consumer(self):
        h = self.harness(REACTIVE)
        marks = os.path.join(h.root, "barrier")
        consumer = ("--role", "consumer", "--watch", "analysis.md", "--barrier", marks,
                    "--hold", "0.3")
        h.tool("B", "create", *consumer, path=h.write("B", "analysis.md", STALE))
        self.assertTrue(h.events("B")[-1]["barrier"]["timeout"])  # nobody published
        self.assertEqual(h.provider_publishes("--role", "provider", "--barrier", marks), {})
        self.assertTrue(os.path.exists(os.path.join(marks, hooks.PUBLISHED)))
        self.assertEqual(h.events("A")[-1]["barrier"]["until"], hooks.OBSERVED)


class ReadCaptureTest(unittest.TestCase):
    def test_shell_commands_count_the_tracked_files_they_name(self):
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, "tests"))
            with open(os.path.join(ws, "tests", "test_data.py"), "w") as handle:
                handle.write(SEED["tests/test_data.py"])
            files = set(SEED)

            def reads(command: str) -> set:
                return hooks.observed(ws, "bash", {"command": command}, "", files)[0]

            self.assertEqual(reads(f"cat {os.path.realpath(ws)}/data.csv"), {"data.csv"})
            self.assertEqual(reads("cd source && cat orders.csv"), {"source/orders.csv"})
            self.assertEqual(reads("head $PWD/README.md"), {"README.md"})
            self.assertEqual(reads("wc -l olddata.csv data.csv.bak"), set())
            self.assertEqual(reads("python3 -m unittest"),
                             {"tests/__init__.py", "tests/test_data.py", "data.csv"})

    def test_snake_case_payloads(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": ["bash", "-lc", "ls"]},
                   "tool_response": {"output": "data.csv"}}
        tool, args, result = hooks.parse_event(payload)
        self.assertEqual((tool, hooks._command(args), result), ("Bash", "bash -lc ls",
                                                                "data.csv"))

    def test_gpt_search_and_patch_tools(self):
        """GPT models in the Copilot CLI search with rg and edit with apply_patch."""
        with tempfile.TemporaryDirectory() as ws:
            files = set(SEED)
            search = hooks.observed(ws, "rg", {"pattern": "Total sales:", "output_mode": "content",
                                               "-n": True}, "./results.md:3:Total sales: $300",
                                    files)
            self.assertEqual(search, ({"results.md"}, ["Total sales:"]))
            patch = "*** Begin Patch\n*** Update File: data.csv\n@@\n+3,300\n*** End Patch\n"
            tool, args, result = hooks.parse_event({"toolName": "apply_patch", "toolArgs": patch})
            self.assertEqual(hooks.observed(ws, tool, args, result, files), ({"data.csv"}, []))


if __name__ == "__main__":
    unittest.main()
