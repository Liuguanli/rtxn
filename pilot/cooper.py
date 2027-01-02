"""Run a real CooperBench pair with an unmodified agent product; rtxn attaches by hooks.

    python3 -B -m pilot.cooper --model gpt-6.2-sol --only reactive-r1
    python3 -B -m pilot.cooper --model claude-opus-5.5   # 6 cells x 3 reps (resumable)
    python3 -B -m pilot.cooper --dry-run

Both agents are stock GitHub Copilot CLI sessions with the product's own tools
(``pilot.cooper_tasks``): A implements feature 1 and B feature 2 of CooperBench's
``pallets_click_task`` 2800 in the Click repository, at the same time and without a
barrier, so the interleaving is the agents' own. Run ``<cell>-r<rep>`` is one of:

* ``baseline``: no rtxn. Each agent works on its own branch of a plain Git
  repository with per-branch CI: its stop hook (``pilot.ci_hook``) runs its task's
  hidden tests on its own branch and keeps it working until they pass. Afterwards
  both branches are merged into main, as when two pull requests whose checks passed
  are merged.
* ``mq``: a merge queue instead of the final merge. When an agent stops, its stop hook
  (``pilot.mq_hook``) merges main into its branch and runs the hidden tests of its
  task and of every task already merged on the result; if they pass, main
  fast-forwards to it, and otherwise (or on a merge conflict) the agent keeps working.
* ``storm``: STORM's coordination (``pilot.storm_live``). Both agents work in one
  shared workspace and edit it through STORM's file editor, whose Manager versions
  every file and rejects a write if a file the agent viewed through the editor has
  changed since it viewed it. A stop hook runs CI on
  the shared workspace: the hidden tests of the agent's task and of every task whose
  check passed before, as the merge queue does; main is the workspace when both
  agents have ended.
* ``reactive``, ``ctr``, ``occ``: a fresh rtxn environment in that mode, attached by
  ``rtxn.hooks`` after every tool call and at stop, as in ``pilot.native`` but with no
  barrier. rtxn's gate runs the same hidden tests on the candidate main, for the
  agent's task and every task already published.

Every model in ``MODELS`` gets the same prompts, hooks, hidden tests, and failure
messages; only the product's own tools (GPT models get ``apply_patch`` and ``rg``), the
context tier, and the credit limit per session differ. In ``storm``, STORM's editor (an
MCP tool) replaces the product's file viewer and editors. The final main is re-validated
per task with the hidden tests, and the evidence is copied to
``logs/cooper/<model>/<run>/``.
"""
from __future__ import annotations

import argparse
import atexit
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.validator import Validator

from . import cooper_tasks as tasks
from .native import HOOK_FILE, TOOLS, _exclude, _write, begin_task
from .run import TABLES, _copy, _dump, _session_events, cli_version, redact, stop

logger = logging.getLogger("pilot.cooper")

LOGS = os.path.join(tasks.ROOT, "logs", "cooper")  # one directory per model
WORK = os.path.join(os.path.realpath("/tmp"), "rtxn-cooper")  # the CLI reports real paths
REPS = 3
BASELINE, MQ, STORM = "baseline", "mq", "storm"
CELLS = (BASELINE, MQ, STORM, REACTIVE, CTR, OCC)
RTXN_CELLS = (REACTIVE, CTR, OCC)
CI_FILE = os.path.join(".github", "hooks", "ci.json")
MQ_FILE = os.path.join(".github", "hooks", "mq.json")
# STORM's Manager needs Python 3.10 or later, as the replay's (Makefile REPLAY_PY).
STORM_PY = os.environ.get("STORM_PY", "uv run --no-project --python 3.12 python").split()
STORM_TOOL = "storm-file_editor"  # the CLI names MCP tools <server>-<tool>
NATIVE_FILE_TOOLS = ("view", "create", "edit", "apply_patch")  # replaced by STORM's editor
_DAEMONS: Dict[str, subprocess.Popen] = {}


@atexit.register
def _stop_daemons() -> None:
    """A Manager still running when the launcher exits (a run failed before finishing)."""
    for daemon in _DAEMONS.values():
        stop(daemon)
TASKS = tasks.TASKS
AGENT_NAMES = tuple(name for name, _, _ in tasks.FEATURES)
# A stop hook may validate every task (up to its timeout each), twice if main moves.
HOOK_TIMEOUT_S = 2 * len(TASKS) * tasks.TEST_TIMEOUT_S + 120


