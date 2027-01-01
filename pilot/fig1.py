"""Figure 1's conflict with real agents: five ways to coordinate two agents, four models.

    python3 -B -m pilot.fig1 --model claude-opus-5.5              # 5 cells x 3 reps (resumable)
    python3 -B -m pilot.fig1 --model gpt-6.2-sol --only shared-r1
    python3 -B -m pilot.fig1 --dry-run

Two stock GitHub Copilot CLI sessions get the prompts of ``pilot.native_tasks``: agent A
reloads ``data.csv`` from ``source/orders.csv`` ($300 becomes $600) and updates the total
in ``results.md``; agent B writes ``analysis.md`` from ``data.csv``: the total and whether
it meets the $500 target. Neither prompt mentions the other agent, Git, or any
coordination. Every run fixes the same interleaving (``pilot.barrier_hook``): B starts
first; right after B first writes ``analysis.md``, a hook holds B and A starts; when A's
session has ended, B continues. So B's first analysis always comes from the old data,
and B is still working when A's change lands.

Run ``<cell>-r<rep>`` is one of:

* ``git``: one Git worktree per agent; at stop, CI (``pilot.ci_hook``) runs the checks on
  the agent's branch; afterwards both branches are merged into main.
* ``mq``: one worktree per agent; at stop, a merge queue (``pilot.mq_hook``) merges main
  into the agent's branch, runs the checks of its task and of every merged task, and
  fast-forwards main if they pass.
* ``storm``: one directory for both agents, edited through STORM's file editor
  (``pilot.storm_live``), which replaces the product's viewer and editors; at stop, CI
  runs the checks on a snapshot of the directory.
* ``rtxn``: one worktree per agent, attached to rtxn by hooks (``rtxn.hooks``, reactive
  mode): reads and writes recorded, changes notified, admission at stop.
* ``shared``: one directory for both agents, attached to rtxn by hooks (``rtxn.shared``):
  the same without isolation.

In every cell, the checks at stop are the repository's own tests only
(``pilot/fig1_checks`` holds no hidden test); the hidden tests of
``pilot/native_acceptance`` judge only the final main: in ``storm`` and ``shared``, the
directory when both agents have ended. The evidence is copied to
``logs/fig1/<model>/<run>/``; ``python3 -B -m pilot.fig1_summary`` derives the tables.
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
from typing import Any, Dict, List, Optional

from rtxn import shared
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.store import Store
from rtxn.validator import Validator

from . import cooper
from .barrier_hook import OBSERVED, RELEASED, mark, read_mark
from .native import _exclude, _write, begin_task
from .native_tasks import ACCEPTANCE, AGENTS, ROOT, SEED, WATCHED, Agent
from .run import TABLES, _copy, _dump, _session_events, cli_version, redact, stop

logger = logging.getLogger("pilot.fig1")

LOGS = os.path.join(ROOT, "logs", "fig1")  # one directory per model
WORK = os.path.join(os.path.realpath("/tmp"), "rtxn-fig1")  # the CLI reports real paths
CHECKS = os.path.join(ROOT, "pilot", "fig1_checks")  # checks at stop: visible tests only
REPS = 3
GIT, MQ, STORM, RTXN, SHARED = "git", "mq", cooper.STORM, "rtxn", "shared"
CELLS = (GIT, MQ, STORM, RTXN, SHARED)
TASKS = tuple(agent.task for agent in AGENTS)
PROVIDER, CONSUMER = AGENTS  # A changes the data; B's analysis depends on it
# Per model: the AI-credit limit of each session (the CLI's minimum is 30) and the
# wall-clock limit of a run, in seconds; B may be held for all of it.
LIMITS = {"claude-haiku-4.5": (30.0, 900.0), "gemini-4-carbon": (150.0, 3600.0),
          "claude-opus-5.5": (60.0, 900.0), "gpt-6.2-sol": (60.0, 900.0)}
HOOK_FILE = os.path.join(".github", "hooks", "fig1.json")
STOP_TIMEOUT_S = 300
# Where each cell's hooks log, and the suffix its logs get in the evidence.
CELL_LOGS = {GIT: ("ci", "ci"), MQ: ("mq", "mq"), STORM: ("ci", "ci"),
             RTXN: (os.path.join("env", "hooks"), "hook"),
             SHARED: (os.path.join("shared", "hooks"), "hook")}
_DAEMONS: Dict[str, subprocess.Popen] = {}


@atexit.register
def _stop_daemons() -> None:
    """A STORM Manager still running when the launcher exits (a run failed early)."""
    for daemon in _DAEMONS.values():
        stop(daemon)


@dataclass(frozen=True)
class Run:
    name: str
    cell: str
    rep: int


def plan() -> List[Run]:
    return [Run(f"{cell}-r{rep}", cell, rep) for rep in range(1, REPS + 1) for cell in CELLS]


# ----------------------------------------------------------------------- hooks
def _py(module_argv: List[str]) -> List[str]:
    return [sys.executable, "-B", "-m", *module_argv]


def hook_file(post_inner: List[str], stop_cmd: List[str], marks: str, workspace: str,
              hold: float) -> Dict[str, Any]:
    """The cell's post-tool hook (if any) wrapped by the barrier, and its stop hook."""
    post = _py(["pilot.barrier_hook", "--marks", marks, "--consumer", CONSUMER.name,
                "--watch", WATCHED, "--workspace", workspace, "--hold", f"{hold:g}"]
               + (["--", *post_inner] if post_inner else []))

    def entry(argv: List[str], timeout: float) -> Dict[str, Any]:
        return {"type": "command", "exec": argv[0], "args": argv[1:], "cwd": ROOT,
                "timeoutSec": int(timeout)}
    return {"version": 1, "hooks": {"postToolUse": [entry(post, hold + STOP_TIMEOUT_S)],
                                    "agentStop": [entry(stop_cmd, STOP_TIMEOUT_S)]}}


