"""Persistent note holders: recorded read sets that outlive their writer's transaction.

A note (such as ``AGENTS.md`` or ``CLAUDE.md``) is stored in ``txn`` with ``state='NOTE'``
and ``id='note:<path>'``. Its ``read_set`` and ``predicate_read`` rows record the versions
at which the note was written. Because ``rtxn.gc`` collects only ``COMMITTED`` and
``ABORTED`` transactions, a note's dependencies remain pinned until the note is updated or
deleted. When a later publication replaces one of those versions, ``DependencyTracker``'s
publish-time join inserts a ``notification`` row for the note. At inspection, indirect
warnings follow the registered inputs without copying transitive pins into the store.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from collections import defaultdict, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from .deps import decode_blob_bytes
from .env import PUBLISH_LOCK_FILE, Environment, file_lock
from .gitstore import MAIN_REF, NULL_OID
from .projections import evaluate_projection

if TYPE_CHECKING:
    from .gateway import Delta

NOTE_PREFIX = "note:"
ProjectionPins = dict[tuple[str, str], Optional[str]]
NOTE_PATHS: Tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".github/copilot-instructions.md",
)


@dataclass(frozen=True)
class StaleNote:
    """A note with changed inputs or a stale ancestor on the current ``main``."""

    path: str
    snapshot: str
    deltas: Tuple[Delta, ...]
    via: str | None = None

    def render(self) -> str:
        if self.via is not None:
            return indirect_warning(self.path, self.via)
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


def _subsumed_projection_queries(
    existing_queries: Iterable[str], new_query: str, src: str
) -> List[str]:
    out: List[str] = []
    if new_query.startswith("py:"):
        new_syms = {s for s in new_query[3:].split(",") if s}
        for old_q in existing_queries:
            if old_q != new_query and old_q.startswith("py:"):
                old_syms = {s for s in old_q[3:].split(",") if s}
                if old_syms and old_syms <= new_syms:
                    out.append(old_q)
    elif new_query.startswith("csv:"):
        norm_src = src.replace("\r\n", "\n").replace("\r", "\n")
        try:
            header = next((r for r in csv.reader(io.StringIO(norm_src)) if r), [])
        except csv.Error:
            return []
        col0 = header[0] if header else ""
        if col0 and col0 == col0.strip() and "=" not in col0 and header.count(col0) == 1:
            body = new_query[4:]
            equiv: Set[str] = set()
            if "=" not in body:
                equiv.add(f"csv:{col0}={body}")
            else:
                lhs, rhs = body.split("=", 1)
                if lhs == col0 and "=" not in rhs:
                    equiv.add(f"csv:{rhs}")
            for old_q in existing_queries:
                if old_q in equiv:
                    out.append(old_q)
    return out


def _record_note_projection(
    conn: Any,
    env: Environment,
    holder: str,
    snapshot: str,
    p_path: str,
    p_query: str,
    observed: str | None = None,
) -> None:
    blob = env.repo.blob_at(snapshot, p_path) if observed is None else observed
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
        assert src is not None
        existing_qs = [
            str(r[0])
            for r in conn.execute(
                "SELECT query FROM projection_read WHERE txn=? AND path=?", (holder, p_path)
            ).fetchall()
        ]
        for sub_q in _subsumed_projection_queries(existing_qs, res.query, src):
            conn.execute(
                "DELETE FROM projection_read WHERE txn=? AND path=? AND query=?",
                (holder, p_path, sub_q),
            )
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
    predicates: Iterable[str],
    projections: ProjectionPins,
    stale_file_seeds: Optional[Dict[str, Tuple[str, str]]] = None,
    stale_search_seeds: Optional[Dict[str, Tuple[str, str]]] = None,
    stale_base_snapshot: Optional[str] = None,
) -> str:
    """Merge newly observed reads into a note holder while preserving or seeding
    stale notifications on invalidated sources the editor did not reread."""
    holder = note_id(path)
    exists = conn.execute("SELECT 1 FROM txn WHERE id=?", (holder,)).fetchone() is not None
    if not exists and not stale_file_seeds and not stale_search_seeds:
        return _upsert_holder(conn, env, path, snapshot, agent, reads, predicates, projections)
    if not exists:
        init_snap = stale_base_snapshot or snapshot
        conn.execute(
            "INSERT INTO txn(id, agent, task, snapshot, state, workspace, commit_oid) "
            "VALUES (?, ?, 'note', ?, 'NOTE', '', ?)",
            (holder, agent, init_snap, snapshot),
        )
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
    proj_paths: Set[str] = set()
    for (p_path, p_query), observed in sorted(projections.items()):
        if p_path and p_path != path and p_path not in whole_set:
            _record_note_projection(conn, env, holder, snapshot, p_path, p_query, observed)
            proj_paths.add(p_path)
    if stale_file_seeds or stale_search_seeds:
        for rel, (old_blob, _) in sorted((stale_file_seeds or {}).items()):
            if not rel or rel == path:
                continue
            conn.execute(
                "DELETE FROM notification WHERE txn=? AND kind='file' AND target=? AND old_value<>?",
                (holder, rel, old_blob),
            )
            # Keep independent row pins instead of replacing them with one stale file.
            if rel in proj_paths:
                continue
            conn.execute("DELETE FROM read_set WHERE txn=? AND path=?", (holder, rel))
            conn.execute("DELETE FROM projection_read WHERE txn=? AND path=?", (holder, rel))
            conn.execute(
                "INSERT INTO read_set(txn, path, blob) VALUES (?, ?, ?)",
                (holder, rel, old_blob),
            )
        for pat, (old_res, _) in sorted((stale_search_seeds or {}).items()):
            if not pat:
                continue
            conn.execute(
                "DELETE FROM notification WHERE txn=? AND kind='search' AND target=? AND old_value<>?",
                (holder, pat, old_res),
            )
            conn.execute("DELETE FROM predicate_read WHERE txn=? AND pattern=?", (holder, pat))
            conn.execute(
                "INSERT INTO predicate_read(txn, pattern, result) VALUES (?, ?, ?)",
                (holder, pat, old_res),
            )
    remaining_stale = env.tracker.stale(conn, holder, snapshot)
    stale_files = {d.target for d in remaining_stale if d.kind == "file"}
    for p_path in sorted(proj_paths - stale_files):
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='file' AND target=?",
            (holder, p_path),
        )
    for dep in remaining_stale:
        has_notif = (
            conn.execute(
                "SELECT 1 FROM notification WHERE txn=? AND kind=? AND target=? AND new_value=?",
                (holder, dep.kind, dep.target, dep.new_value),
            ).fetchone()
            is not None
        )
        if not has_notif:
            seed_map = stale_file_seeds if dep.kind == "file" else stale_search_seeds
            cause_oid = (
                seed_map[dep.target][1]
                if seed_map and dep.target in seed_map
                else snapshot
            )
            env.tracker.notify(conn, holder, cause_oid, [dep])
    if not remaining_stale:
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


def _registration_snapshot(
    conn: Any, env: Environment, path: str, head: str, snapshot: str | None
) -> str:
    repo = env.repo
    current = repo.blob_at(head, path)
    if snapshot is not None:
        if (
            not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", snapshot)
            or not repo.is_ancestor(snapshot, head)
            or repo.blob_at(snapshot, path) != current
        ):
            raise ValueError("snapshot must identify this output revision on main")
        return snapshot
    if current == NULL_OID:
        return head  # Pre-registration, before the first write.

    # A staged rewrite can have the same bytes. Git history alone omits that publication.
    existing = conn.execute(
        "SELECT commit_oid FROM txn WHERE id=? AND state='NOTE'", (note_id(path),)
    ).fetchone()
    if existing and existing[0] and repo.blob_at(existing[0], path) == current:
        origin = existing[0]
    else:
        origin = repo.run(
            [
                "log",
                "--first-parent",
                "--no-renames",
                "-1",
                "--format=%H",
                head,
                "--",
                f":(literal){path}",
            ]
        ).stdout.strip()
    if not origin:
        raise ValueError("missing output provenance; provide a verified snapshot")
    # Git history and committed transaction rows survive collection of the write sets.
    publisher = conn.execute(
        "SELECT refreshed, output_rule FROM txn WHERE state='COMMITTED' AND commit_oid=?",
        (origin,),
    ).fetchone()
    if publisher is None and not repo.run(["show", "-s", "--format=%P", origin]).stdout.strip():
        return origin  # Initial seed.
    if publisher is None or publisher["refreshed"] or publisher["output_rule"]:
        raise ValueError("cannot infer the input versions; provide a verified snapshot")
    return origin


def record_note(
    env: Environment,
    path: str,
    reads: Iterable[str],
    predicates: Iterable[str] = (),
    snapshot: Optional[str] = None,
    agent: str = "note",
) -> str:
    """Pin an attested snapshot or infer the last C1 publication, then catch up."""
    env.labels.sync(env.repo)
    with env.store.tx() as conn:
        # Intent creation takes the same writer lock. No CAS can interleave after this check.
        if conn.execute("SELECT 1 FROM publication WHERE state='VALIDATED'").fetchone():
            raise RuntimeError("Recover the pending publication before registering a view")
        head = env.repo.resolve(MAIN_REF)
        snap = _registration_snapshot(conn, env, path, head, snapshot)
        holder = _upsert_holder(conn, env, path, snap, agent, reads, predicates)
        if snap != head:
            env.tracker.notify(conn, holder, head, env.tracker.stale(conn, holder, head))
        return holder


def remove_note(env: Environment, path: str) -> None:
    """Delete ``path``'s note holder and all of its pinned dependency rows."""
    with env.store.tx() as conn:
        _delete_holder(conn, note_id(path))