@dataclass(frozen=True)
class Model:
    name: str
    tools: Tuple[str, ...]  # the product's own shell, file, and search tools
    context: Optional[str]  # --context tier; None: the model has a single tier
    max_credits: float      # per session: a guard against runaway sessions, not a budget
    timeout_s: float = 1800.0  # per run: a guard, not a target


# Limits: about twice the costliest session we expect (a repairing agent), from the
# Haiku runs (up to 55 credits) scaled by each model's price per token.
MODELS = {m.name: m for m in (
    Model("claude-haiku-4.5", TOOLS, None, 120.0),
    # Gemini reasons for minutes per request: a run took over 30 minutes and its
    # repairing session spent 169 credits in 30 minutes.
    Model("gemini-4-carbon", TOOLS, "default", 450.0, 7200.0),
    Model("claude-opus-5.5", TOOLS, None, 500.0),
    # The CLI gives GPT models apply_patch and rg instead of edit, create, and grep.
    Model("gpt-6.2-sol", TOOLS + ("apply_patch", "rg"), "default", 300.0),
)}
MODEL = "claude-haiku-4.5"
CAP_OVERSHOOT = 1.1  # the CLI's credit limit is soft: sessions ended up to 4% above it
# The most one in-flight run per model can still spend (both sessions at their limit).
RESERVE = sum(2 * m.max_credits * CAP_OVERSHOOT for m in MODELS.values())


@dataclass(frozen=True)
class Run:
    name: str
    cell: str
    rep: int


def plan() -> List[Run]:
    return [Run(f"{cell}-r{rep}", cell, rep) for rep in range(1, REPS + 1) for cell in CELLS]


def _hook(module_argv: List[str]) -> Dict[str, Any]:
    return {"type": "command", "exec": sys.executable, "args": ["-B", "-m", *module_argv],
            "cwd": tasks.ROOT, "timeoutSec": HOOK_TIMEOUT_S}


def _final(repo: Repo, validator: Validator, main: str, s0: str) -> Dict[str, Any]:
    """The hidden tests of each task on ``main``, and the files changed since S0."""
    reports = {task: validator.validate(repo, main, [task]) for task in TASKS}
    files = {path: repo.get_blob(new) for path, (_, new) in sorted(repo.changed(s0, main).items())}
    return {"oid": main, "tasks": list(TASKS), "passed": all(r.passed for r in reports.values()),
            "tests": {task: r.render() for task, r in reports.items()}, "files": files}


def _root_commit(repo: Repo, rev: str) -> str:
    return repo.run(["rev-list", "--max-parents=0", rev]).stdout.split()[0]


# ------------------------------------------------------------------ rtxn cells
def rtxn_hooks(mode: str, agent: tasks.Agent, root: str) -> Dict[str, Any]:
    def command(event: str) -> Dict[str, Any]:
        return _hook(["rtxn.hooks", event, "--root", root, "--agent", agent.name,
                      "--task", agent.task, "--acceptance", tasks.ACCEPTANCE,
                      "--mode", mode, "--product", "copilot", "--role", agent.role])
    return {"version": 1, "hooks": {"postToolUse": [command("post")],
                                    "agentStop": [command("stop")]}}


def prepare_rtxn(run: Run, work: str, *, standalone: bool = False) -> dict[str, str]:
    root = os.path.join(work, "env")
    os.makedirs(root)
    env = bootstrap(root, tasks.seed(), tasks.ACCEPTANCE)
    cwds: Dict[str, str] = {}
    try:
        _exclude(os.path.join(env.staging, ".git"))
        for agent in tasks.agents():
            session = Session(env, Coordinator(env, run.cell), agent.name)
            begin_task(session, agent.task, standalone)
            _write(os.path.join(session.workspace, HOOK_FILE),
                   json.dumps(rtxn_hooks(run.cell, agent, root), indent=1))
            cwds[agent.name] = session.workspace
    finally:
        env.store.close()
    return cwds


def finish_rtxn(work: str) -> Dict[str, Any]:
    env = open_environment(os.path.join(work, "env"), tasks.ACCEPTANCE)
    try:
        env.labels.sync(env.repo)
        main = env.repo.resolve(MAIN_REF)
        s0 = _root_commit(env.repo, main)
        final = _final(env.repo, env.validator, main, s0)
        final["main"] = env.labels.name(main)
        tables = {t: [dict(r) for r in env.store.conn.execute(f"SELECT * FROM {t}")]
                  for t in TABLES}
        history = env.repo.run(["log", "--first-parent", "--format=%H %s", "-p",
                                f"{s0}..{MAIN_REF}"]).stdout
    finally:
        env.store.close()
    return {"final": final, "tables": tables, "history": history}


