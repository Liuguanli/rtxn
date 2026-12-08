"""Persistent note holders: recorded read sets that outlive their writer's transaction.

A note (such as ``AGENTS.md`` or ``CLAUDE.md``) is stored in ``txn`` with ``state='NOTE'``
and ``id='note:<path>'``. Its ``read_set`` and ``predicate_read`` rows record the versions
at which the note was written. Because ``rtxn.gc`` collects only ``COMMITTED`` and
``ABORTED`` transactions, a note's dependencies remain pinned until the note is updated or
deleted. When a later publication replaces one of those versions, ``DependencyTracker``'s
publish-time join inserts a ``notification`` row for the note, and the ``sessionStart``
hook warns the next session with the diff.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable, List, Optional, Sequence, Tuple

from .deps import decode_blob_bytes
from .env import Environment
from .gitstore import MAIN_REF, NULL_OID
from .projections import evaluate_projection

if TYPE_CHECKING:
    from .gateway import Delta

NOTE_PREFIX = "note:"
NOTE_PATHS: Tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".github/copilot-instructions.md",
)


@dataclass(frozen=True)
class StaleNote:
    """A tracked note whose recorded dependencies differ from the current ``main``."""

    path: str
    snapshot: str
    deltas: Tuple[Delta, ...]

    def render(self) -> str:
        header = (
            f"[rtxn] Stale note warning: {self.path} was written at {self.snapshot}, "
            "and files it relied on have changed on main. Read the current files "
            f"instead of relying on outdated numbers or claims in {self.path}."
        )
        blocks = [header]
        for delta in self.deltas:
            blocks.append(f"{delta.render()}\n{delta.diff}".rstrip())
        return "\n\n".join(blocks)


def note_id(path: str) -> str:
    return f"{NOTE_PREFIX}{path}"


def is_note_id(holder: str) -> bool:
    return holder.startswith(NOTE_PREFIX)


def _delete_holder(conn: Any, holder: str) -> None:
    for table in ("read_set", "predicate_read", "projection_read", "write_set", "notification"):
        conn.execute(f"DELETE FROM {table} WHERE txn=?", (holder,))
    conn.execute("DELETE FROM txn WHERE id=?", (holder,))


def _record_note_projection(
    conn: Any, env: Environment, holder: str, snapshot: str, p_path: str, p_query: str
) -> None:
    blob = env.repo.blob_at(snapshot, p_path)
    src = None if blob == NULL_OID else decode_blob_bytes(env.repo.cat_blobs([blob])[blob])
    res = evaluate_projection(src, p_query) if src is not None else None
    if res is None:
        conn.execute("DELETE FROM projection_read WHERE txn=? AND path=?", (holder, p_path))
        conn.execute(
            "INSERT INTO read_set(txn, path, blob) VALUES (?, ?, ?) "
            "ON CONFLICT(txn, path) DO UPDATE SET blob=excluded.blob",
            (holder, p_path, blob),
        )
    else:
        conn.execute(
            "INSERT INTO projection_read(txn, path, query, blob, digest) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(txn, path, query) "
            "DO UPDATE SET blob=excluded.blob, digest=excluded.digest",
            (holder, p_path, res.query, blob, res.digest),
        )


def _upsert_holder(
    conn: Any,
    env: Environment,
    path: str,
    snapshot: str,
    agent: str,
    reads: Iterable[str],
    predicates: Iterable[str] = (),
    projections: Iterable[Tuple[str, str]] = (),
) -> str:
    holder = note_id(path)
    _delete_holder(conn, holder)
    conn.execute(
        "INSERT INTO txn(id, agent, task, snapshot, state, workspace, commit_oid) "
        "VALUES (?, ?, 'note', ?, 'NOTE', '', ?)",
        (holder, agent, snapshot, snapshot),
    )
    whole_set = {p for p in reads if p and p != path}
    for rel in sorted(whole_set):
        conn.execute(
            "INSERT INTO read_set(txn, path, blob) VALUES (?, ?, ?)",
            (holder, rel, env.repo.blob_at(snapshot, rel)),
        )
    for pattern in sorted({p for p in predicates if p}):
        result = "\n".join(env.repo.grep(snapshot, pattern))
        conn.execute(
            "INSERT INTO predicate_read(txn, pattern, result) VALUES (?, ?, ?)",
            (holder, pattern, result),
        )
    for p_path, p_query in sorted({(p, q) for p, q in projections if p and p != path}):
        if p_path not in whole_set:
            _record_note_projection(conn, env, holder, snapshot, p_path, p_query)
    return holder


def _merge_holder(
    conn: Any,
    env: Environment,
    path: str,
    snapshot: str,
    agent: str,
    reads: Iterable[str],
    predicates: Iterable[str] = (),
    projections: Iterable[Tuple[str, str]] = (),
) -> str:
    """Merge newly observed reads into an existing note holder without clearing
    unresolved stale notifications on sources the editor did not reread."""
    holder = note_id(path)
    exists = conn.execute("SELECT 1 FROM txn WHERE id=?", (holder,)).fetchone() is not None
    if not exists:
        return _upsert_holder(conn, env, path, snapshot, agent, reads, predicates, projections)
    whole_set = {p for p in reads if p and p != path}
    for rel in sorted(whole_set):
        conn.execute("DELETE FROM read_set WHERE txn=? AND path=?", (holder, rel))
        conn.execute("DELETE FROM projection_read WHERE txn=? AND path=?", (holder, rel))
        conn.execute(
            "INSERT INTO read_set(txn, path, blob) VALUES (?, ?, ?)",
            (holder, rel, env.repo.blob_at(snapshot, rel)),
        )
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='file' AND target=?",
            (holder, rel),
        )
    for pattern in sorted({p for p in predicates if p}):
        result = "\n".join(env.repo.grep(snapshot, pattern))
        conn.execute("DELETE FROM predicate_read WHERE txn=? AND pattern=?", (holder, pattern))
        conn.execute(
            "INSERT INTO predicate_read(txn, pattern, result) VALUES (?, ?, ?)",
            (holder, pattern, result),
        )
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='search' AND target=?",
            (holder, pattern),
        )
    for p_path, p_query in sorted({(p, q) for p, q in projections if p and p != path}):
        if p_path not in whole_set:
            _record_note_projection(conn, env, holder, snapshot, p_path, p_query)
            conn.execute(
                "DELETE FROM notification WHERE txn=? AND kind='file' AND target=?",
                (holder, p_path),
            )
    if not env.tracker.stale(conn, holder, snapshot):
        conn.execute(
            "UPDATE txn SET snapshot=?, commit_oid=? WHERE id=?",
            (snapshot, snapshot, holder),
        )
    else:
        conn.execute(
            "UPDATE txn SET commit_oid=? WHERE id=?",
            (snapshot, holder),
        )
    return holder


def record_note(
    env: Environment,
    path: str,
    reads: Iterable[str],
    predicates: Iterable[str] = (),
    snapshot: Optional[str] = None,
    agent: str = "note",
) -> str:
    """Register or refresh ``path`` as a persistent note holder at ``snapshot``."""
    snap = snapshot or env.repo.resolve(MAIN_REF)
    env.labels.sync(env.repo)
    with env.store.tx() as conn:
        return _upsert_holder(conn, env, path, snap, agent, reads, predicates)


def remove_note(env: Environment, path: str) -> None:
    """Delete ``path``'s note holder and all of its pinned dependency rows."""
    with env.store.tx() as conn:
        _delete_holder(conn, note_id(path))


