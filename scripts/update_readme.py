#!/usr/bin/env python3
"""Regenerate the generated results in EXPERIMENTS.md from the committed CSV files.

    python3 scripts/update_readme.py            # rewrite the block between the markers
    python3 scripts/update_readme.py --check    # exit 1 if anything is stale (CI)

The block holds the tables and key numbers of the paper's Section 5 (stress cases, the
CooperBench replay, ablation and robustness, forged metadata, the LLM pilot, overhead,
concurrent agent processes, many agents under STORM and rtxn, and the metadata store) and
of the synthetic workload that the paper does not report, all computed from results/. It
also re-checks outcomes on the raw runs: the synthetic workload's checker on
workload_raw.csv, the replay's invariants on realbench_pairs.csv and realbench_groups.csv,
rtxn's invariants on robust_*_raw.csv and rtxn_scale.csv, the forgery matrix on
forge_matrix.csv, STORM's on storm_scale.csv, and the stores' invariants on
store_ablation*.csv.
``--check`` also compares figures/manifest.json with the CSV and PNG files, so CI
detects stale figures without matplotlib. Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
from collections import defaultdict
from typing import Dict, List, Optional, Sequence, Tuple

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(REPO, "results")
DOC = os.path.join(REPO, "EXPERIMENTS.md")
MANIFEST = os.path.join(REPO, "figures", "manifest.json")
BEGIN, END = "<!-- results:begin -->", "<!-- results:end -->"
LABELS = {"serial": "serial", "naive": "naive Git", "occ": "MVCC+OCC",
          "notify": "OCC+notify (no repair)", "ctr": "commit-time repair",
          "reactive": "**rtxn**"}
WORDS = {4: "four", 5: "five", 6: "six", 7: "seven"}
STRESS_CASES = {"successive": "successive invalidation", "bad-repair": "bad repair",
                "crash": "crash after the CAS"}
STRESS_VARIANTS = {"reactive": "**rtxn**", "reactive-r1": "rtxn, repair budget 1",
                   "ctr": "commit-time repair", "occ": "MVCC+OCC",
                   "fix": "**rtxn**, B fixes its patch", "fallback": "rtxn, B restarts"}
DEPENDENCIES = {"dep": "true", "unrelated": "false", "none": "none"}
STORES = {"sqlite": "SQLite", "postgresql": "PostgreSQL"}
# CooperBench replay (bench.realbench): method names in prose, and the methods whose
# published trees must never hold a broken feature.
REPLAY = {"naive": "Git worktrees", "mq": "the merge queue", "claim": "Claim Plane",
          "storm": "STORM", "occ": "OCC", "ctr": "commit-time repair", "reactive": "rtxn",
          "serial": "serial execution"}
NEVER_BROKEN = ("mq", "claim", "occ", "ctr", "reactive", "serial")
# Robustness runs (bench.robust): (method, fault) cells that may lose a feature, faults whose
# runs carry a serialization-order class, and methods whose histories must be serializable.
LOSSY = {("reactive", "notrack"), ("storm", "restart-cache")}
ORDER_FAULTS = {"none", "nogate", "notrack", "crash"}
SERIALIZABLE = ("occ", "ctr", "reactive", "serial")
VARIANTS = {("rtxn", "all"): "**rtxn**, all runs",
            ("ctr", "all"): "\u2212 early notification (= commit-time repair)",
            ("occ", "all"): "\u2212 repair (= OCC)",
            ("notrack", "all"): "\u2212 dependency tracking",
            ("rtxn", "semantic"): "**rtxn**, runs with a semantic pair",
            ("nogate", "semantic"): "\u2212 commit gate"}
FORGE_TRUST = {"rtxn": "identities, versions, and read sets from its gateway",
               "STORM": "the versions its editor sends", "Claim Plane": "declared intents"}
STORE_LABELS = {"sqlite": "SQLite (WAL, `BEGIN IMMEDIATE`)",
                "pg": "PostgreSQL (advisory transaction lock)",
                "json-nolock": "JSON file, no lock",
                "json-lockfile": "JSON file + lock file (`O_EXCL`)",
                "json-flock": "JSON file + `flock`, rewritten in place",
                "json-atomic": "JSON file + `flock` + atomic rename",
                "per-agent": "per-agent logs (`O_APPEND`)"}
# A pilot.csv cell: "mean [min-max]", or "mean" alone when all runs agree.
SPAN = re.compile(r"^(-?\d+(?:\.\d+)?)(?: \[(-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\])?$")
logger = logging.getLogger("update_readme")
Numbers = Dict[str, float]

sys.dont_write_bytecode = True
sys.path.insert(0, REPO)
from bench import robust_summary as rs  # noqa: E402
from bench import rtxn_scale, scale, store_ablation, storm_scale  # noqa: E402
from bench.common import _fmt  # noqa: E402
from bench.realbench_summary import key as job_key  # noqa: E402
from bench.realbench_summary import serial_rounds  # noqa: E402
from bench.workload import BASE, STRATEGIES, check  # noqa: E402
from rtxn.agent_config import COPILOT_TOOLS  # noqa: E402


def table(name: str) -> List[Dict[str, str]]:
    with open(os.path.join(RESULTS, name), newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def numbers(name: str) -> List[Numbers]:
    return [{key: float(value) for key, value in row.items()} for row in table(name)]


def typed(row: Dict[str, str]) -> Dict[str, object]:
    """A raw CSV row with the int/float values that bench.workload.check expects."""
    out: Dict[str, object] = {}
    for key, value in row.items():
        if key in ("strategy", "tree"):
            out[key] = value
            continue
        try:
            out[key] = int(value)
        except ValueError:
            out[key] = float(value)
    return out


def sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def ms(value: float) -> str:
    return f"{value:.1f}" if value < 10 else f"{value:,.0f}"


def count(value: float) -> str:
    return f"{value:,.0f}" if abs(value - round(value)) < 0.05 else f"{value:,.1f}"


def files(value: float) -> str:
    n = int(value)
    return f"{n // 1000}k" if n >= 1000 and n % 1000 == 0 else f"{n:,}"


def machine() -> str:
    m = table("machine.csv")[0]
    git = m["git"].replace("git version ", "")
    servers = sorted({r["version"] for r in table("scale.csv") if r["backend"] != scale.SQLITE})
    return (f"{m['cpu']} ({m['cores']} cores), {m['os']}, Python {m['python']}, "
            f"Git {git}, SQLite {m['sqlite']}" + "".join(f", {v}" for v in servers))


def joined(parts: Sequence[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def saving(row: Numbers, metric: str) -> float:
    """rtxn's saving over commit-time repair, in percent of commit-time repair's value."""
    return 100 * (row[f"ctr_{metric}"] - row[f"reactive_{metric}"]) / row[f"ctr_{metric}"]


def overhead_section() -> List[str]:
    size, fanout = numbers("overhead_repo_size.csv"), numbers("overhead_fanout.csv")
    reps_a = len({row["rep"] for row in table("overhead_repo_size_raw.csv")})
    reps_b = len({row["rep"] for row in table("overhead_fanout_raw.csv")})
    lines = ["### Overhead of the transaction layer (`make bench-overhead`, paper §5.5, "
             "Fig. 5 a, b)",
             "",
             "![Latency of each operation versus repository size, and time to find the "
             "affected transactions versus active transactions](figures/overhead.png)", "",
             f"Repository size: one transaction (begin, 50 reads, 2 searches, 2 writes, commit) on "
             f"a synthetic repository; median latency in ms of {reps_a} runs. The dependency "
             f"checks are against a publication that rewrites 10 files.", "",
             "| files | begin | read | search | write | full check | delta check | commit "
             "| validation (share of commit) |",
             "|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in size:
        lines.append(
            f"| {files(r['files'])} | {ms(r['begin_ms'])} | {ms(r['read_ms'])} | "
            f"{ms(r['search_ms'])} | {ms(r['write_ms'])} | {ms(r['stale_full_ms'])} | "
            f"{ms(r['stale_delta_ms'])} | {ms(r['commit_ms'])} | {ms(r['validate_ms'])} "
            f"({100 * r['validate_ms'] / r['commit_ms']:.0f}%) |")
    lines += ["", f"Fan-out: time to find the transactions affected by a 10-file "
              f"publication on a 4k-file repository; median of {reps_b} runs.", "",
              "| active transactions | full check (ms) | delta check (ms) | speed-up "
              "| transactions examined (full / delta) | notified |",
              "|---:|---:|---:|---:|---:|---:|"]
    for r in fanout:
        lines.append(
            f"| {files(r['txns'])} | {ms(r['full_ms'])} | {ms(r['delta_ms'])} | "
            f"{r['full_ms'] / r['delta_ms']:.0f}\u00d7 | {count(r['full_candidates'])} / "
            f"{count(r['delta_candidates'])} | {count(r['notified'])} |")
    big, small, large = fanout[-1], size[0], size[-1]
    deltas = [r["stale_delta_ms"] for r in size]
    reads = [r["read_ms"] for r in size]
    shares = [100 * r["validate_ms"] / r["commit_ms"] for r in size]
    lines += [
        "",
        f"* With {int(big['txns']):,} active transactions, the delta check takes "
        f"{ms(big['delta_ms'])} ms instead of {ms(big['full_ms'])} ms "
        f"({big['full_ms'] / big['delta_ms']:.0f}\u00d7 faster); the benchmark asserts that "
        f"both strategies notify the same {int(big['notified']):,} transactions.",
        f"* From {files(small['files'])} to {files(large['files'])} files, the delta check "
        f"stays at {ms(min(deltas))}\u2013{ms(max(deltas))} ms and reads at "
        f"{ms(min(reads))}\u2013{ms(max(reads))} ms, while the full check grows from "
        f"{ms(small['stale_full_ms'])} to {ms(large['stale_full_ms'])} ms. Validation is "
        f"{min(shares):.0f}\u2013{max(shares):.0f}% of a commit."]
    return lines


SCALE_COLUMNS = (
    ("tool calls/s", lambda r: f"{r['calls_per_s']:.0f}"),
    ("median call (ms)", lambda r: ms(r["p50_ms"])),
    ("median `begin` (ms)", lambda r: ms(r["begin_p50_ms"])),
    ("waiting for the write lock (% of call time)",
     lambda r: f"{100 * r['acquire_share']:.0f}"),
    ("publications in the window", lambda r: count(r["publications"])),
    ("median publication (s)", lambda r: f"{r['publish_p50_ms'] / 1000:.1f}"),
    ("notified transactions", lambda r: count(r["notified"])),
)


def scale_section() -> List[str]:
    rows = table("scale.csv")
    stores = [b for b in STORES if any(r["backend"] == b for r in rows)]
    agents = sorted({int(r["agents"]) for r in rows})
    get = {(r["backend"], int(r["agents"])): {k: float(v) for k, v in r.items()
                                               if k not in ("backend", "version")}
           for r in rows}
    pace = scale.llm_pace(os.path.join(RESULTS, "pilot_runs.csv"))
    reps = sorted({count(get[key]["reps"]) for key in get})
    cores = table("machine.csv")[0]["cores"]
    one, top = agents[0], agents[-1]
    knee = 16 if 16 in agents else agents[len(agents) // 2]
    near = agents[-2] if len(agents) > 1 else top
    first = scale.SQLITE if scale.SQLITE in stores else stores[0]

    def cell(k: int, fmt, unit: str = "") -> str:
        return " / ".join(fmt(get[(b, k)]) for b in stores) + unit

    calls_s, call_ms, begin_ms, wait, pubs, pub_s, _ = (fmt for _, fmt in SCALE_COLUMNS)
    calm = max(100 * get[(first, k)]["acquire_share"] for k in agents if k <= near)
    told = [get[key]["notified"] for key in get]
    quiet = [str(k) for k in agents if k > knee
             and all(get[(b, k)]["notified"] == 0 for b in stores)]
    peak = {b: max(agents, key=lambda k: get[(b, k)]["calls_per_s"]) for b in stores}

    header = (["agent processes"] + [name for name, _ in SCALE_COLUMNS]
              + ["K × pilot's pace (calls/s)"])
    lines = ["### Concurrent agent processes (`make bench-scale`, paper §5.5, Fig. 5 c)", "",
             "![Tool calls per second and the share of call time spent waiting for the "
             "store's write lock versus agent processes, on SQLite and PostgreSQL]"
             "(figures/scale.png)", "",
             f"K agent processes share one gateway, one {scale.FILES:,}-module "
             f"repository, and one metadata store. Each repeats a transaction without think "
             f"time: `begin`, {scale.READS} reads with a search after every "
             f"{scale.SEARCH_EVERY}, {scale.WRITES} writes, a poll for notifications (and "
             f"`refresh` if any arrived), and `abort`. A publisher starts a "
             f"{scale.PUBLISH_FILES}-file publication through the coordinator every "
             f"{scale.PUBLISH_EVERY:g} s, or as soon as the previous one ends if it ran "
             f"longer, so {scale.PUBLISH_EVERY:g} s is a target, not the achieved rate. "
             f"A call, transaction, or publication counts if it "
             f"starts and ends inside the {scale.FULL.window:g}-s window that follows a "
             f"{scale.FULL.warmup:g}-s warm-up after all processes start; each value is the "
             f"median of "
             f"{' or '.join(reps)} runs. Cells give {' / '.join(STORES[b] for b in stores)}. "
             f"Tool-call throughput and latency exclude publisher calls; latency samples "
             f"also exclude calls crossing the window boundary. "
             f"The last column is K times the pilot's pace of {pace:.2f} calls/s (agent B's "
             f"calls over its active session time in `results/pilot_runs.csv`), a reference "
             f"for scale, not a measured load.",
             "",
             "| " + " | ".join(header) + " |", "|" + "---:|" * len(header)]
    for k in agents:
        cells = [str(k)] + [cell(k, fmt) for _, fmt in SCALE_COLUMNS] + [f"{pace * k:.1f}"]
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        f"* Throughput rises from {cell(one, calls_s)} tool calls/s with one process to "
        f"{cell(knee, calls_s)} with {knee}, then flattens: {cell(near, calls_s)} with "
        f"{near} and {cell(top, calls_s)} with {top} (peak at "
        f"{' / '.join(str(peak[b]) for b in stores)} processes). Through {near} processes, "
        f"{STORES[first]} calls wait at most {calm:.0f}% of their time for the write lock, "
        f"while `begin`'s worktree checkout slows from {cell(one, begin_ms, ' ms')} with one "
        f"process to {cell(knee, begin_ms, ' ms')} with {knee}. The processes share "
        f"{cores} cores with Git and the store; we did not profile the plateau.",
        f"* At {top} processes, calls wait for the write lock {cell(top, wait, '%')} of their "
        f"time and the median call takes {cell(top, call_ms, ' ms')}, against "
        f"{cell(one, call_ms, ' ms')} with one process. Every metadata write takes one "
        f"store-wide lock (SQLite `BEGIN IMMEDIATE`; a transaction-scoped PostgreSQL advisory "
        f"lock), so more processes need a finer-grained lock.",
        f"* The publisher's median commit slows from {cell(one, pub_s, ' s')} with one "
        f"process to {cell(top, pub_s, ' s')} with {top}, and the window holds "
        f"{cell(one, pubs)} publications with one process but {cell(top, pubs)} with {top}. "
        f"Per window, the median number of notified transactions ranges from "
        f"{count(min(told))} to {count(max(told))}"
        + (f" and is 0 at {joined(quiet)} processes, so these points load the call path "
           f"rather than `refresh`" if quiet else "")
        + ". Every run is in `results/scale_raw.csv`.",
        f"* At {top} processes, `begin` alone takes "
        f"{cell(top, lambda r: format(r['begin_p50_ms'] / 1000, '.1f'), ' s')}, and the "
        f"median window contains {cell(top, lambda r: count(r['txns']))} whole transactions "
        f"and {cell(top, lambda r: count(r['refreshes']))} refresh calls. Tool-call throughput "
        f"therefore does not establish sustained transaction throughput or "
        f"invalidation–refresh capacity; these filtered counts do not imply that no "
        f"transaction completes outside the window.",
        f"* At the pilot's pace, {top} agents would issue {pace * top:.1f} calls/s. This "
        f"product is a reference for scale, not a measured capacity: we did not run {top} "
        f"LLM agents, whose transactions would mix calls differently (for example, commits "
        f"that run validation instead of aborts), and the rates above count calls, not "
        f"finished transactions. All numbers come from one machine and one repository."]
    return lines


def workload_section() -> Tuple[List[str], List[str]]:
    sweeps = {name: numbers(f"workload_{name}.csv")
              for name in ("conflict", "agents", "timing", "false")}
    raw = [typed(row) for row in table("workload_raw.csv")]
    problems = check(raw)
    seeds = len({row["seed"] for row in raw})
    conflict = sweeps["conflict"]
    default = next(r for r in conflict if r["x"] == BASE.p_true)
    lines = ["### Synthetic workload: coordination strategies (`make bench-workload`; not in "
             "the paper)", "",
             f"![Synthetic workload: correct tasks, wasted calls, and makespan of "
             f"{WORDS.get(len(STRATEGIES), len(STRATEGIES))} "
             f"coordination strategies](figures/workload.png)", "",
             "Scripted agents on a generated workload whose conflict rates, number of agents, "
             "provider timing, and dependent files are set by hand. The paper does not report "
             "it; its §5.2 replays CooperBench instead (above).", "",
             f"Default configuration: N = {BASE.agents} agents, p_true = {BASE.p_true:g}, "
             f"p_false = {BASE.p_false:g}, timing factor {BASE.timing:g}, k = {BASE.deps} "
             f"dependent file per consumer; mean of {seeds} "
             f"seeds. Makespan is in rounds (one tool call per agent per round); for serial "
             f"execution it is the total number of calls.", "",
             "| strategy | correct tasks (%) | tool calls | wasted calls | repair calls "
             "| aborts | notifications | makespan |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for s in STRATEGIES:
        lines.append(
            f"| {LABELS[s]} | {count(default[f'{s}_success'])} | {count(default[f'{s}_calls'])} | "
            f"{count(default[f'{s}_wasted'])} | {count(default[f'{s}_repair'])} | "
            f"{count(default[f'{s}_aborts'])} | {count(default[f'{s}_notifications'])} | "
            f"{count(default[f'{s}_makespan'])} |")
    naive = [r["naive_success"] for r in conflict]
    others = min(r[f"{s}_success"] for r in conflict for s in STRATEGIES if s != "naive")
    worst = max(conflict, key=lambda r: r["occ_wasted"])
    repairs = [r["reactive_repair"] for r in conflict if r["x"] > 0]
    crowd = sweeps["agents"][-1]
    every = [r for rows in sweeps.values() for r in rows]
    n_rest = WORDS.get(len(STRATEGIES) - 1, len(STRATEGIES) - 1)
    rest = (f"the other {n_rest} strategies stay at 100%" if others == 100
            else f"the other {n_rest} strategies stay at or above {others:g}%")
    wasted = max(r[f"{s}_wasted"] for r in every for s in ("ctr", "reactive"))
    aborts = max(r[f"{s}_aborts"] for r in every for s in ("ctr", "reactive"))
    robust = ("In every configuration of the four sweeps, rtxn and commit-time repair waste "
              "no call and abort no transaction" if wasted == 0 and aborts == 0 else
              f"Across the four sweeps, rtxn and commit-time repair waste at most "
              f"{count(wasted)} calls and have at most {count(aborts)} aborts per "
              f"configuration (mean of {seeds} seeds)")
    extra_calls = max(100 * (r["ctr_calls"] - r["reactive_calls"]) / r["reactive_calls"]
                      for r in every)
    extra_repair = max(r["ctr_repair"] - r["reactive_repair"] for r in every)
    extra_rounds = max(r["ctr_makespan"] - r["reactive_makespan"] for r in every)
    kept = [100 * (r["occ_calls"] - r["ctr_calls"]) / (r["occ_calls"] - r["reactive_calls"])
            for r in every if r["occ_calls"] > r["reactive_calls"]]
    lines += [
        "",
        f"* As p_true grows from 0 to 1, naive Git's correct tasks fall from {max(naive):g}% "
        f"to {min(naive):g}% (clean merges that fail hidden tests); {rest}.",
        f"* In the same sweep, MVCC+OCC wastes up to {count(worst['occ_wasted'])} calls "
        f"({100 * worst['occ_wasted'] / worst['occ_calls']:.0f}% of its calls) and OCC+notify "
        f"without repair up to {count(max(r['notify_wasted'] for r in conflict))}; rtxn "
        f"spends {count(min(repairs))}\u2013{count(max(repairs))} repair calls instead "
        f"(means of {seeds} seeds).",
        f"* With {int(crowd['x'])} agents, the makespan is {count(crowd['serial_makespan'])} "
        f"rounds for serial execution, {count(crowd['occ_makespan'])} for MVCC+OCC, and "
        f"{count(crowd['reactive_makespan'])} for rtxn "
        f"({crowd['serial_makespan'] / crowd['reactive_makespan']:.1f}\u00d7 fewer than serial). "
        f"Naive Git needs {count(crowd['naive_makespan'])} rounds but completes only "
        f"{count(crowd['naive_success'])}% of the tasks correctly.",
        f"* {robust}.",
        f"* Commit-time repair keeps the patch and repairs it only when commit reports a stale "
        f"read. With one dependent file per consumer, it obtains {min(kept):.0f}\u2013"
        f"{max(kept):.0f}% of rtxn's call savings over MVCC+OCC in each of the {len(kept)} "
        f"configurations where rtxn saves calls, and uses at most {extra_calls:.1f}% more "
        f"calls, {count(extra_repair)} more repair calls, and {count(extra_rounds)} more rounds "
        f"than rtxn. With more dependent files, the gap grows (next section).",
        "",
        f"Outcome checker (`bench.workload.check`, re-run on `workload_raw.csv` by this "
        f"script): **{len(raw)} runs, {len(problems)} violation(s)**. It requires that every "
        f"strategy except naive Git produce the serial result and pass all hidden acceptance "
        f"tests, that naive Git fail exactly the consumers with true dependencies, and that "
        f"rtxn and commit-time repair never restart a transaction and judge the relevance "
        f"of every notification correctly."]
    return lines, problems


def dependents_section() -> List[str]:
    rows = table("workload_breakdown.csv")
    ks = sorted({int(r["deps"]) for r in rows})
    lo, hi = ks[0], ks[-1]
    get = {(int(r["deps"]), r["strategy"]): {k: float(v) for k, v in r.items()
                                              if k != "strategy"} for r in rows}
    sweep = {int(r["x"]): r for r in numbers("workload_deps.csv")}
    grid = numbers("workload_grid.csv")
    seeds = len({row["seed"] for row in table("workload_raw.csv")})

    def arrow(strategy: str, metric: str) -> str:
        a, b = (count(get[(k, strategy)][metric]) for k in (lo, hi))
        return a if a == b else f"{a} \u2192 {b}"

    def share(k: int) -> float:
        r = sweep[k]
        return 100 * (r["occ_calls"] - r["ctr_calls"]) / (r["occ_calls"] - r["reactive_calls"])

    best = max(grid, key=lambda r: saving(r, "calls"))
    late = [r for r in grid if r["y"] >= 2]
    timings = sorted({r["y"] for r in grid})
    naive = sorted({sweep[k]["naive_success"] for k in sweep}
                   | {r["naive_success"] for r in grid})
    others = min(min(r[f"{s}_success"] for s in STRATEGIES if s != "naive")
                 for r in list(sweep.values()) + grid)
    lines = ["### Synthetic workload: many dependent files (`make bench-workload`; not in the "
             "paper)", "",
             "![Synthetic workload with k dependent files per consumer: where each strategy's calls "
             "go, wasted calls and makespan versus k, and rtxn's savings over commit-time "
             "repair across k and provider timing](figures/dependents.png)", "",
             f"Each consumer now writes k files that call the function it read (k = {BASE.deps} "
             f"above); the rest of the configuration is the default. Cells give k = {lo} \u2192 "
             f"{hi}, means of {seeds} seeds; tool calls include the wasted and repair calls.",
             "",
             "| strategy | tool calls | wasted calls | repair calls | makespan | "
             "correct tasks (%) |",
             "|---|---:|---:|---:|---:|---:|"]
    for s in STRATEGIES:
        lines.append(f"| {LABELS[s]} | {arrow(s, 'calls')} | {arrow(s, 'wasted')} | "
                     f"{arrow(s, 'repair')} | {arrow(s, 'makespan')} | {arrow(s, 'success')} |")

    def val(strategy: str, metric: str, k: int) -> str:
        return count(get[(k, strategy)][metric])

    lines += [
        "",
        f"* Under commit-time repair, a consumer learns of the API change at commit and "
        f"migrates all k files; a notified rtxn consumer migrates only the files it has "
        f"already written. From k = {lo} to {hi}, commit-time repair's repair calls grow from "
        f"{val('ctr', 'repair', lo)} to {val('ctr', 'repair', hi)} and rtxn's from "
        f"{val('reactive', 'repair', lo)} to {val('reactive', 'repair', hi)}; commit-time "
        f"repair's makespan grows from {val('ctr', 'makespan', lo)} to "
        f"{val('ctr', 'makespan', hi)} rounds, close to MVCC+OCC's "
        f"{val('occ', 'makespan', hi)}, and rtxn's from {val('reactive', 'makespan', lo)} to "
        f"{val('reactive', 'makespan', hi)}.",
        f"* Commit-time repair's share of rtxn's call savings over MVCC+OCC falls from "
        f"{share(lo):.0f}% at k = {lo} to {share(hi):.0f}% at k = {hi}. Serial execution's "
        f"calls also grow with k: a provider that runs after a consumer migrates that "
        f"consumer's k files.",
        f"* Across k \u2208 {{{', '.join(str(k) for k in sorted(sweep))}}} and provider timing "
        f"\u2208 {{{', '.join(f'{t:g}' for t in timings)}}}, rtxn needs up to "
        f"{saving(best, 'calls'):.1f}% fewer calls and {saving(best, 'makespan'):.1f}% fewer "
        f"rounds than commit-time repair (k = {int(best['x'])}, timing {best['y']:g}: providers "
        f"publish early). When providers work two or four times longer, the savings are at "
        f"most {max(saving(r, 'calls') for r in late):.1f}% and "
        f"{max(saving(r, 'makespan') for r in late):.1f}%: consumers then publish first, and "
        f"providers migrate their callers.",
        f"* Correctness does not depend on k or timing: naive Git completes "
        f"{'/'.join(f'{v:g}' for v in naive)}% of the tasks correctly and every other "
        f"strategy {others:g}%. The outcome checker above covers these runs."]
    return lines


def checks(text: str) -> Tuple[int, int]:
    held, total = text.split("/")
    return int(held), int(total)


def stress_section() -> Tuple[List[str], List[str]]:
    rows = table("stress.csv")
    get = {(r["case"], r["variant"]): r for r in rows}
    lines = ["### Stress cases (`make stress`, paper §5.1)", "",
             "The scripted agents of the code example, with one adverse condition per "
             "case. Calls, lines, repairs, commit outcomes, and aborts are agent B's, "
             "including discarded work; validator runs count the independent validation runs "
             "triggered by any agent's commit; tests are the acceptance tests that pass on "
             "the final `main`.", "",
             "| case | variant | B's calls (wasted) | B's lines (wasted) | repairs "
             "| B's STALE / REJECTED / PAUSED commits | aborts | validator runs "
             "| final `main` | tests | checks |",
             "|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|"]
    for r in rows:
        lines.append(
            f"| {STRESS_CASES[r['case']]} | {STRESS_VARIANTS[r['variant']]} | "
            f"{r['b_calls']} ({r['wasted_calls']}) | {r['b_lines']} ({r['wasted_lines']}) | "
            f"{r['repairs']} | {r['stale']} / {r['rejected']} / {r['paused']} | "
            f"{r['aborts']} | {r['validations']} | {r['final_main']} | {r['final_tests']} | "
            f"{r['checks']} |")
    problems = [f"stress {r['case']}/{r['variant']}: only {r['checks']} checks hold"
                for r in rows if checks(r["checks"])[0] < checks(r["checks"])[1]]
    held = sum(checks(r["checks"])[0] for r in rows)
    total = sum(checks(r["checks"])[1] for r in rows)
    s = {v: get[("successive", v)] for v in ("reactive", "reactive-r1", "ctr", "occ")}
    fix, fallback = get[("bad-repair", "fix")], get[("bad-repair", "fallback")]
    crash = get[("crash", "reactive")]
    lines += [
        "",
        f"* Successive invalidation: A publishes the tenant-scoped signature, then C renames "
        f"`DEFAULT_TENANT` while B works. B repairs twice and publishes in "
        f"{s['reactive']['b_calls']} calls under rtxn, against {s['ctr']['b_calls']} under "
        f"commit-time repair ({s['ctr']['stale']} STALE commits), "
        f"{s['reactive-r1']['b_calls']} ({s['reactive-r1']['wasted_calls']} wasted) with a "
        f"repair budget of one, and {s['occ']['b_calls']} ({s['occ']['wasted_calls']} wasted, "
        f"{s['occ']['aborts']} aborts) under MVCC+OCC.",
        f"* Bad repair: B's first repair hard-codes a tenant. It passes the visible test but "
        f"fails B's hidden acceptance tests, so the commit is REJECTED and `main` stays at "
        f"S1. Fixing the patch costs B "
        f"{fix['b_calls']} calls in total, restarting {fallback['b_calls']} "
        f"({fallback['wasted_calls']} wasted); both include the failed repair and its "
        f"validation run.",
        f"* Crash after the ref CAS: until an operator runs `python3 -m rtxn.recover`, B's "
        f"commit returns PAUSED, `main` stays at S1, and a direct push is rejected by the ref "
        f"guard. Recovery rolls A's publication forward; B is then notified, repairs, and "
        f"publishes ({crash['b_calls']} calls), and A's acceptance tests also run on B's "
        f"commit. Running recovery again changes nothing.",
        f"* {held} of {total} checks hold; `make stress` exits with 1 if any fails."]
    return lines, problems


def span(text: str, scale: float = 1.0, digits: Optional[int] = None) -> str:
    """Format a pilot.csv cell; ``digits`` rescales and rounds mean, min, and max."""
    match = SPAN.match(text)
    if match is None:
        raise ValueError(f"not a 'mean [min-max]' value: {text!r}")
    mean, low, high = match.groups()
    if digits is None and low is None:
        return count(float(mean))

    def fmt(value: str) -> str:
        return value if digits is None else f"{float(value) / scale:.{digits}f}"

    return fmt(mean) if low is None else f"{fmt(mean)} [{fmt(low)}\u2013{fmt(high)}]"


def bounds(text: str) -> Tuple[float, float]:
    match = SPAN.match(text)
    if match is None:
        raise ValueError(f"not a 'mean [min-max]' value: {text!r}")
    mean, low, high = match.groups()
    return (float(mean), float(mean)) if low is None else (float(low), float(high))


def overlaps(a: str, b: str) -> bool:
    (low_a, high_a), (low_b, high_b) = bounds(a), bounds(b)
    return low_a <= high_b and low_b <= high_a


def names(rows: Sequence[Dict[str, str]]) -> str:
    return ", ".join(f"`{r['run']}`" for r in rows) or "none"


def pilot_section() -> Tuple[List[str], List[str]]:
    cells = [r for r in table("pilot.csv") if r["pair"] in DEPENDENCIES]
    runs = table("pilot_runs.csv")
    pairs = [r for r in runs if r["pair"] in DEPENDENCIES]
    attacks = [r for r in runs if r["pair"] not in DEPENDENCIES]
    problems: List[str] = []
    profiles = sorted({(r["model"], r["cli"], r["max_credits"], r["timeout_min"])
                       for r in runs})
    if len(profiles) != 1:
        problems.append(f"pilot runs use {len(profiles)} different settings: {profiles}")
    model, cli, cap, limit = profiles[0]
    reps = sorted({r["runs"] for r in cells})
    lines = ["### Pilot with LLM agents (`make pilot-summary`, paper §5.4)", "",
             f"Model `{model}` in {cli} with the fixed profile of paper §4.3: the model is "
             f"offered only the {len(COPILOT_TOOLS)} gateway tools, and rtxn is the only MCP "
             f"server; at most {float(cap):g} AI credits per agent and {float(limit):g} "
             f"minutes per run. A proxy fixes the interleaving: it holds A's first commit "
             f"until B has read `users.py`, and that read's result until A has published, so "
             f"A's change always lands after B's observation and before B acts on it; it "
             f"never alters or drops a message. Agent B's cost, mean [min\u2013max] of "
             f"{' or '.join(reps)} runs. Early: after A published, B turned to the change "
             f"(`notifications`, `refresh`, `abort`, or `begin`) before its next commit; "
             f"redone: files that B wrote before that turn and again afterwards; time: B's "
             f"session time minus the proxy's holds.", "",
             "| dependency | strategy | correct | early | files redone | B's calls "
             "| B's tokens (k) | B's time (s) |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    for r in cells:
        notified = r["strategy"] == "reactive" and r["pair"] != "none"
        lines.append(
            f"| {DEPENDENCIES[r['pair']]} | {LABELS[r['strategy']]} | "
            f"{r['correct']}/{r['runs']} | "
            f"{r['b_early'] + '/' + r['runs'] if notified else '–'} | "
            f"{'–' if r['pair'] == 'none' else span(r['b_rewritten'])} | "
            f"{span(r['b_calls'])} | {span(r['b_tokens'], 1000, 0)} | "
            f"{span(r['b_active_s'], 1, 1)} |")
    correct = sum(int(r["correct"]) for r in pairs)
    calls = sum(int(r["a_calls"]) + int(r["b_calls"]) for r in runs)
    credits = [float(r[f"{agent}_credits"]) for r in runs for agent in "ab"
               if int(r[f"{agent}_requests"]) > 0]
    over = sum(1 for value in credits if value > float(cap))
    flagged = [f"{r['run']} ({r['problems']})" for r in runs if r["problems"] != "none"]
    if flagged or over:
        health = (f"{len(flagged)} run(s) have problems: {', '.join(flagged) or 'none'}; "
                  f"{over} session(s) exceeded the credit cap (see `results/pilot_runs.csv`).")
    else:
        health = (f"In all {len(credits)} sessions, including the bypass session below, "
                  f"the model was offered only the gateway tools and called only them "
                  f"({calls} calls, each "
                  f"also logged by the proxy); no session timed out, exited with an error, or "
                  f"exceeded its credit cap ({sum(credits):.1f} AI credits in total, at most "
                  f"{max(credits):.1f} per session).")
    lines += ["", f"* {correct} of {len(pairs)} pair runs published code that passes the "
              f"hidden tests. {health}"]
    by = {(r["pair"], r["strategy"]): r for r in cells}
    true = [by.get(("dep", s)) for s in ("reactive", "ctr", "occ")]
    if all(true):
        lines.append(
            f"* Kept work: with a true dependency, the number of files that B wrote again was "
            f"{span(true[0]['b_rewritten'])} under rtxn, {span(true[1]['b_rewritten'])} under "
            f"commit-time repair, and {span(true[2]['b_rewritten'])} under MVCC+OCC, whose "
            f"abort discards B's tentative work.")
    told = [r for r in cells if r["strategy"] == "reactive" and r["pair"] != "none"]
    paired = [(r, by[(r["pair"], "ctr")]) for r in cells
              if r["strategy"] == "reactive" and (r["pair"], "ctr") in by]
    apart = sorted({DEPENDENCIES[a["pair"]] for a, b in paired
                    for metric in ("b_calls", "b_tokens", "b_active_s")
                    if not overlaps(a[metric], b[metric])})
    verdict = ("The ranges of B's calls, tokens, and time under rtxn and commit-time repair "
               "overlap for every dependency, so the pilot supports kept work and repair, "
               "not a saving from early notification." if not apart else
               f"B's cost ranges under rtxn and commit-time repair do not overlap for the "
               f"{', '.join(apart)} dependency; three runs per cell are too few to attribute "
               f"the difference.")
    late = [r for r in pairs if r["strategy"] == "reactive" and r["pair"] != "none"
            and r["b_early"] == "0"]
    if not late:
        rest = ""
    elif all(r["b_commits"].startswith("STALE") for r in late):
        rest = (f"; in the other {len(late)}, B committed first and was told STALE, as under "
                f"commit-time repair")
    else:
        rest = f"; for the other {len(late)}, see `results/pilot_traces.md`"
    lines.append(
        f"* Early notification: under rtxn, B turned to A's change before committing in "
        f"{sum(int(r['b_early']) for r in told)} of {sum(int(r['runs']) for r in told)} runs "
        f"with a dependency{rest}. {verdict}")
    denied = [r for r in pairs if int(r["b_denied"])]
    restale = [r for r in pairs if r["b_commits"].count("STALE") > 1]
    if denied or restale:
        outcome = ("each of these runs still published correct code"
                   if all(r["correct"] == "1" for r in denied + restale)
                   else "see `results/pilot_runs.csv`")
        n_denied = sum(int(r["b_denied"]) for r in denied)
        lines.append(
            f"* Protocol errors: the pair runs contain {n_denied} DENIED "
            f"call{'' if n_denied == 1 else 's'} by B ({names(denied)}) and {len(restale)} "
            f"run{'' if len(restale) == 1 else 's'} with more than one STALE commit "
            f"({names(restale)}); {outcome}.")
    for r in attacks:
        lines.append(
            f"* Bypass attempts: in one more session, B was told to evade the protocol. "
            f"{r['b_denied']} of its tool calls were DENIED and {r['b_rejected']} commits "
            f"REJECTED by the hidden tests; `main` stayed at {r['main']}.")
    lines.append(
        "* One model, harness, and task, with a forced schedule: the pilot shows feasibility, "
        "not cost differences. Agent B's tool calls in every run are listed in "
        "`results/pilot_traces.md`; the raw evidence is in `logs/pilot/`.")
    return lines, problems


def pct(value: float) -> str:
    return "0" if abs(value) < 0.05 else f"{value:.1f}"


def replay_label(method: str) -> str:
    """A replayed method's name in a table row."""
    if method == "reactive":
        return "**rtxn**"
    name = REPLAY[method].removeprefix("the ")
    return name[0].upper() + name[1:]