def _projection_unchanged(
    env: Environment, old_blob: str, new_blob: str, query: str
) -> bool:
    if old_blob == new_blob:
        return True
    if old_blob == NULL_OID or new_blob == NULL_OID:
        return False
    blobs = env.repo.cat_blobs([old_blob, new_blob])
    old_src = decode_blob_bytes(blobs[old_blob])
    new_src = decode_blob_bytes(blobs[new_blob])
    if old_src is None or new_src is None:
        return False
    r_old = evaluate_projection(old_src, query)
    r_new = evaluate_projection(new_src, query)
    return r_old is not None and r_new is not None and r_old.digest == r_new.digest


def _filter_reread_before_note_write(
    conn: Any,
    env: Environment,
    pub_txn: str,
    old_oid: str,
    new_oid: str,
    note_path: str,
    changed_paths: Set[str],
    staged: set[str],
    read_paths: List[str],
    predicates: List[str],
    projections: List[Tuple[str, str]],
) -> Tuple[
    List[str],
    List[str],
    ProjectionPins,
    Dict[str, Tuple[str, str]],
    Dict[str, Tuple[str, str]],
]:
    """Relational partition of ``pub_txn``'s note dependencies using ``txn.refreshed``
    and the immutable ``write_set.note_deps`` snapshot captured when ``note_path`` was written."""
    txn_row = conn.execute("SELECT refreshed FROM txn WHERE id=?", (pub_txn,)).fetchone()
    refreshed_count = int(txn_row["refreshed"]) if txn_row is not None else 0
    w_row = conn.execute(
        "SELECT write_seq, note_deps FROM write_set WHERE txn=? AND path=?",
        (pub_txn, note_path),
    ).fetchone()
    note_w_seq = int(w_row["write_seq"]) if w_row is not None else 0
    raw_nd = w_row["note_deps"] if w_row is not None else None
    if note_w_seq == 0 or not raw_nd:
        return read_paths, predicates, dict.fromkeys(projections), {}, {}

    snap = json.loads(str(raw_nd))
    if refreshed_count == 0:
        # A later read (including a failed edit) did not inform this draft.
        observed = {p for p, _, _ in snap.get("reads", [])}
        return (
            [p for p in read_paths if p in observed or p in staged],
            [pat for pat, _, _ in snap.get("preds", [])],
            {(p, q): None for p, q, _, _ in snap.get("projs", [])},
            {},
            {},
        )
    file_causes: Dict[str, str] = {}
    search_causes: Dict[str, str] = {}
    for kind_n, tgt_n, cause_n in conn.execute(
        "SELECT kind, target, cause FROM notification WHERE txn=? ORDER BY id ASC",
        (pub_txn,),
    ).fetchall():
        if str(kind_n) == "file":
            file_causes[str(tgt_n)] = str(cause_n)
        elif str(kind_n) == "search":
            search_causes[str(tgt_n)] = str(cause_n)

    pub_history: List[Tuple[str, str]] = [(old_oid, new_oid)] + [
        (str(po), str(pn))
        for po, pn in conn.execute(
            "SELECT old_oid, new_oid FROM publication WHERE state='PUBLISHED' ORDER BY id DESC"
        ).fetchall()
    ]

    def _file_cause(p: str) -> str:
        if p in file_causes:
            return file_causes[p]
        for p_old, p_new in pub_history:
            if env.repo.blob_at(p_old, p) != env.repo.blob_at(p_new, p):
                return p_new
        return new_oid

    def _search_cause(pat: str, exclude: Set[str]) -> str:
        if pat in search_causes:
            return search_causes[pat]
        for p_old, p_new in pub_history:
            if (set(env.repo.grep(p_old, pat)) - exclude) != (
                set(env.repo.grep(p_new, pat)) - exclude
            ):
                return p_new
        return new_oid

    fresh_proj_keys: Set[Tuple[str, str]] = set()
    fresh_proj_seq: Dict[Tuple[str, str], int] = {}
    invalid_projs: List[Tuple[str, str, int, str]] = []
    for p_item, q_item, pq_obs_item, pq_seq_item in snap.get("projs", []):
        p, q = str(p_item), str(q_item)
        pq_obs = str(pq_obs_item)
        pq_seq = int(pq_seq_item)
        new_b = env.repo.blob_at(new_oid, p)
        if _projection_unchanged(env, pq_obs, new_b, q):
            fresh_proj_keys.add((p, q))
            fresh_proj_seq[(p, q)] = pq_seq
        else:
            invalid_projs.append((p, q, pq_seq, pq_obs))

    snap_snap = str(snap.get("snapshot") or old_oid)
    snap_read_paths = {str(p_i) for p_i, _, _ in snap.get("reads", [])} | {
        str(p_i) for p_i, _, _, _ in snap.get("projs", [])
    }
    whole_obs: Dict[str, Tuple[int, str]] = {}
    for p_item, w_obs_item, w_seq_item in snap.get("writes", []):
        whole_obs[str(p_item)] = (int(w_seq_item), str(w_obs_item))
    for p_w, base_bw, new_bw, w_seq_r, w_obs_r in conn.execute(
        "SELECT path, base_blob, new_blob, write_seq, obs_blob "
        "FROM write_set WHERE txn=? AND path<>?",
        (pub_txn, note_path),
    ).fetchall():
        p = str(p_w)
        nb = str(new_bw)
        if (
            p not in whole_obs
            and p not in snap_read_paths
            and str(w_obs_r or nb) == nb
            and p not in file_causes
            and str(base_bw) == env.repo.blob_at(snap_snap, p)
        ):
            whole_obs[p] = (int(w_seq_r), nb)

    for p_item, r_obs_item, r_seq_item in snap.get("reads", []):
        p = str(p_item)
        r_seq = int(r_seq_item)
        r_obs = str(r_obs_item)
        if p not in whole_obs or r_seq >= whole_obs[p][0]:
            whole_obs[p] = (r_seq, r_obs)

    best_stale_file: Dict[str, Tuple[int, Tuple[str, str]]] = {}
    stale_projs: ProjectionPins = {}
    for p, q, pq_seq, pq_obs in invalid_projs:
        new_b = env.repo.blob_at(new_oid, p)
        if p in whole_obs and whole_obs[p][0] >= pq_seq and whole_obs[p][1] == new_b:
            continue
        new_src = (
            None
            if new_b == NULL_OID
            else decode_blob_bytes(env.repo.cat_blobs([new_b])[new_b])
        )
        if new_src is not None and any(
            fp == p
            and fresh_proj_seq[(fp, fq)] >= pq_seq
            and bool(_subsumed_projection_queries([q], fq, new_src))
            for fp, fq in fresh_proj_keys
        ):
            continue
        if pq_obs != new_b:
            stale_projs[p, q] = pq_obs
            if p not in best_stale_file or pq_seq >= best_stale_file[p][0]:
                best_stale_file[p] = (pq_seq, (pq_obs, _file_cause(p)))

    fresh_whole_paths: Set[str] = set()
    for p, (r_seq, r_obs) in whole_obs.items():
        new_b = env.repo.blob_at(new_oid, p)
        if r_obs == new_b:
            if p not in best_stale_file or r_seq > best_stale_file[p][0]:
                best_stale_file.pop(p, None)
                fresh_whole_paths.add(p)
        else:
            if p not in best_stale_file or r_seq >= best_stale_file[p][0]:
                best_stale_file[p] = (r_seq, (r_obs, _file_cause(p)))

    stale_file_seeds = {p: pair for p, (_, pair) in best_stale_file.items()}
    filt_reads = [p for p in read_paths if p not in stale_file_seeds and p in fresh_whole_paths]
    # The draft snapshot survives even when refresh falls back to a whole-file read.
    whole_seeds = {
        p for p, (seq, _) in best_stale_file.items() if p in whole_obs and whole_obs[p][0] >= seq
    }
    filt_projs: ProjectionPins = {
        key: stale_projs.get(key)
        for key in fresh_proj_keys | stale_projs.keys()
        if key[0] not in whole_seeds
    }

    filt_preds: List[str] = []
    stale_search_seeds: Dict[str, Tuple[str, str]] = {}
    self_written = {note_path} | (changed_paths & fresh_whole_paths)
    for pat_item, p_obs_item, _ in snap.get("preds", []):
        pat = str(pat_item)
        obs_set = set(filter(None, str(p_obs_item).split("\n")))
        new_set = set(env.repo.grep(new_oid, pat))
        eff_obs = (obs_set - self_written) | (new_set & self_written)
        if eff_obs == new_set:
            filt_preds.append(pat)
        else:
            stale_search_seeds[pat] = ("\n".join(sorted(eff_obs)), _search_cause(pat, self_written))

    return filt_reads, filt_preds, filt_projs, stale_file_seeds, stale_search_seeds


