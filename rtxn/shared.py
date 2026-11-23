"""rtxn for agents that work in one shared directory (no worktrees), attached by hooks.

    python3 -B -m rtxn.shared post|stop --root STATE --workspace DIR --acceptance DIR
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
import json
import os
import sys
import tempfile
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple

from .env import file_lock
from .gateway import _file_delta
from .gitstore import NULL_OID, Repo, git
from .hooks import CONTEXT_LIMIT, PRODUCTS, _clip, _context, observed, parse_event
from .store import Store
from .validator import Validator

STORE_FILE = "txn.db"
KNOWN_FILE = "workspace.json"  # the directory's content as of the last hook: path -> blob
LOCK_FILE = "shared.lock"
ACTIVE = ("ACTIVE", "REPAIR")

_NOTICE = ("[rtxn] While you were working, another agent changed files you used. You "
           "work in the same directory, so your files already show these changes. Check "
           "whether anything you wrote depends on them and update it before you finish.")
_STALE = ("[rtxn] Your changes were not admitted: another agent changed files you used. "
          "Your files already show these changes. Update anything that depends on them, "
          "then finish.")
_REJECTED = ("[rtxn] Your changes were not admitted: checks failed ({detail}). Fix your "
             "files (the tests cannot be changed), then finish.")


# ----------------------------------------------------------------- directory
def scan(ws: str) -> Dict[str, str]:
    """Every file of the directory that Git would track (honoring its excludes): blob id."""
    out = git(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ws).stdout
    paths = sorted({p for p in out.split("\0")
                    if p and os.path.isfile(os.path.join(ws, *p.split("/")))})
    if not paths:
        return {}
    oids = git(["hash-object", "-w", "--stdin-paths"], cwd=ws,
               stdin="\n".join(paths) + "\n").stdout.split()
    return dict(zip(paths, oids))


def snapshot(ws: str, parent: str) -> str:
    """A commit of the directory on top of ``parent``, through a private index."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        git(["read-tree", parent], cwd=ws, extra_env=env)
        git(["add", "-A"], cwd=ws, extra_env=env)
        tree = git(["write-tree"], cwd=ws, extra_env=env).stdout.strip()
    return git(["commit-tree", tree, "-p", parent, "-m", "snapshot"], cwd=ws).stdout.strip()


