"""Command-line interface and Copilot CLI lifecycle hooks for ``rtxn``.

Subcommands:
  rtxn status [--cwd DIR | --root ENV] [--json]
  rtxn gc [--cwd DIR | --root ENV] [--dry-run] [--include-paused] [--keep-log] [--no-vacuum]
  rtxn pause | resume | finish [--cwd DIR | --root ENV] [--session ID | --all]
  rtxn install [--repo DIR | --user] [--force]
  rtxn hook <start|prompt|pre|post|stop|end> [--cwd DIR] [--product PRODUCT]
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import logging
import os
import re
import shlex
import sqlite3
import sys
import tempfile
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from .deps import DependencyTracker, reconcile_directory_reads
from .env import PUBLISH_LOCK_FILE, file_lock, open_environment
from .gateway import _file_delta
from .gc import TABLES as GC_TABLES
from .gc import collect as collect_env
from .gitstore import MAIN_REF, NULL_OID, Repo, git
from .hooks import (
    CONTEXT_EVENTS,
    PRODUCTS,
    _clip,
    _context,
    _format_context,
    _stop_block_reply,
    observed,
    parse_event,
    read_stdin_utf8,
)
from .notes import NOTE_PATHS, NOTE_PREFIX, indirect_notes, indirect_warning
from .projections import evaluate_projection
from .store import BaseStore, is_postgres, open_store
from .substrate import (
    FilesystemSubstrate,
    GitSubstrate,
    WorkspaceSubstrate,
    detect_substrate,
    ensure_private_dir,
    git_worktree_info,
    has_workspace_marker,
    is_strict_subpath,
    is_uri_workspace,
    load_substrate_from_state_root,
    read_substrate_text,
    render_substrate_delta,
    rtxn_home_dir,
    same_or_subpath,
    save_substrate_meta,
)

logger = logging.getLogger("rtxn.cli")

INSTALL_TARGETS = ("copilot", "claude", "codex", "cursor", "all")

KNOWN_FILE = "workspaces.json"
LOCK_FILE = "rtxn.lock"
STORE_URL_FILE = "store.url"
NOTE_SET = frozenset(NOTE_PATHS)
FINISHED_STATES: tuple[str, ...] = ("COMMITTED", "ABORTED")
LIVE_STATES: tuple[str, ...] = ("ACTIVE", "REPAIR", "PAUSED")
ALL_TABLES: tuple[str, ...] = (
    "txn",
    "read_set",
    "predicate_read",
    "projection_read",
    "write_set",
    "notification",
    "publication",
    "event_log",
)
T = TypeVar("T")


@dataclass(frozen=True)
class TargetEnv:
    root: str
    db_url: str
    workspace: str | None
    git_dir: str | None
    is_full_env: bool
    substrate: WorkspaceSubstrate | None = None


def _lock_path(target: TargetEnv) -> str:
    name = PUBLISH_LOCK_FILE if target.is_full_env else LOCK_FILE
    return os.path.join(target.root, name)


def _quote_table(table: str) -> str:
    if table not in ALL_TABLES:
        raise ValueError(f"Invalid table name: {table!r}")
    return f'"{table}"'


def _fmt_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.1f} KB"
    return f"{num_bytes / (1024.0 * 1024.0):.2f} MB"


def _git_info(cwd: str) -> tuple[str, str] | None:
    """Return (worktree_toplevel, git_common_dir) if ``cwd`` is inside a Git worktree."""
    return git_worktree_info(cwd)


def _read_store_url(root: str) -> str:
    url_file = os.path.join(root, STORE_URL_FILE)
    if os.path.isfile(url_file):
        with open(url_file, encoding="utf-8") as handle:
            return handle.read().strip()
    return os.path.join(root, "txn.db")


def resolve_target(
    root: str | None = None,
    cwd: str | None = None,
    create: bool = False,
) -> TargetEnv | None:
    if root:
        abs_root = os.path.realpath(root)
        db_url = _read_store_url(abs_root)
        protected = os.path.join(abs_root, "protected.git")
        is_full = os.path.isdir(protected)
        if not create and not is_postgres(db_url) and not os.path.isfile(db_url):
            return None
        if create:
            ensure_private_dir(abs_root)
        sub_from_root = None if is_full else load_substrate_from_state_root(abs_root)
        ws_from_root = sub_from_root.workspace if sub_from_root is not None else None
        git_from_root = (
            protected
            if is_full
            else (sub_from_root.git_dir if isinstance(sub_from_root, GitSubstrate) else None)
        )
        return TargetEnv(abs_root, db_url, ws_from_root, git_from_root, is_full, sub_from_root)

    raw_cwd = cwd or os.getcwd()
    if not is_uri_workspace(raw_cwd):
        base_cwd = os.path.realpath(raw_cwd)
        if os.path.isfile(os.path.join(base_cwd, "txn.db")) or os.path.isfile(
            os.path.join(base_cwd, STORE_URL_FILE)
        ):
            return resolve_target(root=base_cwd, create=create)
    else:
        base_cwd = raw_cwd

    sub = detect_substrate(base_cwd)
    if sub is None:
        return None
    rtxn_root = sub.state_root
    db_url = _read_store_url(rtxn_root)
    if not create and not is_postgres(db_url) and not os.path.isfile(db_url):
        return None
    if create:
        ensure_private_dir(rtxn_root)
        save_substrate_meta(sub)
    git_dir = sub.git_dir if isinstance(sub, GitSubstrate) else None
    return TargetEnv(rtxn_root, db_url, sub.workspace, git_dir, False, sub)


def _load_json(path: str, default: T) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _fsync_dir(folder: str) -> None:
    if os.name == "nt":
        return
    try:
        dirfd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dirfd)
    except OSError:
        pass
    finally:
        os.close(dirfd)


def _save_json_atomic(path: str, data: object, public_read: bool = False) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, suffix=".tmp")
    closed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            closed = True
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if public_read:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        _fsync_dir(parent)
    except BaseException:
        if not closed:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _scan_workspace(ws: str, substrate: WorkspaceSubstrate | None = None) -> dict[str, str]:
    """Hash regular tracked/untracked files inside ``ws`` via its active substrate."""
    active = substrate if substrate is not None else detect_substrate(ws)
    return active.scan() if active is not None else {}


def _saw(conn: Any, txn_id: str, path: str, blob: str, *, is_input: bool = True) -> None:
    conn.execute(
        "INSERT INTO read_set(txn, path, blob, is_input) VALUES (?,?,?,?) "
        "ON CONFLICT(txn, path) DO UPDATE SET blob=excluded.blob, "
        "is_input=CASE WHEN read_set.is_input=1 THEN 1 ELSE excluded.is_input END",
        (txn_id, path, blob, int(is_input)),
    )


def _sync_note_holder(
    conn: Any,
    writer_txn: str,
    note_path: str,
    new_blob: str,
    head_oid: str,
    ws: str,
) -> None:
    holder = f"{NOTE_PREFIX}{note_path}"
    owner = conn.execute("SELECT workspace FROM txn WHERE id=?", (holder,)).fetchone()
    if owner is not None and owner[0] not in ("-", ws):
        holder = f"{holder}@{ws}"
    elif owner is None:
        existing = conn.execute(
            "SELECT id FROM txn WHERE task=? AND state='NOTE' AND workspace=?", (note_path, ws)
        ).fetchone()
        if existing is not None:
            holder = str(existing[0])
    if new_blob == NULL_OID:
        for tbl in ("read_set", "predicate_read", "projection_read", "notification"):
            conn.execute(f"DELETE FROM {_quote_table(tbl)} WHERE txn=?", (holder,))
        conn.execute("DELETE FROM txn WHERE id=? AND state='NOTE'", (holder,))
        return
    conn.execute(
        "INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
        "VALUES (?, 'note', ?, ?, 'NOTE', ?) "
        "ON CONFLICT(id) DO UPDATE SET snapshot=excluded.snapshot, workspace=excluded.workspace",
        (holder, note_path, head_oid, ws),
    )
    rows = conn.execute(
        "SELECT path, blob, is_input FROM read_set WHERE txn=? AND path != ?",
        (writer_txn, note_path),
    ).fetchall()
    for row in rows:
        _saw(conn, holder, str(row["path"]), str(row["blob"]), is_input=bool(row["is_input"]))
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='file' AND target=?",
            (holder, str(row["path"])),
        )


def _queue_file_notifications(
    conn: Any,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    actor_txn: str | None,
    cause_label: str,
    path: str,
    new_blob: str,
) -> list[str]:
    query = (
        "SELECT r.txn, r.blob, t.state FROM read_set r JOIN txn t ON t.id = r.txn "
        "WHERE r.path=? AND t.state IN ('ACTIVE','REPAIR','PAUSED','NOTE') AND r.blob != ? "
        "AND t.workspace IN (?, '-')"
    )
    ws = substrate.workspace if substrate else "-"
    params: tuple[Any, ...] = (path, new_blob, ws)
    if actor_txn is not None:
        query += " AND r.txn != ?"
        params += (actor_txn,)
    query += " ORDER BY r.txn"

    notified: list[str] = []
    seen_holders: set[str] = set()
    for row in conn.execute(query, params).fetchall():
        other, seen, st = str(row["txn"]), str(row["blob"]), str(row["state"])
        seen_holders.add(other)
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='file' AND target=? "
            "AND (delivered=0 OR new_value=?)",
            (other, path, new_blob),
        )
        conn.execute(
            "INSERT INTO notification(txn, cause, kind, target, old_value, new_value) "
            "VALUES (?, ?, 'file', ?, ?, ?) ON CONFLICT DO NOTHING",
            (other, cause_label, path, seen, new_blob),
        )
        if st == "ACTIVE":
            conn.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (other,))
        notified.append(f"{other}[{path}]")

    p_query = (
        "SELECT pr.txn, pr.query, pr.blob, pr.digest, t.state "
        "FROM projection_read pr JOIN txn t ON t.id = pr.txn "
        "WHERE pr.path=? AND t.state IN ('ACTIVE','REPAIR','PAUSED','NOTE') AND pr.blob != ? "
        "AND t.workspace IN (?, '-')"
    )
    p_params: tuple[Any, ...] = (path, new_blob, ws)
    if actor_txn is not None:
        p_query += " AND pr.txn != ?"
        p_params += (actor_txn,)
    p_rows = conn.execute(p_query + " ORDER BY pr.txn, pr.query", p_params).fetchall()
    if p_rows:
        new_src = read_substrate_text(substrate, repo, new_blob)
        for prow in p_rows:
            other = str(prow["txn"])
            if other in seen_holders:
                continue
            proj_res = (
                evaluate_projection(new_src, str(prow["query"]))
                if new_src is not None and new_blob != NULL_OID
                else None
            )
            if proj_res is not None and proj_res.digest == str(prow["digest"]):
                continue
            seen_holders.add(other)
            seen_blob, st = str(prow["blob"]), str(prow["state"])
            conn.execute(
                "DELETE FROM notification WHERE txn=? AND kind='file' AND target=? "
                "AND (delivered=0 OR new_value=?)",
                (other, path, new_blob),
            )
            conn.execute(
                "INSERT INTO notification(txn, cause, kind, target, old_value, new_value) "
                "VALUES (?, ?, 'file', ?, ?, ?) ON CONFLICT DO NOTHING",
                (other, cause_label, path, seen_blob, new_blob),
            )
            if st == "ACTIVE":
                conn.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (other,))
            notified.append(f"{other}[{path}]")

    # Clear obsolete undelivered file notifications on holders whose recorded view matches new_blob
    pend_rows = conn.execute(
        "SELECT DISTINCT n.txn, t.state FROM notification n JOIN txn t ON t.id = n.txn "
        "WHERE n.kind='file' AND n.target=? AND n.delivered=0 "
        "AND t.state IN ('ACTIVE','REPAIR','PAUSED','NOTE') AND t.workspace IN (?, '-')",
        (path, ws),
    ).fetchall()
    for p_txn_r, p_st_r in pend_rows:
        p_txn, p_st = str(p_txn_r), str(p_st_r)
        if p_txn in seen_holders or p_txn == actor_txn:
            continue
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='file' AND target=? AND delivered=0",
            (p_txn, path),
        )
        if p_st == "REPAIR":
            rem = int(
                conn.execute(
                    "SELECT COUNT(*) FROM notification WHERE txn=? AND delivered=0",
                    (p_txn,),
                ).fetchone()[0]
            )
            if rem == 0:
                conn.execute("UPDATE txn SET state='ACTIVE' WHERE id=?", (p_txn,))
    return notified


def _render_blob_delta(
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    old_oid: str,
    new_oid: str,
    target: str,
) -> tuple[str, str]:
    return render_substrate_delta(substrate, repo, old_oid, new_oid, target, _file_delta)


def _deliver_notifications(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    txn_id: str,
    current_blobs: Mapping[str, str],
) -> list[str]:
    with store.tx() as conn:
        rows = conn.execute(
            "SELECT * FROM notification WHERE txn=? AND delivered=0 ORDER BY id",
            (txn_id,),
        ).fetchall()
        if not rows:
            return []
        conn.execute("UPDATE notification SET delivered=1 WHERE txn=? AND delivered=0", (txn_id,))
        for row in rows:
            target = str(row["target"])
            _saw(conn, txn_id, target, current_blobs.get(target, NULL_OID))
        conn.execute(
            "UPDATE txn SET state='ACTIVE', refreshed=refreshed+1 WHERE id=?",
            (txn_id,),
        )
        conn.execute(
            "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
            (
                txn_id,
                txn_id,
                "notified",
                ", ".join(f"{r['target']} (by {r['cause']})" for r in rows),
            ),
        )

    rendered: list[str] = []
    for row in rows:
        target = str(row["target"])
        headline, diff = _render_blob_delta(
            substrate, repo, str(row["old_value"]), str(row["new_value"]), target
        )
        rendered.append(f"{target} changed ({row['cause']}): {headline}\n{diff}".rstrip())
    return rendered


def _stale_note_messages(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    hook_state: dict[str, Any],
) -> list[str]:
    rows = store.conn.execute(
        "SELECT n.id, t.task, n.target, n.old_value, n.new_value "
        "FROM notification n JOIN txn t ON t.id = n.txn "
        "WHERE t.state='NOTE' AND t.workspace IN (?, '-') AND n.delivered=0 ORDER BY n.id",
        (substrate.workspace if substrate else "-",),
    ).fetchall()
    # A note stays stale for other sessions until its dependencies are updated.
    warned = set(hook_state.get("warned_notes", []))
    hook_state["warned_notes"] = [r["id"] for r in rows]
    out: list[str] = []
    causes: dict[str, int] = {}
    for r in rows:
        causes[r["task"]] = r["id"]
        if r["id"] in warned:
            continue
        note_name = str(r["task"])
        target = str(r["target"])
        headline, diff = _render_blob_delta(
            substrate, repo, str(r["old_value"]), str(r["new_value"]), target
        )
        out.append(
            f"[rtxn] Stale note warning: {note_name} depends on {target}, which changed "
            f"({headline}). Re-verify {target} before trusting {note_name}:\n{diff}".rstrip()
        )
    previous = hook_state.get("indirect_notes", {})
    indirect = {}
    for path, parent in indirect_notes(
        store.conn, causes, substrate.workspace if substrate else "-"
    ):
        causes[path] = causes[parent]
        indirect[path] = [parent, causes[parent]]
        if previous.get(path) != indirect[path]:
            out.append(indirect_warning(path, parent))
    hook_state["indirect_notes"] = indirect
    return out


# ------------------------------------------------------------------ Hook handlers
def _session_key(payload: Mapping[str, Any]) -> str:
    raw = str(
        payload.get("sessionId")
        or payload.get("session_id")
        or payload.get("conversation_id")
        or os.environ.get("RTXN_SESSION")
        or "default"
    )
    clean = "".join(ch for ch in raw if ch.isalnum() or ch in "-_")[:40] or "default"
    return clean if clean.startswith("S-") else f"S-{clean}"


def _workspace_session_id(store: BaseStore, txn_id: str, ws: str) -> str:
    """Keep the original ID unless linked Git worktrees share it."""
    scoped = f"{txn_id}@{hashlib.sha256(os.fsencode(ws)).hexdigest()[:16]}"
    owners = dict(
        store.conn.execute("SELECT id, workspace FROM txn WHERE id IN (?,?)", (txn_id, scoped))
    )
    if scoped in owners or owners.get(txn_id, ws) not in (ws, "-"):
        return scoped
    return txn_id


def _payload_cwd(payload: Mapping[str, Any], cwd_override: str | None) -> str:
    raw_cwd = payload.get("cwd")
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        return raw_cwd.strip()
    ws_roots = payload.get("workspace_roots")
    if isinstance(ws_roots, Sequence) and not isinstance(ws_roots, (str, bytes)):
        for item in ws_roots:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return str(cwd_override or os.getcwd())


def _head_oid(ws: str, substrate: WorkspaceSubstrate | None = None) -> str:
    if substrate is not None:
        return substrate.head_id()
    try:
        cp = git(["rev-parse", "HEAD"], cwd=ws, check=False)
    except OSError:
        return NULL_OID
    return cp.stdout.strip() if cp.returncode == 0 and cp.stdout.strip() else NULL_OID


def _sync_workspace_delta(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    known_path: str,
    ws: str,
    actor_txn: str | None,
    cause_label: str,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    all_known: dict[str, dict[str, str]] = _load_json(known_path, {})
    has_prior = ws in all_known
    known = all_known.get(ws, {})
    current = _scan_workspace(ws, substrate=substrate)
    if not has_prior:
        all_known[ws] = current
        _save_json_atomic(known_path, all_known)
        return current, {}, []

    changed = {
        p: (known.get(p, NULL_OID), current.get(p, NULL_OID))
        for p in set(known) | set(current)
        if known.get(p) != current.get(p)
    }
    notified: list[str] = []
    if changed:
        head = _head_oid(ws, substrate=substrate)
        with store.tx() as conn:
            for path, (old, new) in sorted(changed.items()):
                if actor_txn is not None:
                    updated = conn.execute(
                        "UPDATE write_set SET new_blob=? WHERE txn=? AND path=?",
                        (new, actor_txn, path),
                    ).rowcount
                    if updated == 0:
                        conn.execute(
                            "INSERT INTO write_set(txn, path, base_blob, new_blob) "
                            "VALUES (?,?,?,?)",
                            (actor_txn, path, old, new),
                        )
                    _saw(conn, actor_txn, path, new, is_input=False)
                    if path in NOTE_SET:
                        _sync_note_holder(conn, actor_txn, path, new, head, ws)
                elif path in NOTE_SET and new == NULL_OID:
                    _sync_note_holder(conn, "", path, new, head, ws)
                conn.execute(
                    "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                    (cause_label, actor_txn, "write", f"{path} {old[:12]} -> {new[:12]}"),
                )
                notified.extend(
                    _queue_file_notifications(
                        conn, substrate, repo, actor_txn, cause_label, path, new
                    )
                )
        all_known[ws] = current
        _save_json_atomic(known_path, all_known)
    return current, {p: f"{o[:12]}->{n[:12]}" for p, (o, n) in changed.items()}, notified


def _ensure_session_txn(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    txn_id: str,
    ws: str,
) -> tuple[str, bool]:
    row = store.conn.execute("SELECT state FROM txn WHERE id=?", (txn_id,)).fetchone()
    if row is not None:
        prior = str(row["state"])
        if prior in ("ACTIVE", "REPAIR"):
            return prior, False
        verb = "resume" if prior == "PAUSED" else "reopen"
        with store.tx() as conn:
            conn.execute("UPDATE txn SET state='ACTIVE', workspace=? WHERE id=?", (ws, txn_id))
            conn.execute(
                "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                (txn_id, txn_id, verb, f"{verb} from {prior}"),
            )
        return prior, True

    head = _head_oid(ws, substrate=substrate)
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
            "VALUES (?, ?, 'session', ?, 'ACTIVE', ?)",
            (txn_id, txn_id, head, ws),
        )
        conn.execute(
            "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
            (txn_id, txn_id, "begin", f"head {head[:12]}"),
        )
    return "NEW", False


def _checkpoint_sqlite_passive(store: BaseStore) -> None:
    if not is_postgres(store.path):
        try:
            store.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error as exc:
            logger.debug("WAL passive checkpoint skipped: %s", exc)


def _hook_activate(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    known_path: str,
    ws: str,
    txn_id: str,
    payload: Mapping[str, Any],
    product: str,
    event: str,
    hook_state: dict[str, Any],
) -> dict[str, Any]:
    current, _, _ = _sync_workspace_delta(store, substrate, repo, known_path, ws, None, "external")
    _, resumed = _ensure_session_txn(store, substrate, txn_id, ws)
    with store.tx() as conn:
        notes = conn.execute(
            "SELECT id FROM txn WHERE state='NOTE' AND workspace IN (?, '-')", (ws,)
        ).fetchall()
        for holder in [txn_id, *(row[0] for row in notes)]:
            reconcile_directory_reads(
                conn, holder, current, lambda oid: read_substrate_text(substrate, repo, oid)
            )
    if event == "prompt" and product == "cursor":
        # beforeSubmitPrompt can allow/block, but cannot inject model context.
        hook_state["prompt_notes"] = True
        return {}
    if event == "start" or resumed:
        hook_state.pop("warned_notes", None)
        hook_state.pop("indirect_notes", None)
    deltas = _deliver_notifications(store, substrate, repo, txn_id, current)
    parts: list[str] = []
    if resumed or str(payload.get("source") or "") == "resume":
        r_cnt = int(
            store.conn.execute("SELECT COUNT(*) FROM read_set WHERE txn=?", (txn_id,)).fetchone()[0]
        )
        w_cnt = int(
            store.conn.execute("SELECT COUNT(*) FROM write_set WHERE txn=?", (txn_id,)).fetchone()[
                0
            ]
        )
        if deltas:
            parts.append(
                f"[rtxn] Resumed session {txn_id} ({r_cnt} tracked reads, {w_cnt} writes). "
                "While paused, files you used changed or were rolled back; do not rely on "
                "stale context:"
            )
        elif r_cnt or w_cnt:
            parts.append(
                f"[rtxn] Resumed session {txn_id} with {r_cnt} tracked reads and "
                f"{w_cnt} writes (all unchanged on disk)."
            )
    elif deltas:
        parts.append(
            "[rtxn] Files you used changed since your last turn. Review these changes "
            "before relying on earlier work:"
        )
    parts.extend(deltas)
    parts.extend(_stale_note_messages(store, substrate, repo, hook_state))
    return {"messages": parts}


def _extract_virtual_reads(
    ws: str,
    hook_cwd: str,
    args: Mapping[str, Any],
    candidates: set[str],
) -> set[str]:
    prefix = ws.rstrip("/") + "/"
    cwd_clean = hook_cwd.rstrip("/")
    sub_prefix = cwd_clean[len(prefix) :] + "/" if cwd_clean.startswith(prefix) else ""
    hits: set[str] = set()
    for key in ("path", "file_path", "filePath"):
        val = args.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        clean = val.strip()
        if clean.startswith(prefix):
            clean = clean[len(prefix) :]
            if clean in candidates:
                hits.add(clean)
            continue
        while clean.startswith("./"):
            clean = clean[2:]
        if sub_prefix and f"{sub_prefix}{clean}" in candidates:
            hits.add(f"{sub_prefix}{clean}")
        elif clean in candidates:
            hits.add(clean)
    return hits


def _explicit_foreign_reads(
    ws: str,
    args: Mapping[str, Any],
    candidates: set[str],
) -> set[str]:
    """Capture only explicit absolute/tilde paths targeting a foreign workspace ``ws``."""
    ws_real = os.path.realpath(ws)
    raw_vals: list[str] = []
    for key in ("path", "file_path", "filePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            raw_vals.append(val.strip())
    paths_val = args.get("paths")
    if isinstance(paths_val, str) and paths_val.strip():
        raw_vals.append(paths_val.strip())
    elif isinstance(paths_val, Sequence) and not isinstance(paths_val, (str, bytes)):
        for item in paths_val:
            if isinstance(item, str) and item.strip():
                raw_vals.append(item.strip())

    hits: set[str] = set()
    for raw in raw_vals:
        exp = os.path.expanduser(raw)
        if not os.path.isabs(exp):
            continue
        full = os.path.realpath(exp)
        if is_strict_subpath(full, ws_real):
            rel = os.path.relpath(full, ws_real).replace(os.sep, "/").replace("\\", "/")
            if rel in candidates:
                hits.add(rel)
    return hits


def _record_tool_effects(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    known_path: str,
    ws: str,
    hook_cwd: str,
    txn_id: str,
    payload: Mapping[str, Any],
    allow_relative_reads: bool,
) -> dict[str, str]:
    existing_row = store.conn.execute("SELECT 1 FROM txn WHERE id=?", (txn_id,)).fetchone()
    if existing_row is None:
        _sync_workspace_delta(store, substrate, repo, known_path, ws, None, "external")
    _ensure_session_txn(store, substrate, txn_id, ws)
    current, changed_map, _ = _sync_workspace_delta(
        store, substrate, repo, known_path, ws, txn_id, txn_id
    )
    tool, args, result = parse_event(dict(payload))
    candidates = set(current)
    paths: set[str] = set()
    if is_uri_workspace(ws) or not os.path.isdir(ws):
        paths |= _extract_virtual_reads(ws, hook_cwd, args, candidates)
    elif allow_relative_reads:
        obs_paths, _ = observed(ws, tool, args, result, candidates, cwd=hook_cwd)
        paths |= obs_paths
    else:
        paths |= _explicit_foreign_reads(ws, args, candidates)
    read_paths = sorted(p for p in paths if p in current)
    if read_paths:
        head = _head_oid(ws, substrate=substrate)
        touched_notes = [p for p in changed_map if p in NOTE_SET and p in current]
        with store.tx() as conn:
            for p in read_paths:
                _saw(conn, txn_id, p, current[p])
            for note_path in touched_notes:
                _sync_note_holder(conn, txn_id, note_path, current[note_path], head, ws)
            conn.execute(
                "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                (txn_id, txn_id, "read", ", ".join(read_paths)),
            )
    return current


def _post_context(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    txn_id: str,
    current: Mapping[str, str],
    hook_state: dict[str, Any],
) -> dict[str, Any]:
    deltas = _deliver_notifications(store, substrate, repo, txn_id, current)
    context: list[str] = []
    if deltas:
        context.append(
            "[rtxn] Files you read or wrote were modified or rolled back outside this step. "
            "Your directory already holds the new content; update dependent work:"
        )
        context.extend(deltas)
    if hook_state.pop("prompt_notes", False):
        context.extend(_stale_note_messages(store, substrate, repo, hook_state))
    return {"messages": context}


def _hook_stop(
    store: BaseStore,
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    known_path: str,
    ws: str,
    txn_id: str,
    hook_state: dict[str, Any],
    state_path: str,
    max_blocks: int,
) -> dict[str, Any]:
    row = store.conn.execute("SELECT state FROM txn WHERE id=?", (txn_id,)).fetchone()
    if row is None or str(row["state"]) not in ("ACTIVE", "REPAIR"):
        return {}
    current, _, _ = _sync_workspace_delta(store, substrate, repo, known_path, ws, None, "external")
    pending = int(
        store.conn.execute(
            "SELECT COUNT(*) FROM notification WHERE txn=? AND delivered=0", (txn_id,)
        ).fetchone()[0]
    )
    if pending == 0:
        return {}
    deltas = _deliver_notifications(store, substrate, repo, txn_id, current)
    blocks = int(hook_state.get("blocks", 0)) + 1
    hook_state["blocks"] = blocks
    _save_json_atomic(state_path, hook_state)
    if blocks > max_blocks:
        return {}
    reason = _clip(
        "[rtxn] Before finishing, review external changes/rollbacks to files you used "
        "and update dependent work:\n\n" + "\n\n".join(deltas)
    )
    return {"decision": "block", "reason": reason}


_CD_CMD_RE = re.compile(
    r"""(?:^|[;&|(\n]\s*)(?:cd(?:\s+/d|\s+--)?|Set-Location|Push-Location)\s+(?:"([^"]+)"|'([^']+)'|((?:[/~]|[A-Za-z]:[\\/])[^\s;&|)"']+))""",
    re.MULTILINE | re.IGNORECASE,
)
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add) File: (.+)$", re.MULTILINE)
_SHELL_ABS_TOKEN_RE = re.compile(
    r"""(?:^|[\s"'=])((?:/|~/|[A-Za-z]:[\\/])[A-Za-z0-9._/\\\-]+)"""
)


