"""Replay AsynCodeBench contract schedules across file and memory interfaces, without LLMs."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rtxn.coordinator import CTR, OCC, REACTIVE
from scripts.record import git_state, machine

from . import xfile
from .asyncodebench_static import classify
from .common import ROOT
from .consistency import (
    COAGENT,
    PINS,
    Result,
    checkout,
    coagent,
    git,
    save,
    source_snapshot,
)

VERSION = "paper-replay-v1"
DATASET = "https://github.com/KaituoZhang/AsynCodeBench.git"
REVISION = "2a639b049f249e79eb2031876bc06a110be9ac3a"
METRICS = "manifests/pilot/v0.3/metrics"
FILE_METHODS = ("Git", "MQ", "OCC", "CTR", "rtxn")
MEMORY_METHODS = ("MemTX", "MemTX+revoke")


def contracts(root: Path) -> list[xfile.CrossFileContract]:
    directory = root / METRICS
    if not directory.is_dir() or git(root, "rev-parse", "HEAD") != REVISION:
        raise ValueError(f"Expected AsynCodeBench at {REVISION}, including {METRICS}")
    if git(root, "status", "--porcelain", "--untracked-files=all", "--ignored", "--", METRICS):
        raise ValueError("Modified or untracked AsynCodeBench inputs")
    if len(list(directory.glob("*_async_metrics.json"))) != 15:
        raise ValueError("Expected 15 real manifests, not the xfile cardinality fallback")
    actual = [{k: str(v) for k, v in r.items()} for r in classify(str(directory))]
    with Path(ROOT, "results/asyncodebench_dependencies.csv").open(encoding="utf-8") as handle:
        if actual != list(csv.DictReader(handle)):
            raise ValueError("The dependency population differs from the paper archive")
    return xfile.load_disjoint_contracts(str(directory))


@dataclass(frozen=True)
class Schedule:
    contract: xfile.CrossFileContract
    seed: int
    order: str

    @property
    def key(self) -> str:
        return f"{self.contract.task_id}/{self.contract.dependency_id}/{self.seed}"

    @property
    def during(self) -> bool:
        return self.order.endswith("C")

    @property
    def window(self) -> str:
        return "fresh-at-commit" if self.during else "stale-view"

    def actions(self) -> list[tuple[str, str, str]]:
        plans = {a: list(program(self.contract, a)) for a in "PC"}
        if any(len(plans[a]) != self.order.count(a) for a in "PC") or set(self.order) != set("PC"):
            raise ValueError("Incomplete or invalid two-task schedule")
        steps = {a: iter(plan) for a, plan in plans.items()}
        return [(a, *next(steps[a])) for a in self.order]


def program(contract: xfile.CrossFileContract, actor: str) -> Iterator[tuple[str, str]]:
    """Same tool positions as xfile; the final hunk supplies the value for each memory slot."""
    yield "begin", ""
    for path in contract.producer_files:
        yield "read", path
    writes = contract.producer_files
    if actor == "C":
        writes = contract.consumer_files
        for path in writes:
            yield "read", path
    for path in writes:
        for _ in range(xfile.HUNKS_PER_FILE - 1):
            yield "draft", path
        yield "stage", path
    yield "module-test", ""
    yield "commit", ""


def schedule(contract: xfile.CrossFileContract, seed: int) -> Schedule:
    order: list[str] = []

    def run(agent: xfile._SimpleRunner) -> Iterator[str]:
        actor = "P" if agent.n == 1 else "C"
        for op, _ in program(contract, actor):
            order.append(actor)
            agent.finished = op == "commit"
            yield agent.spend(xfile.PLANNED)

    agents = [xfile._SimpleRunner(n, run) for n in (1, 2)]
    xfile._schedule_pair(agents, f"xf:{seed}:{contract.dependency_id}")
    return Schedule(contract, seed, "".join(order))


def methods(trace: Schedule) -> tuple[str, ...]:
    return (*FILE_METHODS, *MEMORY_METHODS, "ROCC" if trace.during else "DUNE")


def observation(
    trace: Schedule, method: str, kind: str, outcome: str, detail: dict[str, Any]
) -> Result:
    return Result(
        trace.window,
        trace.key,
        method,
        kind,
        "fresh" if trace.during else "signal",
        outcome,
        json.dumps({"order": trace.order, **detail}, sort_keys=True, allow_nan=False),
    )


def rocc(trace: Schedule) -> Result | None:
    events = trace.actions()
    if not trace.during:
        return None
    # The producer commits all input paths at once. No measured commit splits the input reads.
    reads = [events.index(("C", "read", p)) for p in trace.contract.producer_files]
    if min(reads) < events.index(("P", "commit", "")) < max(reads):
        raise ValueError("Cannot collapse reads spanning two source versions")
    first = trace.contract.producer_files[0]
    selected = [
        ("P", "begin", ""),
        ("P", "stage", first),
        ("P", "commit", ""),
        ("C", "read", first),
        ("C", "stage", trace.contract.consumer_files[0]),
        ("C", "commit", ""),
    ]
    order = "".join(event[0] for event in events if event in selected)
    result = coagent(order, live=False)
    if len(order) != 6 or result.commit_order != "PC":
        raise ValueError("Invalid ROCC projection")
    return observation(
        trace,
        "ROCC",
        "paper-model",
        "fresh" if result.fresh else "stale",
        {"projection": order, **asdict(result)},
    )


def file_score(trace: Schedule, method: str, data: dict[str, Any]) -> Result:
    if data["p_before_c"] != int(trace.during):
        raise ValueError(f"Different commit order for {method} on {trace.key}")
    if trace.during:
        outcome = "stale" if data["stale"] else "fresh"
    else:
        if not data["stale"]:
            raise ValueError(f"No stale output to check on {trace.key}")
        outcome = "silent" if data["unflagged_stale"] else "signal"
    kind = "file-model" if method in ("Git", "MQ") else "gateway"
    return observation(trace, method, kind, outcome, data)


def file_results(trace: Schedule) -> list[Result]:
    c = trace.contract
    key = f"xf:{trace.seed}:{c.dependency_id}"
    rows = []
    for method in ("Git", "MQ"):
        # The original replay models both alike with disjoint writes and no covering test.
        rows.append(file_score(trace, method, xfile._run_xfile_git_or_coagent(c, "git", key)))
    for method, mode in (("OCC", OCC), ("CTR", CTR), ("rtxn", REACTIVE)):
        result = xfile._run_xfile_rtxn(c, mode, mode == REACTIVE, key)
        rows.append(file_score(trace, method, result))
    return rows


def run_peer(root: Path, peer: str, traces: Sequence[Schedule]) -> dict[str, Any]:
    requests = {
        s.key: {
            "sources": s.contract.producer_files,
            "outputs": s.contract.consumer_files,
            "actions": [e for e in s.actions() if e[1] not in ("draft", "module-test")],
        }
        for s in traces
        if peer != "dune" or not s.during
    }
    with tempfile.TemporaryDirectory(prefix="paper-peer-") as tmp:
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
        env.update(HOME=tmp, TMPDIR=tmp, USERPROFILE=tmp)
        output = subprocess.check_output(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).with_name("paper_peers.py")),
                peer,
                str(root / peer),
            ],
            cwd=tmp,
            env=env,
            text=True,
            input=json.dumps(requests),
            timeout=180,
        )
    replies = json.loads(output)
    if replies.keys() != requests.keys():
        raise ValueError(f"Incomplete {peer} run")
    return replies


def memory_score(trace: Schedule, method: str, data: dict[str, Any]) -> Result:
    decisions = data["decisions"]
    by_actor = {d["actor"]: d["status"] for d in decisions}
    order = ["P", "C"] if trace.during else ["C", "P"]
    if by_actor.get("C") == "aborted":
        order.insert(order.index("C") + 1, "retry")
    if [d["actor"] for d in decisions] != order or by_actor.get("P") != "committed":
        raise ValueError("Missing or reordered MemTX decisions")
    actual = data["at_finish"]
    if len(actual) != len(trace.contract.consumer_files):
        raise ValueError("Missing consumer outcome")
    if by_actor.get("retry", by_actor["C"]) != "committed":
        outcome = "incomplete"
    elif trace.during:
        outcome = "fresh" if all(v == "v1" for v in actual) else "stale"
    elif not all(v == "v0" for v in actual):
        outcome = "incomplete"
    else:
        outcome = "signal" if data["hidden"] else "silent"
    return observation(trace, method, "manager", outcome, data)


def peer_results(root: Path, traces: Sequence[Schedule]) -> Iterator[Result]:
    memory = run_peer(root, "memtx", traces)
    graphs = run_peer(root, "dune", traces)
    for s in traces:
        model = rocc(s)
        if model is not None:
            yield model
        else:
            graph = graphs[s.key]
            yield observation(
                s, "DUNE", "solver", "signal" if graph["invalid"] else "silent", graph
            )
        for method in MEMORY_METHODS:
            yield memory_score(s, method, memory[s.key][method])


def validate(traces: Sequence[Schedule], rows: Sequence[Result]) -> None:
    expected = {(s.window, s.key, method) for s in traces for method in methods(s)}
    if len({s.key for s in traces}) != len(traces) or not expected:
        raise ValueError("Empty or duplicate schedules")
    if len(rows) != len(expected) or {(r.suite, r.case, r.method) for r in rows} != expected:
        raise ValueError("Missing, duplicated or misclassified measurements")


def paper_schedules(dataset: Path, fetch: bool) -> list[Schedule]:
    if fetch:
        dataset.mkdir()
        git(dataset, "init", "-q")
        git(dataset, "fetch", "-q", "--depth=1", DATASET, REVISION)
        git(dataset, "switch", "-q", "--detach", REVISION)
    cases = contracts(dataset)
    traces = [schedule(c, seed) for c in cases for seed in xfile.XFILE_SEEDS]
    if len(traces) != 200 or sum(s.during for s in traces) != 103:
        raise ValueError("Changed paper schedule population")
    return traces


def replay(root: Path, dataset: Path, workers: int, fetch: bool, out: Path) -> None:
    start = datetime.now(timezone.utc)
    state, code = git_state(), source_snapshot()
    pins = {name: checkout(root, name, fetch) for name in PINS}
    traces = paper_schedules(dataset, fetch)
    rows = list(peer_results(root, traces))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for group in pool.map(file_results, traces):
            rows.extend(group)
    validate(traces, rows)
    if (
        paper_schedules(dataset, False) != traces
        or code != source_snapshot()
        or state["commit"] != git_state()["commit"]
    ):
        raise RuntimeError("Inputs or sources changed during the replay")
    for name in pins:
        checkout(root, name, False)
    run = start.strftime("%Y%m%dT%H%M%S.%fZ")
    manifest = {
        "version": VERSION,
        "git": state,
        "utc": run,
        "machine": machine(),
        "peers": pins,
        "dataset": {"url": DATASET, "revision": REVISION, "metrics": METRICS},
        "workers": workers,
        "seeds": xfile.XFILE_SEEDS,
        "coagent_paper_model": COAGENT,
        "dune": {"dependency_weight": 12, "confidence": 1, "warm_start": True},
        "not_measured": ["Copilot inference", "ROCC persistent views", "DUNE transactions"],
        "code": {path: hashlib.sha256(data).hexdigest() for path, data in code.items()},
    }
    path = out / VERSION / run
    print(save(path, rows, manifest, code if state["dirty"] else None))
    print(f"Evidence: {path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--baselines", type=Path)
    inputs.add_argument("--fetch", action="store_true")
    parser.add_argument("--asyncodebench", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", type=Path, default=Path(ROOT, "build", "consistency"))
    args = parser.parse_args()
    if args.fetch == bool(args.asyncodebench) or args.workers < 1 or os.environ.get("RTXN_STORE"):
        parser.error(
            "Use --fetch or --baselines DIR --asyncodebench DIR; positive workers, SQLite only"
        )
    with tempfile.TemporaryDirectory(prefix="paper-replay-") as tmp:
        root = (args.baselines or Path(tmp)).resolve()
        dataset = (args.asyncodebench or root / "AsynCodeBench").resolve()
        replay(root, dataset, args.workers, args.fetch, args.out)


if __name__ == "__main__":
    main()
