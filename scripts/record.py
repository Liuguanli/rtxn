#!/usr/bin/env python3
"""Run an experiment command and record its provenance under ``logs/``.

    python3 scripts/record.py --name NAME [--cwd DIR] [--outputs GLOB ...] [--note TEXT] -- CMD ...

The command's combined stdout and stderr are shown live and saved to
``logs/runs/<UTC time>-<NAME>.log``. One JSON object per run is appended to
``logs/runs.jsonl``: command, working directory, start and end time, duration,
exit code, Git commit (and any uncommitted changes outside ``logs/``), machine,
and the SHA-256 of every output file, marking the files that the run changed.
The exit code is the command's. Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import logging
import os
import platform
import sqlite3
import subprocess
import sys
import time
from typing import Dict, List, Optional, Sequence

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS = os.path.join(REPO, "logs")
logger = logging.getLogger("record")


def _output(cmd: Sequence[str]) -> str:
    try:
        done = subprocess.run(list(cmd), cwd=REPO, capture_output=True, text=True, check=False)
    except OSError:
        return ""
    return done.stdout.strip()


def git_state() -> Dict[str, object]:
    """HEAD, tracked files that differ from it, and untracked files (``logs/`` excluded)."""
    scope = ["--", ".", ":(exclude)logs"]
    changed = _output(["git", "diff", "--name-only", "HEAD"] + scope).splitlines()
    untracked = _output(["git", "ls-files", "--others", "--exclude-standard"]
                        + scope).splitlines()
    return {"commit": _output(["git", "rev-parse", "HEAD"]),
            "dirty": bool(changed or untracked),
            "changed": changed[:20], "untracked": untracked[:20]}


def machine() -> Dict[str, str]:
    cpu = _output(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor()
    return {"cpu": cpu, "cores": str(os.cpu_count()), "os": platform.platform(),
            "python": platform.python_version(), "git": _output(["git", "--version"]),
            "sqlite": sqlite3.sqlite_version}


def digests(patterns: Sequence[str]) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for pattern in patterns:
        for path in sorted(glob.glob(pattern)):
            if os.path.isfile(path):
                with open(path, "rb") as handle:
                    digest = hashlib.sha256(handle.read()).hexdigest()
                found[os.path.relpath(os.path.abspath(path), REPO)] = digest
    return found


def tee(cmd: Sequence[str], cwd: str, log_path: str) -> int:
    """Run ``cmd``, copying its output to the terminal and to ``log_path``."""
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(list(cmd), cwd=cwd, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        assert proc.stdout is not None
        try:
            while True:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                log.write(chunk)
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            return proc.wait()
        except KeyboardInterrupt:
            proc.wait()
            log.write(b"\n[record] interrupted\n")
            return 130


def _utc(timestamp: float) -> str:
    moment = dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", required=True, help="short run name, e.g. bench-workload")
    parser.add_argument("--cwd", default=".", help="directory to run the command in")
    parser.add_argument("--outputs", action="append", default=[],
                        help="glob of output files to fingerprint (repeatable)")
    parser.add_argument("--note", default="", help="free-text note stored with the run")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD ARGS...")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("missing command after --")
    logging.basicConfig(level=logging.INFO, format="[record] %(message)s", stream=sys.stderr)

    started = time.time()
    stamp = dt.datetime.fromtimestamp(started, tz=dt.timezone.utc)
    run_id = f"{stamp:%Y%m%dT%H%M%SZ}-{args.name}"
    os.makedirs(os.path.join(LOGS, "runs"), exist_ok=True)
    log_path = os.path.join(LOGS, "runs", f"{run_id}.log")
    git, before = git_state(), digests(args.outputs)
    if git["dirty"]:
        logger.warning("uncommitted changes: %s", git["changed"])
    logger.info("%s: %s (in %s)", run_id, " ".join(command), args.cwd)

    code = tee(command, os.path.abspath(args.cwd), log_path)
    finished = time.time()
    after = digests(args.outputs)
    outputs = {path: {"sha256": digest, "changed": before.get(path) != digest}
               for path, digest in after.items()}
    record = {
        "id": run_id, "name": args.name, "note": args.note, "command": command,
        "cwd": os.path.relpath(os.path.abspath(args.cwd), REPO),
        "started_utc": _utc(started), "finished_utc": _utc(finished),
        "duration_s": round(finished - started, 1), "exit_code": code, "git": git,
        "machine": machine(), "log": os.path.relpath(log_path, REPO), "outputs": outputs,
    }
    with open(os.path.join(LOGS, "runs.jsonl"), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    changed = sum(1 for entry in outputs.values() if entry["changed"])
    logger.info("%s: exit %d after %.1f s; %d of %d output file(s) changed; log: %s",
                run_id, code, finished - started, changed, len(outputs), record["log"])
    return code


if __name__ == "__main__":
    sys.exit(main())
