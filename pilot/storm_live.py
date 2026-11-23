"""STORM's shared workspace for unmodified agent products (``pilot.cooper``'s ``storm`` cell).

    uv run --no-project --python 3.12 python -B -m pilot.storm_live serve \
        --workspace WS --socket SOCK --log DIR
    python3 -B -m pilot.storm_live mcp --agent A --socket SOCK --workspace WS

STORM (``EVAL_ROOT/baselines/STORM``, pinned by ``eval/setup.sh baselines``) runs one
Manager on a workspace that all agents share. Every agent edits through a Manager-backed
file editor (``multiagent_sync/mgr_tools.py``), while its terminal runs commands in the
workspace directly, unseen by the Manager. ``serve`` runs STORM's real Manager (with its
shipped 30 s reservation timeout) and, per agent, an editor with that bridge's semantics:
edits apply to the content the agent last viewed and send the versions of every file it
has viewed as the snapshot; a rejected write returns the bridge's text (diff, stale files,
current content); ``undo_edit`` is disabled. ``mcp`` is one stdio MCP server per agent that
exposes the editor as the tool ``file_editor``, with STORM's description of it (its
multi-agent rules for this agent, OpenHands' file_editor description, and the path note,
read from the pinned checkout), and forwards each call to ``serve``. The agent keeps the
product's own shell and search tools; its own file viewer and editors are switched off.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import signal
import socket
import sys
import time
import types
from typing import Any, Dict, List, Optional, Tuple

EVAL_ROOT = os.environ.get("EVAL_ROOT", os.path.expanduser("~/Projects/metamirror-eval"))
STORM_SDK = os.path.join(EVAL_ROOT, "baselines", "STORM", "software-agent-sdk")
STORM_SYNC = os.path.join(STORM_SDK, "openhands-agent-server", "openhands", "agent_server",
                          "multiagent_sync")
OH_EDITOR = os.path.join(STORM_SDK, "openhands-tools", "openhands", "tools", "file_editor")
TOOL = "file_editor"
SNIPPET_CONTEXT_WINDOW = 4  # openhands/tools/file_editor/utils/config.py
_CALL_TIMEOUT_S = 120.0     # a write may wait up to 30 s for another agent's reservation


# ----------------------------------------------------------------------- editor
def _numbered(lines: List[str], start: int) -> str:
    return "\n".join(f"{start + i + 1:6}\t{line}" for i, line in enumerate(lines))


def _positions(haystack: str, needle: str) -> List[int]:
    found, start = [], 0
    while needle:
        p = haystack.find(needle, start)
        if p == -1:
            break
        found.append(p)
        start = p + 1
    return found


class Editor:
    """One agent's Manager-backed file editor (mgr_tools.ManagerBackedFileEditorExecutor)."""

    def __init__(self, manager: Any, agent: str) -> None:
        self.manager, self.agent = manager, agent
        self.versions: Dict[str, int] = {}
        self.content: Dict[str, str] = {}

    def _rel(self, path: str) -> str:
        root = str(self.manager.workspace)
        if os.path.isabs(path):
            real = os.path.realpath(path)
            for base in (root, os.path.realpath(root)):
                if real == base or real.startswith(base + os.sep):
                    return os.path.relpath(real, base)
            stripped = path.lstrip("/")
            if stripped and os.path.exists(os.path.join(root, stripped)):
                return stripped
        return path

    async def call(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        command, path = args.get("command"), str(args.get("path") or "")
        try:
            if command == "view":
                return await self._view(path, args.get("view_range"))
            if command == "create":
                return await self._create(path, args.get("file_text"))
            if command == "str_replace":
                return await self._str_replace(path, args.get("old_str"), args.get("new_str"))
            if command == "insert":
                return await self._insert(path, args.get("insert_line"), args.get("new_str"))
            if command == "undo_edit":
                return ("undo_edit is not supported in multi-agent mode. Use `view` to see the "
                        "current content then `str_replace` to revert.", True)
            return f"unknown command: {command}", True
        except FileNotFoundError as exc:
            return str(exc), True
        except Exception as exc:  # noqa: BLE001 - as the bridge: never crash the agent loop
            return f"[ManagerBackedFileEditor] unexpected error: {exc!r}", True

    async def _view(self, path: str, view_range: Any) -> Tuple[str, bool]:
        rel = self._rel(path)
        full = os.path.join(str(self.manager.workspace), rel)
        if os.path.isdir(full):
            entries = await self.manager.list_dir(rel)
            label = rel if rel and rel != "." else "."
            return (f"Here's the files and directories up to 2 levels deep in {label}, "
                    "excluding hidden items:\n" + "\n".join(entries), False)
        read = await self.manager.read_file(self.agent, rel)
        self.versions[rel], self.content[rel] = read.version, read.content
        lines = read.content.splitlines()
        offset = 0
        if view_range:
            start, end = int(view_range[0]), int(view_range[1])
            start = max(start, 1)
            end = len(lines) if end == -1 else min(end, len(lines))
            lines, offset = lines[start - 1:end], start - 1
        return (f"Here's the result of running `cat -n` on {rel} "
                f"(v{read.version}, multi-agent-aware):\n{_numbered(lines, offset)}", False)

    async def _create(self, path: str, text: Optional[str]) -> Tuple[str, bool]:
        if text is None:
            return "create requires file_text", True
        rel = self._rel(path)
        write = await self.manager.write_file(self.agent, rel, text, expected_version=0,
                                              snapshot=dict(self.versions))
        if write.success:
            self.versions[rel], self.content[rel] = write.new_version or 1, text
            return (f"File created successfully at: {rel} (v{write.new_version}, "
                    "multi-agent-aware)", False)
        return self._rejected(rel, write, "create"), True

    async def _baseline(self, rel: str) -> Tuple[str, int]:
        """The cached content the agent last saw, or a fresh read on first touch."""
        if rel not in self.versions or rel not in self.content:
            read = await self.manager.read_file(self.agent, rel)
            self.versions[rel], self.content[rel] = read.version, read.content
        return self.content[rel], self.versions[rel]

    async def _str_replace(self, path: str, old: Optional[str],
                           new: Optional[str]) -> Tuple[str, bool]:
        if not old:
            return "str_replace requires old_str", True
        rel = self._rel(path)
        content, version = await self._baseline(rel)
        new = new or ""
        found = _positions(content, old)
        if not found:
            found = _positions(content, old.strip())
            if not found:
                return (f"No replacement was performed, old_str `{old}` did not appear "
                        f"verbatim in {rel}.", True)
            old, new = old.strip(), new.strip()
        if len(found) > 1:
            lines = sorted({content.count("\n", 0, p) + 1 for p in found})
            return (f"No replacement was performed. Multiple occurrences of old_str `{old}` "
                    f"in lines {lines}. Please ensure it is unique.", True)
        at = found[0]
        updated = content[:at] + new + content[at + len(old):]
        return await self._write(rel, content, version, updated, content.count("\n", 0, at),
                                 new, "str_replace")

    async def _insert(self, path: str, line: Any, new: Optional[str]) -> Tuple[str, bool]:
        if line is None or new is None:
            return "insert requires insert_line and new_str", True
        rel = self._rel(path)
        content, version = await self._baseline(rel)
        lines = content.splitlines()
        line = int(line)
        if line < 0 or line > len(lines):
            return f"insert_line={line} out of range (file has {len(lines)} lines)", True
        updated = "\n".join(lines[:line] + (new.splitlines() or [""]) + lines[line:])
        if content.endswith("\n"):
            updated += "\n"
        return await self._write(rel, content, version, updated, line, new, "insert")

    async def _write(self, rel: str, content: str, version: int, updated: str, at: int,
                     new: str, command: str) -> Tuple[str, bool]:
        write = await self.manager.write_file(self.agent, rel, updated,
                                              expected_version=version,
                                              snapshot=dict(self.versions), base_content=content)
        if not write.success:
            return self._rejected(rel, write, command), True
        self.versions[rel], self.content[rel] = write.new_version or version + 1, updated
        label = f"{rel} (v{version}->v{write.new_version}, multi-agent-aware)"
        lines = updated.splitlines()
        start = max(0, at - SNIPPET_CONTEXT_WINDOW)
        end = min(len(lines), at + SNIPPET_CONTEXT_WINDOW + new.count("\n") + 1)
        return (f"The file {label} has been edited. Here's the result of running `cat -n` on a "
                f"snippet of {label}:\n{_numbered(lines[start:end], start)}\nReview the changes "
                "and make sure they are as expected. Edit the file again if necessary.", False)

    def _rejected(self, rel: str, write: Any, command: str) -> str:
        """The bridge's _conflict_observation in its default (diff) mode."""
        for stale in write.stale_files or []:
            self.versions.pop(stale.path, None)
            self.content.pop(stale.path, None)
        if write.current_content is not None:
            self.content[rel] = write.current_content
            if write.current_version is not None:
                self.versions[rel] = write.current_version
        parts = [f"WRITE REJECTED on {rel} ({command})."]
        if write.diff:
            parts += [f"Target conflict: file is now at v{write.current_version} (last modified "
                      f"by {write.changed_by}). Unified diff showing what changed since you last "
                      "read this file:", f"```diff\n{write.diff}\n```"]
        if write.stale_files:
            parts.append("Stale dependencies: " + ", ".join(
                f"{s.path}(v{s.expected_version}->v{s.current_version} by {s.changed_by})"
                for s in write.stale_files) + ".")
        if write.has_reservation:
            parts.append("You have been granted a reservation on this file — retry promptly "
                         "after re-reading.")
        parts.append("Re-view the changed file(s) and replan. Do NOT re-issue the same write "
                     "verbatim.")
        if write.current_content is not None:
            parts.append(f"\nFull current content of {rel} (v{write.current_version}):\n"
                         f"{write.current_content}")
        return "\n".join(parts)


# ----------------------------------------------------------------------- server
def load_manager() -> Any:
    """STORM's Manager module from the pinned checkout (its three standard-library files)."""
    if sys.version_info < (3, 10):
        raise SystemExit("STORM's multiagent_sync needs Python 3.10 or later")
    if "stormsync" not in sys.modules:
        package = types.ModuleType("stormsync")
        package.__path__ = [STORM_SYNC]
        sys.modules["stormsync"] = package
    from stormsync import manager  # type: ignore[import-not-found]
    return manager


async def _serve(workspace: str, sock: str, log_dir: str) -> None:
    module = load_manager()
    import logging
    logging.getLogger(module.__name__).setLevel(logging.WARNING)
    manager = module.Manager(workspace)
    editors: Dict[str, Editor] = {}
    ops = open(os.path.join(log_dir, "ops.jsonl"), "a", encoding="utf-8")

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            line = await reader.readline()
            if not line:
                break
            request = json.loads(line)
            agent, args = str(request["agent"]), request.get("args") or {}
            t0 = time.time()
            editor = editors.setdefault(agent, Editor(manager, agent))
            text, error = await editor.call(args)
            path = editor._rel(str(args.get("path") or ""))
            state = manager.files.get(path)
            ops.write(json.dumps({
                "t0": round(t0, 3), "t1": round(time.time(), 3), "agent": agent,
                "command": args.get("command"), "path": path, "error": error,
                "rejected": text.startswith("WRITE REJECTED"),
                "version": state.version if state else None,
                "modified_by": state.last_modified_by if state else None}) + "\n")
            ops.flush()
            writer.write((json.dumps({"text": text, "is_error": error}) + "\n").encode())
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=sock, limit=1 << 24)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    async with server:
        await stop.wait()
    with open(os.path.join(log_dir, "state.json"), "w", encoding="utf-8") as handle_:
        json.dump({path: {"version": s.version, "last_modified_by": s.last_modified_by}
                   for path, s in sorted(manager.files.items())
                   if s.version > 1 or s.last_modified_by != "system"}, handle_, indent=1)
    ops.close()


