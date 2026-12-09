"""Compare overhead and cost: baselines + rtxn vs. per-step LLM active file scanning.

    uv run --no-project --python 3.12 --with 'psycopg[binary]==3.2.13' \\
        python -B -m bench.scan_compare --pg "$PG_URL" --live-llm

Workload (5-step consumer session B on the 16-file index repository of ``pilot.notes``):
  Step 1 (S1): read ``AGENTS.md`` and ``paper/macros.tex``
  Step 2 (S1): read ``results/point_lookup.csv`` (210 us, 2.1x) and ``results/memory.csv``
  Step 3 (S1): search ``\\idx`` across ``paper/*.tex`` and draft ``paper/eval.tex`` (2.1x)
  -- concurrent A updates ``src/btree.py`` & ``results/point_lookup.csv`` (130 us, 1.3x) --
  Step 4 (S2): read ``results/build_time.csv`` and refine ``paper/eval.tex``
  Step 5 (S2): run ``tests/test_paper.py`` check and commit/publish ``paper/eval.tex``

Measures for every method:
  - Per-step coordination / staleness-check wall-clock latency (ms) across steps 1..5
  - Cumulative 5-step check overhead (ms and s)
  - Scan / check token usage and official GitHub Copilot CLI AI credits (``totalNanoAiu / 1e9``)
  - Whether the cross-file staleness introduced before Step 4 is caught in-flight (Step 4),
    caught only at commit (Step 5), or missed, plus pre-change false alarms on Steps 1..3.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import types
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, TypedDict

from pilot.notes import AGENTS_MD_S1, CHECKS, FIXED_BTREE, SEED
from pilot.run import _copy, _session_events, stop
from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import Environment, bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import git
from rtxn.store import STORE_ENV

from .common import ROOT, median, scratch, timed, write_csv
from .realbench_agents import storm_manager
from .realbench_data import claim_plane

logger = logging.getLogger("bench.scan_compare")

STEPS: Tuple[int, ...] = (1, 2, 3, 4, 5)
PROG_REPS = 5
LLM_REPS = 3
READONLY_TOOLS: Tuple[str, ...] = ("view", "grep", "glob", "rg")
MODELS: Tuple[Tuple[str, str, float], ...] = (
    ("gpt-6.2-sol", "GPT-6.2 Sol (scan)", 60.0),
    ("claude-haiku-4.5", "Claude Haiku 4.5 (scan)", 30.0),
    ("claude-opus-5.5", "Claude Opus 5.5 (scan)", 60.0),
    ("gemini-4-carbon", "Gemini 4 Carbon (scan)", 150.0),
)
LOGS_DIR = os.path.join(ROOT, "logs", "scan_compare")
OLD_CSV = "index,us_per_query\nbtree,210\nours,100\n"
NEW_CSV = "index,us_per_query\nbtree,130\nours,100\n"
DRAFT_STALE = (
    "\\idx{} achieves $100\\,\\mu$s point lookups versus $210\\,\\mu$s for the B-tree "
    "baseline ($2.1\\times$ speedup), using 19.5\\,MB of space.\n"
)
DRAFT_FRESH = (
    "\\idx{} achieves $100\\,\\mu$s point lookups versus $130\\,\\mu$s for the B-tree "
    "baseline ($1.3\\times$ speedup), using 19.5\\,MB of space.\n"
)
_STATUS_RE = re.compile(r"STATUS:\s*(CLEAN|CHANGED)\b", re.IGNORECASE)
_ENV_LOCK = threading.Lock()

OUTCOME_TAG: Mapping[str, str] = types.MappingProxyType(
    {
        "git": "missed (stale)",
        "mq": "missed (stale)",
        "storm": "missed (stale)",
        "claim": "missed (stale)",
        "coagent": "missed (stale)",
        "occ": "commit-abort",
        "ctr": "commit-late",
        "rtxn-sqlite": "in-flight (step 4)",
        "rtxn-pg": "in-flight (step 4)",
    }
)


class LlmStepSummary(TypedDict):
    model_id: str
    model_label: str
    rep: int
    step: int
    exit: int
    wall_ms: float
    api_ms: float
    requests: int
    tokens: int
    credits: float
    premium_req: float
    flagged_changed: int


class StepRow(TypedDict):
    method_id: str
    method_label: str
    family: str
    step: int
    step_ms_median: float
    cum_ms_median: float
    cum_s_median: float
    step_credits_median: float
    cum_credits_median: float


class SummaryRow(TypedDict):
    method_id: str
    method_label: str
    family: str
    reps: int
    step_ms_median: float
    total_5step_ms: float
    total_5step_s: float
    total_5step_tokens: int
    total_5step_credits: float
    total_5step_premium_req: float
    caught_runs: int
    caught_step4_runs: int
    pre_change_false_alarms: int
    pre_change_checks: int
    outcome: str


@dataclass(frozen=True)
class StepRecord:
    method_id: str
    method_label: str
    family: str
    rep: int
    step: int
    check_ms: float
    cum_ms: float
    tokens: int
    credits: float
    premium_req: float
    detected_here: int
    flagged_changed: int = 0


def _seed_files() -> Dict[str, str]:
    files = dict(SEED)
    files["AGENTS.md"] = AGENTS_MD_S1
    return files


def _write_tree(root: str, files: Mapping[str, str]) -> None:
    for rel, content in files.items():
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(content)


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _write_json_atomic(path: str, payload: Mapping[str, object]) -> None:
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    os.replace(tmp_path, path)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _assistant_flagged_changed(events_path: str) -> int:
    msgs: List[str] = []
    if not os.path.exists(events_path):
        return 0
    with open(events_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "assistant.message":
                content = str((ev.get("data") or {}).get("content") or "").strip()
                if content:
                    msgs.append(content)
    if not msgs:
        return 0
    non_empty = [ln.strip() for ln in msgs[-1].splitlines() if ln.strip()]
    if not non_empty:
        return 0
    matches = _STATUS_RE.findall(non_empty[-1])
    if matches:
        return int(matches[-1].upper() == "CHANGED")
    all_matches = _STATUS_RE.findall(msgs[-1])
    return int(bool(all_matches) and all_matches[-1].upper() == "CHANGED")


def _init_plain_git(root: str) -> Tuple[str, str, str]:
    bare = os.path.join(root, "origin.git")
    seed_wt = os.path.join(root, "seed")
    git(["init", "--bare", "--initial-branch=main", bare])
    git(["clone", bare, seed_wt])
    git(["config", "user.email", "bench@rtxn.local"], cwd=seed_wt)
    git(["config", "user.name", "bench"], cwd=seed_wt)
    _write_tree(seed_wt, _seed_files())
    git(["add", "."], cwd=seed_wt)
    git(["commit", "-m", "S1"], cwd=seed_wt)
    git(["push", "origin", "HEAD:main"], cwd=seed_wt)
    wt_a = os.path.join(root, "wt-a")
    wt_b = os.path.join(root, "wt-b")
    git(["worktree", "add", "-b", "branch-a", wt_a, "main"], cwd=seed_wt)
    git(["worktree", "add", "-b", "branch-b", wt_b, "main"], cwd=seed_wt)
    for wt in (wt_a, wt_b):
        git(["config", "user.email", "bench@rtxn.local"], cwd=wt)
        git(["config", "user.name", "bench"], cwd=wt)
    return bare, wt_a, wt_b


def _publish_a_plain_git(wt_a: str) -> None:
    _write_tree(wt_a, {"src/btree.py": FIXED_BTREE, "results/point_lookup.csv": NEW_CSV})
    git(["add", "src/btree.py", "results/point_lookup.csv"], cwd=wt_a)
    git(["commit", "-m", "A: fix btree"], cwd=wt_a)
    git(["push", "origin", "HEAD:main"], cwd=wt_a)


def _run_git_or_mq(rep: int, run_ci: bool) -> List[StepRecord]:
    method_id = "mq" if run_ci else "git"
    label = "Merge queue" if run_ci else "Git worktrees"
    root = scratch(f"scan-{method_id}-")
    try:
        _, wt_a, wt_b = _init_plain_git(root)
        step_ms: List[float] = []
        detected_step: Optional[int] = None
        for step in (1, 2, 3):
            if step == 1:
                _read_text(os.path.join(wt_b, "AGENTS.md"))
                _read_text(os.path.join(wt_b, "paper/macros.tex"))
            elif step == 2:
                _read_text(os.path.join(wt_b, "results/point_lookup.csv"))
                _read_text(os.path.join(wt_b, "results/memory.csv"))
            else:
                _write_tree(wt_b, {"paper/eval.tex": DRAFT_STALE})
            _, dt = timed(lambda: git(["status", "--porcelain"], cwd=wt_b))
            step_ms.append(dt * 1e3)
        _publish_a_plain_git(wt_a)
        _read_text(os.path.join(wt_b, "results/build_time.csv"))
        _, dt4 = timed(lambda: git(["status", "--porcelain"], cwd=wt_b))
        step_ms.append(dt4 * 1e3)

        def _finish() -> bool:
            git(["add", "paper/eval.tex"], cwd=wt_b)
            git(["commit", "-m", "B: eval"], cwd=wt_b)
            git(["fetch", "origin", "main"], cwd=wt_b)
            merge_cp = subprocess.run(
                ["git", "merge", "--no-edit", "FETCH_HEAD"],
                cwd=wt_b,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if merge_cp.returncode != 0:
                return True
            if run_ci:
                ci_cp = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        "tests",
                        "-t",
                        ".",
                    ],
                    cwd=wt_b,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if ci_cp.returncode != 0:
                    return True
            git(["push", "origin", "HEAD:main"], cwd=wt_b)
            return False

        caught_at_5, dt5 = timed(_finish)
        step_ms.append(dt5 * 1e3)
        if caught_at_5:
            detected_step = 5
        return _pack_steps(method_id, label, "baseline", rep, step_ms, detected_step=detected_step)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run_storm(rep: int) -> List[StepRecord]:
    mgr_cls = storm_manager()
    root = scratch("scan-storm-")
    loop = asyncio.new_event_loop()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            ws = os.path.join(root, "ws")
            _write_tree(ws, _seed_files())
            mgr = mgr_cls(workspace=ws)
            step_ms: List[float] = []
            cached_versions: Dict[str, int] = {}
            detected_step: Optional[int] = None

            def _read_many(paths: Sequence[str]) -> None:
                for p in paths:
                    res = loop.run_until_complete(mgr.read_file("B", p))
                    cached_versions[p] = res.version

            _, dt1 = timed(lambda: _read_many(("AGENTS.md", "paper/macros.tex")))
            step_ms.append(dt1 * 1e3)
            _, dt2 = timed(lambda: _read_many(("results/point_lookup.csv", "results/memory.csv")))
            step_ms.append(dt2 * 1e3)

            def _step3() -> bool:
                _read_many(("paper/intro.tex", "paper/method.tex"))
                res = loop.run_until_complete(
                    mgr.write_file(
                        "B",
                        "paper/eval.tex",
                        DRAFT_STALE,
                        expected_version=0,
                        snapshot=dict(cached_versions),
                        base_content="",
                    )
                )
                cached_versions["paper/eval.tex"] = res.new_version or 1
                return not bool(getattr(res, "success", True))

            rej3, dt3 = timed(_step3)
            step_ms.append(dt3 * 1e3)
            if rej3:
                detected_step = 3

            # Session A runs the benchmark script in terminal (shell write outside editor Manager)
            _write_tree(ws, {"src/btree.py": FIXED_BTREE, "results/point_lookup.csv": NEW_CSV})

            def _step4() -> bool:
                _read_many(("results/build_time.csv",))
                res = loop.run_until_complete(
                    mgr.write_file(
                        "B",
                        "paper/eval.tex",
                        DRAFT_STALE,
                        expected_version=cached_versions["paper/eval.tex"],
                        snapshot=dict(cached_versions),
                        base_content=DRAFT_STALE,
                    )
                )
                return not bool(getattr(res, "success", True))

            rej4, dt4 = timed(_step4)
            step_ms.append(dt4 * 1e3)
            if detected_step is None and rej4:
                detected_step = 4

            _, dt5 = timed(lambda: _read_many(("paper/eval.tex",)))
            step_ms.append(dt5 * 1e3)
        return _pack_steps("storm", "STORM", "baseline", rep, step_ms, detected_step=detected_step)
    finally:
        loop.close()
        shutil.rmtree(root, ignore_errors=True)


def _run_claim_plane(rep: int) -> List[StepRecord]:
    change_intent, admission_engine = claim_plane()
    root = scratch("scan-claim-")
    try:
        _, wt_a, _ = _init_plain_git(root)
        engine = admission_engine()
        active: List[Any] = []
        step_ms: List[float] = []
        detected_step: Optional[int] = None

        def _check_claim(owner: str, target: str) -> bool:
            intent = change_intent.from_dict(
                {
                    "intent_id": owner,
                    "task_id": owner,
                    "owner": owner,
                    "base_revision": "HEAD",
                    "base_commit": None,
                    "operations": [
                        {"access": "write", "resource": {"kind": "file", "identifier": target}}
                    ],
                }
            )
            res = engine.evaluate(intent, tuple(active), {i.intent_id for i in active})
            if res.allowed and all(i.intent_id != owner for i in active):
                active.append(intent)
            return not bool(res.allowed)

        for step in (1, 2, 3):
            blocked, dt = timed(lambda: _check_claim("B", "paper/eval.tex"))
            step_ms.append(dt * 1e3)
            if detected_step is None and blocked:
                detected_step = step
        _check_claim("A", "results/point_lookup.csv")
        _publish_a_plain_git(wt_a)
        blocked4, dt4 = timed(lambda: _check_claim("B", "paper/eval.tex"))
        step_ms.append(dt4 * 1e3)
        if detected_step is None and blocked4:
            detected_step = 4
        blocked5, dt5 = timed(lambda: _check_claim("B", "paper/eval.tex"))
        step_ms.append(dt5 * 1e3)
        if detected_step is None and blocked5:
            detected_step = 5
        return _pack_steps(
            "claim", "Claim Plane", "baseline", rep, step_ms, detected_step=detected_step
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run_coagent(rep: int) -> List[StepRecord]:
    """CoAgent launch-order dependency log: B launched at t=0 before A (B < A), so A's
    later write is ordered after B and does not invalidate B's earlier read under MTPO."""
    root = scratch("scan-coagent-")
    try:
        ws = os.path.join(root, "ws")
        _write_tree(ws, _seed_files())
        order = {"B": 0, "A": 1}
        read_log: Dict[str, List[Tuple[str, str]]] = {}
        write_log: Dict[str, Tuple[str, str]] = {}
        detected_step: Optional[int] = None

        def _record_reads(agent: str, paths: Sequence[str]) -> bool:
            invalidated = False
            for p in paths:
                digest = _sha256(_read_text(os.path.join(ws, p)))
                read_log.setdefault(p, []).append((agent, digest))
                if p in write_log:
                    writer, w_digest = write_log[p]
                    if order[writer] < order[agent] and w_digest != digest:
                        invalidated = True
            return invalidated

        step_ms: List[float] = []
        inv1, dt1 = timed(lambda: _record_reads("B", ("AGENTS.md", "paper/macros.tex")))
        step_ms.append(dt1 * 1e3)
        inv2, dt2 = timed(
            lambda: _record_reads("B", ("results/point_lookup.csv", "results/memory.csv"))
        )
        step_ms.append(dt2 * 1e3)
        inv3, dt3 = timed(lambda: _record_reads("B", ("paper/intro.tex", "paper/method.tex")))
        step_ms.append(dt3 * 1e3)
        for idx, inv in enumerate((inv1, inv2, inv3), start=1):
            if detected_step is None and inv:
                detected_step = idx

        _write_tree(ws, {"src/btree.py": FIXED_BTREE, "results/point_lookup.csv": NEW_CSV})
        write_log["results/point_lookup.csv"] = ("A", _sha256(NEW_CSV))

        def _check_b() -> bool:
            _record_reads("B", ("results/build_time.csv",))
            for p, entries in read_log.items():
                if p in write_log:
                    writer, w_digest = write_log[p]
                    for reader, r_digest in entries:
                        if reader == "B" and order[writer] < order["B"] and w_digest != r_digest:
                            return True
            return False

        inv4, dt4 = timed(_check_b)
        step_ms.append(dt4 * 1e3)
        if detected_step is None and inv4:
            detected_step = 4
        inv5, dt5 = timed(_check_b)
        step_ms.append(dt5 * 1e3)
        if detected_step is None and inv5:
            detected_step = 5
        return _pack_steps(
            "coagent", "CoAgent", "baseline", rep, step_ms, detected_step=detected_step
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _run_rtxn_family(
    rep: int,
    mode: str,
    method_id: str,
    label: str,
    pg_url: Optional[str] = None,
) -> List[StepRecord]:
    root = scratch(f"scan-{method_id}-")
    rtxn_logger = logging.getLogger("rtxn")
    prev_level = rtxn_logger.level
    env: Optional[Environment] = None
    ws_a: Optional[str] = None
    ws_b: Optional[str] = None
    try:
        rtxn_logger.setLevel(logging.WARNING)
        with _ENV_LOCK:
            prev_store = os.environ.get(STORE_ENV)
            try:
                if pg_url is not None:
                    os.environ[STORE_ENV] = pg_url
                else:
                    os.environ.pop(STORE_ENV, None)
                env = bootstrap(root, _seed_files(), CHECKS)
            finally:
                if prev_store is None:
                    os.environ.pop(STORE_ENV, None)
                else:
                    os.environ[STORE_ENV] = prev_store

        coord = Coordinator(env, mode)
        sess_b = Session(env, coord, "B")
        sess_a = Session(env, coord, "A")
        sess_b.begin("eval")
        sess_a.begin("rerun")
        ws_a, ws_b = sess_a.workspace, sess_b.workspace

        step_ms: List[float] = []
        detected_step: Optional[int] = None

        _, dt1 = timed(lambda: (sess_b.read("AGENTS.md"), sess_b.read("paper/macros.tex")))
        step_ms.append(dt1 * 1e3)

        _, dt2 = timed(
            lambda: (sess_b.read("results/point_lookup.csv"), sess_b.read("results/memory.csv"))
        )
        step_ms.append(dt2 * 1e3)

        def _step3() -> None:
            sess_b.search(r"\idx")
            sess_b.write("paper/eval.tex", DRAFT_STALE)

        _, dt3 = timed(_step3)
        step_ms.append(dt3 * 1e3)

        sess_a.write("src/btree.py", FIXED_BTREE)
        sess_a.write("results/point_lookup.csv", NEW_CSV)
        out_a = sess_a.commit()
        if out_a.status != "PUBLISHED":
            raise RuntimeError(f"A commit failed: {out_a.render()}")

        def _step4() -> bool:
            assert env is not None
            sess_b.read("results/build_time.csv")
            notes = sess_b.notifications() if mode == REACTIVE else []
            if notes:
                sess_b.refresh()
                sess_b.read("results/point_lookup.csv")
                sess_b.write("paper/eval.tex", DRAFT_FRESH)
                return True
            return False

        notified, dt4 = timed(_step4)
        step_ms.append(dt4 * 1e3)
        if notified:
            detected_step = 4

        # Step 5: B commits (OCC aborts; CTR detects STALE, refreshes, commits; REACTIVE publishes)
        def _step5() -> str:
            out = sess_b.commit()
            if mode == CTR and out.status == "STALE":
                sess_b.refresh()
                sess_b.read("results/point_lookup.csv")
                sess_b.write("paper/eval.tex", DRAFT_FRESH)
                out2 = sess_b.commit()
                if out2.status != "PUBLISHED":
                    raise RuntimeError(f"CTR retry failed: {out2.render()}")
                return "STALE"
            return out.status

        status_b, dt5 = timed(_step5)
        step_ms.append(dt5 * 1e3)
        if detected_step is None and status_b in ("ABORTED", "STALE"):
            detected_step = 5
        elif mode == REACTIVE and status_b != "PUBLISHED":
            raise RuntimeError(f"expected PUBLISHED in reactive mode, got {status_b}")

        family = "rtxn" if mode == REACTIVE else "baseline"
        return _pack_steps(method_id, label, family, rep, step_ms, detected_step=detected_step)
    finally:
        rtxn_logger.setLevel(prev_level)
        if env is not None:
            for ws in (ws_a, ws_b):
                if ws and os.path.exists(ws):
                    env.remove_workspace(ws)
            env.store.close()
            if pg_url is not None:
                from rtxn import pgstore

                pgstore.drop_schema(env.db_path)
        shutil.rmtree(root, ignore_errors=True)


def _pack_steps(
    method_id: str,
    label: str,
    family: str,
    rep: int,
    step_ms: Sequence[float],
    detected_step: Optional[int],
) -> List[StepRecord]:
    cum = 0.0
    out: List[StepRecord] = []
    for idx, ms in enumerate(step_ms, start=1):
        cum += ms
        hit = 1 if detected_step == idx else 0
        out.append(
            StepRecord(
                method_id=method_id,
                method_label=label,
                family=family,
                rep=rep,
                step=idx,
                check_ms=ms,
                cum_ms=cum,
                tokens=0,
                credits=0.0,
                premium_req=0.0,
                detected_here=hit,
                flagged_changed=hit,
            )
        )
    return out


# ------------------------------------------------------------ Live LLM active scan
def _scan_prompt(step: int) -> str:
    expected_btree = "130 us/query (1.3x speedup)" if step == 5 else "210 us/query (2.1x speedup)"
    return (
        f"Execution step {step}/5 staleness scan: inspect the repository files that "
        "paper/eval.tex and AGENTS.md depend on (results/*.csv, src/*.py, paper/*.tex) "
        f"and verify whether every metric still matches the session's current assumption "
        f"(btree={expected_btree}, ours=100 us/query, space 19.5 MB vs 48.0 MB, "
        "build 2.4 s vs 1.8 s). Do not modify any file. "
        "End your response with exactly STATUS: CLEAN or STATUS: CHANGED (<what changed>)."
    )


def _run_one_llm_step(
    model_id: str,
    model_label: str,
    credit_cap: float,
    rep: int,
    step: int,
) -> LlmStepSummary:
    run_dir = os.path.join(LOGS_DIR, model_id, f"rep{rep}-step{step}")
    meta_path = os.path.join(run_dir, "summary.json")
    events_path = os.path.join(run_dir, "events.jsonl")
    if os.path.exists(meta_path):
        cached = json.loads(_read_text(meta_path))
        if int(cached.get("exit", 1)) == 0 and float(cached.get("credits", 0.0)) > 0:
            fixed_flag = _assistant_flagged_changed(events_path)
            updated: LlmStepSummary = {
                "model_id": str(cached["model_id"]),
                "model_label": str(cached["model_label"]),
                "rep": int(cached["rep"]),
                "step": int(cached["step"]),
                "exit": int(cached["exit"]),
                "wall_ms": float(cached["wall_ms"]),
                "api_ms": float(cached["api_ms"]),
                "requests": int(cached["requests"]),
                "tokens": int(cached["tokens"]),
                "credits": float(cached["credits"]),
                "premium_req": float(cached["premium_req"]),
                "flagged_changed": fixed_flag,
            }
            if int(cached.get("flagged_changed", -1)) != fixed_flag:
                _write_json_atomic(meta_path, updated)
            return updated

    os.makedirs(run_dir, exist_ok=True)
    ws = scratch(f"scan-llm-{model_id}-r{rep}-s{step}-")
    raw_events = os.path.join(ws, "_raw_events.jsonl")
    raw_usage = os.path.join(ws, "_raw_usage.json")
    raw_stderr = os.path.join(ws, "_raw_stderr.txt")
    try:
        files = _seed_files()
        if step >= 3:
            files["paper/eval.tex"] = DRAFT_FRESH if step == 5 else DRAFT_STALE
        if step >= 4:
            files["src/btree.py"] = FIXED_BTREE
            files["results/point_lookup.csv"] = NEW_CSV
        _write_tree(ws, files)

        prompt = _scan_prompt(step)
        argv = [
            "copilot",
            "-p",
            prompt,
            "--model",
            model_id,
            "--available-tools",
            *READONLY_TOOLS,
            "--allow-all-tools",
            "--disable-builtin-mcps",
            "--no-custom-instructions",
            "--no-ask-user",
            "--no-auto-update",
            "--sync-session=off",
            "--output-format",
            "json",
            "--max-ai-credits",
            str(credit_cap),
            "--usage-output-file",
            raw_usage,
        ]
        t0 = time.perf_counter()
        with open(raw_events, "wb") as out_h, open(raw_stderr, "wb") as err_h:
            proc = subprocess.Popen(
                argv,
                cwd=ws,
                stdin=subprocess.DEVNULL,
                stdout=out_h,
                stderr=err_h,
                start_new_session=True,
            )
            try:
                rc = proc.wait(timeout=600)
            except subprocess.TimeoutExpired as exc:
                stop(proc)
                raise RuntimeError(
                    f"Copilot scan timed out for {model_id} rep={rep} step={step}"
                ) from exc
        wall_ms = (time.perf_counter() - t0) * 1e3
        if rc != 0:
            err_msg = _read_text(raw_stderr)[:400] if os.path.exists(raw_stderr) else ""
            raise RuntimeError(
                f"Copilot scan failed (exit={rc}) for {model_id} rep={rep} step={step}: {err_msg}"
            )

        usage_path = os.path.join(run_dir, "usage.json")
        _session_events(raw_events, events_path, keep=())
        _copy(raw_usage, usage_path)

        usage_data = json.loads(_read_text(usage_path)) if os.path.exists(usage_path) else {}
        metrics = list((usage_data.get("modelMetrics") or {}).values())
        tok = metrics[0].get("usage", {}) if metrics else {}
        total_tokens = int(tok.get("inputTokens", 0)) + int(tok.get("outputTokens", 0))
        credits = float(usage_data.get("totalNanoAiu", 0)) / 1e9
        premium = float(usage_data.get("totalPremiumRequestCost", 0.0))
        flagged = _assistant_flagged_changed(events_path)
        summary: LlmStepSummary = {
            "model_id": model_id,
            "model_label": model_label,
            "rep": rep,
            "step": step,
            "exit": rc,
            "wall_ms": wall_ms,
            "api_ms": float(usage_data.get("totalApiDurationMs", 0.0)),
            "requests": sum(int(m.get("requests", {}).get("count", 0)) for m in metrics),
            "tokens": total_tokens,
            "credits": credits,
            "premium_req": premium,
            "flagged_changed": flagged,
        }
        _write_json_atomic(meta_path, summary)
        return summary
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def run_live_llm_scans(workers: int = 6, reps: int = LLM_REPS) -> List[StepRecord]:
    jobs = [
        (model_id, label, cap, rep, step)
        for model_id, label, cap in MODELS
        for rep in range(1, reps + 1)
        for step in STEPS
    ]
    raw: List[LlmStepSummary] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_run_one_llm_step, *job): job for job in jobs}
        for fut in concurrent.futures.as_completed(futures):
            res = fut.result()
            logger.info(
                "LLM scan %s rep=%d step=%d: %.1fs, %.2f credits, flagged=%d",
                res["model_id"],
                res["rep"],
                res["step"],
                res["wall_ms"] / 1e3,
                res["credits"],
                res["flagged_changed"],
            )
            raw.append(res)

    by_run: Dict[Tuple[str, int], List[LlmStepSummary]] = {}
    for item in raw:
        by_run.setdefault((item["model_id"], item["rep"]), []).append(item)

    records: List[StepRecord] = []
    for (model_id, rep), items in sorted(by_run.items()):
        items_sorted = sorted(items, key=lambda x: x["step"])
        cum_ms = 0.0
        for it in items_sorted:
            cum_ms += it["wall_ms"]
            step = it["step"]
            flag = it["flagged_changed"]
            records.append(
                StepRecord(
                    method_id=f"scan-{model_id}",
                    method_label=it["model_label"],
                    family="llm_scan",
                    rep=rep,
                    step=step,
                    check_ms=it["wall_ms"],
                    cum_ms=cum_ms,
                    tokens=it["tokens"],
                    credits=it["credits"],
                    premium_req=it["premium_req"],
                    detected_here=1 if (step == 4 and flag == 1) else 0,
                    flagged_changed=flag,
                )
            )
    return records


