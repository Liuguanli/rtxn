"""Fix the interleaving of a two-agent run, around a cell's own post-tool hook.

    python3 -B -m pilot.barrier_hook --marks DIR --consumer B --watch analysis.md \
        --workspace DIR --hold S [-- INNER HOOK COMMAND ...]

The agents' only post-tool hook. It first runs the cell's own post-tool hook, if any
(the command after ``--``), on the same input, and returns that hook's reply, so the
cell records the tool call before any hold. Then, in the consumer's session only (the
agent named by ``RTXN_AGENT``), right after the consumer has first written ``--watch``
(the file exists and is not empty), it marks ``observed`` in ``DIR`` and holds the
consumer until the launcher marks ``released`` there (when the other agent's session
has ended) or until ``--hold`` seconds pass. Holds are logged in ``DIR/barrier.jsonl``.
The Copilot CLI runs post-tool hooks one at a time and waits for each.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

OBSERVED, RELEASED = "observed", "released"
_POLL_S = 0.2


def mark(marks: str, name: str, agent: str) -> None:
    os.makedirs(marks, exist_ok=True)
    path = os.path.join(marks, name)
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"{agent} {time.time():.3f}\n")


def read_mark(marks: str, name: str) -> Optional[Dict[str, Any]]:
    path = os.path.join(marks, name)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        who, when = handle.read().split()
    return {"agent": who, "t": float(when)}


def _inner(command: List[str], raw: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    if not command:
        return {}
    proc = subprocess.run(command, input=raw, capture_output=True, text=True)
    entry["inner_exit"] = proc.returncode
    try:
        reply = json.loads(proc.stdout or "{}")
    except ValueError:
        entry["inner_stdout"] = proc.stdout[:500]
        return {}
    return reply if isinstance(reply, dict) else {}


def hold(opts: argparse.Namespace, agent: str) -> Optional[Dict[str, Any]]:
    """Hold the consumer right after its first write of the watched file."""
    if agent != opts.consumer or os.path.exists(os.path.join(opts.marks, OBSERVED)):
        return None
    watched = os.path.join(opts.workspace, *opts.watch.split("/"))
    if not os.path.isfile(watched) or os.path.getsize(watched) == 0:
        return None
    mark(opts.marks, OBSERVED, agent)
    start = time.time()
    while not os.path.exists(os.path.join(opts.marks, RELEASED)):
        if time.time() - start > opts.hold:
            return {"waited_s": round(time.time() - start, 3), "timeout": True}
        time.sleep(_POLL_S)
    return {"waited_s": round(time.time() - start, 3)}


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    inner = argv[argv.index("--") + 1:] if "--" in argv else []
    own = argv[:argv.index("--")] if "--" in argv else argv
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--marks", required=True)
    parser.add_argument("--consumer", required=True)
    parser.add_argument("--watch", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--hold", type=float, required=True)
    opts = parser.parse_args(own)
    agent = os.environ.get("RTXN_AGENT", "")
    entry: Dict[str, Any] = {"t0": round(time.time(), 3), "agent": agent}
    raw = sys.stdin.read()
    reply = _inner(inner, raw, entry)
    held = hold(opts, agent)
    if held is not None:
        entry.update(held=held, t1=round(time.time(), 3))
        os.makedirs(opts.marks, exist_ok=True)
        with open(os.path.join(opts.marks, "barrier.jsonl"), "a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")
    sys.stdout.write(json.dumps(reply))
    return 0


if __name__ == "__main__":
    sys.exit(main())
