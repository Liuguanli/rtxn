"""rtxn for agents that work in one shared directory (no worktrees), attached by hooks.

    python3 -B -m rtxn.shared start|prompt|post|stop --root STATE --workspace DIR --acceptance DIR
        [--agent A --task T] [--product copilot|codex] [--max-blocks 6]

Without worktrees there is no isolation: an agent's writes are visible to the others at
once, and nothing is published atomically. What remains of rtxn is the rest of its
design, over the same metadata tables (``rtxn.store``):

* record: after every tool call, the files that changed in the directory since the
  last hook (``write_set``), attributed to the agent whose hook sees the change first,
  and the files the call read. A directory scan finds the writes, so writes through the
  shell count too. ``read_set`` holds the last version of each file the agent saw: read,
  wrote itself, or was shown in a notification.
* notify: a change to a file that another active agent saw in an older version is
  recorded for that agent at once (``notification``) and shown to it, with the diff, on
  its next tool result; its directory already holds the new content.
* admit: when an agent wants to finish, it must first have been shown every change to
  the files it saw, and the tests of its task and of every task admitted before must
  pass on a snapshot of the directory (``publication``); otherwise its stop is blocked
  and it is told why.

Hooks of all agents run one at a time (a lock), so a write is attributed exactly when
two agents' tool calls do not overlap; with overlapping calls, a change can be credited
to the agent whose hook ran first. Literal searches are not recorded in this mode.
A hook failure is logged and fails open.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import traceback
from typing import Any

from .deps import reconcile_directory_reads
from .env import file_lock
from .gateway import _file_delta
from .gitstore import NULL_OID, Repo, git
from .hooks import (
    CONTEXT_EVENTS,
    CONTEXT_LIMIT,
    PRODUCTS,
    _clip,
    _context,
    _format_context,
    _stop_block_reply,
    observed,
    parse_event,
    read_stdin_utf8,
)
from .store import Store
from .substrate import (
    SUBSTRATE_ENV,
    FilesystemSubstrate,
    GitSubstrate,
    WorkspaceSubstrate,
    atomic_write_bytes,
    detect_substrate,
    ensure_private_dir,
    fs_state_root_for,
    git_worktree_info,
    is_uri_workspace,
    render_substrate_delta,
    save_substrate_meta,
    with_state_root,
)
from .validator import Validator, _safe_copy_workspace

STORE_FILE = "txn.db"
KNOWN_FILE = "workspace.json"  # the directory's content as of the last hook: path -> blob
LOCK_FILE = "shared.lock"
CLI_LOCK_FILE = "rtxn.lock"
ACTIVE = ("ACTIVE", "REPAIR")

_NOTICE = (
    "[rtxn] While you were working, another agent changed files you used. You "
    "work in the same directory, so your files already show these changes. Check "
    "whether anything you wrote depends on them and update it before you finish."
)
_STALE = (
    "[rtxn] Your changes were not admitted: another agent changed files you used. "
    "Your files already show these changes. Update anything that depends on them, "
    "then finish."
)
_REJECTED = (
    "[rtxn] Your changes were not admitted: checks failed ({detail}). Fix your "
    "files (the tests cannot be changed), then finish."
)


# ----------------------------------------------------------------- directory
def _shared_substrate(ws: str, root: str | None = None) -> WorkspaceSubstrate:
    st_override = os.path.realpath(root) if root else None
    forced = (os.environ.get(SUBSTRATE_ENV) or "").strip()
    if is_uri_workspace(ws) or forced not in ("", "git", "filesystem"):
        detected = detect_substrate(ws)
        if detected is not None:
            return with_state_root(detected, st_override) if st_override else detected
    ws_real = os.path.realpath(ws)
    if forced != "filesystem":
        info = git_worktree_info(ws_real)
        if info is not None and info[0] == ws_real:
            return GitSubstrate(
                workspace=ws_real,
                state_root=st_override or os.path.join(info[1], "rtxn"),
                git_dir=info[1],
            )
    return FilesystemSubstrate(
        workspace=ws_real,
        state_root=st_override or fs_state_root_for(ws_real),
    )


def scan(ws: str, root: str | None = None) -> dict[str, str]:
    """Every tracked/eligible file of the directory -> content digest."""
    return _shared_substrate(ws, root).scan()


def _fs_tree_oid(files: dict[str, str]) -> str:
    payload = "\0".join(f"{k}:{v}" for k, v in sorted(files.items())).encode("utf-8")
    return hashlib.sha256(b"fstree\0" + payload).hexdigest()[:40]


def snapshot(ws: str, parent: str) -> str:
    """A commit of the directory on top of ``parent``, through a private index."""
    has_parent = bool(parent and parent != NULL_OID)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        git(
            ["read-tree", parent] if has_parent else ["read-tree", "--empty"],
            cwd=ws,
            extra_env=env,
        )
        git(["add", "-A"], cwd=ws, extra_env=env)
        tree = str(git(["write-tree"], cwd=ws, extra_env=env).stdout).strip()
    args = ["commit-tree", tree, "-m", "snapshot"] + (["-p", parent] if has_parent else [])
    return str(git(args, cwd=ws).stdout).strip()


def _load(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default


def _save(path: str, data: Any) -> None:
    atomic_write_bytes(path, (json.dumps(data, indent=1, sort_keys=True) + "\n").encode("utf-8"))


def _render_shared_delta(
    substrate: WorkspaceSubstrate,
    old_oid: str,
    new_oid: str,
    target: str,
) -> tuple[str, str]:
    return render_substrate_delta(substrate, None, old_oid, new_oid, target, _file_delta)


# ------------------------------------------------------------- the layer
class Shared:
    """One hook invocation's view of the shared directory and the metadata store."""

    def __init__(self, root: str, ws: str) -> None:
        ensure_private_dir(root)
        self.root = os.path.realpath(root)
        self.substrate = _shared_substrate(ws, self.root)
        save_substrate_meta(self.substrate)
        self.ws = self.substrate.workspace
        self.store = Store(os.path.join(self.root, STORE_FILE))
        self.repo: Repo | None = (
            self.substrate.repo if isinstance(self.substrate, GitSubstrate) else None
        )

    def close(self) -> None:
        self.store.close()

    # transactions -----------------------------------------------------
    def begin(self, agent: str, task: str) -> str:
        """The agent's active transaction, opened at the directory's current snapshot."""
        row = self.store.conn.execute(
            "SELECT id FROM txn WHERE agent=? AND state IN ('ACTIVE','REPAIR')", (agent,)
        ).fetchone()
        if row:
            return str(row["id"])
        n = self.store.conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0] + 1
        txn = f"T{n}-{agent}"
        head = (
            self.substrate.head_id()
            if self.repo is not None
            else _fs_tree_oid(self.substrate.scan())
        )
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
                "VALUES (?,?,?,?, 'ACTIVE', ?)",
                (txn, agent, task, head, self.ws),
            )
        self.store.log(agent, txn, "begin", f"task {task} at {head[:12]}")
        return txn

    def txn_of(self, agent: str) -> str | None:
        row = self.store.conn.execute(
            "SELECT id FROM txn WHERE agent=? AND state IN ('ACTIVE','REPAIR')", (agent,)
        ).fetchone()
        return str(row["id"]) if row else None

    # record -----------------------------------------------------------
    def sync_writes(self, agent: str, txn: str | None) -> tuple[dict[str, str], list[str]]:
        """A change observed before a turn belongs to no agent (txn=None)."""
        known_path = os.path.join(self.root, KNOWN_FILE)
        known: dict[str, str] = _load(known_path, {})
        current = self.substrate.scan()
        changed = {
            p: (known.get(p, NULL_OID), current.get(p, NULL_OID))
            for p in set(known) | set(current)
            if known.get(p) != current.get(p)
        }
        notified: list[str] = []
        with self.store.tx() as c:
            for path, (old, new) in sorted(changed.items()):
                if txn is not None:
                    updated = c.execute(
                        "UPDATE write_set SET new_blob=? WHERE txn=? AND path=?", (new, txn, path)
                    ).rowcount
                    if updated == 0:
                        c.execute(
                            "INSERT INTO write_set(txn, path, base_blob, new_blob) VALUES (?,?,?,?)",
                            (txn, path, old, new),
                        )
                    _saw(c, txn, path, new)
                c.execute(
                    "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                    (agent, txn, "write", f"{path} {old[:12]} -> {new[:12]}"),
                )
                for other, seen in c.execute(
                    "SELECT r.txn, r.blob FROM read_set r JOIN txn t ON t.id = r.txn "
                    "WHERE r.path=? AND r.txn != ? AND t.state IN ('ACTIVE','REPAIR','PAUSED') "
                    "ORDER BY r.txn",
                    (path, txn or ""),
                ).fetchall():
                    c.execute(
                        "DELETE FROM notification WHERE txn=? AND kind='file' AND "
                        "target=? AND (delivered=0 OR new_value=?)",
                        (other, path, new),
                    )
                    if seen == new:
                        c.execute(
                            "UPDATE txn SET state='ACTIVE' WHERE id=? AND state='REPAIR' "
                            "AND NOT EXISTS (SELECT 1 FROM notification WHERE txn=? AND delivered=0)",
                            (other, other),
                        )
                        continue
                    c.execute(
                        "INSERT OR IGNORE INTO notification(txn, cause, kind, target, "
                        "old_value, new_value) VALUES (?,?, 'file', ?,?,?)",
                        (other, txn or "external", path, seen, new),
                    )
                    c.execute(
                        "UPDATE txn SET state='REPAIR' WHERE id=? AND state='ACTIVE'", (other,)
                    )
                    notified.append(f"{other}[{path}]")
        _save(known_path, current)
        return {p: f"{old[:12]} -> {new[:12]}" for p, (old, new) in changed.items()}, notified

    def record_reads(
        self, agent: str, txn: str, tool: str, args: dict[str, Any], result: str
    ) -> list[str]:
        current = _load(os.path.join(self.root, KNOWN_FILE), {})
        paths, _ = observed(self.ws, tool, args, result, set(current))
        read = sorted(p for p in paths if p in current)
        with self.store.tx() as c:
            for path in read:
                _saw(c, txn, path, current[path])
            if read:
                c.execute(
                    "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                    (agent, txn, "read", ", ".join(read)),
                )
        return read

    # notify -----------------------------------------------------------
    def deliver(self, agent: str, txn: str) -> list[str]:
        """The changes not yet shown to the agent, as rendered diffs; afterwards the
        agent has seen the current version of those files."""
        current = _load(os.path.join(self.root, KNOWN_FILE), {})
        with self.store.tx() as c:
            rows = c.execute(
                "SELECT * FROM notification WHERE txn=? AND delivered=0 ORDER BY id", (txn,)
            ).fetchall()
            c.execute("UPDATE notification SET delivered=1 WHERE txn=? AND delivered=0", (txn,))
            for row in rows:
                _saw(c, txn, row["target"], current.get(row["target"], NULL_OID))
            c.execute("UPDATE txn SET state='ACTIVE' WHERE id=? AND state='REPAIR'", (txn,))
            if rows:
                c.execute(
                    "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                    (
                        agent,
                        txn,
                        "notified",
                        ", ".join(f"{r['target']} (by {r['cause']})" for r in rows),
                    ),
                )
        parts = []
        for row in rows:
            headline, diff = _render_shared_delta(
                self.substrate, str(row["old_value"]), str(row["new_value"]), str(row["target"])
            )
            writer = row["cause"].split("-", 1)[-1]
            by = "externally" if row["cause"] == "external" else f"by agent {writer}"
            parts.append(f"{row['target']} changed {by}: {headline}\n{diff}".rstrip())
        return parts

    # admit ------------------------------------------------------------
    def admit(self, agent: str, txn: str, task: str, acceptance: str) -> tuple[str, str]:
        """(outcome, detail): STALE if the agent has not been shown every change to the
        files it saw, REJECTED if the checks fail on a snapshot, else ADMITTED."""
        pending = self.store.conn.execute(
            "SELECT COUNT(*) FROM notification WHERE txn=? AND delivered=0", (txn,)
        ).fetchone()[0]
        if pending:
            return "STALE", ""
        row = self.store.conn.execute("SELECT snapshot FROM txn WHERE id=?", (txn,)).fetchone()
        admitted = [
            r["task"]
            for r in self.store.conn.execute(
                "SELECT task FROM txn WHERE state='COMMITTED' ORDER BY rowid"
            )
        ]
        last = self.store.conn.execute(
            "SELECT new_oid FROM publication WHERE state='PUBLISHED' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        parent = last["new_oid"] if last else row["snapshot"]
        tasks = [task] + [t for t in admitted if t != task]
        validator = Validator(acceptance, os.path.join(self.root, "validator"))
        if self.repo is not None:
            commit = snapshot(self.ws, parent)
            report = validator.validate(self.repo, commit, tasks)
        elif not is_uri_workspace(self.ws) and os.path.isdir(self.ws):
            with tempfile.TemporaryDirectory(dir=validator.work_root) as stage_box:
                staged_ws = os.path.join(stage_box, "staged")
                _safe_copy_workspace(
                    self.ws,
                    staged_ws,
                    exclude_roots=(self.root, validator.work_root),
                )
                staged_sub = FilesystemSubstrate(workspace=staged_ws, state_root=self.root)
                commit = _fs_tree_oid(staged_sub.scan(persist_cache=False))
                report = validator.validate_directory(
                    staged_ws, tasks, exclude_roots=(self.root,)
                )
        else:
            commit = _fs_tree_oid(self.substrate.scan())
            report = validator.validate_directory(self.ws, tasks, exclude_roots=(self.root,))
        if not report.passed:
            self.store.log(agent, txn, "rejected", report.render())
            return "REJECTED", report.render()
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO publication(txn, ref, old_oid, new_oid, state) "
                "VALUES (?, 'workspace', ?, ?, 'PUBLISHED')",
                (txn, parent, commit),
            )
            c.execute("UPDATE txn SET state='COMMITTED', commit_oid=? WHERE id=?", (commit, txn))
            c.execute(
                "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                (agent, txn, "admitted", f"{commit[:12]} ({report.render()})"),
            )
        return "ADMITTED", report.render()