def _tool_arg_cwds(payload: Mapping[str, Any]) -> list[tuple[str, bool]]:
    """Return ``(probe_cwd, entered_via_cd)`` pairs referenced by tool arguments."""
    _, args, _ = parse_event(dict(payload))
    raw_pairs: list[tuple[str, bool]] = []
    for key in ("workdir", "cwd"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            raw_pairs.append((val.strip(), True))
    for key in ("path", "file_path", "filePath"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            raw_pairs.append((val.strip(), False))
    paths_val = args.get("paths")
    if isinstance(paths_val, str) and paths_val.strip():
        raw_pairs.append((paths_val.strip(), False))
    elif isinstance(paths_val, Sequence) and not isinstance(paths_val, (str, bytes)):
        for item in paths_val:
            if isinstance(item, str) and item.strip():
                raw_pairs.append((item.strip(), False))
    for v in args.values():
        if isinstance(v, str) and "*** " in v:
            for m in _PATCH_FILE_RE.findall(v):
                raw_pairs.append((m.strip(), False))
    for cmd_key in ("command", "cmd"):
        cmd_val = args.get(cmd_key)
        if not isinstance(cmd_val, str) or not cmd_val.strip():
            continue
        for g1, g2, g3 in _CD_CMD_RE.findall(cmd_val):
            cd_target = (g1 or g2 or g3).strip()
            if cd_target:
                raw_pairs.append((cd_target, True))
        for tok in _SHELL_ABS_TOKEN_RE.findall(cmd_val):
            raw_pairs.append((tok.strip(), False))

    found: dict[str, bool] = {}
    for raw, via_cd in raw_pairs:
        if is_uri_workspace(raw):
            found[raw] = found.get(raw, False) or via_cd
            continue
        expanded = os.path.expanduser(raw)
        if not os.path.isabs(expanded):
            continue
        probe = expanded if os.path.isdir(expanded) else os.path.dirname(expanded)
        if probe and os.path.isdir(probe):
            real_probe = os.path.realpath(probe)
            found[real_probe] = found.get(real_probe, False) or via_cd
    return list(found.items())


def _can_auto_create_secondary(probe_cwd: str) -> bool:
    """Only auto-create secondary workspaces with explicit repository/marker boundaries."""
    if is_uri_workspace(probe_cwd):
        return True
    if git_worktree_info(probe_cwd) is not None:
        return True
    cur = os.path.realpath(probe_cwd)
    while True:
        if has_workspace_marker(cur):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def _session_workspaces_path(txn_id: str) -> str:
    return os.path.join(rtxn_home_dir(), "sessions", f"{txn_id}.json")


def _session_lock_path(txn_id: str) -> str:
    return os.path.join(rtxn_home_dir(), "sessions", f"{txn_id}.lock")


def _load_session_workspaces(txn_id: str) -> list[str]:
    if txn_id == "S-default":
        return []
    raw = _load_json(_session_workspaces_path(txn_id), [])
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and (is_uri_workspace(item) or os.path.isdir(item)):
            if item not in out:
                out.append(item)
    return out


def _update_session_workspaces(
    txn_id: str,
    add_workspaces: Sequence[str],
    drop_workspaces: Sequence[str] = (),
) -> None:
    if txn_id == "S-default" or (not add_workspaces and not drop_workspaces):
        return
    try:
        sess_dir = os.path.join(rtxn_home_dir(), "sessions")
        ensure_private_dir(sess_dir)
        idx_path = _session_workspaces_path(txn_id)
        drop_set = set(drop_workspaces)
        with file_lock(_session_lock_path(txn_id)):
            current = _load_session_workspaces(txn_id)
            updated = [w for w in current if w not in drop_set]
            for ws in add_workspaces:
                if ws and ws not in drop_set and ws not in updated:
                    updated.append(ws)
            if updated != current:
                if updated:
                    _save_json_atomic(idx_path, updated)
                elif os.path.exists(idx_path):
                    os.unlink(idx_path)
    except OSError as exc:
        logger.debug("Session workspace index update skipped: %s", exc)


def _tag_secondary_text(ws: str, text: str, is_primary: bool) -> str:
    if is_primary or not text:
        return text
    return f"[workspace: {ws}]\n{text}"


def _effective_cwd_and_rel_mode(
    hook_cwd: str,
    ws: str,
    probe_cwd: str | None,
    entered_via_cd: bool,
) -> tuple[str, bool]:
    if is_uri_workspace(ws):
        in_ws = hook_cwd.startswith(ws.rstrip("/"))
        return (hook_cwd if in_ws else (probe_cwd or ws)), (in_ws or entered_via_cd)
    real_ws = os.path.realpath(ws)
    real_hook = os.path.realpath(hook_cwd) if os.path.isdir(hook_cwd) else hook_cwd
    if os.path.isdir(hook_cwd) and same_or_subpath(real_hook, real_ws):
        if entered_via_cd and probe_cwd and same_or_subpath(probe_cwd, real_ws):
            return probe_cwd, True
        return real_hook, True
    if entered_via_cd and probe_cwd and same_or_subpath(probe_cwd, real_ws):
        return probe_cwd, True
    return real_ws, False


def _run_target_hook(
    event: str,
    target: TargetEnv,
    eff_cwd: str,
    allow_relative_reads: bool,
    txn_id: str,
    payload: Mapping[str, Any],
    product: str,
    max_blocks: int,
    saved_only: bool = False,
) -> tuple[dict[str, Any], bool]:
    if target.workspace is None:
        return {}, False
    ws = target.workspace
    sub = target.substrate
    known_path = os.path.join(target.root, KNOWN_FILE)
    hooks_dir = os.path.join(target.root, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)
    with file_lock(_lock_path(target)), open_store(target.db_url) as store:
        if target.git_dir:
            txn_id = _workspace_session_id(store, txn_id, ws)
        state_path = os.path.join(hooks_dir, f"{txn_id}.json")
        if saved_only:
            row_chk = store.conn.execute("SELECT state FROM txn WHERE id=?", (txn_id,)).fetchone()
            if row_chk is None or str(row_chk["state"]) not in LIVE_STATES:
                return {}, False
            if event == "pre":
                return {}, True
        repo = Repo(target.git_dir) if target.git_dir else None
        hook_state: dict[str, Any] = _load_json(state_path, {})
        if event in ("start", "prompt"):
            reply = _hook_activate(
                store, sub, repo, known_path, ws, txn_id, payload, product, event, hook_state
            )
            hook_state["blocks"] = 0
            _save_json_atomic(state_path, hook_state)
            return reply, True
        if event == "pre":
            _sync_workspace_delta(store, sub, repo, known_path, ws, None, "external")
            _ensure_session_txn(store, sub, txn_id, ws)
            return {}, True
        if event == "post":
            if saved_only:
                current, _, _ = _sync_workspace_delta(
                    store, sub, repo, known_path, ws, None, "external"
                )
            else:
                current = _record_tool_effects(
                    store, sub, repo, known_path, ws, eff_cwd, txn_id, payload, allow_relative_reads
                )
                hook_state["blocks"] = 0
            if product == "cursor" and payload.get("hook_event_name") == "afterFileEdit":
                return {}, True
            save_state = not saved_only or "prompt_notes" in hook_state
            reply = _post_context(store, sub, repo, txn_id, current, hook_state)
            if save_state:
                _save_json_atomic(state_path, hook_state)
            return reply, True
        if event == "stop":
            return (
                _hook_stop(
                    store, sub, repo, known_path, ws, txn_id, hook_state, state_path, max_blocks
                ),
                True,
            )
        if event == "end":
            row = store.conn.execute("SELECT state FROM txn WHERE id=?", (txn_id,)).fetchone()
            if row is not None and str(row["state"]) in ("ACTIVE", "REPAIR"):
                _sync_workspace_delta(store, sub, repo, known_path, ws, None, "external")
                reason_tag = str(payload.get("reason") or "session_end")
                with store.tx() as conn:
                    conn.execute("UPDATE txn SET state='PAUSED' WHERE id=?", (txn_id,))
                    conn.execute(
                        "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                        (txn_id, txn_id, "pause", f"paused ({reason_tag})"),
                    )
                hook_state["blocks"] = 0
                _save_json_atomic(state_path, hook_state)
            _checkpoint_sqlite_passive(store)
            return {}, True
        return {}, False


def handle_hook(
    event: str,
    payload: Mapping[str, Any],
    cwd_override: str | None = None,
    product: str = "copilot",
    max_blocks: int = 6,
) -> dict[str, Any]:
    hook_cwd = _payload_cwd(payload, cwd_override)
    txn_id = _session_key(payload)

    # (target, saved_only, is_primary, probe_cwd, entered_via_cd)
    entries: list[tuple[TargetEnv, bool, bool, str | None, bool]] = []
    seen_roots: set[str] = set()

    primary = resolve_target(cwd=hook_cwd, create=(event != "end"))
    if primary is not None and primary.workspace is not None:
        seen_roots.add(primary.root)
        entries.append((primary, False, True, None, False))

    if event in ("pre", "post"):
        for extra_cwd, via_cd in _tool_arg_cwds(payload):
            allow_create = _can_auto_create_secondary(extra_cwd)
            t_extra = resolve_target(cwd=extra_cwd, create=allow_create)
            if t_extra is None or t_extra.workspace is None:
                continue
            if t_extra.root in seen_roots:
                if via_cd:
                    entries = [
                        (t, sav, pri, extra_cwd, True)
                        if t.root == t_extra.root
                        else (t, sav, pri, pc, vc)
                        for (t, sav, pri, pc, vc) in entries
                    ]
                continue
            seen_roots.add(t_extra.root)
            entries.append((t_extra, False, False, extra_cwd, via_cd))

    for saved_ws in _load_session_workspaces(txn_id):
        t_saved = resolve_target(cwd=saved_ws, create=False)
        if t_saved is not None and t_saved.workspace is not None and t_saved.root not in seen_roots:
            seen_roots.add(t_saved.root)
            entries.append((t_saved, True, False, None, False))

    touched_ws: list[str] = []
    stale_saved_ws: list[str] = []
    context_parts: list[str] = []
    block_reasons: list[str] = []

    for target, saved_only, is_primary, probe_cwd, via_cd in entries:
        assert target.workspace is not None
        eff_cwd, allow_rel = _effective_cwd_and_rel_mode(
            hook_cwd, target.workspace, probe_cwd, via_cd
        )
        try:
            reply, participated = _run_target_hook(
                event=event,
                target=target,
                eff_cwd=eff_cwd,
                allow_relative_reads=allow_rel,
                txn_id=txn_id,
                payload=payload,
                product=product,
                max_blocks=max_blocks,
                saved_only=saved_only,
            )
        except Exception:
            if is_primary:
                raise
            logger.debug(
                "Secondary workspace hook skipped (%s): %s",
                target.workspace,
                traceback.format_exc(),
            )
            continue

        if participated:
            touched_ws.append(target.workspace)
        elif saved_only:
            stale_saved_ws.append(target.workspace)

        if event == "stop" and reply.get("decision") == "block":
            reason_txt = str(reply.get("reason") or "").strip()
            if reason_txt:
                block_reasons.append(_tag_secondary_text(target.workspace, reason_txt, is_primary))
        elif reply.get("messages"):
            if not is_primary:
                context_parts.append(f"[workspace: {target.workspace}]")
            context_parts.extend(reply["messages"])

    if touched_ws or stale_saved_ws:
        _update_session_workspaces(
            txn_id,
            touched_ws if event in ("start", "prompt", "pre", "post") else (),
            stale_saved_ws,
        )

    if event == "stop" and block_reasons:
        return _stop_block_reply(product, _clip("\n\n".join(block_reasons)))
    if event == "prompt" and product == "cursor":
        return {"continue": True}
    if context_parts:
        return _context(product, _format_context(context_parts), CONTEXT_EVENTS[event])
    return {}


# ------------------------------------------------------------------ Status & GC
def _sqlite_disk_stats(
    db_path: str,
    root: str,
    substrate: WorkspaceSubstrate | None = None,
) -> dict[str, int]:
    main_b = os.path.getsize(db_path) if os.path.isfile(db_path) else 0
    wal_b = os.path.getsize(db_path + "-wal") if os.path.isfile(db_path + "-wal") else 0
    shm_b = os.path.getsize(db_path + "-shm") if os.path.isfile(db_path + "-shm") else 0
    blobs_b = substrate.blobs_disk_bytes() if isinstance(substrate, FilesystemSubstrate) else 0
    archive_b = sum(
        os.path.getsize(p)
        for p in glob.glob(os.path.join(root, "gc", "event_log-*.jsonl"))
        if os.path.isfile(p)
    )
    return {
        "db_bytes": main_b,
        "wal_bytes": wal_b,
        "shm_bytes": shm_b,
        "blobs_bytes": blobs_b,
        "total_bytes": main_b + wal_b + shm_b + blobs_b,
        "archive_bytes": archive_b,
    }


def _grouped_paths(conn: Any, table: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    q_tbl = _quote_table(table)
    for row in conn.execute(f"SELECT txn, path FROM {q_tbl} ORDER BY txn, path").fetchall():
        out.setdefault(str(row["txn"]), []).append(str(row["path"]))
    return out


def _undelivered_by_txn(conn: Any) -> dict[str, int]:
    return {
        str(r["txn"]): int(r["n"])
        for r in conn.execute(
            "SELECT txn, COUNT(*) AS n FROM notification WHERE delivered=0 GROUP BY txn"
        ).fetchall()
    }


def _note_status(
    conn: Any, reads: Mapping[str, list[str]], pending: Mapping[str, int], repo: Repo | None
) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id, task, workspace FROM txn WHERE state='NOTE' ORDER BY id")
    holders = [(tid, task if ws else tid.removeprefix(NOTE_PREFIX), ws) for tid, task, ws in rows]
    if repo and holders:
        # A historical pin can be stale at registration without a publication notice.
        head = repo.resolve(MAIN_REF)
        tracker = DependencyTracker(repo)
        direct_ids = {tid for tid, _, _ in holders if tracker.stale(conn, tid, head)}
    else:
        direct_ids = set(pending)
    stale: dict[str, set[str]] = {}
    for ws in {workspace for _, _, workspace in holders}:
        direct = {path for tid, path, owner in holders if owner in (ws, "-") and tid in direct_ids}
        stale[ws] = direct | {path for path, _ in indirect_notes(conn, direct, ws)}
    return [
        {"id": tid, "path": path, "deps": len(reads.get(tid, [])), "stale": path in stale[ws]}
        for tid, path, ws in holders
    ]


def _reclaimable_count(conn: Any, states: Sequence[str]) -> int:
    marks = ",".join("?" * len(states))
    sub = f"SELECT id FROM txn WHERE state IN ({marks})"
    total = sum(
        int(
            conn.execute(
                f"SELECT COUNT(*) FROM {_quote_table(t)} WHERE txn IN ({sub})",
                tuple(states),
            ).fetchone()[0]
        )
        for t in GC_TABLES
    )
    total += int(
        conn.execute(
            "SELECT COUNT(*) FROM publication "
            f"WHERE state IN ('PUBLISHED','FAILED') AND txn IN ({sub})",
            tuple(states),
        ).fetchone()[0]
    )
    total += int(
        conn.execute(
            f"SELECT COUNT(*) FROM event_log WHERE txn IS NULL OR txn IN ({sub})",
            tuple(states),
        ).fetchone()[0]
    )
    return total


def inspect_status(target: TargetEnv) -> dict[str, Any]:
    with (
        file_lock(_lock_path(target)),
        open_store(target.db_url) as store,
        store.read_tx() as conn,
    ):
        table_counts = {
            tbl: int(conn.execute(f"SELECT COUNT(*) FROM {_quote_table(tbl)}").fetchone()[0])
            for tbl in ALL_TABLES
        }
        by_state = {
            str(r["state"]): int(r["n"])
            for r in conn.execute("SELECT state, COUNT(*) AS n FROM txn GROUP BY state").fetchall()
        }
        reads_map = _grouped_paths(conn, "read_set")
        proj_map = _grouped_paths(conn, "projection_read")
        for tid_k, ppaths in proj_map.items():
            existing = reads_map.setdefault(tid_k, [])
            for pp in ppaths:
                if pp not in existing:
                    existing.append(pp)
        writes_map = _grouped_paths(conn, "write_set")
        undeliv_map = _undelivered_by_txn(conn)

        live_marks = ",".join("?" * len(LIVE_STATES))
        sess_rows = conn.execute(
            f"SELECT id, agent, task, state, snapshot, refreshed, output_rule FROM txn "
            f"WHERE state IN ({live_marks}) ORDER BY id",
            LIVE_STATES,
        ).fetchall()
        sessions = []
        for r in sess_rows:
            tid = str(r["id"])
            rds, wrs = reads_map.get(tid, []), writes_map.get(tid, [])
            ref_cnt = int(r["refreshed"])
            sessions.append(
                {
                    "id": tid,
                    "agent": str(r["agent"]),
                    "task": str(r["task"]),
                    "state": str(r["state"]),
                    "snapshot": str(r["snapshot"])[:12],
                    "refreshed": ref_cnt,
                    "tier": "CHECKED" if r["output_rule"] else ("C1" if ref_cnt == 0 else "C2"),
                    "reads": len(rds),
                    "writes": len(wrs),
                    "pending_notifications": undeliv_map.get(tid, 0),
                    "sample_files": (wrs + [p for p in rds if p not in wrs])[:5],
                }
            )

        protected = Repo(target.git_dir) if target.is_full_env and target.git_dir else None
        notes = _note_status(conn, reads_map, undeliv_map, protected)

        active_cnt = by_state.get("ACTIVE", 0) + by_state.get("REPAIR", 0)
        paused_cnt = by_state.get("PAUSED", 0)
        engine_mode = (
            f"ACTIVE ({active_cnt} running)"
            if active_cnt > 0
            else (f"PAUSED ({paused_cnt} resumable)" if paused_cnt > 0 else "IDLE")
        )
        blobs_b = (
            target.substrate.blobs_disk_bytes()
            if isinstance(target.substrate, FilesystemSubstrate)
            else 0
        )
        disk = (
            {"backend": "postgresql", "blobs_bytes": blobs_b, "total_bytes": blobs_b}
            if is_postgres(target.db_url)
            else {
                "backend": "sqlite",
                **_sqlite_disk_stats(target.db_url, target.root, target.substrate),
            }
        )
        substrate_kind = (
            target.substrate.kind
            if target.substrate is not None
            else ("git" if target.git_dir else "unknown")
        )
        reclaimable_rows = _reclaimable_count(conn, FINISHED_STATES)
        reclaimable_blobs = 0
        if target.substrate is not None and target.substrate.kind != "git":
            live_oids = _collect_live_oids(
                conn, target.root, ("ACTIVE", "REPAIR", "PAUSED", "NOTE")
            )
            reclaimable_blobs = target.substrate.gc_blobs(live_oids, dry_run=True).deleted_blobs
        return {
            "root": target.root,
            "db_url": target.db_url,
            "workspace": target.workspace,
            "substrate": substrate_kind,
            "engine_status": engine_mode,
            "disk": disk,
            "tables": table_counts,
            "txn_states": by_state,
            "pending_notifications": sum(undeliv_map.values()),
            "sessions": sessions,
            "notes": notes,
            "reclaimable_rows": reclaimable_rows,
            "reclaimable_blobs": reclaimable_blobs,
        }


def render_status(info: Mapping[str, Any]) -> str:
    disk = info["disk"]
    lines = [f"rtxn status: {info['engine_status']}", f"  Store:     {info['db_url']}"]
    if info.get("workspace"):
        lines.append(f"  Workspace: {info['workspace']}")
    if info.get("substrate"):
        lines.append(f"  Substrate: {info['substrate']}")
    if disk["backend"] == "sqlite":
        blobs_note = (
            f", blobs {_fmt_bytes(disk.get('blobs_bytes', 0))}"
            if disk.get("blobs_bytes", 0) > 0
            else ""
        )
        lines.append(
            f"  Disk size: {_fmt_bytes(disk['total_bytes'])} "
            f"(db {_fmt_bytes(disk['db_bytes'])}, wal {_fmt_bytes(disk['wal_bytes'])}"
            f"{blobs_note}, archived logs {_fmt_bytes(disk['archive_bytes'])})"
        )
    st_parts = ", ".join(f"{k}={v}" for k, v in sorted(info["txn_states"].items())) or "empty"
    lines.append(f"  Txns:      {info['tables']['txn']} total ({st_parts})")
    row_cols = (
        "read_set",
        "predicate_read",
        "projection_read",
        "write_set",
        "notification",
        "publication",
        "event_log",
    )
    lines.append(
        "  Rows:      "
        + ", ".join(f"{t}={info['tables'][t]}" for t in row_cols)
        + f" (pending alerts={info['pending_notifications']})"
    )
    if info["sessions"]:
        lines.append("  Live / Paused sessions:")
        for s in info["sessions"]:
            preview = ", ".join(s["sample_files"]) if s["sample_files"] else "no files yet"
            lines.append(
                f"    - {s['id']} [{s['state']}]: reads={s['reads']}, writes={s['writes']}, "
                f"alerts={s['pending_notifications']} ({preview})"
            )
    if info["notes"]:
        lines.append("  Pinned notes:")
        for n in info["notes"]:
            lines.append(
                f"    - {n['path']} [{'STALE' if n['stale'] else 'CLEAN'}]: "
                f"{n['deps']} source file(s) pinned"
            )
    rec = int(info["reclaimable_rows"])
    rec_blobs = int(info.get("reclaimable_blobs", 0))
    if rec > 0 or rec_blobs > 0:
        blob_tail = f", {rec_blobs} blob(s)" if rec_blobs > 0 else ""
        lines.append(f"  GC ready:  {rec} dead row(s){blob_tail} reclaimable -> run `rtxn gc`")
    else:
        lines.append("  GC ready:  0 dead rows (clean)")
    return "\n".join(lines)


def _archive_dead_logs(conn: Any, root: str, states: Sequence[str]) -> tuple[str | None, list[int]]:
    marks = ",".join("?" * len(states))
    rows = conn.execute(
        f"SELECT * FROM event_log WHERE txn IS NULL OR txn IN "
        f"(SELECT id FROM txn WHERE state IN ({marks})) ORDER BY seq",
        tuple(states),
    ).fetchall()
    if not rows:
        return None, []
    gc_dir = os.path.join(root, "gc")
    os.makedirs(gc_dir, exist_ok=True)
    seqs = [int(r["seq"]) for r in rows]
    fd, tmp = tempfile.mkstemp(dir=gc_dir, suffix=".tmp")
    closed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            closed = True
            for r in rows:
                handle.write(json.dumps({k: r[k] for k in r.keys()}, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        dest = os.path.join(gc_dir, f"event_log-{seqs[0]:012d}-{seqs[-1]:012d}-{os.getpid()}.jsonl")
        os.replace(tmp, dest)
        _fsync_dir(gc_dir)
        return dest, seqs
    except BaseException:
        if not closed:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _collect_live_oids(conn: Any, root: str, surviving_states: Sequence[str]) -> set[str]:
    live: set[str] = set()
    all_known = _load_json(os.path.join(root, KNOWN_FILE), {})
    if isinstance(all_known, dict):
        for mapping in all_known.values():
            if isinstance(mapping, dict):
                live.update(str(v) for v in mapping.values() if v and v != NULL_OID)
    shared_known = _load_json(os.path.join(root, "workspace.json"), {})
    if isinstance(shared_known, dict):
        live.update(str(v) for v in shared_known.values() if isinstance(v, str) and v != NULL_OID)
    for row in conn.execute(
        "SELECT old_oid, new_oid FROM publication WHERE state='VALIDATED'"
    ).fetchall():
        for val in (str(row[0]), str(row[1])):
            if val and val != NULL_OID:
                live.add(val)
    if not surviving_states:
        return live
    marks = ",".join("?" * len(surviving_states))
    sub = f"SELECT id FROM txn WHERE state IN ({marks})"
    params = tuple(surviving_states)
    for sql in (
        f"SELECT snapshot FROM txn WHERE state IN ({marks})",
        f"SELECT commit_oid FROM txn WHERE commit_oid IS NOT NULL AND state IN ({marks})",
        f"SELECT blob FROM read_set WHERE txn IN ({sub})",
        f"SELECT blob FROM projection_read WHERE txn IN ({sub})",
        f"SELECT base_blob FROM write_set WHERE txn IN ({sub})",
        f"SELECT new_blob FROM write_set WHERE txn IN ({sub})",
        f"SELECT old_value FROM notification WHERE kind='file' AND txn IN ({sub})",
        f"SELECT new_value FROM notification WHERE kind='file' AND txn IN ({sub})",
        f"SELECT old_oid FROM publication WHERE txn IN ({sub})",
        f"SELECT new_oid FROM publication WHERE txn IN ({sub})",
    ):
        for row in conn.execute(sql, params).fetchall():
            val = str(row[0])
            if val and val != NULL_OID:
                live.add(val)
    return live


def _gc_hook_store(
    target: TargetEnv,
    dry_run: bool,
    include_paused: bool,
    keep_log: bool,
    vacuum: bool,
    before_b: int,
) -> str:
    surviving_states: tuple[str, ...] = ("ACTIVE", "REPAIR", "NOTE") + (
        () if include_paused else ("PAUSED",)
    )
    with file_lock(_lock_path(target)), open_store(target.db_url) as store:
        conn = store.conn
        if conn.execute("SELECT COUNT(*) FROM publication WHERE state='VALIDATED'").fetchone()[0]:
            return "skipped: a publication intent awaits recovery"

        states = FINISHED_STATES + (("PAUSED",) if include_paused else ())
        marks = ",".join("?" * len(states))
        sub = f"SELECT id FROM txn WHERE state IN ({marks})"
        if dry_run:
            counts = {
                t: int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM {_quote_table(t)} WHERE txn IN ({sub})", states
                    ).fetchone()[0]
                )
                for t in GC_TABLES
            }
            counts["publication"] = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM publication "
                    f"WHERE state IN ('PUBLISHED','FAILED') AND txn IN ({sub})",
                    states,
                ).fetchone()[0]
            )
            counts["event_log"] = (
                0
                if keep_log
                else int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM event_log WHERE txn IS NULL OR txn IN ({sub})",
                        states,
                    ).fetchone()[0]
                )
            )
            if target.substrate is not None and target.substrate.kind != "git":
                live_oids = _collect_live_oids(conn, target.root, surviving_states)
                counts["blobs"] = target.substrate.gc_blobs(live_oids, dry_run=True).deleted_blobs
            parts = ", ".join(f"{k} {v}" for k, v in counts.items())
            return f"dry run: reclaimable rows: {parts} (current size {_fmt_bytes(before_b)})"

        if include_paused:
            with store.tx() as c:
                c.execute("UPDATE txn SET state='ABORTED' WHERE state='PAUSED'")
        archive_path, seqs = (
            (None, []) if keep_log else _archive_dead_logs(conn, target.root, FINISHED_STATES)
        )
        fin_marks = ",".join("?" * len(FINISHED_STATES))
        fin_sub = f"SELECT id FROM txn WHERE state IN ({fin_marks})"
        deleted: dict[str, int] = {}
        with store.tx() as c:
            for t in GC_TABLES:
                deleted[t] = c.execute(
                    f"DELETE FROM {_quote_table(t)} WHERE txn IN ({fin_sub})", FINISHED_STATES
                ).rowcount
            deleted["publication"] = c.execute(
                "DELETE FROM publication "
                f"WHERE state IN ('PUBLISHED','FAILED') AND txn IN ({fin_sub})",
                FINISHED_STATES,
            ).rowcount
            deleted["event_log"] = 0
            for i in range(0, len(seqs), 500):
                chunk = seqs[i : i + 500]
                deleted["event_log"] += c.execute(
                    f"DELETE FROM event_log WHERE seq IN ({','.join('?' * len(chunk))})", chunk
                ).rowcount
        reclaimed_blob_b = 0
        if target.substrate is not None and target.substrate.kind != "git":
            live_oids = _collect_live_oids(conn, target.root, surviving_states)
            bstats = target.substrate.gc_blobs(live_oids, dry_run=False)
            deleted["blobs"] = bstats.deleted_blobs
            reclaimed_blob_b = bstats.reclaimed_bytes
        if vacuum and not is_postgres(target.db_url):
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")

    parts = ", ".join(f"{k} {v}" for k, v in deleted.items())
    summary = f"deleted rows: {parts}" + (
        f"; archived log -> {archive_path}" if archive_path else ""
    )
    if vacuum and not is_postgres(target.db_url):
        after_b = _sqlite_disk_stats(target.db_url, target.root, target.substrate)["total_bytes"]
        summary += f"; disk {_fmt_bytes(before_b)} -> {_fmt_bytes(after_b)}"
    elif reclaimed_blob_b > 0:
        summary += f"; reclaimed blobs {_fmt_bytes(reclaimed_blob_b)}"
    return summary


