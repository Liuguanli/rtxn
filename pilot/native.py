"""Run the Figure-1 scenario with an unmodified agent product; rtxn attaches by hooks.

    python3 -B -m pilot.native                      # 4 cells x 3 reps (resumable)
    python3 -B -m pilot.native --only reactive-r1 --force
    python3 -B -m pilot.native --dry-run

Both agents are stock GitHub Copilot CLI sessions (``pilot.native_tasks``). Each keeps
the product's own shell, file, and search tools; neither prompt mentions rtxn, Git,
or the other agent. Run ``<cell>-r<rep>`` is one of:

* ``baseline``: no rtxn. Each agent works on its own branch of a plain Git
  repository; afterwards both branches are merged into main, as when two agents'
  pull requests are merged.
* ``reactive``, ``ctr``, ``occ``: a fresh rtxn environment in that mode. Each agent
  works in its own worktree, whose ``.github/hooks/rtxn.json`` runs ``rtxn.hooks``
  after every tool call and when the agent stops. The hooks' barrier holds B right
  after it first writes ``analysis.md`` until A has published, so every run
  contains the conflict of Figure 1.

The final main is re-validated with the hidden tests in ``pilot/native_acceptance/``
and the evidence is copied to ``logs/native/<run>/``;
``python3 -B -m pilot.native_summary`` derives the tables from it.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.hooks import OBSERVED, PUBLISHED
from rtxn.validator import Validator

from .native_tasks import ACCEPTANCE, AGENTS, ROOT, SEED, WATCHED, Agent
from .run import TABLES, _copy, _dump, _session_events, cli_version, redact, stop

logger = logging.getLogger("pilot.native")

MODEL = "claude-haiku-4.5"
LOGS = os.path.join(ROOT, "logs", "native")
WORK = os.path.join(os.path.realpath("/tmp"), "rtxn-native")  # the CLI reports real paths
REPS = 3
BASELINE = "baseline"
CELLS = (BASELINE, REACTIVE, CTR, OCC)
TASKS = tuple(agent.task for agent in AGENTS)
# The product's own tools (shell, file viewer and editor, search); no MCP server.
TOOLS = ("bash", "read_bash", "stop_bash", "list_bash", "view", "create", "edit",
         "grep", "glob")
# Product and runtime files: neither the agents' work nor shared.
EXCLUDES = (".github/hooks/", "__pycache__/", "*.pyc", ".pytest_cache/")
HOOK_FILE = os.path.join(".github", "hooks", "rtxn.json")
HOOK_SLACK_S = 180  # a hook may hold for --hold seconds, then commit and validate


@dataclass(frozen=True)
class Run:
    name: str
    cell: str
    rep: int


def plan() -> List[Run]:
    return [Run(f"{cell}-r{rep}", cell, rep) for rep in range(1, REPS + 1) for cell in CELLS]


def _exclude(git_common_dir: str) -> None:
    info = os.path.join(git_common_dir, "info")
    os.makedirs(info, exist_ok=True)
    with open(os.path.join(info, "exclude"), "a", encoding="utf-8") as handle:
        handle.write("".join(f"{pattern}\n" for pattern in EXCLUDES))


def begin_task(session: Session, task: str, standalone: bool) -> None:
    """A sandboxed client needs its own Git index, including on refresh."""
    if not standalone:
        session.begin(task)
        return
    cwd = os.path.join(session.env.ws_root, session.agent)
    git(["clone", "-q", "--shared", session.env.repo.git_dir, cwd])
    _exclude(os.path.join(cwd, ".git"))
    session.begin(task, workspace=cwd)


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


# ------------------------------------------------------------------ rtxn cells
def hook_config(mode: str, agent: Agent, root: str, barrier: str,
                hold: float) -> Dict[str, Any]:
    """The product's hook file: ``rtxn.hooks`` after each tool call and at stop."""
    def command(event: str) -> Dict[str, Any]:
        argv = ["-B", "-m", "rtxn.hooks", event, "--root", root, "--agent", agent.name,
                "--task", agent.task, "--acceptance", ACCEPTANCE, "--mode", mode,
                "--product", "copilot", "--role", agent.role, "--barrier", barrier,
                "--hold", str(hold)]
        if agent.role == "consumer":
            argv += ["--watch", WATCHED]
        return {"type": "command", "exec": sys.executable, "args": argv, "cwd": ROOT,
                "timeoutSec": int(hold) + HOOK_SLACK_S}
    return {"version": 1, "hooks": {"postToolUse": [command("post")],
                                    "agentStop": [command("stop")]}}


