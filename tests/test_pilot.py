"""Pilot harness: the barrier proxy fixes the interleaving of two agents' MCP sessions."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import List

from pilot.barrier import PUBLISHED
from pilot.summarize import Call, profile_problems, read_proxy_log, reaction_split, rework
from pilot.tasks import ACCEPTANCE, SEED
from rtxn.agent_config import COPILOT_TOOLS
from rtxn.env import bootstrap
from rtxn.gitstore import MAIN_REF
from tests.test_mcp import McpAgent

TENANT_USERS = '''DEFAULT_TENANT = "acme"
USERS = {("acme", 123): "Ada", ("acme", 456): "Grace", ("globex", 123): "Linus"}


def get_user(id, tenant_id):
    return USERS[(tenant_id, id)]
'''
TENANT_API = '''from users import DEFAULT_TENANT, get_user


def handle_get_user(request):
    return {"name": get_user(request["id"], request.get("tenant", DEFAULT_TENANT))}
'''
BILLING = '''def invoice_total(items):
    return sum(item["price"] for item in items)
'''


class BarrierProxy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rtxn-pilot-")
        self.root = os.path.join(self._tmp.name, "env")
        self.run_dir = os.path.join(self._tmp.name, "run")
        os.makedirs(self.root)
        self.env = bootstrap(self.root, SEED, ACCEPTANCE)
        self.s0 = self.env.repo.resolve(MAIN_REF)
        self.log = open(os.path.join(self._tmp.name, "proxies.log"), "w", encoding="utf-8")
        self.agents: List[McpAgent] = []

    def tearDown(self) -> None:
        for agent in self.agents:
            if agent.proc.poll() is None:
                agent.close()
        self.log.close()
        self.env.store.close()
        text = ""
        for path in [self.log.name] + [os.path.join(self.run_dir, f"{a}-server.log")
                                       for a in "AB"]:
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    text += handle.read()
        self._tmp.cleanup()
        self.assertNotIn("Traceback", text)

    def start(self, agent: str, task: str, role: str, hold_timeout: float = 60) -> McpAgent:
        server = [sys.executable, "-B", "-m", "rtxn.mcp_server", "--root", self.root,
                  "--agent", agent, "--task", task, "--mode", "reactive",
                  "--acceptance", ACCEPTANCE]
        client = McpAgent([sys.executable, "-B", "-m", "pilot.barrier",
                           "--run-dir", self.run_dir, "--agent", agent, "--role", role,
                           "--watch", "users.py", "--hold-timeout", str(hold_timeout),
                           "--", *server], self.log)
        self.agents.append(client)
        return client

    def test_provider_publishes_after_the_consumer_reads_and_before_it_sees_the_result(
            self) -> None:
        a = self.start("A", "tenant", "provider")
        b = self.start("B", "greet", "consumer")
        a.text("begin")
        b.text("begin")
        a.write("users.py", TENANT_USERS)
        a.write("api.py", TENANT_API)
        with ThreadPoolExecutor(max_workers=2) as pool:
            commit = pool.submit(a.text, "commit")
            time.sleep(0.5)
            self.assertFalse(commit.done())  # held: B has not read users.py yet
            self.assertEqual(self.env.repo.resolve(MAIN_REF), self.s0)
            read = pool.submit(b.read, "users.py")
            self.assertTrue(commit.result(timeout=60).startswith("PUBLISHED"))
            self.assertEqual(read.result(timeout=60), SEED["users.py"])  # B's snapshot S0

        status = b.call("status")  # B's next call carries the reactive notice
        self.assertIn("1 pending notification", status["content"][-1]["text"])
        self.assertIn("users.py", b.text("notifications"))
        b.text("refresh")

        with open(os.path.join(self.run_dir, "barrier", PUBLISHED), encoding="utf-8") as handle:
            published = float(handle.read().split()[1])
        calls, events = read_proxy_log(os.path.join(self.run_dir, "B-mcp.jsonl"))
        self.assertEqual([c.name for c in calls],
                         ["begin", "read", "status", "notifications", "refresh"])
        self.assertEqual([c.footer for c in calls[:3]], [False, False, True])
        release = next(e for e in events if e["event"] == "release")
        self.assertEqual(release["what"], "read users.py")
        self.assertGreaterEqual(release["t"], published)
        self.assertEqual(reaction_split(calls, published), (1, 2))
        _, a_events = read_proxy_log(os.path.join(self.run_dir, "A-mcp.jsonl"))
        self.assertEqual([(e["event"], e.get("what")) for e in a_events
                          if e["event"] in ("hold", "release")],
                         [("hold", "commit"), ("release", "commit")])

    def test_a_hold_ends_at_the_timeout_when_the_other_agent_never_reads(self) -> None:
        a = self.start("A", "billing", "provider", hold_timeout=1)
        a.text("begin")
        a.write("billing.py", BILLING)
        self.assertTrue(a.text("commit").startswith("PUBLISHED"))
        _, events = read_proxy_log(os.path.join(self.run_dir, "A-mcp.jsonl"))
        timeout = next(e for e in events if e["event"] == "timeout")
        self.assertEqual(timeout["what"], "commit")
        self.assertGreaterEqual(timeout["waited_s"], 1)


def trace(*steps: str) -> List[Call]:
    """B's calls from "name [path]" steps, one per second from t = 0."""
    calls = []
    for step in steps:
        name, _, path = step.partition(" ")
        calls.append(Call(float(len(calls)), name, {"path": path} if path else {}))
    return calls


