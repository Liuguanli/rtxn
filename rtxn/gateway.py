"""Trusted tool gateway: the only interface agents have to protected shared state.

Each public method is one agent-facing tool (it could be exposed unchanged as an
MCP tool). The gateway, not the agent, records reads, predicate reads and writes.
"""

from __future__ import annotations

import difflib
import fnmatch
import json
import os
import posixpath
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

from .coordinator import OCC, CommitOutcome, Coordinator
from .deps import decode_blob_bytes
from .env import Environment
from .gitstore import MAIN_REF, NULL_OID, git
from .notes import NOTE_PATHS, note_id
from .projections import evaluate_projection

# Paths that agents may read but never write (visible tests, validator inputs,
# Git metadata, and Python start-up hooks that could subvert the validator).
PROTECTED = ("tests/*", "_acceptance/*", ".git*", "*.pth", "sitecustomize.py", "usercustomize.py")
WRITABLE_EXCEPTIONS = frozenset({".github/copilot-instructions.md"})


class ProtocolError(PermissionError):
    """A request refused by the trusted boundary."""


@dataclass(frozen=True)
class Delta:
    """What changed in one observed dependency (delivered to the agent)."""

    notification_id: int
    kind: str  # 'file' or 'search'
    target: str
    cause: str  # snapshot label that changed the dependency
    headline: str
    diff: str

    def render(self) -> str:
        what = self.target if self.kind == "file" else f"search {self.target!r}"
        return f"{what} changed in {self.cause}: {self.headline}"


@dataclass(frozen=True)
class RefreshReport:
    snapshot: str
    rebased: Tuple[str, ...]
    conflicts: Tuple[str, ...]
    deltas: Tuple[Delta, ...]

    def render(self) -> str:
        text = f"now @ {self.snapshot}; rebased {len(self.rebased)} file(s)"
        return text + (f"; CONFLICT in {', '.join(self.conflicts)}" if self.conflicts else "")


def _lines(text: str) -> int:
    return len(text.splitlines())


def _path_problem(path: str, write: bool) -> Optional[str]:
    if (
        not path
        or path == "."
        or "\x00" in path
        or "\\" in path
        or ":" in path.split("/")[0]
        or posixpath.isabs(path)
        or posixpath.normpath(path) != path
        or path.split("/")[0] == ".."
    ):
        return "path must be relative and normalized"
    if (
        write
        and path not in WRITABLE_EXCEPTIONS
        and any(fnmatch.fnmatch(path, pattern) for pattern in PROTECTED)
    ):
        return "protected path"
    return None


def _file_delta(old: str, new: str, target: str) -> Tuple[str, str]:
    """Unified diff plus a one-line headline naming changed function signatures."""
    diff = "".join(
        difflib.unified_diff(
            old.splitlines(True), new.splitlines(True), f"a/{target}", f"b/{target}"
        )
    )
    body = [ln for ln in diff.splitlines()[2:] if ln[:1] in "+-"]
    removed = [ln[5:].rstrip(":") for ln in body if ln.startswith("-def ")]
    added = [ln[5:].rstrip(":") for ln in body if ln.startswith("+def ")]
    if removed or added:
        return f"{', '.join(removed) or '-'} => {', '.join(added) or '-'}", diff
    return f"{len(body)} changed line(s)", diff


def _search_delta(old: str, new: str) -> Tuple[str, str]:
    before = set(filter(None, old.split("\n")))
    after = set(filter(None, new.split("\n")))
    added, removed = sorted(after - before), sorted(before - after)
    diff = "".join(f"+{p}\n" for p in added) + "".join(f"-{p}\n" for p in removed)
    parts = []
    if added:
        parts.append("new match " + ", ".join(added))
    if removed:
        parts.append("no longer matches " + ", ".join(removed))
    return "; ".join(parts), diff


def _next_step(conn: Any, txn: str) -> int:
    # Recheck under the metadata writer lock: admission can precede a concurrent intent.
    row = conn.execute(
        "UPDATE txn SET step_seq=step_seq+1 WHERE id=? AND state IN ('ACTIVE','REPAIR') "
        "AND NOT EXISTS (SELECT 1 FROM publication WHERE txn=? AND state='VALIDATED') "
        "RETURNING step_seq",
        (txn, txn),
    ).fetchone()
    if row is None:
        raise ProtocolError("transaction finished or publication awaits recovery")
    return int(row[0])


