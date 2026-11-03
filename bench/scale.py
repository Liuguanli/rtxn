"""Benchmark D: concurrent agent processes on one gateway and metadata store.

    python3 -B -m bench.scale [--quick] [--pg URL] [--reps N]

K agent processes share one protected repository (1,000 modules) and one
metadata store: SQLite, or PostgreSQL when ``--pg`` gives a database URL. Each
agent repeats a transaction without think time (a closed loop): begin, read 16
random modules with a search after every 8 reads, write 2 private files, poll
for notifications, refresh if any arrived, and abort. A publisher process
commits a 10-file change through the coordinator every 0.5 s (validation, ref
CAS, notification of affected transactions), so agents are notified and
refresh while they work. Agents abort rather than commit: publication is
bounded by validation, which Benchmark A measures; this benchmark loads the
path that every tool call takes.

Per backend and K we report completed tool calls per second, per-call latency,
and the share of call time spent acquiring and holding the store's write lock
(SQLite ``BEGIN IMMEDIATE``; a PostgreSQL advisory lock).
"""
from __future__ import annotations

import argparse
import csv
import multiprocessing as mp
import os
import queue as queue_mod
import random
import shutil
import sqlite3
import statistics
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import open_environment
from rtxn.gateway import Session
from rtxn.store import STORE_ENV, BaseStore

from . import synth
from .common import median, scratch, write_csv

FILES = 1000
AGENTS = (1, 2, 4, 8, 16, 32, 64)
READS, SEARCH_EVERY, WRITES = 16, 8, 2
PUBLISH_EVERY, PUBLISH_FILES = 0.5, 10
KINDS = ("begin", "read", "search", "write", "poll", "refresh", "abort")
SQLITE, POSTGRES = "sqlite", "postgresql"
Row = Dict[str, object]


@dataclass(frozen=True)
class Timing:
    warmup: float
    window: float


FULL, QUICK = Timing(2.0, 8.0), Timing(0.5, 2.0)