def prepare_rtxn(run: Run, work: str, hold: float) -> Dict[str, str]:
    """Bootstrap S0, open each agent's transaction, and install its hooks."""
    root = os.path.join(work, "env")
    os.makedirs(root)
    env = bootstrap(root, SEED, ACCEPTANCE)
    cwds: Dict[str, str] = {}
    try:
        _exclude(os.path.join(env.staging, ".git"))
        for agent in AGENTS:
            session = Session(env, Coordinator(env, run.cell), agent.name)
            session.begin(agent.task)
            config = hook_config(run.cell, agent, root, os.path.join(work, "barrier"), hold)
            _write(os.path.join(session.workspace, HOOK_FILE), json.dumps(config, indent=1))
            cwds[agent.name] = session.workspace
    finally:
        env.store.close()
    return cwds


def finish_rtxn(work: str) -> Dict[str, Any]:
    root = os.path.join(work, "env")
    env = open_environment(root, ACCEPTANCE)
    try:
        env.labels.sync(env.repo)
        main = env.repo.resolve(MAIN_REF)
        report = env.validator.validate(env.repo, main, TASKS)
        files = {path: env.repo.get_blob(oid)
                 for path, oid in sorted(env.repo.tree_map(main).items())}
        tables = {t: [dict(r) for r in env.store.conn.execute(f"SELECT * FROM {t}")]
                  for t in TABLES}
        history = env.repo.run(["log", "--first-parent", "--format=%H %s", "-p",
                                MAIN_REF]).stdout
        name = env.labels.name(main)
    finally:
        env.store.close()
    return {"final": {"main": name, "oid": main, "tasks": list(TASKS),
                      "passed": report.passed, "tests": report.render()},
            "files": files, "tables": tables, "history": history}


# ---------------------------------------------------------------- baseline cell
def prepare_baseline(work: str) -> Dict[str, str]:
    """A plain repository at S0 and one branch and worktree per agent."""
    repo = os.path.join(work, "repo")
    git(["init", "-q", "-b", "main", repo])
    for path, content in SEED.items():
        _write(os.path.join(repo, *path.split("/")), content)
    git(["add", "-A"], cwd=repo)
    git(["commit", "-q", "-m", "S0: seed"], cwd=repo)
    _exclude(os.path.join(repo, ".git"))
    cwds: Dict[str, str] = {}
    for agent in AGENTS:
        cwd = os.path.join(work, agent.name)
        git(["worktree", "add", "-q", "-b", f"agent-{agent.name}", cwd, "main"], cwd=repo)
        cwds[agent.name] = cwd
    return cwds


