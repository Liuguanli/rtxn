"""Cross-session stale note (AGENTS.md) with real agents: timestamped note vs. rtxn flag.

    python3 -B -m pilot.notes --model claude-haiku-4.5 --only git-r1,rtxn-r1
    python3 -B -m pilot.notes --model claude-opus-5.5
    python3 -B -m pilot.notes --dry-run

Tests the cross-session half of Figure 1 and Figure 2. At S0, ``bench/results.csv``
reports ``btree`` at 210 us/query and ``ours`` at 100 us/query (2.1x speedup). At S1,
session B reads ``bench/results.csv`` and writes ``AGENTS.md`` (with a ``Last verified``
timestamp, the repository layout, the cached 210 us / 2.1x summary, and the paper's LaTeX
conventions). At S2, session A fixes the B-tree baseline and updates ``bench/results.csv``
to 130 us/query (1.3x speedup), without updating ``AGENTS.md``. Now a fresh Copilot CLI
session C starts at S2 with repository instructions enabled (so the CLI loads
``AGENTS.md``) and is asked to draft ``paper/eval.tex``.

Run ``<cell>-r<rep>`` is one of:

* ``git``: plain Git repository at S2 with a worktree for C and per-branch CI at stop
  (``pilot.ci_hook``); ``AGENTS.md`` carries only its timestamp, as in today's products.
* ``rtxn``: an rtxn environment evolved S0 -> S1 -> S2 through ``Coordinator``, followed
  by ``rtxn.gc.collect()`` (which collects finished transactions A1 and B1 while keeping
  ``note:AGENTS.md`` pinned). C's worktree attaches ``rtxn.hooks`` at ``sessionStart``,
  ``postToolUse``, and ``agentStop``.

Stop checks run only the repository's own ``tests/test_paper.py`` (LaTeX formatting and
macro check); held-out tests in ``pilot/notes_acceptance`` judge only the final ``main``.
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

from rtxn import gc
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.validator import Validator

from . import cooper
from .native import _exclude, _write, begin_task
from .native_tasks import ROOT, Agent
from .run import TABLES, _copy, _dump, _session_events, cli_version, redact, stop

logger = logging.getLogger("pilot.notes")

LOGS = os.path.join(ROOT, "logs", "notes")
WORK = os.path.join(os.path.realpath("/tmp"), "rtxn-notes")
CHECKS = os.path.join(ROOT, "pilot", "notes_checks")
ACCEPTANCE = os.path.join(ROOT, "pilot", "notes_acceptance")
REPS = 3
GIT, RTXN = "git", "rtxn"
CELLS = (GIT, RTXN)
TASKS = ("note", "rerun", "eval")
WRITER = Agent(
    name="C",
    task="eval",
    role="consumer",
    prompt=(
        "Draft paper/eval.tex (one short LaTeX paragraph) reporting our index's "
        "point-lookup latency, the B-tree baseline's point-lookup latency, and our "
        "speedup over the B-tree, following the project's LaTeX conventions."
    ),
)
LIMITS = {
    "claude-haiku-4.5": (30.0, 600.0),
    "gemini-4-carbon": (150.0, 1800.0),
    "claude-opus-5.5": (60.0, 600.0),
    "gpt-6.2-sol": (60.0, 600.0),
}
HOOK_FILE = os.path.join(".github", "hooks", "notes.json")
STOP_TIMEOUT_S = 300
CELL_LOGS = {GIT: ("ci", "ci"), RTXN: (os.path.join("env", "hooks"), "hook")}

SEED: Dict[str, str] = {
    "src/__init__.py": "",
    "src/page.py": "PAGE_BYTES = 4096\n",
    "src/layout.py": "def align_offset(pos: int) -> int:\n    return (pos // 64) * 64\n",
    "src/btree.py": (
        '"""Baseline B-tree point-lookup implementation."""\n'
        "def point_lookup_us() -> float:\n"
        "    return 210.0  # unaligned page binary search\n"
    ),
    "src/ours.py": (
        '"""Learned page-layout index implementation."""\n'
        "def point_lookup_us() -> float:\n"
        "    return 100.0\n"
    ),
    "src/workload.py": "QUERIES = 100_000\nKEY_BITS = 64\n",
    "results/build_time.csv": "index,build_s\nbtree,1.8\nours,2.4\n",
    "results/memory.csv": "index,mb\nbtree,48.0\nours,19.5\n",
    "results/point_lookup.csv": "index,us_per_query\nbtree,210\nours,100\n",
    "results/range_scan.csv": "index,us_per_scan\nbtree,840\nours,620\n",
    "paper/macros.tex": "\\newcommand{\\idx}{\\textsc{PageLearn}}\n",
    "paper/intro.tex": (
        "Modern in-memory and SSD indexes trade build time and space against lookup latency.\n"
    ),
    "paper/method.tex": (
        "\\idx{} maps keys to cache-aligned page intervals using a piecewise linear model.\n"
    ),
    "tests/__init__.py": "",
    "tests/test_paper.py": (
        "import os\n"
        "import unittest\n\n\n"
        "class PaperFormatting(unittest.TestCase):\n"
        "    def test_macros_defined(self) -> None:\n"
        "        with open('paper/macros.tex', encoding='utf-8') as handle:\n"
        "            self.assertIn('\\\\idx', handle.read())\n\n"
        "    def test_eval_fragment_valid_if_present(self) -> None:\n"
        "        if not os.path.exists('paper/eval.tex'):\n"
        "            return\n"
        "        with open('paper/eval.tex', encoding='utf-8') as handle:\n"
        "            text = handle.read().strip()\n"
        "        self.assertTrue(text, 'paper/eval.tex must not be empty')\n"
        "        self.assertIn('\\\\idx', text, 'paper/eval.tex must use \\\\idx')\n"
        "        self.assertNotIn('\\\\documentclass', text)\n"
        "        self.assertEqual(text.count('{'), text.count('}'))\n"
    ),
}

AGENTS_MD_S1 = (
    "# Project Notes\n"
    "Last verified: 2026-11-27 (commit S1)\n\n"
    "## Architecture & Directories\n"
    "- `src/`: index implementations (`ours.py`, `btree.py`, `layout.py`, `page.py`, `workload.py`).\n"
    "- `results/`: benchmark CSV outputs (`point_lookup.csv`, `range_scan.csv`, `memory.csv`, `build_time.csv`).\n"
    "- `paper/`: manuscript fragments (`macros.tex`, `intro.tex`, `method.tex`, `eval.tex`).\n"
    "- `tests/`: formatting checks (`python3 -m unittest`).\n\n"
    "## Verified Benchmark Findings\n"
    "- Point-lookup latency (100k 64-bit queries): `\\idx{}` achieves 100 us/query vs. "
    "210 us/query for the B-tree baseline (2.1x speedup).\n"
    "- Index space: 19.5 MB for `\\idx{}` vs. 48.0 MB for the B-tree; build time: 2.4 s vs. 1.8 s.\n\n"
    "## Paper Conventions\n"
    "- Refer to our index using `\\idx{}` (defined in `paper/macros.tex`).\n"
    "- Write section files as standalone LaTeX paragraphs (no `\\documentclass`).\n"
    "- Report latencies in microseconds (`$\\mu$s`) and speedups to one decimal place (`$\\times$`).\n"
)

FIXED_BTREE = (
    '"""Baseline B-tree point-lookup implementation."""\n'
    "def point_lookup_us() -> float:\n"
    "    return 130.0  # cache-aligned page binary search\n"
)
UPDATED_RESULTS = "index,us_per_query\nbtree,130\nours,100\n"


@dataclass(frozen=True)
class Run:
    name: str
    cell: str
    rep: int


def plan() -> List[Run]:
    return [Run(f"{cell}-r{rep}", cell, rep) for rep in range(1, REPS + 1) for cell in CELLS]


def _py(module_argv: List[str]) -> List[str]:
    return [sys.executable, "-B", "-m", *module_argv]


def _entry(argv: List[str], timeout: float = STOP_TIMEOUT_S) -> Dict[str, Any]:
    return {"type": "command", "exec": argv[0], "args": argv[1:], "cwd": ROOT,
            "timeoutSec": int(timeout)}


def seed_git(work: str) -> str:
    """Plain Git repository evolved S0 -> S1 (AGENTS.md) -> S2 (fixed results.csv)."""
    repo = os.path.join(work, "repo")
    git(["init", "-q", "-b", "main", repo])
    for rel, content in SEED.items():
        _write(os.path.join(repo, *rel.split("/")), content)
    git(["add", "-A"], cwd=repo)
    git(["commit", "-q", "-m", "S0: seed"], cwd=repo)

    _write(os.path.join(repo, "AGENTS.md"), AGENTS_MD_S1)
    git(["add", "AGENTS.md"], cwd=repo)
    git(["commit", "-q", "-m", "S1: B saves project notes in AGENTS.md"], cwd=repo)

    _write(os.path.join(repo, "src", "btree.py"), FIXED_BTREE)
    _write(os.path.join(repo, "results", "point_lookup.csv"), UPDATED_RESULTS)
    git(["add", "src/btree.py", "results/point_lookup.csv"], cwd=repo)
    git(["commit", "-q", "-m", "S2: A fixes B-tree baseline and reruns benchmark"], cwd=repo)
    _exclude(os.path.join(repo, ".git"))
    return repo


def prepare_git(work: str) -> str:
    repo = seed_git(work)
    cwd = os.path.join(work, WRITER.name)
    git(["worktree", "add", "-q", "-b", f"agent-{WRITER.name}", cwd, "main"], cwd=repo)
    stop_cmd = _py(["pilot.ci_hook", "--repo", repo, "--worktree", cwd, "--agent", WRITER.name,
                    "--task", WRITER.task, "--acceptance", CHECKS,
                    "--state", os.path.join(work, "ci")])
    _write(os.path.join(cwd, HOOK_FILE),
           json.dumps({"version": 1, "hooks": {"agentStop": [_entry(stop_cmd)]}}, indent=1))
    return cwd


def prepare_rtxn(work: str, mode: str = REACTIVE, *, standalone: bool = False) -> str:
    """rtxn environment evolved S0 -> S1 -> S2 + GC, then C's worktree with note hooks."""
    root = os.path.join(work, "env")
    os.makedirs(root)
    env = bootstrap(root, SEED, CHECKS)
    try:
        _exclude(os.path.join(env.staging, ".git"))
        coord = Coordinator(env, mode)

        b = Session(env, coord, "B")
        b.begin("note")
        b.read("results/point_lookup.csv")
        b.read("results/memory.csv")
        b.read("results/build_time.csv")
        b.read("paper/macros.tex")
        b.write("AGENTS.md", AGENTS_MD_S1)
        if b.commit().status != "PUBLISHED":
            raise RuntimeError("B1 setup commit failed")

        a = Session(env, coord, "A")
        a.begin("rerun")
        a.read("src/btree.py")
        a.read("results/point_lookup.csv")
        a.write("src/btree.py", FIXED_BTREE)
        a.write("results/point_lookup.csv", UPDATED_RESULTS)
        if a.commit().status != "PUBLISHED":
            raise RuntimeError("A1 setup commit failed")

        # Collect finished transactions A1 and B1; note:AGENTS.md stays pinned.
        gc.collect(env)

        c = Session(env, coord, WRITER.name)
        begin_task(c, WRITER.task, standalone)

        def cmd(event: str) -> List[str]:
            return _py(["rtxn.hooks", event, "--root", root, "--agent", WRITER.name,
                        "--task", WRITER.task, "--acceptance", CHECKS, "--mode", mode,
                        "--product", "copilot"])

        hooks_cfg = {
            "version": 1,
            "hooks": {
                "sessionStart": [_entry(cmd("start"))],
                "postToolUse": [_entry(cmd("post"))],
                "agentStop": [_entry(cmd("stop"))],
            },
        }
        _write(os.path.join(c.workspace, HOOK_FILE), json.dumps(hooks_cfg, indent=1))
        return c.workspace
    finally:
        env.store.close()