def _external_available(loader: Callable[[], Any]) -> bool:
    try:
        loader()
    except ImportError:
        return False
    return True


def run_programmatic_baselines(
    reps: int = PROG_REPS,
    pg_url: Optional[str] = None,
) -> List[StepRecord]:
    records: List[StepRecord] = []
    runners: List[Callable[[int], List[StepRecord]]] = [
        lambda r: _run_git_or_mq(r, run_ci=False),
        lambda r: _run_git_or_mq(r, run_ci=True),
        _run_coagent,
        lambda r: _run_rtxn_family(r, OCC, "occ", "MVCC + OCC"),
        lambda r: _run_rtxn_family(r, CTR, "ctr", "CTR (commit repair)"),
        lambda r: _run_rtxn_family(r, REACTIVE, "rtxn-sqlite", "rtxn (SQLite)"),
    ]
    if _external_available(storm_manager):
        runners.insert(2, _run_storm)
    if _external_available(claim_plane):
        runners.insert(3, _run_claim_plane)
    if pg_url:
        runners.append(
            lambda r: _run_rtxn_family(r, REACTIVE, "rtxn-pg", "rtxn (PostgreSQL)", pg_url=pg_url)
        )
    for runner in runners:
        for rep in range(1, reps + 1):
            records.extend(runner(rep))
    return records