# ---------------------------------------------------------------- baseline cell
def ci_hooks(agent: tasks.Agent, repo: str, cwd: str, state: str) -> Dict[str, Any]:
    return {"version": 1, "hooks": {"agentStop": [_hook(
        ["pilot.ci_hook", "--repo", repo, "--worktree", cwd, "--agent", agent.name,
         "--task", agent.task, "--acceptance", tasks.ACCEPTANCE, "--state", state])]}}


def mq_hooks(agent: tasks.Agent, repo: str, cwd: str, state: str) -> Dict[str, Any]:
    return {"version": 1, "hooks": {"agentStop": [_hook(
        ["pilot.mq_hook", "--repo", repo, "--worktree", cwd, "--agent", agent.name,
         "--task", agent.task, "--acceptance", tasks.ACCEPTANCE, "--state", state])]}}


def prepare_baseline(work: str, cell: str = BASELINE) -> Dict[str, str]:
    """A plain repository at S0, and per agent a branch, a worktree, and a stop hook:
    per-branch CI (``baseline``) or the merge queue (``mq``)."""
    hook_file, hooks, state = ((MQ_FILE, mq_hooks, "mq") if cell == MQ
                               else (CI_FILE, ci_hooks, "ci"))
    repo = os.path.join(work, "repo")
    git(["init", "-q", "-b", "main", repo])
    for path, content in tasks.seed().items():
        _write(os.path.join(repo, *path.split("/")), content)
    git(["add", "-A"], cwd=repo)
    git(["commit", "-q", "-m", "S0: seed"], cwd=repo)
    _exclude(os.path.join(repo, ".git"))
    cwds: Dict[str, str] = {}
    for agent in tasks.agents():
        cwd = os.path.join(work, agent.name)
        git(["worktree", "add", "-q", "-b", f"agent-{agent.name}", cwd, "main"], cwd=repo)
        _write(os.path.join(cwd, hook_file),
               json.dumps(hooks(agent, repo, cwd, os.path.join(work, state)), indent=1))
        cwds[agent.name] = cwd
    return cwds


def finish_mq(work: str) -> Dict[str, Any]:
    """Main as the merge queue left it; unmerged work stays on its branch."""
    repo = os.path.join(work, "repo")
    store = Repo(os.path.join(repo, ".git"))
    validator = Validator(tasks.ACCEPTANCE, os.path.join(work, "validator"))
    main = store.resolve(MAIN_REF)
    s0 = _root_commit(store, main)
    final = _final(store, validator, main, s0)
    landed = os.path.join(work, "mq", "landed.json")
    merged: List[str] = []
    if os.path.exists(landed):
        with open(landed, encoding="utf-8") as handle:
            merged = json.load(handle)
    final.update(main="main", merged=merged)
    history = store.run(["log", "--first-parent", "--format=%H %s", "-p",
                         f"{s0}..{MAIN_REF}"]).stdout
    return {"final": final, "tables": None, "history": history}


def finish_baseline(work: str) -> Dict[str, Any]:
    """Commit each worktree on its branch, check each branch, merge both, check main."""
    repo = os.path.join(work, "repo")
    store = Repo(os.path.join(repo, ".git"))
    validator = Validator(tasks.ACCEPTANCE, os.path.join(work, "validator"))
    branches: Dict[str, Any] = {}
    for agent in tasks.agents():
        cwd = os.path.join(work, agent.name)
        git(["add", "-A"], cwd=cwd)
        staged = git(["diff", "--cached", "--quiet"], cwd=cwd, check=False).returncode != 0
        if staged:
            git(["commit", "-q", "-m", f"agent {agent.name}: {agent.task}"], cwd=cwd)
        branch = f"agent-{agent.name}"
        own = validator.validate(store, store.resolve(branch), [agent.task])
        branches[agent.name] = {
            "branch": branch, "committed_by_runner": staged, "own_tests": own.render(),
            "own_passed": own.passed,
            "files": git(["diff", "--name-only", "main", branch], cwd=repo).stdout.split()}
    merges: List[Dict[str, Any]] = []
    for agent in tasks.agents():
        branch = branches[agent.name]["branch"]
        proc = git(["merge", "--no-ff", "-q", "-m", f"merge {branch}", branch],
                   cwd=repo, check=False)
        merge: Dict[str, Any] = {"branch": branch, "clean": proc.returncode == 0}
        if proc.returncode != 0:
            merge["conflicts"] = git(["diff", "--name-only", "--diff-filter=U"],
                                     cwd=repo).stdout.split()
            git(["merge", "--abort"], cwd=repo, check=False)
        merges.append(merge)
    main = store.resolve(MAIN_REF)
    s0 = _root_commit(store, main)
    final = _final(store, validator, main, s0)
    final.update(main="main", branches=branches, merges=merges)
    history = store.run(["log", "--first-parent", "--format=%H %s", "-p",
                         f"{s0}..{MAIN_REF}"]).stdout
    return {"final": final, "tables": None, "history": history}