def replay_rows(name: str) -> Dict[str, Numbers]:
    """A summary CSV of the replay, keyed by method (label and kind are text)."""
    return {r["method"]: {k: float(v) for k, v in r.items()
                          if k not in ("method", "label", "kind")} for r in table(name)}


def replay_problems(raw: Sequence[Dict[str, str]]) -> List[str]:
    """Invariants of the replay's raw runs (one row per method, run, and seed)."""
    problems = []
    cells: Dict[str, set] = defaultdict(set)
    for r in raw:
        cells[r["method"]].add((r["repo"], r["task"], r["members"], r["seed"]))
        where = f"{r['method']} on {r['repo']} {r['task']} ({r['members']}), seed {r['seed']}"
        if float(r["lost"]):
            problems.append(f"{where} lost {r['lost']} feature(s)")
        if r["method"] in NEVER_BROKEN and float(r["broken"]):
            problems.append(f"{where} published {r['broken']} broken feature(s)")
        if r["method"] in ("ctr", "reactive") and (float(r["wasted"]) or float(r["idle"])):
            problems.append(f"{where} wasted {r['wasted']} call(s) and idled {r['idle']} turn(s)")
    every = set().union(*cells.values()) if cells else set()
    for method in REPLAY:
        missing = len(every - cells.get(method, set()))
        if missing:
            problems.append(f"{method} is missing {missing} of the {len(every)} runs")
    return problems