def sync_published_notes(
    conn: Any, env: Environment, pub_txn: str, old_oid: str, new_oid: str
) -> List[str]:
    """Update or remove note holders touched by a newly published commit."""
    changed = env.repo.changed(old_oid, new_oid)
    if not changed:
        return []
    read_paths = [
        r[0]
        for r in conn.execute(
            "SELECT path FROM read_set WHERE txn=? UNION SELECT path FROM write_set WHERE txn=?",
            (pub_txn, pub_txn),
        ).fetchall()
    ]
    predicates = [
        r[0]
        for r in conn.execute(
            "SELECT pattern FROM predicate_read WHERE txn=?", (pub_txn,)
        ).fetchall()
    ]
    projections = [
        (r[0], r[1])
        for r in conn.execute(
            "SELECT path, query FROM projection_read WHERE txn=?",
            (pub_txn,),
        ).fetchall()
    ]
    touched: List[str] = []
    for path, (_, new_blob) in sorted(changed.items()):
        holder = note_id(path)
        tracked = path in NOTE_PATHS or (
            conn.execute("SELECT 1 FROM txn WHERE id=?", (holder,)).fetchone() is not None
        )
        if not tracked:
            continue
        if new_blob == NULL_OID:
            _delete_holder(conn, holder)
        else:
            _merge_holder(conn, env, path, new_oid, "note", read_paths, predicates, projections)
        touched.append(path)
    return touched


def stale_notes(env: Environment) -> List[StaleNote]:
    """Return every tracked note whose recorded dependencies are stale on ``main``."""
    from .gateway import Delta, _file_delta, _search_delta

    env.labels.sync(env.repo)
    main = env.repo.resolve(MAIN_REF)
    conn = env.store.conn
    holders = conn.execute("SELECT id, snapshot FROM txn WHERE state='NOTE' ORDER BY id").fetchall()
    out: List[StaleNote] = []
    for row in holders:
        holder, snap = row["id"], row["snapshot"]
        deps = env.tracker.stale(conn, holder, main)
        if not deps:
            continue
        deltas: List[Delta] = []
        for idx, dep in enumerate(deps, start=1):
            notif = conn.execute(
                "SELECT id, cause FROM notification "
                "WHERE txn=? AND kind=? AND target=? AND new_value=? "
                "ORDER BY id DESC LIMIT 1",
                (holder, dep.kind, dep.target, dep.new_value),
            ).fetchone()
            nid = int(notif["id"]) if notif is not None else idx
            cause = env.labels.name(notif["cause"]) if notif is not None else env.labels.name(main)
            if dep.kind == "file":
                old_text = "" if dep.old_value == NULL_OID else env.repo.get_blob(dep.old_value)
                new_text = "" if dep.new_value == NULL_OID else env.repo.get_blob(dep.new_value)
                headline, diff = _file_delta(old_text, new_text, dep.target)
            else:
                headline, diff = _search_delta(dep.old_value, dep.new_value)
            deltas.append(Delta(nid, dep.kind, dep.target, cause, headline, diff))
        path = holder[len(NOTE_PREFIX) :]
        out.append(StaleNote(path, env.labels.name(snap), tuple(deltas)))
    return out


def render_note_warnings(items: Sequence[StaleNote]) -> str:
    return "\n\n".join(item.render() for item in items)
