#!/usr/bin/env python3
"""Regenerate the results section of README.md from the committed CSV files.

    python3 scripts/update_readme.py            # rewrite the block between the markers
    python3 scripts/update_readme.py --check    # exit 1 if anything is stale (CI)

The block holds the tables and key numbers of the paper's Section 5, all computed
from results/, and the result of re-running the Benchmark C outcome checker
on workload_raw.csv. ``--check`` also compares figures/manifest.json with the CSV
and PNG files, so CI detects stale figures without matplotlib. Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import json
import logging
import os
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
logger = logging.getLogger("update_readme")
Numbers = Dict[str, float]

sys.dont_write_bytecode = True
sys.path.insert(0, REPO)
from bench.workload import BASE, STRATEGIES, check  # noqa: E402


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
    return (f"{m['cpu']} ({m['cores']} cores), {m['os']}, Python {m['python']}, "
            f"Git {git}, SQLite {m['sqlite']}")


def overhead_section() -> List[str]:
    size, fanout = numbers("overhead_repo_size.csv"), numbers("overhead_fanout.csv")
    reps_a = len({row["rep"] for row in table("overhead_repo_size_raw.csv")})
    reps_b = len({row["rep"] for row in table("overhead_fanout_raw.csv")})
    lines = ["### Overhead of the transaction layer (Benchmarks A and B, paper Fig. 5)", "",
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


def workload_section() -> Tuple[List[str], List[str]]:
    sweeps = {name: numbers(f"workload_{name}.csv")
              for name in ("conflict", "agents", "timing", "false")}
    raw = [typed(row) for row in table("workload_raw.csv")]
    problems = check(raw)
    seeds = len({row["seed"] for row in raw})
    conflict = sweeps["conflict"]
    default = next(r for r in conflict if r["x"] == BASE.p_true)
    lines = ["### Coordination strategies (Benchmark C, paper Fig. 6)", "",
             f"![Benchmark C: correct tasks, wasted calls, and makespan of "
             f"{WORDS.get(len(STRATEGIES), len(STRATEGIES))} "
             f"coordination strategies](figures/workload.png)", "",
             f"Default configuration: N = {BASE.agents} agents, p_true = {BASE.p_true:g}, "
             f"p_false = {BASE.p_false:g}, timing factor {BASE.timing:g}; mean of {seeds} "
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
    kept = min(100 * (r["occ_calls"] - r["ctr_calls"]) / (r["occ_calls"] - r["reactive_calls"])
               for r in every if r["occ_calls"] > r["reactive_calls"])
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
        f"read. It already obtains at least {kept:.0f}% of rtxn's call savings over MVCC+OCC "
        f"in every configuration; rtxn's early notification saves at most "
        f"{extra_calls:.1f}% of the calls, {count(extra_repair)} repair calls, and "
        f"{count(extra_rounds)} rounds of makespan on top of it.",
        "",
        f"Outcome checker (`bench.workload.check`, re-run on `workload_raw.csv` by this "
        f"script): **{len(raw)} runs, {len(problems)} violation(s)**. It requires that every "
        f"strategy except naive Git produce the serial result and pass all hidden acceptance "
        f"tests, that naive Git fail exactly the consumers with true dependencies, and that "
        f"rtxn and commit-time repair never restart a transaction and judge the relevance "
        f"of every notification correctly."]
    return lines, problems


def block() -> Tuple[str, List[str]]:
    workload, problems = workload_section()
    lines = [BEGIN,
             "<!-- generated by scripts/update_readme.py from results/; do not edit -->",
             "",
             f"Measured on {machine()}. Timings depend on the machine; counts (tool calls, "
             f"rounds, aborts, notifications, examined transactions) are deterministic.",
             ""] + overhead_section() + [""] + workload + [END]
    return "\n".join(lines), problems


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