def finish_baseline(work: str) -> Dict[str, Any]:
    """Commit each agent's worktree on its branch, merge both branches, validate main."""
    repo = os.path.join(work, "repo")
    branches: Dict[str, Any] = {}
    for agent in AGENTS:
        cwd = os.path.join(work, agent.name)
        git(["add", "-A"], cwd=cwd)
        staged = git(["diff", "--cached", "--quiet"], cwd=cwd, check=False).returncode != 0
        if staged:
            git(["commit", "-q", "-m", f"agent {agent.name}: {agent.task}"], cwd=cwd)
        branch = f"agent-{agent.name}"
        changed = git(["diff", "--name-only", "main", branch], cwd=repo).stdout.split()
        branches[agent.name] = {"branch": branch, "committed_by_runner": staged,
                                "files": changed}
    merges: List[Dict[str, Any]] = []
    for agent in AGENTS:
        branch = branches[agent.name]["branch"]
        proc = git(["merge", "--no-ff", "-q", "-m", f"merge {branch}", branch],
                   cwd=repo, check=False)
        merge: Dict[str, Any] = {"branch": branch, "clean": proc.returncode == 0}
        if proc.returncode != 0:
            merge["conflicts"] = git(["diff", "--name-only", "--diff-filter=U"],
                                     cwd=repo).stdout.split()
            git(["merge", "--abort"], cwd=repo, check=False)
        merges.append(merge)
    store = Repo(os.path.join(repo, ".git"))
    main = store.resolve(MAIN_REF)
    report = Validator(ACCEPTANCE, os.path.join(work, "validator")).validate(store, main, TASKS)
    files = {path: store.get_blob(oid) for path, oid in sorted(store.tree_map(main).items())}
    history = store.run(["log", "--first-parent", "--format=%H %s", "-p", MAIN_REF]).stdout
    return {"final": {"main": "main", "oid": main, "tasks": list(TASKS),
                      "passed": report.passed, "tests": report.render(),
                      "branches": branches, "merges": merges},
            "files": files, "tables": None, "history": history}


# ----------------------------------------------------------------- sessions
def copilot_argv(agent: Agent, work: str, args: argparse.Namespace) -> List[str]:
    """A stock session: the product's own tools, no MCP server or custom instructions."""
    def out(suffix: str) -> str:
        return os.path.join(work, f"{agent.name}-{suffix}")
    return ["copilot", "-p", agent.prompt, "--model", args.model,
            "--available-tools", *TOOLS, "--allow-all-tools", "--disable-builtin-mcps",
            "--no-custom-instructions", "--no-ask-user", "--no-auto-update",
            "--trust-folder", "--output-format", "json",
            "--usage-output-file", out("usage.json"), "--share", out("session.md"),
            "--max-ai-credits", f"{args.max_credits:g}", "--sync-session=off",
            "--log-dir", out("cli-logs")]


def execute(run: Run, args: argparse.Namespace) -> Dict[str, Any]:
    """Prepare the cell, run both agents to completion (or the time limit), finish it."""
    work = os.path.join(args.work, run.name)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    rtxn = run.cell != BASELINE
    cwds = prepare_rtxn(run, work, args.hold) if rtxn else prepare_baseline(work)
    meta: Dict[str, Any] = {
        "run": run.name, "cell": run.cell, "rep": run.rep, "model": args.model,
        "cli": cli_version(), "tools": list(TOOLS), "max_ai_credits": args.max_credits,
        "timeout_s": args.timeout, "hold_s": args.hold if rtxn else None, "agents": {}}
    procs: Dict[str, subprocess.Popen] = {}
    handles = []
    started = time.time()
    for agent in AGENTS:
        out = open(os.path.join(work, f"{agent.name}-events.jsonl"), "wb")
        err = open(os.path.join(work, f"{agent.name}-stderr.txt"), "wb")
        handles += [out, err]
        procs[agent.name] = subprocess.Popen(
            copilot_argv(agent, work, args), cwd=cwds[agent.name], stdin=subprocess.DEVNULL,
            stdout=out, stderr=err, start_new_session=True)
        meta["agents"][agent.name] = {"task": agent.task, "role": agent.role,
                                      "cwd": cwds[agent.name],
                                      "start": round(time.time(), 3), "timed_out": False}
    ended: Dict[str, float] = {}
    while len(ended) < len(procs):
        for name, proc in procs.items():
            if name not in ended and proc.poll() is not None:
                ended[name] = time.time()
        if len(ended) < len(procs) and time.time() > started + args.timeout:
            for name, proc in procs.items():
                if name not in ended:
                    meta["agents"][name]["timed_out"] = True
                    stop(proc)
                    ended[name] = time.time()
        time.sleep(0.5)
    for handle in handles:
        handle.close()
    for name, proc in procs.items():
        meta["agents"][name].update(end=round(ended[name], 3), exit=proc.wait())
    meta["wall_s"] = round(max(ended.values()) - started, 3)
    meta.update(finish_rtxn(work) if rtxn else finish_baseline(work))
    return meta


