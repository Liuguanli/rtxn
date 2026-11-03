"""Barrier proxy between a coding agent's MCP client and its rtxn server.

    python3 -m pilot.barrier --run-dir DIR --agent B --role consumer -- <server command>

The proxy relays JSON-RPC lines unchanged in both directions and logs each message
to ``DIR/<agent>-mcp.jsonl``. To give every pilot run the same interleaving, it may
delay one message, never alter or drop one:

* consumer (agent B): after B's first successful ``read`` of the watched file, mark
  ``observed`` and hold that result until the provider has published;
* provider (agent A): hold A's first ``commit`` until B has observed the file, and
  mark ``published`` when a ``commit`` returns PUBLISHED.

A's change thus always lands after B's observation and before B acts on it. Each hold
ends after ``--hold-timeout`` seconds at the latest, which the log records, so a run
whose other agent fails cannot deadlock.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO, Dict, List, Optional

OBSERVED, PUBLISHED = "observed", "published"
ROLES = ("consumer", "provider", "none")
_POLL_S = 0.05


def _parse(line: bytes) -> Optional[Dict[str, Any]]:
    try:
        msg = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return msg if isinstance(msg, dict) else None


def _first_text(result: Dict[str, Any]) -> str:
    content = result.get("content") or [{}]
    first = content[0] if isinstance(content[0], dict) else {}
    return str(first.get("text", ""))


def _norm(path: Any) -> str:
    return os.path.normpath(str(path)).lstrip("/")


class Barrier:
    def __init__(self, run_dir: str, agent: str, role: str, watch: str,
                 hold_timeout: float) -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role: {role!r}")
        self.agent, self.role, self.watch = agent, role, _norm(watch)
        self.hold_timeout = hold_timeout
        self.marks = os.path.join(run_dir, "barrier")
        os.makedirs(self.marks, exist_ok=True)
        self._log = open(os.path.join(run_dir, f"{agent}-mcp.jsonl"), "a", encoding="utf-8")
        self._lock = threading.Lock()
        self._calls: Dict[Any, Dict[str, Any]] = {}  # request id -> tools/call params
        self._held_read = self._held_commit = False
        self._client_gone = threading.Event()

    def record(self, direction: str, msg: Any) -> None:
        line = json.dumps({"t": round(time.time(), 3), "dir": direction, "msg": msg},
                          ensure_ascii=False)
        with self._lock:
            self._log.write(line + "\n")
            self._log.flush()

    def _mark(self, name: str) -> None:
        path = os.path.join(self.marks, name)
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(f"{self.agent} {time.time():.3f}\n")
            self.record("barrier", {"event": "mark", "mark": name})

    def _wait(self, mark: str, what: str) -> None:
        path, start = os.path.join(self.marks, mark), time.time()
        if os.path.exists(path):
            return
        self.record("barrier", {"event": "hold", "what": what, "until": mark})
        while not os.path.exists(path):
            if self._client_gone.is_set() or time.time() - start > self.hold_timeout:
                event = "client-gone" if self._client_gone.is_set() else "timeout"
                self.record("barrier", {"event": event, "what": what, "until": mark,
                                        "waited_s": round(time.time() - start, 3)})
                return
            time.sleep(_POLL_S)
        self.record("barrier", {"event": "release", "what": what, "until": mark,
                                "waited_s": round(time.time() - start, 3)})

    def client_to_server(self, source: BinaryIO, server: BinaryIO) -> None:
        for line in iter(source.readline, b""):
            msg = _parse(line)
            self.record("c2s", msg if msg is not None else line.decode("utf-8", "replace"))
            if msg is not None and msg.get("method") == "tools/call" and "id" in msg:
                params = msg.get("params") or {}
                with self._lock:
                    self._calls[msg["id"]] = params
                if (self.role == "provider" and params.get("name") == "commit"
                        and not self._held_commit):
                    self._held_commit = True
                    self._wait(OBSERVED, "commit")
            server.write(line)
            server.flush()
        self._client_gone.set()
        server.close()

    def server_to_client(self, source: BinaryIO, client: BinaryIO) -> None:
        for line in iter(source.readline, b""):
            msg = _parse(line)
            self.record("s2c", msg if msg is not None else line.decode("utf-8", "replace"))
            if msg is not None and "id" in msg:
                with self._lock:
                    call = self._calls.pop(msg["id"], None)
                if call is not None:
                    self._on_result(call, msg.get("result") or {})
            try:
                client.write(line)
                client.flush()
            except BrokenPipeError:  # the client exited; the server sees EOF and exits
                self.record("barrier", {"event": "client-gone"})
                return

    def _on_result(self, call: Dict[str, Any], result: Dict[str, Any]) -> None:
        if not isinstance(result, dict) or result.get("isError"):
            return
        name, args = call.get("name"), call.get("arguments") or {}
        if (self.role == "consumer" and name == "read" and not self._held_read
                and _norm(args.get("path", "")) == self.watch):
            self._held_read = True
            self._mark(OBSERVED)
            self._wait(PUBLISHED, f"read {self.watch}")
        elif (self.role == "provider" and name == "commit"
              and _first_text(result).startswith("PUBLISHED")):
            self._mark(PUBLISHED)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--role", choices=ROLES, required=True)
    parser.add_argument("--watch", default="users.py")
    parser.add_argument("--hold-timeout", type=float, default=300.0)
    parser.add_argument("server", nargs=argparse.REMAINDER, help="-- server command")
    args = parser.parse_args(argv)
    command = args.server[1:] if args.server[:1] == ["--"] else args.server
    if not command:
        parser.error("missing server command after --")
    barrier = Barrier(args.run_dir, args.agent, args.role, args.watch, args.hold_timeout)
    with open(os.path.join(args.run_dir, f"{args.agent}-server.log"), "ab") as stderr:
        server = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=stderr)

        def stop(signum: int, _frame: Any) -> None:
            server.terminate()
            sys.exit(128 + signum)

        signal.signal(signal.SIGTERM, stop)
        relay = threading.Thread(target=barrier.client_to_server,
                                 args=(sys.stdin.buffer, server.stdin), daemon=True)
        relay.start()
        barrier.server_to_client(server.stdout, sys.stdout.buffer)
        code = server.wait()
    barrier.record("barrier", {"event": "exit", "server_exit": code})
    return code


if __name__ == "__main__":
    sys.exit(main())
