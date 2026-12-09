"""rtxn under N concurrent agent processes: bench.storm_scale's editor workload (W1), and an
offline audit of the metadata against Git.

    uv run --no-project --python 3.12 python -B -m bench.rtxn_scale [--quick] [--seconds S]
        [--validators tests,none]

N agent processes share one protected repository holding bench.storm_scale's 200 small text
files (40 hot files get 80% of the picks), one SQLite metadata store, and rtxn's real gateway,
coordinator, guard hook, and validator, which runs the repository's smoke test and the task's
hidden test on every candidate (--validators none passes every candidate, isolating the
protocol from the tests). N in {2, 4, 8, 16, 32, 64}, 3 seeds, 10 s per run, think time
uniform 0-20 ms before every write, as in bench.storm_scale. Each agent loops over edits:

  begin; read a file through the gateway; think; write it plus a unique line
  `# tok a<k> <i>`; commit. On STALE (a publication changed the file) it calls refresh, which
  delivers the diff and rebases the write onto main with merge-file, and resolves a conflict
  by keeping both sides (main's lines, then its own), as a repairing agent would; on
  RETRY_LATER (main moved during validation) or CONFLICT it commits again. After 10 failed
  commits in a row it aborts the edit and moves on, as bench.storm_scale's agents give up
  after 10 rejections. An edit still open when the run ends is aborted.

STORM's W2 and W3 have no counterpart: under rtxn's deployment (E1) shell commands run in a
sandbox that cannot write the repository, so the shell appends they model are denied.

Real: the gateway, the coordinator (delta check, validation, intent, ref CAS admitted by the
guard hook, notification), the store, Git, and OS concurrency. Modeled: the agents.

Per run:
  acked_edits, goodput     PUBLISHED commits (one edit each); goodput counts those inside the
                           window, per second.
  commit_calls, stale, retry_later, conflict
                           commit calls and their non-final outcomes; rejections_per_acked =
                           (stale + retry_later + conflict) / acked_edits.
  refreshes, merge_conflicts, deltas
                           refresh calls, those whose rebase conflicted, diffs delivered.
  retries_exhausted        give-ups (edits aborted after 10 failed commits).
  lost_edits               acknowledged lines missing from main at the end; phantom_edits:
                           token lines in main that no commit acknowledged; duplicate_edits:
                           extra copies of a token line.
  torn_lines, marker_lines lines of main that are neither base content nor a whole token
                           line; merge markers among them.
  audit_read, audit_search, audit_base, audit_write, audit_extra
                           Equation 1, checked offline from the store for each publication of
                           a transaction T that moved main from h to C: a recorded read whose
                           blob differs from h's, a recorded search whose result differs from
                           grep at h, a write whose base differs from h's blob, a recorded
                           write that C lacks, a path C changes that T did not write.
  chain_breaks             publications whose h is not the previous publication's C;
                           history_mismatch: main's first-parent history is not S0 followed by
                           every C in publication order; state_mismatch: transactions
                           COMMITTED but not published, or published but not COMMITTED;
                           open_txns and unresolved_intents left at the end; failed_cas.
  edit_p50_s, edit_p95_s   begin to PUBLISHED, for edits published inside the window.
  stalled_agents           agents with no step (publication or give-up) for more than 2 s, as
                           in bench.storm_scale; max_gap_s; idle_agents published nothing.
  errors                   exceptions raised in agents (error_kinds).
results/rtxn_scale.csv has one row per run (row=run) and one mean per (validator, N)
(row=mean).
"""
from __future__ import annotations

import argparse
import dataclasses
import math
import multiprocessing as mp
import os
import queue as queue_mod
import random
import re
import shutil
import sqlite3
import statistics
import sys
import threading
import time
import traceback
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, NULL_OID, Repo
from rtxn.validator import ValidationReport

from . import synth
from .common import ROOT, machine, scratch, write_csv
from .storm_scale import (AGENTS, MAX_ATTEMPTS, NAMES, QUICK_AGENTS, QUICK_SECONDS, SECONDS,
                          SEEDS, STALL_S, THINK_S, W1, Column, base_text, percentile, pick,
                          table)

TESTS, NONE = "tests", "none"
VALIDATORS = (TESTS, NONE)
TASK = "x"
SETUP_S, DRAIN_S = 300.0, 600.0
TOKEN = re.compile(r"# tok \S+ \d+\Z")
MARKER = re.compile(r"(?:<{7}|={7}|>{7}|\|{7})(?: |\Z)")
PUBLISHED, GAVE_UP, STOPPED = "published", "gave_up", "stopped"
RETRIED = ("STALE", "RETRY_LATER", "CONFLICT")
Row = Dict[str, object]
Edit = Tuple[str, str]  # (file, token line)

