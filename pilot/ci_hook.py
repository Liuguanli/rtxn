"""Per-branch CI for the baseline of ``pilot.cooper``, run as the agent's stop hook.

    python3 -B -m pilot.ci_hook --repo REPO --worktree WS --agent A --task T \
        --acceptance DIR --state DIR [--max-blocks 6]

When the agent wants to finish, the hook commits its worktree on the agent's branch
and runs the task's checks on that commit with the validator rtxn's gate uses. As a
pull request's CI does, it sees only the agent's own branch, never the other
agent's. If a check fails, it blocks the stop and names the failures, with the
wording of rtxn's rejections; after ``--max-blocks`` blocks it lets the agent
finish. A hook failure is logged and fails open.

With ``--snapshot`` (STORM's shared workspace, where both agents work in one
directory and share its hook file), it checks a snapshot of the workspace instead,
without moving any branch, and the agent and task default to the agent's
environment (``RTXN_AGENT``, ``RTXN_TASK``). With ``--regress``, checks run one at a
time and also run the tests of every task whose check passed before, as a merge
queue runs those of every task already merged and rtxn's gate those of every task
already published; a task whose check passes joins them.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import traceback
from typing import Any, Dict, List, Optional

from rtxn.env import file_lock
from rtxn.gitstore import Repo, git
from rtxn.validator import Validator

REJECTED = ("[ci] Your changes did not pass the checks ({detail}). Fix your files "
            "(the tests cannot be changed), then finish.")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="the repository the worktree belongs to")
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--agent", default=os.environ.get("RTXN_AGENT"))
    parser.add_argument("--task", default=os.environ.get("RTXN_TASK"))
    parser.add_argument("--snapshot", action="store_true",
                        help="check a snapshot of a shared workspace; move no branch")
    parser.add_argument("--regress", action="store_true",
                        help="also run the tests of the tasks whose checks passed before")
    parser.add_argument("--acceptance", required=True)
    parser.add_argument("--state", required=True, help="directory for the hook's logs")
    parser.add_argument("--max-blocks", type=int, default=6)
    return parser


def snapshot(ws: str) -> str:
    """A commit of the working tree on top of HEAD, through a private index; no ref moves."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        git(["read-tree", "HEAD"], cwd=ws, extra_env=env)
        git(["add", "-A"], cwd=ws, extra_env=env)
        tree = git(["write-tree"], cwd=ws, extra_env=env).stdout.strip()
    return git(["commit-tree", tree, "-p", "HEAD", "-m", "snapshot"], cwd=ws).stdout.strip()


def check(opts: argparse.Namespace, entry: Dict[str, Any]) -> Dict[str, Any]:
    if not opts.regress:
        return _check(opts, entry)
    with file_lock(os.path.join(opts.state, "ci.lock")):
        return _check(opts, entry)


def _check(opts: argparse.Namespace, entry: Dict[str, Any]) -> Dict[str, Any]:
    """Commit the worktree, validate the commit, and block the stop on failure."""
    ws = opts.worktree
    entry.update(agent=opts.agent, task=opts.task)
    if opts.snapshot:
        head = snapshot(ws)
    else:
        git(["add", "-A"], cwd=ws)
        if git(["diff", "--cached", "--quiet"], cwd=ws, check=False).returncode != 0:
            git(["commit", "-q", "-m", f"agent {opts.agent}: {opts.task}"], cwd=ws)
        head = git(["rev-parse", "HEAD"], cwd=ws).stdout.strip()
    finished_path = os.path.join(opts.state, "finished.json")
    finished: List[str] = []
    if opts.regress and os.path.exists(finished_path):
        with open(finished_path, encoding="utf-8") as handle:
            finished = json.load(handle)
    tasks = [opts.task] + [t for t in finished if t != opts.task]
    validator = Validator(opts.acceptance, os.path.join(opts.state, "validator"))
    report = validator.validate(Repo(os.path.join(opts.repo, ".git")), head, tasks)
    entry.update(commit=head, outcome="PASSED" if report.passed else "REJECTED",
                 tests=report.render())
    if opts.regress:
        entry["tasks"] = tasks
    if report.passed:
        if opts.regress and opts.task not in finished:
            with open(finished_path + ".tmp", "w", encoding="utf-8") as handle:
                json.dump(finished + [opts.task], handle)
            os.replace(finished_path + ".tmp", finished_path)
        return {}
    path = os.path.join(opts.state, f"{opts.agent}.state.json")
    state: Dict[str, Any] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    state["blocks"] = state.get("blocks", 0) + 1
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    if state["blocks"] > opts.max_blocks:
        entry["gave_up"] = True
        return {}
    return {"decision": "block", "reason": REJECTED.format(detail=report.render())}


def main(argv: Optional[List[str]] = None) -> int:
    parser = _parser()
    opts = parser.parse_args(argv)
    if not opts.agent or not opts.task:
        parser.error("--agent and --task (or RTXN_AGENT and RTXN_TASK) are required")
    os.makedirs(opts.state, exist_ok=True)
    entry: Dict[str, Any] = {"t0": round(time.time(), 3), "event": "stop"}
    reply: Dict[str, Any] = {}
    try:
        sys.stdin.read()
        reply = check(opts, entry)
    except Exception:  # fail open, like rtxn's hooks
        entry["error"] = traceback.format_exc()
        reply = {}
    entry.update(t1=round(time.time(), 3), reply=reply)
    with open(os.path.join(opts.state, f"{opts.agent}.events.jsonl"), "a",
              encoding="utf-8") as log:
        log.write(json.dumps(entry, ensure_ascii=False) + "\n")
    sys.stdout.write(json.dumps(reply))
    return 0


if __name__ == "__main__":
    sys.exit(main())
