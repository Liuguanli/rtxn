"""Commit coordinator: OCC validation, independent validation, atomic publication."""
from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, List, Optional, Tuple

from .deps import StaleDep
from .env import Environment, file_lock
from .gitstore import MAIN_REF
from .notes import is_note_id, sync_published_notes

OCC = "occ"            # baseline: stale dependency => abort, agent restarts
REACTIVE = "reactive"  # ours: stale dependency => notify, agent repairs
CTR = "ctr"            # baseline: commit-time repair; the agent keeps its patch and
#                        learns of a stale dependency only when its commit returns STALE
MODES = (REACTIVE, CTR, OCC)
_MAX_ATTEMPTS = 3
_LOCK_FILE = "publish.lock"


class SimulatedCrash(RuntimeError):
    """Injected failure of the trusted process at a named point."""


@dataclass(frozen=True)
class CommitOutcome:
    status: str  # PUBLISHED | ABORTED | STALE | REJECTED | CONFLICT | RETRY_LATER | PAUSED
    commit: Optional[str] = None
    detail: str = ""
    notified: Tuple[str, ...] = ()

    def render(self) -> str:
        text = f"{self.status} {self.detail}".strip()
        return text + (f"; notify {', '.join(self.notified)}" if self.notified else "")


def _describe(deps: List[StaleDep]) -> str:
    return ", ".join(dep.describe() for dep in deps)


