"""Unforced cross-file AsynCodeBench replay and CoAgent launch-order comparison.

    python3 -B -m bench.xfile [--quick]

Evaluates two questions outside CooperBench's same-file oracle setting:
1. Unforced cross-file staleness across the 40 disjoint-file contracts of AsynCodeBench
   (no cross-file oracle test in the gate; seeded agent speeds produce both in-flight P1
   overlaps and Consumer-before-Producer P2 orderings).
2. Launch-fixed serialization order with worktree-revert inverses (CoAgent / MTPO) versus
   publication-order validation and notification (rtxn) on CooperBench feature pairs.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import dataclasses
import glob
import io
import json
import os
import random
import shutil
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, redirect_stdout
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple

from rtxn import notes
from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import Environment, bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF

from .common import RESULTS, write_csv
from .realbench import ROUND_LIMIT, schedule
from .realbench_agents import (
    COMMIT,
    COORD,
    IDLE,
    PLANNED,
    REPAIR,
    REPAIRED,
    WASTED,
    Agent,
    OracleValidator,
    RtxnAgent,
    World,
    storm_manager,
    world_paths,
)
from .realbench_data import Oracle, Tree, marker, merge3, pairs, task

DEFAULT_METRICS = os.path.join(
    os.environ.get("EVAL_ROOT", os.path.expanduser("~/Projects/metamirror-eval")),
    "AsynCodeBench", "manifests", "pilot", "v0.3", "metrics",
)
XFILE_SEEDS: Tuple[int, ...] = (1, 2, 3, 4, 5)
COAGENT_SEEDS: Tuple[int, ...] = (1, 2, 3)
HUNKS_PER_FILE = 2


@dataclass(frozen=True)
class CrossFileContract:
    task_id: str
    dependency_id: str
    dependency_type: str
    producer_files: Tuple[str, ...]
    consumer_files: Tuple[str, ...]


def load_disjoint_contracts(metrics_dir: str = DEFAULT_METRICS) -> List[CrossFileContract]:
    """Load the 40 disjoint-file producer->consumer contracts from AsynCodeBench."""
    contracts: List[CrossFileContract] = []
    manifest_paths = sorted(glob.glob(os.path.join(metrics_dir, "*_async_metrics.json")))
    if manifest_paths:
        for path in manifest_paths:
            with open(path, encoding="utf-8") as handle:
                manifest = json.load(handle)
            for pt in manifest["dependency_points"]:
                prod = tuple(sorted(set(pt["producer_files"])))
                cons = tuple(sorted(set(pt["consumer_files"])))
                if not (set(prod) & set(cons)):
                    contracts.append(
                        CrossFileContract(
                            manifest["task_id"],
                            pt["dependency_id"],
                            pt["dependency_type"],
                            prod,
                            cons,
                        )
                    )
        return contracts

    # CI fallback when external AsynCodeBench manifests are not checked out:
    # reconstruct exact file cardinalities from results/asyncodebench_dependencies.csv.
    csv_path = os.path.join(RESULTS, "asyncodebench_dependencies.csv")
    with open(csv_path, encoding="utf-8") as handle:
        for idx, row in enumerate(csv.DictReader(handle)):
            if int(row["disjoint"]) != 1:
                continue
            np, nc = int(row["producer_files"]), int(row["consumer_files"])
            prod = tuple(f"pkg_{idx}/prod_{i}.py" for i in range(np))
            cons = tuple(f"pkg_{idx}/cons_{i}.py" for i in range(nc))
            contracts.append(
                CrossFileContract(
                    row["task"], row["dependency_id"], row["dependency_type"], prod, cons
                )
            )
    return contracts


def _write_pass_checks(checks_dir: str, tasks: Sequence[str]) -> None:
    os.makedirs(checks_dir, exist_ok=True)
    for name in tasks:
        with open(os.path.join(checks_dir, f"task_{name}.py"), "w", encoding="utf-8") as h:
            h.write(
                "import unittest\nclass T(unittest.TestCase):\n"
                "    def test_module_ok(self):\n        self.assertTrue(True)\n"
            )


def _contract_version(text: Optional[str]) -> str:
    return "v1" if text and "CONTRACT=v1" in text else "v0"


def _derived_version(text: Optional[str]) -> str:
    return "v1" if text and "DERIVED_FROM=v1" in text else "v0"


class _SimpleRunner:
    """Lightweight round-driven coroutine wrapper for non-CooperBench two-agent traces."""

    def __init__(self, n: int, gen_fn) -> None:
        self.n = n
        self._gen_fn = gen_fn
        self.finished = False
        self.finish_round = 0
        self.calls: Counter = Counter()

    def spend(self, kind: str) -> str:
        self.calls[kind] += 1
        return kind

    def run(self) -> Iterator[str]:
        return self._gen_fn(self)


def _schedule_pair(
    agents: Sequence[_SimpleRunner],
    key: str,
    serial: bool = False,
    *,
    steps: list[tuple[int, str]] | None = None,
) -> int:
    speed = {a.n: 0.5 + 0.5 * random.Random(f"{key}:{a.n}").random() for a in agents}
    turns = {a.n: random.Random(f"{key}:{a.n}:turns") for a in agents}
    shuffle = random.Random(f"{key}:order")
    queue = list(agents)
    random.Random(f"{key}:serial").shuffle(queue)
    runs = {a.n: a.run() for a in agents}
    rnd = 0
    while not all(a.finished for a in agents):
        rnd += 1
        if rnd > ROUND_LIMIT:
            raise RuntimeError(f"{key}: exceeded {ROUND_LIMIT} rounds")
        draw = {a.n: turns[a.n].random() for a in agents}
        order = [next(a for a in queue if not a.finished)] if serial else list(agents)
        if not serial:
            shuffle.shuffle(order)
        for agent in order:
            if not agent.finished and draw[agent.n] < speed[agent.n]:
                kind = next(runs[agent.n])
                if steps is not None:
                    steps.append((agent.n, kind))
                if agent.finished:
                    agent.finish_round = rnd
    return rnd


def _run_xfile_rtxn(
    contract: CrossFileContract,
    mode: str,
    pin_views: bool,
    key: str,
    *,
    inspect_views: bool = False,
) -> Dict[str, object]:
    tmp = tempfile.mkdtemp(prefix="rtxn-xf-")
    try:
        root, checks = os.path.join(tmp, "env"), os.path.join(tmp, "checks")
        os.makedirs(root)
        _write_pass_checks(checks, ("producer", "consumer"))
        seed = {p: f"# {p}\nCONTRACT=v0\n" for p in contract.producer_files}
        seed.update({p: f"# {p}\nDERIVED_FROM=init\n" for p in contract.consumer_files})
        env = None
        try:
            env = bootstrap(root, seed, checks)
            coord = Coordinator(env, mode)
            sp = Session(env, coord, "P")
            sc = Session(env, coord, "C")
            pub_order: List[str] = []
            consumer_commit = ""

            def prod_gen(ag: _SimpleRunner) -> Iterator[str]:
                sp.begin("producer")
                yield ag.spend(PLANNED)
                for p in contract.producer_files:
                    sp.read(p)
                    yield ag.spend(PLANNED)
                for p in contract.producer_files:
                    for h in range(1, HUNKS_PER_FILE + 1):
                        sp.write(p, f"# {p}\nCONTRACT=v1\nhunk={h}\n")
                        yield ag.spend(PLANNED)
                yield ag.spend(PLANNED)  # module unit test
                out = sp.commit()
                assert out.status == "PUBLISHED", out.render()
                pub_order.append("P")
                ag.finished = True
                yield ag.spend(PLANNED)

            def cons_gen(ag: _SimpleRunner) -> Iterator[str]:
                nonlocal consumer_commit
                for _ in range(10):
                    sc.begin("consumer", views=contract.consumer_files if pin_views else ())
                    yield ag.spend(PLANNED)
                    assumed = "v0"
                    for p in contract.producer_files:
                        if mode == REACTIVE and sc.pending() > 0:
                            sc.refresh()
                            yield ag.spend(COORD)
                        res = sc.read(p)
                        assumed = _contract_version(res)
                        yield ag.spend(PLANNED)
                    for p in contract.consumer_files:
                        if mode == REACTIVE and sc.pending() > 0:
                            sc.refresh()
                            yield ag.spend(COORD)
                            assumed = _contract_version(sc.read(contract.producer_files[0]))
                            yield ag.spend(REPAIR)
                        sc.read(p)
                        yield ag.spend(PLANNED)

                    written: List[str] = []
                    for p in contract.consumer_files:
                        for h in range(1, HUNKS_PER_FILE + 1):
                            if mode == REACTIVE and sc.pending() > 0:
                                sc.refresh()
                                yield ag.spend(COORD)
                                assumed = _contract_version(sc.read(contract.producer_files[0]))
                                yield ag.spend(REPAIR)
                                for wp in written:
                                    sc.write(wp, f"# {wp}\nDERIVED_FROM={assumed}\nhunk=2\n")
                                    yield ag.spend(REPAIR)
                            sc.write(p, f"# {p}\nDERIVED_FROM={assumed}\nhunk={h}\n")
                            yield ag.spend(PLANNED)
                        written.append(p)

                    # Module test step
                    if mode == REACTIVE and sc.pending() > 0:
                        sc.refresh()
                        yield ag.spend(COORD)
                        assumed = _contract_version(sc.read(contract.producer_files[0]))
                        yield ag.spend(REPAIR)
                        for wp in contract.consumer_files:
                            sc.write(wp, f"# {wp}\nDERIVED_FROM={assumed}\nhunk=2\n")
                            yield ag.spend(REPAIR)
                    yield ag.spend(PLANNED)

                    while True:
                        out = sc.commit()
                        if out.status == "PUBLISHED":
                            consumer_commit = out.commit or ""
                            pub_order.append("C")
                            ag.finished = True
                            yield ag.spend(PLANNED)
                            return
                        if out.status == "ABORTED":
                            spent = sum(ag.calls.values())
                            ag.calls.clear()
                            ag.calls[WASTED] = spent + 1
                            yield WASTED
                            break
                        assert out.status == "STALE", out.render()
                        yield ag.spend(PLANNED)
                        sc.refresh()
                        yield ag.spend(COORD)
                        assumed = _contract_version(sc.read(contract.producer_files[0]))
                        yield ag.spend(REPAIR)
                        for wp in contract.consumer_files:
                            sc.write(wp, f"# {wp}\nDERIVED_FROM={assumed}\nhunk=2\n")
                            yield ag.spend(REPAIR)
                        yield ag.spend(REPAIR)  # re-run module test

            p_ag = _SimpleRunner(1, prod_gen)
            c_ag = _SimpleRunner(2, cons_gen)
            steps: list[tuple[int, str]] = []
            makespan = _schedule_pair((p_ag, c_ag), key, steps=steps if inspect_views else None)
            main_oid = env.repo.resolve(MAIN_REF)
            c_blobs = [env.repo.get_blob(env.repo.blob_at(main_oid, p)) for p in contract.consumer_files]
            stale = any(_derived_version(txt) != "v1" for txt in c_blobs)
            warnings = notes.stale_notes(env) if pin_views or inspect_views else []
            p_first = pub_order[0] == "P"
            calls = sum((p_ag.calls + c_ag.calls).values())
            result: dict[str, object] = {
                "makespan": makespan,
                "calls": calls,
                "p_before_c": int(p_first),
                "stale": int(stale),
                "inflight_stale": int(stale and p_first),
                "postcommit_stale": int(stale and not p_first),
                "unflagged_stale": int(stale and not warnings),
            }
            if inspect_views:
                result.update(_view_evidence(env, contract, consumer_commit, warnings))
                result["calls_by_kind"] = dict(p_ag.calls + c_ag.calls)
                result["steps"] = [["P" if n == 1 else "C", k] for n, k in steps]
                # Only the final producer message can additionally name persistent holders.
                result["trace"] = [
                    [r.actor, r.call, r.result.partition("; notify ")[0]] for r in env.trace.rows
                ]
            return result
        finally:
            if env is not None:
                env.store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _view_evidence(
    env: Environment, contract: CrossFileContract, commit: str, warnings: Sequence[notes.StaleNote]
) -> dict[str, object]:
    """Observe publication contents, pull results and durable notices independently."""
    tree = env.repo.tree_map(commit)
    files = contract.producer_files + contract.consumer_files
    blobs = env.repo.cat_blobs([tree[p] for p in files])
    versions = {}
    for path in files:
        marker = b"CONTRACT=" if path in contract.producer_files else b"DERIVED_FROM="
        lines = blobs[tree[path]].splitlines()
        versions[path] = next((v for v in ("v0", "v1") if marker + v.encode() in lines), "unknown")
    head = env.repo.resolve(MAIN_REF)
    final = env.repo.tree_map(head)
    if any(final[p] != tree[p] for p in contract.consumer_files) or any(
        "CONTRACT=v1" not in env.repo.get_blob(final[p]).splitlines()
        for p in contract.producer_files
    ):
        raise ValueError("Expected one source update and immutable consumer outputs")
    pins = env.store.conn.execute(
        "SELECT r.path, t.id, r.blob FROM read_set r JOIN txn t ON t.id=r.txn "
        "WHERE t.state='NOTE' AND r.is_input=1 ORDER BY 1,2"
    ).fetchall()
    queued = env.store.conn.execute(
        "SELECT n.target, t.id, n.kind, n.old_value, n.new_value, n.cause "
        "FROM notification n JOIN txn t ON t.id=n.txn "
        "WHERE t.state='NOTE' AND n.delivered=0 ORDER BY 1,2,3"
    )
    return {
        "at_commit": versions,
        "versions": {p: [tree[p], final[p]] for p in contract.producer_files},
        "pins": [[p, holder.removeprefix(notes.NOTE_PREFIX), blob] for p, holder, blob in pins],
        "flagged": sorted(w.path for w in warnings),
        "direct": sorted(
            [d.target if d.kind == "file" else f"{d.kind}:{d.target}", w.path]
            for w in warnings
            if w.via is None
            for d in w.deltas
        ),
        "queued": [
            [
                target if kind == "file" else f"{kind}:{target}",
                holder.removeprefix(notes.NOTE_PREFIX),
                old,
                new,
                cause == head,
            ]
            for target, holder, kind, old, new, cause in queued
        ],
    }


def _run_xfile_git_or_coagent(contract: CrossFileContract, method: str, key: str) -> Dict[str, object]:
    """Isolated Git/MQ (identical without cross-file CI), serial, or CoAgent launch-order."""
    main: Dict[str, str] = {p: f"# {p}\nCONTRACT=v0\n" for p in contract.producer_files}
    main.update({p: f"# {p}\nDERIVED_FROM=init\n" for p in contract.consumer_files})
    pub_order: List[str] = []
    # Launch order for CoAgent:
    launch = [1, 2]
    random.Random(f"{key}:serial").shuffle(launch)
    p_precedes_c = launch[0] == 1
    p_done = False
    c_read_v0 = False
    c_invalidated = False

    def prod_gen(ag: _SimpleRunner) -> Iterator[str]:
        nonlocal p_done, c_invalidated
        view = dict(main)
        yield ag.spend(PLANNED)
        for _ in contract.producer_files:
            yield ag.spend(PLANNED)
        for p in contract.producer_files:
            for h in range(1, HUNKS_PER_FILE + 1):
                view[p] = f"# {p}\nCONTRACT=v1\nhunk={h}\n"
                yield ag.spend(PLANNED)
        yield ag.spend(PLANNED)
        for p in contract.producer_files:
            main[p] = view[p]
        p_done = True
        if method == "coagent" and p_precedes_c and c_read_v0:
            c_invalidated = True
        pub_order.append("P")
        ag.finished = True
        yield ag.spend(PLANNED)

    def cons_gen(ag: _SimpleRunner) -> Iterator[str]:
        nonlocal c_read_v0, c_invalidated
        view = dict(main)
        yield ag.spend(PLANNED)
        assumed = "v0"
        for p in contract.producer_files:
            assumed = _contract_version(main[p] if method == "coagent" else view[p])
            if assumed == "v0":
                c_read_v0 = True
            yield ag.spend(PLANNED)
        for _ in contract.consumer_files:
            if method == "coagent" and c_invalidated:
                c_invalidated = False
                assumed = "v1"
                yield ag.spend(COORD)
            yield ag.spend(PLANNED)
        written: List[str] = []
        for p in contract.consumer_files:
            for h in range(1, HUNKS_PER_FILE + 1):
                if method == "coagent" and c_invalidated:
                    c_invalidated = False
                    assumed = "v1"
                    yield ag.spend(COORD)
                    for wp in written:
                        view[wp] = f"# {wp}\nDERIVED_FROM=v1\nhunk=2\n"
                        yield ag.spend(REPAIR)
                view[p] = f"# {p}\nDERIVED_FROM={assumed}\nhunk={h}\n"
                yield ag.spend(PLANNED)
            written.append(p)
        yield ag.spend(PLANNED)

        # In CoAgent, if P precedes C in launch order, C waits or repairs once P finishes:
        if method == "coagent" and p_precedes_c:
            while not p_done:
                yield ag.spend(IDLE)
            if c_invalidated or assumed != "v1":
                c_invalidated = False
                assumed = "v1"
                yield ag.spend(COORD)
                yield ag.spend(REPAIR)  # reread producer
                for wp in contract.consumer_files:
                    view[wp] = f"# {wp}\nDERIVED_FROM=v1\nhunk=2\n"
                    yield ag.spend(REPAIR)
                yield ag.spend(REPAIR)  # re-test
        for p in contract.consumer_files:
            main[p] = view[p]
        pub_order.append("C")
        ag.finished = True
        yield ag.spend(PLANNED)

    p_ag = _SimpleRunner(1, prod_gen)
    c_ag = _SimpleRunner(2, cons_gen)
    makespan = _schedule_pair((p_ag, c_ag), key, serial=(method == "serial"))
    stale = any(_derived_version(main[p]) != "v1" for p in contract.consumer_files)
    p_first = pub_order[0] == "P"
    calls = sum((p_ag.calls + c_ag.calls).values()) - p_ag.calls[IDLE] - c_ag.calls[IDLE]
    return {
        "makespan": makespan,
        "calls": calls,
        "p_before_c": int(p_first),
        "stale": int(stale),
        "inflight_stale": int(stale and p_first),
        "postcommit_stale": int(stale and not p_first),
        "unflagged_stale": int(stale),
    }


def _run_xfile_storm(contract: CrossFileContract, key: str) -> Optional[Dict[str, object]]:
    try:
        mgr_cls = storm_manager()
    except ImportError:
        return None
    tmp = tempfile.mkdtemp(prefix="storm-xf-")
    loop = asyncio.new_event_loop()
    try:
        for p in contract.producer_files:
            full = os.path.join(tmp, p)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as h:
                h.write(f"# {p}\nCONTRACT=v0\n")
        for p in contract.consumer_files:
            full = os.path.join(tmp, p)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as h:
                h.write(f"# {p}\nDERIVED_FROM=init\n")
        mgr = mgr_cls(tmp)
        pub_order: List[str] = []

        def prod_gen(ag: _SimpleRunner) -> Iterator[str]:
            vers: Dict[str, int] = {}
            base: Dict[str, str] = {}
            yield ag.spend(PLANNED)
            for p in contract.producer_files:
                with redirect_stdout(io.StringIO()):
                    rd = loop.run_until_complete(mgr.read_file("P", p))
                vers[p], base[p] = rd.version, rd.content
                yield ag.spend(PLANNED)
            for p in contract.producer_files:
                for h in range(1, HUNKS_PER_FILE + 1):
                    while True:
                        new_txt = f"# {p}\nCONTRACT=v1\nhunk={h}\n"
                        with redirect_stdout(io.StringIO()):
                            resp = loop.run_until_complete(
                                mgr.write_file("P", p, new_txt, expected_version=vers[p],
                                               snapshot=dict(vers), base_content=base[p])
                            )
                        if resp.success:
                            vers[p], base[p] = resp.new_version or vers[p] + 1, new_txt
                            yield ag.spend(PLANNED)
                            break
                        with redirect_stdout(io.StringIO()):
                            rd = loop.run_until_complete(mgr.read_file("P", p))
                        vers[p], base[p] = rd.version, rd.content
                        yield ag.spend(IDLE)
            yield ag.spend(PLANNED)
            pub_order.append("P")
            ag.finished = True
            yield ag.spend(PLANNED)

        def _storm_write_one(ag: _SimpleRunner, vers: Dict[str, int], base: Dict[str, str],
                             target: str, content_fn, kind: str) -> Iterator[str]:
            while True:
                txt = content_fn()
                with redirect_stdout(io.StringIO()):
                    resp = loop.run_until_complete(
                        mgr.write_file("C", target, txt, expected_version=vers[target],
                                       snapshot=dict(vers), base_content=base[target])
                    )
                if resp.success:
                    vers[target], base[target] = resp.new_version or vers[target] + 1, txt
                    yield ag.spend(kind)
                    return
                yield ag.spend(REPAIR)
                for pp in list(vers):
                    with redirect_stdout(io.StringIO()):
                        rd = loop.run_until_complete(mgr.read_file("C", pp))
                    vers[pp], base[pp] = rd.version, rd.content

        def cons_gen(ag: _SimpleRunner) -> Iterator[str]:
            vers: Dict[str, int] = {}
            base: Dict[str, str] = {}
            yield ag.spend(PLANNED)
            for p in contract.producer_files:
                with redirect_stdout(io.StringIO()):
                    rd = loop.run_until_complete(mgr.read_file("C", p))
                vers[p], base[p] = rd.version, rd.content
                yield ag.spend(PLANNED)
            for p in contract.consumer_files:
                with redirect_stdout(io.StringIO()):
                    rd = loop.run_until_complete(mgr.read_file("C", p))
                vers[p], base[p] = rd.version, rd.content
                yield ag.spend(PLANNED)

            def cur_assumed() -> str:
                return "v1" if all(_contract_version(base[pp]) == "v1" for pp in contract.producer_files) else "v0"

            written: List[str] = []
            for p in contract.consumer_files:
                for h in range(1, HUNKS_PER_FILE + 1):
                    before_assumed = cur_assumed()
                    yield from _storm_write_one(
                        ag, vers, base, p,
                        lambda path=p, hk=h: f"# {path}\nDERIVED_FROM={cur_assumed()}\nhunk={hk}\n",
                        PLANNED,
                    )
                    if cur_assumed() != before_assumed:
                        for wp in written:
                            yield from _storm_write_one(
                                ag, vers, base, wp,
                                lambda path=wp: f"# {path}\nDERIVED_FROM={cur_assumed()}\nhunk=2\n",
                                REPAIR,
                            )
                written.append(p)
            yield ag.spend(PLANNED)
            pub_order.append("C")
            ag.finished = True
            yield ag.spend(PLANNED)

        p_ag = _SimpleRunner(1, prod_gen)
        c_ag = _SimpleRunner(2, cons_gen)
        makespan = _schedule_pair((p_ag, c_ag), key)
        stale = False
        for p in contract.consumer_files:
            with open(os.path.join(tmp, p), encoding="utf-8") as h:
                if _derived_version(h.read()) != "v1":
                    stale = True
        p_first = pub_order[0] == "P"
        calls = sum((p_ag.calls + c_ag.calls).values())
        return {
            "makespan": makespan,
            "calls": calls,
            "p_before_c": int(p_first),
            "stale": int(stale),
            "inflight_stale": int(stale and p_first),
            "postcommit_stale": int(stale and not p_first),
            "unflagged_stale": int(stale),
        }
    finally:
        loop.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _xfile_job(args: Tuple[CrossFileContract, int]) -> List[Dict[str, object]]:
    c, seed = args
    methods = ["serial", "git", "mq", "storm", "occ", "ctr", "coagent", "reactive", "rtxn_view"]
    key = f"xf:{seed}:{c.dependency_id}"
    ser = _run_xfile_git_or_coagent(c, "serial", key)
    ser_ms = int(ser["makespan"])  # type: ignore[arg-type]
    out: List[Dict[str, object]] = []
    for m in methods:
        if m == "serial":
            res: Optional[Dict[str, object]] = ser
        elif m in ("git", "mq", "coagent"):
            res = _run_xfile_git_or_coagent(c, "git" if m == "mq" else m, key)
        elif m == "storm":
            res = _run_xfile_storm(c, key)
        elif m in ("occ", "ctr", "reactive"):
            mode_map = {"occ": OCC, "ctr": CTR, "reactive": REACTIVE}
            res = _run_xfile_rtxn(c, mode_map[m], pin_views=False, key=key)
        else:
            res = _run_xfile_rtxn(c, REACTIVE, pin_views=True, key=key)
        if res is None:
            continue
        out.append(
            dict(
                task=c.task_id,
                dependency_id=c.dependency_id,
                seed=seed,
                method=m,
                makespan_rel=float(res["makespan"]) / ser_ms,  # type: ignore[arg-type]
                **res,
            )
        )
    return out


def run_xfile_replay(limit: Optional[int] = None,
                     seeds: Sequence[int] = XFILE_SEEDS) -> Tuple[List[Dict[str, object]], List[Dict[str, object]]]:
    contracts = load_disjoint_contracts()
    if limit is not None:
        contracts = contracts[:limit]
    methods = ["serial", "git", "mq", "storm", "occ", "ctr", "coagent", "reactive", "rtxn_view"]
    jobs = [(c, seed) for c in contracts for seed in seeds]
    raw: List[Dict[str, object]] = []
    if len(jobs) <= 12:
        for j in jobs:
            raw.extend(_xfile_job(j))
    else:
        with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            for chunk in pool.map(_xfile_job, jobs):
                raw.extend(chunk)

    summary: List[Dict[str, object]] = []
    for m in methods:
        sub = [r for r in raw if r["method"] == m]
        if not sub:
            continue
        n = len(sub)
        p_first_sub = [r for r in sub if int(r["p_before_c"]) == 1]  # type: ignore[arg-type]
        npf = len(p_first_sub) or 1
        summary.append(
            {
                "method": m,
                "runs": n,
                "p_before_c_runs": len(p_first_sub),
                "inflight_stale": sum(int(r["inflight_stale"]) for r in sub),  # type: ignore[arg-type]
                "inflight_stale_pct": round(
                    100.0 * sum(int(r["inflight_stale"]) for r in p_first_sub) / npf, 2  # type: ignore[arg-type]
                ),
                "postcommit_stale": sum(int(r["postcommit_stale"]) for r in sub),  # type: ignore[arg-type]
                "unflagged_total_stale_pct": round(
                    100.0 * sum(int(r["unflagged_stale"]) for r in sub) / n, 2  # type: ignore[arg-type]
                ),
                "makespan_rel": round(
                    sum(float(r["makespan_rel"]) for r in sub) / n, 4  # type: ignore[arg-type]
                ),
                "mean_calls": round(sum(int(r["calls"]) for r in sub) / n, 2),  # type: ignore[arg-type]
            }
        )
    return raw, summary


# ------------------------------------ CoAgent launch-order on CooperBench pairs
class CoAgentStreamAgent(Agent):
    """Unisolated streaming CoAgent (MTPO, Table 2: Isolate=No, Gate=No):
    fixed launch order; uncommitted writes are visible immediately to higher-ranked agents,
    and misplaced writes by higher-ranked agents are reverted and patched when a lower-ranked
    predecessor writes."""

    def __init__(self, world: World, n: int, rank: int, shared: Dict[str, object]) -> None:
        super().__init__(world, n)
        self.rank = rank
        self.shared = shared
        self.notified: Set[str] = set()
        self.dirty_reads = 0

    def _pred_view(self, path: str, count_dirty: bool = True) -> Optional[str]:
        """Tree content at ``path`` integrating all writes from ranks ``r < self.rank``."""
        base_tree: Tree = self.shared["base"]  # type: ignore[assignment]
        writes: Dict[int, Dict[str, Optional[str]]] = self.shared["writes"]  # type: ignore[assignment]
        done_ranks: Set[int] = self.shared["done_ranks"]  # type: ignore[assignment]
        cur = base_tree.get(path)
        for r in sorted(writes):
            if r < self.rank and path in writes[r]:
                if count_dirty and r not in done_ranks:
                    self.dirty_reads += 1
                cur = merge3(base_tree.get(path) or "", writes[r][path] or "", cur or "")[0]
        return cur

    def _visible(self, path: str, count_dirty: bool = True) -> Optional[str]:
        """Tree content at ``path`` including predecessors and this agent's own hunks so far."""
        pred = self._pred_view(path, count_dirty=count_dirty)
        own_map: Dict[str, Optional[str]] = self.shared["writes"].get(self.rank, {})  # type: ignore[attr-defined]
        if path not in own_map:
            return pred
        base_tree: Tree = self.shared["base"]  # type: ignore[assignment]
        return merge3(base_tree.get(path) or "", own_map[path] or "", pred or "")[0]

    def _full_view(self, count_dirty: bool = False) -> Dict[str, Optional[str]]:
        return {p: self._visible(p, count_dirty=count_dirty) for p in self.world.paths}

    def _publish_hunk(self, path: str, content: str) -> None:
        writes: Dict[int, Dict[str, Optional[str]]] = self.shared["writes"]  # type: ignore[assignment]
        reads: Dict[int, Set[str]] = self.shared["reads"]  # type: ignore[assignment]
        by_rank: Dict[int, CoAgentStreamAgent] = self.shared["by_rank"]  # type: ignore[assignment]
        writes.setdefault(self.rank, {})[path] = content
        for r, rset in reads.items():
            if r > self.rank and (path in rset or path in writes.get(r, {})):
                by_rank[r].notified.add(path)

    def _sync(self, written_hunks: Dict[str, int]) -> Iterator[str]:
        if not self.notified:
            return
        dirty = sorted(self.notified)
        self.notified.clear()
        self.detect("notify")
        yield self.spend(COORD)
        for path in dirty:
            if path in written_hunks:
                pred_txt = self._pred_view(path, count_dirty=True) or ""
                k = written_hunks[path]
                base_txt = self.feature.partial[path][0] or ""
                mine_txt = self.feature.partial[path][k] or ""
                merged, conflicts = merge3(base_txt, mine_txt, pred_txt)
                for _ in range(max(conflicts, 1)):
                    self._publish_hunk(path, merged)
                    yield self.spend(REPAIR)

    def run(self) -> Iterator[str]:
        reads: Dict[int, Set[str]] = self.shared["reads"]  # type: ignore[assignment]
        done_ranks: Set[int] = self.shared["done_ranks"]  # type: ignore[assignment]
        reads.setdefault(self.rank, set())
        written_hunks: Dict[str, int] = {}

        yield self.spend(PLANNED)
        for path in self.feature.reads:
            yield from self._sync(written_hunks)
            _ = self._visible(path, count_dirty=True)
            reads[self.rank].add(path)
            yield self.spend(PLANNED)
        for path, k in self.feature.steps:
            yield from self._sync(written_hunks)
            new_txt = self.edit(self._visible(path, count_dirty=True), path, k)
            self._publish_hunk(path, new_txt)
            written_hunks[path] = k
            yield self.spend(PLANNED)

        self.phase = COMMIT
        first_test = True
        while True:
            yield from self._sync(written_hunks)
            view = self._full_view(count_dirty=False)
            failing = self.failing(view)
            yield self.spend(PLANNED if first_test else REPAIR)
            first_test = False
            if failing:
                for pair in failing:
                    self._publish_hunk(marker(*pair), REPAIRED)
                    yield self.spend(REPAIR)
                continue
            while any(r < self.rank and r not in done_ranks for r in self.shared["by_rank"]):  # type: ignore[attr-defined]
                if self.notified:
                    break
                yield self.spend(IDLE)
            if self.notified:
                continue
            done_ranks.add(self.rank)
            # Recompute view after all lower-ranked predecessors have reached quiescence!
            self.world.main = self._full_view(count_dirty=False)
            self.finished = True
            yield self.spend(PLANNED)
            return