def llm_pace(path: str) -> float:
    """Tool calls per second of an LLM agent: the pilot's pace (paper Section 5.4).

    Agent B's calls over its active session time, summed over every run in
    ``results/pilot_runs.csv``. The figures compare Benchmark D's throughput with
    K agents calling at this pace.
    """
    with open(path, newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    return sum(float(r["b_calls"]) for r in rows) / sum(float(r["b_active_s"]) for r in rows)


class StoreTimer:
    """Splits the store's write transactions into lock acquisition and hold time."""

    def __init__(self, store: BaseStore) -> None:
        self.acquire = 0.0
        self.hold = 0.0
        self._inner = store.tx
        store.tx = self.tx  # the instance attribute shadows the method

    @contextmanager
    def tx(self) -> Iterator[object]:
        start = time.monotonic()
        with self._inner() as conn:
            held = time.monotonic()
            self.acquire += held - start
            yield conn
        self.hold += time.monotonic() - held


class Window:
    """Times calls; keeps those that start and end inside the measurement window."""

    def __init__(self, timing: Timing, timer: StoreTimer) -> None:
        now = time.monotonic()
        self.lo, self.hi = now + timing.warmup, now + timing.warmup + timing.window
        self.timer = timer
        self.latency: Dict[str, List[float]] = {kind: [] for kind in KINDS}
        self.acquire = 0.0
        self.hold = 0.0

    def open(self) -> bool:
        return time.monotonic() < self.hi

    def inside(self, start: float, end: float) -> bool:
        return self.lo <= start and end <= self.hi

    def call(self, kind: str, fn):
        acquire, hold = self.timer.acquire, self.timer.hold
        start = time.monotonic()
        result = fn()
        end = time.monotonic()
        if self.inside(start, end):
            self.latency[kind].append(end - start)
            self.acquire += self.timer.acquire - acquire
            self.hold += self.timer.hold - hold
        return result


def _attach(root: str, agent: str) -> Tuple[Session, StoreTimer]:
    env = open_environment(root, os.path.join(root, "acceptance"))
    timer = StoreTimer(env.store)
    return Session(env, Coordinator(env, REACTIVE), agent), timer


def _one_transaction(session: Session, window: Window, rng: random.Random,
                     name: str, serial: int) -> Tuple[int, int, str]:
    """One agent transaction; returns (deltas received, refreshes, workspace)."""
    window.call("begin", lambda: session.begin("x"))
    workspace = session.workspace
    for r in range(READS):
        path = synth.path_of(rng.randrange(FILES))
        window.call("read", lambda: session.read(path))
        if (r + 1) % SEARCH_EVERY == 0:
            needle = synth.pattern_of(rng.randrange(synth.PATTERNS))
            window.call("search", lambda: session.search(needle))
    for w in range(WRITES):
        path = f"bench/{name}_{serial}_{w}.py"
        window.call("write", lambda: session.write(path, f"x = {serial}\n"))
    deltas = window.call("poll", session.notifications)
    if deltas:
        window.call("refresh", session.refresh)
    window.call("abort", session.abort)
    return len(deltas), int(bool(deltas)), workspace


def agent_main(root: str, name: str, seed: str, timing: Timing,
               barrier, results) -> None:
    try:
        session, timer = _attach(root, name)
        rng = random.Random(seed)
        barrier.wait()
        window = Window(timing, timer)
        txns = deltas = refreshes = serial = 0
        while window.open():
            serial += 1
            start = time.monotonic()
            got, refreshed, workspace = _one_transaction(session, window, rng, name, serial)
            session.env.remove_workspace(workspace)
            if window.inside(start, time.monotonic()):
                txns, deltas, refreshes = txns + 1, deltas + got, refreshes + refreshed
        results.put(("agent", name, {"latency": window.latency, "acquire": window.acquire,
                                     "hold": window.hold, "txns": txns, "deltas": deltas,
                                     "refreshes": refreshes}))
    except BaseException:  # report, then release everyone waiting at the barrier
        results.put(("error", name, traceback.format_exc()))
        barrier.abort()


def publisher_main(root: str, timing: Timing, barrier, results) -> None:
    try:
        session, timer = _attach(root, "pub")
        rng = random.Random("publisher")
        barrier.wait()
        window = Window(timing, timer)
        next_at, version, latency, notified = time.monotonic(), 0, [], 0
        while window.open():
            now = time.monotonic()
            if now < next_at:
                time.sleep(max(0.0, min(next_at - now, window.hi - now)))
                continue
            next_at = max(next_at + PUBLISH_EVERY, now)  # no catch-up bursts
            version += 1
            session.begin("x")
            workspace = session.workspace
            for n, i in enumerate(rng.sample(range(FILES), PUBLISH_FILES)):
                session.write(synth.path_of(i), synth.content_of(i, version, phantom=n == 0))
            start = time.monotonic()
            outcome = session.commit()
            end = time.monotonic()
            session.env.remove_workspace(workspace)
            if outcome.status != "PUBLISHED":
                raise RuntimeError(f"publication failed: {outcome.render()}")
            if window.inside(start, end):
                latency.append(end - start)
                notified += len(outcome.notified)
        results.put(("publisher", "pub", {"latency": latency, "notified": notified}))
    except BaseException:
        results.put(("error", "pub", traceback.format_exc()))
        barrier.abort()


# ------------------------------------------------------------------ driver
def _collect(procs: Sequence, barrier, results, timing: Timing) -> List[tuple]:
    try:
        barrier.wait(timeout=300)
    except threading.BrokenBarrierError:
        pass  # a child failed during setup; its message is in the queue
    messages, deadline = [], time.monotonic() + timing.warmup + timing.window + 300
    while len(messages) < len(procs):
        try:
            message = results.get(timeout=max(1.0, deadline - time.monotonic()))
        except queue_mod.Empty:
            raise RuntimeError("benchmark D: a process did not report") from None
        if message[0] == "error":
            raise RuntimeError(f"benchmark D: {message[1]} failed:\n{message[2]}")
        messages.append(message)
    return messages


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _summarize_point(messages: Sequence[tuple], timing: Timing) -> Row:
    agents = [m[2] for m in messages if m[0] == "agent"]
    publisher = next(m[2] for m in messages if m[0] == "publisher")
    by_kind = {k: [x for a in agents for x in a["latency"][k]] for k in KINDS}
    every = [x for values in by_kind.values() for x in values]
    busy = sum(every)
    row: Row = {"calls": len(every), "txns": sum(a["txns"] for a in agents),
                "calls_per_s": len(every) / timing.window,
                "txns_per_s": sum(a["txns"] for a in agents) / timing.window,
                "p50_ms": 1e3 * _percentile(every, 0.5),
                "p90_ms": 1e3 * _percentile(every, 0.9),
                "p99_ms": 1e3 * _percentile(every, 0.99),
                "acquire_share": sum(a["acquire"] for a in agents) / busy if busy else 0.0,
                "hold_share": sum(a["hold"] for a in agents) / busy if busy else 0.0,
                "deltas": sum(a["deltas"] for a in agents),
                "refreshes": sum(a["refreshes"] for a in agents),
                "publications": len(publisher["latency"]),
                "pub_per_s": len(publisher["latency"]) / timing.window,
                "publish_p50_ms": 1e3 * median(publisher["latency"]),
                "notified": publisher["notified"]}
    for kind in KINDS:
        row[f"{kind}_p50_ms"] = 1e3 * _percentile(by_kind[kind], 0.5)
    return row


def run_point(backend: str, url: str, agents: int, rep: int, timing: Timing) -> Row:
    """Build a fresh repository and store, run K agents and the publisher once."""
    if url:
        os.environ[STORE_ENV] = url
    else:
        os.environ.pop(STORE_ENV, None)
    root = scratch(f"rtxn-d{agents}-")
    store_url, procs = "", []
    try:
        env = synth.build(root, FILES)
        store_url = env.db_path
        env.store.close()
        ctx = mp.get_context("spawn")
        barrier, results = ctx.Barrier(agents + 2), ctx.Queue()
        procs = [ctx.Process(target=agent_main, args=(
            root, f"a{n:02d}t", f"{backend}-{agents}-{rep}-{n}", timing, barrier, results))
            for n in range(agents)]
        procs.append(ctx.Process(target=publisher_main, args=(root, timing, barrier, results)))
        for proc in procs:
            proc.start()
        messages = _collect(procs, barrier, results, timing)
        for proc in procs:
            proc.join(timeout=60)
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join()
        os.environ.pop(STORE_ENV, None)
        if url and store_url:
            from rtxn.pgstore import drop_schema
            drop_schema(store_url)
        shutil.rmtree(root, ignore_errors=True)
    row: Row = {"backend": backend, "agents": agents, "rep": rep}
    row.update(_summarize_point(messages, timing))
    return row


RAW_FIELDS = ("backend", "agents", "rep", "calls", "txns", "calls_per_s", "txns_per_s",
              "p50_ms", "p90_ms", "p99_ms") + tuple(f"{k}_p50_ms" for k in KINDS) + (
              "acquire_share", "hold_share", "deltas", "refreshes", "publications",
              "pub_per_s", "publish_p50_ms", "notified")
METRICS = RAW_FIELDS[3:]


def summarize(rows: Sequence[Row], versions: Dict[str, str]) -> List[Row]:
    out = []
    for backend in versions:
        for agents in sorted({r["agents"] for r in rows if r["backend"] == backend}):
            group = [r for r in rows if r["backend"] == backend and r["agents"] == agents]
            summary: Row = {"backend": backend, "agents": agents, "reps": len(group)}
            for metric in METRICS:
                values = [float(r[metric]) for r in group]
                finite = [v for v in values if v == v]
                summary[metric] = statistics.median(finite) if finite else float("nan")
            summary["version"] = versions[backend]
            out.append(summary)
    return out


def _version(backend: str, url: str) -> str:
    if backend == SQLITE:
        return f"SQLite {sqlite3.sqlite_version}"
    from rtxn.pgstore import server_version
    return server_version(url)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark D: concurrent agent processes")
    parser.add_argument("--quick", action="store_true", help="K in (1, 4), short windows")
    parser.add_argument("--pg", default="", help="PostgreSQL base URL (default: SQLite only)")
    parser.add_argument("--reps", type=int, default=0, help="repetitions per point")
    args = parser.parse_args(argv)
    backends = [(SQLITE, "")] + ([(POSTGRES, args.pg)] if args.pg else [])
    agents = (1, 4) if args.quick else AGENTS
    reps = args.reps or (1 if args.quick else 3)
    timing = QUICK if args.quick else FULL
    versions = {backend: _version(backend, url) for backend, url in backends}
    rows = []
    for rep in range(reps):
        for k in agents:
            for backend, url in backends:
                row = run_point(backend, url, k, rep, timing)
                rows.append(row)
                print(f"{backend:>10} K={k:<3} rep={rep}: {row['calls_per_s']:7.1f} calls/s, "
                      f"p50 {row['p50_ms']:6.1f} ms, p99 {row['p99_ms']:7.1f} ms, "
                      f"lock {row['acquire_share']:.0%}+{row['hold_share']:.0%}, "
                      f"{row['publications']} pubs", file=sys.stderr, flush=True)
    suffix = "_quick" if args.quick else ""
    write_csv(f"scale_raw{suffix}.csv", rows, RAW_FIELDS)
    write_csv(f"scale{suffix}.csv", summarize(rows, versions),
              ("backend", "agents", "reps") + METRICS + ("version",))
    print(f"wrote results/scale{suffix}.csv ({len(rows)} runs)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