def sync_published_notes(
    conn: Any,
    env: Environment,
    pub_txn: str,
    old_oid: str,
    new_oid: str,
    declared: Sequence[str] = (),
) -> List[str]:
    """Update or remove note holders touched by a newly published commit."""
    changed = env.repo.changed(old_oid, new_oid)
    changed_paths = set(changed)
    # A rewrite can observe new inputs without changing the output bytes.
    staged = {r[0] for r in conn.execute("SELECT path FROM write_set WHERE txn=?", (pub_txn,))}
    tracked = {
        p
        for p in changed_paths | staged
        if p in declared
        or p in NOTE_PATHS
        or conn.execute("SELECT 1 FROM txn WHERE id=? AND state='NOTE'", (note_id(p),)).fetchone()
        is not None
    }
    if not tracked:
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
    # Co-writes pin physical versions but are not themselves derivation edges.
    write_only = {
        p
        for (p,) in conn.execute(
            "SELECT path FROM write_set WHERE txn=? AND was_read=0 AND obs_seq=write_seq "
            "EXCEPT SELECT path FROM read_set WHERE txn=? "
            "EXCEPT SELECT path FROM projection_read WHERE txn=?",
            (pub_txn, pub_txn, pub_txn),
        )
    }
    touched: List[str] = []
    for path in sorted(tracked):
        holder = note_id(path)
        if path in changed and changed[path][1] == NULL_OID:
            _delete_holder(conn, holder)
        else:
            prior_inputs = {
                p
                for (p,) in conn.execute(
                    "SELECT path FROM read_set WHERE txn=? AND is_input=1 "
                    "UNION SELECT path FROM projection_read WHERE txn=?",
                    (holder, holder),
                )
            }
            f_reads, f_preds, f_projs, s_files, s_searches = _filter_reread_before_note_write(
                conn,
                env,
                pub_txn,
                old_oid,
                new_oid,
                path,
                changed_paths,
                staged,
                read_paths,
                predicates,
                projections,
            )
            _merge_holder(
                conn,
                env,
                path,
                new_oid,
                "note",
                f_reads,
                f_preds,
                f_projs,
                stale_file_seeds=s_files,
                stale_search_seeds=s_searches,
                stale_base_snapshot=old_oid,
            )
            conn.executemany(
                "UPDATE read_set SET is_input=0 WHERE txn=? AND path=?",
                [(holder, p) for p in write_only - prior_inputs],
            )
        touched.append(path)
    return touched