def run_gc_target(
    target: TargetEnv,
    dry_run: bool = False,
    include_paused: bool = False,
    keep_log: bool = False,
    vacuum: bool = True,
) -> str:
    before_b = (
        0
        if is_postgres(target.db_url)
        else _sqlite_disk_stats(target.db_url, target.root, target.substrate)["total_bytes"]
    )
    if not target.is_full_env:
        return _gc_hook_store(target, dry_run, include_paused, keep_log, vacuum, before_b)

    from .agent_config import ACCEPTANCE

    env = open_environment(target.root, ACCEPTANCE)
    try:
        if include_paused and not dry_run:
            with file_lock(_lock_path(target)):
                has_intent = env.store.conn.execute(
                    "SELECT COUNT(*) FROM publication WHERE state='VALIDATED'"
                ).fetchone()[0]
                if not has_intent:
                    with env.store.tx() as c:
                        c.execute("UPDATE txn SET state='ABORTED' WHERE state='PAUSED'")
        report = collect_env(env, dry_run=dry_run, keep_log=keep_log)
        if not dry_run and not report.skipped and vacuum and not is_postgres(target.db_url):
            with file_lock(_lock_path(target)):
                env.store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                env.store.conn.execute("VACUUM")
    finally:
        env.store.close()
    summary = ("dry run: " if dry_run else "") + report.render()
    if not dry_run and not report.skipped and vacuum and not is_postgres(target.db_url):
        after_b = _sqlite_disk_stats(target.db_url, target.root)["total_bytes"]
        summary += f"; disk {_fmt_bytes(before_b)} -> {_fmt_bytes(after_b)}"
    return summary