# -------------------------------------------------------------------------- MCP
def description(agent: str, workspace: str) -> str:
    """STORM's file_editor description: its rules for this agent, OpenHands' text, the path."""
    with open(os.path.join(STORM_SYNC, "mgr_tools.py"), encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    note = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                and node.name == "_build_coord_note")
    returned = next(n.value for n in ast.walk(note) if isinstance(n, ast.Return))
    rules = eval(compile(ast.Expression(body=returned), "mgr_tools.py", "eval"),  # noqa: S307
                 {"__builtins__": {}}, {"agent_id": agent})
    with open(os.path.join(OH_EDITOR, "definition.py"), encoding="utf-8") as handle:
        defs = ast.parse(handle.read())
    body = next(ast.literal_eval(node.value) for node in defs.body
                if isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "TOOL_DESCRIPTION" for t in node.targets))
    path_note = (f"\nYour current working directory is: {workspace}\nAll paths resolve relative "
                 "to this root. Prefer workspace-relative paths (e.g. 'src/foo.py'). Absolute "
                 f"paths must start with {workspace}.\n")
    return rules + "\n" + body + path_note


SCHEMA = {"type": "object", "required": ["command", "path"], "properties": {
    "command": {"type": "string", "enum": ["view", "create", "str_replace", "insert",
                                           "undo_edit"],
                "description": "The commands to run. Allowed options are: `view`, `create`, "
                               "`str_replace`, `insert`, `undo_edit`."},
    "path": {"type": "string", "description": "Absolute path to file or directory."},
    "file_text": {"type": "string", "description": "Required parameter of `create` command, "
                  "with the content of the file to be created."},
    "old_str": {"type": "string", "description": "Required parameter of `str_replace` command "
                "containing the string in `path` to replace."},
    "new_str": {"type": "string", "description": "Optional parameter of `str_replace` command "
                "containing the new string (if not given, no string will be added). Required "
                "parameter of `insert` command containing the string to insert."},
    "insert_line": {"type": "integer", "minimum": 0, "description": "Required parameter of "
                    "`insert` command. The `new_str` will be inserted AFTER the line "
                    "`insert_line` of `path`."},
    "view_range": {"type": "array", "items": {"type": "integer"}, "description": "Optional "
                   "parameter of `view` command when `path` points to a file. If none is given, "
                   "the full file is shown. If provided, the file will be shown in the "
                   "indicated line number range, e.g. [11, 12] will show lines 11 and 12. "
                   "Indexing at 1 to start. Setting `[start_line, -1]` shows all lines from "
                   "`start_line` to the end of the file."}}}