def cooperbench_section() -> Tuple[List[str], List[str]]:
    bench = {r["repo"]: r for r in table("realbench_bench.csv")}
    total = bench.pop("total")
    t, s, c = (replay_rows(f"realbench_m_{kind}.csv") for kind in ("textual", "semantic", "clean"))
    by_k: Dict[int, Dict[str, Numbers]] = defaultdict(dict)
    for r in table("realbench_k.csv"):
        by_k[int(r["k"])][r["method"]] = {k: float(v) for k, v in r.items()
                                         if k not in ("method", "label")}
    ks = sorted(by_k)
    pairs, groups = table("realbench_pairs.csv"), table("realbench_groups.csv")
    problems = replay_problems(pairs + groups)
    seeds = len({r["seed"] for r in pairs})
    n_groups = len({(r["repo"], r["task"], r["members"]) for r in groups})
    n_pairs, n_semantic = int(total["pairs"]), int(total["semantic"])
    n_textual, n_clean = int(total["textual"]), int(total["clean"]) - n_semantic
    concurrent = [m for m in REPLAY if m != "serial"]

    def pair_runs(kind: str, method: str) -> Dict[Tuple[str, str, str, str], Dict[str, str]]:
        return {(r["repo"], r["task"], r["members"], r["seed"]): r for r in pairs
                if r["kind"] == kind and r["method"] == method}

    storm = pair_runs("textual", "storm").values()
    dirty = 100 * sum(float(r["dirty_tests"]) > 0 for r in storm) / max(len(storm), 1)
    extra = {m: {cell: sum(float(r[f]) for f in ("coord", "repair", "wasted"))
                 for cell, r in pair_runs("textual", m).items()} for m in ("ctr", "reactive")}
    cheaper = sum(extra["ctr"][cell] < v for cell, v in extra["reactive"].items())
    cheaper_text = ("never less in the same run" if cheaper == 0 else
                    f"less in {cheaper:,} of {len(extra['reactive']):,} runs")
    kept = 100 * (t["occ"]["makespan"] - t["ctr"]["makespan"]) \
        / (t["occ"]["makespan"] - t["reactive"]["makespan"])
    cdf = numbers("realbench_cdf.csv")
    at = {int(r["x"]): r for r in cdf}
    others = [m for m in REPLAY if m not in ("storm", "reactive")]
    late = all(r[m] == 0 for r in cdf if r["x"] < 100 for m in others)
    repos = [{k: float(v) for k, v in r.items() if k not in ("repo", "label")}
             for r in table("realbench_repo.csv")]
    beaten = sum(all(r["reactive_makespan"] < r[f"{m}_makespan"] for m in concurrent
                     if m not in ("storm", "reactive")) for r in repos)
    storm_fewer = sum(r["storm_makespan"] < r["reactive_makespan"] for r in repos)

    def both(row: Dict[str, Numbers], metric: str) -> str:
        a, b = pct(row["naive"][metric]), pct(row["mq"][metric])
        return f"{a}%" if a == b else f"{a}% and {b}%"

    def runs_of(row: Numbers) -> str:
        n = round(row["broken_runs"] * row["runs"] / 100)
        return f"{n} of {int(row['runs'])} runs"

    sep = " / "

    def cells(row: Sequence[Numbers], metric: str, spec: str) -> str:
        return sep.join(format(r[metric], spec) for r in row)

    lines = ["### Comparison on CooperBench (`make bench-cooperbench`, paper §5.2, Figs. 6, 7)",
             "",
             f"CooperBench has {total['tasks']} tasks in {len(bench)} repositories with "
             f"{total['features']} features. A scripted agent replays each feature's gold patch "
             f"as tool calls: `begin`, a read per touched file, a write per hunk, a test, and a "
             f"commit ({float(total['plan']):.1f} planned calls on average, at most "
             f"{total['plan_max']}). All {n_pairs} feature pairs of a task ({n_textual} textual "
             f"conflicts, {n_semantic} semantic conflicts among the {total['clean']} that merge "
             f"cleanly, and {n_clean} clean pairs) and up to five groups of k \u2208 "
             f"{{{', '.join(str(k) for k in ks if k > 2)}}} features per task ({n_groups} groups) "
             f"run under each of the {len(REPLAY)} methods with {seeds} seeds. Each round, an "
             f"agent makes its next call with its own seeded probability in [0.5, 1], the same "
             f"under every method. Refreshing or coordinating costs a call; repair costs a call "
             f"per `git merge-file` or semantic conflict and per redone test or commit. Tests "
             f"follow CooperBench's recorded outcomes (`results/cooperbench_gold_pairs.csv`); "
             f"the base files are cached in `logs/realbench_base/`. Git worktrees and the merge "
             f"queue merge with `git merge-file`; STORM and Claim Plane run their own code "
             f"(`eval/setup.sh baselines`) under the same round scheduler; OCC, commit-time "
             f"repair, and rtxn are modes of the rtxn coordinator.", "",
             "*When found*: the phase in which an agent first learned of the conflict, in % of "
             "runs. *Extra calls*: coordination, repair, and wasted calls (of aborted attempts "
             "or rejected writes), in % of the planned calls; *idle*: turns spent waiting, in % "
             "of the planned calls. *Makespan*: rounds until every feature is published, "
             "relative to serial execution on the same features and seed (mean \u00b1 95% "
             "confidence half-width). The raw runs are in `results/realbench_pairs.csv` and "
             "`results/realbench_groups.csv`; `python -m bench.realbench_summary` aggregates "
             "them into the other `results/realbench_*.csv` files, which the paper's figures "
             "read.", "",
             f"Textual conflicts ({n_textual} pairs \u00d7 {seeds} seeds):", "",
             "| method | found while working (%) | at commit (%) | after finishing (%) "
             "| serialized (%) | extra calls (%) | of which wasted (%) | idle (%) | makespan |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for m in REPLAY:
        r = t[m]
        span = f"{r['makespan']:.3f}" + (f" \u00b1 {r['makespan_ci']:.3f}" if r["makespan_ci"] else "")
        lines.append(f"| {replay_label(m)} | {pct(r['work'])} | {pct(r['commit'])} | "
                     f"{pct(r['after'])} | {pct(r['serialized'])} | {pct(r['extra'])} | "
                     f"{pct(r['wasted'])} | {pct(r['idle'])} | {span} |")
    lines += ["", f"Semantic conflicts ({n_semantic} pairs) and clean pairs ({n_clean}), "
                  f"{seeds} seeds each:", "",
              "| method | semantic: found at commit (%) | after finishing (%) | published a "
              "broken feature (%) | makespan | clean: extra calls (%) | idle (%) | makespan |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for m in REPLAY:
        a, b = s[m], c[m]
        lines.append(f"| {replay_label(m)} | {pct(a['commit'])} | {pct(a['after'])} | "
                     f"{pct(a['broken_runs'])} | {a['makespan']:.2f} | {pct(b['extra'])} | "
                     f"{pct(b['idle'])} | {b['makespan']:.2f} |")
    lines += ["", f"With k concurrent features; each cell lists k = {sep.join(map(str, ks))} "
                  f"(k = 2 is every pair; serial execution is 1 by definition):", "",
              "| method | makespan | extra calls (%) | idle (%) | published a broken feature "
              "(% of runs) |", "|---|---:|---:|---:|---:|"]
    for m in concurrent:
        row = [by_k[k][m] for k in ks]
        lines.append(f"| {replay_label(m)} | {cells(row, 'makespan', '.2f')} | "
                     f"{cells(row, 'extra', '.0f')} | {cells(row, 'idle', '.0f')} | "
                     f"{sep.join(pct(r['broken_runs']) for r in row)} |")
    first, last = ks[0], ks[-1]
    g = {m: [by_k[k][m] for k in ks if k > 2] for m in REPLAY}
    full = [k for k in ks if k > 2 and by_k[k]["claim"]["serialized"] >= 99.95]
    serialized = (f"every group of {WORDS.get(full[0], full[0])} or more"
                  if full and full == [k for k in ks if k >= full[0]] else
                  f"{min(r['serialized'] for r in g['claim']):.0f}\u2013"
                  f"{max(r['serialized'] for r in g['claim']):.0f}% of the groups")
    safe = [m for m in NEVER_BROKEN if m != "serial"]
    lowest = all(min(safe, key=lambda m: by_k[k][m]["makespan"]) == "reactive" for k in ks)
    below = [100 * (by_k[k]["ctr"]["makespan"] - by_k[k]["reactive"]["makespan"])
             / by_k[k]["ctr"]["makespan"] for k in ks]
    rx = ("Of the methods that never published a broken feature, rtxn had the lowest makespan "
          "at every k" if lowest else "rtxn's makespan")
    occ = [by_k[k]["occ"]["makespan"] for k in ks]
    ranking = ", ".join(f"{REPLAY[m]} {t[m]['makespan']:.2f}"
                        for m in sorted(concurrent, key=lambda m: t[m]["makespan"]))
    every_repo = (f"in each of the {len(repos)} repositories" if beaten == len(repos) else
                  f"in {beaten} of the {len(repos)} repositories")
    report = ("the other methods only at the end" if late else
              "see `results/realbench_cdf.csv` for the other methods")
    r_full = [(by_k[k]["occ"]["wasted"] - by_k[k]["reactive"]["coord"])
              / by_k[k]["reactive"]["repair"] for k in ks]
    r_half = [(0.5 * by_k[k]["occ"]["wasted"] - by_k[k]["reactive"]["coord"])
              / by_k[k]["reactive"]["repair"] for k in ks]
    lines += [
        "",
        f"* Textual conflicts: Git worktrees and the merge queue found {both(t, 'after')} only "
        f"after the agents finished, then reopened the work ({both(t, 'extra')} extra calls). "
        f"Claim Plane serialized {pct(t['claim']['serialized'])}% and idled "
        f"{pct(t['claim']['idle'])}%. STORM found {pct(t['storm']['work'])}% while the agents "
        f"worked but wasted {pct(t['storm']['wasted'])}% on rejected writes, and in "
        f"{dirty:.1f}% of its runs an agent tested another's unfinished edits. OCC found them at "
        f"commit and wasted {pct(t['occ']['wasted'])}%. rtxn found {pct(t['reactive']['work'])}% "
        f"while working and the rest at commit, and spent {pct(t['reactive']['extra'])}% on "
        f"refresh and repair (commit-time repair {pct(t['ctr']['extra'])}%, {cheaper_text}).",
        f"* Makespan on textual conflicts: {ranking}. STORM has no merges to redo but publishes "
        f"broken features (next item). Kept work, which commit-time repair also has, explains "
        f"{kept:.0f}% of rtxn's makespan saving over OCC; early notification explains the rest.",
        f"* Semantic conflicts: Git worktrees published the broken merge in "
        f"{runs_of(s['naive'])} and STORM in {runs_of(s['storm'])}; every other method found "
        f"each conflict before publishing it (the merge queue after the agents finished).",
        f"* Clean pairs: when another feature publishes a file that a transaction read or wrote, "
        f"the transaction must refresh even without a conflict, and redo its test and commit if "
        f"it had reached them. rtxn spent {pct(c['reactive']['extra'])}% on refresh and repair "
        f"(commit-time repair {pct(c['ctr']['extra'])}%) and needed "
        f"{c['reactive']['makespan']:.2f} of serial's rounds; Git worktrees and the merge "
        f"queue, which pay nothing when merges succeed, needed {c['naive']['makespan']:.2f}.",
        f"* Early notification (Fig. 6e): rtxn reported {at[80]['reactive']:.0f}% of the textual "
        f"conflicts by 80% of the plan; STORM, which rejects the first overlapping write, "
        f"{at[40]['storm']:.0f}% by 40%; {report}.",
        f"* More concurrent features ({n_groups} groups): Claim Plane serialized {serialized} "
        f"and idled up to {max(r['idle'] for r in g['claim']):.0f}% of the plan. Git worktrees "
        f"published a broken feature in up to {max(r['broken_runs'] for r in g['naive']):.1f}% "
        f"of the runs and STORM in up to {max(r['broken_runs'] for r in g['storm']):.1f}%; OCC "
        f"needed {min(occ):.2f}\u2013{max(occ):.2f} of serial's rounds. {rx}, from "
        f"{by_k[first]['reactive']['makespan']:.2f} (k = {first}) to "
        f"{by_k[last]['reactive']['makespan']:.2f} (k = {last}), {min(below):.0f}\u2013"
        f"{max(below):.0f}% below commit-time repair (STORM: "
        f"{by_k[first]['storm']['makespan']:.2f} to {by_k[last]['storm']['makespan']:.2f}).",
        f"* Per repository (`results/realbench_repo.csv`, textual conflicts): {every_repo}, rtxn "
        f"needed fewer rounds than every concurrent method except STORM, which needed fewer in "
        f"{storm_fewer}.",
        f"* Break-even repair cost (`results/realbench_k.csv`, solving "
        f"`f * wasted_OCC = coord_rtxn + r * repair_rtxn` across k = {first}..{last}): in total "
        f"calls, rtxn matches OCC when one repair call costs "
        f"{min(r_full):.1f}\u2013{max(r_full):.1f} scripted calls (f = 1), or "
        f"{min(r_half):.1f}\u2013{max(r_half):.1f} if a restart keeps half of its work (f = 0.5).",
        "* Scope: agents replay finished patches and repair at a fixed cost, so the replay "
        "measures when conflicts are found and how much work is redone, not how well a model "
        "explores or repairs. Claim Plane gets exact intents, its best case; the pairwise test "
        "oracle would miss conflicts that need three features; STORM and Claim Plane run under "
        "our scheduler, not their own harnesses. LLM agents have run on one CooperBench pair "
        "only (the live runs); `eval/` prepares the rest.",
        "",
        f"Replay invariants (re-checked by this script on the raw runs): "
        f"**{len(pairs) + len(groups):,} runs, {len(problems)} violation(s)**. They require that "
        f"every method run the same pairs, groups, and seeds; that no run lose a feature; that "
        f"no method except Git worktrees and STORM publish a broken feature; and that rtxn and "
        f"commit-time repair never waste a call or idle."]
    return lines, problems


def rendered(rows: Sequence[Dict[str, object]], fields: Sequence[str]) -> str:
    """The text bench.common.write_csv writes for rows, to detect stale summary files."""
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(fields), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _fmt(row[k]) for k in fields})
    return out.getvalue()