# ------------------------------------------------------------------ Install & Session Control
def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _entry_commands(
    code_dir: str,
    python_exe: str | None,
    sub_ev: str,
    product: str,
) -> tuple[str, str]:
    py = python_exe or sys.executable or "python"
    entry_py = os.path.join(code_dir, "rtxn", "__main__.py")
    posix_cmd = f"{shlex.quote(py)} -B {shlex.quote(entry_py)} hook {sub_ev} --product {product}"
    py_fwd = py.replace("\\", "/").replace('"', '\\"')
    entry_fwd = entry_py.replace("\\", "/").replace('"', '\\"')
    win_cmd = f'"{py_fwd}" -B "{entry_fwd}" hook {sub_ev} --product {product}'
    return posix_cmd, win_cmd


def _host_command(code_dir: str, python_exe: str | None, sub_ev: str, product: str) -> str:
    posix_cmd, win_cmd = _entry_commands(code_dir, python_exe, sub_ev, product)
    return win_cmd if os.name == "nt" else posix_cmd


def build_copilot_hooks_config(code_dir: str, python_exe: str | None = None) -> dict[str, Any]:
    py = python_exe or "python3"
    sh_dir, sh_py = shlex.quote(code_dir), shlex.quote(py)
    ps_dir, ps_py = _ps_quote(code_dir), _ps_quote(py)
    events = (
        ("sessionStart", "start", 15),
        ("userPromptSubmitted", "prompt", 15),
        ("preToolUse", "pre", 15),
        ("postToolUse", "post", 15),
        ("agentStop", "stop", 30),
        ("sessionEnd", "end", 5),
    )
    hooks: dict[str, list[dict[str, Any]]] = {}
    for copilot_ev, sub_ev, timeout_s in events:
        hooks[copilot_ev] = [
            {
                "type": "command",
                "bash": f"PYTHONPATH={sh_dir} {sh_py} -B -m rtxn hook {sub_ev}",
                "powershell": (
                    f"$env:PYTHONUTF8='1'; $env:PYTHONPATH={ps_dir}; "
                    f"& {ps_py} -B -m rtxn hook {sub_ev}"
                ),
                "timeoutSec": timeout_s,
            }
        ]
    return {"version": 1, "hooks": hooks}


