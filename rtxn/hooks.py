"""Attach rtxn to an unmodified agent product (GitHub Copilot CLI or Codex) via hooks.

    python3 -B -m rtxn.hooks start|prompt|post|stop --root ENV --agent A --task T --acceptance DIR
        [--mode M] [--product copilot|codex]
        [--role consumer|provider|none --watch PATH --barrier DIR --hold S]

The agent keeps its native tools and edits its own worktree; neither its prompt nor
its tools mention rtxn. The product runs this module as a hook:

* ``start`` and ``prompt`` check pinned notes and open tasks before the agent
  acts. They do not check out a new snapshot over uncaptured worktree edits.
* ``post`` runs after every tool call. It records the files the call read (and a
  predicate read for a literal grep), adopts the worktree's edits as tentative
  writes, and delivers pending notifications, with diffs, as additional context on
  that tool result (REACTIVE mode).
* ``stop`` runs when the agent wants to finish. It commits; unless the commit is
  published, it blocks the stop and tells the agent what to repair.

Read capture is best effort (shell commands count the tracked files they mention).
Hooks are observers, not the trust boundary: the coordinator validates every
publication and only it can move the guarded ref. A hook failure is logged and
fails open.

The optional barrier fixes the interleaving of a two-agent run, like
``pilot.barrier``: the consumer is held right after it first writes ``--watch``
until the provider has published, and the provider's first commit waits until the
consumer has written it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import sqlite3
import sys
import time
import traceback
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .coordinator import MODES, REACTIVE, CommitOutcome, Coordinator
from .deps import DELTA, FULL
from .env import Environment, file_lock, open_environment
from .gateway import ProtocolError, RefreshReport, Session, _path_problem
from .gitstore import MAIN_REF, git
from .mcp_server import _render_deltas, open_session
from .notes import stale_notes
from .substrate import is_strict_subpath, same_path

OBSERVED, PUBLISHED = "observed", "published"  # the marks pilot.barrier uses
ROLES = ("consumer", "provider", "none")
PRODUCTS = ("copilot", "claude", "codex", "cursor")
CONTEXT_EVENTS = {"start": "SessionStart", "prompt": "UserPromptSubmit", "post": "PostToolUse"}
CONTEXT_LIMIT = 8000  # Copilot caps a hook's output at 10 KB
_POLL_S = 0.1
_BUSY_TIMEOUT_MS = 30000

_FILE_TOOLS = {
    "view",
    "edit",
    "str_replace_editor",
    "str_replace",
    "Read",
    "Edit",
    "MultiEdit",
    "NotebookRead",
    "read_file",
    "edit_file",
}
_GREP_TOOLS = {"grep", "Grep", "rg", "Glob", "glob", "grep_search", "codebase_search"}
_SHELL_TOOLS = {
    "bash",
    "write_bash",
    "shell",
    "Bash",
    "local_shell",
    "exec_command",
    "powershell",
    "pwsh",
    "cmd",
    "run_terminal_cmd",
    "terminal",
}
_REGEX_META = set(".^$*+?()[]{}|\\")
_SEARCH_COMMAND = re.compile(r"(?:^|[\s|;&(])(?:grep|egrep|fgrep|rg|ag|ack)\s")
_TEST_COMMAND = re.compile(r"\b(?:unittest|pytest)\b")
_PATCH_UPDATE = re.compile(r"^\*\*\* Update File: (.+)$", re.M)

_POST_INTRO = (
    "[rtxn] While you were working, another agent published a new version "
    "({snapshot}) of files you read. Your working directory now shows that "
    "version, with your own edits kept. Check whether anything you wrote "
    "depends on these changes and update it before you finish."
)
_STALE_INTRO = (
    "[rtxn] Your changes were not published: another agent published a new "
    "version ({snapshot}) of files you read. Your working directory now shows "
    "that version, with your own edits kept. Update anything that depends on "
    "these changes, then finish."
)
_REASONS = {
    "ABORTED": "[rtxn] Your changes were discarded: another agent published a new "
    "version of files you read ({detail}). Your working directory was reset "
    "to the latest version. Redo your task from the beginning, then finish.",
    "REJECTED": "[rtxn] Your changes were not published: checks failed ({detail}). Fix "
    "your files (the tests cannot be changed), then finish.",
    "CONFLICT": "[rtxn] Your changes were not published: {detail}. Resolve the conflict "
    "markers, then finish.",
}
_BUSY = "[rtxn] Publishing is busy ({detail}). Finish again."


# ------------------------------------------------------------------ payloads
def parse_event(payload: Dict[str, Any]) -> Tuple[str, Dict[str, Any], str]:
    """(tool name, tool arguments, result text) from Copilot/Claude/Codex/Cursor payloads."""
    tool = str(
        payload.get("toolName")
        or payload.get("tool_name")
        or payload.get("hook_event_name")
        or ""
    )
    args = payload.get("toolArgs", payload.get("tool_input", {}))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {"command": args}
    parsed_args = dict(args) if isinstance(args, dict) else {}
    for top_key in ("file_path", "path", "command", "cwd"):
        if top_key not in parsed_args and isinstance(payload.get(top_key), str):
            parsed_args[top_key] = payload[top_key]
    return tool, parsed_args, _result_text(payload)


def _result_text(payload: Dict[str, Any]) -> str:
    for key, field in (("toolResult", "textResultForLlm"), ("tool_result", "text_result_for_llm")):
        value = payload.get(key)
        if isinstance(value, dict):
            return str(value.get(field) or "")
    value = payload.get("tool_response")
    if isinstance(value, dict):
        value = value.get("output") or value.get("stdout") or value.get("content") or ""
    return value if isinstance(value, str) else json.dumps(value) if value else ""


def _command(args: Dict[str, Any]) -> str:
    for key in ("command", "cmd", "input"):
        value = args.get(key)
        if isinstance(value, list):
            return " ".join(str(v) for v in value)
        if isinstance(value, str):
            return value
    return ""


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


# --------------------------------------------------------------- read capture
def relative(ws: str, value: Any) -> Optional[str]:
    """``value`` as a path relative to the worktree, or None if it lies outside."""
    if not isinstance(value, str) or not value.strip():
        return None
    expanded = os.path.expanduser(value.strip())
    root = os.path.realpath(ws)
    path = os.path.realpath(expanded if os.path.isabs(expanded) else os.path.join(root, expanded))
    if not is_strict_subpath(path, root):
        return None
    return os.path.relpath(path, root).replace(os.sep, "/").replace("\\", "/")


def _resolve_in_ws(
    ws: str,
    base_dir: str,
    value: Any,
    candidates: Set[str],
) -> Optional[str]:
    """Resolve ``value`` relative to ``base_dir`` first, falling back to ``ws`` root."""
    if not isinstance(value, str) or not value.strip():
        return None
    expanded = os.path.expanduser(value.strip())
    ws_real = os.path.realpath(ws)
    base_real = os.path.realpath(base_dir)
    raw = expanded if os.path.isabs(expanded) else os.path.join(base_real, expanded)
    rel = relative(ws_real, raw)
    if rel is not None and (
        rel in candidates or os.path.exists(os.path.join(ws_real, *rel.split("/")))
    ):
        return rel
    if not same_path(base_real, ws_real) and not os.path.isabs(expanded):
        fallback = relative(ws_real, expanded)
        if fallback is not None and (
            fallback in candidates or os.path.exists(os.path.join(ws_real, *fallback.split("/")))
        ):
            return fallback
    return rel


def _strip_roots(ws: str, text: str, cwd: Optional[str] = None) -> str:
    roots = {os.path.realpath(ws), os.path.abspath(ws)}
    if cwd:
        roots.update({os.path.realpath(cwd), os.path.abspath(cwd)})
    variants: Set[str] = set()
    for root in roots:
        variants.add(root + "\\")
        variants.add(root + "/")
        variants.add(root.replace("\\", "/") + "/")
    for prefix in sorted(variants, key=len, reverse=True):
        if os.name == "nt":
            text = re.sub(re.escape(prefix), "", text, flags=re.IGNORECASE)
        else:
            text = text.replace(prefix, "")
    return text.replace("${PWD}/", "").replace("$PWD/", "")


def _word(name: str) -> "re.Pattern[str]":
    return re.compile(
        r"(?<![\w.\-/\\])(?:\.[\\/])?" + re.escape(name) + r"(?![\w\-/\\]|\.\w)"
    )


def mentioned(
    ws: str,
    text: str,
    candidates: Set[str],
    cwd: Optional[str] = None,
) -> Set[str]:
    """Candidate paths that ``text`` names, by path or by a unique base name."""
    base_dir = os.path.realpath(cwd) if cwd and os.path.isdir(cwd) else os.path.realpath(ws)
    ws_real = os.path.realpath(ws)
    found: Set[str] = set()
    if not same_path(base_dir, ws_real):
        for tok in re.findall(r"[\w.\-/\\]+", text):
            rel = _resolve_in_ws(ws_real, base_dir, tok, candidates)
            if rel in candidates:
                found.add(rel)
    stripped = _strip_roots(ws, text, cwd=cwd)
    if os.name == "nt" and "\\" in stripped:
        stripped_norm = re.sub(
            r"(?<![A-Za-z]:)\\+(?=[\w.\-])",
            "/",
            stripped,
        )
    else:
        stripped_norm = stripped
    bases = Counter(posixpath.basename(p) for p in candidates)
    for path in candidates:
        base = posixpath.basename(path)
        names = (path, base) if base != path and bases[base] == 1 else (path,)
        if any(_word(name).search(stripped_norm) for name in names):
            if not same_path(base_dir, ws_real) and "/" not in path:
                sub_rel = relative(ws_real, base_dir)
                if sub_rel and f"{sub_rel}/{path}" in found:
                    continue
            found.add(path)
    return found


def _script_reads(ws: str, command: str, named: Set[str], candidates: Set[str]) -> Set[str]:
    """Files read by scripts the command runs (one level), including test modules."""
    scripts = {p for p in named if p.endswith((".py", ".sh"))}
    if _TEST_COMMAND.search(command):
        scripts |= {p for p in candidates if p.startswith("tests/") and p.endswith(".py")}
    found = set(scripts)
    for script in scripts:
        try:
            with open(os.path.join(ws, *script.split("/")), encoding="utf-8") as handle:
                found |= mentioned(ws, handle.read(), candidates)
        except (OSError, UnicodeDecodeError):
            continue
    return found


_GREP_LINE_PATH_RE = re.compile(r"^([A-Za-z]:[^:]+|[^:]+)")


def _paths_in_output(
    ws: str,
    text: str,
    candidates: Set[str],
    cwd: Optional[str] = None,
) -> Set[str]:
    base_dir = os.path.realpath(cwd) if cwd and os.path.isdir(cwd) else os.path.realpath(ws)
    found = set()
    for line in text.splitlines()[:2000]:
        m = _GREP_LINE_PATH_RE.match(line)
        head = m.group(1).strip() if m else ""
        rel = _resolve_in_ws(ws, base_dir, head, candidates)
        if rel in candidates:
            found.add(rel)
    return found


def _literal(pattern: Any) -> bool:
    return isinstance(pattern, str) and bool(pattern) and not _REGEX_META & set(pattern)


def observed(
    ws: str,
    tool: str,
    args: Dict[str, Any],
    result: str,
    candidates: Set[str],
    cwd: Optional[str] = None,
) -> Tuple[Set[str], List[str]]:
    """Paths a tool call read and literal patterns it searched for."""
    base_dir = os.path.realpath(cwd) if cwd and os.path.isdir(cwd) else os.path.realpath(ws)
    paths: Set[str] = set()
    patterns: List[str] = []
    if tool in _FILE_TOOLS:
        for key in ("path", "file_path", "filePath"):
            rel = _resolve_in_ws(ws, base_dir, args.get(key), candidates)
            if rel and not os.path.isdir(os.path.join(ws, rel)):
                paths.add(rel)
    elif tool in _GREP_TOOLS:
        if _literal(args.get("pattern")) and not args.get("-i"):
            patterns.append(args["pattern"])
        paths |= _paths_in_output(ws, result, candidates, cwd=base_dir)
    elif tool in _SHELL_TOOLS:
        command = _command(args)
        named = mentioned(ws, command, candidates, cwd=base_dir)
        paths |= named | _script_reads(ws, command, named, candidates)
        if _SEARCH_COMMAND.search(command):
            paths |= _paths_in_output(ws, result, candidates, cwd=base_dir)
    for text in _strings(args):  # apply_patch and similar patch tools
        paths |= {
            rel
            for rel in (
                _resolve_in_ws(ws, base_dir, m.strip(), candidates)
                for m in _PATCH_UPDATE.findall(text)
            )
            if rel
        }
    return paths, patterns


def record_reads(session: Session, tool: str, args: Dict[str, Any], result: str) -> Dict[str, Any]:
    ws = session.workspace
    candidates = set(session.env.repo.tree_map(session.snapshot))
    candidates.update(path for path, _ in session.writes())
    paths, patterns = observed(ws, tool, args, result, candidates)
    denied = []
    for path in sorted(paths):
        try:
            session.read(path)
        except FileNotFoundError:
            continue  # the gateway recorded the absence
        except ProtocolError as exc:
            denied.append(str(exc))
    for pattern in patterns:
        session.search(pattern)
    return {"reads": sorted(paths), "patterns": patterns, "denied": denied}


# --------------------------------------------------------------- write capture
def _changed(session: Session, ws: str) -> List[str]:
    diff = git(["diff", "--name-only", "-z", "--no-renames", session.snapshot, "--"], cwd=ws).stdout
    new = git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=ws).stdout
    names = {p for p in (diff + new).split("\0") if p}
    names.update(path for path, _ in session.writes())
    return sorted(names)


def _restore(target: str, content: str) -> None:
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def _sync_path(session: Session, ws: str, path: str, tree: Dict[str, str], notes: List[str]) -> str:
    repo, target = session.env.repo, os.path.join(ws, *path.split("/"))
    own = dict(session.writes()).get(path)
    if _path_problem(path, write=True):
        if path in tree:
            _restore(target, repo.get_blob(tree[path]))
            notes.append(f"[rtxn] {path} is protected and cannot be changed; it was restored.")
            return "restored (protected)"
        notes.append(f"[rtxn] {path} is protected; your copy will not be shared.")
        return "ignored (protected)"
    if not os.path.isfile(target):
        if path in tree:
            _restore(target, repo.get_blob(own or tree[path]))
            notes.append(f"[rtxn] Deleting files is not supported; {path} was restored.")
            return "restored (deleted)"
        session.discard(path)
        return "dropped"
    try:
        with open(target, encoding="utf-8") as handle:
            content = handle.read()
    except UnicodeDecodeError:
        notes.append(f"[rtxn] {path} is not UTF-8 text; it will not be shared.")
        return "ignored (binary)"
    if not session.capture(path, content):
        return "reverted" if own else "same"
    return "same" if dict(session.writes()).get(path) == own else "captured"


def sync_writes(session: Session, notes: List[str]) -> Dict[str, str]:
    """Adopt the worktree's edits as the transaction's tentative writes."""
    ws = session.workspace
    tree = session.env.repo.tree_map(session.snapshot)
    actions = {path: _sync_path(session, ws, path, tree, notes) for path in _changed(session, ws)}
    return {path: action for path, action in actions.items() if action != "same"}


# -------------------------------------------------------------------- barrier
def _mark(marks: str, name: str, agent: str) -> bool:
    os.makedirs(marks, exist_ok=True)
    path = os.path.join(marks, name)
    if os.path.exists(path):
        return False
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(f"{agent} {time.time():.3f}\n")
    return True


def _wait(marks: str, name: str, hold: float) -> Dict[str, Any]:
    path, start = os.path.join(marks, name), time.time()
    while not os.path.exists(path):
        if time.time() - start > hold:
            return {"until": name, "waited_s": round(time.time() - start, 3), "timeout": True}
        time.sleep(_POLL_S)
    return {"until": name, "waited_s": round(time.time() - start, 3)}


def _consumer_hold(
    opts: argparse.Namespace, session: Session, state: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    if opts.role != "consumer" or state.get("held") or not opts.barrier:
        return None
    if opts.watch not in dict(session.writes()):
        return None
    state["held"] = True
    _mark(opts.barrier, OBSERVED, opts.agent)
    return _wait(opts.barrier, PUBLISHED, opts.hold)


def _provider_hold(opts: argparse.Namespace, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if opts.role != "provider" or state.get("held") or not opts.barrier:
        return None
    state["held"] = True
    return _wait(opts.barrier, OBSERVED, opts.hold)


# ---------------------------------------------------------------------- hooks
def _clip(text: str) -> str:
    if len(text) <= CONTEXT_LIMIT:
        return text
    suffix = "\n[rtxn] (diff truncated)"
    return text[: CONTEXT_LIMIT - len(suffix)] + suffix


def _format_context(parts: list[str]) -> str:
    """Keep later filenames and note warnings visible when one diff is long."""
    text = "\n\n".join(parts)
    if len(text) <= CONTEXT_LIMIT:
        return text
    headers = [part.partition("\n")[0] for part in parts]
    bodies = [part.partition("\n")[2] for part in parts]
    return _clip("\n".join(headers) + "\n\n" + "\n\n".join(filter(None, bodies)))


def _notice(report: RefreshReport, intro: str) -> str:
    parts = [intro.format(snapshot=report.snapshot), _render_deltas(report.deltas)]
    if report.conflicts:
        parts.append(
            "Your edits conflict with these changes in "
            f"{', '.join(report.conflicts)}: resolve the conflict markers."
        )
    return _clip("\n\n".join(parts))


def _fresh(notes: List[str], state: Dict[str, Any]) -> List[str]:
    """Notes not shown to the agent before (each is delivered once)."""
    seen = state.setdefault("noted", [])
    new = [n for n in dict.fromkeys(notes) if n not in seen]
    seen.extend(new)
    return new


def _context(product: str, text: str, event_name: str = "PostToolUse") -> Dict[str, Any]:
    if product in ("claude", "codex"):
        return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}}
    if product == "cursor":
        return {"additional_context": text}
    return {"additionalContext": text}


def _stop_block_reply(product: str, reason: str) -> Dict[str, Any]:
    if product == "cursor":
        return {"followup_message": reason}
    return {"decision": "block", "reason": reason}


def _note_context(env: Environment, state: dict[str, Any], entry: dict[str, Any]) -> list[str]:
    flagged = stale_notes(env)
    entry["stale_notes"] = [note.path for note in flagged]
    versions = [
        (n.path, n.via, [(d.target, d.headline, d.diff) for d in n.deltas] if not n.via else [])
        for n in flagged
    ]
    key = hashlib.sha256(json.dumps(versions).encode()).hexdigest() if versions else None
    previous = state.get("note_warned")
    state["note_warned"] = key
    return [n.render() for n in flagged] if key != previous else []


def start(
    opts: argparse.Namespace,
    env: Environment,
    payload: Dict[str, Any],
    state: Dict[str, Any],
    entry: Dict[str, Any],
) -> Dict[str, Any]:
    if opts.mode != REACTIVE:
        return {}
    session = open_session(env, opts.mode, opts.agent)
    main = env.repo.resolve(MAIN_REF)
    context: list[str] = []
    if opts.event == "start":
        state.pop("note_warned", None)
        state.pop("activation", None)
    if session.txn is not None:
        stale = env.tracker.stale(env.store.conn, session.txn, main)
        if stale:
            with env.store.tx() as conn:
                # After a ref change, a pending publisher must not notify itself.
                active = conn.execute(
                    "UPDATE txn SET state='REPAIR' WHERE id=? AND state IN ('ACTIVE','REPAIR') "
                    "AND NOT EXISTS (SELECT 1 FROM publication WHERE txn=? AND state='VALIDATED')",
                    (session.txn, session.txn),
                ).rowcount
                if not active:
                    return {}
                env.tracker.notify(conn, session.txn, main, stale)
            entry["stale_inputs"] = [dep.describe() for dep in stale]
        versions = [session.txn, [[d.kind, d.target, d.new_value] for d in stale]]
        if stale and state.get("activation") != versions:
            context.append(
                "[rtxn] Inputs changed on main: "
                + ", ".join(entry["stale_inputs"])
                + ". Your private worktree still has the earlier snapshot. "
                "Review the diff on the next tool result before relying on prior work."
            )
        state["activation"] = versions
    if opts.product == "cursor" and opts.event == "prompt":
        state["prompt_notes"] = True
        return {"continue": True}
    context.extend(_note_context(env, state, entry))
    if not context:
        return {}
    return _context(opts.product, _format_context(context), CONTEXT_EVENTS[opts.event])


def post(
    opts: argparse.Namespace,
    env: Environment,
    payload: Dict[str, Any],
    state: Dict[str, Any],
    entry: Dict[str, Any],
) -> Dict[str, Any]:
    tool, args, result = parse_event(payload)
    entry.update(tool=tool, args=args, result_chars=len(result))
    session = open_session(env, opts.mode, opts.agent)
    if session.txn is None:
        return {}
    entry["txn"] = session.txn
    entry.update(record_reads(session, tool, args, result))
    notes: List[str] = []
    entry["writes"] = sync_writes(session, notes)
    entry["barrier"] = _consumer_hold(opts, session, state)
    context = _fresh(notes, state)
    if opts.product == "cursor" and payload.get("hook_event_name") == "afterFileEdit":
        return {}
    if opts.mode == REACTIVE and (state.pop("prompt_notes", False) or not state.get("note_warned")):
        context.extend(_note_context(env, state, entry))
    if session.pending():
        env.labels.sync(env.repo)  # name the versions published while this hook ran
        report = session.refresh()
        entry["refresh"] = report.render()
        context.append(_notice(report, _POST_INTRO))
    return _context(opts.product, _format_context(context)) if context else {}


def _reason(
    opts: argparse.Namespace,
    session: Session,
    outcome: CommitOutcome,
    ws: str,
    entry: Dict[str, Any],
) -> str:
    if outcome.status == "STALE":
        report = session.refresh()
        entry["refresh"] = report.render()
        return _notice(report, _STALE_INTRO)
    if outcome.status == "ABORTED":
        entry["restart"] = session.begin(opts.task, workspace=ws)
    return _REASONS.get(outcome.status, _BUSY).format(detail=outcome.detail)


def stop(
    opts: argparse.Namespace,
    env: Environment,
    payload: Dict[str, Any],
    state: Dict[str, Any],
    entry: Dict[str, Any],
) -> Dict[str, Any]:
    entry["recovered"] = Coordinator(env, opts.mode).recover()
    session = open_session(env, opts.mode, opts.agent)
    if opts.role == "consumer" and opts.barrier:
        _mark(opts.barrier, OBSERVED, opts.agent)  # a finished consumer releases the provider
    if session.txn is None:
        return {}
    ws = session.workspace
    notes: List[str] = []
    entry["txn"] = session.txn
    entry["writes"] = sync_writes(session, notes)
    entry["barrier"] = _provider_hold(opts, state)
    outcome = session.commit()
    entry["outcome"] = outcome.render()
    if outcome.status == "PUBLISHED":
        if opts.role == "provider" and opts.barrier:
            _mark(opts.barrier, PUBLISHED, opts.agent)
        return {}
    reason = _reason(opts, session, outcome, ws, entry)
    state["blocks"] = state.get("blocks", 0) + 1
    if state["blocks"] > opts.max_blocks:
        entry["gave_up"] = True
        return {}
    return _stop_block_reply(opts.product, "\n\n".join(_fresh(notes, state) + [reason]))


# ----------------------------------------------------------------------- main
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("event", choices=("start", "prompt", "post", "stop"))
    parser.add_argument("--root", required=True, help="environment created by bootstrap()")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--task", required=True, help="task id; selects acceptance tests")
    parser.add_argument("--acceptance", required=True, help="hidden acceptance tests")
    parser.add_argument("--mode", choices=MODES, default=REACTIVE)
    parser.add_argument("--strategy", choices=(DELTA, FULL), default=DELTA)
    parser.add_argument("--product", choices=PRODUCTS, default="copilot")
    parser.add_argument("--role", choices=ROLES, default="none")
    parser.add_argument("--watch", default="", help="file whose first write holds the consumer")
    parser.add_argument("--barrier", default="", help="directory of barrier marks")
    parser.add_argument("--hold", type=float, default=600.0, help="longest barrier wait (s)")
    parser.add_argument(
        "--max-blocks",
        type=int,
        default=6,
        help="stop blocks before the hook lets the agent finish anyway",
    )
    return parser


def _load(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return {}


def _save(path: str, state: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(tmp, path)


def handle(
    opts: argparse.Namespace, payload: Dict[str, Any], entry: Dict[str, Any]
) -> Dict[str, Any]:
    env = open_environment(opts.root, opts.acceptance, opts.strategy)
    try:
        if isinstance(getattr(env.store, "conn", None), sqlite3.Connection):
            env.store.conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        state_path = os.path.join(opts.root, "hooks", f"{opts.agent}.state.json")
        state = _load(state_path)
        handler = {"start": start, "prompt": start, "post": post, "stop": stop}[opts.event]
        reply = handler(opts, env, payload, state, entry)
        _save(state_path, state)
        return reply
    finally:
        env.store.close()


def read_stdin_utf8() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return str(buf.read().decode("utf-8", errors="replace"))
    return sys.stdin.read()


def main(argv: Optional[List[str]] = None) -> int:
    opts = _parser().parse_args(argv)
    hooks_dir = os.path.join(opts.root, "hooks")
    os.makedirs(hooks_dir, exist_ok=True)
    entry: Dict[str, Any] = {"t0": round(time.time(), 3), "event": opts.event}
    reply: Dict[str, Any] = {}
    try:
        raw = read_stdin_utf8()
        payload = json.loads(raw) if raw.strip() else {}
        entry["payload_keys"] = sorted(payload)
        with file_lock(os.path.join(hooks_dir, f"{opts.agent}.lock")):
            reply = handle(opts, payload, entry)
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
    sys.exit(main())