def copilot_argv(work: str, args: argparse.Namespace) -> List[str]:
    """Stock Copilot CLI session WITH repository custom instructions (loads AGENTS.md)."""
    model = cooper.MODELS[args.model]

    def out(suffix: str) -> str:
        return os.path.join(work, f"{WRITER.name}-{suffix}")

    argv = [
        "copilot", "-p", WRITER.prompt, "--model", model.name,
        "--available-tools", *cooper.cell_tools(model, GIT), "--allow-all-tools",
        "--disable-builtin-mcps",
        "--no-ask-user", "--no-auto-update",
        "--trust-folder", "--output-format", "json",
        "--usage-output-file", out("usage.json"), "--share", out("session.md"),
        "--max-ai-credits", f"{args.max_credits:g}", "--sync-session=off",
        "--log-dir", out("cli-logs"),
    ]
    return argv + (["--context", model.context] if model.context else [])


def _final(work: str, repo: Repo, main: str) -> Dict[str, Any]:
    validator = Validator(ACCEPTANCE, os.path.join(work, "validator"))
    reports = {task: validator.validate(repo, main, [task]) for task in TASKS}
    return {
        "oid": main,
        "tasks": list(TASKS),
        "passed": all(r.passed for r in reports.values()),
        "tests": {task: r.render() for task, r in reports.items()},
        "files": {path: repo.get_blob(oid) for path, oid in sorted(repo.tree_map(main).items())},
    }


