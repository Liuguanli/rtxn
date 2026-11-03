#!/usr/bin/env python3
"""Regenerate the results section of README.md from the committed CSV files.

    python3 scripts/update_readme.py            # rewrite the block between the markers
    python3 scripts/update_readme.py --check    # exit 1 if anything is stale (CI)

The block holds the tables and key numbers of the paper's Section 5 (stress cases,
Benchmarks A to D, and the LLM pilot), all computed from results/, and the result of
re-running the Benchmark C outcome checker on workload_raw.csv. ``--check`` also
compares figures/manifest.json with the CSV and PNG files, so CI detects stale
figures without matplotlib. Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import json
import logging
import os
import re
import sys
from typing import Dict, List, Optional, Sequence, Tuple

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(REPO, "results")
README = os.path.join(REPO, "README.md")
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
# A pilot.csv cell: "mean [min-max]", or "mean" alone when all runs agree.
SPAN = re.compile(r"^(-?\d+(?:\.\d+)?)(?: \[(-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\])?$")
logger = logging.getLogger("update_readme")
Numbers = Dict[str, float]

sys.dont_write_bytecode = True
sys.path.insert(0, REPO)
from bench import scale  # noqa: E402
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
    lines = ["### Overhead of the transaction layer (Benchmarks A and B, paper §5.2, "
             "Fig. 4 a, b)",
             "",
             "![Benchmarks A and B: latency of each operation versus repository size, and "
             "time to find the affected transactions versus active transactions]"
             "(figures/overhead.png)", "",
             f"Benchmark A: one transaction (begin, 50 reads, 2 searches, 2 writes, commit) on "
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
    lines += ["", f"Benchmark B: time to find the transactions affected by a 10-file "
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
    per_txn = 1 + scale.READS + scale.READS // scale.SEARCH_EVERY + scale.WRITES + 2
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
    done = max(get[(b, top)]["txns"] for b in stores)
    per_process = [get[(b, top)]["calls"] / top for b in stores]
    peak = {b: max(agents, key=lambda k: get[(b, k)]["calls_per_s"]) for b in stores}

    header = (["agent processes"] + [name for name, _ in SCALE_COLUMNS]
              + ["K × pilot's pace (calls/s)"])
    lines = ["### Concurrent agent processes (Benchmark D, paper §5.2, Fig. 4 c, d)", "",
             "![Benchmark D: tool calls per second and the share of call time spent waiting "
             "for the store's write lock versus agent processes, on SQLite and PostgreSQL]"
             "(figures/scale.png)", "",
             f"Benchmark D: K agent processes share one gateway, one {scale.FILES:,}-module "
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
        f"median run completes {count(done) if done else 'no'} whole transaction"
        f"{'' if done == 1 else 's'} inside the window: each process issues about "
        f"{min(per_process):.0f} to {max(per_process):.0f} calls there, the length of one "
        f"transaction ({per_txn} calls without `refresh`). Throughput at {top} thus counts "
        f"about one transaction per process, not a steady state.",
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
    lines = ["### Coordination strategies (Benchmark C, paper §5.3, Fig. 5 a\u2013e)", "",
             f"![Benchmark C: correct tasks, wasted calls, and makespan of "
             f"{WORDS.get(len(STRATEGIES), len(STRATEGIES))} "
             f"coordination strategies](figures/workload.png)", "",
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
    lines = ["### Many dependent files (Benchmark C, paper §5.3, Fig. 5 f\u2013j)", "",
             "![Benchmark C with k dependent files per consumer: where each strategy's calls "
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
    lines = ["### Stress cases (`make stress`, paper §5.1, Table 2 bottom)", "",
             "The scripted agents of the running example, with one adverse condition per "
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
    lines = ["### Pilot with LLM agents (paper §5.4, Table 3)", "",
             f"Model `{model}` in {cli} with the fixed profile of paper §4.2: the model is "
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


def block() -> Tuple[str, List[str]]:
    stress, problems = stress_section()
    workload, more = workload_section()
    pilot, most = pilot_section()
    lines = [BEGIN,
             "<!-- generated by scripts/update_readme.py from results/; do not edit -->",
             "",
             f"Measured on {machine()}. Timings depend on the machine; counts (tool calls, "
             f"rounds, aborts, notifications, examined transactions) are deterministic, "
             f"except in Benchmark D's time window and the LLM pilot.",
             ""] + stress + [""] + overhead_section() + [""] + scale_section() + [""] \
        + workload + [""] + dependents_section() + [""] + pilot + [END]
    return "\n".join(lines), problems + more + most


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
                        help="only verify README.md and the figures; exit 1 if stale")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    with open(README, encoding="utf-8") as handle:
        current = handle.read()
    start, end = current.find(BEGIN), current.find(END)
    if start < 0 or end < start:
        logger.error("README.md must contain %s ... %s", BEGIN, END)
        return 2
    text, problems = block()
    updated = current[:start] + text + current[end + len(END):]
    for problem in problems:
        logger.error("VIOLATION %s", problem)
    if not args.check:
        if updated != current:
            with open(README, "w", encoding="utf-8") as handle:
                handle.write(updated)
            logger.info("updated README.md")
        else:
            logger.info("README.md is up to date")
        return 1 if problems else 0
    stale = manifest_problems()
    if updated != current:
        diff = difflib.unified_diff(current.splitlines(), updated.splitlines(), "README.md",
                                    "README.md (regenerated)", lineterm="", n=1)
        logger.error("%s", "\n".join(diff))
        stale.append("README.md results section is stale: run `make figures`")
    for item in stale:
        logger.error("%s", item)
    if stale or problems:
        return 1
    logger.info("README.md, figures, and results are consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
