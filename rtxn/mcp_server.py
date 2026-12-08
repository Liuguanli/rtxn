"""MCP (stdio) front end of the trusted gateway: one server process per agent.

The operator fixes the agent identity, task, and protected environment on the
command line; the agent only sees the transaction tools below and cannot choose
another identity. The server is dual-era: it answers the legacy ``initialize``
handshake and modern requests that carry per-request ``_meta`` (2026-07-28).

    python3 -m rtxn.mcp_server --root ENV --agent B --task b [--mode reactive]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass
from typing import IO, Any, Callable, Dict, List, Optional, Tuple

from .coordinator import MODES, REACTIVE, Coordinator
from .deps import DELTA, FULL
from .env import Environment, open_environment
from .gateway import ProtocolError, Session

logger = logging.getLogger("rtxn.mcp")

SERVER_INFO = {"name": "rtxn", "version": "0.3.0"}
MODERN_VERSIONS = ("2026-07-28",)
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_VERSION = "io.modelcontextprotocol/protocolVersion"
_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
_ACCEPTANCE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "example", "acceptance"
)

INSTRUCTIONS = (
    "Shared-repository transactions. Call begin once per task, then use read/search to "
    "inspect and write/edit to change files; changes stay tentative until commit, the only "
    "way to publish. If a result reports pending notifications or commit returns STALE, "
    "call notifications, then refresh, repair only the affected parts, and commit again. "
    "Tests are protected: fix the code, not the tests."
)

_HINTS = {
    "STALE": "call notifications, then refresh, repair the affected parts, and commit again",
    "ABORTED": "the transaction was aborted; call begin to restart the task",
    "REJECTED": "validation failed; fix the code (tests are protected) and commit again",
    "CONFLICT": "resolve the conflict markers with edit, then commit again",
    "RETRY_LATER": "main kept moving; commit again",
    "PAUSED": "publication is paused until the operator recovers the coordinator; keep "
    "your work and commit again later",
}


class RpcError(Exception):
    """A JSON-RPC protocol error (as opposed to a tool execution error)."""

    def __init__(self, code: int, message: str, data: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: Tuple[Tuple[str, str], ...] = ()
    optional: Tuple[Tuple[str, str], ...] = ()

    def spec(self) -> Dict[str, Any]:
        all_params = self.params + self.optional
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {p: {"type": "string", "description": d} for p, d in all_params},
                "required": [p for p, _ in self.params],
            },
        }


TOOLS = (
    Tool(
        "begin",
        "Start a transaction on the latest published snapshot of the shared "
        "repository. Call once per task, before any other tool.",
    ),
    Tool(
        "read",
        "Read a file at your snapshot (or your own tentative version). Pass "
        "optional `projection` (`py:<symbol>` or `csv:<key>`) when you only "
        "depend on a specific Python definition/class or CSV key row.",
        (("path", "repository-relative path, e.g. src/users.py"),),
        (("projection", "optional sub-file projection: py:<symbol> or csv:<key>"),),
    ),
    Tool(
        "search",
        "List the files that contain a literal string at your snapshot. The "
        "result set is recorded as a dependency.",
        (("needle", "literal text to search for"),),
    ),
    Tool(
        "write",
        "Create or replace a file in your private tentative workspace.",
        (("path", "repository-relative path"), ("content", "complete new file content")),
    ),
    Tool(
        "edit",
        "Replace the unique occurrence of `old` with `new` in a file.",
        (
            ("path", "repository-relative path"),
            ("old", "exact text to replace"),
            ("new", "replacement text"),
        ),
    ),
    Tool(
        "notifications",
        "Show what changed, with diffs, in dependencies you observed "
        "since your snapshot (published by other agents).",
    ),
    Tool(
        "refresh",
        "Move your transaction to the latest snapshot: deliver pending changes "
        "and rebase your tentative writes.",
    ),
    Tool(
        "commit",
        "Ask the coordinator to validate and publish your transaction. This is "
        "the only way to change the shared branch.",
    ),
    Tool(
        "abort",
        "Abandon your transaction: tentative writes are discarded and nothing is "
        "published. Call begin to start over.",
    ),
    Tool("status", "Show your transaction, its snapshot, and your tentative writes."),
)


def _render_deltas(deltas) -> str:
    return "\n\n".join(f"{d.render()}\n{d.diff}".rstrip() for d in deltas) or "none"


class Server:
    """Maps MCP requests onto one gateway ``Session``."""

    def __init__(self, env: Environment, session: Session, task: str) -> None:
        self.env = env
        self.session = session
        self.task = task
        self._tools: Dict[str, Tuple[Tool, Callable[..., Tuple[str, bool]]]] = {
            t.name: (t, getattr(self, f"_tool_{t.name}")) for t in TOOLS
        }
        self._methods: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
            "server/discover": self._discover,
            "ping": lambda _: {},
            "tools/list": lambda _: {"tools": [t.spec() for t in TOOLS]},
            "tools/call": self._call,
        }

    # ----------------------------------------------------------- JSON-RPC
    def handle(self, line: str) -> Optional[Dict[str, Any]]:
        try:
            message = json.loads(line)
        except ValueError:
            return _error(None, RpcError(-32700, "Parse error"))
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, RpcError(-32600, "Invalid Request (batches unsupported)"))
        if "method" not in message or "id" not in message:
            return None  # a notification, or a response to a request we never send
        try:
            params = message.get("params") or {}
            if not isinstance(params, dict):
                raise RpcError(-32602, "params must be an object")
            result = self._dispatch(str(message["method"]), params)
        except RpcError as exc:
            return _error(message["id"], exc)
        except Exception:  # noqa: BLE001 - report, never kill the server
            logger.exception("internal error")
            return _error(message["id"], RpcError(-32603, "Internal error"))
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    def _dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "initialize":  # legacy era: a handshake scoped to this process
            requested = params.get("protocolVersion")
            return {
                "protocolVersion": requested
                if requested in LEGACY_VERSIONS
                else LEGACY_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            }
        meta = params.get("_meta") or {}
        modern = isinstance(meta, dict) and _VERSION in meta
        if modern and meta[_VERSION] not in MODERN_VERSIONS:
            raise RpcError(
                -32022,
                "Unsupported protocol version",
                {"supported": list(MODERN_VERSIONS), "requested": meta[_VERSION]},
            )
        if (modern and _CLIENT_CAPS not in meta) or (method == "server/discover" and not modern):
            raise RpcError(-32602, "missing required _meta protocol fields")
        handler = self._methods.get(method)
        if handler is None:
            raise RpcError(-32601, f"Method not found: {method}")
        result = handler(params)
        if modern:
            result = dict(result, resultType="complete")
            result.setdefault("_meta", {})[_SERVER_INFO] = SERVER_INFO
        return result

    def _discover(self, _: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "supportedVersions": list(MODERN_VERSIONS),
            "capabilities": {"tools": {}},
            "instructions": INSTRUCTIONS,
        }

    def _call(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name, args = params.get("name"), params.get("arguments") or {}
        if not isinstance(name, str) or name not in self._tools:
            raise RpcError(-32602, f"Unknown tool: {name}")
        tool, run = self._tools[name]
        required = {p for p, _ in tool.params}
        allowed = required | {p for p, _ in tool.optional}
        if (
            not isinstance(args, dict)
            or not (required <= set(args) <= allowed)
            or not all(isinstance(v, str) for v in args.values())
        ):
            text, failed = f"{name} expects string arguments {sorted(required)}", True
        else:
            self.env.labels.sync(self.env.repo)
            text, failed = self._run(run, args)
        content = [{"type": "text", "text": text}]
        pending = self.session.pending()
        if pending:
            content.append(
                {
                    "type": "text",
                    "text": f"[rtxn] {pending} pending "
                    "notification(s): call notifications, then refresh",
                }
            )
        return {"content": content, "isError": failed}

    @staticmethod
    def _run(run: Callable[..., Tuple[str, bool]], args: Dict[str, str]) -> Tuple[str, bool]:
        try:
            return run(**args)
        except ProtocolError as exc:
            return f"DENIED: {exc}", True
        except FileNotFoundError as exc:
            return (
                f"{exc.args[0]} is absent at your snapshot "
                "(the absence is recorded as a dependency)"
            ), True
        except ValueError as exc:
            return str(exc), True

    # -------------------------------------------------------------- tools
    def _tool_begin(self) -> Tuple[str, bool]:
        txn = self.session.begin(self.task)
        return (
            f"{txn} started; private workspace {self.session.workspace} "
            "(a view for running code; only write/edit + commit publish)"
        ), False

    def _tool_read(self, path: str, projection: Optional[str] = None) -> Tuple[str, bool]:
        return self.session.read(path, projection=projection or None), False

    def _tool_search(self, needle: str) -> Tuple[str, bool]:
        return "\n".join(self.session.search(needle)) or "no matches", False

    def _tool_write(self, path: str, content: str) -> Tuple[str, bool]:
        self.session.write(path, content)
        return f"wrote {path} (tentative)", False

    def _tool_edit(self, path: str, old: str, new: str) -> Tuple[str, bool]:
        self.session.edit(path, old, new)
        return f"edited {path} (tentative)", False

    def _tool_notifications(self) -> Tuple[str, bool]:
        return _render_deltas(self.session.notifications()), False

    def _tool_refresh(self) -> Tuple[str, bool]:
        report = self.session.refresh()
        return f"{report.render()}\n{_render_deltas(report.deltas)}", False

    def _tool_commit(self) -> Tuple[str, bool]:
        outcome = self.session.commit()
        hint = _HINTS.get(outcome.status)
        return outcome.render() + (f"\nnext: {hint}" if hint else ""), outcome.status != "PUBLISHED"

    def _tool_abort(self) -> Tuple[str, bool]:
        return f"{self.session.abort()} aborted; call begin to start over", False

    def _tool_status(self) -> Tuple[str, bool]:
        return self.session.status(), False


def _error(msg_id: Any, exc: RpcError) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.data is not None:
        error["data"] = exc.data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


def open_session(env: Environment, mode: str, agent: str) -> Session:
    """Attach to the agent's open transaction, if any (e.g. after a client restart)."""
    row = env.store.conn.execute(
        "SELECT id FROM txn WHERE agent=? AND state IN ('ACTIVE','REPAIR') "
        "ORDER BY LENGTH(id) DESC, id DESC LIMIT 1",
        (agent,),
    ).fetchone()
    return Session(env, Coordinator(env, mode), agent, row["id"] if row else None)


def serve(server: Server, stdin: IO[bytes], stdout: IO[str]) -> None:
    for raw in stdin:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        response = server.handle(line)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
            stdout.flush()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="environment created by bootstrap()")
    parser.add_argument("--agent", required=True, help="agent identity (set by the operator)")
    parser.add_argument("--task", required=True, help="task id; selects acceptance tests")
    parser.add_argument("--mode", choices=MODES, default=REACTIVE)
    parser.add_argument("--strategy", choices=(DELTA, FULL), default=DELTA)
    parser.add_argument("--acceptance", default=_ACCEPTANCE)
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(name)s %(message)s")
    protocol_out, sys.stdout = sys.stdout, sys.stderr  # stray prints must not corrupt stdio
    env = open_environment(os.path.abspath(args.root), args.acceptance, args.strategy)
    for action in Coordinator(env, args.mode).recover():  # intents of a crashed publisher
        logger.info("recovered: %s", action)
    server = Server(env, open_session(env, args.mode, args.agent), args.task)
    serve(server, sys.stdin.buffer, protocol_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