def _install(cwd: str, config: Dict[str, Any]) -> None:
    _write(os.path.join(cwd, HOOK_FILE), json.dumps(config, indent=1))


# ----------------------------------------------------------------------- cells
def _repo_at_s0(path: str) -> None:
    git(["init", "-q", "-b", "main", path])
    for rel, content in SEED.items():
        _write(os.path.join(path, *rel.split("/")), content)
    git(["add", "-A"], cwd=path)
    git(["commit", "-q", "-m", "S0: seed"], cwd=path)
    _exclude(os.path.join(path, ".git"))


def prepare_worktrees(work: str, cell: str, hold: float) -> Dict[str, str]:
    """A repository at S0 and per agent a branch, a worktree, and CI or the merge queue."""
    repo, marks = os.path.join(work, "repo"), os.path.join(work, "barrier")
    _repo_at_s0(repo)
    module, state = ("pilot.ci_hook", "ci") if cell == GIT else ("pilot.mq_hook", "mq")
    cwds: Dict[str, str] = {}
    for agent in AGENTS:
        cwd = os.path.join(work, agent.name)
        git(["worktree", "add", "-q", "-b", f"agent-{agent.name}", cwd, "main"], cwd=repo)
        stop_cmd = _py([module, "--repo", repo, "--worktree", cwd, "--agent", agent.name,
                        "--task", agent.task, "--acceptance", CHECKS,
                        "--state", os.path.join(work, state)])
        _install(cwd, hook_file([], stop_cmd, marks, cwd, hold))
        cwds[agent.name] = cwd
    return cwds


def prepare_storm(work: str, hold: float) -> Dict[str, str]:
    """One directory at S0, STORM's Manager on it, CI, and each agent's MCP configuration."""
    ws = os.path.join(work, "ws")
    _repo_at_s0(ws)
    stop_cmd = _py(["pilot.ci_hook", "--repo", ws, "--worktree", ws, "--snapshot", "--regress",
                    "--acceptance", CHECKS, "--state", os.path.join(work, "ci")])
    _install(ws, hook_file([], stop_cmd, os.path.join(work, "barrier"), ws, hold))
    start_storm(work, ws, [agent.name for agent in AGENTS])
    return {agent.name: ws for agent in AGENTS}