def build_claude_hooks_config(code_dir: str, python_exe: str | None = None) -> dict[str, Any]:
    events = (
        ("SessionStart", "start", 15),
        ("UserPromptSubmit", "prompt", 15),
        ("PreToolUse", "pre", 15),
        ("PostToolUse", "post", 15),
        ("Stop", "stop", 30),
        ("SessionEnd", "end", 5),
    )
    hooks: dict[str, list[dict[str, Any]]] = {}
    for claude_ev, sub_ev, timeout_s in events:
        cmd = _host_command(code_dir, python_exe, sub_ev, "claude")
        hooks[claude_ev] = [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout_s}]}]
    return {"hooks": hooks}


def build_codex_hooks_config(code_dir: str, python_exe: str | None = None) -> dict[str, Any]:
    events = (
        ("SessionStart", "start", 15),
        ("UserPromptSubmit", "prompt", 15),
        ("PreToolUse", "pre", 15),
        ("PostToolUse", "post", 15),
        ("Stop", "stop", 30),
    )
    hooks: dict[str, list[dict[str, Any]]] = {}
    for codex_ev, sub_ev, timeout_s in events:
        posix_cmd, win_cmd = _entry_commands(code_dir, python_exe, sub_ev, "codex")
        hooks[codex_ev] = [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": posix_cmd,
                        "commandWindows": win_cmd,
                        "timeout": timeout_s,
                    }
                ]
            }
        ]
    return {"hooks": hooks}