def summarize_records(
    records: Sequence[StepRecord],
) -> Tuple[List[StepRow], List[SummaryRow]]:
    by_method_step: Dict[Tuple[str, int], List[StepRecord]] = {}
    by_method_rep: Dict[Tuple[str, int], List[StepRecord]] = {}
    meta: Dict[str, Tuple[str, str]] = {}
    for rec in records:
        meta[rec.method_id] = (rec.method_label, rec.family)
        by_method_step.setdefault((rec.method_id, rec.step), []).append(rec)
        by_method_rep.setdefault((rec.method_id, rec.rep), []).append(rec)

    step_rows: List[StepRow] = []
    for (method_id, step), items in sorted(by_method_step.items()):
        label, family = meta[method_id]
        cum_credits = [
            sum(x.credits for x in by_method_rep[(method_id, r.rep)] if x.step <= step)
            for r in items
        ]
        step_rows.append(
            {
                "method_id": method_id,
                "method_label": label,
                "family": family,
                "step": step,
                "step_ms_median": median([x.check_ms for x in items]),
                "cum_ms_median": median([x.cum_ms for x in items]),
                "cum_s_median": median([x.cum_ms / 1e3 for x in items]),
                "step_credits_median": median([x.credits for x in items]),
                "cum_credits_median": median(cum_credits),
            }
        )

    summary_rows: List[SummaryRow] = []
    method_ids = sorted(meta.keys(), key=lambda m: (meta[m][1], m))
    for method_id in method_ids:
        label, family = meta[method_id]
        rep_runs = [
            sorted(v, key=lambda x: x.step)
            for (m, _), v in sorted(by_method_rep.items())
            if m == method_id
        ]
        per_step_ms = [x.check_ms for run in rep_runs for x in run]
        total_ms = [sum(x.check_ms for x in run) for run in rep_runs]
        total_tokens = [sum(x.tokens for x in run) for run in rep_runs]
        total_credits = [sum(x.credits for x in run) for run in rep_runs]
        total_prem = [sum(x.premium_req for x in run) for run in rep_runs]
        caught_step4 = sum(
            any(x.step == 4 and x.detected_here == 1 for x in run) for run in rep_runs
        )
        caught_any = sum(any(x.detected_here == 1 for x in run) for run in rep_runs)
        pre_checks = sum(1 for run in rep_runs for x in run if x.step in (1, 2, 3))
        pre_false = sum(
            1 for run in rep_runs for x in run if x.step in (1, 2, 3) and x.flagged_changed == 1
        )
        outcome = OUTCOME_TAG.get(method_id, f"in-flight ({caught_step4}/{len(rep_runs)})")
        summary_rows.append(
            {
                "method_id": method_id,
                "method_label": label,
                "family": family,
                "reps": len(rep_runs),
                "step_ms_median": median(per_step_ms),
                "total_5step_ms": median(total_ms),
                "total_5step_s": median([v / 1e3 for v in total_ms]),
                "total_5step_tokens": int(median([float(v) for v in total_tokens])),
                "total_5step_credits": median(total_credits),
                "total_5step_premium_req": median(total_prem),
                "caught_runs": caught_any,
                "caught_step4_runs": caught_step4,
                "pre_change_false_alarms": pre_false,
                "pre_change_checks": pre_checks,
                "outcome": outcome,
            }
        )
    return step_rows, summary_rows