def indirect_warning(path: str, parent: str) -> str:
    return f"[rtxn] Stale note warning: {path} depends on stale {parent}. Recheck before reuse."


def indirect_notes(
    conn: Any, direct: Iterable[str], workspace: str = ""
) -> Iterable[tuple[str, str]]:
    """Yield one shortest witness per dependent view; never persist inferred edges."""
    seen = set(direct)
    if not seen:
        return
    children: dict[str, list[str]] = defaultdict(list)
    rows = conn.execute(
        "SELECT r.path, t.id, t.task FROM read_set r JOIN txn t ON t.id=r.txn "
        "WHERE t.state='NOTE' AND t.workspace IN (?, '-') AND r.is_input=1 "
        "UNION SELECT p.path, t.id, t.task FROM projection_read p JOIN txn t ON t.id=p.txn "
        "WHERE t.state='NOTE' AND t.workspace IN (?, '-') ORDER BY 1, 2",
        (workspace, workspace),
    )
    for parent, holder, task in rows:
        # Passive worktrees can qualify the ID with a workspace; their task holds the path.
        child = task if workspace else holder.removeprefix(NOTE_PREFIX)
        children[parent].append(child)
    todo = deque(sorted(seen))
    while todo:
        parent = todo.popleft()
        for child in children.get(parent, ()):
            if child not in seen:
                seen.add(child)
                todo.append(child)
                yield child, parent