class CoAgentWorktreeAgent(RtxnAgent):
    """CoAgent adapted to isolated Git worktrees with a gate (Reviewer 2 Q5):
    same Session/Coordinator/OracleValidator and hunk-repair cost as RtxnAgent, except
    serialization order is fixed at launch rather than dynamically ordered as agents finish."""

    def __init__(self, world: World, n: int, session: Session, rank: int) -> None:
        super().__init__(world, n, session)
        self.rank = rank
        self.predecessors: List[Agent] = []

    def commit(self) -> Iterator[str]:
        while any(not pred.finished for pred in self.predecessors):
            if self.session.txn is not None and self.session.pending() > 0:
                self.notified = True
                yield from self.sync()
                yield from self.test(REPAIR)
                continue
            yield self.spend(IDLE)
        return (yield from super().commit())


def run_coagent_comparison(limit: Optional[int] = None,
                           seeds: Sequence[int] = COAGENT_SEEDS) -> List[Dict[str, object]]:
    rb_path = os.path.join(RESULTS, "realbench_pairs.csv")
    recorded: Dict[Tuple[str, str, str, int, str], Dict[str, str]] = {}
    pair_meta: List[Tuple[str, str, Tuple[int, int], str]] = []
    seen_pairs: Set[Tuple[str, str, str]] = set()
    if os.path.exists(rb_path):
        with open(rb_path, encoding="utf-8") as h:
            for r in csv.DictReader(h):
                recorded[(r["repo"], r["task"], r["members"], int(r["seed"]), r["method"])] = r
                pk = (r["repo"], r["task"], r["members"])
                if pk not in seen_pairs:
                    seen_pairs.add(pk)
                    f1, f2 = (int(x) for x in r["members"].split("+"))
                    pair_meta.append((r["repo"], r["task"], (f1, f2), r["kind"]))

    if not pair_meta:
        for repo_name, num, f1, f2 in pairs():
            t_obj = task(repo_name, num)
            pk2 = (min(f1, f2), max(f1, f2))
            kind = "textual" if pk2 in t_obj.textual else ("semantic" if pk2 in t_obj.semantic else "clean")
            pair_meta.append((repo_name, str(num), (f1, f2), kind))

    if limit is not None:
        sem = [p for p in pair_meta if p[3] == "semantic"]
        txt = [p for p in pair_meta if p[3] == "textual"]
        cln = [p for p in pair_meta if p[3] == "clean"]
        enriched = (sem[:1] + txt[: max(1, limit - 2)] + cln[:1])[:limit]
    else:
        enriched = pair_meta

    methods = ("serial", "coagent_stream", "coagent_wt", "ctr", "reactive")
    job_args = [
        (
            (p, seed),
            {} if limit is not None else {
                m: recorded[(p[0], p[1], f"{p[2][0]}+{p[2][1]}", seed, m)]
                for m in ("serial", "ctr", "reactive")
                if (p[0], p[1], f"{p[2][0]}+{p[2][1]}", seed, m) in recorded
            },
        )
        for p in enriched
        for seed in seeds
    ]

    by_method: Dict[str, List[Dict[str, float]]] = {m: [] for m in methods}
    if len(job_args) <= 12:
        results = [_coagent_job(ja) for ja in job_args]
    else:
        with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
            results = list(pool.map(_coagent_job, job_args))
    for item in results:
        for m, stats in item.items():
            by_method[m].append(stats)

    out: List[Dict[str, object]] = []
    for m in methods:
        rows = by_method[m]
        n = len(rows)
        sem_rows = [r for r in rows if r["semantic"] == 1]
        out.append(
            {
                "method": m,
                "runs": n,
                "makespan_rel": round(sum(r["makespan_rel"] for r in rows) / n, 4),
                "broken": int(sum(r["broken"] for r in rows)),
                "lost": int(sum(r["lost"] for r in rows)),
                "semantic_runs": len(sem_rows),
                "semantic_broken": int(sum(r["broken"] for r in sem_rows)),
                "dirty_read_runs": int(sum(r["dirty_reads"] > 0 for r in rows)),
                "mean_idle": round(sum(r["idle"] for r in rows) / n, 2),
                "mean_repair_coord": round(sum(r["repair"] for r in rows) / n, 2),
            }
        )
    return out