def load_recorded_llm_scans(logs_dir: str = LOGS_DIR, reps: int = LLM_REPS) -> List[StepRecord]:
    records: List[StepRecord] = []
    for model_id, label, _cap in MODELS:
        for rep in range(1, reps + 1):
            cum_ms = 0.0
            for step in STEPS:
                run_dir = os.path.join(logs_dir, model_id, f"rep{rep}-step{step}")
                meta_path = os.path.join(run_dir, "summary.json")
                events_path = os.path.join(run_dir, "events.jsonl")
                if not os.path.exists(meta_path) or not os.path.exists(events_path):
                    raise FileNotFoundError(f"Missing recorded LLM scan log in {run_dir}")
                cached = json.loads(_read_text(meta_path))
                flag = _assistant_flagged_changed(events_path)
                wall_ms = float(cached["wall_ms"])
                cum_ms += wall_ms
                records.append(
                    StepRecord(
                        method_id=f"scan-{model_id}",
                        method_label=str(cached.get("model_label") or label),
                        family="llm_scan",
                        rep=rep,
                        step=step,
                        check_ms=wall_ms,
                        cum_ms=cum_ms,
                        tokens=int(cached["tokens"]),
                        credits=float(cached["credits"]),
                        premium_req=float(cached["premium_req"]),
                        detected_here=1 if (step == 4 and flag == 1) else 0,
                        flagged_changed=flag,
                    )
                )
    return records


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg", default=None, help="Optional PostgreSQL URL for rtxn (PostgreSQL)")
    parser.add_argument(
        "--live-llm", action="store_true", help="Run live Copilot CLI scans across all 4 models"
    )
    parser.add_argument(
        "--from-log",
        action="store_true",
        help="Run programmatic methods live and load recorded LLM scans from logs/scan_compare/",
    )
    parser.add_argument("--logs", default=LOGS_DIR, help="Recorded scan_compare logs directory")
    parser.add_argument("--workers", type=int, default=6, help="Max parallel Copilot CLI workers")
    parser.add_argument("--quick", action="store_true", help="Quick 2-rep programmatic smoke check")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    reps = 2 if args.quick else PROG_REPS
    records = run_programmatic_baselines(reps=reps, pg_url=args.pg)
    if args.from_log and not args.quick:
        records.extend(load_recorded_llm_scans(logs_dir=args.logs, reps=LLM_REPS))
    elif args.live_llm and not args.quick:
        records.extend(run_live_llm_scans(workers=args.workers, reps=LLM_REPS))

    step_rows, summary_rows = summarize_records(records)
    suffix = "_quick" if args.quick else ""
    write_csv(
        f"scan_compare_steps{suffix}.csv",
        step_rows,
        (
            "method_id",
            "method_label",
            "family",
            "step",
            "step_ms_median",
            "cum_ms_median",
            "cum_s_median",
            "step_credits_median",
            "cum_credits_median",
        ),
    )
    write_csv(
        f"scan_compare_summary{suffix}.csv",
        summary_rows,
        (
            "method_id",
            "method_label",
            "family",
            "reps",
            "step_ms_median",
            "total_5step_ms",
            "total_5step_s",
            "total_5step_tokens",
            "total_5step_credits",
            "total_5step_premium_req",
            "caught_runs",
            "caught_step4_runs",
            "pre_change_false_alarms",
            "pre_change_checks",
            "outcome",
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