KEYS = ("row", "workload", "validator", "agents", "seed")
METRICS = ("seconds", "steps", "acked_edits", "goodput", "commit_calls", "stale",
           "retry_later", "conflict", "rejections_per_acked", "refreshes", "merge_conflicts",
           "deltas", "retries_exhausted", "lost_edits", "phantom_edits", "duplicate_edits",
           "torn_lines", "marker_lines", "audit_read", "audit_search", "audit_base",
           "audit_write", "audit_extra", "chain_breaks", "history_mismatch", "state_mismatch",
           "open_txns", "unresolved_intents", "failed_cas", "publications", "edit_p50_s",
           "edit_p95_s", "stalled_agents", "max_gap_s", "idle_agents", "errors", "load1")
SETTINGS = ("error_kinds", "max_attempts")
FIELDS = KEYS + METRICS + SETTINGS
VIOLATIONS = ("lost_edits", "phantom_edits", "duplicate_edits", "torn_lines", "audit_read",
              "audit_search", "audit_base", "audit_write", "audit_extra", "chain_breaks",
              "history_mismatch", "state_mismatch", "open_txns", "unresolved_intents")


@dataclass(frozen=True)
class Config:
    agents: int
    seed: int
    seconds: float = SECONDS
    validator: str = TESTS
    max_attempts: int = MAX_ATTEMPTS
    stall_s: float = STALL_S


class NoGate:
    """--validators none: every candidate passes, isolating the protocol from the tests."""

    def validate(self, repo: Repo, commit: str, tasks: Sequence[str]) -> ValidationReport:
        return ValidationReport(True, 0, 0, "gate off")


# ---------------------------------------------------------------------------- agents
def build(root: str) -> str:
    """bench.storm_scale's files in a protected repository under rtxn; returns S0."""
    env = synth.build_files(root, {name: base_text(name) for name in NAMES}, (TASK,))
    s0 = env.repo.resolve(MAIN_REF)
    env.store.close()
    return s0


def attach(root: str, name: str, validator: str) -> Session:
    env = open_environment(root, os.path.join(root, "acceptance"))
    if validator == NONE:
        env = dataclasses.replace(env, validator=NoGate())
    return Session(env, Coordinator(env, REACTIVE), name)


def union(text: str) -> str:
    """Resolve merge-file conflicts by keeping both sides: main's lines, then the agent's."""
    out: List[str] = []
    ours: List[str] = []
    theirs: List[str] = []
    part = ""
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\n")
        if not part and bare.startswith("<<<<<<< "):
            part, ours, theirs = "ours", [], []
        elif part and bare.startswith("||||||| "):
            part = "base"
        elif part and bare == "=======":
            part = "theirs"
        elif part and bare.startswith(">>>>>>> "):
            out.extend(theirs + [x for x in ours if x not in theirs])
            part = ""
        elif part == "ours":
            ours.append(line)
        elif part == "theirs":
            theirs.append(line)
        elif not part:
            out.append(line)
    return "".join(out)


def edit(session: Session, rng: random.Random, line: str, config: Config, deadline: float,
         stats: Counter) -> Tuple[str, str, float]:
    """One edit as one transaction; returns (status, file, seconds since begin)."""
    path, start = pick(rng), time.monotonic()
    session.begin(TASK)
    workspace = session.workspace
    try:
        content = f"{session.read(path)}{line}\n"
        for _ in range(config.max_attempts):
            time.sleep(rng.uniform(0.0, THINK_S))
            if time.monotonic() >= deadline:
                session.abort()
                return STOPPED, path, time.monotonic() - start
            session.write(path, content)
            outcome = session.commit()
            stats["commit_calls"] += 1
            if outcome.status == "PUBLISHED":
                return PUBLISHED, path, time.monotonic() - start
            if outcome.status not in RETRIED:
                raise RuntimeError(f"commit of {path}: {outcome.render()}")
            stats[outcome.status.lower()] += 1
            if outcome.status == "STALE":
                report = session.refresh()
                stats["refreshes"] += 1
                stats["deltas"] += len(report.deltas)
                stats["merge_conflicts"] += int(bool(report.conflicts))
                content = union(session.read(path))
        session.abort()
        stats["retries_exhausted"] += 1
        return GAVE_UP, path, time.monotonic() - start
    finally:
        session.env.remove_workspace(workspace)