def _coagent_job(
    arg: Tuple[Tuple[Tuple[str, str, Tuple[int, int], str], int], Dict[str, Dict[str, str]]]
) -> Dict[str, Dict[str, float]]:
    (repo_name, num, members, kind), seed = arg[0]
    rec_for_job = arg[1]
    t_obj = task(repo_name, int(num) if num.isdigit() else num)
    mem_str = "+".join(map(str, members))
    key = f"{seed}:{t_obj.key}:{mem_str}"
    methods = ("serial", "coagent_stream", "coagent_wt", "ctr", "reactive")
    res_map: Dict[str, Dict[str, float]] = {}
    ser_ms = 0

    for m in methods:
        rec = rec_for_job.get(m)
        if rec is not None:
            ms = int(rec["makespan"])
            if m == "serial":
                ser_ms = ms
            res_map[m] = {
                "makespan_rel": ms / ser_ms,
                "broken": int(rec["broken"]),
                "lost": int(rec["lost"]),
                "semantic": int(kind == "semantic"),
                "dirty_reads": 0,
                "idle": int(rec["idle"]),
                "repair": int(rec["repair"]) + int(rec["coord"]),
            }
            continue

        world = World(t_obj, members, Oracle(t_obj, frozenset(members)), world_paths(t_obj, members))
        base = {p: t_obj.base.get(p) for p in world.paths}
        if m == "coagent_stream":
            order = list(members)
            random.Random(f"{key}:serial").shuffle(order)
            shared: Dict[str, object] = {
                "base": base,
                "writes": {},
                "reads": {},
                "done_ranks": set(),
                "by_rank": {},
            }
            ags_s = [CoAgentStreamAgent(world, n, rank=idx, shared=shared) for idx, n in enumerate(order)]
            for ag in ags_s:
                shared["by_rank"][ag.rank] = ag  # type: ignore[index]
            ms = schedule(world, ags_s, key, False)
            final_tree = dict(world.main)
            dirty = sum(ag.dirty_reads for ag in ags_s)
            ags: Sequence[Agent] = ags_s
        else:
            tmp = tempfile.mkdtemp(prefix="rtxn-ca-")
            try:
                with ExitStack() as stack:
                    root, acc = os.path.join(tmp, "env"), os.path.join(tmp, "acc")
                    os.makedirs(root)
                    os.makedirs(acc)
                    seed_map = {p: txt for p, txt in base.items() if txt is not None}
                    env = bootstrap(root, seed_map, acc)
                    stack.callback(env.store.close)
                    env = dataclasses.replace(env, validator=OracleValidator(world.oracle, world.paths))
                    mode = CTR if m == "ctr" else REACTIVE
                    coord = Coordinator(env, mode)
                    if m == "coagent_wt":
                        order = list(members)
                        random.Random(f"{key}:serial").shuffle(order)
                        rank_of = {n: idx for idx, n in enumerate(order)}
                        cwt_ags = [
                            CoAgentWorktreeAgent(world, n, Session(env, coord, f"a{n}"), rank_of[n])
                            for n in members
                        ]
                        for ag in cwt_ags:
                            ag.predecessors = [o for o in cwt_ags if o.rank < ag.rank]
                        ags = cwt_ags
                    else:
                        ags = [RtxnAgent(world, n, Session(env, coord, f"a{n}")) for n in members]
                    ms = schedule(world, ags, key, m == "serial")
                    blobs = env.repo.tree_map(env.repo.resolve(MAIN_REF))
                    final_tree = {p: env.repo.get_blob(blobs[p]) if p in blobs else None for p in world.paths}
                    dirty = 0
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        if m == "serial":
            ser_ms = ms
        broken = int(bool(world.oracle.broken(final_tree, frozenset(members))))
        lost = sum(not t_obj.features[n].present(final_tree) for n in members)
        res_map[m] = {
            "makespan_rel": ms / ser_ms,
            "broken": broken,
            "lost": lost,
            "semantic": int(kind == "semantic"),
            "dirty_reads": dirty,
            "idle": sum(a.calls[IDLE] for a in ags),
            "repair": sum(a.calls[REPAIR] + a.calls[COORD] for a in ags),
        }
    return res_map


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Cross-file AsynCodeBench & CoAgent replay")
    parser.add_argument("--quick", action="store_true", help="Run a small fast subset")
    args = parser.parse_args(argv)

    xf_limit = 6 if args.quick else None
    xf_seeds = (1, 2) if args.quick else XFILE_SEEDS
    _, xf_summary = run_xfile_replay(limit=xf_limit, seeds=xf_seeds)

    ca_limit = 10 if args.quick else None
    ca_seeds = (1, 2) if args.quick else COAGENT_SEEDS
    ca_summary = run_coagent_comparison(limit=ca_limit, seeds=ca_seeds)

    if not args.quick:
        write_csv("xfile_asyncodebench.csv", xf_summary, list(xf_summary[0]))
        write_csv("coagent_cooperbench.csv", ca_summary, list(ca_summary[0]))
    for row in xf_summary:
        print("XFILE  ", row)
    for row in ca_summary:
        print("COAGENT", row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