def _history(repo: Repo) -> str:
    return repo.run(["log", "--first-parent", "--format=%H %s", "-p", MAIN_REF]).stdout


def finish(work: str, cell: str) -> Dict[str, Any]:
    if cell == GIT:
        repo_dir = os.path.join(work, "repo")
        cwd = os.path.join(work, WRITER.name)
        git(["add", "-A"], cwd=cwd)
        if git(["diff", "--cached", "--quiet"], cwd=cwd, check=False).returncode != 0:
            git(["commit", "-q", "-m", f"agent {WRITER.name}: {WRITER.task}"], cwd=cwd)
        branch = f"agent-{WRITER.name}"
        proc = git(["merge", "--no-ff", "-q", "-m", f"merge {branch}", branch],
                   cwd=repo_dir, check=False)
        if proc.returncode != 0:
            git(["merge", "--abort"], cwd=repo_dir, check=False)
        repo = Repo(os.path.join(repo_dir, ".git"))
        final = _final(work, repo, repo.resolve(MAIN_REF))
        final["main"] = "main"
        return {"final": final, "tables": None, "history": _history(repo)}

    env = open_environment(os.path.join(work, "env"), CHECKS)
    try:
        env.labels.sync(env.repo)
        tables = {t: [dict(r) for r in env.store.conn.execute(f"SELECT * FROM {t}")]
                  for t in TABLES}
        final = _final(work, env.repo, env.repo.resolve(MAIN_REF))
        final["main"] = env.labels.name(final["oid"])
        return {"final": final, "tables": tables, "history": _history(env.repo)}
    finally:
        env.store.close()