def agent_main(root: str, name: str, config: Config, barrier, results) -> None:
    """One agent process: edits until the window closes, then one report."""
    stats: Counter = Counter()
    acked: List[Edit] = []
    latencies: List[float] = []
    max_gap, error, started = config.seconds, "", False
    session = None
    try:
        session = attach(root, name, config.validator)
        rng = random.Random(f"{config.seed}-{name}")
        barrier.wait()
        started = True
        last = time.monotonic()
        deadline, max_gap, serial = last + config.seconds, 0.0, 0
        while time.monotonic() < deadline:
            serial += 1
            line = f"# tok {name} {serial}"
            status, path, seconds = edit(session, rng, line, config, deadline, stats)
            if status == STOPPED:
                break
            now = time.monotonic()
            if status == PUBLISHED:
                acked.append((path, line))
            if now <= deadline:
                stats["steps"] += 1
                if status == PUBLISHED:
                    stats["acked_in_window"] += 1
                    latencies.append(seconds)
                max_gap, last = max(max_gap, now - last), now
        max_gap = max(max_gap, deadline - last)
    except BaseException:  # reported in the row; release everyone waiting at the barrier
        error = traceback.format_exc()
        if not started:
            barrier.abort()
    finally:
        if session is not None:
            session.env.store.close()
    results.put((name, {"stats": dict(stats), "acked": acked, "latencies": latencies,
                        "max_gap": max_gap, "error": error}))


# ---------------------------------------------------------------------------- audit
class Trees:
    """Tree maps of recent commits (consecutive publications share one commit)."""

    def __init__(self, repo: Repo) -> None:
        self.repo, self.cache = repo, {}

    def __call__(self, commit: str) -> Dict[str, str]:
        if commit not in self.cache:
            if len(self.cache) >= 4:
                self.cache.clear()
            self.cache[commit] = self.repo.tree_map(commit)
        return self.cache[commit]


def check_publication(repo: Repo, conn: sqlite3.Connection, pub: sqlite3.Row,
                      trees: Trees) -> Counter:
    """Equation 1 for one publication, from its transaction's recorded rows."""
    old, new = trees(pub["old_oid"]), trees(pub["new_oid"])
    txn, found, written = pub["txn"], Counter(), set()
    for path, blob in conn.execute("SELECT path, blob FROM read_set WHERE txn=?", (txn,)):
        found["audit_read"] += int(old.get(path, NULL_OID) != blob)
    for pattern, result in conn.execute(
            "SELECT pattern, result FROM predicate_read WHERE txn=?", (txn,)):
        found["audit_search"] += int("\n".join(repo.grep(pub["old_oid"], pattern)) != result)
    for path, base, blob in conn.execute(
            "SELECT path, base_blob, new_blob FROM write_set WHERE txn=?", (txn,)):
        written.add(path)
        found["audit_base"] += int(old.get(path, NULL_OID) != base)
        found["audit_write"] += int(new.get(path, NULL_OID) != blob)
    found["audit_extra"] += len(set(repo.changed(pub["old_oid"], pub["new_oid"])) - written)
    return found


def audit(root: str, s0: str) -> Tuple[Counter, str]:
    """The publication log and every publication's Equation 1, against Git; and main."""
    env = open_environment(root, os.path.join(root, "acceptance"))
    repo, conn, found = env.repo, env.store.conn, Counter()
    try:
        pubs = conn.execute(
            "SELECT txn, old_oid, new_oid, state FROM publication ORDER BY id").fetchall()
        done = [p for p in pubs if p["state"] == "PUBLISHED"]
        found["publications"] = len(done)
        found["failed_cas"] = sum(p["state"] == "FAILED" for p in pubs)
        found["unresolved_intents"] = sum(p["state"] == "VALIDATED" for p in pubs)
        previous, trees = s0, Trees(repo)
        for pub in done:
            found["chain_breaks"] += int(pub["old_oid"] != previous)
            previous = pub["new_oid"]
            found.update(check_publication(repo, conn, pub, trees))
        final = repo.resolve(MAIN_REF)
        history = repo.run(["rev-list", "--first-parent", "--reverse",
                            f"{s0}..{final}"]).stdout.split()
        found["history_mismatch"] = int(history != [p["new_oid"] for p in done])
        committed = {r[0] for r in conn.execute("SELECT id FROM txn WHERE state='COMMITTED'")}
        found["state_mismatch"] = len(committed ^ {p["txn"] for p in done})
        found["open_txns"] = conn.execute(
            "SELECT COUNT(*) FROM txn WHERE state IN ('ACTIVE', 'REPAIR')").fetchone()[0]
        return found, final
    finally:
        env.store.close()


