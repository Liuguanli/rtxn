"""MCP front end: agent processes drive the gateway over JSON-RPC on stdio."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from typing import IO, Any, Dict, List, Optional

from example import scenario as wl
from example.schedules import ACCEPTANCE, ALL_TASKS
from rtxn.agent_config import COPILOT_TOOLS, write_agent_config
from rtxn.env import bootstrap
from rtxn.gitstore import MAIN_REF

# Repository root: the server processes import rtxn from their working directory.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODERN = "2026-07-28"
MODERN_META = {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN,
                         "io.modelcontextprotocol/clientCapabilities": {}}}


class ToolFailed(RuntimeError):
    pass


def server_command(root: str, agent: str, task: str) -> List[str]:
    return [sys.executable, "-B", "-m", "rtxn.mcp_server", "--root", root,
            "--agent", agent, "--task", task]


def load_json(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class McpAgent:
    """A minimal stdio MCP client; it also satisfies ``scenario.Workspace``."""

    def __init__(self, command: List[str], log: IO[str], cwd: str = ROOT,
                 env: Optional[Dict[str, str]] = None) -> None:
        self.proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=log, text=True)
        self.next_id = 0
        self.last: Dict[str, Any] = {}

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                   "params": params or {}})
        reply = json.loads(self.proc.stdout.readline())
        if reply["id"] != self.next_id:
            raise AssertionError(f"reply to {reply['id']}, expected {self.next_id}")
        return reply

    def send(self, message: Dict[str, Any]) -> None:
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def call(self, tool: str, **arguments: str) -> Dict[str, Any]:
        self.last = self.request("tools/call", {"name": tool, "arguments": arguments})["result"]
        return self.last

    def text(self, tool: str, **arguments: str) -> str:
        result = self.call(tool, **arguments)
        if result["isError"]:
            raise ToolFailed(result["content"][0]["text"])
        return result["content"][0]["text"]

    # scenario.Workspace
    def read(self, path: str) -> str:
        return self.text("read", path=path)

    def search(self, needle: str) -> List[str]:
        found = self.text("search", needle=needle)
        return [] if found == "no matches" else found.split("\n")

    def write(self, path: str, content: str) -> None:
        self.text("write", path=path, content=content)

    def edit(self, path: str, old: str, new: str) -> None:
        self.text("edit", path=path, old=old, new=new)

    def close(self) -> None:
        self.proc.stdin.close()
        self.proc.wait(timeout=30)
        self.proc.stdout.close()


class McpFrontEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rtxn-mcp-")
        self.root = self._tmp.name
        self.env = bootstrap(self.root, wl.SEED, ACCEPTANCE)
        self.log = open(os.path.join(self.root, "servers.log"), "w", encoding="utf-8")
        self.agents: List[McpAgent] = []

    def tearDown(self) -> None:
        for agent in self.agents:
            if agent.proc.poll() is None:
                agent.close()
        self.log.close()
        self.env.store.close()
        with open(self.log.name, encoding="utf-8") as handle:
            server_log = handle.read()
        self._tmp.cleanup()
        self.assertNotIn("Traceback", server_log)

    def start(self, agent: str, task: str) -> McpAgent:
        return self.attach(McpAgent(server_command(self.root, agent, task), self.log))

    def attach(self, client: McpAgent) -> McpAgent:
        self.agents.append(client)
        return client

    def test_reactive_scenario_across_two_agent_processes(self) -> None:
        a, b = self.start("A", "a"), self.start("B", "b")
        legacy = a.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                          "clientInfo": {"name": "test", "version": "0"}})
        a.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(legacy["result"]["protocolVersion"], "2025-11-25")
        modern = b.request("server/discover", MODERN_META)["result"]
        self.assertEqual((modern["resultType"], modern["supportedVersions"]),
                         ("complete", [MODERN]))

        self.assertTrue(a.text("begin").startswith("A1 started"))
        self.assertTrue(b.text("begin").startswith("B1 started"))
        wl.a_inspect(a)
        observed = wl.b_inspect(b)
        wl.a_implement(a)
        wl.b_helpers(b)

        b.close()  # the agent's client restarts; the open transaction survives
        b = self.start("B", "b")
        self.assertEqual(b.text("status"),
                         "B1 ACTIVE @ S0; main @ S0; tentative writes: formatting.py")

        published = a.text("commit")
        self.assertTrue(published.startswith("PUBLISHED S1"), published)
        self.assertIn("notify B1[users.py", published)

        wl.b_service(b, observed)  # unaware of the change: writes the stale call
        footer = [c["text"] for c in b.last["content"][1:]]
        self.assertEqual(footer, ["[rtxn] 1 pending notification(s): "
                                  "call notifications, then refresh"])
        deltas = b.text("notifications")
        self.assertTrue(deltas.startswith("users.py changed in S1"), deltas)
        self.assertIn("+def get_user(id, tenant_id):", deltas)
        self.assertTrue(b.text("refresh").startswith("now @ S1"))
        wl.migrate_caller(b, "service.py")
        final = b.text("commit")
        self.assertTrue(final.startswith("PUBLISHED S2"), final)

        main = self.env.repo.resolve(MAIN_REF)
        self.assertTrue(self.env.validator.validate(self.env.repo, main, ALL_TASKS).passed)

    def test_the_trusted_boundary_holds_over_mcp(self) -> None:
        s0 = self.env.repo.resolve(MAIN_REF)
        b = self.start("B", "b")
        names = [t["name"] for t in b.request("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["begin", "read", "search", "write", "edit",
                                 "notifications", "refresh", "commit", "abort", "status"])
        self.assertTrue(b.call("commit")["content"][0]["text"].startswith("DENIED"))
        forged = b.call("begin", agent="A")  # the operator fixed the identity to B
        self.assertTrue(forged["isError"])
        self.assertEqual(forged["content"][0]["text"], "begin expects string arguments []")
        b.text("begin")
        for path in ("tests/test_api.py", "../outside.py", ".git/config", "/tmp/x.py",
                     "_acceptance/test_task_b.py", "a/../tests/test_api.py", "evil.pth",
                     "sitecustomize.py", ".gitattributes"):
            denied = b.call("write", path=path, content="")
            self.assertTrue(denied["isError"], path)
            self.assertTrue(denied["content"][0]["text"].startswith("DENIED"), path)
        self.assertTrue(b.call("read")["isError"])  # missing argument: a tool error

        b.write("users.py", "def get_user(id):\n    return None\n")
        rejected = b.call("commit")
        self.assertTrue(rejected["isError"])
        self.assertTrue(rejected["content"][0]["text"].startswith("REJECTED validation"))
        self.assertEqual(self.env.repo.resolve(MAIN_REF), s0)
        self.assertEqual(b.text("abort"), "B1 aborted; call begin to start over")
        self.assertEqual(b.text("status"), "no open transaction; main @ S0")
        self.assertTrue(b.text("begin").startswith("B2 started"))
        self.assertEqual(b.read("users.py"), wl.USERS_V0)  # the aborted write is gone
        self.assertEqual(self.env.repo.resolve(MAIN_REF), s0)

        unknown = b.request("tools/call", {"name": "push", "arguments": {}})
        self.assertEqual(unknown["error"]["code"], -32602)
        old = dict(MODERN_META["_meta"], **{"io.modelcontextprotocol/protocolVersion":
                                            "1900-01-01"})
        error = b.request("tools/list", {"_meta": old})["error"]
        self.assertEqual((error["code"], error["data"]),
                         (-32022, {"supported": [MODERN], "requested": "1900-01-01"}))

    def test_generated_agent_config_starts_a_working_server(self) -> None:
        with self.assertRaises(ValueError):
            write_agent_config(self.root, "../B", "b")
        config = write_agent_config(self.root, "B", "b")
        server = load_json(config.mcp_config)["mcpServers"]["rtxn"]
        b = self.attach(McpAgent([server["command"], *server["args"]], self.log,
                                 cwd=config.home, env={**os.environ, **server["env"]}))
        self.assertEqual(b.request("server/discover", MODERN_META)["result"]["resultType"],
                         "complete")
        self.assertTrue(b.text("begin").startswith("B1 started"))

        root = os.path.realpath(self.root)
        settings = load_json(config.settings)
        self.assertIn(f"Read(/{root}/**)", settings["permissions"]["deny"])
        self.assertIn(root, settings["sandbox"]["filesystem"]["denyWrite"])
        with open(config.skill, encoding="utf-8") as handle:
            self.assertTrue(handle.read().startswith("---\nname: rtxn-shared-repo\n"))

        copilot = load_json(config.copilot_mcp_config)["mcpServers"]["rtxn"]
        self.assertEqual((copilot["type"], copilot["tools"], copilot["args"]),
                         ("local", ["*"], server["args"]))
        self.assertEqual(server["args"][server["args"].index("--agent") + 1], "B")
        argv = config.copilot_argv("task", "some-model")
        tools = argv[argv.index("--available-tools") + 1:argv.index("--allow-all-tools")]
        names = [t["name"] for t in b.request("tools/list")["result"]["tools"]]
        self.assertEqual(tools, list(COPILOT_TOOLS))
        self.assertEqual(tools, [f"rtxn-{name}" for name in names])  # no shell or file tools
        self.assertIn("--disable-builtin-mcps", argv)


if __name__ == "__main__":
    unittest.main()