def _snapshot_note_deps_json(conn: Any, txn: str, path: str) -> Optional[str]:
    snapshot, views = conn.execute(
        "SELECT snapshot, view_paths FROM txn WHERE id=?", (txn,)
    ).fetchone()
    is_tracked = (
        path in NOTE_PATHS
        or (views and path in json.loads(views))
        or (conn.execute("SELECT 1 FROM txn WHERE id=?", (note_id(path),)).fetchone() is not None)
    )
    if not is_tracked:
        return None
    snap_data = {
        "snapshot": snapshot,
        "reads": [
            [str(p), str(ob if ob is not None else b), int(sq)]
            for p, b, sq, ob in conn.execute(
                "SELECT path, blob, obs_seq, obs_blob FROM read_set WHERE txn=? AND path<>?",
                (txn, path),
            ).fetchall()
        ],
        "writes": [
            [str(p), str(ob if ob is not None else nb), int(sq)]
            for p, nb, sq, ob in conn.execute(
                "SELECT path, new_blob, obs_seq, obs_blob FROM write_set WHERE txn=? AND path<>?",
                (txn, path),
            ).fetchall()
        ],
        "projs": [
            [str(p), str(q), str(ob if ob is not None else b), int(sq)]
            for p, q, b, sq, ob in conn.execute(
                "SELECT path, query, blob, obs_seq, obs_blob FROM projection_read "
                "WHERE txn=? AND path<>?",
                (txn, path),
            ).fetchall()
        ],
        "preds": [
            [str(pat), str(or_ if or_ is not None else r), int(sq)]
            for pat, r, sq, or_ in conn.execute(
                "SELECT pattern, result, obs_seq, obs_result FROM predicate_read WHERE txn=?",
                (txn,),
            ).fetchall()
        ],
    }
    return json.dumps(snap_data, separators=(",", ":"))