class Mcp:
    """A stdio MCP server with one tool that forwards to the shared ``serve`` process."""

    def __init__(self, agent: str, sock: str, workspace: str) -> None:
        self.agent, self.sock_path = agent, sock
        self.tool = {"name": TOOL, "description": description(agent, workspace),
                     "inputSchema": SCHEMA}
        self.conn: Optional[socket.socket] = None
        self.reader: Any = None

    def _forward(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        if self.conn is None:
            self.conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.conn.settimeout(_CALL_TIMEOUT_S)
            self.conn.connect(self.sock_path)
            self.reader = self.conn.makefile("rb")
        self.conn.sendall((json.dumps({"agent": self.agent, "args": args}) + "\n").encode())
        reply = json.loads(self.reader.readline())
        return reply["text"], bool(reply["is_error"])

    def handle(self, line: str) -> Optional[Dict[str, Any]]:
        """JSON-RPC as rtxn's MCP server speaks it (legacy handshake or modern _meta)."""
        from rtxn.mcp_server import RpcError, _error
        try:
            message = json.loads(line)
        except ValueError:
            return _error(None, RpcError(-32700, "Parse error"))
        if not isinstance(message, dict) or "method" not in message or "id" not in message:
            return None
        try:
            params = message.get("params") or {}
            result = self._dispatch(str(message["method"]), params)
        except RpcError as exc:
            return _error(message["id"], exc)
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    def _dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        from rtxn.mcp_server import (_CLIENT_CAPS, _SERVER_INFO, _VERSION, LEGACY_VERSIONS,
                                     MODERN_VERSIONS, RpcError)
        info = {"name": "storm", "version": "live"}
        if method == "initialize":
            requested = params.get("protocolVersion")
            return {"protocolVersion": requested if requested in LEGACY_VERSIONS
                    else LEGACY_VERSIONS[0], "capabilities": {"tools": {}}, "serverInfo": info}
        meta = params.get("_meta") or {}
        modern = isinstance(meta, dict) and _VERSION in meta
        if modern and meta[_VERSION] not in MODERN_VERSIONS:
            raise RpcError(-32022, "Unsupported protocol version",
                           {"supported": list(MODERN_VERSIONS), "requested": meta[_VERSION]})
        if (modern and _CLIENT_CAPS not in meta) or (method == "server/discover"
                                                     and not modern):
            raise RpcError(-32602, "missing required _meta protocol fields")
        if method == "server/discover":
            result: Dict[str, Any] = {"supportedVersions": list(MODERN_VERSIONS),
                                      "capabilities": {"tools": {}}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [self.tool]}
        elif method == "tools/call":
            if params.get("name") != TOOL:
                raise RpcError(-32602, f"unknown tool: {params.get('name')}")
            try:
                text, error = self._forward(params.get("arguments") or {})
            except (OSError, ValueError) as exc:
                text, error = f"[ManagerBackedFileEditor] unexpected error: {exc!r}", True
            result = {"content": [{"type": "text", "text": text}], "isError": error}
        else:
            raise RpcError(-32601, f"Method not found: {method}")
        if modern:
            result = dict(result, resultType="complete")
            result.setdefault("_meta", {})[_SERVER_INFO] = info
        return result


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--workspace", required=True)
    serve.add_argument("--socket", required=True)
    serve.add_argument("--log", required=True, help="directory for ops.jsonl and state.json")
    mcp = sub.add_parser("mcp")
    mcp.add_argument("--agent", required=True)
    mcp.add_argument("--socket", required=True)
    mcp.add_argument("--workspace", required=True)
    args = parser.parse_args(argv)
    if args.mode == "serve":
        os.makedirs(args.log, exist_ok=True)
        asyncio.run(_serve(os.path.realpath(args.workspace), args.socket, args.log))
        return 0
    from rtxn.mcp_server import serve as serve_stdio
    protocol_out, sys.stdout = sys.stdout, sys.stderr  # stray prints must not corrupt stdio
    serve_stdio(Mcp(args.agent, args.socket, os.path.realpath(args.workspace)),
                sys.stdin.buffer, protocol_out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
