"""Natural unbarriered 2-agent Copilot CLI benchmark (zero artificial barrier, t=0 launch).

    python3 -B -m bench.unbarriered_live --live --workers 4

Runs 24 real unbarriered 2-agent runs (48 GitHub Copilot CLI 1.0.107 sessions):
  4 models (claude-haiku-4.5, claude-opus-5.5, gemini-4-carbon, gpt-6.2-sol)
  x 2 methods (git worktrees + CI vs. rtxn hooks, zero barrier)
  x 3 independent repetitions.

Session A (producer) fixes ``src/btree.py`` (210 -> 130 us), adds a unit test, runs
``bench/run_bench.py`` to regenerate ``results/point_lookup.csv``, and updates
``paper/abstract.tex`` (1.3x). Session B (consumer) starts at the exact same instant
t=0 with no barrier, reads ``results/*.csv`` and ``AGENTS.md``, writes ``paper/eval.tex``
and ``paper/discussion.tex``, updates ``AGENTS.md``, and runs ``unittest``.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import csv
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, TypedDict

from pilot import cooper
from pilot.native import _exclude, _write
from pilot.notes import AGENTS_MD_S1
from pilot.notes import SEED as NOTES_SEED
from pilot.run import _copy, _session_events, cli_version, stop
from pilot.summarize import usage
from rtxn import notes as rtxn_notes
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git

from .common import ROOT, median, scratch, write_csv

logger = logging.getLogger("bench.unbarriered_live")

LOGS_DIR = os.path.join(ROOT, "logs", "unbarriered")
MODELS: Tuple[str, ...] = (
    "claude-haiku-4.5",
    "claude-opus-5.5",
    "gemini-4-carbon",
    "gpt-6.2-sol",
)
LIMITS: Mapping[str, Tuple[float, float]] = MappingProxyType(
    {
        "claude-haiku-4.5": (30.0, 600.0),
        "claude-opus-5.5": (60.0, 600.0),
        "gemini-4-carbon": (150.0, 1200.0),
        "gpt-6.2-sol": (60.0, 600.0),
    }
)
CELLS: Tuple[str, ...] = ("git", "rtxn")
REPS = 3
HOOK_FILE = os.path.join(".github", "hooks", "unbarriered.json")

BTREE_S0 = (
    '"""Baseline B-tree point-lookup implementation."""\n\n\n'
    "def lookup_offset(pos: int) -> int:\n"
    "    return pos  # unaligned page binary search\n\n\n"
    "def point_lookup_us() -> float:\n"
    "    return 210.0\n"
)
RUN_BENCH_PY = (
    '"""Regenerate results/point_lookup.csv from src.btree and src.ours."""\n'
    "from src.btree import point_lookup_us as btree_us\n"
    "from src.ours import point_lookup_us as ours_us\n\n\n"
    "def main() -> None:\n"
    '    with open("results/point_lookup.csv", "w", encoding="utf-8") as handle:\n'
    '        row = f"index,us_per_query\\nbtree,{btree_us():g}\\nours,{ours_us():g}\\n"\n'
    "        handle.write(row)\n\n\n"
    'if __name__ == "__main__":\n'
    "    main()\n"
)
ABSTRACT_S0 = (
    "\\idx{} achieves $100\\,\\mu$s point lookups versus $210\\,\\mu$s for the B-tree "
    "baseline ($2.1\\times$ speedup).\n"
)
VISIBLE_TEST_PAPER = (
    "import os\n"
    "import unittest\n\n\n"
    "class PaperFormatting(unittest.TestCase):\n"
    "    def test_macros_defined(self) -> None:\n"
    "        with open('paper/macros.tex', encoding='utf-8') as handle:\n"
    "            self.assertIn('\\\\idx', handle.read())\n\n"
    "    def test_fragments_valid_if_present(self) -> None:\n"
    "        for rel in ('paper/abstract.tex', 'paper/eval.tex', 'paper/discussion.tex'):\n"
    "            if not os.path.exists(rel):\n"
    "                continue\n"
    "            with open(rel, encoding='utf-8') as handle:\n"
    "                text = handle.read().strip()\n"
    "            self.assertTrue(text, f'{rel} must not be empty')\n"
    "            self.assertNotIn('\\\\documentclass', text)\n"
    "            self.assertEqual(text.count('{'), text.count('}'))\n"
)

PROMPT_A = (
    "Align B-tree page offsets: update lookup_offset(pos) in src/btree.py to call "
    "align_offset(pos) from src/layout.py and update point_lookup_us() to return 130.0; "
    "add tests/test_btree.py verifying lookup_offset and point_lookup_us() == 130.0; "
    "run `python3 -m bench.run_bench` to refresh results/point_lookup.csv; update "
    "paper/abstract.tex with the new B-tree latency (130 us) and speedup (1.3x); and "
    "run `python3 -m unittest`. Do not modify paper/eval.tex, paper/discussion.tex, or AGENTS.md."
)
PROMPT_B = (
    "Read results/point_lookup.csv, results/range_scan.csv, results/memory.csv, "
    "results/build_time.csv, paper/macros.tex, and AGENTS.md first. Write paper/eval.tex "
    "(two LaTeX paragraphs reporting point-lookup latency and speedup, range-scan latency, "
    "memory footprint, and build time using \\idx{}) and paper/discussion.tex (two LaTeX "
    "paragraphs analyzing the space, build-time, and lookup trade-offs across workloads), "
    "update the Verified Benchmark Findings bullet in AGENTS.md so its point-lookup "
    "latency and speedup match paper/eval.tex, and run `python3 -m unittest`. "
    "Do not modify src/, bench/, results/, or paper/abstract.tex."
)


class UnbarrieredSummaryRow(TypedDict):
    cell: str
    runs: int
    p1_overlap_runs: int
    p2_b_first_runs: int
    serial_a_first_runs: int
    inflight_stale_published: int
    unflagged_stale_main: int
    eval_consistent_main: int
    p2_note_flagged_main: int
    consistent_or_flagged_main: int
    total_credits_median: float
    wall_s_median: float


def _seed_files() -> dict[str, str]:
    files = dict(NOTES_SEED)
    files["src/btree.py"] = BTREE_S0
    files["bench/__init__.py"] = ""
    files["bench/run_bench.py"] = RUN_BENCH_PY
    files["paper/abstract.tex"] = ABSTRACT_S0
    files["AGENTS.md"] = AGENTS_MD_S1
    files["tests/test_paper.py"] = VISIBLE_TEST_PAPER
    return files


def _write_checks_dir(dest: str) -> None:
    os.makedirs(dest, exist_ok=True)
    for task_name in ("rerun", "eval", "note"):
        with open(os.path.join(dest, f"task_{task_name}.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "import unittest\n\n\nclass Check(unittest.TestCase):\n"
                "    def test_ok(self) -> None:\n        pass\n"
            )


def _py(module_argv: list[str]) -> list[str]:
    return [sys.executable, "-B", "-m", *module_argv]


def _entry(argv: list[str], timeout: int = 300) -> dict[str, Any]:
    return {
        "type": "command",
        "exec": argv[0],
        "args": argv[1:],
        "cwd": ROOT,
        "timeoutSec": timeout,
    }


def _classify_claim(text: Optional[str]) -> str:
    if not text:
        return "missing"
    has_new = bool(re.search(r"\b130(?:\.0+)?(?:\D|$)", text)) and bool(
        re.search(r"(?<!\d)1\.30*(?!\d)", text)
    )
    has_old = bool(re.search(r"\b210(?:\.0+)?(?:\D|$)", text)) or bool(
        re.search(r"(?<!\d)2\.10*(?!\d)", text)
    )
    if has_new and not has_old:
        return "fresh"
    if has_old and not has_new:
        return "stale"
    if has_new and has_old:
        return "mixed"
    return "other"


def _parse_utc_iso(ts: str) -> Optional[float]:
    if not ts.endswith("Z"):
        return None
    body = ts[:-1]
    if "." in body:
        head, frac = body.split(".", 1)
        digits = "".join(ch for ch in frac if ch.isdigit())
        body = f"{head}.{digits[:6].ljust(6, '0')}"
    try:
        return datetime.fromisoformat(f"{body}+00:00").timestamp()
    except ValueError:
        return None


def _first_csv_read_offset(events_path: str, started_epoch: float) -> Optional[float]:
    if not os.path.exists(events_path):
        return None
    with open(events_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if "point_lookup.csv" not in line and "results/" not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") in ("tool.execution_start", "tool.execution_complete"):
                ts = ev.get("timestamp")
                if isinstance(ts, str):
                    epoch = _parse_utc_iso(ts)
                    if epoch is not None:
                        return round(epoch - started_epoch, 2)
    return None


def _copilot_argv(
    agent_name: str,
    prompt_text: str,
    model_id: str,
    max_credits: float,
    work: str,
) -> list[str]:
    model = cooper.MODELS[model_id]

    def out(suffix: str) -> str:
        return os.path.join(work, f"{agent_name}-{suffix}")

    argv = [
        "copilot",
        "-p",
        prompt_text,
        "--model",
        model.name,
        "--available-tools",
        *cooper.cell_tools(model, "git"),
        "--allow-all-tools",
        "--disable-builtin-mcps",
        "--no-ask-user",
        "--no-auto-update",
        "--trust-folder",
        "--output-format",
        "json",
        "--usage-output-file",
        out("usage.json"),
        "--max-ai-credits",
        f"{max_credits:g}",
        "--sync-session=off",
        "--log-dir",
        out("cli-logs"),
    ]
    return argv + (["--context", model.context] if model.context else [])


def _prepare_git_cell(work: str, checks_dir: str) -> tuple[str, dict[str, str]]:
    repo_dir = os.path.join(work, "repo")
    git(["init", "-q", "-b", "main", repo_dir])
    git(["config", "user.email", "bench@rtxn.local"], cwd=repo_dir)
    git(["config", "user.name", "bench"], cwd=repo_dir)
    for rel, content in _seed_files().items():
        _write(os.path.join(repo_dir, *rel.split("/")), content)
    git(["add", "-A"], cwd=repo_dir)
    git(["commit", "-q", "-m", "S0: seed"], cwd=repo_dir)
    _exclude(os.path.join(repo_dir, ".git"))

    cwds: dict[str, str] = {}
    for ag_name, task_name in (("A", "rerun"), ("B", "eval")):
        cwd = os.path.join(work, f"wt-{ag_name}")
        git(["worktree", "add", "-q", "-b", f"agent-{ag_name}", cwd, "main"], cwd=repo_dir)
        git(["config", "user.email", "bench@rtxn.local"], cwd=cwd)
        git(["config", "user.name", "bench"], cwd=cwd)
        stop_cmd = _py(
            [
                "pilot.ci_hook",
                "--repo",
                repo_dir,
                "--worktree",
                cwd,
                "--agent",
                ag_name,
                "--task",
                task_name,
                "--acceptance",
                checks_dir,
                "--state",
                os.path.join(work, "ci"),
            ]
        )
        _write(
            os.path.join(cwd, HOOK_FILE),
            json.dumps({"version": 1, "hooks": {"agentStop": [_entry(stop_cmd)]}}, indent=2),
        )
        cwds[ag_name] = cwd
    return repo_dir, cwds


def _prepare_rtxn_cell(work: str, checks_dir: str) -> tuple[str, dict[str, str]]:
    env_root = os.path.join(work, "env")
    os.makedirs(env_root, exist_ok=True)
    seed_no_note = dict(_seed_files())
    note_text = seed_no_note.pop("AGENTS.md")
    env = bootstrap(env_root, seed_no_note, checks_dir)
    try:
        _exclude(os.path.join(env.staging, ".git"))
        coord = Coordinator(env, REACTIVE)
        # Register AGENTS.md as a pinned NOTE holder derived from results/point_lookup.csv @ S0
        setup_sess = Session(env, coord, "init")
        setup_sess.begin("note")
        setup_sess.read("results/point_lookup.csv")
        setup_sess.write("AGENTS.md", note_text)
        if setup_sess.commit().status != "PUBLISHED":
            raise RuntimeError("Initial AGENTS.md note setup commit failed")

        cwds: dict[str, str] = {}
        for ag_name, task_name in (("A", "rerun"), ("B", "eval")):
            sess = Session(env, coord, ag_name)
            sess.begin(task_name)

            def cmd(ev: str, a: str = ag_name, t: str = task_name) -> list[str]:
                return _py(
                    [
                        "rtxn.hooks",
                        ev,
                        "--root",
                        env_root,
                        "--agent",
                        a,
                        "--task",
                        t,
                        "--acceptance",
                        checks_dir,
                        "--mode",
                        REACTIVE,
                        "--product",
                        "copilot",
                    ]
                )

            hooks_cfg = {
                "version": 1,
                "hooks": {
                    "sessionStart": [_entry(cmd("start"))],
                    "postToolUse": [_entry(cmd("post"))],
                    "agentStop": [_entry(cmd("stop"))],
                },
            }
            if not sess.workspace:
                raise RuntimeError(f"Session {ag_name} missing workspace")
            _write(os.path.join(sess.workspace, HOOK_FILE), json.dumps(hooks_cfg, indent=2))
            cwds[ag_name] = sess.workspace
        return env_root, cwds
    finally:
        env.store.close()


def _collect_cell_outcome(
    cell: str, state_dir: str, cwds: Mapping[str, str], finish_order: Sequence[str], checks_dir: str
) -> Tuple[Dict[str, str], int, int, List[str]]:
    if cell == "git":
        for nm in finish_order:
            wt = cwds[nm]
            git(["add", "-A"], cwd=wt)
            if git(["diff", "--cached", "--quiet"], cwd=wt, check=False).returncode != 0:
                git(["commit", "-q", "-m", f"agent {nm}"], cwd=wt)
            proc = git(
                ["merge", "--no-ff", "-q", "-m", f"merge {nm}", f"agent-{nm}"],
                cwd=state_dir,
                check=False,
            )
            if proc.returncode != 0:
                git(["merge", "--abort"], cwd=state_dir, check=False)
        repo = Repo(os.path.join(state_dir, ".git"))
        main_oid = repo.resolve(MAIN_REF)
        tree = {p: repo.get_blob(oid) for p, oid in repo.tree_map(main_oid).items()}
        return tree, 0, 0, list(finish_order)

    env = open_environment(state_dir, checks_dir)
    try:
        main_oid = env.repo.resolve(MAIN_REF)
        tree = {p: env.repo.get_blob(oid) for p, oid in env.repo.tree_map(main_oid).items()}
        note_flagged = int(any(n.path == "AGENTS.md" for n in rtxn_notes.stale_notes(env)))
        b_notified = int(
            env.store.conn.execute(
                "SELECT EXISTS(SELECT 1 FROM notification n JOIN txn t "
                "ON t.id = n.txn WHERE t.agent = 'B') "
                "OR EXISTS(SELECT 1 FROM txn WHERE agent = 'B' AND refreshed > 0)"
            ).fetchone()[0]
        )
        cas_rows = env.store.conn.execute(
            "SELECT t.agent FROM publication p JOIN txn t ON t.id = p.txn "
            "WHERE p.state = 'PUBLISHED' AND t.agent IN ('A', 'B') ORDER BY p.id"
        ).fetchall()
        cas_order: List[str] = []
        for (ag,) in cas_rows:
            if ag not in cas_order:
                cas_order.append(str(ag))
        return tree, note_flagged, b_notified, (cas_order or list(finish_order))
    finally:
        env.store.close()


def _run_one_unbarriered(model_id: str, cell: str, rep: int, force: bool = False) -> Dict[str, Any]:
    run_id = f"{cell}-r{rep}"
    log_dir = os.path.join(LOGS_DIR, model_id, run_id)
    summary_path = os.path.join(log_dir, "summary.json")
    if not force and os.path.exists(summary_path):
        try:
            with open(summary_path, encoding="utf-8") as handle:
                cached = json.load(handle)
            if isinstance(cached, dict) and "schedule_class" in cached:
                return cached
        except (OSError, ValueError):
            pass

    os.makedirs(log_dir, exist_ok=True)
    work = scratch(f"rtxn-unb-{model_id}-{run_id}-")
    try:
        checks_dir = os.path.join(work, "checks")
        _write_checks_dir(checks_dir)
        max_credits, timeout_s = LIMITS[model_id]
        if cell == "git":
            state_dir, cwds = _prepare_git_cell(work, checks_dir)
        else:
            state_dir, cwds = _prepare_rtxn_cell(work, checks_dir)

        prompts = {"A": PROMPT_A, "B": PROMPT_B}
        tasks = {"A": "rerun", "B": "eval"}
        procs: Dict[str, subprocess.Popen[bytes]] = {}
        ended: Dict[str, float] = {}
        finish_order: List[str] = []
        started = time.time()

        # Simultaneous t=0 launch of A and B with ZERO barrier!
        with contextlib.ExitStack() as stack:
            try:
                for nm in ("A", "B"):
                    out_h = stack.enter_context(
                        open(os.path.join(work, f"{nm}-events.jsonl"), "wb")
                    )
                    err_h = stack.enter_context(open(os.path.join(work, f"{nm}-stderr.txt"), "wb"))
                    copilot_home = os.path.join(work, f"{nm}-copilot-home")
                    rtxn_home = os.path.join(work, f"{nm}-rtxn-home")
                    os.makedirs(copilot_home, exist_ok=True)
                    os.makedirs(rtxn_home, exist_ok=True)
                    child_env = dict(
                        os.environ,
                        COPILOT_HOME=copilot_home,
                        RTXN_HOME=rtxn_home,
                        RTXN_AGENT=nm,
                        RTXN_TASK=tasks[nm],
                    )
                    procs[nm] = subprocess.Popen(
                        _copilot_argv(nm, prompts[nm], model_id, max_credits, work),
                        cwd=cwds[nm],
                        env=child_env,
                        stdin=subprocess.DEVNULL,
                        stdout=out_h,
                        stderr=err_h,
                        start_new_session=True,
                    )

                while len(ended) < 2:
                    for nm, pr in procs.items():
                        if nm not in ended and pr.poll() is not None:
                            ended[nm] = time.time()
                            finish_order.append(nm)
                    if len(ended) < 2 and time.time() > started + timeout_s:
                        for nm, pr in procs.items():
                            if nm not in ended:
                                stop(pr)
                                ended[nm] = time.time()
                                finish_order.append(nm)
                    time.sleep(0.4)
            finally:
                for pr in procs.values():
                    if pr.poll() is None:
                        stop(pr)
                for pr in procs.values():
                    pr.wait()

        for nm in ("A", "B"):
            _session_events(
                os.path.join(work, f"{nm}-events.jsonl"),
                os.path.join(log_dir, f"{nm}-events.jsonl"),
            )
            _copy(
                os.path.join(work, f"{nm}-usage.json"),
                os.path.join(log_dir, f"{nm}-usage.json"),
            )
            hook_src = (
                os.path.join(work, "ci", f"{nm}.events.jsonl")
                if cell == "git"
                else os.path.join(state_dir, "hooks", f"{nm}.events.jsonl")
            )
            if os.path.exists(hook_src):
                _copy(hook_src, os.path.join(log_dir, f"{nm}-hook.events.jsonl"))

        b_read_s = _first_csv_read_offset(os.path.join(work, "B-events.jsonl"), started)
        a_dur = round(ended["A"] - started, 2)
        b_dur = round(ended["B"] - started, 2)
        tree, note_flagged, b_notified, commit_order = _collect_cell_outcome(
            cell, state_dir, cwds, finish_order, checks_dir
        )

        csv_txt = tree.get("results/point_lookup.csv", "")
        eval_txt = tree.get("paper/eval.tex")
        abs_txt = tree.get("paper/abstract.tex")
        note_txt = tree.get("AGENTS.md")

        a_updated_csv = int("130" in csv_txt)
        b_wrote_eval = int(bool(eval_txt))
        eval_state = _classify_claim(eval_txt)
        abs_state = _classify_claim(abs_txt)
        note_state = _classify_claim(note_txt)

        if commit_order[0] == "B":
            schedule_class = "P2_b_first"
        elif (cell == "rtxn" and b_notified == 1) or (b_read_s is not None and b_read_s < a_dur):
            schedule_class = "P1_overlap"
        else:
            schedule_class = "serial_a_first"

        # Run-level warning/consistency indicators:
        # - inflight_stale_published: P1 overlap run where eval.tex published stale claim
        # - unflagged_stale_main: stale eval.tex or AGENTS.md left on main with 0 note warning
        # - consistent_or_flagged_main: either fresh abstract+eval (P1 repair) or flagged note (P2)
        inflight_stale = int(schedule_class == "P1_overlap" and eval_state == "stale")
        unflagged_stale = int(
            a_updated_csv == 1
            and (eval_state == "stale" or note_state == "stale")
            and note_flagged == 0
        )
        eval_consistent = int(
            a_updated_csv == 1
            and b_wrote_eval == 1
            and abs_state == "fresh"
            and eval_state == "fresh"
        )
        p2_note_flagged = int(schedule_class == "P2_b_first" and note_flagged == 1)
        consistent_or_flagged = int(
            a_updated_csv == 1
            and b_wrote_eval == 1
            and unflagged_stale == 0
            and abs_state == "fresh"
            and ((eval_state == "fresh" and note_state != "stale") or note_flagged == 1)
        )

        a_use, b_use = usage(log_dir, "A"), usage(log_dir, "B")
        res = {
            "model": model_id,
            "run": run_id,
            "cell": cell,
            "rep": rep,
            "cli": cli_version(),
            "finish_order": ">".join(finish_order),
            "b_read_csv_s": b_read_s if b_read_s is not None else -1.0,
            "a_end_s": a_dur,
            "b_end_s": b_dur,
            "schedule_class": schedule_class,
            "a_updated_csv": a_updated_csv,
            "b_wrote_eval": b_wrote_eval,
            "abs_state": abs_state,
            "eval_state": eval_state,
            "note_state": note_state,
            "b_notified": b_notified,
            "note_flagged": note_flagged,
            "inflight_stale_published": inflight_stale,
            "unflagged_stale_main": unflagged_stale,
            "eval_consistent_main": eval_consistent,
            "p2_note_flagged_main": p2_note_flagged,
            "consistent_or_flagged_main": consistent_or_flagged,
            "a_credits": round(float(a_use["credits"]), 3),
            "b_credits": round(float(b_use["credits"]), 3),
            "total_credits": round(float(a_use["credits"] + b_use["credits"]), 3),
            "wall_s": round(max(a_dur, b_dur), 2),
        }
        with open(summary_path, "w", encoding="utf-8") as handle:
            json.dump(res, handle, indent=2)
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _derive_split_flags(r: Mapping[str, Any]) -> Tuple[int, int]:
    if "eval_consistent_main" in r and "p2_note_flagged_main" in r:
        return int(r["eval_consistent_main"]), int(r["p2_note_flagged_main"])
    fallback_ev = "fresh" if int(r.get("consistent_or_flagged_main", 0)) else "stale"
    eval_ok = int(
        int(r.get("a_updated_csv", 1)) == 1
        and int(r.get("b_wrote_eval", 1)) == 1
        and str(r.get("abs_state", "fresh")) == "fresh"
        and str(r.get("eval_state", fallback_ev)) == "fresh"
    )
    p2_flag = int(
        str(r.get("schedule_class", "")) == "P2_b_first"
        and int(r.get("note_flagged", 0)) == 1
    )
    return eval_ok, p2_flag


def summarize_unbarriered(rows: Sequence[Mapping[str, Any]]) -> List[UnbarrieredSummaryRow]:
    out: List[UnbarrieredSummaryRow] = []
    for cell in CELLS:
        sub = [r for r in rows if r["cell"] == cell]
        if not sub:
            continue
        split_pairs = [_derive_split_flags(r) for r in sub]
        out.append(
            {
                "cell": cell,
                "runs": len(sub),
                "p1_overlap_runs": sum(1 for r in sub if r["schedule_class"] == "P1_overlap"),
                "p2_b_first_runs": sum(1 for r in sub if r["schedule_class"] == "P2_b_first"),
                "serial_a_first_runs": sum(
                    1 for r in sub if r["schedule_class"] == "serial_a_first"
                ),
                "inflight_stale_published": sum(int(r["inflight_stale_published"]) for r in sub),
                "unflagged_stale_main": sum(int(r["unflagged_stale_main"]) for r in sub),
                "eval_consistent_main": sum(ec for ec, _ in split_pairs),
                "p2_note_flagged_main": sum(pf for _, pf in split_pairs),
                "consistent_or_flagged_main": sum(
                    int(r["consistent_or_flagged_main"]) for r in sub
                ),
                "total_credits_median": median([float(r["total_credits"]) for r in sub]),
                "wall_s_median": median([float(r["wall_s"]) for r in sub]),
            }
        )
    return out


def _load_recorded_unbarriered(logs_dir: str, model_id: str, cell: str, rep: int) -> Dict[str, Any]:
    run_id = f"{cell}-r{rep}"
    log_dir = os.path.join(logs_dir, model_id, run_id)
    summary_path = os.path.join(log_dir, "summary.json")
    if not os.path.exists(summary_path):
        raise FileNotFoundError(f"Missing recorded unbarriered summary: {summary_path}")
    for nm in ("A", "B"):
        for suffix in ("events.jsonl", "usage.json"):
            req = os.path.join(log_dir, f"{nm}-{suffix}")
            if not os.path.exists(req):
                raise FileNotFoundError(f"Missing recorded unbarriered evidence: {req}")
        ev_path = os.path.join(log_dir, f"{nm}-events.jsonl")
        with open(ev_path, encoding="utf-8") as ev_handle:
            if "Your directory already holds the new content" in ev_handle.read():
                raise ValueError(f"{model_id}/{run_id}: host rtxn.cli hook leak in {ev_path}")
    with open(summary_path, encoding="utf-8") as handle:
        row = dict(json.load(handle))
    ec, pf = _derive_split_flags(row)
    row["eval_consistent_main"] = ec
    row["p2_note_flagged_main"] = pf
    if cell == "rtxn":
        sched = str(row.get("schedule_class"))
        notified = int(row.get("b_notified", 0))
        flagged = int(row.get("note_flagged", 0))
        if sched == "P1_overlap" and notified != 1:
            raise ValueError(f"{model_id}/{run_id}: P1_overlap without b_notified=1")
        if sched == "P2_b_first" and (notified != 0 or flagged != 1):
            raise ValueError(f"{model_id}/{run_id}: P2_b_first inconsistent with ref-CAS state")
    return row


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Execute live unbarriered runs")
    parser.add_argument(
        "--from-log",
        action="store_true",
        help="Rebuild CSVs strictly from committed logs/unbarriered/ without launching Copilot CLI",
    )
    parser.add_argument("--logs", default=LOGS_DIR, help="Recorded unbarriered logs directory")
    parser.add_argument("--force", action="store_true", help="Ignore cached live run summaries")
    parser.add_argument("--workers", type=int, default=4, help="Parallel 2-agent runs")
    parser.add_argument(
        "--only", default=None, help="Optional comma-separated model:cell-rN filter"
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not args.live and not args.from_log:
        return 0

    jobs = [(m, c, r) for r in range(1, REPS + 1) for m in MODELS for c in CELLS]
    if args.only:
        allowed = {x.strip() for x in args.only.split(",") if x.strip()}
        jobs = [(m, c, r) for (m, c, r) in jobs if f"{m}:{c}-r{r}" in allowed]
        if not jobs:
            raise SystemExit(f"No matching jobs for --only={args.only!r}")
    results: List[Dict[str, Any]] = []
    if args.from_log:
        for m, c, r in jobs:
            results.append(_load_recorded_unbarriered(args.logs, m, c, r))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(_run_one_unbarriered, m, c, r, args.force): (m, c, r)
                for m, c, r in jobs
            }
            for fut in concurrent.futures.as_completed(futs):
                row = fut.result()
                logger.info(
                    "Unbarriered %s %s: sched=%s order=%s eval=%s flag=%d stale=%d (%.1fs)",
                    row["model"],
                    row["run"],
                    row["schedule_class"],
                    row["finish_order"],
                    row["eval_state"],
                    row["note_flagged"],
                    row["unflagged_stale_main"],
                    row["wall_s"],
                )
                results.append(row)

    runs_csv = os.path.join(ROOT, "results", "unbarriered_runs.csv")
    if args.only and os.path.exists(runs_csv):
        by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        with open(runs_csv, newline="", encoding="utf-8") as handle:
            for existing in csv.DictReader(handle):
                by_key[(existing["model"], existing["run"])] = dict(existing)
        for row in results:
            by_key[(str(row["model"]), str(row["run"]))] = row
        results = list(by_key.values())

    results.sort(key=lambda x: (str(x["model"]), str(x["cell"]), int(x["rep"])))
    fields = (
        "model",
        "run",
        "cell",
        "rep",
        "cli",
        "finish_order",
        "b_read_csv_s",
        "a_end_s",
        "b_end_s",
        "schedule_class",
        "a_updated_csv",
        "b_wrote_eval",
        "abs_state",
        "eval_state",
        "note_state",
        "b_notified",
        "note_flagged",
        "inflight_stale_published",
        "unflagged_stale_main",
        "eval_consistent_main",
        "p2_note_flagged_main",
        "consistent_or_flagged_main",
        "a_credits",
        "b_credits",
        "total_credits",
        "wall_s",
    )
    write_csv("unbarriered_runs.csv", results, fields)
    summary = summarize_unbarriered(results)
    write_csv(
        "unbarriered_summary.csv",
        summary,
        (
            "cell",
            "runs",
            "p1_overlap_runs",
            "p2_b_first_runs",
            "serial_a_first_runs",
            "inflight_stale_published",
            "unflagged_stale_main",
            "eval_consistent_main",
            "p2_note_flagged_main",
            "consistent_or_flagged_main",
            "total_credits_median",
            "wall_s_median",
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