def build_cursor_hooks_config(code_dir: str, python_exe: str | None = None) -> dict[str, Any]:
    events = (
        ("sessionStart", "start", 15),
        ("beforeSubmitPrompt", "prompt", 15),
        ("preToolUse", "pre", 15),
        ("postToolUse", "post", 15),
        ("afterFileEdit", "post", 15),
        ("stop", "stop", 30),
    )
    hooks: dict[str, list[dict[str, Any]]] = {}
    for cur_ev, sub_ev, timeout_s in events:
        cmd = _host_command(code_dir, python_exe, sub_ev, "cursor")
        entry: dict[str, Any] = {"command": cmd, "timeout": timeout_s}
        if cur_ev == "stop":
            entry["loop_limit"] = 6
        hooks[cur_ev] = [entry]
    return {"version": 1, "hooks": hooks}


def _contains_rtxn_hook(obj: Any) -> bool:
    if isinstance(obj, str):
        return "rtxn" in obj and "hook" in obj
    if isinstance(obj, Mapping):
        return any(_contains_rtxn_hook(v) for v in obj.values())
    if isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        return any(_contains_rtxn_hook(v) for v in obj)
    return False


def _merge_hooks_document(dest: str, incoming: Mapping[str, Any], force: bool) -> dict[str, Any]:
    existing = _load_json(dest, {})
    if not isinstance(existing, dict):
        existing = {}
    if _contains_rtxn_hook(existing) and not force:
        raise FileExistsError(f"{dest} already contains rtxn hooks (pass --force to overwrite)")
    merged: dict[str, Any] = dict(existing)
    for k, v in incoming.items():
        if k != "hooks":
            merged.setdefault(k, v)
    old_hooks = existing.get("hooks")
    merged_hooks: dict[str, Any] = dict(old_hooks) if isinstance(old_hooks, Mapping) else {}
    for ev_name, new_items in incoming.get("hooks", {}).items():
        prior_list = merged_hooks.get(ev_name)
        kept = (
            [item for item in prior_list if not _contains_rtxn_hook(item)]
            if isinstance(prior_list, list)
            else []
        )
        merged_hooks[ev_name] = kept + list(new_items)
    merged["hooks"] = merged_hooks
    return merged


