"""A merge queue for ``pilot.cooper``, run as the agent's stop hook.

    python3 -B -m pilot.mq_hook --repo REPO --worktree WS --agent A --task T \
        --acceptance DIR --state DIR [--max-blocks 6]

When the agent wants to finish, the hook commits its worktree on the agent's branch and,
holding the queue's lock, brings the branch up to date with main (``git merge main``, as a
pull request's "update branch" does). If that merge is clean, it runs the hidden tests of
the agent's task and of every task already merged on the result, with the validator
rtxn's gate uses, and if they pass, it moves main to the result, a fast-forward. Otherwise
main stays as it is, the agent's worktree keeps the merge (with Git's conflict markers if
the merge conflicted), and the stop is blocked with the reason, as a merge queue reports a
failed check and the author fixes the pull request. After ``--max-blocks`` blocks the agent
may finish unmerged. A hook failure is logged and fails open.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from typing import Any, Dict, List, Optional

from rtxn.env import file_lock
from rtxn.gitstore import Repo, git
from rtxn.validator import Validator

MAIN = "refs/heads/main"
CONFLICT = ("[merge queue] Your changes were not merged: they conflict with changes already "
            "merged into main, in {files}. Your working directory now includes those changes, "
            "with conflict markers where they clash. Resolve them, then finish.")
REJECTED = ("[merge queue] Your changes were not merged: the checks failed on main with your "
            "changes ({detail}). Your working directory now includes the changes already "
            "merged into main. Fix your files (the tests cannot be changed), then finish.")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="the repository the worktree belongs to")
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--standalone", action="store_true",
                        help="private local clone sharing the main repository's objects")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--acceptance", required=True)
    parser.add_argument("--state", required=True, help="directory for the queue's state and logs")
    parser.add_argument("--max-blocks", type=int, default=6)
    return parser


def _load(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _save(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.replace(tmp, path)


def _commit(ws: str, message: str) -> None:
    """Commit the worktree, concluding a merge the agent has resolved."""
    git(["add", "-A"], cwd=ws)
    merging = git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=ws, check=False)
    staged = git(["diff", "--cached", "--quiet"], cwd=ws, check=False).returncode != 0
    if staged or merging.returncode == 0:
        git(["commit", "-q", "--no-edit", "-m", message], cwd=ws)


def process(opts: argparse.Namespace, entry: Dict[str, Any]) -> Optional[str]:
    """Run the agent's branch through the queue; the reason to block, or None if merged."""
    ws = opts.worktree
    landed_path = os.path.join(opts.state, "landed.json")
    with file_lock(os.path.join(opts.state, "queue.lock")):
        _commit(ws, f"agent {opts.agent}: {opts.task}")
        main = git(["rev-parse", "main"], cwd=opts.repo).stdout.strip()
        merge = git(["merge", "--no-edit", "-q", main if opts.standalone else "main"],
                    cwd=ws, check=False)
        if merge.returncode != 0:
            files = git(["diff", "--name-only", "--diff-filter=U"], cwd=ws).stdout.split()
            if not files:  # e.g. an unfinished merge the agent left behind
                raise RuntimeError(f"git merge main failed: {merge.stderr.strip()}")
            entry.update(outcome="CONFLICT", files=files, main=main)
            return CONFLICT.format(files=", ".join(files))
        candidate = git(["rev-parse", "HEAD"], cwd=ws).stdout.strip()
        if opts.standalone:
            git(["fetch", "-q", "--no-tags", ws, "HEAD"], cwd=opts.repo)
        landed: List[str] = _load(landed_path, [])
        tasks = [opts.task] + [t for t in landed if t != opts.task]
        validator = Validator(opts.acceptance, os.path.join(opts.state, "validator"))
        report = validator.validate(Repo(os.path.join(opts.repo, ".git")), candidate, tasks)
        entry.update(main=main, candidate=candidate, tasks=tasks, tests=report.render())
        if not report.passed:
            entry["outcome"] = "REJECTED"
            return REJECTED.format(detail=report.render())
        git(["update-ref", MAIN, candidate, main], cwd=opts.repo)  # a fast-forward
        _save(landed_path, landed + [opts.task])
        entry["outcome"] = "MERGED"
        return None


def check(opts: argparse.Namespace, entry: Dict[str, Any]) -> Dict[str, Any]:
    reason = process(opts, entry)
    if reason is None:
        return {}
    path = os.path.join(opts.state, f"{opts.agent}.state.json")
    state = _load(path, {})
    state["blocks"] = state.get("blocks", 0) + 1
    _save(path, state)
    if state["blocks"] > opts.max_blocks:
        entry["gave_up"] = True
        return {}
    return {"decision": "block", "reason": reason}


def main(argv: Optional[List[str]] = None) -> int:
    opts = _parser().parse_args(argv)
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
