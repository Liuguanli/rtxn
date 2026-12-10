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

import csv
import io
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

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
    predicates: Iterable[str] = (),
    projections: Iterable[Tuple[str, str]] = (),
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
    for p_path, p_query in sorted({(p, q) for p, q in projections if p and p != path}):
        if p_path not in whole_set:
            _record_note_projection(conn, env, holder, snapshot, p_path, p_query)
            proj_paths.add(p_path)
    if stale_file_seeds or stale_search_seeds:
        pre_stale = env.tracker.stale(conn, holder, snapshot)
        pre_stale_files = {d.target for d in pre_stale if d.kind == "file"}
        pre_stale_searches = {d.target for d in pre_stale if d.kind == "search"}
        for rel, (old_blob, _) in sorted((stale_file_seeds or {}).items()):
            if not rel or rel == path or rel in pre_stale_files:
                continue
            conn.execute("DELETE FROM read_set WHERE txn=? AND path=?", (holder, rel))
            conn.execute("DELETE FROM projection_read WHERE txn=? AND path=?", (holder, rel))
            conn.execute(
                "INSERT INTO read_set(txn, path, blob) VALUES (?, ?, ?)",
                (holder, rel, old_blob),
            )
        for pat, (old_res, _) in sorted((stale_search_seeds or {}).items()):
            if not pat or pat in pre_stale_searches:
                continue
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


def _canonical_proj_query(raw_query: str) -> str:
    kind, _, sel = raw_query.partition(":")
    prefix = kind.strip().lower()
    if prefix == "py":
        syms = sorted({s.strip() for s in sel.split(",") if s.strip()})
        return f"py:{','.join(syms)}"
    if prefix == "csv":
        body = sel.strip()
        if "=" in body:
            c_name, t_val = [part.strip() for part in body.split("=", 1)]
            return f"csv:{c_name}={t_val}"
        return f"csv:{body}"
    return raw_query.strip()


def _refresh_cutoff(
    refresh_events: List[Tuple[int, Optional[int]]],
    oid_to_idx: Dict[str, int],
    cause_oid: str,
    last_refresh: int,
) -> int:
    cause_idx = oid_to_idx.get(cause_oid)
    if cause_idx is not None:
        for seq_r, r_idx in refresh_events:
            if r_idx is not None and r_idx >= cause_idx:
                return seq_r
    return last_refresh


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


def _post_obs_notif(
    entries: Sequence[Tuple[str, str, int]], obs_seq: int
) -> Optional[Tuple[str, str]]:
    later = [(old_v, cause_v) for old_v, cause_v, c_seq in entries if c_seq > obs_seq]
    if not later:
        return None
    return later[0][0], later[-1][1]