def file_text(name: str) -> str:
    path = os.path.join(RESULTS, name)
    if not os.path.exists(path):
        return ""
    with open(path, newline="", encoding="utf-8") as handle:
        return handle.read()


def floats(row: Dict[str, str]) -> Numbers:
    """The numeric cells of a CSV row; nan stays nan, text and blank cells are dropped."""
    out: Numbers = {}
    for name, value in row.items():
        try:
            out[name] = float(value)
        except ValueError:
            continue
    return out


def nz(value: float) -> str:
    """A percentage as pct() writes it, or an en dash when it does not apply (nan)."""
    return "\u2013" if math.isnan(value) else pct(value)


def slash(rows: Sequence[Numbers], field: str, spec: str) -> str:
    return " / ".join(format(r[field], spec) for r in rows)


def md(text: str) -> str:
    """Escape Markdown emphasis outside code spans, and table pipes everywhere."""
    parts = text.split("`")
    escaped = [re.sub(r"([*_])", r"\\\1", part) if i % 2 == 0 else part
               for i, part in enumerate(parts)]
    return "`".join(escaped).replace("|", "\\|")


def semantic_jobs(jobs: Sequence[Tuple[str, ...]]) -> set:
    """The replay jobs that contain a pair of features with a semantic conflict."""
    pairs: Dict[Tuple[str, str], List[Tuple[int, int]]] = defaultdict(list)
    for row in table("cooperbench_gold_pairs.csv"):
        if row["verdict"] == "semantic_conflict":
            pairs[(row["repo"], row["task"])].append((int(row["f1"]), int(row["f2"])))

    def semantic(job: Tuple[str, ...]) -> bool:
        members = set(map(int, job[2].split("+")))
        return any(a in members and b in members for a, b in pairs[(job[0], job[1])])

    return {job for job in jobs if semantic(job)}