def _saw(c: Any, txn: str, path: str, blob: str) -> None:
    c.execute(
        "INSERT INTO read_set(txn, path, blob) VALUES (?,?,?) "
        "ON CONFLICT(txn, path) DO UPDATE SET blob=excluded.blob",
        (txn, path, blob),
    )


def init(root: str, ws: str, agents: list[tuple[str, str]]) -> None:
    """Create the store, record the directory's content, and open each agent's transaction."""
    ensure_private_dir(root)
    os.makedirs(os.path.join(root, "hooks"), exist_ok=True)
    with (
        file_lock(os.path.join(root, CLI_LOCK_FILE)),
        file_lock(os.path.join(root, LOCK_FILE)),
    ):
        layer = Shared(root, ws)
        try:
            _save(os.path.join(root, KNOWN_FILE), layer.substrate.scan())
            for agent, task in agents:
                layer.begin(agent, task)
        finally:
            layer.close()


# ---------------------------------------------------------------------- hooks
def activate(opts: argparse.Namespace, layer: Shared, entry: dict[str, Any]) -> dict[str, Any]:
    txn = layer.txn_of(opts.agent)
    if txn is None:
        return {}
    entry["txn"] = txn
    entry["external"], entry["notified"] = layer.sync_writes("external", None)
    current = _load(os.path.join(layer.root, KNOWN_FILE), {})
    with layer.store.tx() as conn:
        reconcile_directory_reads(conn, txn, current, layer.substrate.get_text)
    if opts.product == "cursor" and opts.event == "prompt":
        return {"continue": True}
    deltas = layer.deliver(opts.agent, txn)
    entry["delivered"] = len(deltas)
    if not deltas:
        return {}
    intro = "[rtxn] Files you used changed. Review these changes before continuing:"
    return _context(opts.product, _format_context([intro, *deltas]), CONTEXT_EVENTS[opts.event])