def start_storm(work: str, ws: str, agents: list[str]) -> None:
    logs = os.path.join(work, "storm")
    os.makedirs(logs)
    sock = os.path.join(logs, "s.sock")
    with open(os.path.join(logs, "serve.log"), "wb") as out:
        daemon = subprocess.Popen(
            [*cooper.STORM_PY, "-B", "-m", "pilot.storm_live", "serve", "--workspace", ws,
             "--socket", sock, "--log", logs], cwd=ROOT, stdin=subprocess.DEVNULL,
            stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    _DAEMONS[work] = daemon
    deadline = time.time() + 120
    while not os.path.exists(sock):
        if daemon.poll() is not None or time.time() > deadline:
            raise RuntimeError(f"STORM's Manager did not start; see {logs}/serve.log")
        time.sleep(0.2)
    for name in agents:
        _write(os.path.join(work, f"{name}-mcp.json"), json.dumps({"mcpServers": {"storm": {
            "type": "local", "command": sys.executable,
            "args": ["-B", "-m", "pilot.storm_live", "mcp", "--agent", cooper.storm_id(name),
                     "--socket", sock, "--workspace", ws],
            "env": {"PYTHONPATH": ROOT}, "tools": ["*"], "timeout": 600000}}}, indent=1))


def prepare_rtxn(work: str, hold: float, mode: str = REACTIVE, *,
                 standalone: bool = False) -> dict[str, str]:
    """An rtxn environment at S0 (checks: visible tests only) and one worktree per agent."""
    root, marks = os.path.join(work, "env"), os.path.join(work, "barrier")
    os.makedirs(root)
    env = bootstrap(root, SEED, CHECKS)
    cwds: Dict[str, str] = {}
    try:
        _exclude(os.path.join(env.staging, ".git"))
        for agent in AGENTS:
            session = Session(env, Coordinator(env, mode), agent.name)
            begin_task(session, agent.task, standalone)

            def command(event: str, agent: Agent = agent) -> List[str]:
                limit = ["--max-blocks", "0"] if mode == "occ" and agent.name == "B" else []
                return _py(["rtxn.hooks", event, "--root", root, "--agent", agent.name,
                            "--task", agent.task, "--acceptance", CHECKS, "--mode", mode,
                            "--product", "copilot", *limit])
            _install(session.workspace,
                     hook_file(command("post"), command("stop"), marks, session.workspace, hold))
            cwds[agent.name] = session.workspace
    finally:
        env.store.close()
    return cwds


def prepare_shared(work: str, hold: float) -> Dict[str, str]:
    """One directory at S0 for both agents, attached to rtxn's shared-directory mode."""
    ws, state = os.path.join(work, "ws"), os.path.join(work, "shared")
    _repo_at_s0(ws)
    shared.init(state, ws, [(agent.name, agent.task) for agent in AGENTS])

    def command(event: str) -> List[str]:
        return _py(["rtxn.shared", event, "--root", state, "--workspace", ws,
                    "--acceptance", CHECKS, "--product", "copilot"])
    _install(ws, hook_file(command("post"), command("stop"), os.path.join(work, "barrier"),
                           ws, hold))
    return {agent.name: ws for agent in AGENTS}


def _final(work: str, repo: Repo, main: str) -> Dict[str, Any]:
    """Each task's hidden tests on the final main, and its files."""
    validator = Validator(ACCEPTANCE, os.path.join(work, "validator"))
    reports = {task: validator.validate(repo, main, [task]) for task in TASKS}
    return {"oid": main, "tasks": list(TASKS), "passed": all(r.passed for r in reports.values()),
            "tests": {task: r.render() for task, r in reports.items()},
            "files": {path: repo.get_blob(oid) for path, oid in sorted(repo.tree_map(main).items())}}


def _history(repo: Repo) -> str:
    return repo.run(["log", "--first-parent", "--format=%H %s", "-p", MAIN_REF]).stdout


def _commit_directory(ws: str) -> Repo:
    git(["add", "-A"], cwd=ws)
    git(["commit", "-q", "--allow-empty", "-m", "the directory when both agents ended"], cwd=ws)
    return Repo(os.path.join(ws, ".git"))


def finish(work: str, cell: str) -> Dict[str, Any]:
    tables: Optional[Dict[str, Any]] = None
    extra: Dict[str, Any] = {}
    if cell == GIT:
        repo_dir = os.path.join(work, "repo")
        merges = []
        for agent in AGENTS:
            cwd = os.path.join(work, agent.name)
            git(["add", "-A"], cwd=cwd)
            if git(["diff", "--cached", "--quiet"], cwd=cwd, check=False).returncode != 0:
                git(["commit", "-q", "-m", f"agent {agent.name}: {agent.task}"], cwd=cwd)
        for agent in AGENTS:
            branch = f"agent-{agent.name}"
            proc = git(["merge", "--no-ff", "-q", "-m", f"merge {branch}", branch],
                       cwd=repo_dir, check=False)
            merges.append({"branch": branch, "clean": proc.returncode == 0})
            if proc.returncode != 0:
                git(["merge", "--abort"], cwd=repo_dir, check=False)
        repo, extra = Repo(os.path.join(repo_dir, ".git")), {"merges": merges}
    elif cell == MQ:
        repo = Repo(os.path.join(work, "repo", ".git"))
        landed = os.path.join(work, "mq", "landed.json")
        if os.path.exists(landed):
            with open(landed, encoding="utf-8") as handle:
                extra = {"merged": json.load(handle)}
    elif cell in (STORM, SHARED):
        daemon = _DAEMONS.pop(work, None)
        if daemon is not None:
            stop(daemon)
        repo = _commit_directory(os.path.join(work, "ws"))
        if cell == SHARED:
            store = Store(os.path.join(work, "shared", shared.STORE_FILE))
            try:
                tables = {t: [dict(r) for r in store.conn.execute(f"SELECT * FROM {t}")]
                          for t in TABLES}
            finally:
                store.close()
    else:
        env = open_environment(os.path.join(work, "env"), CHECKS)
        try:
            env.labels.sync(env.repo)
            tables = {t: [dict(r) for r in env.store.conn.execute(f"SELECT * FROM {t}")]
                      for t in TABLES}
            repo = env.repo
            final = _final(work, repo, repo.resolve(MAIN_REF))
            final["main"] = env.labels.name(final["oid"])
            return {"final": final, "tables": tables, "history": _history(repo)}
        finally:
            env.store.close()
    final = _final(work, repo, repo.resolve(MAIN_REF))
    final.update(main="main", **extra)
    return {"final": final, "tables": tables, "history": _history(repo)}


# -------------------------------------------------------------------- a run
def execute(run: Run, args: argparse.Namespace) -> Dict[str, Any]:
    """Prepare the cell, run B, then A once B has written its analysis, and finish."""
    work = os.path.join(args.work, run.name)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    marks = os.path.join(work, "barrier")
    prepare = {GIT: lambda: prepare_worktrees(work, GIT, args.timeout),
               MQ: lambda: prepare_worktrees(work, MQ, args.timeout),
               STORM: lambda: prepare_storm(work, args.timeout),
               RTXN: lambda: prepare_rtxn(work, args.timeout),
               SHARED: lambda: prepare_shared(work, args.timeout)}[run.cell]
    cwds = prepare()
    model = cooper.MODELS[args.model]
    meta: Dict[str, Any] = {
        "run": run.name, "cell": run.cell, "rep": run.rep, "model": args.model,
        "cli": cli_version(), "tools": cooper.cell_tools(model, run.cell),
        "context": model.context, "max_ai_credits": args.max_credits,
        "timeout_s": args.timeout, "checks": os.path.relpath(CHECKS, ROOT), "agents": {}}
    procs: Dict[str, subprocess.Popen] = {}
    handles = []

    def launch(agent: Agent) -> None:
        out = open(os.path.join(work, f"{agent.name}-events.jsonl"), "wb")
        err = open(os.path.join(work, f"{agent.name}-stderr.txt"), "wb")
        handles.extend([out, err])
        env = dict(os.environ, RTXN_AGENT=agent.name, RTXN_TASK=agent.task)
        procs[agent.name] = subprocess.Popen(
            cooper.copilot_argv(agent, work, args, run.cell), cwd=cwds[agent.name], env=env,
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        meta["agents"][agent.name] = {"task": agent.task, "role": agent.role,
                                      "cwd": cwds[agent.name], "start": round(time.time(), 3),
                                      "timed_out": False}

    started = time.time()
    launch(CONSUMER)
    ended: Dict[str, float] = {}
    while True:
        for name, proc in procs.items():
            if name not in ended and proc.poll() is not None:
                ended[name] = time.time()
        if PROVIDER.name not in procs and (os.path.exists(os.path.join(marks, OBSERVED))
                                           or CONSUMER.name in ended):
            launch(PROVIDER)
        if PROVIDER.name in ended:
            mark(marks, RELEASED, PROVIDER.name)
        if len(ended) == len(AGENTS):
            break
        if time.time() > started + args.timeout:
            for name, proc in procs.items():
                if name not in ended:
                    meta["agents"][name]["timed_out"] = True
                    stop(proc)
                    ended[name] = time.time()
            break
        time.sleep(0.2)
    for handle in handles:
        handle.close()
    for name, proc in procs.items():
        meta["agents"][name].update(end=round(ended[name], 3), exit=proc.wait())
    meta["wall_s"] = round(max(ended.values()) - started, 3)
    meta.update(finish(work, run.cell))
    return meta


def collect(run: Run, meta: Dict[str, Any], args: argparse.Namespace) -> str:
    work, dest = os.path.join(args.work, run.name), os.path.join(args.logs, run.name)
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    logs_dir, kind = CELL_LOGS[run.cell]
    for agent in AGENTS:
        name = agent.name
        _session_events(os.path.join(work, f"{name}-events.jsonl"),
                        os.path.join(dest, f"{name}-events.jsonl"),
                        keep=("storm",) if run.cell == STORM else ("rtxn",))
        for suffix in ("usage.json", "session.md", "stderr.txt", "mcp.json"):
            _copy(os.path.join(work, f"{name}-{suffix}"), os.path.join(dest, f"{name}-{suffix}"))
        if name in meta["agents"]:
            _copy(os.path.join(meta["agents"][name]["cwd"], HOOK_FILE),
                  os.path.join(dest, f"{name}-hooks.json"))
        for suffix in ("events.jsonl", "state.json", "log"):
            _copy(os.path.join(work, logs_dir, f"{name}.{suffix}"),
                  os.path.join(dest, f"{name}-{kind}.{suffix}"))
    if run.cell == STORM:
        for name in ("ops.jsonl", "state.json", "serve.log"):
            _copy(os.path.join(work, "storm", name), os.path.join(dest, f"storm-{name}"))
    marks = os.path.join(work, "barrier")
    _copy(os.path.join(marks, "barrier.jsonl"), os.path.join(dest, "barrier.jsonl"))
    meta["barrier"] = {m: read_mark(marks, m) for m in (OBSERVED, RELEASED)}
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
        for agent in AGENTS:
            path = os.path.join(logs, run, f"{agent.name}-usage.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    total += json.load(handle).get("totalNanoAiu", 0) / 1e9
    return total


def total_spent() -> float:
    """Credits of all recorded runs of all models."""
    if not os.path.isdir(LOGS):
        return 0.0
    return sum(spent_credits(os.path.join(LOGS, m)) for m in sorted(os.listdir(LOGS))
               if os.path.isdir(os.path.join(LOGS, m)))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=cooper.MODEL, choices=sorted(LIMITS))
    parser.add_argument("--only", default="", help="comma-separated run names")
    parser.add_argument("--force", action="store_true", help="re-run recorded runs")
    parser.add_argument("--max-credits", type=float, default=None,
                        help="AI-credit limit of each session (default: the model's, in LIMITS)")
    parser.add_argument("--timeout", type=float, default=None,
                        help="wall-clock limit per run in seconds (default: the model's)")
    parser.add_argument("--budget", type=float, default=100.0,
                        help="stop starting runs once this model's recorded runs spent this many")
    parser.add_argument("--total-budget", type=float, default=None,
                        help="start a run only if all models' recorded runs plus --reserve "
                             "stay within this many credits")
    parser.add_argument("--reserve", type=float, default=0.0,
                        help="credits kept for runs in flight (with --total-budget)")
    parser.add_argument("--work", default=None, help=f"default: {WORK}/<model>")
    parser.add_argument("--dry-run", action="store_true", help="list the runs and exit")
    args = parser.parse_args(argv)
    credits, timeout = LIMITS[args.model]
    args.max_credits = credits if args.max_credits is None else args.max_credits
    args.timeout = timeout if args.timeout is None else args.timeout
    args.work = os.path.realpath(args.work or os.path.join(WORK, args.model))
    args.logs = os.path.join(LOGS, args.model)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
    runs = plan()
    if args.only:
        known = {r.name: r for r in runs}
        missing = [name for name in args.only.split(",") if name not in known]
        if missing:
            parser.error(f"unknown runs: {missing}")
        runs = [known[name] for name in args.only.split(",")]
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
                    meta["wall_s"], os.path.relpath(dest, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