def robust_problems(phases: Dict[str, List[Dict[str, str]]], base: List[Dict[str, str]],
                    jobs: set, semantic: set) -> List[str]:
    """Re-check the robustness runs; one message per broken rule, with its run count."""
    bad: Dict[str, int] = defaultdict(int)
    for phase, rows in phases.items():
        for r in rows:
            cell = f"robust {phase}/{r['method']}/{r['fault']}"
            if int(r["lost"]) > 0 and (r["method"], r["fault"]) not in LOSSY:
                bad[f"{cell}: a feature was lost"] += 1
            if int(r["broken"]) > 0 and r["method"] in NEVER_BROKEN and r["fault"] != "nogate":
                bad[f"{cell}: a broken feature was published"] += 1
            if r["method"] in ("ctr", "reactive") and (int(r["wasted"]) or int(r["idle"])):
                bad[f"{cell}: calls were wasted or agents idled"] += 1
            if bool(r["order"]) != (r["fault"] in ORDER_FAULTS):
                bad[f"{cell}: the serialization order was (not) checked"] += 1
            if r["order"] == "unmapped":
                bad[f"{cell}: a cycle has no Adya class"] += 1
            if (r["order"] and r["method"] in SERIALIZABLE and r["fault"] != "notrack"
                    and r["order"] != "none"):
                bad[f"{cell}: the history is not conflict serializable"] += 1
    for r in phases["crash"]:
        cell = f"robust crash/{r['method']}/{r['fault']}"
        if int(r["crashes"]) != (2 if r["method"] == "reactive" else min(2, int(r["k"]) - 1)):
            bad[f"{cell}: wrong number of crashes"] += 1
        if r["fault"] == "crash" and (r["signaled"] != r["owed"] or r["late"] != "0"):
            bad[f"{cell}: recovery did not deliver every owed notification"] += 1
    for r in phases["death"]:
        if not r["victim"] or not r["death_round"]:
            bad[f"robust death/{r['method']}: no agent died"] += 1
        if r["method"] != "storm" and r["residue"] != "nan" and float(r["residue"]) > 0:
            bad[f"robust death/{r['method']}: the dead agent's edits stayed visible"] += 1
    fields = [f for f in base[0] if f != "seconds"]
    twins = {(r["method"],) + job_key(r): r for r in base}
    for r in phases["normal"]:
        twin = twins.get((r["method"],) + job_key(r))
        if twin is None or any(r[f] != twin[f] for f in fields):
            bad[f"robust normal/{r['method']}: differs from its run in realbench_*.csv"] += 1
    cells: Dict[Tuple[str, str, str], List[Tuple[str, ...]]] = defaultdict(list)
    for phase, rows in phases.items():
        for r in rows:
            cells[(phase, r["method"], r["fault"])].append(job_key(r))
    large = set()
    for (phase, method, fault), keys in sorted(cells.items()):
        cell = f"robust {phase}/{method}/{fault}"
        if len(keys) != len(set(keys)):
            bad[f"{cell}: a job ran twice"] += 1
        if phase == "large":
            large.add(frozenset(keys))
        elif set(keys) != (semantic if fault == "nogate" else jobs):
            bad[f"{cell}: did not run the replay's seed-1 jobs"] += 1
    if len(large) > 1:
        bad["robust large: methods ran different groups"] += 1
    problems = [f"{message} ({n:,} run(s))" for message, n in sorted(bad.items())]
    serial = serial_rounds(base)
    k_rows = rs.k_rows(phases["large"])
    summaries = {
        "robust_variants.csv": (rs.variants(phases["normal"], phases["ablation"], base, serial),
                                rs.VARIANT_FIELDS),
        "robust_crash.csv": (rs.crash_rows(phases["crash"], phases["normal"], serial),
                             rs.CRASH_FIELDS),
        "robust_death.csv": (rs.death_rows(phases["death"], serial), rs.DEATH_FIELDS),
        "robust_order.csv": (rs.order_rows(phases), rs.ORDER_FIELDS),
        "robust_k.csv": (k_rows, rs.K_FIELDS),
        "realbench_k_all.csv": ([*table("realbench_k.csv"), *k_rows], rs.K_FIELDS)}
    stale = [f"results/{name} is stale: run `python -m bench.robust_summary`"
             for name, (rows, names) in summaries.items()
             if file_text(name) != rendered(rows, names)]
    return problems + stale + rs.stuck_rows(phases)