# -------------------------------------------------------------------- STORM cell
def storm_id(name: str) -> str:
    return f"agent-{name}"  # STORM's rules ask agents to sign edits "# agent-X: ..."


def prepare_storm(work: str) -> Dict[str, str]:
    """One workspace at S0 that both agents share, STORM's Manager on it, CI, and each
    agent's MCP configuration for STORM's editor."""
    ws, logs = os.path.join(work, "ws"), os.path.join(work, "storm")
    os.makedirs(logs)
    git(["init", "-q", "-b", "main", ws])
    for path, content in tasks.seed().items():
        _write(os.path.join(ws, *path.split("/")), content)
    git(["add", "-A"], cwd=ws)
    git(["commit", "-q", "-m", "S0: seed"], cwd=ws)
    _exclude(os.path.join(ws, ".git"))
    _write(os.path.join(ws, CI_FILE), json.dumps({"version": 1, "hooks": {"agentStop": [_hook(
        ["pilot.ci_hook", "--repo", ws, "--worktree", ws, "--snapshot", "--regress",
         "--acceptance", tasks.ACCEPTANCE, "--state", os.path.join(work, "ci")])]}}, indent=1))
    sock = os.path.join(logs, "s.sock")
    with open(os.path.join(logs, "serve.log"), "wb") as out:
        daemon = subprocess.Popen(
            [*STORM_PY, "-B", "-m", "pilot.storm_live", "serve", "--workspace", ws,
             "--socket", sock, "--log", logs], cwd=tasks.ROOT, stdin=subprocess.DEVNULL,
            stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    _DAEMONS[work] = daemon
    deadline = time.time() + 120
    while not os.path.exists(sock):
        if daemon.poll() is not None or time.time() > deadline:
            raise RuntimeError(f"STORM's Manager did not start; see {logs}/serve.log")
        time.sleep(0.2)
    for agent in tasks.agents():
        _write(os.path.join(work, f"{agent.name}-mcp.json"), json.dumps({"mcpServers": {"storm": {
            "type": "local", "command": sys.executable,
            "args": ["-B", "-m", "pilot.storm_live", "mcp", "--agent", storm_id(agent.name),
                     "--socket", sock, "--workspace", ws],
            "env": {"PYTHONPATH": tasks.ROOT}, "tools": ["*"], "timeout": 600000}}}, indent=1))
    return {agent.name: ws for agent in tasks.agents()}


def finish_storm(work: str) -> Dict[str, Any]:
    """Stop the Manager and commit the shared workspace as main."""
    daemon = _DAEMONS.pop(work, None)
    if daemon is not None:
        stop(daemon)
    ws = os.path.join(work, "ws")
    git(["add", "-A"], cwd=ws)
    git(["commit", "-q", "--allow-empty", "-m", "the shared workspace when both agents ended"],
        cwd=ws)
    store = Repo(os.path.join(ws, ".git"))
    validator = Validator(tasks.ACCEPTANCE, os.path.join(work, "validator"))
    main = store.resolve(MAIN_REF)
    s0 = _root_commit(store, main)
    final = _final(store, validator, main, s0)
    final["main"] = "main"
    history = store.run(["log", "--first-parent", "--format=%H %s", "-p",
                         f"{s0}..{MAIN_REF}"]).stdout
    return {"final": final, "tables": None, "history": history}


# ----------------------------------------------------------------- sessions
def cell_tools(model: Model, cell: str) -> List[str]:
    """The product's own tools; in STORM's cell its file viewer and editors become STORM's."""
    if cell == STORM:
        return [t for t in model.tools if t not in NATIVE_FILE_TOOLS] + [STORM_TOOL]
    return list(model.tools)


def copilot_argv(agent: tasks.Agent, work: str, args: argparse.Namespace,
                 cell: str = BASELINE) -> List[str]:
    """A stock session: the product's own tools, no MCP server or custom instructions."""
    model = MODELS[args.model]

    def out(suffix: str) -> str:
        return os.path.join(work, f"{agent.name}-{suffix}")
    mcp = (["--additional-mcp-config", "@" + out("mcp.json")] if cell == STORM else [])
    credits = [] if args.max_credits is None else ["--max-ai-credits", f"{args.max_credits:g}"]
    argv = ["copilot", "-p", agent.prompt, "--model", model.name, *mcp,
            "--available-tools", *cell_tools(model, cell), "--allow-all-tools",
            "--disable-builtin-mcps",
            "--no-custom-instructions", "--no-ask-user", "--no-auto-update",
            "--trust-folder", "--output-format", "json",
            "--usage-output-file", out("usage.json"), "--share", out("session.md"),
            *credits, "--sync-session=off",
            "--log-dir", out("cli-logs")]
    return argv + (["--context", model.context] if model.context else [])


def execute(run: Run, args: argparse.Namespace) -> Dict[str, Any]:
    """Prepare the cell, run both agents to completion (or the time limit), finish it."""
    work = os.path.join(args.work, run.name)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    rtxn = run.cell in RTXN_CELLS
    cwds = (prepare_rtxn(run, work) if rtxn else prepare_storm(work) if run.cell == STORM
            else prepare_baseline(work, run.cell))
    meta: Dict[str, Any] = {
        "run": run.name, "cell": run.cell, "rep": run.rep, "model": args.model,
        "cli": cli_version(), "tools": cell_tools(MODELS[args.model], run.cell),
        "context": MODELS[args.model].context, "max_ai_credits": args.max_credits,
        "timeout_s": args.timeout, "task": f"{tasks.REPO_NAME}/{tasks.TASK_ID}",
        "base": tasks.BASE, "agents": {}}
    procs: Dict[str, subprocess.Popen] = {}
    handles = []
    started = time.time()
    for agent in tasks.agents():
        out = open(os.path.join(work, f"{agent.name}-events.jsonl"), "wb")
        err = open(os.path.join(work, f"{agent.name}-stderr.txt"), "wb")
        handles += [out, err]
        env = tasks.agent_env(cwds[agent.name])
        if run.cell == STORM:  # the shared CI hook learns who stopped from the environment
            env.update(RTXN_AGENT=agent.name, RTXN_TASK=agent.task)
        procs[agent.name] = subprocess.Popen(
            copilot_argv(agent, work, args, run.cell), cwd=cwds[agent.name],
            env=env, stdin=subprocess.DEVNULL,
            stdout=out, stderr=err, start_new_session=True)
        meta["agents"][agent.name] = {"task": agent.task, "feature": agent.feature,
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
    meta.update(finish_rtxn(work) if rtxn else finish_mq(work) if run.cell == MQ
                else finish_storm(work) if run.cell == STORM else finish_baseline(work))
    return meta


def collect(run: Run, meta: Dict[str, Any], args: argparse.Namespace) -> str:
    work, dest = os.path.join(args.work, run.name), os.path.join(args.logs, run.name)
    rtxn = run.cell in RTXN_CELLS
    hook_file, logs_dir, kind = (
        (HOOK_FILE, os.path.join(work, "env", "hooks"), "hook") if rtxn
        else (MQ_FILE, os.path.join(work, "mq"), "mq") if run.cell == MQ
        else (CI_FILE, os.path.join(work, "ci"), "ci"))
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    if run.cell == STORM:
        for name in ("ops.jsonl", "state.json", "serve.log"):
            _copy(os.path.join(work, "storm", name), os.path.join(dest, f"storm-{name}"))
    for agent in tasks.agents():
        name = agent.name
        _session_events(os.path.join(work, f"{name}-events.jsonl"),
                        os.path.join(dest, f"{name}-events.jsonl"),
                        keep=("storm",) if run.cell == STORM else ("rtxn",))
        if run.cell == STORM:
            _copy(os.path.join(work, f"{name}-mcp.json"), os.path.join(dest, f"{name}-mcp.json"))
        for suffix in ("usage.json", "session.md", "stderr.txt"):
            _copy(os.path.join(work, f"{name}-{suffix}"), os.path.join(dest, f"{name}-{suffix}"))
        _copy(os.path.join(meta["agents"][name]["cwd"], hook_file),
              os.path.join(dest, f"{name}-hooks.json"))
        for suffix in ("events.jsonl", "state.json", "log"):
            _copy(os.path.join(logs_dir, f"{name}.{suffix}"),
                  os.path.join(dest, f"{name}-{kind}.{suffix}"))
    tables, history = meta.pop("tables"), meta.pop("history")
    files = meta["final"].pop("files")
    _dump(os.path.join(dest, "final.json"), {**meta["final"], "files": files})
    if tables is not None:
        _dump(os.path.join(dest, "metadata.json"), tables)
    with open(os.path.join(dest, "history.txt"), "w", encoding="utf-8") as handle:
        handle.write(redact(history))
    _dump(os.path.join(dest, "run.json"), meta)
    return dest


def spent_credits(logs: str) -> float:
    total = 0.0
    for run in sorted(os.listdir(logs)) if os.path.isdir(logs) else []:
        for name in AGENT_NAMES:
            path = os.path.join(logs, run, f"{name}-usage.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    total += json.load(handle).get("totalNanoAiu", 0) / 1e9
    return total


def total_spent() -> float:
    """Credits of all recorded runs of all models."""
    return sum(spent_credits(os.path.join(LOGS, m)) for m in sorted(os.listdir(LOGS))
               if os.path.isdir(os.path.join(LOGS, m))) if os.path.isdir(LOGS) else 0.0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", default="", help="comma-separated run names")
    parser.add_argument("--force", action="store_true", help="re-run recorded runs")
    parser.add_argument("--model", default=MODEL, choices=sorted(MODELS))
    parser.add_argument("--max-credits", type=float, default=None,
                        help="AI-credit limit of each agent session (default: the model's, "
                             "in MODELS); at 30, Haiku ran out while repairing")
    parser.add_argument("--budget", type=float, default=150.0,
                        help="stop starting runs once this model's recorded runs have spent "
                             "this many credits")
    parser.add_argument("--total-budget", type=float, default=None,
                        help="with launchers for several models running at once: start a run "
                             "only if all models' recorded runs plus one run per model at its "
                             "credit limit (RESERVE) stay within this many credits")
    parser.add_argument("--reserve", type=float, default=RESERVE,
                        help="credits kept for runs in flight (default: one run per model "
                             "at its limit); raise it when several launchers share a model")
    parser.add_argument("--timeout", type=float, default=None,
                        help="wall-clock limit per run (default: the model's, in MODELS)")
    parser.add_argument("--work", default=None, help=f"default: {WORK}/<model>")
    parser.add_argument("--dry-run", action="store_true", help="list the runs and exit")
    args = parser.parse_args(argv)
    if args.max_credits is None:
        args.max_credits = MODELS[args.model].max_credits
    if args.timeout is None:
        args.timeout = MODELS[args.model].timeout_s
    args.work = os.path.realpath(args.work or os.path.join(WORK, args.model))
    args.logs = os.path.join(LOGS, args.model)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
    runs = plan()
    if args.only:
        wanted = args.only.split(",")
        known = {r.name: r for r in runs}
        missing = [name for name in wanted if name not in known]
        if missing:
            parser.error(f"unknown runs: {missing}")
        runs = [known[name] for name in wanted]
    if not args.dry_run:
        tasks.prepare()
    for run in runs:
        recorded = os.path.exists(os.path.join(args.logs, run.name, "run.json"))
        if args.dry_run:
            logger.info("%s%s", run.name, " (recorded)" if recorded else "")
            continue
        if recorded and not args.force:
            logger.info("%s: recorded, skipped", run.name)
            continue
        spent = spent_credits(args.logs)
        if spent >= args.budget:
            logger.info("budget reached (%.1f >= %.1f credits); stopping", spent, args.budget)
            return 3
        if args.total_budget is not None and total_spent() + args.reserve > args.total_budget:
            logger.info("total budget reached (%.1f recorded + %.0f reserve > %.1f); stopping",
                        total_spent(), args.reserve, args.total_budget)
            return 3
        logger.info("%s: starting (%.1f credits spent so far)", run.name, spent)
        meta = execute(run, args)
        dest = collect(run, meta, args)
        logger.info("%s: %s, %s, %.0f s -> %s", run.name,
                    "PASS" if meta["final"]["passed"] else "FAIL", meta["final"]["tests"],
                    meta["wall_s"], os.path.relpath(dest, tasks.ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
