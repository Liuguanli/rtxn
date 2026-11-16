"""Trace-driven replay of CooperBench feature pairs and groups under eight methods.

Each run replays the gold patches of a set of features (``bench.realbench_data``) with one
scripted agent per feature (``bench.realbench_agents``) on the real code of every system:
rtxn's gateway and coordinator, STORM's Manager, Claim Plane's admission engine, and
``git merge-file``. The recorded Docker test outcomes of CooperBench decide which trees
break which features. Agents act in rounds; each agent acts in a round with its own fixed
probability (its speed), so agents finish at different times, the same way in every method.

Usage (repository root; Python 3.10 or later, which STORM and Claim Plane need; the paper
used 3.12; ``bash eval/setup.sh baselines`` installs both at pinned commits)::

    python -B -m bench.realbench --quick     # three pairs, every method, printed
    python -B -m bench.realbench             # pairs and groups -> results/realbench_*.csv
    python -B -m bench.realbench_summary     # tables and plot data of paper §5.3
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import math
import os
import random
import shutil
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF

from .common import RESULTS, write_csv
from .realbench_agents import (COORD, IDLE, PLANNED, REPAIR, TEST_EVENTS, TEXT_EVENTS, WASTED,
                               Agent, IsolatedAgent, OracleValidator, RtxnAgent, StormAgent,
                               World, storm_manager, world_paths)
from .realbench_data import Oracle, Task, Tree, claim_plane, pairs, task

METHODS = ("serial", "occ", "ctr", "reactive", "naive", "mq", "claim", "storm")
RTXN_MODES = {"serial": REACTIVE, "occ": OCC, "ctr": CTR, "reactive": REACTIVE}
SEEDS = (1, 2, 3)
GROUP_SIZES = (3, 4, 6, 8)
GROUPS_PER_TASK = 5
ROUND_LIMIT = 20_000
Job = Tuple[str, str, Tuple[int, ...], str, int]   # repo, task, members, kind, seed
FIELDS = ("repo", "task", "members", "k", "kind", "method", "seed", "plan", "planned",
          "coord", "repair", "wasted", "calls", "idle", "makespan", "detect", "progress",
          "broken", "lost", "dirty_tests", "rejections", "notifications", "aborts",
          "events", "seconds")


def schedule(world: World, agents: Sequence[Agent], key: str, serial: bool) -> int:
    """Run the agents to completion in rounds and return the makespan in rounds."""
    speed = {a.n: 0.5 + 0.5 * random.Random(f"{key}:{a.n}").random() for a in agents}
    turns = {a.n: random.Random(f"{key}:{a.n}:turns") for a in agents}
    shuffle = random.Random(f"{key}:order")
    queue = list(agents)
    random.Random(f"{key}:serial").shuffle(queue)
    runs = {a.n: a.run() for a in agents}
    while not all(a.finished for a in agents):
        world.round += 1
        if world.round > ROUND_LIMIT:
            raise RuntimeError(f"{world.task.key} {world.members}: over {ROUND_LIMIT} rounds")
        draw = {a.n: turns[a.n].random() for a in agents}  # one draw per agent per round
        order = list(agents)
        shuffle.shuffle(order)
        if serial:
            order = [next(a for a in queue if not a.finished)]
        for agent in order:
            if not agent.finished and draw[agent.n] < speed[agent.n]:
                next(runs[agent.n])
                if agent.finished:
                    agent.finish_round = world.round
    return world.round


def disk_tree(root: str, paths: Sequence[str]) -> Dict[str, Optional[str]]:
    out: Dict[str, Optional[str]] = {}
    for path in paths:
        full = os.path.join(root, path)
        if os.path.exists(full):
            with open(full, encoding="utf-8", newline="") as handle:
                out[path] = handle.read()
        else:
            out[path] = None
    return out


def setup(world: World, method: str, base: Tree, tmp: str,
          stack: ExitStack) -> Tuple[List[Agent], Callable[[], Tree]]:
    """The agents of one run and a function returning the final shared tree."""
    members = world.members
    seed = {p: text for p, text in base.items() if text is not None}
    if method in RTXN_MODES:
        root, acceptance = os.path.join(tmp, "env"), os.path.join(tmp, "acceptance")
        os.makedirs(root)
        os.makedirs(acceptance)
        env = bootstrap(root, seed, acceptance)
        stack.callback(env.store.close)
        env = dataclasses.replace(env, validator=OracleValidator(world.oracle, world.paths))
        coordinator = Coordinator(env, RTXN_MODES[method])
        agents: List[Agent] = [RtxnAgent(world, n, Session(env, coordinator, f"a{n}"))
                               for n in members]

        def main_tree() -> Tree:
            repo = env.repo
            blobs = repo.tree_map(repo.resolve(MAIN_REF))
            return {p: repo.get_blob(blobs[p]) if p in blobs else None for p in world.paths}
        return agents, main_tree
    if method == "storm":
        workspace = os.path.join(tmp, "workspace")
        for path, text in seed.items():
            full = os.path.join(workspace, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
        manager = storm_manager()(workspace)
        loop = asyncio.new_event_loop()
        stack.callback(loop.close)
        return ([StormAgent(world, n, manager, loop) for n in members],
                lambda: disk_tree(workspace, world.paths))
    world.main = dict(base)
    return ([IsolatedAgent(world, n, ci=method != "naive", claim=method == "claim")
             for n in members], lambda: dict(world.main))


def classify(world: World, method: str, kind: str, broken: bool) -> Tuple[str, float]:
    """When the run's conflict was found: the phase of the first relevant event. A semantic
    conflict is found by a test, gate, or CI run; waiting for a claim only avoids overlap."""
    if kind == "semantic":
        if broken:
            return "broken", math.nan
        relevant = TEST_EVENTS
    elif method == "serial" or any(e.kind == "blocked" for e in world.events):
        return "serialized", math.nan
    else:
        relevant = TEXT_EVENTS if kind == "textual" else TEXT_EVENTS | TEST_EVENTS
    first = next((e for e in world.events if e.kind in relevant), None)
    return (first.phase, first.progress) if first else ("none", math.nan)


def run(t: Task, members: Tuple[int, ...], method: str, seed: int, kind: str) -> Dict[str, object]:
    started = time.perf_counter()
    world = World(t, members, Oracle(t, frozenset(members)), world_paths(t, members))
    base = {p: t.base.get(p) for p in world.paths}
    key = f"{seed}:{t.key}:{'+'.join(map(str, members))}"
    tmp = tempfile.mkdtemp(prefix="rtxn-rb-")
    try:
        with ExitStack() as stack:
            agents, final = setup(world, method, base, tmp, stack)
            makespan = schedule(world, agents, key, method == "serial")
            tree = final()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    calls: Counter = Counter()
    for agent in agents:
        calls.update(agent.calls)
    broken = world.oracle.broken(tree, members)
    detect, progress = classify(world, method, kind, bool(broken))
    events = Counter(e.kind for e in world.events)
    repo, number = t.key.split("/")
    work = calls[PLANNED] + calls[COORD] + calls[REPAIR] + calls[WASTED]
    return {"repo": repo, "task": number, "members": "+".join(map(str, members)),
            "k": len(members), "kind": kind, "method": method, "seed": seed,
            "plan": sum(a.plan for a in agents), "planned": calls[PLANNED],
            "coord": calls[COORD], "repair": calls[REPAIR], "wasted": calls[WASTED],
            "calls": work, "idle": calls[IDLE], "makespan": makespan, "detect": detect,
            "progress": progress, "broken": len(broken),
            "lost": sum(not t.features[n].present(tree) for n in members),
            "dirty_tests": world.dirty_tests, "rejections": events["reject"],
            "notifications": events["notify"], "aborts": events["abort"],
            "events": len(world.events), "seconds": time.perf_counter() - started}


def job(spec: Job) -> List[Dict[str, object]]:
    logging.disable(logging.INFO)  # STORM's imports install a root handler; keep runs quiet
    repo, number, members, kind, seed = spec
    t = task(repo, number)
    return [run(t, members, method, seed, kind) for method in METHODS]


def pair_jobs(seeds: Sequence[int]) -> List[Job]:
    out: List[Job] = []
    for repo, number, f1, f2 in pairs():
        t = task(repo, number)
        pair = (min(f1, f2), max(f1, f2))
        kind = "textual" if pair in t.textual else "semantic" if pair in t.semantic else "clean"
        out.extend((repo, number, pair, kind, seed) for seed in seeds)
    return out


def group_jobs(sizes: Sequence[int], per_task: int, seeds: Sequence[int]) -> List[Job]:
    """``per_task`` seeded k-feature subsets of every task with at least k features."""
    out: List[Job] = []
    for repo, number in sorted({(r, n) for r, n, _, _ in pairs()}):
        features = sorted(task(repo, number).features)
        for k in sizes:
            if len(features) < k:
                continue
            rng = random.Random(f"group:{repo}/{number}:{k}")
            chosen: List[Tuple[int, ...]] = []
            while len(chosen) < min(per_task, math.comb(len(features), k)):
                members = tuple(sorted(rng.sample(features, k)))
                if members not in chosen:
                    chosen.append(members)
            out.extend((repo, number, m, "group", seed) for m in chosen for seed in seeds)
    return out


def job_key(spec: Job) -> str:
    repo, number, members, kind, seed = spec
    return f"{repo}/{number}:{'+'.join(map(str, members))}:{kind}:{seed}"


def load_journal(path: str) -> Dict[str, List[Dict[str, object]]]:
    """Rows of the jobs a previous, interrupted run finished; a torn last line is rerun."""
    done: Dict[str, List[Dict[str, object]]] = {}
    if not os.path.exists(path):
        return done
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                print(f"{path}:{number}: incomplete entry, rerunning its job", flush=True)
                continue
            done[entry["key"]] = entry["rows"]
    return done


def execute(jobs: Sequence[Job], workers: int, label: str,
            journal: Optional[str] = None) -> List[Dict[str, object]]:
    """Run ``jobs``; with ``journal``, append each job's rows to it and skip jobs found in it."""
    finished = load_journal(journal) if journal else {}
    rows: List[Dict[str, object]] = [r for spec in jobs for r in finished.get(job_key(spec), ())]
    todo = [spec for spec in jobs if job_key(spec) not in finished]
    if finished:
        print(f"{label}: resuming, {len(jobs) - len(todo)} of {len(jobs)} jobs journaled", flush=True)
    started = time.perf_counter()
    with ExitStack() as stack:
        log = stack.enter_context(open(journal, "a", encoding="utf-8")) if journal else None
        pool = stack.enter_context(ProcessPoolExecutor(max_workers=workers))
        futures = {pool.submit(job, spec): spec for spec in todo}
        for done, future in enumerate(as_completed(futures), 1):
            result = future.result()
            rows.extend(result)
            if log is not None:
                log.write(json.dumps({"key": job_key(futures[future]), "rows": result}) + "\n")
                log.flush()
            if done % 50 == 0 or done == len(todo):
                print(f"{label}: {done + len(jobs) - len(todo)}/{len(jobs)} jobs, "
                      f"{time.perf_counter() - started:.0f} s", flush=True)
    order = {m: i for i, m in enumerate(METHODS)}
    rows.sort(key=lambda r: (r["repo"], r["task"], r["k"], r["members"], r["seed"],
                             order[r["method"]]))
    return rows