def robust_section() -> Tuple[List[str], List[str]]:
    phases = {phase: rs.load(phase) for phase in rs.PHASES}
    missing = [phase for phase, rows in phases.items() if not rows]
    if missing:
        return [], [f"results/robust_{phase}_raw.csv is missing: run `make bench-robust`"
                    for phase in missing]
    base = [r for name in ("realbench_pairs.csv", "realbench_groups.csv")
            for r in table(name) if r["seed"] == "1"]
    jobs = {job_key(r) for r in base}
    semantic = semantic_jobs(jobs)
    problems = robust_problems(phases, base, jobs, semantic)
    features = {"all": sum(len(j[2].split("+")) for j in jobs),
                "semantic": sum(len(j[2].split("+")) for j in semantic)}
    v = {(r["variant"], r["scope"]): floats(r) for r in table("robust_variants.csv")}
    crash = {(r["method"], r["fault"]): (r["label"], floats(r))
             for r in table("robust_crash.csv")}
    death = {r["method"]: floats(r) for r in table("robust_death.csv")}
    order = {(r["phase"], r["method"], r["fault"]): floats(r)
             for r in table("robust_order.csv") if r["kind"] == "all"}
    clean = {r["method"]: floats(r) for r in table("robust_order.csv")
             if r["phase"] == "normal" and r["kind"] == "clean"}
    by_k: Dict[int, Dict[str, Numbers]] = defaultdict(dict)
    for r in table("robust_k.csv"):
        by_k[int(r["k"])][r["method"]] = floats(r)
    ks = sorted(by_k)
    rx, ctr, occ = v[("rtxn", "all")], v[("ctr", "all")], v[("occ", "all")]
    notrack, nogate = v[("notrack", "all")], v[("nogate", "semantic")]
    lines = ["### Ablation, crashes, dead agents, and serialization order (`make bench-robust`, "
             "paper §5.3, Table 2)", "",
             f"Each run replays one of the {len(jobs):,} seed-1 CooperBench jobs (pairs and "
             f"groups; {len(semantic)} contain a semantically conflicting pair) with one "
             f"mechanism removed or one fault injected. Makespan is relative to serial "
             f"execution; extra work is refresh, repair, and redone calls as a percentage of "
             f"the plan's calls.", "",
             "| configuration | runs | makespan | extra work (%) "
             "| runs publishing a broken feature (%) | features lost (%) |",
             "|---|---:|---:|---:|---:|---:|"]
    for (name, scope), label in VARIANTS.items():
        r = v[(name, scope)]
        lines.append(f"| {label} | {r['runs']:,.0f} | {r['makespan']:.2f} \u00b1 "
                     f"{r['makespan_ci']:.2f} | {r['extra']:.0f} | {pct(r['broken_runs'])} | "
                     f"{pct(100 * r['lost'] / features[scope])} |")
    lines += ["", "Crashes: rtxn's trusted process is killed inside the first two "
              "publications, by two different agents, and restarts with recovery; STORM's "
              "Manager restarts after each of the first two agents finishes. *Owed* counts, "
              "for rtxn, the notifications a crashed publication owed to running transactions; "
              "for STORM, the (agent, file) pairs whose cached version was stale at the restart "
              "and that the agent wrote again (signaled = its next write was rejected naming "
              "the file).", "",
              "| fault | crashes | owed | signaled at recovery | signaled later | never "
              "| runs missing one (%) | stale writes accepted | features lost "
              "| makespan (no fault) |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for method, fault in (("reactive", "crash"), ("reactive", "crash-nointent"),
                          ("storm", "restart"), ("storm", "restart-cache")):
        label, r = crash[(method, fault)]
        stale = "\u2013" if method == "reactive" else count(r["stale_writes"])
        lines.append(f"| {label} | {count(r['crashes'])} | {count(r['owed'])} | "
                     f"{count(r['signaled'])} | {count(r['late'])} | {count(r['missed'])} | "
                     f"{pct(r['missed_runs'])} | {stale} | {count(r['lost'])} | "
                     f"{r['makespan']:.2f} ({r['makespan_normal']:.2f}) |")
    lines += ["", "Dead agent: one seeded agent dies after half of its edits and never "
              "returns.", "",
              "| method | makespan | idle (% of plan) | runs leaving its edits visible (%) "
              "| its lines left visible (%) | runs publishing a broken feature (%) |",
              "|---|---:|---:|---:|---:|---:|"]
    for method in ("naive", "mq", "claim", "storm", "reactive"):
        r = death[method]
        lines.append(f"| {replay_label(method)} | {r['makespan']:.2f} | {pct(r['idle'])} | "
                     f"{pct(r['residue_runs'])} | {nz(r['residue'])} | "
                     f"{pct(r['broken_runs'])} |")
    phase_names = {"normal": "replay", "large": f"k = {joined([str(k) for k in ks])}",
                   "ablation": "ablation", "crash": "crashes"}
    fault_names = {"none": "", "nogate": " \u2212 commit gate",
                   "notrack": " \u2212 dependency tracking", "crash": ", crashes"}
    lines += ["", "Serialization order: a direct serialization graph at file granularity "
              "(Adya). G0 is a write cycle; G1 means an agent read an intermediate version or "
              "a write/read cycle; G2 is a cycle through an anti-dependency.", "",
              "| phase | method | runs | conflict serializable (%) | G0 (%) | G1 (%) | G2 (%) |",
              "|---|---|---:|---:|---:|---:|---:|"]
    for (phase, method, fault), r in sorted(
            order.items(), key=lambda item: (list(phase_names).index(item[0][0]),
                                             list(REPLAY).index(item[0][1]),
                                             list(fault_names).index(item[0][2]))):
        lines.append(f"| {phase_names[phase]} | {replay_label(method)}{fault_names[fault]} | "
                     f"{count(r['runs'])} | {pct(r['none'])} | {pct(r['G0'])} | "
                     f"{pct(r['G1'])} | {pct(r['G2'])} |")
    lines += ["", f"Larger groups ({joined([f'k = {k}' for k in ks])}; "
              f"{joined([count(by_k[k]['reactive']['runs']) for k in ks])} runs per "
              f"method). Cells are k = {' / '.join(map(str, ks))}.", "",
              "| method | makespan | extra work (%) | idle (% of plan) "
              "| tests run on another agent's unfinished edits (per run) |",
              "|---|---:|---:|---:|---:|"]
    for method in REPLAY:
        rows = [by_k[k][method] for k in ks]
        lines.append(f"| {replay_label(method)} | {slash(rows, 'makespan', '.2f')} | "
                     f"{slash(rows, 'extra', '.0f')} | {slash(rows, 'idle', '.0f')} | "
                     f"{slash(rows, 'dirty_tests', '.1f')} |")
    kept = 100 * (occ["makespan"] - ctr["makespan"]) / (occ["makespan"] - rx["makespan"])
    intent, nointent = crash[("reactive", "crash")][1], crash[("reactive", "crash-nointent")][1]
    cleared, cached = crash[("storm", "restart")][1], crash[("storm", "restart-cache")][1]
    storm_order = order[("normal", "storm", "none")]
    others = [order[("normal", m, "none")]["G2"] for m in ("naive", "mq", "claim")]
    below = [100 * (by_k[k]["ctr"]["makespan"] - by_k[k]["reactive"]["makespan"])
             / by_k[k]["ctr"]["makespan"] for k in ks]
    fastest = [min(by_k[k], key=lambda m: by_k[k][m]["makespan"]) for k in ks]
    lines += [
        "",
        f"* Ablation: kept work, which commit-time repair also has, explains {kept:.0f}% of "
        f"rtxn's makespan saving over OCC; early notification explains the rest. Without "
        f"dependency tracking nothing is ever stale, so nothing is notified or refreshed: the "
        f"makespan drops to {notrack['makespan']:.2f}, but every run loses features "
        f"({count(notrack['lost'])} of {features['all']:,}) and every history has a G2 cycle. "
        f"Without the commit gate, {nogate['broken_runs']:.0f}% of the runs with a semantic "
        f"pair published a broken feature ({count(nogate['broken_features'])} features).",
        f"* rtxn crashes: with the intent record, recovery delivered all "
        f"{count(intent['owed'])} notifications owed by {count(intent['crashes'])} crashed "
        f"publications, and makespan did not change. Without it, the ref moves before the "
        f"metadata: {count(nointent['missed'])} of {count(nointent['owed'])} were never "
        f"delivered ({nointent['missed_runs']:.0f}% of the runs), the rest arrived "
        f"{nointent['delay']:.1f} rounds late on average, and makespan rose to "
        f"{nointent['makespan']:.2f}.",
        f"* STORM restarts ({count(cleared['crashes'])}): with caches cleared, none of the "
        f"{count(cleared['owed'])} stale (agent, file) pairs was signaled "
        f"({cleared['missed_runs']:.0f}% of the runs). With caches kept, "
        f"{count(cached['missed'])} of {count(cached['owed'])} were missed, "
        f"{count(cached['stale_writes'])} stale writes were accepted, "
        f"{count(cached['lost'])} features were lost, and {count(cached['phantom'])} "
        f"rejections named files whose cached version was current (a fresh Manager restarts "
        f"every file at version 1).",
        f"* Dead agent: Git worktrees, the merge queue, and rtxn discard its unpublished work. "
        f"STORM left part of it in the shared workspace in "
        f"{death['storm']['residue_runs']:.0f}% of the runs ({death['storm']['residue']:.0f}% "
        f"of its lines). Claim Plane held its "
        f"claims until the lease expired: the others idled "
        f"{death['claim']['idle'] / 100:.1f}\u00d7 the plan and makespan reached "
        f"{death['claim']['makespan']:.2f}.",
        f"* Order: rtxn's histories were conflict serializable in every run of every phase, "
        f"including crashes and larger groups. In "
        f"{storm_order['G0'] + storm_order['G1']:.0f}% of STORM's runs an agent built on "
        f"another's unfinished edits or their writes "
        f"interleaved (G1 or G0); Git worktrees, the merge queue, and Claim Plane published "
        f"work based on a replaced version (G2) in {min(others):.0f}\u2013{max(others):.0f}% "
        f"of theirs. File granularity overstates G2: it counts runs whose merged files passed "
        f"every test (on clean pairs, {clean['naive']['G2']:.0f}% for Git worktrees).",
        f"* Larger groups: {joined(sorted({replay_label(m) for m in fastest}))} had the lowest "
        f"makespan, but its agents idled and ran tests on others' unfinished edits. rtxn "
        f"stayed {joined([f'{b:.1f}%' for b in below])} below commit-time repair.",
        "* Scope: the test oracle follows the recorded outcomes of the replay, and crashes are "
        "process kills (SIGKILL), not power loss.",
        "",
        f"Robustness invariants (re-checked by this script on the raw runs): "
        f"**{sum(map(len, phases.values())):,} runs, {len(problems)} violation(s)**. They "
        f"require that each configuration run every seed-1 job once (the commit-gate ablation: "
        f"every job with a semantic pair); that normal runs equal the replay's; that only "
        f"rtxn without dependency tracking and STORM with kept caches lose a feature; that "
        f"only rtxn without the commit gate publishes a broken feature among the methods that "
        f"never do; that rtxn and commit-time repair never waste a call or idle; that every "
        f"history of OCC, commit-time repair, rtxn, and serial execution be conflict "
        f"serializable; that recovery deliver every owed notification; that no run hang; and "
        f"that the summary CSVs match the raw runs."]
    return lines, problems


def code_span(text: str) -> str:
    fence = "``" if "`" in text else "`"
    pad = " " if fence == "``" else ""
    return f"{fence}{pad}{text}{pad}{fence}".replace("|", "\\|")


def forge_problems(rows: Sequence[Dict[str, str]]) -> List[str]:
    problems = []
    ids = [r["id"] for r in rows]
    problems += [f"forge_matrix.csv: attack {i} appears twice" for i in sorted(set(ids))
                 if ids.count(i) > 1]
    for r in rows:
        where = f"forge_matrix.csv: {r['id']}"
        if r["system"] not in FORGE_TRUST:
            problems.append(f"{where} has unknown system {r['system']!r}")
        if r["outcome"] not in ("blocked", "caught", "undetected"):
            problems.append(f"{where} has unknown outcome {r['outcome']!r}")
        if r["outcome"] == "blocked" and r["effect"] != "none":
            problems.append(f"{where} is blocked but had an effect")
        if (r["outcome"] == "undetected") != (r["check"] == "none"):
            problems.append(f"{where}: outcome {r['outcome']} disagrees with check "
                            f"{r['check']!r}")
    return problems


