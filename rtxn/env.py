"""Environment bootstrap: protected repository, staging clone, metadata store, hook."""
from __future__ import annotations

import dataclasses
import logging
import os
import sys
from dataclasses import dataclass
from typing import Dict, List, Mapping

from .deps import DELTA, DependencyTracker
from .gitstore import MAIN_REF, NULL_OID, Repo, git
from .store import Store
from .validator import Validator

logger = logging.getLogger("rtxn")

# Git calls this hook for every ref update in the protected repository,
# including `update-ref` and pushes. A non-zero exit in the "prepared" state
# aborts the ref transaction, so only coordinator-validated updates succeed.
_HOOK = '''#!@PYTHON@
import sqlite3
import sys

DB = @DB@


def main() -> int:
    state = sys.argv[1] if len(sys.argv) > 1 else ""
    updates = [line.split() for line in sys.stdin.read().splitlines() if line.strip()]
    if state != "prepared":
        return 0
    conn = sqlite3.connect(DB)
    try:
        for old, new, ref in updates:
            if not ref.startswith("refs/heads/"):
                continue
            row = conn.execute(
                "SELECT 1 FROM publication WHERE ref=? AND old_oid=? AND new_oid=? "
                "AND state='VALIDATED'", (ref, old, new)).fetchone()
            if row is None:
                sys.stderr.write("rtxn-guard: unvalidated update of %s rejected\\n" % ref)
                return 1
    finally:
        conn.close()
    return 0


sys.exit(main())
'''


@dataclass(frozen=True)
class TraceRow:
    tick: str
    actor: str
    call: str
    result: str

    def render(self) -> str:
        return f"{self.tick:<4}{self.actor:<4}{self.call:<30} -> {self.result}"


class Trace:
    """Human-readable execution timeline shared by all actors."""

    def __init__(self) -> None:
        self.rows: List[TraceRow] = []
        self.tick = "t0"

    def at(self, tick: str) -> None:
        self.tick = tick

    def add(self, actor: str, call: str, result: str) -> None:
        row = TraceRow(self.tick, actor, call, result)
        self.rows.append(row)
        logger.info(row.render())


class Labels:
    """Readable names for published snapshots: S0, S1, ... in publication order."""

    def __init__(self) -> None:
        self._names: Dict[str, str] = {}

    def assign(self, oid: str) -> str:
        return self._names.setdefault(oid, f"S{len(self._names)}")

    def name(self, oid: str) -> str:
        return self._names.get(oid, oid[:7])

    def sync(self, repo: Repo) -> None:
        """Adopt names from main's first-parent chain (consistent across processes)."""
        chain = repo.run(["rev-list", "--reverse", "--first-parent", MAIN_REF]).stdout.split()
        for oid in chain:
            self.assign(oid)


@dataclass(frozen=True)
class Environment:
    root: str
    repo: Repo           # protected object database and refs (trusted)
    staging: str         # clone sharing the protected objects; hosts agent worktrees
    ws_root: str
    db_path: str
    store: Store
    tracker: DependencyTracker
    validator: Validator
    labels: Labels
    trace: Trace

    def restart(self) -> "Environment":
        """Simulate a crash/restart of the trusted process (fresh DB connection)."""
        self.store.close()
        return dataclasses.replace(self, store=Store(self.db_path))


def install_hook(git_dir: str, db_path: str) -> None:
    path = os.path.join(git_dir, "hooks", "reference-transaction")
    source = _HOOK.replace("@PYTHON@", sys.executable).replace("@DB@", repr(db_path))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(source)
    os.chmod(path, 0o755)


def bootstrap(root: str, seed: Mapping[str, str], acceptance_dir: str,
              strategy: str = DELTA) -> Environment:
    """Create protected.git with snapshot S0, the guard hook, and the metadata DB."""
    protected = os.path.join(root, "protected.git")
    git(["init", "-q", "--bare", "-b", "main", protected])
    repo = Repo(protected)
    s0 = repo.build_commit(None, {p: repo.put_blob(c) for p, c in seed.items()}, "S0: seed")
    repo.run(["update-ref", MAIN_REF, s0, NULL_OID])
    return adopt(root, repo, acceptance_dir, strategy)


def adopt(root: str, repo: Repo, acceptance_dir: str, strategy: str = DELTA) -> Environment:
    """Put an existing repository (its current main is S0) under the transaction manager."""
    labels = Labels()
    labels.assign(repo.resolve(MAIN_REF))
    db_path = os.path.join(root, "txn.db")
    store = Store(db_path)
    install_hook(repo.git_dir, db_path)
    staging = os.path.join(root, "staging")
    git(["clone", "-q", "--shared", "--no-checkout", repo.git_dir, staging])
    ws_root = os.path.join(root, "workspaces")
    os.makedirs(ws_root)
    validator = Validator(acceptance_dir, os.path.join(root, "validator"))
    return Environment(root, repo, staging, ws_root, db_path, store,
                       DependencyTracker(repo, strategy), validator, labels, Trace())


def open_environment(root: str, acceptance_dir: str, strategy: str = DELTA) -> Environment:
    """Attach another trusted process (e.g. one MCP server per agent) to an environment."""
    repo = Repo(os.path.join(root, "protected.git"))
    store = Store(os.path.join(root, "txn.db"))
    env = Environment(root, repo, os.path.join(root, "staging"),
                      os.path.join(root, "workspaces"), store.path, store,
                      DependencyTracker(repo, strategy),
                      Validator(acceptance_dir, os.path.join(root, "validator")),
                      Labels(), Trace())
    env.labels.sync(repo)
    return env