def post(
    opts: argparse.Namespace, layer: Shared, payload: dict[str, Any], entry: dict[str, Any]
) -> dict[str, Any]:
    tool, args, result = parse_event(payload)
    txn = layer.txn_of(opts.agent)
    entry.update(tool=tool, txn=txn)
    if txn is None:
        return {}
    entry["writes"], entry["notified"] = layer.sync_writes(opts.agent, txn)
    entry["reads"] = layer.record_reads(opts.agent, txn, tool, args, result)
    if opts.product == "cursor" and payload.get("hook_event_name") == "afterFileEdit":
        return {}
    deltas = layer.deliver(opts.agent, txn)
    entry["delivered"] = len(deltas)
    if not deltas:
        return {}
    return _context(opts.product, _clip("\n\n".join([_NOTICE, *deltas])))


def stop(
    opts: argparse.Namespace, layer: Shared, state: dict[str, Any], entry: dict[str, Any]
) -> dict[str, Any]:
    txn = layer.txn_of(opts.agent)
    entry["txn"] = txn
    if txn is None:
        return {}
    entry["writes"], entry["notified"] = layer.sync_writes(opts.agent, txn)
    outcome, detail = layer.admit(opts.agent, txn, opts.task, opts.acceptance)
    entry["outcome"] = outcome + (f" ({detail})" if detail else "")
    if outcome == "ADMITTED":
        return {}
    if outcome == "STALE":
        deltas = layer.deliver(opts.agent, txn)
        entry["delivered"] = len(deltas)
        reason = _clip("\n\n".join([_STALE, *deltas]))
    else:
        reason = _REJECTED.format(detail=detail)
    state["blocks"] = state.get("blocks", 0) + 1
    if state["blocks"] > opts.max_blocks:
        entry["gave_up"] = True
        return {}
    return _stop_block_reply(opts.product, reason[:CONTEXT_LIMIT])


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("event", choices=("start", "prompt", "post", "stop"))
    parser.add_argument("--root", required=True, help="the layer's state directory")
    parser.add_argument("--workspace", required=True, help="the shared directory")
    parser.add_argument("--acceptance", required=True, help="tests run at admission")
    parser.add_argument("--agent", default=os.environ.get("RTXN_AGENT"))
    parser.add_argument("--task", default=os.environ.get("RTXN_TASK"))
    parser.add_argument("--product", choices=PRODUCTS, default="copilot")
    parser.add_argument(
        "--max-blocks",
        type=int,
        default=6,
        help="stop blocks before the hook lets the agent finish anyway",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    opts = parser.parse_args(argv)
    if not opts.agent or not opts.task:
        parser.error("--agent and --task (or RTXN_AGENT and RTXN_TASK) are required")
    hooks_dir = os.path.join(opts.root, "hooks")
    ensure_private_dir(opts.root)
    os.makedirs(hooks_dir, exist_ok=True)
    entry: dict[str, Any] = {"t0": round(time.time(), 3), "event": opts.event}
    reply: dict[str, Any] = {}
    try:
        raw = read_stdin_utf8()
        parsed = json.loads(raw) if raw.strip() else {}
        payload: dict[str, Any] = parsed if isinstance(parsed, dict) else {}
        with (
            file_lock(os.path.join(opts.root, CLI_LOCK_FILE)),
            file_lock(os.path.join(opts.root, LOCK_FILE)),
        ):
            layer = Shared(opts.root, opts.workspace)
            try:
                state_path = os.path.join(hooks_dir, f"{opts.agent}.state.json")
                state = _load(state_path, {})
                if opts.event in ("start", "prompt"):
                    reply = activate(opts, layer, entry)
                elif opts.event == "post":
                    reply = post(opts, layer, payload, entry)
                else:
                    reply = stop(opts, layer, state, entry)
                _save(state_path, state)
            finally:
                layer.close()
    except Exception:  # fail open: the product continues without this observation
        entry["error"] = traceback.format_exc()
        with open(os.path.join(hooks_dir, f"{opts.agent}.log"), "a", encoding="utf-8") as log:
            log.write(entry["error"])
        reply = {}
    entry.update(t1=round(time.time(), 3), reply=reply)
    with open(os.path.join(hooks_dir, f"{opts.agent}.events.jsonl"), "a", encoding="utf-8") as log:
        log.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    sys.stdout.write(json.dumps(reply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