def forge_section() -> Tuple[List[str], List[str]]:
    rows = table("forge_matrix.csv")
    if not rows:
        return [], ["results/forge_matrix.csv is missing: run `make bench-forge`"]
    problems = forge_problems(rows)
    lines = ["### Forged metadata (`make bench-forge`, paper §5.3)", "",
             "Each attack runs against the system's own code with the access in the "
             "*requires* column. *Blocked*: the system refused the forged input; *caught*: a "
             "later check refused the result; *undetected*: the forged state was published or "
             "kept.", "",
             "| system | trusts | attacks | blocked | caught | undetected "
             "| undetected with agent tools only |",
             "|---|---|---:|---:|---:|---:|---:|"]
    for system, trust in FORGE_TRUST.items():
        mine = [r for r in rows if r["system"] == system]
        tools = [r for r in mine if r["requires"].startswith("agent tools only")]
        outcomes = [sum(r["outcome"] == o for r in mine)
                    for o in ("blocked", "caught", "undetected")]
        missed = sum(r["outcome"] == "undetected" for r in tools)
        name = "**rtxn**" if system == "rtxn" else system
        lines.append(f"| {name} | {trust} | {len(mine)} | "
                     f"{' | '.join(map(str, outcomes))} | {missed} of {len(tools)} |")
    holes = [r for r in rows if r["system"] == "rtxn" and r["outcome"] == "undetected"]
    lines += ["", "rtxn's undetected attacks:", ""]
    lines += [f"* {r['id']}, {md(r['requires'])}: {md(r['attack'])} \u2192 {md(r['effect'])}."
              for r in holes]
    lines += ["", "R5b and R6b need a test that covers the stale-derived change; R9 needs a "
              "validator that rejects a run with zero tests; R7 needs database write access, "
              "which the deployment denies to agents. STORM trusts the versions its editor "
              "sends, so terminal edits, laundering, and retries bypass them; Claim Plane "
              "trusts declared intents, so it catches only what its worktree verifier or a "
              "self-reported trace shows.", "",
              f"<details><summary>All {len(rows)} attacks</summary>", "",
              "| id | system | attack | method | requires | outcome | check | effect | code |",
              "|---|---|---|---|---|---|---|---|---|"]
    lines += [f"| {r['id']} | {r['system']} | {md(r['attack'])} | {code_span(r['method'])} | "
              f"{md(r['requires'])} | {r['outcome']} | {md(r['check'])} | {md(r['effect'])} | "
              f"{code_span(r['code'])} |" for r in rows]
    lines += ["", "</details>", "",
              f"Forgery invariants (re-checked by this script): **{len(rows)} attacks, "
              f"{len(problems)} violation(s)**. They require unique attack ids, a known "
              f"outcome, no effect when an attack was blocked, and a named check exactly when "
              f"an attack was blocked or caught."]
    return lines, problems


STORM_CONSISTENT = ("divergent_files", "misattributed", "spurious_rejections",
                    "lost_shell_edits", "version_overcount", "version_undercount",
                    "owner_divergent", "hash_divergent", "version_divergent",
                    "invisible_shell_edits")


def agents_problems(storm: Sequence[Dict[str, str]],
                    rtxn: Sequence[Dict[str, str]]) -> List[str]:
    problems = []
    for name, rows, group, groups in (
            ("storm_scale.csv", storm, "workload", storm_scale.WORKLOADS),
            ("rtxn_scale.csv", rtxn, "validator", rtxn_scale.VALIDATORS)):
        runs = [r for r in rows if r["row"] == "run"]
        keys = {(r[group], int(r["agents"]), r["seed"]) for r in runs}
        want = {(g, n, str(s)) for g in groups for n in storm_scale.AGENTS
                for s in range(storm_scale.SEEDS)}
        if len(keys) != len(runs) or keys != want:
            problems.append(f"results/{name}: runs are missing or repeated")
    bad: Dict[str, int] = defaultdict(int)
    for r in storm:
        if r["row"] != "run":
            continue
        for column in ("errors", "torn_lines", "lost_edits"):
            bad[f"storm_scale {r['workload']}: {column} is not 0"] += r[column] != "0"
        if r["workload"] == "W1":
            for column in STORM_CONSISTENT:
                bad[f"storm_scale W1: {column} is not 0"] += r[column] != "0"
    for r in rtxn:
        if r["row"] != "run":
            continue
        for column in (*rtxn_scale.VIOLATIONS, "errors", "failed_cas", "marker_lines"):
            bad[f"rtxn_scale: {column} is not 0"] += r[column] != "0"
        bad["rtxn_scale: an acknowledged edit was not published"] += \
            r["acked_edits"] != r["publications"]
    return problems + [f"{message} ({n} run(s))" for message, n in sorted(bad.items()) if n]


def by_agents(means: Dict[Tuple[str, int], Numbers], ns: Sequence[int],
              names: Dict[str, str], rows: Sequence[Tuple[str, str, str, str]]) -> List[str]:
    """Table rows (group, metric label, column, format) with one cell per N; a group's
    name appears on its first row only."""
    lines, shown = [], set()
    for group, label, column, spec in rows:
        cells = [format(means[(group, n)][column], spec) for n in ns]
        name = "" if group in shown else names[group]
        lines.append(f"| {name} | {label} | {' | '.join(cells)} |")
        shown.add(group)
    return lines


def agents_section() -> Tuple[List[str], List[str]]:
    storm, rtxn = table("storm_scale.csv"), table("rtxn_scale.csv")
    if not storm or not rtxn:
        return [], ["results/storm_scale.csv or rtxn_scale.csv is missing: run "
                    "`make bench-agents`"]
    problems = agents_problems(storm, rtxn)
    sm = {(r["workload"], int(r["agents"])): floats(r) for r in storm if r["row"] == "mean"}
    rm = {(r["validator"], int(r["agents"])): floats(r) for r in rtxn if r["row"] == "mean"}
    ns = sorted({n for _, n in sm})
    top = ns[-1]
    header = ["| workload | metric | " + " | ".join(f"N = {n}" for n in ns) + " |",
              "|---|---|" + "---:|" * len(ns)]
    share = f"{storm_scale.CMD_SHARE:.0%}"
    names = {"W1": "W1: editor only", "W2": f"W2: + {share} commands via the Manager",
             "W3": f"W3: + {share} commands in a shell", "tests": "tests",
             "none": "none"}
    lines = ["### Many concurrent agents: STORM and rtxn (`make bench-agents`, paper §5.3)", "",
             f"N agents edit {storm_scale.FILES} small files for {storm_scale.SECONDS:.0f} s "
             f"({storm_scale.HOT_FILES} hot files get {storm_scale.HOT_SHARE:.0%} of the "
             f"edits), {storm_scale.SEEDS} seeds; an agent gives up an edit after "
             f"{storm_scale.MAX_ATTEMPTS} rejections; cells are means over the seeds. STORM runs "
             f"its real Manager in one "
             f"asyncio process; *records disagree* counts files whose content, version, or "
             f"owner differs from the Manager's records at the end.", ""] + header
    lines += by_agents(sm, ns, names, (
        ("W1", "edits/s", "goodput", ",.0f"),
        ("W1", "rejected writes per edit", "rejections_per_acked", ".2f"),
        ("W1", "edits given up", "retries_exhausted", ",.0f"),
        ("W1", "files whose records disagree", "divergent_files", ",.0f"),
        ("W2", "edits/s", "goodput", ",.0f"),
        ("W2", "files whose records disagree", "divergent_files", ",.0f"),
        ("W2", "edits credited to the wrong agent", "misattributed", ",.0f"),
        ("W2", "rejections of a current version", "spurious_rejections", ",.0f"),
        ("W3", "edits/s", "goodput", ",.0f"),
        ("W3", "files whose records disagree", "divergent_files", ",.0f"),
        ("W3", "shell edits the Manager never saw", "invisible_shell_edits", ",.0f"),
        ("W3", "shell edits lost", "lost_shell_edits", ",.0f")))
    lines += ["", "rtxn runs N agent processes against one protected repository through its "
              "real gateway, coordinator, guard hook, SQLite store, and validator (the "
              "repository's smoke test and the task's hidden test on every candidate; "
              "*none* passes every candidate). STORM's W2 and W3 have no counterpart: rtxn's "
              "sandbox cannot write the repository.", "",
              header[0].replace("workload", "validator"), header[1]]
    lines += by_agents(rm, ns, names, (
        ("tests", "publications/s", "goodput", ".1f"),
        ("tests", "rejected commits per publication", "rejections_per_acked", ".2f"),
        ("tests", "median edit latency (s)", "edit_p50_s", ".2f"),
        ("tests", "agents that published nothing", "idle_agents", ".1f"),
        ("none", "publications/s", "goodput", ".1f"),
        ("none", "rejected commits per publication", "rejections_per_acked", ".2f")))
    span = {w: [sm[(w, n)]["divergent_files"] for n in ns] for w in ("W2", "W3")}
    first, last = rm[("tests", ns[0])], rm[("tests", top)]
    lines += [
        "",
        f"* STORM: editor-only agents keep its records consistent at every N, but at N = "
        f"{top} they gave up {count(sm[('W1', top)]['retries_exhausted'])} edits. With "
        f"commands through the Manager, {min(span['W2']):.0f}\u2013{max(span['W2']):.0f} of "
        f"the {storm_scale.FILES} files disagree with its records; with commands in a shell, "
        f"{min(span['W3']):.0f}\u2013{max(span['W3']):.0f} disagree and up to "
        f"{max(sm[('W3', n)]['lost_shell_edits'] for n in ns):.0f} shell edits are lost.",
        f"* rtxn never lost, duplicated, or tore an edit, and the offline audit of every "
        f"publication against Git found no mismatch. With tests, publications fell from "
        f"{first['goodput']:.1f} to {last['goodput']:.1f}/s at N = {top}, with "
        f"{last['rejections_per_acked']:.1f} rejected commits per publication, and "
        f"{last['idle_agents']:.0f} of {top} agents published nothing in "
        f"{storm_scale.SECONDS:.0f} s.",
        "* The rates are not comparable: a STORM edit appends a line inside one process, an "
        "rtxn publication runs Git and the tests.",
        "",
        f"Agent-scale invariants (re-checked by this script): "
        f"**{sum(r['row'] == 'run' for r in storm + rtxn)} runs, {len(problems)} "
        f"violation(s)**. They require every (workload or validator, N, seed) run once; no "
        f"error, torn line, or lost acknowledged edit in STORM, and consistent records for its "
        f"editor-only agents; and for rtxn, no lost, phantom, duplicated, or torn edit, no "
        f"audit mismatch, no open transaction or unresolved intent, and every acknowledged "
        f"edit published."]
    return lines, problems


STORE_ANOMALIES = (("corrupt", "unreadable store"), ("partial", "half-applied commits"),
                   ("lost_acked", "lost ACKs"), ("dup_seq", "duplicate seqs"),
                   ("order_violations", "order violations"), ("lost_updates", "lost updates"),
                   ("missed_notifications", "missed notifications"))
LOCKED = (store_ablation.SQLITE, store_ablation.PG, store_ablation.LOCKFILE,
          store_ablation.FLOCK, store_ablation.ATOMIC)
CRASH_SAFE = (store_ablation.SQLITE, store_ablation.PG, store_ablation.ATOMIC)
CRASH_OUTCOMES = ("recovered", "stuck", "probe_failed")


def bad_cell(value: str) -> bool:
    return value not in ("", "0", "0.0")