def quick() -> int:
    specs = [("dspy_task", "8563", (1, 2), "semantic", 1)]
    for repo, number, f1, f2 in pairs():
        t = task(repo, number)
        pair = (min(f1, f2), max(f1, f2))
        if pair in t.textual and len(specs) == 1:
            specs.append((repo, number, pair, "textual", 1))
        elif pair not in t.textual and pair not in t.semantic and len(specs) == 2:
            specs.append((repo, number, pair, "clean", 1))
    show = ("method", "plan", "planned", "coord", "repair", "wasted", "idle", "makespan",
            "detect", "progress", "broken", "lost", "dirty_tests", "seconds")
    for spec in specs:
        print(f"== {spec[0]}/{spec[1]} {spec[2]} ({spec[3]})")
        for row in job(spec):
            print("  " + " ".join(f"{k}={row[k]:.3g}" if isinstance(row[k], float)
                                  else f"{k}={row[k]}" for k in show))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="three pairs, printed")
    parser.add_argument("--only", choices=("pairs", "groups"))
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 2))
    args = parser.parse_args(argv)
    storm_manager(), claim_plane()  # fail now, not in a worker, if a baseline is missing
    if args.quick:
        return quick()
    phases = (("pairs", lambda: pair_jobs(SEEDS)),
              ("groups", lambda: group_jobs(GROUP_SIZES, GROUPS_PER_TASK, SEEDS)))
    for label, jobs in phases:
        if args.only not in (None, label):
            continue
        journal = os.path.join(RESULTS, f".realbench_{label}.jsonl")
        os.makedirs(RESULTS, exist_ok=True)
        rows = execute(jobs(), args.workers, label, journal)
        print(write_csv(f"realbench_{label}.csv", rows, FIELDS))
        os.remove(journal)
    return 0


if __name__ == "__main__":
    sys.exit(main())