class Session:
    """One agent's connection to the gateway."""

    def __init__(
        self, env: Environment, coordinator: Coordinator, agent: str, txn: Optional[str] = None
    ) -> None:
        self.env = env
        self.coordinator = coordinator
        self.agent = agent
        self.txn = txn
        self.tool_calls = 0
        self.lines_written = 0
        self.aborts = 0

    @property
    def workspace(self) -> str:
        """The agent's private tentative workspace (a Git worktree it may write)."""
        return self._row()["workspace"]

    @property
    def snapshot(self) -> str:
        """The commit the open transaction reads from."""
        return self._row()["snapshot"]

    def writes(self) -> List[Tuple[str, str]]:
        """The open transaction's tentative writes as (path, blob) pairs."""
        return self._writes()

    # ----------------------------------------------------------------- tools
    def begin(
        self, task: str, workspace: Optional[str] = None, *, views: Sequence[str] | None = None
    ) -> str:
        """Open a transaction on the current main.

        ``workspace`` reuses an existing worktree instead of creating one (an agent
        product whose working directory is fixed); it is reset to the new snapshot.
        ``views`` declares outputs whose recorded inputs must survive publication.
        """
        if self.txn is not None:
            raise ProtocolError(f"{self.txn} is still open")
        if views is not None and (
            not isinstance(views, Sequence)
            or isinstance(views, (str, bytes))
            or any(not isinstance(p, str) or _path_problem(p, write=True) for p in views)
        ):
            raise ValueError("views must be a sequence of normalized writable paths")
        output_rule = self.coordinator.output_rule(task)
        if views and output_rule:
            raise ValueError("checked outputs cannot be registered views")
        view_paths = json.dumps(sorted(set(views))) if views else None
        self.tool_calls += 1
        env, reuse = self.env, workspace is not None
        with env.store.tx() as c:
            # Snapshot and registration are atomic with respect to publications: a commit
            # published after this point sees the transaction when it notifies dependents.
            main = env.repo.resolve(MAIN_REF)
            prior = c.execute(
                "SELECT id, task, state, view_paths FROM txn WHERE agent=? AND state<>'NOTE' "
                "ORDER BY LENGTH(id) DESC, id DESC LIMIT 1",
                (self.agent,),
            ).fetchone()
            n = 1
            if prior:
                suffix = prior["id"].removeprefix(self.agent)
                if suffix.isdecimal():
                    n = int(suffix) + 1
                if (views is None and self.coordinator.mode == OCC
                        and prior["task"] == task and prior["state"] == "ABORTED"):
                    view_paths = prior["view_paths"]
            # <agent><n> can repeat across agents whose names end in digits (a1+11, a11+1)
            while c.execute("SELECT 1 FROM txn WHERE id=?", (f"{self.agent}{n}",)).fetchone():
                n += 1
            txn = f"{self.agent}{n}"
            workspace = workspace or os.path.join(env.ws_root, txn)
            c.execute(
                "INSERT INTO txn(id, agent, task, snapshot, state, workspace, output_rule, view_paths) "
                "VALUES (?,?,?,?, 'ACTIVE', ?, ?, ?)",
                (txn, self.agent, task, main, workspace, output_rule, view_paths),
            )
        if reuse:
            git(["checkout", "-q", "--detach", "--force", main], cwd=workspace)
            git(["clean", "-q", "-fd"], cwd=workspace)  # ignored files are kept
        else:
            env.add_workspace(workspace, main)
        self.txn = txn
        self._record(f"begin(task={task})", f"{txn} @ {env.labels.name(main)}")
        return txn

    def read(self, path: str, projection: Optional[str] = None) -> str:
        call = f"read({path})" if not projection else f"read({path}, {projection})"
        self._admit(call, path, write=False)
        own = self._own_blob(path)
        if own is not None:
            own_text = self.env.repo.get_blob(own)
            proj = None
            if projection:
                try:
                    proj = evaluate_projection(own_text, projection)
                except ValueError as exc:
                    self._record(call, f"FAILED ({exc})")
                    raise
            with self.env.store.tx() as c:
                step = _next_step(c, str(self.txn))
                c.execute(
                    "UPDATE write_set SET obs_seq=?, obs_blob=?, was_read=1 WHERE txn=? AND path=?",
                    (step, own, self.txn, path),
                )
            if proj is not None:
                self._record(call, f"own tentative slice, {_lines(proj.slice_text)} lines")
                return proj.slice_text
            self._record(call, f"own tentative version, {_lines(own_text)} lines")
            return own_text
        if projection:
            try:
                sliced = self._snapshot_projection_read(path, projection)
            except ValueError as exc:
                self._record(call, f"FAILED ({exc})")
                raise
            label = self.env.labels.name(self._row()["snapshot"])
            if sliced is None:
                self._record(call, f"absent @ {label} (absence recorded)")
                raise FileNotFoundError(path)
            self._record(call, f"{path}[{projection}]@{label}, {_lines(sliced)} lines")
            return sliced
        snap_text = self._snapshot_read(path)
        label = self.env.labels.name(self._row()["snapshot"])
        if snap_text is None:
            self._record(call, f"absent @ {label} (absence recorded)")
            raise FileNotFoundError(path)
        self._record(call, f"{path}@{label}, {_lines(snap_text)} lines")
        return snap_text

    def search(self, needle: str) -> List[str]:
        call = f'search("{needle}")'
        self._admit(call, None, write=False)
        txn, repo = self.txn, self.env.repo
        found = repo.grep(self._row()["snapshot"], needle)
        joined = "\n".join(found)
        with self.env.store.tx() as c:
            step = _next_step(c, str(txn))
            c.execute(
                "INSERT INTO predicate_read(txn, pattern, result, obs_seq, obs_result) "
                "VALUES (?,?,?,?,?) ON CONFLICT(txn, pattern) DO UPDATE SET "
                "result=excluded.result, obs_seq=excluded.obs_seq, obs_result=excluded.obs_result",
                (txn, needle, joined, step, joined),
            )
        result = set(found)
        for path, blob in self._writes():  # overlay the agent's own tentative writes
            if needle in repo.get_blob(blob):
                result.add(path)
            else:
                result.discard(path)
        matches = sorted(result)
        self._record(call, ", ".join(matches) or "no matches")
        return matches

    def write(self, path: str, content: str) -> None:
        self._admit(f"write({path})", path, write=True)
        self._put(path, content)
        self.lines_written += _lines(content)
        self._record(f"write({path})", f"+{_lines(content)} lines (tentative)")

    def edit(self, path: str, old: str, new: str) -> None:
        """Replace the unique occurrence of ``old`` in ``path`` with ``new``."""
        call = f"edit({path})"
        self._admit(call, path, write=True)
        own = self._own_blob(path)
        content = self.env.repo.get_blob(own) if own is not None else self._snapshot_read(path)
        if content is None or content.count(old) != 1:
            self._record(call, "FAILED (anchor not found exactly once)")
            raise ValueError(f"edit anchor must occur exactly once in {path}")
        self._put(path, content.replace(old, new, 1))
        self.lines_written += _lines(new)
        self._record(call, f"~{_lines(new)} line(s) (tentative)")

    def capture(self, path: str, content: str) -> bool:
        """Adopt an edit the agent made directly in its workspace (agent-product hooks).

        Returns whether ``path`` is now a tentative write; content equal to the
        snapshot version drops the write.
        """
        call = f"capture({path})"
        self._admit(call, path, write=True)
        repo, own = self.env.repo, self._own_blob(path)
        blob = repo.put_blob(content)
        if blob == own:
            return True
        base = repo.blob_at(self._row()["snapshot"], path)
        with self.env.store.tx() as c:
            step = _next_step(c, str(self.txn))
            if blob == base:
                c.execute("DELETE FROM write_set WHERE txn=? AND path=?", (self.txn, path))
            else:
                nd_json = _snapshot_note_deps_json(c, str(self.txn), path)
                c.execute(
                    "INSERT INTO write_set(txn, path, base_blob, new_blob, conflict, "
                    "write_seq, obs_seq, obs_blob, note_deps) VALUES (?,?,?,?,0,?,?,?,?) "
                    "ON CONFLICT(txn, path) DO UPDATE SET "
                    "new_blob=excluded.new_blob, conflict=0, write_seq=excluded.write_seq, "
                    "obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob, "
                    "note_deps=excluded.note_deps",
                    (self.txn, path, base, blob, step, step, blob, nd_json),
                )
        if blob == base:
            self._record(call, "back to the snapshot version (no tentative write)")
            return False
        self.lines_written += _lines(content)
        self._record(call, f"{_lines(content)} lines (tentative)")
        return True

    def discard(self, path: str) -> None:
        """Drop the tentative write of ``path`` (the agent deleted a file it created)."""
        call = f"discard({path})"
        self._admit(call, path, write=True)
        with self.env.store.tx() as c:
            _next_step(c, str(self.txn))
            c.execute("DELETE FROM write_set WHERE txn=? AND path=?", (self.txn, path))
        self._record(call, "tentative write dropped")

    def notifications(self) -> List[Delta]:
        self._admit("notifications()", None, write=False)
        deltas = self._deliver()
        self._record("notifications()", "; ".join(d.render() for d in deltas) or "none")
        return deltas

    def refresh(self) -> RefreshReport:
        """Move the transaction to the current snapshot after delivering all deltas."""
        txn = self._admit("refresh()", None, write=False)
        env = self.env
        main, row = env.repo.resolve(MAIN_REF), self._row()
        moved = int(main != row["snapshot"])
        prior_ref = int(row["refreshed"])
        stale = env.tracker.stale(env.store.conn, txn, main) if moved else []
        with env.store.tx() as c:
            env.tracker.notify(c, txn, main, stale)
        deltas = tuple(self._deliver())
        updates, rebased, conflicts = self._rebase_writes(main)
        reads = [
            (env.repo.blob_at(main, p), p)
            for (p,) in env.store.conn.execute("SELECT path FROM read_set WHERE txn=?", (txn,))
        ]
        preds = [
            ("\n".join(env.repo.grep(main, p)), p)
            for (p,) in env.store.conn.execute(
                "SELECT pattern FROM predicate_read WHERE txn=?", (txn,)
            )
        ]
        projs: List[Tuple[str, str, str, str, str]] = []
        fallback_reads: List[Tuple[str, str, str]] = []
        for p, q in env.store.conn.execute(
            "SELECT path, query FROM projection_read WHERE txn=?", (txn,)
        ).fetchall():
            b = env.repo.blob_at(main, p)
            if b == NULL_OID:
                fallback_reads.append((txn, p, b))
            else:
                src = decode_blob_bytes(env.repo.cat_blobs([b])[b])
                res = evaluate_projection(src, q) if src is not None else None
                if res is None:
                    fallback_reads.append((txn, p, b))
                else:
                    projs.append((b, res.digest, txn, p, q))
        with env.store.tx() as c:
            _next_step(c, txn)
            c.executemany(
                "UPDATE write_set SET base_blob=?, new_blob=?, conflict=? WHERE txn=? AND path=?",
                [(base, blob, bad, txn, p) for p, base, blob, bad in updates],
            )
            c.executemany(
                "UPDATE read_set SET blob=? WHERE txn=? AND path=?", [(b, txn, p) for b, p in reads]
            )
            c.executemany(
                "UPDATE predicate_read SET result=? WHERE txn=? AND pattern=?",
                [(r, txn, p) for r, p in preds],
            )
            c.executemany(
                "UPDATE projection_read SET blob=?, digest=? WHERE txn=? AND path=? AND query=?",
                projs,
            )
            for fb_txn, fb_path, fb_blob in fallback_reads:
                prev_proj = c.execute(
                    "SELECT obs_seq, obs_blob, blob FROM projection_read "
                    "WHERE txn=? AND path=? ORDER BY obs_seq DESC LIMIT 1",
                    (fb_txn, fb_path),
                ).fetchone()
                p_seq = int(prev_proj["obs_seq"]) if prev_proj is not None else 0
                p_blob = (
                    str(prev_proj["obs_blob"] or prev_proj["blob"])
                    if prev_proj is not None
                    else fb_blob
                )
                prev_whole = c.execute(
                    "SELECT obs_seq, obs_blob FROM read_set WHERE txn=? AND path=?",
                    (fb_txn, fb_path),
                ).fetchone()
                if prev_whole is not None and int(prev_whole["obs_seq"]) >= p_seq:
                    p_seq = int(prev_whole["obs_seq"])
                    p_blob = str(prev_whole["obs_blob"] or p_blob)
                c.execute("DELETE FROM projection_read WHERE txn=? AND path=?", (fb_txn, fb_path))
                c.execute(
                    "INSERT INTO read_set(txn, path, blob, obs_seq, obs_blob) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(txn, path) DO UPDATE SET "
                    "blob=excluded.blob, obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob",
                    (fb_txn, fb_path, fb_blob, p_seq, p_blob),
                )
            if moved:
                c.execute("DELETE FROM notification WHERE txn=? AND delivered=1", (txn,))
            next_ref = prior_ref + moved
            if deltas and next_ref == 0:
                next_ref = 1
            c.execute(
                "UPDATE txn SET snapshot=?, state='ACTIVE', refreshed=? WHERE id=? "
                "AND state IN ('ACTIVE','REPAIR')",
                (main, next_ref, txn),
            )
        git(["checkout", "-q", "--detach", "--force", main], cwd=row["workspace"])
        for path, blob in self._writes():
            self._materialize(path, env.repo.get_blob(blob))
        report = RefreshReport(env.labels.name(main), tuple(rebased), tuple(conflicts), deltas)
        self._record("refresh()", report.render())
        return report

    def commit(self) -> CommitOutcome:
        txn = self._admit("commit()", None, write=False)
        outcome = self.coordinator.commit(txn)
        if outcome.status == "ABORTED":
            self.aborts += 1
        if outcome.status in ("ABORTED", "PUBLISHED"):
            self.txn = None
        self._record("commit()", outcome.render())
        return outcome

    def abort(self) -> str:
        """Abandon the open transaction; its tentative writes are never published."""
        txn = self._admit("abort()", None, write=False)
        with self.env.store.tx() as c:
            _next_step(c, txn)
            c.execute(
                "UPDATE txn SET state='ABORTED', view_paths=NULL WHERE id=?", (txn,)
            )
            c.execute("UPDATE notification SET delivered=1 WHERE txn=? AND delivered=0", (txn,))
        self.aborts += 1
        self._record("abort()", f"{txn} aborted; tentative writes discarded")
        self.txn = None
        return txn

    def status(self) -> str:
        """Describe the open transaction (if any) relative to the published main."""
        self.tool_calls += 1
        env = self.env
        main = env.labels.name(env.repo.resolve(MAIN_REF))
        if self.txn is None:
            text = f"no open transaction; main @ {main}"
        else:
            row = self._row()
            writes = ", ".join(path for path, _ in self._writes()) or "none"
            text = (
                f"{self.txn} {row['state']} @ {env.labels.name(row['snapshot'])}; "
                f"main @ {main}; tentative writes: {writes}"
            )
        self._record("status()", text)
        return text

    def pending(self) -> int:
        """Number of undelivered notifications for the open transaction."""
        return self._pending()

    # --------------------------------------------------------------- helpers
    def _admit(self, call: str, path: Optional[str], write: bool) -> str:
        self.tool_calls += 1
        if self.txn is None:
            self._deny(call, "no open transaction")
        row = self._row()
        if row["state"] not in ("ACTIVE", "REPAIR"):  # finished: final, may be collected
            txn, self.txn = self.txn, None
            self._deny(call, f"{txn} is finished")
        if (row["output_rule"] or row["view_paths"]) and self.env.store.conn.execute(
            "SELECT 1 FROM publication WHERE txn=? AND state='VALIDATED'", (self.txn,)
        ).fetchone():
            self._deny(call, "publication awaits recovery")
        problem = _path_problem(path, write) if path is not None else None
        if problem:
            self._deny(call, problem)
        assert self.txn is not None
        return self.txn

    def _deny(self, call: str, reason: str) -> None:
        self._record(call, f"DENIED ({reason})")
        raise ProtocolError(f"{call}: {reason}")

    def _record(self, call: str, result: str) -> None:
        pending = self._pending()
        if pending:
            result += f" [{pending} pending notification{'s' if pending > 1 else ''}]"
        self.env.trace.add(self.agent, call, result)
        self.env.store.log(self.agent, self.txn, call, result)

    def _pending(self) -> int:
        if self.txn is None:
            return 0
        return self.env.store.conn.execute(
            "SELECT COUNT(*) FROM notification WHERE txn=? AND delivered=0", (self.txn,)
        ).fetchone()[0]

    def _row(self) -> Any:
        return self.env.store.conn.execute("SELECT * FROM txn WHERE id=?", (self.txn,)).fetchone()

    def _writes(self) -> List[Tuple[str, str]]:
        return [
            (r[0], r[1])
            for r in self.env.store.conn.execute(
                "SELECT path, new_blob FROM write_set WHERE txn=? ORDER BY path", (self.txn,)
            )
        ]

    def _own_blob(self, path: str) -> Optional[str]:
        return dict(self._writes()).get(path)

    def _snapshot_read(self, path: str) -> Optional[str]:
        """Read ``path`` at the snapshot and record the observed version (or absence)."""
        blob = self.env.repo.blob_at(self._row()["snapshot"], path)
        with self.env.store.tx() as c:
            step = _next_step(c, str(self.txn))
            c.execute(
                "INSERT INTO read_set(txn, path, blob, obs_seq, obs_blob) VALUES (?,?,?,?,?) "
                "ON CONFLICT(txn, path) DO UPDATE SET "
                "blob=excluded.blob, obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob",
                (self.txn, path, blob, step, blob),
            )
        return None if blob == NULL_OID else self.env.repo.get_blob(blob)

    def _snapshot_projection_read(self, path: str, query: str) -> Optional[str]:
        """Read projection ``query`` of ``path``; falls back to whole-file if unslicable."""
        # Validate query syntax before writing any DB row
        evaluate_projection("", query)
        blob = self.env.repo.blob_at(self._row()["snapshot"], path)
        if blob == NULL_OID:
            with self.env.store.tx() as c:
                step = _next_step(c, str(self.txn))
                c.execute(
                    "INSERT INTO read_set(txn, path, blob, obs_seq, obs_blob) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(txn, path) DO UPDATE SET "
                    "blob=excluded.blob, obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob",
                    (self.txn, path, blob, step, blob),
                )
            return None
        raw = self.env.repo.cat_blobs([blob])[blob]
        content = decode_blob_bytes(raw)
        if content is None:
            with self.env.store.tx() as c:
                step = _next_step(c, str(self.txn))
                c.execute(
                    "INSERT INTO read_set(txn, path, blob, obs_seq, obs_blob) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(txn, path) DO UPDATE SET "
                    "blob=excluded.blob, obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob",
                    (self.txn, path, blob, step, blob),
                )
            return self.env.repo.get_blob(blob)
        res = evaluate_projection(content, query)
        if res is None:
            with self.env.store.tx() as c:
                step = _next_step(c, str(self.txn))
                c.execute(
                    "INSERT INTO read_set(txn, path, blob, obs_seq, obs_blob) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(txn, path) DO UPDATE SET "
                    "blob=excluded.blob, obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob",
                    (self.txn, path, blob, step, blob),
                )
            return content
        with self.env.store.tx() as c:
            step = _next_step(c, str(self.txn))
            c.execute(
                "INSERT INTO projection_read(txn, path, query, blob, digest, obs_seq, obs_blob) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(txn, path, query) DO UPDATE SET "
                "blob=excluded.blob, digest=excluded.digest, "
                "obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob",
                (self.txn, path, res.query, blob, res.digest, step, blob),
            )
        return res.slice_text

    def _put(self, path: str, content: str) -> None:
        repo = self.env.repo
        blob = repo.put_blob(content)
        base = repo.blob_at(self._row()["snapshot"], path)
        with self.env.store.tx() as c:
            step = _next_step(c, str(self.txn))
            nd_json = _snapshot_note_deps_json(c, str(self.txn), path)
            c.execute(
                "INSERT INTO write_set(txn, path, base_blob, new_blob, conflict, "
                "write_seq, obs_seq, obs_blob, note_deps) VALUES (?,?,?,?,0,?,?,?,?) "
                "ON CONFLICT(txn, path) DO UPDATE SET "
                "new_blob=excluded.new_blob, conflict=0, write_seq=excluded.write_seq, "
                "obs_seq=excluded.obs_seq, obs_blob=excluded.obs_blob, "
                "note_deps=excluded.note_deps",
                (self.txn, path, base, blob, step, step, blob, nd_json),
            )
        self._materialize(path, content)

    def _materialize(self, path: str, content: str) -> None:
        target = os.path.join(self._row()["workspace"], *path.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)

    def _deliver(self) -> List[Delta]:
        with self.env.store.tx() as c:
            rows = c.execute(
                "SELECT * FROM notification WHERE txn=? AND delivered=0 ORDER BY id", (self.txn,)
            ).fetchall()
            if rows:
                _next_step(c, str(self.txn))
                main = self.env.repo.resolve(MAIN_REF)
                c.execute(
                    "UPDATE notification SET delivered=1 WHERE txn=? AND delivered=0", (self.txn,)
                )
                c.execute(
                    "UPDATE txn SET refreshed=1 WHERE id=? AND refreshed=0", (self.txn,)
                )
                live = {
                    (d.kind, d.target, d.new_value)
                    for d in self.env.tracker.stale(c, str(self.txn), main)
                }
                for n_id, n_kind, n_tgt, n_new in c.execute(
                    "SELECT id, kind, target, new_value FROM notification "
                    "WHERE txn=? AND delivered=1",
                    (self.txn,),
                ).fetchall():
                    if (str(n_kind), str(n_tgt), str(n_new)) not in live:
                        c.execute("DELETE FROM notification WHERE id=?", (n_id,))
        return [self._delta(row) for row in rows]

    def _delta(self, row: Any) -> Delta:
        repo, target = self.env.repo, row["target"]
        if row["kind"] == "file":
            headline, diff = _file_delta(
                repo.get_blob(row["old_value"]), repo.get_blob(row["new_value"]), target
            )
        else:
            headline, diff = _search_delta(row["old_value"], row["new_value"])
        return Delta(
            row["id"], row["kind"], target, self.env.labels.name(row["cause"]), headline, diff
        )

    def _rebase_writes(
        self, main: str
    ) -> Tuple[List[Tuple[str, str, str, int]], List[str], List[str]]:
        """Three-way merge every tentative write onto ``main`` (like ``git rebase``)."""
        repo = self.env.repo
        updates: List[Tuple[str, str, str, int]] = []
        rebased: List[str] = []
        conflicts: List[str] = []
        rows = self.env.store.conn.execute(
            "SELECT path, base_blob, new_blob, conflict FROM write_set WHERE txn=?",
            (self.txn,),
        )
        for path, base, new, old_conflict in rows.fetchall():
            current = repo.blob_at(main, path)
            if current == base:
                if int(old_conflict):
                    conflicts.append(path)
                continue
            text, clean = repo.merge_blobs(new, base, current)
            bad = 1 if (int(old_conflict) or not clean) else 0
            updates.append((path, current, repo.put_blob(text), bad))
            (conflicts if bad else rebased).append(path)
        return updates, rebased, conflicts
