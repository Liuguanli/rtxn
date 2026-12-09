"""Evaluate deterministic AST/CSV projections ``pi_i(v_i) == pi_i(v_i')`` (RQ4):
1. Static evaluation across all CooperBench same-file Python pairs (false-alarm reduction
   and sub-millisecond evaluation latency, zero false negatives).
2. Live Copilot CLI 1.0.107 runs on ``pilot.tasks`` (``unrelated`` x 3 and ``dep`` x 3 on
   ``claude-haiku-4.5``), comparing whole-file ``read_set`` (37.6k tokens on ``unrelated``)
   against ``projection_read`` (``py:get_user``).
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import contextlib
import functools
import json
import logging
import os
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, TypedDict

from pilot.run import (
    Agent,
    _copy,
    _session_events,
    copilot_argv,
    route_through_barrier,
    stop,
)
from pilot.summarize import read_proxy_log, usage
from pilot.tasks import ACCEPTANCE, CONSUMER_PROMPT, CONSUMER_TASK, PAIRS, SEED, prompt
from rtxn.agent_config import write_agent_config
from rtxn.coordinator import REACTIVE
from rtxn.env import bootstrap, open_environment
from rtxn.gitstore import MAIN_REF
from rtxn.projections import bound_top_names, evaluate_projection

from .common import ROOT, median, scratch, timed, write_csv
from .realbench_data import pairs, task

logger = logging.getLogger("bench.projection_eval")

LOGS_DIR = os.path.join(ROOT, "logs", "projection_pilot")
MODEL = "claude-haiku-4.5"
LIVE_PAIRS: Tuple[str, ...] = ("unrelated", "dep")
LIVE_REPS = 3


class ProjectionSummaryRow(TypedDict):
    pair: str
    mode: str
    runs: int
    correct: int
    b_notified: int
    b_calls_median: float
    b_tokens_median: int
    b_credits_median: float
    b_active_s_median: float


def _changed_python_symbols(base_src: str, after_src: str) -> Optional[Set[str]]:
    """Top-level Python symbols whose definition/assignment AST differs between base and after."""
    try:
        t0, t1 = ast.parse(base_src), ast.parse(after_src)
    except (SyntaxError, ValueError, RecursionError):
        return None

    def _top_map(tree: ast.Module) -> Optional[Dict[str, List[str]]]:
        out: Dict[str, List[str]] = {}
        for idx, stmt in enumerate(tree.body):
            if (
                idx == 0
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            ):
                continue
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
                if any(a.name == "*" for a in stmt.names):
                    return None
                dumped_f = ast.dump(stmt, annotate_fields=True, include_attributes=False)
                out.setdefault("__future__", []).append(dumped_f)
                continue
            names = bound_top_names(stmt)
            if not names:
                return None
            dumped = ast.dump(stmt, annotate_fields=True, include_attributes=False)
            for nm in names:
                out.setdefault(nm, []).append(dumped)
        return out

    try:
        m0, m1 = _top_map(t0), _top_map(t1)
    except RecursionError:
        return None
    if m0 is None or m1 is None:
        return None
    all_syms = set(m0) | set(m1)
    return {s for s in all_syms if s != "__future__" and m0.get(s) != m1.get(s)}


def evaluate_cooperbench_static() -> Dict[str, object]:
    """Check how many same-file Python feature pairs in CooperBench touch disjoint AST closures."""
    same_file_py_pairs = 0
    clean_merge_py_pairs = 0
    disjoint_ast_closures = 0
    eval_latencies_ms: List[float] = []

    for repo_name, num, f1_id, f2_id in pairs():
        t = task(repo_name, num)
        f1, f2 = t.features[f1_id], t.features[f2_id]
        shared_py = [p for p in (set(f1.files) & set(f2.files)) if p.endswith(".py")]
        if not shared_py:
            continue
        same_file_py_pairs += 1
        is_textual = (min(f1_id, f2_id), max(f1_id, f2_id)) in t.textual
        if not is_textual:
            clean_merge_py_pairs += 1

        all_disjoint = True
        for path in shared_py:
            base = f1.base(path) or ""
            after1 = f1.after(path) or ""
            after2 = f2.after(path) or ""
            if not base:
                all_disjoint = False
                break
            syms1 = _changed_python_symbols(base, after1)
            syms2 = _changed_python_symbols(base, after2)
            if not syms1 or not syms2:
                all_disjoint = False
                break
            query1 = "py:" + ",".join(sorted(syms1))
            query2 = "py:" + ",".join(sorted(syms2))
            p2_base, dt_2b = timed(functools.partial(evaluate_projection, base, query2))
            p2_after1, dt_2a = timed(functools.partial(evaluate_projection, after1, query2))
            p1_base, dt_1b = timed(functools.partial(evaluate_projection, base, query1))
            p1_after2, dt_1a = timed(functools.partial(evaluate_projection, after2, query1))
            eval_latencies_ms.append((dt_2b + dt_2a + dt_1b + dt_1a) * 250.0)
            if (
                p2_base is None
                or p2_after1 is None
                or p2_base.digest != p2_after1.digest
                or p1_base is None
                or p1_after2 is None
                or p1_base.digest != p1_after2.digest
            ):
                all_disjoint = False
                break
        if all_disjoint and not is_textual:
            disjoint_ast_closures += 1

    return {
        "same_file_py_pairs": same_file_py_pairs,
        "clean_merge_same_file_py_pairs": clean_merge_py_pairs,
        "disjoint_ast_closure_pairs": disjoint_ast_closures,
        "disjoint_share_of_clean_same_file": (
            disjoint_ast_closures / clean_merge_py_pairs if clean_merge_py_pairs else 0.0
        ),
        "eval_ms_median": median(eval_latencies_ms) if eval_latencies_ms else 0.0,
    }


def _augment_skill_for_projection(skill_file: str) -> None:
    with open(skill_file, encoding="utf-8") as handle:
        txt = handle.read()
    addition = (
        "\nWhen inspecting a specific Python function/class in a shared module "
        '(such as `get_user` in `users.py`), pass `projection="py:<symbol>"` '
        '(for example `read(path="users.py", projection="py:get_user")`) so unrelated '
        "additions in that module do not trigger false notifications.\n"
    )
    if addition not in txt:
        with open(skill_file, "w", encoding="utf-8") as handle:
            handle.write(txt + addition)


def _projection_prompt(agent_name: str, task_body: str, use_proj_hint: bool) -> str:
    base = prompt(agent_name, task_body)
    if not use_proj_hint:
        return base
    return base.replace(
        "Read users.py first to see how get_user is called.",
        'Read users.py with projection="py:get_user" first to see how get_user is called.',
    )


def _run_one_projection_pair(pair_name: str, rep: int, force: bool = False) -> Dict[str, Any]:
    run_name = f"{pair_name}-proj-r{rep}"
    log_dir = os.path.join(LOGS_DIR, run_name)
    summary_path = os.path.join(log_dir, "summary.json")
    if not force and os.path.exists(summary_path):
        try:
            with open(summary_path, encoding="utf-8") as handle:
                cached = json.load(handle)
            if isinstance(cached, dict) and "correct" in cached:
                return cached
        except (OSError, ValueError):
            pass

    os.makedirs(log_dir, exist_ok=True)
    work = scratch(f"rtxn-proj-live-{run_name}-")
    try:
        env_root = os.path.join(work, "env")
        os.makedirs(env_root)
        bootstrap(env_root, SEED, ACCEPTANCE).store.close()

        pair = PAIRS[pair_name]
        agents = (
            Agent("A", pair.provider_task, "provider", prompt("A", pair.provider_prompt)),
            Agent(
                "B",
                CONSUMER_TASK,
                "consumer",
                _projection_prompt("B", CONSUMER_PROMPT, use_proj_hint=True),
            ),
        )
        ns = argparse.Namespace(model=MODEL, max_credits=30.0)
        procs: Dict[str, subprocess.Popen[bytes]] = {}
        ended: Dict[str, float] = {}
        started = time.time()
        with contextlib.ExitStack() as stack:
            try:
                for ag in agents:
                    cfg = write_agent_config(env_root, ag.name, ag.task, REACTIVE, ACCEPTANCE)
                    _augment_skill_for_projection(cfg.skill)
                    route_through_barrier(cfg, work, ag, hold_timeout=180.0)
                    cwd = os.path.join(work, f"{ag.name}-cwd")
                    os.makedirs(cwd, exist_ok=True)
                    out_h = stack.enter_context(
                        open(os.path.join(work, f"{ag.name}-events.jsonl"), "wb")
                    )
                    err_h = stack.enter_context(
                        open(os.path.join(work, f"{ag.name}-stderr.txt"), "wb")
                    )
                    procs[ag.name] = subprocess.Popen(
                        copilot_argv(cfg, ag, work, ns),
                        cwd=cwd,
                        stdin=subprocess.DEVNULL,
                        stdout=out_h,
                        stderr=err_h,
                        start_new_session=True,
                    )

                while len(ended) < len(procs):
                    for nm, pr in procs.items():
                        if nm not in ended and pr.poll() is not None:
                            ended[nm] = time.time()
                    if len(ended) < len(procs) and time.time() > started + 420.0:
                        for nm, pr in procs.items():
                            if nm not in ended:
                                stop(pr)
                                ended[nm] = time.time()
                    time.sleep(0.4)
            finally:
                for pr in procs.values():
                    if pr.poll() is None:
                        stop(pr)
                for pr in procs.values():
                    pr.wait()
        time.sleep(0.6)

        for nm in ("A", "B"):
            _session_events(
                os.path.join(work, f"{nm}-events.jsonl"),
                os.path.join(log_dir, f"{nm}-events.jsonl"),
            )
            _copy(
                os.path.join(work, f"{nm}-usage.json"),
                os.path.join(log_dir, f"{nm}-usage.json"),
            )
            _copy(
                os.path.join(work, f"{nm}-mcp.jsonl"),
                os.path.join(log_dir, f"{nm}-mcp.jsonl"),
            )

        env = open_environment(env_root, ACCEPTANCE)
        try:
            main_oid = env.repo.resolve(MAIN_REF)
            tasks = [pair.provider_task, CONSUMER_TASK]
            report = env.validator.validate(env.repo, main_oid, tasks)
            passed = int(report.passed)
        finally:
            env.store.close()

        b_calls, _ = read_proxy_log(os.path.join(log_dir, "B-mcp.jsonl"))
        b_use = usage(log_dir, "B")
        a_use = usage(log_dir, "A")
        b_notified = int(
            any(c.footer or c.name == "notifications" for c in b_calls)
            or any(c.name == "commit" and c.text.startswith("STALE") for c in b_calls)
        )
        res = {
            "run": run_name,
            "pair": pair_name,
            "mode": "projection",
            "rep": rep,
            "correct": passed,
            "b_notified": b_notified,
            "b_calls": len(b_calls),
            "b_tokens": int(b_use["input"] + b_use["output"]),
            "b_credits": round(float(b_use["credits"]), 3),
            "a_credits": round(float(a_use["credits"]), 3),
            "b_active_s": round(float(b_use["api_s"]), 2),
            "wall_s": round(max(ended.values()) - started, 2),
        }
        with open(summary_path, "w", encoding="utf-8") as handle:
            json.dump(res, handle, indent=2)
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _load_recorded_projection(logs_dir: str, pair_name: str, rep: int) -> Dict[str, Any]:
    run_name = f"{pair_name}-proj-r{rep}"
    log_dir = os.path.join(logs_dir, run_name)
    summary_path = os.path.join(log_dir, "summary.json")
    if not os.path.exists(summary_path):
        raise FileNotFoundError(f"Missing recorded projection summary: {summary_path}")
    for nm in ("A", "B"):
        for suffix in ("events.jsonl", "usage.json", "mcp.jsonl"):
            req = os.path.join(log_dir, f"{nm}-{suffix}")
            if not os.path.exists(req):
                raise FileNotFoundError(f"Missing recorded projection evidence: {req}")
    with open(summary_path, encoding="utf-8") as handle:
        return dict(json.load(handle))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run live Copilot CLI projection pairs")
    parser.add_argument(
        "--from-log",
        action="store_true",
        help="Recompute static CooperBench AST slices and rebuild live projection CSVs from logs",
    )
    parser.add_argument("--logs", default=LOGS_DIR, help="Recorded projection logs directory")
    parser.add_argument("--force", action="store_true", help="Ignore cached live run summaries")
    parser.add_argument("--workers", type=int, default=3, help="Parallel live pair workers")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    static_stats = evaluate_cooperbench_static()
    write_csv("projection_cooperbench.csv", [static_stats], list(static_stats.keys()))
    logger.info("CooperBench static AST projection stats: %s", static_stats)

    if args.live or args.from_log:
        jobs = [(pair_name, rep) for pair_name in LIVE_PAIRS for rep in range(1, LIVE_REPS + 1)]
        runs: List[Dict[str, Any]] = []
        if args.from_log:
            for p, r in jobs:
                runs.append(_load_recorded_projection(args.logs, p, r))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
                futs = [pool.submit(_run_one_projection_pair, p, r, args.force) for p, r in jobs]
                for fut in concurrent.futures.as_completed(futs):
                    row = fut.result()
                    logger.info(
                        "Projection live %s: correct=%d notified=%d b_tokens=%d b_calls=%d",
                        row["run"],
                        row["correct"],
                        row["b_notified"],
                        row["b_tokens"],
                        row["b_calls"],
                    )
                    runs.append(row)
        runs.sort(key=lambda x: (str(x["pair"]), int(x["rep"])))
        write_csv(
            "projection_live_runs.csv",
            runs,
            (
                "run",
                "pair",
                "mode",
                "rep",
                "correct",
                "b_notified",
                "b_calls",
                "b_tokens",
                "b_credits",
                "a_credits",
                "b_active_s",
                "wall_s",
            ),
        )
        summaries: list[ProjectionSummaryRow] = []
        for p_name in LIVE_PAIRS:
            sub = [r for r in runs if r["pair"] == p_name]
            summaries.append(
                {
                    "pair": p_name,
                    "mode": "projection",
                    "runs": len(sub),
                    "correct": sum(int(r["correct"]) for r in sub),
                    "b_notified": sum(int(r["b_notified"]) for r in sub),
                    "b_calls_median": median([float(r["b_calls"]) for r in sub]),
                    "b_tokens_median": int(median([float(r["b_tokens"]) for r in sub])),
                    "b_credits_median": median([float(r["b_credits"]) for r in sub]),
                    "b_active_s_median": median([float(r["b_active_s"]) for r in sub]),
                }
            )
        write_csv(
            "projection_summary.csv",
            summaries,
            (
                "pair",
                "mode",
                "runs",
                "correct",
                "b_notified",
                "b_calls_median",
                "b_tokens_median",
                "b_credits_median",
                "b_active_s_median",
            ),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