def check_files(repo: Repo, final: str, acked: Sequence[Edit]) -> Counter:
    """Acknowledged lines against main's files at the end."""
    tree, found, present = repo.tree_map(final), Counter(), Counter()
    for name in NAMES:
        base = base_text(name).splitlines()
        lines = repo.get_blob(tree[name]).splitlines()
        found["torn_lines"] += sum(i >= len(lines) or lines[i] != line
                                   for i, line in enumerate(base))
        for line in lines[len(base):]:
            if TOKEN.match(line):
                present[(name, line)] += 1
            else:
                found["torn_lines"] += 1
                found["marker_lines"] += int(bool(MARKER.match(line)))
    expected = set(acked)
    found["lost_edits"] = sum(1 for key in acked if not present[key])
    found["phantom_edits"] = sum(1 for key in present if key not in expected)
    found["duplicate_edits"] = sum(n - 1 for n in present.values())
    return found


# ---------------------------------------------------------------------------- one run
def collect(procs: Sequence, barrier, results, config: Config) -> List[Tuple[str, dict]]:
    try:
        barrier.wait(timeout=SETUP_S)
    except threading.BrokenBarrierError:
        pass  # an agent failed during setup; its report says why
    messages: List[Tuple[str, dict]] = []
    deadline = time.monotonic() + config.seconds + DRAIN_S
    while len(messages) < len(procs):
        try:
            messages.append(results.get(timeout=max(1.0, deadline - time.monotonic())))
        except queue_mod.Empty:
            missing = len(procs) - len(messages)
            raise RuntimeError(f"rtxn_scale: {missing} agent(s) did not report") from None
    return messages


def measure(config: Config, messages: Sequence[Tuple[str, dict]], found: Counter,
            load1: float) -> Row:
    stats: Counter = Counter()
    latencies: List[float] = []
    gaps: List[float] = []
    kinds = set()
    for _, report in messages:
        stats.update(report["stats"])
        latencies.extend(report["latencies"])
        gaps.append(report["max_gap"])
        if report["error"]:
            kinds.add(report["error"].strip().splitlines()[-1].split(":")[0][:60])
    acked = sum(len(report["acked"]) for _, report in messages)
    rejected = stats["stale"] + stats["retry_later"] + stats["conflict"]
    row: Row = {"row": "run", "workload": W1, "validator": config.validator,
                "agents": config.agents, "seed": config.seed, "seconds": config.seconds,
                "steps": stats["steps"], "acked_edits": acked,
                "goodput": stats["acked_in_window"] / config.seconds,
                "rejections_per_acked": rejected / acked if acked else float("nan"),
                "edit_p50_s": percentile(latencies, 0.5),
                "edit_p95_s": percentile(latencies, 0.95),
                "stalled_agents": sum(g > config.stall_s for g in gaps),
                "max_gap_s": max(gaps),
                "idle_agents": sum(r["stats"].get("acked_in_window", 0) == 0
                                   for _, r in messages),
                "errors": sum(bool(r["error"]) for _, r in messages), "load1": load1,
                "error_kinds": ";".join(sorted(kinds)), "max_attempts": config.max_attempts}
    for name in ("commit_calls", "stale", "retry_later", "conflict", "refreshes",
                 "merge_conflicts", "deltas", "retries_exhausted"):
        row[name] = stats[name]
    for name in VIOLATIONS + ("marker_lines", "failed_cas", "publications"):
        row[name] = found[name]
    return row


def run_point(config: Config) -> Row:
    """Build a fresh repository and store, run N agent processes once, and audit."""
    root = scratch(f"rtxn-w1-{config.agents}-")
    procs: List = []
    try:
        s0 = build(root)
        ctx = mp.get_context("spawn")
        barrier, results = ctx.Barrier(config.agents + 1), ctx.Queue()
        procs = [ctx.Process(target=agent_main, args=(root, f"a{n:02d}t", config, barrier,
                                                      results))
                 for n in range(config.agents)]
        for proc in procs:
            proc.start()
        messages = collect(procs, barrier, results, config)
        load1 = os.getloadavg()[0] if hasattr(os, "getloadavg") else float("nan")
        for proc in procs:
            proc.join(timeout=60)
        found, final = audit(root, s0)
        found.update(check_files(Repo(os.path.join(root, "protected.git")), final,
                                 [e for _, r in messages for e in r["acked"]]))
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join()
        shutil.rmtree(root, ignore_errors=True)
    return measure(config, messages, found, load1)