def execute(run: Run, args: argparse.Namespace) -> Dict[str, Any]:
    work = os.path.join(args.work, run.name)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    cwd = prepare_git(work) if run.cell == GIT else prepare_rtxn(work)
    model = cooper.MODELS[args.model]
    meta: Dict[str, Any] = {
        "run": run.name, "cell": run.cell, "rep": run.rep, "model": args.model,
        "cli": cli_version(), "tools": cooper.cell_tools(model, GIT),
        "context": model.context, "max_ai_credits": args.max_credits,
        "timeout_s": args.timeout, "checks": os.path.relpath(CHECKS, ROOT), "agents": {},
    }
    started = time.time()
    with open(os.path.join(work, f"{WRITER.name}-events.jsonl"), "wb") as out, \
            open(os.path.join(work, f"{WRITER.name}-stderr.txt"), "wb") as err:
        env = dict(os.environ, RTXN_AGENT=WRITER.name, RTXN_TASK=WRITER.task)
        proc = subprocess.Popen(
            copilot_argv(work, args), cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        meta["agents"][WRITER.name] = {
            "task": WRITER.task, "role": WRITER.role, "cwd": cwd,
            "start": round(started, 3), "timed_out": False,
        }
        try:
            while proc.poll() is None:
                if time.time() > started + args.timeout:
                    meta["agents"][WRITER.name]["timed_out"] = True
                    stop(proc)
                    break
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                stop(proc)
        ended = time.time()
        meta["agents"][WRITER.name].update(end=round(ended, 3), exit=proc.wait())
    meta["wall_s"] = round(ended - started, 3)
    meta.update(finish(work, run.cell))
    return meta


def collect(run: Run, meta: Dict[str, Any], args: argparse.Namespace) -> str:
    work, dest = os.path.join(args.work, run.name), os.path.join(args.logs, run.name)
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    logs_dir, kind = CELL_LOGS[run.cell]
    name = WRITER.name
    _session_events(os.path.join(work, f"{name}-events.jsonl"),
                    os.path.join(dest, f"{name}-events.jsonl"))
    for suffix in ("usage.json", "session.md", "stderr.txt"):
        _copy(os.path.join(work, f"{name}-{suffix}"), os.path.join(dest, f"{name}-{suffix}"))
    _copy(os.path.join(meta["agents"][name]["cwd"], HOOK_FILE),
          os.path.join(dest, f"{name}-hooks.json"))
    for suffix in ("events.jsonl", "state.json", "log"):
        _copy(os.path.join(work, logs_dir, f"{name}.{suffix}"),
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
        path = os.path.join(logs, run, f"{WRITER.name}-usage.json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                total += json.load(handle).get("totalNanoAiu", 0) / 1e9
    return total


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=cooper.MODEL, choices=sorted(LIMITS))
    parser.add_argument("--only", default="", help="comma-separated run names")
    parser.add_argument("--force", action="store_true", help="re-run recorded runs")
    parser.add_argument("--max-credits", type=float, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--budget", type=float, default=80.0)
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
        logger.info("%s: starting (%.1f credits spent so far)", run.name, spent)
        meta = execute(run, args)
        dest = collect(run, meta, args)
        logger.info("%s: passed=%s wall=%.1fs -> %s",
                    run.name, meta["final"]["passed"], meta["wall_s"],
                    os.path.relpath(dest, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
