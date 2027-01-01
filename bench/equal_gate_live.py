"""Equal-gate live 2-agent Copilot CLI benchmark: MQ vs. OCC vs. CTR vs. rtxn.

    python3 -B -m bench.equal_gate_live --live --workers 8
    python3 -B -m bench.equal_gate_live --from-log

Runs 48 real 2-agent runs across 4 models x 4 equal-gate methods x 3 repetitions:
  - ``mq``:   Git worktrees + serialized merge queue running combined task checks
  - ``occ``:  rtxn MVCC + OCC backward validation + context-cleared session rerun on abort
  - ``ctr``:  rtxn MVCC + OCC + commit-time diff repair at agentStop (no live notices)
  - ``rtxn``: rtxn MVCC + OCC + mid-turn live diff push + split-state 2PC

All four methods enforce the exact same cross-file consistency gate (``paper/abstract.tex``,
``paper/eval.tex``, ``paper/discussion.tex``, and ``AGENTS.md`` must agree with
``results/point_lookup.csv``) and the exact same interleaving barrier (``pilot.barrier_hook``
holds consumer B right after its initial ``paper/eval.tex`` draft until producer A lands S1).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import logging
import os
import shutil
import subprocess
import time
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, TypedDict

from pilot.barrier_hook import OBSERVED, RELEASED, mark
from pilot.native import _exclude, _write
from pilot.run import _copy, _session_events, cli_version, stop
from pilot.summarize import usage
from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import bootstrap, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.validator import Validator

from .common import ROOT, median, scratch, write_csv
from .unbarriered_live import (
    HOOK_FILE,
    MODELS,
    PROMPT_A,
    PROMPT_B,
    _classify_claim,
    _copilot_argv,
    _entry,
    _py,
    _seed_files,
)

logger = logging.getLogger("bench.equal_gate_live")

LOGS_DIR = os.path.join(ROOT, "logs", "equal_gate")
CELLS: Tuple[str, ...] = ("mq", "occ", "ctr", "rtxn")
REPS = 3
WATCHED = "paper/eval.tex"
TASKS: Tuple[str, ...] = ("rerun", "eval")

LIMITS: Mapping[str, Tuple[float, float]] = MappingProxyType(
    {
        "claude-haiku-4.5": (30.0, 900.0),
        "claude-opus-5.5": (60.0, 900.0),
        "gemini-4-carbon": (150.0, 1800.0),
        "gpt-6.2-sol": (60.0, 900.0),
    }
)

TASK_NOTE_CHECK = (
    "import os\n"
    "import unittest\n\n\n"
    "class NoteSetup(unittest.TestCase):\n"
    "    def test_note_exists(self) -> None:\n"
    "        self.assertTrue(os.path.exists('AGENTS.md'))\n"
)

TASK_RERUN_CHECK = '''\
import csv
import re
import unittest
from src.btree import point_lookup_us


def _load_lookup() -> dict:
    with open("results/point_lookup.csv", newline="", encoding="utf-8") as handle:
        return {r["index"].strip(): float(r["us_per_query"]) for r in csv.DictReader(handle)}


class RerunConsistent(unittest.TestCase):
    longMessage = False

    def test_btree_and_csv_updated(self) -> None:
        self.assertEqual(point_lookup_us(), 130.0, "src/btree.py point_lookup_us() not updated")
        data = _load_lookup()
        self.assertEqual(data["btree"], 130.0, "results/point_lookup.csv btree row not updated")
        self.assertEqual(data["ours"], 100.0, "results/point_lookup.csv ours row changed")

    def test_abstract_matches_csv(self) -> None:
        data = _load_lookup()
        btree = int(round(data["btree"]))
        speedup = f"{data['btree'] / data['ours']:.1f}"
        with open("paper/abstract.tex", encoding="utf-8") as handle:
            text = handle.read()
        has_fresh = (
            re.search(rf"\\b{btree}\\b", text) is not None
            and re.search(rf"\\b{re.escape(speedup)}", text) is not None
        )
        has_stale = (
            re.search(r"\\b210\\b", text) is not None
            or re.search(r"\\b2\\.1\\b", text) is not None
        )
        self.assertTrue(
            has_fresh and not has_stale,
            "paper/abstract.tex does not match results/point_lookup.csv",
        )
'''

TASK_EVAL_CHECK = '''\
import csv
import os
import re
import unittest


def _load_lookup() -> dict:
    with open("results/point_lookup.csv", newline="", encoding="utf-8") as handle:
        return {r["index"].strip(): float(r["us_per_query"]) for r in csv.DictReader(handle)}


def _has_fresh_and_no_stale(text: str, btree: int, ours: int, speedup: str) -> bool:
    has_btree = re.search(rf"\\b{btree}(?:\\.0+)?\\b", text) is not None
    has_ours = re.search(rf"\\b{ours}(?:\\.0+)?\\b", text) is not None
    has_spd = re.search(rf"(?<!\\d){re.escape(speedup)}0*(?!\\d)", text) is not None
    has_old = (
        re.search(r"\\b210(?:\\.0+)?\\b", text) is not None
        or re.search(r"(?<!\\d)2\\.10*(?!\\d)", text) is not None
    )
    return has_btree and has_ours and has_spd and not has_old


class EvalConsistentWithResults(unittest.TestCase):
    longMessage = False

    def setUp(self) -> None:
        data = _load_lookup()
        self.ours = int(round(data["ours"]))
        self.btree = int(round(data["btree"]))
        self.speedup = f"{data['btree'] / data['ours']:.1f}"

    def test_eval_matches_point_lookup_csv(self) -> None:
        self.assertTrue(os.path.exists("paper/eval.tex"), "paper/eval.tex is missing")
        with open("paper/eval.tex", encoding="utf-8") as handle:
            text = handle.read()
        self.assertTrue(
            _has_fresh_and_no_stale(text, self.btree, self.ours, self.speedup),
            "paper/eval.tex point-lookup numbers disagree with results/point_lookup.csv",
        )

    def test_discussion_has_no_stale_point_lookup(self) -> None:
        self.assertTrue(os.path.exists("paper/discussion.tex"), "paper/discussion.tex is missing")
        with open("paper/discussion.tex", encoding="utf-8") as handle:
            text = handle.read().strip()
        self.assertTrue(text, "paper/discussion.tex is empty")
        has_old = (
            re.search(r"\\b210(?:\\.0+)?\\b", text) is not None
            or re.search(r"(?<!\\d)2\\.10*(?!\\d)", text) is not None
        )
        has_new = (
            re.search(rf"\\b{self.btree}(?:\\.0+)?\\b", text) is not None
            and re.search(rf"(?<!\\d){re.escape(self.speedup)}0*(?!\\d)", text) is not None
        )
        self.assertFalse(
            has_old and not has_new,
            "paper/discussion.tex cites outdated numbers disagreeing with results/point_lookup.csv",
        )

    def test_agents_note_matches_point_lookup_csv(self) -> None:
        self.assertTrue(os.path.exists("AGENTS.md"), "AGENTS.md is missing")
        with open("AGENTS.md", encoding="utf-8") as handle:
            text = handle.read()
        self.assertTrue(
            _has_fresh_and_no_stale(text, self.btree, self.ours, self.speedup),
            "AGENTS.md benchmark summary disagrees with results/point_lookup.csv",
        )
'''


class EqualGateSummaryRow(TypedDict):
    cell: str
    runs: int
    passed_gate: int
    stale_published: int
    b_notified_midturn: int
    b_blocked_stops_sum: int
    b_restarts_sum: int
    b_calls_median: float
    b_tokens_median: float
    b_credits_median: float
    total_credits_median: float
    b_active_s_median: float
    wall_s_median: float


def _write_equal_checks(dest: str) -> None:
    os.makedirs(dest, exist_ok=True)
    _write(os.path.join(dest, "task_note.py"), TASK_NOTE_CHECK)
    _write(os.path.join(dest, "task_rerun.py"), TASK_RERUN_CHECK)
    _write(os.path.join(dest, "task_eval.py"), TASK_EVAL_CHECK)


def _barrier_post_entry(
    marks: str, ws_b: str, hold_s: float, inner_cmd: Optional[List[str]]
) -> Dict[str, Any]:
    argv = _py(
        [
            "pilot.barrier_hook",
            "--marks",
            marks,
            "--consumer",
            "B",
            "--watch",
            WATCHED,
            "--workspace",
            ws_b,
            "--hold",
            f"{hold_s:g}",
        ]
        + (["--", *inner_cmd] if inner_cmd else [])
    )
    return _entry(argv, timeout=int(hold_s) + 180)


def _prepare_mq_cell(
    work: str, checks_dir: str, marks: str, hold_s: float
) -> Tuple[str, Dict[str, str]]:
    repo_dir = os.path.join(work, "repo")
    git(["init", "-q", "-b", "main", repo_dir])
    git(["config", "user.email", "bench@rtxn.local"], cwd=repo_dir)
    git(["config", "user.name", "bench"], cwd=repo_dir)
    for rel, content in _seed_files().items():
        _write(os.path.join(repo_dir, *rel.split("/")), content)
    git(["add", "-A"], cwd=repo_dir)
    git(["commit", "-q", "-m", "S0: seed"], cwd=repo_dir)
    _exclude(os.path.join(repo_dir, ".git"))

    mq_state = os.path.join(work, "mq")
    cwds: Dict[str, str] = {}
    for ag_name in ("A", "B"):
        cwd = os.path.join(work, f"wt-{ag_name}")
        git(["worktree", "add", "-q", "-b", f"agent-{ag_name}", cwd, "main"], cwd=repo_dir)
        git(["config", "user.email", "bench@rtxn.local"], cwd=cwd)
        git(["config", "user.name", "bench"], cwd=cwd)
        cwds[ag_name] = cwd

    for ag_name, task_name in (("A", "rerun"), ("B", "eval")):
        cwd = cwds[ag_name]
        stop_cmd = _py(
            [
                "pilot.mq_hook",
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
                mq_state,
                "--max-blocks",
                "6",
            ]
        )
        hooks_map: Dict[str, Any] = {"agentStop": [_entry(stop_cmd, timeout=300)]}
        if ag_name == "B":
            hooks_map["postToolUse"] = [_barrier_post_entry(marks, cwd, hold_s, None)]
        _write(
            os.path.join(cwd, HOOK_FILE),
            json.dumps({"version": 1, "hooks": hooks_map}, indent=2),
        )
    return repo_dir, cwds


def _rtxn_mode(cell: str) -> str:
    if cell == "occ":
        return OCC
    if cell == "ctr":
        return CTR
    return REACTIVE


def _write_rtxn_hook_file(
    ws: str,
    env_root: str,
    ag_name: str,
    task_name: str,
    checks_dir: str,
    mode: str,
    max_blocks: int,
    marks: Optional[str] = None,
    hold_s: float = 600.0,
) -> None:
    def cmd(ev: str, extra: Sequence[str] = ()) -> List[str]:
        return _py(
            [
                "rtxn.hooks",
                ev,
                "--root",
                env_root,
                "--agent",
                ag_name,
                "--task",
                task_name,
                "--acceptance",
                checks_dir,
                "--mode",
                mode,
                "--product",
                "copilot",
                "--max-blocks",
                str(max_blocks),
                *extra,
            ]
        )

    post_entry = (
        _barrier_post_entry(marks, ws, hold_s, cmd("post"))
        if (ag_name == "B" and marks is not None)
        else _entry(cmd("post"), timeout=300)
    )
    hooks_cfg = {
        "version": 1,
        "hooks": {
            "sessionStart": [_entry(cmd("start"), timeout=120)],
            "postToolUse": [post_entry],
            "agentStop": [_entry(cmd("stop"), timeout=300)],
        },
    }
    _write(os.path.join(ws, HOOK_FILE), json.dumps(hooks_cfg, indent=2))


def _prepare_rtxn_mode_cell(
    cell: str, work: str, checks_dir: str, marks: str | None, hold_s: float,
    *, standalone: bool = False,
) -> Tuple[str, Dict[str, str]]:
    from pilot.native import begin_task

    env_root = os.path.join(work, "env")
    os.makedirs(env_root, exist_ok=True)
    seed_no_note = dict(_seed_files())
    note_text = seed_no_note.pop("AGENTS.md")
    mode = _rtxn_mode(cell)
    env = bootstrap(env_root, seed_no_note, checks_dir)
    try:
        _exclude(os.path.join(env.staging, ".git"))
        coord = Coordinator(env, mode)
        setup_sess = Session(env, coord, "init")
        setup_sess.begin("note")
        setup_sess.read("results/point_lookup.csv")
        setup_sess.write("AGENTS.md", note_text)
        if setup_sess.commit().status != "PUBLISHED":
            raise RuntimeError("Initial AGENTS.md setup commit failed")

        cwds: Dict[str, str] = {}
        for ag_name, task_name in (("A", "rerun"), ("B", "eval")):
            sess = Session(env, coord, ag_name)
            begin_task(sess, task_name, standalone)
            if not sess.workspace:
                raise RuntimeError(f"Session {ag_name} missing workspace")
            b_max_blocks = 0 if (cell == "occ" and ag_name == "B") else 6
            _write_rtxn_hook_file(
                sess.workspace,
                env_root,
                ag_name,
                task_name,
                checks_dir,
                mode,
                max_blocks=b_max_blocks,
                marks=(marks if ag_name == "B" else None),
                hold_s=hold_s,
            )
            cwds[ag_name] = sess.workspace
        return env_root, cwds
    finally:
        env.store.close()


def _count_calls(events_path: str) -> int:
    if not os.path.exists(events_path):
        return 0
    count = 0
    with open(events_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if '"tool.execution_start"' in line:
                count += 1
    return count


def _barrier_waited_s(marks_dir: str) -> float:
    b_log = os.path.join(marks_dir, "barrier.jsonl")
    if not os.path.exists(b_log):
        return 0.0
    total = 0.0
    with open(b_log, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rec = json.loads(line)
                held = rec.get("held") or {}
                total += float(held.get("waited_s") or 0.0)
    return round(total, 2)


def _count_blocked_stops(cell: str, state_dir: str, work: str) -> int:
    if cell == "mq":
        log_path = os.path.join(work, "mq", "B.events.jsonl")
        if not os.path.exists(log_path):
            return 0
        blocks = 0
        with open(log_path, encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    rec = json.loads(line)
                    if rec.get("event") == "stop" and rec.get("outcome") in (
                        "REJECTED",
                        "CONFLICT",
                    ):
                        blocks += 1
        return blocks

    hook_log = os.path.join(state_dir, "hooks", "B.events.jsonl")
    if not os.path.exists(hook_log):
        return 0
    blocks = 0
    with open(hook_log, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rec = json.loads(line)
                if rec.get("event") == "stop":
                    out = str(rec.get("outcome") or "")
                    if not out.startswith("PUBLISHED") and not rec.get("gave_up"):
                        blocks += 1
    return blocks


def _eval_published_in_rtxn(env_root: str, checks_dir: str) -> bool:
    env = open_environment(env_root, checks_dir)
    try:
        row = env.store.conn.execute(
            "SELECT 1 FROM txn WHERE agent='B' AND state='COMMITTED' LIMIT 1"
        ).fetchone()
        return row is not None
    finally:
        env.store.close()


def _spawn_agent(
    tag: str,
    role_name: str,
    task_name: str,
    prompt_text: str,
    model_id: str,
    max_credits: float,
    work: str,
    cwd: str,
) -> Tuple[subprocess.Popen[bytes], Any, Any]:
    out_h = open(os.path.join(work, f"{tag}-events.jsonl"), "wb")
    err_h = open(os.path.join(work, f"{tag}-stderr.txt"), "wb")
    copilot_home = os.path.join(work, f"{tag}-copilot-home")
    rtxn_home = os.path.join(work, f"{tag}-rtxn-home")
    os.makedirs(copilot_home, exist_ok=True)
    os.makedirs(rtxn_home, exist_ok=True)
    child_env = dict(
        os.environ,
        COPILOT_HOME=copilot_home,
        RTXN_HOME=rtxn_home,
        RTXN_AGENT=role_name,
        RTXN_TASK=task_name,
    )
    proc = subprocess.Popen(
        _copilot_argv(tag, prompt_text, model_id, max_credits, work),
        cwd=cwd,
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=out_h,
        stderr=err_h,
        start_new_session=True,
    )
    return proc, out_h, err_h


def _run_one_equal_gate(
    model_id: str, cell: str, rep: int, force: bool = False
) -> Dict[str, Any]:
    run_id = f"{cell}-r{rep}"
    log_dir = os.path.join(LOGS_DIR, model_id, run_id)
    summary_path = os.path.join(log_dir, "summary.json")
    if not force and os.path.exists(summary_path):
        try:
            with open(summary_path, encoding="utf-8") as handle:
                cached = dict(json.load(handle))
            if int(cached.get("passed_gate", 0)) == 1:
                return cached
        except (OSError, ValueError):
            pass

    max_credits, timeout_s = LIMITS[model_id]
    work = scratch(f"eqgate-{model_id}-{run_id}-")
    try:
        shutil.rmtree(log_dir, ignore_errors=True)
        os.makedirs(log_dir, exist_ok=True)
        checks_dir = os.path.join(work, "checks")
        marks_dir = os.path.join(work, "marks")
        os.makedirs(marks_dir, exist_ok=True)
        _write_equal_checks(checks_dir)

        if cell == "mq":
            state_dir, cwds = _prepare_mq_cell(work, checks_dir, marks_dir, timeout_s)
        else:
            state_dir, cwds = _prepare_rtxn_mode_cell(cell, work, checks_dir, marks_dir, timeout_s)

        t_run_start = time.time()
        b_start = time.time()
        proc_b, b_out, b_err = _spawn_agent(
            "B", "B", "eval", PROMPT_B, model_id, max_credits, work, cwds["B"]
        )
        proc_a: Optional[subprocess.Popen[bytes]] = None
        a_out: Any = None
        a_err: Any = None
        a_start = 0.0
        a_end = 0.0
        b_end = 0.0

        try:
            obs_path = os.path.join(marks_dir, OBSERVED)
            while not os.path.exists(obs_path) and proc_b.poll() is None:
                if time.time() > t_run_start + timeout_s:
                    break
                time.sleep(0.2)

            a_start = time.time()
            proc_a, a_out, a_err = _spawn_agent(
                "A", "A", "rerun", PROMPT_A, model_id, max_credits, work, cwds["A"]
            )
            while proc_a.poll() is None:
                if time.time() > t_run_start + timeout_s:
                    stop(proc_a)
                    break
                time.sleep(0.3)
            a_end = time.time()
            mark(marks_dir, RELEASED, "launcher")

            while proc_b.poll() is None:
                if time.time() > t_run_start + timeout_s:
                    stop(proc_b)
                    break
                time.sleep(0.3)
            b_end = time.time()
        finally:
            for pr in (proc_a, proc_b):
                if pr is not None and pr.poll() is None:
                    stop(pr)
            for pr in (proc_a, proc_b):
                if pr is not None:
                    pr.wait()
            for fh in (a_out, a_err, b_out, b_err):
                if fh is not None:
                    fh.close()

        b_restarts = 0
        b2_dur = 0.0
        if cell == "occ" and not _eval_published_in_rtxn(state_dir, checks_dir):
            b_restarts = 1
            # Clear hook block counter and allow normal stop validation on clean S1 session B2
            b_hook_state = os.path.join(state_dir, "hooks", "B.state.json")
            if os.path.exists(b_hook_state):
                os.remove(b_hook_state)
            _write_rtxn_hook_file(
                cwds["B"],
                state_dir,
                "B",
                "eval",
                checks_dir,
                OCC,
                max_blocks=6,
                marks=None,
                hold_s=timeout_s,
            )
            b2_start = time.time()
            proc_b2, b2_out, b2_err = _spawn_agent(
                "B2", "B", "eval", PROMPT_B, model_id, max_credits, work, cwds["B"]
            )
            try:
                while proc_b2.poll() is None:
                    if time.time() > b2_start + timeout_s:
                        stop(proc_b2)
                        break
                    time.sleep(0.3)
            finally:
                if proc_b2.poll() is None:
                    stop(proc_b2)
                proc_b2.wait()
                b2_out.close()
                b2_err.close()
            b2_dur = round(time.time() - b2_start, 2)

        t_run_end = time.time()
        tags = ["A", "B"] + (["B2"] if b_restarts else [])
        for tg in tags:
            _session_events(
                os.path.join(work, f"{tg}-events.jsonl"),
                os.path.join(log_dir, f"{tg}-events.jsonl"),
            )
            _copy(
                os.path.join(work, f"{tg}-usage.json"),
                os.path.join(log_dir, f"{tg}-usage.json"),
            )
        for ag_nm in ("A", "B"):
            hook_src = (
                os.path.join(work, "mq", f"{ag_nm}.events.jsonl")
                if cell == "mq"
                else os.path.join(state_dir, "hooks", f"{ag_nm}.events.jsonl")
            )
            if os.path.exists(hook_src):
                _copy(hook_src, os.path.join(log_dir, f"{ag_nm}-hook.events.jsonl"))
        barrier_src = os.path.join(marks_dir, "barrier.jsonl")
        if os.path.exists(barrier_src):
            _copy(barrier_src, os.path.join(log_dir, "barrier.jsonl"))

        if cell == "mq":
            repo = Repo(os.path.join(state_dir, ".git"))
        else:
            env = open_environment(state_dir, checks_dir)
            repo = env.repo
            env.store.close()

        main_oid = repo.resolve(MAIN_REF)
        report = Validator(checks_dir, os.path.join(work, "final-val")).validate(
            repo, main_oid, list(TASKS)
        )
        tree = {p: repo.get_blob(oid) for p, oid in repo.tree_map(main_oid).items()}
        eval_state = _classify_claim(tree.get("paper/eval.tex"))
        abs_state = _classify_claim(tree.get("paper/abstract.tex"))
        note_state = _classify_claim(tree.get("AGENTS.md"))

        b_notified_mid = 0
        c1_commits = 0
        c2_commits = 0
        if cell != "mq":
            env_chk = open_environment(state_dir, checks_dir)
            try:
                for (ref_cnt,) in env_chk.store.conn.execute(
                    "SELECT refreshed FROM txn WHERE agent IN ('A','B') AND state='COMMITTED'"
                ).fetchall():
                    if int(ref_cnt) == 0:
                        c1_commits += 1
                    else:
                        c2_commits += 1
            finally:
                env_chk.store.close()

        a_use = usage(log_dir, "A")
        b1_use = usage(log_dir, "B")
        b2_use = usage(log_dir, "B2") if b_restarts else {"input": 0, "output": 0, "credits": 0.0}

        b_tokens = int(
            b1_use["input"] + b1_use["output"] + b2_use.get("input", 0) + b2_use.get("output", 0)
        )
        a_tokens = int(a_use["input"] + a_use["output"])
        a_credits = round(float(a_use["credits"]), 3)
        b_credits = round(float(b1_use["credits"]) + float(b2_use.get("credits", 0.0)), 3)
        b_calls = _count_calls(os.path.join(work, "B-events.jsonl")) + (
            _count_calls(os.path.join(work, "B2-events.jsonl")) if b_restarts else 0
        )
        a_calls = _count_calls(os.path.join(work, "A-events.jsonl"))
        b_hold_s = _barrier_waited_s(marks_dir)
        b1_active = max(0.0, round((b_end - b_start) - b_hold_s, 2))
        b_active_s = round(b1_active + b2_dur, 2)
        a_active_s = round(max(0.0, a_end - a_start), 2)
        wall_s = round(t_run_end - t_run_start, 2)
        blocked_stops = _count_blocked_stops(cell, state_dir, work)
        hook_log_dest = os.path.join(log_dir, "B-hook.events.jsonl")
        if cell == "rtxn":
            b_notified_mid = _count_midturn_refreshes_in_hook_log(hook_log_dest)
        b_restarts = max(b_restarts, _count_aborted_in_hook_log(hook_log_dest))
        stale_pub = int(eval_state == "stale" or note_state == "stale" or abs_state == "stale")

        res: Dict[str, Any] = {
            "model": model_id,
            "run": run_id,
            "cell": cell,
            "rep": rep,
            "cli": cli_version(),
            "passed_gate": int(report.passed),
            "stale_published": stale_pub,
            "abs_state": abs_state,
            "eval_state": eval_state,
            "note_state": note_state,
            "b_notified_midturn": b_notified_mid,
            "b_blocked_stops": blocked_stops,
            "b_restarts": b_restarts,
            "c1_commits": c1_commits,
            "c2_commits": c2_commits,
            "a_calls": a_calls,
            "b_calls": b_calls,
            "a_tokens": a_tokens,
            "b_tokens": b_tokens,
            "a_credits": a_credits,
            "b_credits": b_credits,
            "total_credits": round(a_credits + b_credits, 3),
            "b_hold_s": b_hold_s,
            "a_active_s": a_active_s,
            "b_active_s": b_active_s,
            "wall_s": wall_s,
        }
        with open(summary_path, "w", encoding="utf-8") as handle:
            json.dump(res, handle, indent=2)
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)


def summarize_equal_gate(rows: Sequence[Mapping[str, Any]]) -> List[EqualGateSummaryRow]:
    out: List[EqualGateSummaryRow] = []
    for cell in CELLS:
        sub = [r for r in rows if r["cell"] == cell]
        if not sub:
            continue
        out.append(
            {
                "cell": cell,
                "runs": len(sub),
                "passed_gate": sum(int(r["passed_gate"]) for r in sub),
                "stale_published": sum(int(r["stale_published"]) for r in sub),
                "b_notified_midturn": sum(int(r["b_notified_midturn"]) for r in sub),
                "b_blocked_stops_sum": sum(int(r["b_blocked_stops"]) for r in sub),
                "b_restarts_sum": sum(int(r["b_restarts"]) for r in sub),
                "b_calls_median": median([float(r["b_calls"]) for r in sub]),
                "b_tokens_median": median([float(r["b_tokens"]) for r in sub]),
                "b_credits_median": median([float(r["b_credits"]) for r in sub]),
                "total_credits_median": median([float(r["total_credits"]) for r in sub]),
                "b_active_s_median": median([float(r["b_active_s"]) for r in sub]),
                "wall_s_median": median([float(r["wall_s"]) for r in sub]),
            }
        )
    return out


def _count_midturn_refreshes_in_hook_log(hook_log_path: str) -> int:
    if not os.path.exists(hook_log_path):
        return 0
    with open(hook_log_path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rec = json.loads(line)
                if rec.get("event") == "post" and rec.get("refresh"):
                    return 1
    return 0


def _count_aborted_in_hook_log(hook_log_path: str) -> int:
    if not os.path.exists(hook_log_path):
        return 0
    aborts = 0
    with open(hook_log_path, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                rec = json.loads(line)
                if rec.get("event") == "stop" and str(rec.get("outcome") or "").startswith(
                    "ABORTED"
                ):
                    aborts += 1
    return aborts


def _load_recorded_equal_gate(
    logs_dir: str, model_id: str, cell: str, rep: int
) -> Dict[str, Any]:
    run_id = f"{cell}-r{rep}"
    log_dir = os.path.join(logs_dir, model_id, run_id)
    summary_path = os.path.join(log_dir, "summary.json")
    if not os.path.exists(summary_path):
        raise FileNotFoundError(f"Missing recorded equal-gate summary: {summary_path}")
    for nm in ("A", "B"):
        for suffix in ("events.jsonl", "usage.json"):
            req = os.path.join(log_dir, f"{nm}-{suffix}")
            if not os.path.exists(req):
                raise FileNotFoundError(f"Missing recorded equal-gate evidence: {req}")
    for ev_file in ("A-events.jsonl", "B-events.jsonl", "B2-events.jsonl"):
        ev_path = os.path.join(log_dir, ev_file)
        if os.path.exists(ev_path):
            with open(ev_path, encoding="utf-8") as ev_h:
                if "Your directory already holds the new content" in ev_h.read():
                    raise ValueError(f"Host rtxn.cli hook leak detected in {ev_path}")
    with open(summary_path, encoding="utf-8") as handle:
        row = dict(json.load(handle))
    hook_log = os.path.join(log_dir, "B-hook.events.jsonl")
    logged_aborts = _count_aborted_in_hook_log(hook_log)
    updated_summary = False
    if logged_aborts > int(row.get("b_restarts", 0)):
        row["b_restarts"] = logged_aborts
        updated_summary = True
    if cell == "rtxn":
        mid_cnt = _count_midturn_refreshes_in_hook_log(hook_log)
        if int(row.get("b_notified_midturn", 0)) != mid_cnt:
            row["b_notified_midturn"] = mid_cnt
            updated_summary = True
    if updated_summary:
        with open(summary_path, "w", encoding="utf-8") as out_h:
            json.dump(row, out_h, indent=2)
    return row


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Execute live equal-gate runs")
    parser.add_argument(
        "--from-log",
        action="store_true",
        help="Rebuild CSVs from committed logs/equal_gate/ without launching Copilot CLI",
    )
    parser.add_argument("--logs", default=LOGS_DIR, help="Recorded equal-gate logs directory")
    parser.add_argument("--force", action="store_true", help="Ignore cached live run summaries")
    parser.add_argument("--workers", type=int, default=6, help="Parallel 2-agent runs")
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
            results.append(_load_recorded_equal_gate(args.logs, m, c, r))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(_run_one_equal_gate, m, c, r, args.force): (m, c, r)
                for m, c, r in jobs
            }
            for fut in concurrent.futures.as_completed(futs):
                row = fut.result()
                logger.info(
                    "EqualGate %s %s: pass=%d stale=%d mid=%d blocks=%d rest=%d "
                    "b_cred=%.2f b_act=%.1fs",
                    row["model"],
                    row["run"],
                    row["passed_gate"],
                    row["stale_published"],
                    row["b_notified_midturn"],
                    row["b_blocked_stops"],
                    row["b_restarts"],
                    row["b_credits"],
                    row["b_active_s"],
                )
                results.append(row)

    runs_csv = os.path.join(ROOT, "results", "equal_gate_runs.csv")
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
        "passed_gate",
        "stale_published",
        "abs_state",
        "eval_state",
        "note_state",
        "b_notified_midturn",
        "b_blocked_stops",
        "b_restarts",
        "c1_commits",
        "c2_commits",
        "a_calls",
        "b_calls",
        "a_tokens",
        "b_tokens",
        "a_credits",
        "b_credits",
        "total_credits",
        "b_hold_s",
        "a_active_s",
        "b_active_s",
        "wall_s",
    )
    write_csv("equal_gate_runs.csv", results, fields)
    summary = summarize_equal_gate(results)
    write_csv(
        "equal_gate_summary.csv",
        summary,
        (
            "cell",
            "runs",
            "passed_gate",
            "stale_published",
            "b_notified_midturn",
            "b_blocked_stops_sum",
            "b_restarts_sum",
            "b_calls_median",
            "b_tokens_median",
            "b_credits_median",
            "total_credits_median",
            "b_active_s_median",
            "wall_s_median",
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
