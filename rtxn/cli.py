"""Command-line interface and Copilot CLI lifecycle hooks for ``rtxn``.

Subcommands:
  rtxn status [--cwd DIR | --root ENV] [--json]
  rtxn gc [--cwd DIR | --root ENV] [--dry-run] [--include-paused] [--keep-log] [--no-vacuum]
  rtxn pause | resume | finish [--cwd DIR | --root ENV] [--session ID | --all]
  rtxn install [--repo DIR | --user] [--force]
  rtxn hook <start|pre|post|stop|end> [--cwd DIR] [--product copilot|codex]
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import os
import shlex
import sqlite3
import sys
import tempfile
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from .coordinator import _LOCK_FILE as PUBLISH_LOCK_FILE
from .env import file_lock, open_environment
from .gateway import _file_delta
from .gc import TABLES as GC_TABLES
from .gc import collect as collect_env
from .gitstore import NULL_OID, GitError, Repo, git
from .hooks import PRODUCTS, _clip, _context, observed, parse_event
from .notes import NOTE_PATHS, NOTE_PREFIX
from .store import BaseStore, is_postgres, open_store

logger = logging.getLogger("rtxn.cli")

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
    try:
        out = git(["rev-parse", "--show-toplevel", "--git-common-dir"], cwd=cwd, check=False)
    except OSError:
        return None
    if out.returncode != 0:
        return None
    lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    top = os.path.realpath(lines[0])
    common = lines[1]
    if not os.path.isabs(common):
        common = os.path.join(top, common)
    return top, os.path.realpath(common)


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
            os.makedirs(abs_root, exist_ok=True)
        return TargetEnv(abs_root, db_url, None, protected if is_full else None, is_full)

    base_cwd = os.path.realpath(cwd or os.getcwd())
    if os.path.isfile(os.path.join(base_cwd, "txn.db")) or os.path.isfile(
        os.path.join(base_cwd, STORE_URL_FILE)
    ):
        return resolve_target(root=base_cwd, create=create)

    info = _git_info(base_cwd)
    if info is None:
        return None
    top, common_git = info
    rtxn_root = os.path.join(common_git, "rtxn")
    db_url = _read_store_url(rtxn_root)
    if not create and not is_postgres(db_url) and not os.path.isfile(db_url):
        return None
    if create:
        os.makedirs(rtxn_root, exist_ok=True)
    return TargetEnv(rtxn_root, db_url, top, common_git, False)


def _load_json(path: str, default: T) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, ValueError):
        return default


def _fsync_dir(folder: str) -> None:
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


def _scan_workspace(ws: str) -> dict[str, str]:
    """Hash regular tracked/untracked files inside ``ws`` (skipping symlinks and escapes)."""
    ws_real = os.path.realpath(ws)
    prefix = ws_real + os.sep
    out = git(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ws).stdout
    valid_paths: list[str] = []
    for rel in sorted(set(out.split("\0"))):
        if not rel or rel.startswith(".git/") or "\n" in rel or "\r" in rel:
            continue
        full = os.path.join(ws, *rel.split("/"))
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        if not os.path.realpath(full).startswith(prefix):
            continue
        valid_paths.append(rel)
    if not valid_paths:
        return {}
    oids = git(
        ["hash-object", "-w", "--stdin-paths"],
        cwd=ws,
        stdin="\n".join(valid_paths) + "\n",
    ).stdout.split()
    if len(oids) != len(valid_paths):
        raise RuntimeError(f"hash-object count mismatch ({len(oids)} != {len(valid_paths)})")
    return dict(zip(valid_paths, oids))


def _saw(conn: Any, txn_id: str, path: str, blob: str) -> None:
    conn.execute(
        "INSERT INTO read_set(txn, path, blob) VALUES (?,?,?) "
        "ON CONFLICT(txn, path) DO UPDATE SET blob=excluded.blob",
        (txn_id, path, blob),
    )


def _sync_note_holder(
    conn: Any,
    writer_txn: str,
    note_path: str,
    new_blob: str,
    head_oid: str,
) -> None:
    holder = f"{NOTE_PREFIX}{note_path}"
    if new_blob == NULL_OID:
        for tbl in ("read_set", "predicate_read", "notification"):
            conn.execute(f"DELETE FROM {_quote_table(tbl)} WHERE txn=?", (holder,))
        conn.execute("DELETE FROM txn WHERE id=? AND state='NOTE'", (holder,))
        return
    conn.execute(
        "INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
        "VALUES (?, 'note', ?, ?, 'NOTE', '-') "
        "ON CONFLICT(id) DO UPDATE SET snapshot=excluded.snapshot",
        (holder, note_path, head_oid),
    )
    rows = conn.execute(
        "SELECT path, blob FROM read_set WHERE txn=? AND path != ?",
        (writer_txn, note_path),
    ).fetchall()
    for row in rows:
        _saw(conn, holder, str(row["path"]), str(row["blob"]))
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='file' AND target=?",
            (holder, str(row["path"])),
        )


def _queue_file_notifications(
    conn: Any,
    actor_txn: str | None,
    cause_label: str,
    path: str,
    new_blob: str,
) -> list[str]:
    query = (
        "SELECT r.txn, r.blob, t.state FROM read_set r JOIN txn t ON t.id = r.txn "
        "WHERE r.path=? AND t.state IN ('ACTIVE','REPAIR','PAUSED','NOTE') AND r.blob != ?"
    )
    params: tuple[Any, ...] = (path, new_blob)
    if actor_txn is not None:
        query += " AND r.txn != ?"
        params = (path, new_blob, actor_txn)
    query += " ORDER BY r.txn"

    notified: list[str] = []
    for row in conn.execute(query, params).fetchall():
        other, seen, st = str(row["txn"]), str(row["blob"]), str(row["state"])
        conn.execute(
            "DELETE FROM notification WHERE txn=? AND kind='file' AND target=? AND delivered=0",
            (other, path),
        )
        conn.execute(
            "INSERT INTO notification(txn, cause, kind, target, old_value, new_value) "
            "VALUES (?, ?, 'file', ?, ?, ?) ON CONFLICT DO NOTHING",
            (other, cause_label, path, seen, new_blob),
        )
        if st == "ACTIVE":
            conn.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (other,))
        notified.append(f"{other}[{path}]")
    return notified


def _blob_text(repo: Repo | None, oid: str) -> str:
    if repo is None or not oid or oid == NULL_OID:
        return ""
    try:
        return repo.get_blob(oid)
    except (GitError, OSError) as exc:
        logger.debug("Failed to load blob %s: %s", oid, exc)
        return ""


def _deliver_notifications(
    store: BaseStore,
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
            _saw(conn, txn_id, target, current_blobs.get(target, str(row["new_value"])))
        conn.execute("UPDATE txn SET state='ACTIVE' WHERE id=? AND state='REPAIR'", (txn_id,))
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
        headline, diff = _file_delta(
            _blob_text(repo, str(row["old_value"])),
            _blob_text(repo, str(row["new_value"])),
            target,
        )
        rendered.append(f"{target} changed ({row['cause']}): {headline}\n{diff}".rstrip())
    return rendered


def _stale_note_messages(store: BaseStore, repo: Repo | None) -> list[str]:
    rows = store.conn.execute(
        "SELECT n.txn, n.target, n.old_value, n.new_value "
        "FROM notification n JOIN txn t ON t.id = n.txn "
        "WHERE t.state='NOTE' AND n.delivered=0 ORDER BY n.id"
    ).fetchall()
    out: list[str] = []
    for r in rows:
        note_id = str(r["txn"])
        note_name = note_id[len(NOTE_PREFIX) :] if note_id.startswith(NOTE_PREFIX) else note_id
        target = str(r["target"])
        headline, diff = _file_delta(
            _blob_text(repo, str(r["old_value"])),
            _blob_text(repo, str(r["new_value"])),
            target,
        )
        out.append(
            f"[rtxn] Stale note warning: {note_name} depends on {target}, which changed "
            f"({headline}). Re-verify {target} before trusting {note_name}:\n{diff}".rstrip()
        )
    return out


# ------------------------------------------------------------------ Hook handlers
def _session_key(payload: Mapping[str, Any]) -> str:
    raw = str(
        payload.get("sessionId")
        or payload.get("session_id")
        or os.environ.get("RTXN_SESSION")
        or "default"
    )
    clean = "".join(ch for ch in raw if ch.isalnum() or ch in "-_")[:40] or "default"
    return clean if clean.startswith("S-") else f"S-{clean}"


def _head_oid(ws: str) -> str:
    try:
        cp = git(["rev-parse", "HEAD"], cwd=ws, check=False)
    except OSError:
        return NULL_OID
    return cp.stdout.strip() if cp.returncode == 0 and cp.stdout.strip() else NULL_OID


def _sync_workspace_delta(
    store: BaseStore,
    known_path: str,
    ws: str,
    actor_txn: str | None,
    cause_label: str,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    all_known: dict[str, dict[str, str]] = _load_json(known_path, {})
    has_prior = ws in all_known
    known = all_known.get(ws, {})
    current = _scan_workspace(ws)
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
        head = _head_oid(ws)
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
                    _saw(conn, actor_txn, path, new)
                    if path in NOTE_SET:
                        _sync_note_holder(conn, actor_txn, path, new, head)
                elif path in NOTE_SET and new == NULL_OID:
                    _sync_note_holder(conn, "", path, new, head)
                conn.execute(
                    "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                    (cause_label, actor_txn, "write", f"{path} {old[:12]} -> {new[:12]}"),
                )
                notified.extend(_queue_file_notifications(conn, actor_txn, cause_label, path, new))
        all_known[ws] = current
        _save_json_atomic(known_path, all_known)
    return current, {p: f"{o[:12]}->{n[:12]}" for p, (o, n) in changed.items()}, notified


def _ensure_session_txn(store: BaseStore, txn_id: str, ws: str) -> tuple[str, bool]:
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

    head = _head_oid(ws)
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


def _hook_start(
    store: BaseStore,
    repo: Repo | None,
    known_path: str,
    ws: str,
    txn_id: str,
    payload: Mapping[str, Any],
    product: str,
) -> dict[str, Any]:
    current, _, _ = _sync_workspace_delta(store, known_path, ws, None, "external")
    _, resumed = _ensure_session_txn(store, txn_id, ws)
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
        deltas = _deliver_notifications(store, repo, txn_id, current)
        if deltas:
            parts.append(
                f"[rtxn] Resumed session {txn_id} ({r_cnt} tracked reads, {w_cnt} writes). "
                "While paused, files you used changed or were rolled back; do not rely on "
                "stale context:\n" + "\n\n".join(deltas)
            )
        elif r_cnt or w_cnt:
            parts.append(
                f"[rtxn] Resumed session {txn_id} with {r_cnt} tracked reads and "
                f"{w_cnt} writes (all unchanged on disk)."
            )
    parts.extend(_stale_note_messages(store, repo))
    return _context(product, _clip("\n\n".join(parts)), "SessionStart") if parts else {}


def _hook_post(
    store: BaseStore,
    repo: Repo | None,
    known_path: str,
    ws: str,
    txn_id: str,
    payload: Mapping[str, Any],
    hook_state: dict[str, Any],
    state_path: str,
    product: str,
) -> dict[str, Any]:
    _ensure_session_txn(store, txn_id, ws)
    current, _, _ = _sync_workspace_delta(store, known_path, ws, txn_id, txn_id)
    tool, args, result = parse_event(dict(payload))
    paths, _ = observed(ws, tool, args, result, set(current))
    read_paths = sorted(p for p in paths if p in current)
    if read_paths:
        with store.tx() as conn:
            for p in read_paths:
                _saw(conn, txn_id, p, current[p])
            conn.execute(
                "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                (txn_id, txn_id, "read", ", ".join(read_paths)),
            )
    deltas = _deliver_notifications(store, repo, txn_id, current)
    hook_state["blocks"] = 0
    _save_json_atomic(state_path, hook_state)
    if not deltas:
        return {}
    intro = (
        "[rtxn] Files you read or wrote were modified or rolled back outside this step. "
        "Your directory already holds the new content; update dependent work:"
    )
    return _context(product, _clip("\n\n".join([intro, *deltas])), "PostToolUse")


def _hook_stop(
    store: BaseStore,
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
    current, _, _ = _sync_workspace_delta(store, known_path, ws, txn_id, txn_id)
    pending = int(
        store.conn.execute(
            "SELECT COUNT(*) FROM notification WHERE txn=? AND delivered=0", (txn_id,)
        ).fetchone()[0]
    )
    if pending == 0:
        return {}
    deltas = _deliver_notifications(store, repo, txn_id, current)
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


def handle_hook(
    event: str,
    payload: Mapping[str, Any],
    cwd_override: str | None = None,
    product: str = "copilot",
    max_blocks: int = 6,
) -> dict[str, Any]:
    hook_cwd = str(payload.get("cwd") or cwd_override or os.getcwd())
    target = resolve_target(cwd=hook_cwd, create=True)
    if target is None or target.workspace is None:
        return {}

    ws = target.workspace
    known_path = os.path.join(target.root, KNOWN_FILE)
    hooks_dir = os.path.join(target.root, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)
    txn_id = _session_key(payload)
    state_path = os.path.join(hooks_dir, f"{txn_id}.json")

    with file_lock(_lock_path(target)), open_store(target.db_url) as store:
        repo = Repo(target.git_dir) if target.git_dir else None
        hook_state: dict[str, Any] = _load_json(state_path, {})
        if event == "start":
            reply = _hook_start(store, repo, known_path, ws, txn_id, payload, product)
            _save_json_atomic(state_path, hook_state)
            return reply
        if event == "pre":
            _sync_workspace_delta(store, known_path, ws, None, "external")
            _ensure_session_txn(store, txn_id, ws)
            return {}
        if event == "post":
            return _hook_post(
                store, repo, known_path, ws, txn_id, payload, hook_state, state_path, product
            )
        if event == "stop":
            return _hook_stop(
                store, repo, known_path, ws, txn_id, hook_state, state_path, max_blocks
            )
        if event == "end":
            row = store.conn.execute("SELECT state FROM txn WHERE id=?", (txn_id,)).fetchone()
            if row is not None and str(row["state"]) in ("ACTIVE", "REPAIR"):
                _sync_workspace_delta(store, known_path, ws, txn_id, txn_id)
                reason_tag = str(payload.get("reason") or "session_end")
                with store.tx() as conn:
                    conn.execute("UPDATE txn SET state='PAUSED' WHERE id=?", (txn_id,))
                    conn.execute(
                        "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                        (txn_id, txn_id, "pause", f"paused ({reason_tag})"),
                    )
            _checkpoint_sqlite_passive(store)
            return {}
        return {}


# ------------------------------------------------------------------ Status & GC
def _sqlite_disk_stats(db_path: str, root: str) -> dict[str, int]:
    main_b = os.path.getsize(db_path) if os.path.isfile(db_path) else 0
    wal_b = os.path.getsize(db_path + "-wal") if os.path.isfile(db_path + "-wal") else 0
    shm_b = os.path.getsize(db_path + "-shm") if os.path.isfile(db_path + "-shm") else 0
    archive_b = sum(
        os.path.getsize(p)
        for p in glob.glob(os.path.join(root, "gc", "event_log-*.jsonl"))
        if os.path.isfile(p)
    )
    return {
        "db_bytes": main_b,
        "wal_bytes": wal_b,
        "shm_bytes": shm_b,
        "total_bytes": main_b + wal_b + shm_b,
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
    with file_lock(_lock_path(target)), open_store(target.db_url) as store:
        conn = store.conn
        table_counts = {
            tbl: int(conn.execute(f"SELECT COUNT(*) FROM {_quote_table(tbl)}").fetchone()[0])
            for tbl in ALL_TABLES
        }
        by_state = {
            str(r["state"]): int(r["n"])
            for r in conn.execute("SELECT state, COUNT(*) AS n FROM txn GROUP BY state").fetchall()
        }
        reads_map = _grouped_paths(conn, "read_set")
        writes_map = _grouped_paths(conn, "write_set")
        undeliv_map = _undelivered_by_txn(conn)

        live_marks = ",".join("?" * len(LIVE_STATES))
        sess_rows = conn.execute(
            f"SELECT id, agent, task, state, snapshot FROM txn "
            f"WHERE state IN ({live_marks}) ORDER BY id",
            LIVE_STATES,
        ).fetchall()
        sessions = []
        for r in sess_rows:
            tid = str(r["id"])
            rds, wrs = reads_map.get(tid, []), writes_map.get(tid, [])
            sessions.append(
                {
                    "id": tid,
                    "agent": str(r["agent"]),
                    "task": str(r["task"]),
                    "state": str(r["state"]),
                    "snapshot": str(r["snapshot"])[:12],
                    "reads": len(rds),
                    "writes": len(wrs),
                    "pending_notifications": undeliv_map.get(tid, 0),
                    "sample_files": (wrs + [p for p in rds if p not in wrs])[:5],
                }
            )

        notes = [
            {
                "id": str(r["id"]),
                "path": str(r["task"]),
                "deps": len(reads_map.get(str(r["id"]), [])),
                "stale": undeliv_map.get(str(r["id"]), 0) > 0,
            }
            for r in conn.execute(
                "SELECT id, task FROM txn WHERE state='NOTE' ORDER BY id"
            ).fetchall()
        ]

        active_cnt = by_state.get("ACTIVE", 0) + by_state.get("REPAIR", 0)
        paused_cnt = by_state.get("PAUSED", 0)
        engine_mode = (
            f"ACTIVE ({active_cnt} running)"
            if active_cnt > 0
            else (f"PAUSED ({paused_cnt} resumable)" if paused_cnt > 0 else "IDLE")
        )
        disk = (
            {"backend": "postgresql", "total_bytes": 0}
            if is_postgres(target.db_url)
            else {"backend": "sqlite", **_sqlite_disk_stats(target.db_url, target.root)}
        )
        return {
            "root": target.root,
            "db_url": target.db_url,
            "workspace": target.workspace,
            "engine_status": engine_mode,
            "disk": disk,
            "tables": table_counts,
            "txn_states": by_state,
            "pending_notifications": sum(undeliv_map.values()),
            "sessions": sessions,
            "notes": notes,
            "reclaimable_rows": _reclaimable_count(conn, FINISHED_STATES),
        }


def render_status(info: Mapping[str, Any]) -> str:
    disk = info["disk"]
    lines = [f"rtxn status: {info['engine_status']}", f"  Store:     {info['db_url']}"]
    if info.get("workspace"):
        lines.append(f"  Workspace: {info['workspace']}")
    if disk["backend"] == "sqlite":
        lines.append(
            f"  Disk size: {_fmt_bytes(disk['total_bytes'])} "
            f"(db {_fmt_bytes(disk['db_bytes'])}, wal {_fmt_bytes(disk['wal_bytes'])}, "
            f"archived logs {_fmt_bytes(disk['archive_bytes'])})"
        )
    st_parts = ", ".join(f"{k}={v}" for k, v in sorted(info["txn_states"].items())) or "empty"
    lines.append(f"  Txns:      {info['tables']['txn']} total ({st_parts})")
    row_cols = (
        "read_set",
        "predicate_read",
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
    lines.append(
        f"  GC ready:  {rec} dead row(s) reclaimable -> run `rtxn gc`"
        if rec > 0
        else "  GC ready:  0 dead rows (clean)"
    )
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


def _gc_hook_store(
    target: TargetEnv,
    dry_run: bool,
    include_paused: bool,
    keep_log: bool,
    vacuum: bool,
    before_b: int,
) -> str:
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
        if vacuum and not is_postgres(target.db_url):
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")

    parts = ", ".join(f"{k} {v}" for k, v in deleted.items())
    summary = f"deleted rows: {parts}" + (
        f"; archived log -> {archive_path}" if archive_path else ""
    )
    if vacuum and not is_postgres(target.db_url):
        after_b = _sqlite_disk_stats(target.db_url, target.root)["total_bytes"]
        summary += f"; disk {_fmt_bytes(before_b)} -> {_fmt_bytes(after_b)}"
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
        else _sqlite_disk_stats(target.db_url, target.root)["total_bytes"]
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


def build_copilot_hooks_config(code_dir: str, python_exe: str | None = None) -> dict[str, Any]:
    py = python_exe or "python3"
    sh_dir, sh_py = shlex.quote(code_dir), shlex.quote(py)
    ps_dir, ps_py = _ps_quote(code_dir), _ps_quote(py)
    events = (
        ("sessionStart", "start", 15),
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
                "powershell": f"$env:PYTHONPATH={ps_dir}; & {ps_py} -B -m rtxn hook {sub_ev}",
                "timeoutSec": timeout_s,
            }
        ]
    return {"version": 1, "hooks": hooks}


def install_hooks(repo_dir: str | None, user_scope: bool, force: bool = False) -> str:
    code_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if user_scope:
        copilot_home = os.environ.get("COPILOT_HOME") or os.path.expanduser("~/.copilot")
        dest = os.path.join(copilot_home, "hooks", "rtxn.json")
    else:
        base = os.path.realpath(repo_dir or os.getcwd())
        info = _git_info(base)
        dest = os.path.join(info[0] if info else base, ".github", "hooks", "rtxn.json")

    if os.path.exists(dest) and not force:
        raise FileExistsError(f"{dest} already exists (pass --force to overwrite)")
    cfg = build_copilot_hooks_config(code_dir=code_dir, python_exe=sys.executable)
    _save_json_atomic(dest, cfg, public_read=not user_scope)
    return dest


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
        if session_id and not apply_all:
            sid = session_id if session_id.startswith("S-") else f"S-{session_id}"
            with store.tx() as conn:
                n = conn.execute(
                    f"UPDATE txn SET state=? WHERE (id=? OR id=?) AND state IN ({marks})",
                    (dst_state, session_id, sid, *src_states),
                ).rowcount
                if n:
                    conn.execute(
                        "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                        (sid, sid, action, f"manual {action}"),
                    )
        else:
            with store.tx() as conn:
                n = conn.execute(
                    f"UPDATE txn SET state=? WHERE state IN ({marks})",
                    (dst_state, *src_states),
                ).rowcount
                if n:
                    conn.execute(
                        "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                        ("cli", None, action, f"manual {action} ({n} session(s))"),
                    )
        if action == "pause":
            _checkpoint_sqlite_passive(store)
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
    p_status.add_argument("--cwd", default=None, help="Git repository directory")
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    p_gc = sub.add_parser("gc", help="Garbage-collect finished txns and compact SQLite DB")
    p_gc.add_argument("--root", default=None, help="Explicit rtxn environment directory")
    p_gc.add_argument("--cwd", default=None, help="Git repository directory")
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

    p_inst = sub.add_parser("install", help="Install rtxn hooks for GitHub Copilot CLI")
    p_inst.add_argument("--repo", default=None, help="Install into <repo>/.github/hooks/rtxn.json")
    p_inst.add_argument(
        "--user", action="store_true", help="Install into ~/.copilot/hooks/rtxn.json"
    )
    p_inst.add_argument("--force", action="store_true", help="Overwrite existing rtxn.json")

    p_hook = sub.add_parser("hook", help="Internal lifecycle hook invoked by Copilot CLI")
    p_hook.add_argument("event", choices=("start", "pre", "post", "stop", "end"))
    p_hook.add_argument("--cwd", default=None)
    p_hook.add_argument("--product", choices=PRODUCTS, default="copilot")
    p_hook.add_argument("--max-blocks", type=int, default=6)
    return parser


def _log_hook_error(cwd_hint: str | None, tb: str) -> None:
    logger.debug("rtxn hook error: %s", tb)
    target = resolve_target(cwd=cwd_hint, create=False)
    if target is None:
        return
    try:
        err_dir = os.path.join(target.root, "hooks")
        os.makedirs(err_dir, exist_ok=True)
        with open(os.path.join(err_dir, "errors.log"), "a", encoding="utf-8") as handle:
            handle.write(tb + "\n")
    except OSError:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "install":
        dest = install_hooks(repo_dir=args.repo, user_scope=bool(args.user), force=bool(args.force))
        sys.stdout.write(f"Installed rtxn Copilot hooks -> {dest}\n")
        return 0

    if args.cmd == "hook":
        reply: dict[str, Any] = {}
        try:
            raw = sys.stdin.read() if not sys.stdin.isatty() else ""
            parsed = json.loads(raw) if raw.strip() else {}
            payload = parsed if isinstance(parsed, dict) else {}
            reply = handle_hook(
                event=args.event,
                payload=payload,
                cwd_override=args.cwd,
                product=args.product,
                max_blocks=args.max_blocks,
            )
        except Exception:
            _log_hook_error(args.cwd, traceback.format_exc())
            reply = {}
        if reply:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False))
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