def _load(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default


def _save(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1, sort_keys=True)
    os.replace(tmp, path)


# ------------------------------------------------------------- the layer
class Shared:
    """One hook invocation's view of the shared directory and the metadata store."""

    def __init__(self, root: str, ws: str) -> None:
        self.root, self.ws = root, ws
        self.store = Store(os.path.join(root, STORE_FILE))
        self.repo = Repo(os.path.join(ws, ".git"))

    def close(self) -> None:
        self.store.close()

    # transactions -----------------------------------------------------
    def begin(self, agent: str, task: str) -> str:
        """The agent's active transaction, opened at the directory's current commit."""
        row = self.store.conn.execute(
            "SELECT id FROM txn WHERE agent=? AND state IN ('ACTIVE','REPAIR')",
            (agent,)).fetchone()
        if row:
            return row["id"]
        n = self.store.conn.execute("SELECT COUNT(*) FROM txn").fetchone()[0] + 1
        txn = f"T{n}-{agent}"
        head = git(["rev-parse", "HEAD"], cwd=self.ws).stdout.strip()
        with self.store.tx() as c:
            c.execute("INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
                      "VALUES (?,?,?,?, 'ACTIVE', ?)", (txn, agent, task, head, self.ws))
        self.store.log(agent, txn, "begin", f"task {task} at {head[:12]}")
        return txn

    def txn_of(self, agent: str) -> Optional[str]:
        row = self.store.conn.execute(
            "SELECT id FROM txn WHERE agent=? AND state IN ('ACTIVE','REPAIR')",
            (agent,)).fetchone()
        return row["id"] if row else None

    # record -----------------------------------------------------------
    def sync_writes(self, agent: str, txn: str) -> Tuple[Dict[str, str], List[str]]:
        """Attribute the directory's changes since the last hook to ``agent``; notify
        every other active agent that saw an older version of a changed file."""
        known_path = os.path.join(self.root, KNOWN_FILE)
        known: Dict[str, str] = _load(known_path, {})
        current = scan(self.ws)
        changed = {p: (known.get(p, NULL_OID), current.get(p, NULL_OID))
                   for p in set(known) | set(current) if known.get(p) != current.get(p)}
        notified: List[str] = []
        with self.store.tx() as c:
            for path, (old, new) in sorted(changed.items()):
                if c.execute("UPDATE write_set SET new_blob=? WHERE txn=? AND path=?",
                             (new, txn, path)).rowcount == 0:
                    c.execute("INSERT INTO write_set(txn, path, base_blob, new_blob) "
                              "VALUES (?,?,?,?)", (txn, path, old, new))
                _saw(c, txn, path, new)  # an agent knows what it wrote
                c.execute("INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                          (agent, txn, "write", f"{path} {old[:12]} -> {new[:12]}"))
                for other, seen in c.execute(
                        "SELECT r.txn, r.blob FROM read_set r JOIN txn t ON t.id = r.txn "
                        "WHERE r.path=? AND r.txn != ? AND t.state IN ('ACTIVE','REPAIR') "
                        "AND r.blob != ? ORDER BY r.txn", (path, txn, new)).fetchall():
                    c.execute("DELETE FROM notification WHERE txn=? AND kind='file' AND "
                              "target=? AND delivered=0", (other, path))
                    c.execute("INSERT OR IGNORE INTO notification(txn, cause, kind, target, "
                              "old_value, new_value) VALUES (?,?, 'file', ?,?,?)",
                              (other, txn, path, seen, new))
                    c.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (other,))
                    notified.append(f"{other}[{path}]")
        _save(known_path, current)
        return {p: f"{old[:12]} -> {new[:12]}" for p, (old, new) in changed.items()}, notified

    def record_reads(self, agent: str, txn: str, tool: str, args: Dict[str, Any],
                     result: str) -> List[str]:
        current = _load(os.path.join(self.root, KNOWN_FILE), {})
        paths, _ = observed(self.ws, tool, args, result, set(current))
        read = sorted(p for p in paths if p in current)
        with self.store.tx() as c:
            for path in read:
                _saw(c, txn, path, current[path])
            if read:
                c.execute("INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                          (agent, txn, "read", ", ".join(read)))
        return read

    # notify -----------------------------------------------------------
    def deliver(self, agent: str, txn: str) -> List[str]:
        """The changes not yet shown to the agent, as rendered diffs; afterwards the
        agent has seen the current version of those files."""
        current = _load(os.path.join(self.root, KNOWN_FILE), {})
        with self.store.tx() as c:
            rows = c.execute("SELECT * FROM notification WHERE txn=? AND delivered=0 "
                             "ORDER BY id", (txn,)).fetchall()
            c.execute("UPDATE notification SET delivered=1 WHERE txn=? AND delivered=0", (txn,))
            for row in rows:
                _saw(c, txn, row["target"], current.get(row["target"], NULL_OID))
            c.execute("UPDATE txn SET state='ACTIVE' WHERE id=? AND state='REPAIR'", (txn,))
            if rows:
                c.execute("INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                          (agent, txn, "notified",
                           ", ".join(f"{r['target']} (by {r['cause']})" for r in rows)))
        parts = []
        for row in rows:
            headline, diff = _file_delta(self.repo.get_blob(row["old_value"]),
                                         self.repo.get_blob(row["new_value"]), row["target"])
            writer = row["cause"].split("-", 1)[-1]
            parts.append(f"{row['target']} changed by agent {writer}: {headline}\n{diff}".rstrip())
        return parts

    # admit ------------------------------------------------------------
    def admit(self, agent: str, txn: str, task: str, acceptance: str) -> Tuple[str, str]:
        """(outcome, detail): STALE if the agent has not been shown every change to the
        files it saw, REJECTED if the checks fail on a snapshot, else ADMITTED."""
        pending = self.store.conn.execute(
            "SELECT COUNT(*) FROM notification WHERE txn=? AND delivered=0",
            (txn,)).fetchone()[0]
        if pending:
            return "STALE", ""
        row = self.store.conn.execute("SELECT snapshot FROM txn WHERE id=?", (txn,)).fetchone()
        admitted = [r["task"] for r in self.store.conn.execute(
            "SELECT task FROM txn WHERE state='COMMITTED' ORDER BY rowid")]
        last = self.store.conn.execute(
            "SELECT new_oid FROM publication WHERE state='PUBLISHED' ORDER BY id DESC "
            "LIMIT 1").fetchone()
        parent = last["new_oid"] if last else row["snapshot"]
        commit = snapshot(self.ws, parent)
        tasks = [task] + [t for t in admitted if t != task]
        report = Validator(acceptance, os.path.join(self.root, "validator")).validate(
            self.repo, commit, tasks)
        if not report.passed:
            self.store.log(agent, txn, "rejected", report.render())
            return "REJECTED", report.render()
        with self.store.tx() as c:
            c.execute("INSERT INTO publication(txn, ref, old_oid, new_oid, state) "
                      "VALUES (?, 'workspace', ?, ?, 'PUBLISHED')", (txn, parent, commit))
            c.execute("UPDATE txn SET state='COMMITTED', commit_oid=? WHERE id=?", (commit, txn))
            c.execute("INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                      (agent, txn, "admitted", f"{commit[:12]} ({report.render()})"))
        return "ADMITTED", report.render()


def _saw(c: Any, txn: str, path: str, blob: str) -> None:
    c.execute("INSERT INTO read_set(txn, path, blob) VALUES (?,?,?) "
              "ON CONFLICT(txn, path) DO UPDATE SET blob=excluded.blob", (txn, path, blob))


def init(root: str, ws: str, agents: List[Tuple[str, str]]) -> None:
    """Create the store, record the directory's content, and open each agent's transaction."""
    os.makedirs(os.path.join(root, "hooks"), exist_ok=True)
    layer = Shared(root, ws)
    try:
        _save(os.path.join(root, KNOWN_FILE), scan(ws))
        for agent, task in agents:
            layer.begin(agent, task)
    finally:
        layer.close()


# ---------------------------------------------------------------------- hooks
def post(opts: argparse.Namespace, layer: Shared, payload: Dict[str, Any],
         entry: Dict[str, Any]) -> Dict[str, Any]:
    tool, args, result = parse_event(payload)
    txn = layer.txn_of(opts.agent)
    entry.update(tool=tool, txn=txn)
    if txn is None:
        return {}
    entry["writes"], entry["notified"] = layer.sync_writes(opts.agent, txn)
    entry["reads"] = layer.record_reads(opts.agent, txn, tool, args, result)
    deltas = layer.deliver(opts.agent, txn)
    entry["delivered"] = len(deltas)
    if not deltas:
        return {}
    return _context(opts.product, _clip("\n\n".join([_NOTICE, *deltas])))


def stop(opts: argparse.Namespace, layer: Shared, state: Dict[str, Any],
         entry: Dict[str, Any]) -> Dict[str, Any]:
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
    return {"decision": "block", "reason": reason[:CONTEXT_LIMIT]}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("event", choices=("post", "stop"))
    parser.add_argument("--root", required=True, help="the layer's state directory")
    parser.add_argument("--workspace", required=True, help="the shared directory")
    parser.add_argument("--acceptance", required=True, help="tests run at admission")
    parser.add_argument("--agent", default=os.environ.get("RTXN_AGENT"))
    parser.add_argument("--task", default=os.environ.get("RTXN_TASK"))
    parser.add_argument("--product", choices=PRODUCTS, default="copilot")
    parser.add_argument("--max-blocks", type=int, default=6,
                        help="stop blocks before the hook lets the agent finish anyway")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _parser()
    opts = parser.parse_args(argv)
    if not opts.agent or not opts.task:
        parser.error("--agent and --task (or RTXN_AGENT and RTXN_TASK) are required")
    hooks_dir = os.path.join(opts.root, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)
    entry: Dict[str, Any] = {"t0": round(time.time(), 3), "event": opts.event}
    reply: Dict[str, Any] = {}
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        with file_lock(os.path.join(opts.root, LOCK_FILE)):
            layer = Shared(opts.root, opts.workspace)
            try:
                state_path = os.path.join(hooks_dir, f"{opts.agent}.state.json")
                state = _load(state_path, {})
                reply = (post(opts, layer, payload, entry) if opts.event == "post"
                         else stop(opts, layer, state, entry))
                _save(state_path, state)
            finally:
                layer.close()
    except Exception:  # fail open: the product continues without this observation
        entry["error"] = traceback.format_exc()
        with open(os.path.join(hooks_dir, f"{opts.agent}.log"), "a", encoding="utf-8") as log:
            log.write(entry["error"])
        reply = {}
    entry.update(t1=round(time.time(), 3), reply=reply)
    with open(os.path.join(hooks_dir, f"{opts.agent}.events.jsonl"), "a",
              encoding="utf-8") as log:
        log.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    sys.stdout.write(json.dumps(reply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