def _filter_reread_before_note_write(
    conn: Any,
    env: Environment,
    pub_txn: str,
    new_oid: str,
    note_path: str,
    written_paths: Set[str],
    read_paths: List[str],
    predicates: List[str],
    projections: List[Tuple[str, str]],
) -> Tuple[
    List[str],
    List[str],
    List[Tuple[str, str]],
    Dict[str, Tuple[str, str]],
    Dict[str, Tuple[str, str]],
]:
    """Partition ``pub_txn``'s note dependencies across ``refresh()`` into fresh
    dependencies and invalidated pre-refresh dependencies that were not reread."""
    events = conn.execute(
        "SELECT seq, kind, detail FROM event_log WHERE txn=? ORDER BY seq", (pub_txn,)
    ).fetchall()
    if not events:
        return read_paths, predicates, projections, {}, {}

    last_refresh = max((int(seq) for seq, kind, _ in events if kind == "refresh()"), default=-1)
    if last_refresh < 0:
        return read_paths, predicates, projections, {}, {}

    note_writes = {f"write({note_path})", f"edit({note_path})", f"capture({note_path})"}
    bad_details = ("FAILED", "DENIED", "back to the snapshot version")
    write_seqs = [
        int(seq)
        for seq, kind, detail in events
        if kind in note_writes and not str(detail).startswith(bad_details)
    ]
    if not write_seqs:
        return [], [], [], {}, {}
    last_note_write = max(write_seqs)

    env.labels.sync(env.repo)
    chain = env.repo.run(["rev-list", "--reverse", "--first-parent", MAIN_REF]).stdout.split()
    oid_to_idx: Dict[str, int] = {oid: i for i, oid in enumerate(chain)}
    lbl_to_idx: Dict[str, int] = {}
    for oid, i in oid_to_idx.items():
        lbl_to_idx[env.labels.name(oid)] = i
        lbl_to_idx[oid[:7]] = i
        lbl_to_idx[oid] = i
    refresh_events: List[Tuple[int, Optional[int]]] = []
    for seq_r, kind_r, detail_r in events:
        if str(kind_r) == "refresh()":
            det_s = str(detail_r)
            snap_lbl = det_s[6:].split(";", 1)[0].strip() if det_s.startswith("now @ ") else ""
            refresh_events.append((int(seq_r), lbl_to_idx.get(snap_lbl)))

    file_notif_list: Dict[str, List[Tuple[str, str, int]]] = {}
    search_notif_list: Dict[str, List[Tuple[str, str, int]]] = {}
    for kind_n, tgt_n, old_n, cause_n in conn.execute(
        "SELECT kind, target, old_value, cause FROM notification WHERE txn=? ORDER BY id ASC",
        (pub_txn,),
    ).fetchall():
        tgt_s, old_s, cause_s = str(tgt_n), str(old_n), str(cause_n)
        c_seq = _refresh_cutoff(refresh_events, oid_to_idx, cause_s, last_refresh)
        if str(kind_n) == "file":
            file_notif_list.setdefault(tgt_s, []).append((old_s, cause_s, c_seq))
        elif str(kind_n) == "search":
            search_notif_list.setdefault(tgt_s, []).append((old_s, cause_s, c_seq))

    proj_set = set(projections)
    cand_paths = set(read_paths) | {p for p, _ in projections}
    obs_reads_max_seq: Dict[str, int] = {
        w: last_note_write for w in written_paths if w not in file_notif_list
    }
    obs_projs_max_seq: Dict[Tuple[str, str], int] = {}
    obs_preds_max_seq: Dict[str, int] = {}

    for seq_raw, kind_raw, detail_raw in events:
        seq = int(seq_raw)
        detail = str(detail_raw)
        if seq > last_note_write or detail.startswith(("FAILED", "DENIED")):
            continue
        kind = str(kind_raw)
        if kind.startswith(("write(", "edit(", "capture(")) and kind.endswith(")"):
            if not detail.startswith("back to the snapshot version"):
                w_path = kind[kind.index("(") + 1 : -1]
                if w_path in written_paths:
                    obs_reads_max_seq[w_path] = seq
        elif kind.startswith("read(") and kind.endswith(")"):
            inner = kind[5:-1]
            if inner in cand_paths:
                obs_reads_max_seq[inner] = seq
            else:
                for cp in sorted(cand_paths, key=len, reverse=True):
                    prefix = f"{cp}, "
                    if inner.startswith(prefix):
                        r_query = inner[len(prefix) :]
                        norm_q = _canonical_proj_query(r_query)
                        if (cp, norm_q) in proj_set or detail.startswith("own tentative slice"):
                            obs_projs_max_seq[(cp, norm_q)] = seq
                        else:
                            obs_reads_max_seq[cp] = seq
                        break
        elif kind.startswith('search("') and kind.endswith('")'):
            obs_preds_max_seq[kind[8:-2]] = seq
        elif kind.startswith("search(") and kind.endswith(")"):
            obs_preds_max_seq[kind[7:-1]] = seq

    fresh_proj_keys: Set[Tuple[str, str]] = set()
    invalid_projs: List[Tuple[str, str, int, Tuple[str, str]]] = []
    for (p, q), pq_seq in obs_projs_max_seq.items():
        if p not in file_notif_list:
            fresh_proj_keys.add((p, q))
            continue
        post_pair = _post_obs_notif(file_notif_list[p], pq_seq)
        if post_pair is None:
            fresh_proj_keys.add((p, q))
        else:
            new_blob = env.repo.blob_at(new_oid, p)
            if _projection_unchanged(env, post_pair[0], new_blob, q):
                fresh_proj_keys.add((p, q))
            else:
                invalid_projs.append((p, q, pq_seq, post_pair))

    best_stale_file: Dict[str, Tuple[int, Tuple[str, str]]] = {}
    for p, q, pq_seq, post_pair in invalid_projs:
        r_seq_whole = obs_reads_max_seq.get(p, -1)
        if r_seq_whole >= pq_seq and _post_obs_notif(file_notif_list[p], r_seq_whole) is None:
            continue
        new_blob = env.repo.blob_at(new_oid, p)
        new_src = (
            None
            if new_blob == NULL_OID
            else decode_blob_bytes(env.repo.cat_blobs([new_blob])[new_blob])
        )
        if new_src is not None and any(
            fp == p
            and obs_projs_max_seq[(fp, fq)] >= pq_seq
            and bool(_subsumed_projection_queries([q], fq, new_src))
            for fp, fq in fresh_proj_keys
        ):
            continue
        if p != note_path and post_pair[0] != new_blob:
            if p not in best_stale_file or pq_seq >= best_stale_file[p][0]:
                best_stale_file[p] = (pq_seq, post_pair)

    fresh_whole_paths: Set[str] = set()
    for p, r_seq in obs_reads_max_seq.items():
        if p not in file_notif_list:
            fresh_whole_paths.add(p)
            continue
        post_pair = _post_obs_notif(file_notif_list[p], r_seq)
        if post_pair is None:
            fresh_whole_paths.add(p)
            best_stale_file.pop(p, None)
        else:
            new_blob = env.repo.blob_at(new_oid, p)
            if post_pair[0] == new_blob:
                if p not in best_stale_file:
                    fresh_whole_paths.add(p)
            elif p != note_path:
                if p not in best_stale_file or r_seq >= best_stale_file[p][0]:
                    best_stale_file[p] = (r_seq, post_pair)

    stale_file_seeds = {p: pair for p, (_, pair) in best_stale_file.items()}
    filt_reads = [p for p in read_paths if p not in stale_file_seeds and p in fresh_whole_paths]
    filt_projs = [
        (p, q)
        for (p, q) in projections
        if p not in stale_file_seeds and (p, q) in fresh_proj_keys
    ]

    def _pred_max_seq(pat: str) -> int:
        return max(obs_preds_max_seq.get(pat, -1), obs_preds_max_seq.get(repr(pat), -1))

    filt_preds: List[str] = []
    stale_search_seeds: Dict[str, Tuple[str, str]] = {}
    for p in predicates:
        p_seq = _pred_max_seq(p)
        if p_seq < 0:
            continue
        if p not in search_notif_list:
            filt_preds.append(p)
        else:
            post_search = _post_obs_notif(search_notif_list[p], p_seq)
            if post_search is None or post_search[0] == "\n".join(env.repo.grep(new_oid, p)):
                filt_preds.append(p)
            else:
                stale_search_seeds[p] = post_search

    return filt_reads, filt_preds, filt_projs, stale_file_seeds, stale_search_seeds


def sync_published_notes(
    conn: Any, env: Environment, pub_txn: str, old_oid: str, new_oid: str
) -> List[str]:
    """Update or remove note holders touched by a newly published commit."""
    changed = env.repo.changed(old_oid, new_oid)
    if not changed:
        return []
    written_paths = {
        r[0]
        for r in conn.execute("SELECT path FROM write_set WHERE txn=?", (pub_txn,)).fetchall()
    }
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
            f_reads, f_preds, f_projs, s_files, s_searches = _filter_reread_before_note_write(
                conn,
                env,
                pub_txn,
                new_oid,
                path,
                written_paths,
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