def means(rows: Sequence[Row]) -> List[Row]:
    """One row per (validator, N): the mean of each metric over the seeds."""
    out: List[Row] = []
    for validator in VALIDATORS:
        for agents in sorted({int(r["agents"]) for r in rows if r["validator"] == validator}):
            group = [r for r in rows if r["validator"] == validator and r["agents"] == agents]
            mean: Row = {"row": "mean", "workload": W1, "validator": validator,
                         "agents": agents, "seed": "all"}
            for name in METRICS:
                finite = [float(r[name]) for r in group if not math.isnan(float(r[name]))]
                mean[name] = statistics.fmean(finite) if finite else float("nan")
            mean["error_kinds"] = ";".join(sorted(
                {k for r in group for k in str(r["error_kinds"]).split(";") if k}))
            mean["max_attempts"] = group[0]["max_attempts"]
            out.append(mean)
    return out


COLUMNS: Tuple[Column, ...] = (
    ("val", "validator", "{}"), ("N", "agents", "{}"), ("acked", "acked_edits", "{:.0f}"),
    ("ed/s", "goodput", "{:.1f}"), ("rej/ack", "rejections_per_acked", "{:.2f}"),
    ("stale", "stale", "{:.0f}"), ("retry", "retry_later", "{:.0f}"),
    ("gaveup", "retries_exhausted", "{:.1f}"), ("p50_s", "edit_p50_s", "{:.2f}"),
    ("p95_s", "edit_p95_s", "{:.2f}"), ("stall", "stalled_agents", "{:.1f}"),
    ("idle", "idle_agents", "{:.1f}"), ("lost", "lost_edits", "{:.1f}"),
    ("phant", "phantom_edits", "{:.1f}"), ("torn", "torn_lines", "{:.1f}"),
    ("viol", "audit_total", "{:.0f}"), ("err", "errors", "{:.0f}"))


def violations(row: Row) -> float:
    return sum(float(row[name]) for name in VIOLATIONS)


# ---------------------------------------------------------------------------- CLI
def _ints(text: str) -> List[int]:
    return [int(part) for part in text.split(",") if part.strip()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="rtxn under N concurrent agent processes")
    parser.add_argument("--quick", action="store_true",
                        help="N in (2, 8), one seed, 1 s runs; prints, writes no file")
    parser.add_argument("--seconds", type=float, default=0.0,
                        help=f"seconds per run (default {SECONDS:g})")
    parser.add_argument("--agents", default="", help="comma-separated N (default 2,4,...,64)")
    parser.add_argument("--seeds", type=int, default=0, help=f"seeds (default {SEEDS})")
    parser.add_argument("--validators", default=TESTS, help="subset of tests,none")
    args = parser.parse_args(argv)
    validators = [v.strip() for v in args.validators.split(",") if v.strip()]
    if not validators or set(validators) - set(VALIDATORS):
        parser.error(f"--validators must be a subset of {','.join(VALIDATORS)}")
    agents = _ints(args.agents) or list(QUICK_AGENTS if args.quick else AGENTS)
    seeds = args.seeds or (1 if args.quick else SEEDS)
    seconds = args.seconds or (QUICK_SECONDS if args.quick else SECONDS)
    _load_str = os.getloadavg() if hasattr(os, "getloadavg") else "n/a"
    print(f"{machine()}; load {_load_str}", file=sys.stderr, flush=True)
    rows: List[Row] = []
    started = time.perf_counter()
    for seed in range(seeds):
        for validator in validators:
            for n in agents:
                row = run_point(Config(n, seed, seconds, validator))
                rows.append(row)
                print(f"{validator} N={n:<2} seed={seed}: {row['acked_edits']} acked "
                      f"({row['goodput']:.1f}/s), {row['rejections_per_acked']:.2f} rej/ack, "
                      f"{row['retries_exhausted']} gave up, {violations(row):.0f} violations,"
                      f" {row['stalled_agents']} stalled, {row['errors']} errors",
                      file=sys.stderr, flush=True)
    summary = means(rows)
    print(table([{**r, "audit_total": violations(r)} for r in summary], COLUMNS))
    if not args.quick:
        path = write_csv("rtxn_scale.csv", rows + summary, FIELDS)
        print(f"wrote {os.path.relpath(path, ROOT)} ({len(rows)} runs, {len(summary)} means)")
    _load_end = os.getloadavg() if hasattr(os, "getloadavg") else "n/a"
    print(f"{time.perf_counter() - started:.0f} s; load {_load_end}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