def _install_single_target(
    target_name: str,
    code_dir: str,
    ws_root: str | None,
    user_scope: bool,
    force: bool,
) -> str:
    py = sys.executable
    if target_name == "copilot":
        if user_scope:
            copilot_home = os.environ.get("COPILOT_HOME") or os.path.expanduser("~/.copilot")
            dest = os.path.join(copilot_home, "hooks", "rtxn.json")
        else:
            assert ws_root is not None
            dest = os.path.join(ws_root, ".github", "hooks", "rtxn.json")
        if os.path.exists(dest) and not force:
            raise FileExistsError(f"{dest} already exists (pass --force to overwrite)")
        cfg = build_copilot_hooks_config(code_dir=code_dir, python_exe=py)
        _save_json_atomic(dest, cfg, public_read=not user_scope)
        return dest

    if target_name == "claude":
        if user_scope:
            claude_home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
            dest = os.path.join(claude_home, "settings.json")
        else:
            assert ws_root is not None
            dest = os.path.join(ws_root, ".claude", "settings.local.json")
        merged = _merge_hooks_document(dest, build_claude_hooks_config(code_dir, py), force=force)
        _save_json_atomic(dest, merged, public_read=False)
        return dest

    if target_name == "codex":
        if user_scope:
            codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
            dest = os.path.join(codex_home, "hooks.json")
        else:
            assert ws_root is not None
            dest = os.path.join(ws_root, ".codex", "hooks.json")
        merged = _merge_hooks_document(dest, build_codex_hooks_config(code_dir, py), force=force)
        _save_json_atomic(dest, merged, public_read=not user_scope)
        return dest

    if target_name == "cursor":
        if user_scope:
            cursor_home = os.environ.get("CURSOR_HOME") or os.path.expanduser("~/.cursor")
            dest = os.path.join(cursor_home, "hooks.json")
        else:
            assert ws_root is not None
            dest = os.path.join(ws_root, ".cursor", "hooks.json")
        merged = _merge_hooks_document(dest, build_cursor_hooks_config(code_dir, py), force=force)
        _save_json_atomic(dest, merged, public_read=not user_scope)
        return dest

    raise ValueError(f"Unsupported install target: {target_name!r}")