class Coordinator:
    """The only component allowed to move protected refs."""

    def __init__(self, env: Environment, mode: str, crash_at: Optional[str] = None) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown mode: {mode!r}")
        self.env = env
        self.mode = mode
        self.crash_at = crash_at

    def commit(self, txn: str) -> CommitOutcome:
        for _ in range(_MAX_ATTEMPTS):
            outcome = self._attempt(txn)
            if outcome is not None:
                return outcome
        return CommitOutcome("RETRY_LATER", detail="main kept moving")

    def _attempt(self, txn: str) -> Optional[CommitOutcome]:
        env, conn = self.env, self.env.store.conn
        row = conn.execute("SELECT * FROM txn WHERE id=?", (txn,)).fetchone()
        if row is None or row["state"] not in ("ACTIVE", "REPAIR"):
            return CommitOutcome("REJECTED", detail=f"{txn} is not an active transaction")
        # A publication moves main and marks its task committed in one hold of the lock,
        # so main and the committed tasks read in one hold are consistent.
        with self._publication_lock():
            paused = self._paused()
            if paused:
                return paused
            main = env.repo.resolve(MAIN_REF)
            committed = self._committed_tasks()
        stale = env.tracker.stale(conn, txn, main) if main != row["snapshot"] else []
        if stale:
            return self._on_stale(txn, main, stale)
        conflicts = [r[0] for r in conn.execute(
            "SELECT path FROM write_set WHERE txn=? AND conflict=1", (txn,))]
        if conflicts:
            return CommitOutcome("CONFLICT", detail="unresolved merge in " + ", ".join(conflicts))
        writes = {r["path"]: r["new_blob"] for r in conn.execute(
            "SELECT path, new_blob FROM write_set WHERE txn=?", (txn,))}
        candidate = env.repo.build_commit(main, writes, f"{txn}: task {row['task']}")
        report = env.validator.validate(env.repo, candidate, [row["task"]] + committed)
        if not report.passed:
            return CommitOutcome("REJECTED", detail=f"validation: {report.render()}")
        with self._publication_lock():
            paused = self._paused()
            if paused:
                return paused
            if env.repo.resolve(MAIN_REF) != main or self._committed_tasks() != committed:
                return None  # another publication won during validation: re-validate
            return self._publish(txn, main, candidate, report.render())

    def _committed_tasks(self) -> List[str]:
        """Tasks whose hidden tests every later publication must pass."""
        return [r[0] for r in self.env.store.conn.execute(
            "SELECT task FROM txn WHERE state='COMMITTED' ORDER BY id")]

    def _publish(self, txn: str, main: str, candidate: str,
                 tests: str) -> Optional[CommitOutcome]:
        """Intent, ref CAS, finalize; the caller holds the publication lock."""
        env = self.env
        with env.store.tx() as c:
            pub = c.execute(
                "INSERT INTO publication(txn, ref, old_oid, new_oid, state) "
                "VALUES (?,?,?,?, 'VALIDATED') RETURNING id",
                (txn, MAIN_REF, main, candidate)).fetchall()[0][0]
        self._maybe_crash("after_intent")
        ok, err = env.repo.cas_ref(MAIN_REF, candidate, main)
        if not ok:
            with env.store.tx() as c:
                c.execute("UPDATE publication SET state='FAILED' WHERE id=?", (pub,))
            if env.repo.resolve(MAIN_REF) != main:
                return None  # lost the CAS race: re-validate against the new main
            return CommitOutcome("REJECTED", detail=f"ref update refused: {err}")
        self._maybe_crash("after_ref")
        notified = self.finalize(pub)
        return CommitOutcome("PUBLISHED", candidate,
                             f"{env.labels.name(candidate)} ({tests})", notified)

    @contextmanager
    def _publication_lock(self) -> Iterator[None]:
        """Serializes publications (intent, ref CAS, finalize) across processes.

        Commit also reads main and the committed tasks under this lock. The OS releases
        the lock when its holder dies, so a VALIDATED intent seen under the lock belongs
        to a crashed publisher and must be recovered first.
        """
        with file_lock(os.path.join(self.env.root, _LOCK_FILE)):
            yield

    def _paused(self) -> Optional[CommitOutcome]:
        unresolved = self.env.store.conn.execute(
            "SELECT COUNT(*) FROM publication WHERE state='VALIDATED'").fetchone()[0]
        if not unresolved:
            return None
        return CommitOutcome("PAUSED", detail=f"{unresolved} unresolved publication "
                             "intent(s) after a crash; main unchanged until recovery")

    def _on_stale(self, txn: str, main: str, stale: List[StaleDep]) -> CommitOutcome:
        label = self.env.labels.name(main)
        with self.env.store.tx() as c:
            if self.mode == OCC:
                c.execute("UPDATE txn SET state='ABORTED' WHERE id=?", (txn,))
                return CommitOutcome("ABORTED", detail=f"stale read {_describe(stale)} ({label})")
            self.env.tracker.notify(c, txn, main, stale)
            c.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (txn,))
        return CommitOutcome("STALE", detail=f"{_describe(stale)} changed in {label}; repair first")

    def finalize(self, pub: int) -> Tuple[str, ...]:
        """Record a publication whose ref update is durable; notify dependents."""
        env = self.env
        row = env.store.conn.execute("SELECT * FROM publication WHERE id=?", (pub,)).fetchone()
        new = row["new_oid"]
        env.labels.sync(env.repo)
        env.labels.assign(new)
        notified = []
        with env.store.tx() as c:
            c.execute("UPDATE publication SET state='PUBLISHED' WHERE id=?", (pub,))
            c.execute("UPDATE txn SET state='COMMITTED', commit_oid=? WHERE id=?",
                      (new, row["txn"]))
            sync_published_notes(c, env, row["txn"], row["old_oid"], new)
            for other in env.tracker.affected(c, row["old_oid"], new):
                if not is_note_id(other) and self.mode != REACTIVE:
                    continue
                stale_deps = env.tracker.stale(c, other, new)
                live_keys = {(d.kind, d.target, d.new_value) for d in stale_deps}
                for n_id, n_kind, n_tgt, n_new, n_deliv in c.execute(
                    "SELECT id, kind, target, new_value, delivered FROM notification WHERE txn=?",
                    (other,),
                ).fetchall():
                    if (str(n_kind), str(n_tgt), str(n_new)) not in live_keys and (
                        is_note_id(other) or int(n_deliv) == 1
                    ):
                        c.execute("DELETE FROM notification WHERE id=?", (n_id,))
                fresh = env.tracker.notify(c, other, new, stale_deps)
                if fresh:
                    if not is_note_id(other):
                        c.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (other,))
                    notified.append(f"{other}[{_describe(fresh)}]")
        return tuple(notified)

    def recover(self) -> List[str]:
        """Reconcile VALIDATED intents with the Git ref (the single commit point)."""
        with self._publication_lock():
            return self._recover()

    def _recover(self) -> List[str]:
        env, actions = self.env, []
        pending = env.store.conn.execute(
            "SELECT * FROM publication WHERE state='VALIDATED' ORDER BY id").fetchall()
        for pub in pending:
            current = env.repo.resolve(pub["ref"])
            new, old = pub["new_oid"], pub["old_oid"]
            if current == new or env.repo.is_ancestor(new, current):
                self.finalize(pub["id"])
                actions.append(f"{pub['txn']}: ref already at {env.labels.name(new)}; "
                               "roll metadata forward")
            elif current == old and env.repo.cas_ref(pub["ref"], new, old)[0]:
                self.finalize(pub["id"])
                actions.append(f"{pub['txn']}: redo ref CAS -> {env.labels.name(new)}")
            else:
                with env.store.tx() as c:
                    c.execute("UPDATE publication SET state='FAILED' WHERE id=?", (pub["id"],))
                    c.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (pub["txn"],))
                actions.append(f"{pub['txn']}: main moved; intent dropped, revalidate")
        return actions

    def _maybe_crash(self, point: str) -> None:
        if self.crash_at == point:
            self.crash_at = None
            raise SimulatedCrash(point)