def stale_notes(env: Environment) -> List[StaleNote]:
    """Check direct inputs at one head, then follow registered view dependencies."""
    env.labels.sync(env.repo)
    with env.store.read_tx() as conn:
        # The first SELECT pins the metadata snapshot. Release the lock before scanning.
        with file_lock(os.path.join(env.root, PUBLISH_LOCK_FILE)):
            holders = conn.execute(
                "SELECT id, snapshot FROM txn WHERE state='NOTE' ORDER BY id"
            ).fetchall()
            main = env.repo.resolve(MAIN_REF)
        return _stale_notes_at(conn, env, main, holders)


def _stale_notes_at(
    conn: Any, env: Environment, main: str, holders: Sequence[Any]
) -> list[StaleNote]:
    from .gateway import Delta, _file_delta, _search_delta

    out: dict[str, StaleNote] = {}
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
        out[path] = StaleNote(path, env.labels.name(snap), tuple(deltas))
    if out:
        snapshots = {r["id"]: r["snapshot"] for r in holders}
        for path, parent in indirect_notes(conn, out):
            out[path] = StaleNote(
                path, env.labels.name(snapshots[note_id(path)]), out[parent].deltas, parent
            )
    return list(out.values())


def render_note_warnings(items: Sequence[StaleNote]) -> str:
    return "\n\n".join(item.render() for item in items)