def install_hooks(
    repo_dir: str | None,
    user_scope: bool,
    force: bool = False,
    target: str = "copilot",
) -> str:
    if target not in INSTALL_TARGETS:
        raise ValueError(f"target must be one of {INSTALL_TARGETS}, got {target!r}")
    code_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ws_root: str | None = None
    if not user_scope:
        base = os.path.realpath(repo_dir or os.getcwd())
        sub = detect_substrate(base)
        ws_root = sub.workspace if sub is not None and not is_uri_workspace(sub.workspace) else base
    targets = ("copilot", "claude", "codex", "cursor") if target == "all" else (target,)
    installed = [
        _install_single_target(t, code_dir, ws_root, user_scope=user_scope, force=force)
        for t in targets
    ]
    return ", ".join(installed)


def change_session_state(
    target: TargetEnv,
    action: str,
    session_id: str | None,
    apply_all: bool,
) -> str:
    with file_lock(_lock_path(target)), open_store(target.db_url) as store:
        src_states: tuple[str, ...]
        if action == "pause":
            src_states, dst_state = ("ACTIVE", "REPAIR"), "PAUSED"
        elif action == "resume":
            src_states, dst_state = ("PAUSED",), "ACTIVE"
        else:
            src_states, dst_state = ("ACTIVE", "REPAIR", "PAUSED"), "COMMITTED"

        marks = ",".join("?" * len(src_states))
        where = f"state IN ({marks})"
        params: tuple[str, ...] = src_states
        sid = None
        if session_id and not apply_all:
            sid = session_id if session_id.startswith("S-") else f"S-{session_id}"
            if target.git_dir and target.workspace and not target.is_full_env:
                sid = _workspace_session_id(store, sid, target.workspace)
                where += " AND workspace IN (?, '-')"
                params += (target.workspace,)
            where += " AND id IN (?,?)"
            params += (session_id, sid)
        with store.tx() as conn:
            ids = conn.execute(f"SELECT id, workspace FROM txn WHERE {where}", params).fetchall()
            n = len(ids)
            repairs = 0
            if n:
                conn.execute(f"UPDATE txn SET state=? WHERE {where}", (dst_state, *params))
                if action == "resume" and target.substrate is not None:
                    # Never advance the workspace-wide write attribution baseline on resume.
                    current = target.substrate.scan()
                    for row in ids:
                        if row["workspace"] != target.workspace:
                            continue
                        reconcile_directory_reads(
                            conn,
                            row["id"],
                            current,
                            lambda oid: read_substrate_text(target.substrate, None, oid),
                        )
                        repairs += int(
                            conn.execute(
                                "SELECT COUNT(*) FROM txn WHERE id=? AND state='REPAIR'",
                                (row["id"],),
                            ).fetchone()[0]
                        )
                conn.execute(
                    "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                    (sid or "cli", sid, action, f"manual {action} ({n} session(s))"),
                )
        if action == "pause":
            _checkpoint_sqlite_passive(store)
        if repairs:
            return f"resume: updated {n} session(s) -> {n - repairs} ACTIVE, {repairs} REPAIR"
        return f"{action}: updated {n} session(s) -> {dst_state}"


# ------------------------------------------------------------------ CLI entry point
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rtxn",
        description="Transactional consistency, status, GC, and Copilot hooks for AI agents.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show database size, table counts, and sessions")
    p_status.add_argument("--root", default=None, help="Explicit rtxn environment directory")
    p_status.add_argument("--cwd", default=None, help="Workspace directory or URI")
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_gc = sub.add_parser("gc", help="Garbage-collect finished txns and compact SQLite DB")
    p_gc.add_argument("--root", default=None, help="Explicit rtxn environment directory")
    p_gc.add_argument("--cwd", default=None, help="Workspace directory or URI")
    p_gc.add_argument("--dry-run", action="store_true", help="Report reclaimable rows only")
    p_gc.add_argument("--include-paused", action="store_true", help="Also retire PAUSED sessions")
    p_gc.add_argument("--keep-log", action="store_true", help="Keep event_log rows in the DB")
    p_gc.add_argument("--no-vacuum", action="store_true", help="Skip SQLite VACUUM compaction")

    for act, help_txt in (
        ("pause", "Pause active session(s) in txn.db while preserving state for resume"),
        ("resume", "Mark paused session(s) active again"),
        ("finish", "Mark active/paused session(s) COMMITTED so `rtxn gc` can reclaim rows"),
    ):
        p_act = sub.add_parser(act, help=help_txt)
        p_act.add_argument("--root", default=None)
        p_act.add_argument("--cwd", default=None)
        p_act.add_argument("--session", default=None, help="Specific session/txn ID")
        p_act.add_argument("--all", action="store_true", help="Apply to all matching sessions")

    p_inst = sub.add_parser(
        "install",
        help="Install rtxn hooks for Copilot CLI, Claude Code, Codex CLI, or Cursor",
    )
    p_inst.add_argument(
        "--repo", default=None, help="Project directory (default: current directory)"
    )
    p_inst.add_argument(
        "--user", action="store_true", help="Install into user-level agent configuration directory"
    )
    p_inst.add_argument(
        "--target",
        choices=INSTALL_TARGETS,
        default="copilot",
        help="Target agent product (default: copilot; use 'all' for all products)",
    )
    p_inst.add_argument("--force", action="store_true", help="Overwrite existing rtxn hook entries")

    p_hook = sub.add_parser("hook", help="Internal lifecycle hook invoked by agent CLIs/IDEs")
    p_hook.add_argument("event", choices=("start", "prompt", "pre", "post", "stop", "end"))
    p_hook.add_argument("--cwd", default=None)
    p_hook.add_argument("--product", choices=PRODUCTS, default="copilot")
    p_hook.add_argument("--max-blocks", type=int, default=6)
    return parser


def _log_hook_error(cwd_hint: str | None, tb: str) -> None:
    logger.debug("rtxn hook error: %s", tb)
    try:
        target = resolve_target(cwd=cwd_hint, create=False)
        if target is None:
            return
        err_dir = os.path.join(target.root, "hooks")
        os.makedirs(err_dir, exist_ok=True)
        with open(os.path.join(err_dir, "errors.log"), "a", encoding="utf-8") as handle:
            handle.write(tb + "\n")
    except Exception:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "install":
        dest = install_hooks(
            repo_dir=args.repo,
            user_scope=bool(args.user),
            force=bool(args.force),
            target=str(args.target),
        )
        label = "Copilot" if args.target == "copilot" else str(args.target)
        sys.stdout.write(f"Installed rtxn {label} hooks -> {dest}\n")
        return 0

    if args.cmd == "hook":
        reply: dict[str, Any] = {}
        payload: dict[str, Any] = {}
        try:
            raw = read_stdin_utf8() if not sys.stdin.isatty() else ""
            parsed = json.loads(raw) if raw.strip() else {}
            payload = parsed if isinstance(parsed, dict) else {}
            reply = handle_hook(
                event=args.event,
                payload=payload,
                cwd_override=args.cwd,
                product=args.product,
                max_blocks=args.max_blocks,
            )
            if reply:
                sys.stdout.write(json.dumps(reply))
        except Exception:
            cwd_hint = _payload_cwd(payload, args.cwd) if payload else args.cwd
            _log_hook_error(cwd_hint, traceback.format_exc())
        return 0

    target = resolve_target(root=args.root, cwd=args.cwd, create=False)
    if target is None:
        if args.cmd == "status":
            msg = (
                json.dumps({"status": "uninitialized", "tables": {}}, indent=2) + "\n"
                if getattr(args, "json", False)
                else "rtxn status: no database initialized in this directory yet.\n"
            )
            sys.stdout.write(msg)
            return 0
        sys.stderr.write("rtxn: no active rtxn database found in this directory.\n")
        return 1

    if args.cmd == "status":
        info = inspect_status(target)
        sys.stdout.write(
            json.dumps(info, indent=2) + "\n" if args.json else render_status(info) + "\n"
        )
        return 0

    if args.cmd == "gc":
        out = run_gc_target(
            target,
            dry_run=bool(args.dry_run),
            include_paused=bool(args.include_paused),
            keep_log=bool(args.keep_log),
            vacuum=not bool(args.no_vacuum),
        )
        sys.stdout.write(out + "\n")
        return 0

    if args.cmd in ("pause", "resume", "finish"):
        if not args.session and not args.all:
            parser.error(f"`rtxn {args.cmd}` requires --session <ID> or --all")
        out = change_session_state(target, args.cmd, args.session, bool(args.all))
        sys.stdout.write(out + "\n")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