def collect(run: Run, meta: Dict[str, Any], args: argparse.Namespace) -> str:
    work, dest = os.path.join(args.work, run.name), os.path.join(LOGS, run.name)
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    for agent in AGENTS:
        name = agent.name
        _session_events(os.path.join(work, f"{name}-events.jsonl"),
                        os.path.join(dest, f"{name}-events.jsonl"))
        for suffix in ("usage.json", "session.md", "stderr.txt"):
            _copy(os.path.join(work, f"{name}-{suffix}"), os.path.join(dest, f"{name}-{suffix}"))
        _copy(os.path.join(meta["agents"][name]["cwd"], HOOK_FILE),
              os.path.join(dest, f"{name}-hooks.json"))
        hooks = os.path.join(work, "env", "hooks")
        for suffix in ("events.jsonl", "state.json", "log"):
            _copy(os.path.join(hooks, f"{name}.{suffix}"),
                  os.path.join(dest, f"{name}-hook.{suffix}"))
    marks: Dict[str, Any] = {}
    for mark in (OBSERVED, PUBLISHED):
        path = os.path.join(work, "barrier", mark)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                who, when = handle.read().split()
            marks[mark] = {"agent": who, "t": float(when)}
    meta["barrier"] = marks
    files, tables, history = meta.pop("files"), meta.pop("tables"), meta.pop("history")
    _dump(os.path.join(dest, "final.json"), {**meta["final"], "files": files})
    if tables is not None:
        _dump(os.path.join(dest, "metadata.json"), tables)
    with open(os.path.join(dest, "history.txt"), "w", encoding="utf-8") as handle:
        handle.write(redact(history))
    _dump(os.path.join(dest, "run.json"), meta)
    return dest


def spent_credits(logs: str = LOGS) -> float:
    total = 0.0
    for run in sorted(os.listdir(logs)) if os.path.isdir(logs) else []:
        for agent in AGENTS:
            path = os.path.join(logs, run, f"{agent.name}-usage.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    total += json.load(handle).get("totalNanoAiu", 0) / 1e9
    return total


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", default="", help="comma-separated run names")
    parser.add_argument("--force", action="store_true", help="re-run recorded runs")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-credits", type=float, default=30.0,
                        help="AI-credit limit of each agent session (the CLI's minimum is 30)")
    parser.add_argument("--budget", type=float, default=150.0,
                        help="stop starting runs once the recorded runs spent this many credits")
    parser.add_argument("--timeout", type=float, default=900.0, help="wall-clock limit per run")
    parser.add_argument("--hold", type=float, default=600.0, help="longest barrier wait (s)")
    parser.add_argument("--work", default=WORK)
    parser.add_argument("--dry-run", action="store_true", help="list the runs and exit")
    args = parser.parse_args(argv)
    args.work = os.path.realpath(args.work)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
    runs = plan()
    if args.only:
        wanted = set(args.only.split(","))
        runs = [r for r in runs if r.name in wanted]
        missing = wanted - {r.name for r in runs}
        if missing:
            parser.error(f"unknown runs: {sorted(missing)}")
    for run in runs:
        recorded = os.path.exists(os.path.join(LOGS, run.name, "run.json"))
        if args.dry_run:
            logger.info("%s%s", run.name, " (recorded)" if recorded else "")
            continue
        if recorded and not args.force:
            logger.info("%s: recorded, skipped", run.name)
            continue
        spent = spent_credits()
        if spent >= args.budget:
            logger.info("budget reached (%.1f >= %.1f credits); stopping", spent, args.budget)
            return 3
        logger.info("%s: starting (%.1f credits spent so far)", run.name, spent)
        meta = execute(run, args)
        dest = collect(run, meta, args)
        logger.info("%s: %s, %s, %.0f s -> %s", run.name,
                    "PASS" if meta["final"]["passed"] else "FAIL", meta["final"]["tests"],
                    meta["wall_s"], os.path.relpath(dest, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