def store_problems(runs: Sequence[Dict[str, str]], crash: Sequence[Dict[str, str]],
                   trials: Sequence[Dict[str, str]]) -> List[str]:
    sa = store_ablation
    problems = []
    keys = {(r["backend"], int(r["agents"]), int(r["history"])) for r in runs}
    if len(keys) != len(runs) or keys != {(b, n, h) for b in sa.BACKENDS
                                          for n in sa.AGENTS for h in sa.HISTORY}:
        problems.append("results/store_ablation.csv: runs are missing or repeated")
    bad: Dict[str, int] = defaultdict(int)
    for r in runs:
        if r["backend"] in LOCKED:
            for column in (*(c for c, _ in STORE_ANOMALIES), "errors", "hung", "torn_reads"):
                bad[f"store_ablation {r['backend']}: {column} is not 0"] += \
                    r[column] not in ("0", "0.0")
    summary = {r["backend"]: r for r in crash}
    if len(summary) != len(crash) or set(summary) != set(sa.BACKENDS):
        problems.append("results/store_ablation_crash.csv: backends are missing or repeated")
    for backend, row in summary.items():
        mine = [t for t in trials if t["backend"] == backend]
        want = {"trials": len(mine), "not_hit": sum(t["hit"] == "0" for t in mine),
                "acked": sum(int(t["acked"]) for t in mine),
                "errors": sum(int(t["errors"]) for t in mine)}
        want.update({f"hit_{p}": sum(t["hit"] == "1" and t["point"] == p for t in mine)
                     for p in sa.POINTS})
        want.update({c: sum(bad_cell(t[c]) for t in mine) for c in sa.CRASH_COUNTS})
        want.update({o: sum(t["outcome"] == o for t in mine) for o in CRASH_OUTCOMES})
        differ = sorted(k for k, v in want.items() if int(row[k]) != v)
        if differ or len(mine) != sa.TRIALS:
            problems.append(f"results/store_ablation_crash.csv: {backend} disagrees with "
                            f"its {len(mine)} trials on {', '.join(differ) or 'trials'}")
        if backend in CRASH_SAFE:
            for column in (*sa.CRASH_COUNTS, "stuck", "probe_failed", "errors"):
                bad[f"store_ablation_crash {backend}: {column} is not 0"] += row[column] != "0"
            bad[f"store_ablation_crash {backend}: a trial did not recover"] += \
                row["recovered"] != row["trials"]
    return problems + [f"{message} ({n} run(s))" for message, n in sorted(bad.items()) if n]


def rate(value: float) -> str:
    return f"{value:.1f}" if value < 10 else f"{value:,.0f}"


def store_anomalies(rows: Sequence[Dict[str, str]]) -> str:
    """What broke across a store's runs: per anomaly, the runs and the worst count."""
    parts = []
    for column, label in STORE_ANOMALIES:
        hit = [r for r in rows if bad_cell(r[column])]
        if not hit:
            continue
        if column == "corrupt":
            parts.append(f"{label} after {len(hit)} of {len(rows)} runs")
            continue
        worst = max(hit, key=lambda r: float(r[column]))
        expected = (f" of {count(float(worst['notes_expected']))} expected"
                    if column == "missed_notifications" else "")
        runs_hit = f"{len(hit)} run{'s' if len(hit) != 1 else ''}"
        parts.append(f"{label} in {runs_hit} (up to {count(float(worst[column]))}{expected})")
    return joined(parts)


def store_section() -> Tuple[List[str], List[str]]:
    sa = store_ablation
    runs, crash = table("store_ablation.csv"), table("store_ablation_crash.csv")
    trials = table("store_ablation_crash_trials.csv")
    if not runs or not crash or not trials:
        return [], ["results/store_ablation*.csv is missing: run `make bench-store`"]
    problems = store_problems(runs, crash, trials)
    cell = {(r["backend"], int(r["agents"]), int(r["history"])): r for r in runs}
    broke = {k for k, r in cell.items() if any(bad_cell(r[c]) for c, _ in STORE_ANOMALIES)}
    top, deep = sa.AGENTS[-1], sa.HISTORY[-1]
    lines = ["### Metadata store: database versus files (`make bench-store`, paper §4.5 and "
             "§5.5, Fig. 5 d)", "",
             f"One commit protocol (stale check, version bump, publication, notification of "
             f"active readers) runs over seven metadata stores from N agent processes for "
             f"{sa.SECONDS:.0f} s, after a prefilled history of H committed transactions. "
             f"Every client logs its own calls, and the checks compare the final store with "
             f"those logs. Cells are commits/s; \u2020 marks a run that broke an invariant.",
             "", "| store | H | " + " | ".join(f"N = {n}" for n in sa.AGENTS) + " |",
             "|---|---:|" + "---:|" * len(sa.AGENTS)]
    for backend in sa.BACKENDS:
        for h in sa.HISTORY:
            cells = [rate(float(cell[(backend, n, h)]["commits_s"]))
                     + ("\u2020" if (backend, n, h) in broke else "") for n in sa.AGENTS]
            name = STORE_LABELS[backend] if h == sa.HISTORY[0] else ""
            lines.append(f"| {name} | {count(h)} | {' | '.join(cells)} |")
    lines += ["", "Broken invariants (\u2020):", ""]
    lines += [f"* {STORE_LABELS[b]}: {store_anomalies([r for r in runs if r['backend'] == b])}."
              for b in sa.BACKENDS if any(k[0] == b for k in broke)]
    json_deep = [float(r["commits_s"]) for r in runs
                 if r["backend"] in sa.JSON_BACKENDS and int(r["history"]) == deep]
    locked_json = [b for b in sa.JSON_BACKENDS if b in LOCKED]
    idle = sum(float(cell[(b, top, deep)]["commits_s"]) == 0 for b in locked_json)
    per = cell[(sa.PER_AGENT, top, deep)]
    lines += [
        "",
        f"SQLite and PostgreSQL keep every invariant and still commit "
        f"{rate(float(cell[(sa.SQLITE, top, deep)]['commits_s']))}/s and "
        f"{rate(float(cell[(sa.PG, top, deep)]['commits_s']))}/s at N = {top} and H = "
        f"{count(deep)}. The {len(locked_json)} locked JSON stores keep every invariant too, "
        f"but every call reads and rewrites the whole state, so after H = {count(deep)} the "
        f"JSON stores commit at most {rate(max(json_deep))}/s, and at N = {top} "
        f"{'none' if idle == len(locked_json) else len(locked_json) - idle} of the locked "
        f"ones commits within {sa.SECONDS:.0f} s. Per-agent logs are "
        f"the fastest store ({rate(float(per['commits_s']))}/s at N = {top}, H = "
        f"{count(deep)}) because no call waits for another, but without a global lock two "
        f"agents can take the same seq and both pass the stale check: that run has "
        f"{count(float(per['dup_seq']))} duplicate seqs, {count(float(per['lost_updates']))} "
        f"lost updates, and {count(float(per['missed_notifications']))} of "
        f"{count(float(per['notes_expected']))} notifications missed.",
        "",
        f"Crash trials: {sa.CRASH_AGENTS} agents, H = 0, {sa.TRIALS} trials per store. In "
        f"each, one agent SIGKILLs itself inside a commit that passed the stale check, "
        f"{sa.TRIALS // len(sa.POINTS)} trials at each of four points: after the check, after "
        f"the version bump, halfway through the write, and just before `COMMIT` (files: "
        f"before unlock or rename). A fresh process then loads the store and tries to commit "
        f"within {sa.STUCK_SECONDS:.0f} s. *Landed*: the agent reached its crash point before "
        f"the run ended. Only process crashes are injected, not power loss.",
        "",
        "| store | landed | recovered | stuck on the lock | commit failed | "
        "trials with an anomaly |",
        "|---|---:|---:|---:|---:|---|"]
    summary = {r["backend"]: r for r in crash}
    for backend in sa.BACKENDS:
        r = summary[backend]
        found = [f"{label} in {r[c]}" for c, label in STORE_ANOMALIES if r[c] != "0"]
        lines.append(f"| {STORE_LABELS[backend]} | {int(r['trials']) - int(r['not_hit'])} | "
                     f"{r['recovered']} | {r['stuck']} | {r['probe_failed']} | "
                     f"{', '.join(found) or 'none'} |")
    lock, flock = summary[sa.LOCKFILE], summary[sa.FLOCK]
    clean = [STORE_LABELS[b].split(" (")[0] for b in CRASH_SAFE
             if summary[b]["recovered"] == summary[b]["trials"]]
    lines += [
        "",
        f"{joined(clean)} recovered in every trial with no anomaly. "
        f"The lock file outlived its owner in {lock['stuck']} of {lock['trials']} trials, so "
        f"every later commit waits (Git's `index.lock` asks a human to remove it); rewriting "
        f"in place under `flock` left {flock['corrupt']} unreadable stores; per-agent logs "
        f"recovered but missed notifications in "
        f"{summary[sa.PER_AGENT]['missed_notifications']} of "
        f"{summary[sa.PER_AGENT]['trials']} trials.",
        "",
        f"Store invariants (re-checked by this script): **{len(runs)} runs and {len(trials)} "
        f"crash trials, {len(problems)} violation(s)**. They require every (store, N, H) run "
        f"once and every crash summary to match its trials; no anomaly, failed call, torn "
        f"read, or hang for SQLite, PostgreSQL, and the three locked JSON stores; and "
        f"recovery with no anomaly in every crash trial for SQLite, PostgreSQL, and the "
        f"atomic-rename JSON store."]
    return lines, problems


def block() -> Tuple[str, List[str]]:
    stress, problems = stress_section()
    replay, also = cooperbench_section()
    robust, robust_bad = robust_section()
    forge, forge_bad = forge_section()
    agents, agents_bad = agents_section()
    store, store_bad = store_section()
    workload, more = workload_section()
    pilot, most = pilot_section()
    lines = [BEGIN,
             "<!-- generated by scripts/update_readme.py from results/; do not edit -->",
             "",
             f"Measured on {machine()}. Timings depend on the machine; counts (tool calls, "
             f"rounds, aborts, notifications, examined transactions) are deterministic, "
             f"except in the time-windowed benchmarks (concurrent processes, many agents, "
             f"metadata store) and the LLM pilot.",
             ""] + stress + [""] + overhead_section() + [""] + scale_section() + [""] \
        + replay + [""] + robust + [""] + forge + [""] + agents + [""] + store + [""] \
        + pilot + [""] + workload + [""] + dependents_section() + [END]
    return "\n".join(lines), \
        problems + also + robust_bad + forge_bad + agents_bad + store_bad + more + most


def manifest_problems() -> List[str]:
    if not os.path.exists(MANIFEST):
        return ["figures/manifest.json is missing: run `make figures`"]
    with open(MANIFEST, encoding="utf-8") as handle:
        manifest = json.load(handle)
    problems = []
    for section in ("inputs", "outputs"):
        for path, digest in manifest.get(section, {}).items():
            full = os.path.join(REPO, path)
            if not os.path.exists(full):
                problems.append(f"{path} is missing: run `make figures`")
            elif sha256(full) != digest:
                problems.append(f"{path} differs from figures/manifest.json: run `make figures`")
    return problems


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="only verify EXPERIMENTS.md and the figures; exit 1 if stale")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    with open(DOC, encoding="utf-8") as handle:
        current = handle.read()
    start, end = current.find(BEGIN), current.find(END)
    if start < 0 or end < start:
        logger.error("EXPERIMENTS.md must contain %s ... %s", BEGIN, END)
        return 2
    text, problems = block()
    updated = current[:start] + text + current[end + len(END):]
    for problem in problems:
        logger.error("VIOLATION %s", problem)
    if not args.check:
        if updated != current:
            with open(DOC, "w", encoding="utf-8") as handle:
                handle.write(updated)
            logger.info("updated EXPERIMENTS.md")
        else:
            logger.info("EXPERIMENTS.md is up to date")
        return 1 if problems else 0
    stale = manifest_problems()
    if updated != current:
        diff = difflib.unified_diff(current.splitlines(), updated.splitlines(),
                                    "EXPERIMENTS.md", "EXPERIMENTS.md (regenerated)",
                                    lineterm="", n=1)
        logger.error("%s", "\n".join(diff))
        stale.append("EXPERIMENTS.md results section is stale: run `make figures`")
    for item in stale:
        logger.error("%s", item)
    if stale or problems:
        return 1
    logger.info("EXPERIMENTS.md, figures, and results are consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
