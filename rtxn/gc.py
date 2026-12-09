"""Garbage collection of metadata that no protocol step reads again.

    python3 -m rtxn.gc --root ENV [--dry-run] [--keep-log]

A finished (COMMITTED or ABORTED) transaction stays finished: commit rejects it,
the gateway denies its tools, and refresh cannot reactivate it. Validation,
notification, and refresh read only active transactions, so a finished one's
reads, searches, writes, notifications, publication rows, and worktree are dead.
Collection deletes them, and only them:

* it runs under the publication lock and does nothing while a VALIDATED intent
  awaits recovery (the guard hook and ``recover()`` read those rows);
* every DELETE re-checks the state in the same write transaction;
* it keeps each transaction's row: later publications rerun the hidden tests
  of committed tasks, and the row keeps transaction ids from being reused;
* logged calls are first written to an append-only archive under
  ``ENV/gc/``, made durable, and then deleted by sequence number, so a crash
  can duplicate archived rows (``read_archive`` drops them) but never lose one;
* Git objects are not pruned: tentative blobs of active transactions are
  unreachable until published.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from .agent_config import ACCEPTANCE
from .coordinator import _LOCK_FILE
from .env import Environment, file_lock, open_environment
from .substrate import is_strict_subpath

FINISHED = "('COMMITTED','ABORTED')"
_DEAD = f"txn IN (SELECT id FROM txn WHERE state IN {FINISHED})"
TABLES = ("read_set", "predicate_read", "projection_read", "write_set", "notification")
_ALLOWED_COUNT_TABLES = frozenset(TABLES + ("publication", "event_log"))
_PUBLICATIONS = f"state IN ('PUBLISHED','FAILED') AND {_DEAD}"
_LOG = f"(txn IS NULL OR {_DEAD})"
_CHUNK = 500


@dataclass(frozen=True)
class GcReport:
    rows: Mapping[str, int] = field(default_factory=dict)
    worktrees: int = 0
    archive: Optional[str] = None
    skipped: str = ""

    def render(self) -> str:
        if self.skipped:
            return f"skipped: {self.skipped}"
        rows = ", ".join(f"{table} {n}" for table, n in self.rows.items())
        text = f"deleted rows: {rows}; worktrees {self.worktrees}"
        return text + (f"; log archived to {self.archive}" if self.archive else "")


def collect(env: Environment, dry_run: bool = False, keep_log: bool = False) -> GcReport:
    """Delete the metadata and worktrees of finished transactions."""
    with file_lock(os.path.join(env.root, _LOCK_FILE)):
        conn = env.store.conn
        if conn.execute("SELECT COUNT(*) FROM publication WHERE state='VALIDATED'").fetchone()[0]:
            return GcReport(skipped="a publication intent awaits recovery (rtxn.recover)")
        if dry_run:
            rows = {t: _count(conn, t, _DEAD) for t in TABLES}
            rows["publication"] = _count(conn, "publication", _PUBLICATIONS)
            rows["event_log"] = 0 if keep_log else _count(conn, "event_log", _LOG)
            return GcReport(rows, len(_dead_worktrees(env)))
        archive, seqs = (None, []) if keep_log else _archive_log(env)
        rows = {}
        with env.store.tx() as c:
            for table in TABLES:
                rows[table] = c.execute(f"DELETE FROM {table} WHERE {_DEAD}").rowcount
            rows["publication"] = c.execute(
                f"DELETE FROM publication WHERE {_PUBLICATIONS}"
            ).rowcount
            rows["event_log"] = 0
            for i in range(0, len(seqs), _CHUNK):  # exactly the archived rows
                chunk = seqs[i : i + _CHUNK]
                rows["event_log"] += c.execute(
                    f"DELETE FROM event_log WHERE seq IN ({','.join('?' * len(chunk))})", chunk
                ).rowcount
    removed = 0
    for path in _dead_worktrees(env):  # finished transactions never touch them again
        env.remove_workspace(path)
        removed += 1
    return GcReport(rows, removed, archive)


def _count(conn: Any, table: str, where: str) -> int:
    if table not in _ALLOWED_COUNT_TABLES:
        raise ValueError(f"disallowed table {table!r}")
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]


def _dead_worktrees(env: Environment) -> List[str]:
    """Existing worktrees of finished transactions, inside the environment's ws_root."""
    root = os.path.realpath(env.ws_root)
    rows = env.store.conn.execute(
        f"SELECT workspace FROM txn WHERE state IN {FINISHED} ORDER BY id"
    ).fetchall()
    return [
        r[0]
        for r in rows
        if is_strict_subpath(os.path.realpath(r[0]), root) and os.path.isdir(r[0])
    ]


def _archive_log(env: Environment) -> Tuple[Optional[str], List[int]]:
    """Write collectable log rows to a new archive file and make it durable."""
    rows = env.store.conn.execute(f"SELECT * FROM event_log WHERE {_LOG} ORDER BY seq").fetchall()
    if not rows:
        return None, []
    folder = os.path.join(env.root, "gc")
    os.makedirs(folder, exist_ok=True)
    seqs = [row["seq"] for row in rows]
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({k: row[k] for k in row.keys()}, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    path = os.path.join(folder, f"event_log-{seqs[0]:012d}-{seqs[-1]:012d}-{os.getpid()}.jsonl")
    os.replace(tmp, path)
    if os.name != "nt":
        dirfd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    return path, seqs


def read_archive(root: str) -> Iterator[dict]:
    """Archived log rows in sequence order, each once."""
    rows: Dict[int, dict] = {}
    for path in sorted(glob.glob(os.path.join(root, "gc", "event_log-*.jsonl"))):
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                rows.setdefault(row["seq"], row)
    return iter([rows[seq] for seq in sorted(rows)])


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="environment created by bootstrap()")
    parser.add_argument("--dry-run", action="store_true", help="count, delete nothing")
    parser.add_argument("--keep-log", action="store_true", help="leave event_log in place")
    args = parser.parse_args(argv)
    env = open_environment(os.path.abspath(args.root), ACCEPTANCE)
    try:
        report = collect(env, args.dry_run, args.keep_log)
    finally:
        env.store.close()
    print(("dry run: " if args.dry_run else "") + report.render())
    return 1 if report.skipped else 0


if __name__ == "__main__":
    sys.exit(main())
