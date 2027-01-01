"""Commit coordinator: OCC validation, independent validation, atomic publication."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from typing import Iterator, List, Optional, Tuple

from .deps import StaleDep
from .env import PUBLISH_LOCK_FILE, Environment, file_lock
from .gitstore import MAIN_REF, NULL_OID, Repo
from .notes import NOTE_PATHS, NOTE_PREFIX, is_note_id, note_id, sync_published_notes

logger = logging.getLogger(__name__)
OCC = "occ"            # baseline: stale dependency => abort, agent restarts
REACTIVE = "reactive"  # ours: stale dependency => notify, agent repairs
CTR = "ctr"            # baseline: commit-time repair; the agent keeps its patch and
#                        learns of a stale dependency only when its commit returns STALE
MODES = (REACTIVE, CTR, OCC)
_MAX_ATTEMPTS = 3


class SimulatedCrash(RuntimeError):
    """Injected failure of the trusted process at a named point."""


@dataclass(frozen=True)
class CheckedOutput:
    """Trusted, pure task definition for one complete output, never supplied by the agent."""

    target: str
    inputs: tuple[str, ...]
    render: Callable[..., str]
    rule_id: str

    @property
    def identity(self) -> str:
        """The application versions its renderer; no executable code goes into the store."""
        if not self.rule_id or not self.target or self.target in self.inputs:
            raise ValueError("Provide a versioned rule and a distinct output path")
        return json.dumps(
            {"id": self.rule_id, "target": self.target, "inputs": self.inputs},
            separators=(",", ":"),
        )

    @classmethod
    def assignment(cls, target: str, value: str) -> CheckedOutput:
        """An external caller fixes the exact assignment independently of any agent reads."""
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        return cls(target, (), lambda: value, f"assignment:{digest}")

    def mismatch(self, repo: Repo, head: str, writes: dict[str, str]) -> str | None:
        if set(writes) != {self.target}:
            return "expected exactly one write to the checked output"
        inputs = [repo.blob_at(head, path) for path in self.inputs]
        if NULL_OID in inputs:
            return "missing input for the checked output"
        blobs = repo.cat_blobs([*inputs, writes[self.target]])
        try:
            expected = self.render(*(blobs[oid].decode("utf-8") for oid in inputs))
            if isinstance(expected, str) and expected.encode("utf-8") == blobs[writes[self.target]]:
                return None
        except Exception as exc:
            logger.debug("Cannot verify output rule %s", self.rule_id, exc_info=True)
            return f"output computation failed ({type(exc).__name__})"
        return "output does not match the trusted derivation"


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

    def __init__(
        self,
        env: Environment,
        mode: str,
        crash_at: str | None = None,
        *,
        checks: Mapping[str, CheckedOutput] | None = None,
    ) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown mode: {mode!r}")
        if checks and mode != REACTIVE:
            raise ValueError("Output checks require reactive mode")
        self.env = env
        self.mode = mode
        self.crash_at = crash_at
        self._checks = MappingProxyType(dict(checks or {}))

    def output_rule(self, task: str) -> str | None:
        check = self._checks.get(task)
        return check.identity if check else None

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
        if row["output_rule"] != self.output_rule(row["task"]):
            return CommitOutcome("REJECTED", detail="original output rule required to resume")
        # A publication moves main and marks its task committed in one hold of the lock,
        # so main and the committed tasks read in one hold are consistent.
        with self._publication_lock():
            paused = self._paused()
            if paused:
                return paused
            main = env.repo.resolve(MAIN_REF)
            committed = self._committed_tasks()
        stale = env.tracker.stale(conn, txn, main) if main != row["snapshot"] else []
        check = self._checks.get(row["task"])
        if stale and (
            not check or any(d.kind != "file" or d.target == check.target for d in stale)
        ):
            return self._on_stale(txn, main, stale, row["step_seq"])
        conflicts = [r[0] for r in conn.execute(
            "SELECT path FROM write_set WHERE txn=? AND conflict=1", (txn,))]
        if conflicts:
            return CommitOutcome("CONFLICT", detail="unresolved merge in " + ", ".join(conflicts))
        writes = {r["path"]: r["new_blob"] for r in conn.execute(
            "SELECT path, new_blob FROM write_set WHERE txn=?", (txn,))}
        if check and (problem := check.mismatch(env.repo, main, writes)):
            if stale:
                return self._on_stale(txn, main, stale, row["step_seq"])
            return CommitOutcome("REJECTED", detail=problem)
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
            return self._publish(txn, main, candidate, report.render(), row["step_seq"])

    def _committed_tasks(self) -> List[str]:
        """Tasks whose hidden tests every later publication must pass."""
        return [r[0] for r in self.env.store.conn.execute(
            "SELECT task FROM txn WHERE state='COMMITTED' ORDER BY id")]

    def _publish(
        self, txn: str, main: str, candidate: str, tests: str, step: int
    ) -> Optional[CommitOutcome]:
        """Intent, ref CAS, finalize; the caller holds the publication lock."""
        env = self.env
        with env.store.tx() as c:
            row = c.execute(
                "SELECT agent, task, output_rule, refreshed FROM txn WHERE id=? "
                "AND step_seq=? AND state IN ('ACTIVE','REPAIR')",
                (txn, step),
            ).fetchone()
            if row is None:
                return CommitOutcome("REJECTED", detail="transaction changed during validation")
            if (
                row["refreshed"]
                and c.execute(
                    "SELECT 1 FROM write_set w JOIN txn n ON n.id=? || w.path "
                    "WHERE w.txn=? AND w.note_deps IS NULL AND n.state='NOTE'",
                    (NOTE_PREFIX, txn),
                ).fetchone()
            ):
                return CommitOutcome(
                    "REJECTED", detail="view registered after draft; reread inputs and rewrite"
                )
            if self._checks:
                check = self._checks.get(row["task"])
                # Registration can race the independent tests. Check again at intent creation.
                if check and (
                    check.target in NOTE_PATHS
                    or c.execute(
                        "SELECT 1 FROM txn WHERE id=? AND state='NOTE'", (note_id(check.target),)
                    ).fetchone()
                ):
                    return CommitOutcome(
                        "REJECTED", detail="registered views require ordinary validation"
                    )
                if check:
                    c.execute(
                        "INSERT INTO event_log(agent, txn, kind, detail) "
                        "VALUES (?,?, 'output_check', ?)",
                        (row["agent"], txn, f"{row['output_rule']} on {main} -> {candidate}"),
                    )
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
        with file_lock(os.path.join(self.env.root, PUBLISH_LOCK_FILE)):
            yield

    def _paused(self) -> Optional[CommitOutcome]:
        unresolved = self.env.store.conn.execute(
            "SELECT COUNT(*) FROM publication WHERE state='VALIDATED'").fetchone()[0]
        if not unresolved:
            return None
        return CommitOutcome("PAUSED", detail=f"{unresolved} unresolved publication "
                             "intent(s) after a crash; main unchanged until recovery")

    def _on_stale(self, txn: str, main: str, stale: List[StaleDep], step: int) -> CommitOutcome:
        label = self.env.labels.name(main)
        with self.env.store.tx() as c:
            # A concurrent retry can finish while the original check is running.
            changed = c.execute(
                "UPDATE txn SET state=? WHERE id=? AND step_seq=? "
                "AND state IN ('ACTIVE','REPAIR') AND NOT EXISTS "
                "(SELECT 1 FROM publication WHERE txn=? AND state='VALIDATED')",
                ("ABORTED" if self.mode == OCC else "REPAIR", txn, step, txn),
            ).rowcount
            if not changed:
                return CommitOutcome("REJECTED", detail="transaction changed during validation")
            if self.mode == OCC:
                return CommitOutcome("ABORTED", detail=f"stale read {_describe(stale)} ({label})")
            self.env.tracker.notify(c, txn, main, stale)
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
            rule, views = c.execute(
                "UPDATE txn SET state='COMMITTED', commit_oid=? WHERE id=? "
                "RETURNING output_rule, view_paths",
                (new, row["txn"]),
            ).fetchone()
            if rule is not None:
                c.execute("DELETE FROM notification WHERE txn=? AND delivered=0", (row["txn"],))
            sync_published_notes(
                c, env, row["txn"], row["old_oid"], new, json.loads(views) if views else ()
            )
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