class Rework(unittest.TestCase):
    def test_a_repair_after_a_notice_rewrites_only_the_stale_file(self) -> None:
        calls = trace("begin", "read users.py", "write service.py", "write formatting.py",
                      "notifications", "refresh", "edit service.py", "commit")
        self.assertEqual(rework(calls, 1.5), (1, 1))

    def test_a_restart_after_an_abort_rewrites_every_file(self) -> None:
        calls = trace("begin", "read users.py", "write formatting.py", "write service.py",
                      "commit", "begin", "read users.py", "write formatting.py",
                      "write service.py", "commit")
        self.assertEqual(rework(calls, 1.5), (0, 2))

    def test_a_file_first_written_after_the_reaction_is_not_rework(self) -> None:
        calls = trace("begin", "read users.py", "write formatting.py", "notifications",
                      "refresh", "write service.py", "commit")
        self.assertEqual(rework(calls, 1.5), (1, 0))
        self.assertEqual(rework(calls, None), (0, 0))


class Profile(unittest.TestCase):
    @staticmethod
    def session(run_dir: str, tools: List[str], others: List[str], calls: List[str]) -> None:
        events = [{"type": "session.mcp_servers_loaded",
                   "data": {"servers": [{"name": "rtxn"}], "others": others}},
                  {"type": "session.usage_checkpoint", "data": {"tools": tools}}]
        events += [{"type": "tool.execution_start", "data": {"toolName": c}} for c in calls]
        with open(os.path.join(run_dir, "B-events.jsonl"), "w", encoding="utf-8") as handle:
            handle.write("\n".join(json.dumps(e) for e in events) + "\n")

    def test_a_session_outside_the_fixed_profile_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as run_dir:
            self.assertEqual(profile_problems(run_dir, "B", 0), ["B:offered-tools",
                                                                 "B:mcp-servers"])
            self.session(run_dir, list(COPILOT_TOOLS), ["disabled"], ["rtxn-begin"])
            self.assertEqual(profile_problems(run_dir, "B", 1), [])
            self.session(run_dir, [*COPILOT_TOOLS, "bash"], ["connected"],
                         ["rtxn-begin", "bash"])
            self.assertEqual(profile_problems(run_dir, "B", 1),
                             ["B:offered-tools", "B:mcp-servers", "B:called-bash",
                              "B:calls-2-proxy-1"])


if __name__ == "__main__":
    unittest.main()


class BarrierHook(unittest.TestCase):
    """``pilot.barrier_hook``: the cell's own hook runs first; then only the consumer is
    held, right after its first write of the watched file, until the release mark."""

    def run_hook(self, marks: str, ws: str, agent: str, inner: List[str]) -> dict:
        import io
        from unittest.mock import patch

        from pilot import barrier_hook
        out = io.StringIO()
        with patch.dict(os.environ, {"RTXN_AGENT": agent}), \
                patch("sys.stdin", io.StringIO('{"toolName": "create"}')), patch("sys.stdout", out):
            barrier_hook.main(["--marks", marks, "--consumer", "B", "--watch", "analysis.md",
                               "--workspace", ws, "--hold", "30", "--", *inner])
        return json.loads(out.getvalue())

    def test_the_consumer_is_held_after_its_first_write_until_released(self) -> None:
        from pilot.barrier_hook import OBSERVED, RELEASED, mark
        inner = [sys.executable, "-c", 'import sys; sys.stdin.read(); print(\'{"x": 1}\')']
        with tempfile.TemporaryDirectory() as tmp:
            marks, ws = os.path.join(tmp, "marks"), os.path.join(tmp, "ws")
            os.makedirs(ws)
            self.assertEqual(self.run_hook(marks, ws, "B", inner), {"x": 1})  # nothing written
            self.assertFalse(os.path.exists(os.path.join(marks, OBSERVED)))
            with open(os.path.join(ws, "analysis.md"), "w") as handle:
                handle.write("Total sales: $300\n")
            self.assertEqual(self.run_hook(marks, ws, "A", inner), {"x": 1})  # not the consumer
            self.assertFalse(os.path.exists(os.path.join(marks, OBSERVED)))
            with ThreadPoolExecutor(1) as pool:
                held = pool.submit(self.run_hook, marks, ws, "B", inner)
                time.sleep(1.0)
                self.assertTrue(os.path.exists(os.path.join(marks, OBSERVED)))
                self.assertFalse(held.done())
                mark(marks, RELEASED, "A")
                self.assertEqual(held.result(timeout=10), {"x": 1})
            start = time.time()
            self.run_hook(marks, ws, "B", inner)  # held once only
            self.assertLess(time.time() - start, 5)
