#!/usr/bin/env python3
"""Compare re-generated benchmark results with the committed ones.

    python3 scripts/compare_results.py EXPECTED_DIR ACTUAL_DIR [--out REPORT.md]

Counts (tool calls, rounds, aborts, notifications, candidates, Git tree ids, ...)
are deterministic and must match exactly. Timings (``*_ms``, ``*_s``, ``ms``,
``seconds``) depend on the machine and its load, so they are reported as ratios
actual/expected but never fail the comparison; so are all columns of the timed
benchmarks (``scale*.csv``, ``storm_scale.csv``, ``rtxn_scale.csv``) and of the store
ablation (``store_ablation*.csv``), whose counts depend on speed or on when a crash
trial kills a process. Rows are
matched by a key (``KEYS``, else the first column), which must be unique.
Exits with 1 if a count differs, a row is missing, or a key repeats.
Standard library only.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import re
import statistics
import sys
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("compare")

KEYS: Dict[str, Tuple[str, ...]] = {
    "workload_raw.csv": ("strategy", "agents", "p_true", "p_false", "timing", "deps", "seed"),
    "workload_grid.csv": ("x", "y"),
    "workload_breakdown.csv": ("deps", "strategy"),
    "scale_raw.csv": ("backend", "agents", "rep"),
    "scale.csv": ("backend", "agents"),
    "overhead_repo_size_raw.csv": ("files", "rep"),
    "overhead_fanout_raw.csv": ("txns", "strategy", "rep"),
    "stress.csv": ("case", "variant"),
    "interleavings.csv": ("case", "method", "order"),
    "consistency_v1.csv": ("suite", "case", "method"),
    "lifecycle_v1.csv": ("suite", "case", "method"),
    "paper_replay.csv": ("suite", "case", "method"),
    "retention.csv": ("suite", "case", "method"),
    "pilot.csv": ("pair", "strategy"),
    "cooper.csv": ("model", "cell"),
    "cooper_runs.csv": ("model", "run"),
    "fig1.csv": ("model", "cell"),
    "fig1_runs.csv": ("model", "run"),
    "notes.csv": ("model", "cell"),
    "notes_runs.csv": ("model", "run"),
    "cooperbench_pairs.csv": ("repo", "task", "f1", "f2"),
    "cooperbench_gold_pairs.csv": ("repo", "task", "f1", "f2"),
    "cooperbench_gold_features.csv": ("repo", "task", "feature"),
    "asyncodebench_dependencies.csv": ("task", "dependency_id"),
    "xfile_asyncodebench.csv": ("method",),
    "coagent_cooperbench.csv": ("method",),
    "realbench_pairs.csv": ("repo", "task", "members", "method", "seed"),
    "realbench_groups.csv": ("repo", "task", "members", "method", "seed"),
    "realbench_methods.csv": ("kind", "method"),
    "realbench_k.csv": ("method", "k"),
    "realbench_k_all.csv": ("method", "k"),
    **{
        f"robust_{phase}_raw.csv": ("repo", "task", "members", "method", "seed", "fault")
        for phase in ("normal", "ablation", "crash", "death", "large")
    },
    "robust_variants.csv": ("variant", "scope"),
    "robust_crash.csv": ("method", "fault"),
    "robust_order.csv": ("phase", "method", "fault", "kind"),
    "robust_k.csv": ("method", "k"),
    "storm_scale.csv": ("row", "workload", "agents", "seed"),
    "rtxn_scale.csv": ("row", "validator", "agents", "seed"),
    "store_ablation.csv": ("backend", "agents", "history"),
    "store_ablation_crash_trials.csv": ("backend", "trial"),
    "scan_compare_steps.csv": ("method_id", "step"),
    "scan_compare_summary.csv": ("method_id",),
    "projection_cooperbench.csv": ("same_file_py_pairs",),
    "projection_live_runs.csv": ("run",),
    "projection_summary.csv": ("pair", "mode"),
    "unbarriered_runs.csv": ("model", "run"),
    "unbarriered_summary.csv": ("cell",),
    "equal_gate_runs.csv": ("model", "run"),
    "equal_gate_summary.csv": ("cell",),
    "formal_verification.csv": ("config",),
}
INFORMATIONAL = {"machine.csv"}
# Every non-key column of these files is a measurement: runs of fixed length whose counts
# depend on speed, and crash trials whose outcomes depend on when a process is killed.
MEASURED = {
    "scale_raw.csv",
    "scale.csv",
    "storm_scale.csv",
    "rtxn_scale.csv",
    "store_ablation.csv",
    "store_ablation_crash.csv",
    "store_ablation_crash_trials.csv",
}
TIMING = re.compile(
    r"(^ms$|_ms$|_s$|^seconds$|_ms_median$|_s_median$"
    r"|_credits$|_credits_median$|_tokens$|_tokens_median$|_premium_req$|^search_depth$)"
)
Row = Dict[str, str]


def load(path: str) -> Tuple[List[str], List[Row]]:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return list(reader.fieldnames or []), list(reader)


def _ratio(expected: str, actual: str) -> Optional[float]:
    try:
        base = float(expected)
        return float(actual) / base if base > 0 else None
    except ValueError:
        return None


def _span(ratios: Sequence[float]) -> str:
    if not ratios:
        return "–"
    return f"{statistics.median(ratios):.2f} ({min(ratios):.2f}–{max(ratios):.2f})"


def compare_file(
    name: str, expected_dir: str, actual_dir: str, problems: List[str]
) -> Tuple[str, List[str]]:
    """One summary-table row for ``name`` plus per-column timing rows."""
    fields, expected = load(os.path.join(expected_dir, name))
    actual_path = os.path.join(actual_dir, name)
    if not os.path.exists(actual_path):
        problems.append(f"{name}: missing in {actual_dir}")
        return f"| {name} | 0/{len(expected)} | – | missing | – |", []
    actual_fields, actual = load(actual_path)
    if actual_fields != fields:
        problems.append(f"{name}: columns differ")
    keys = KEYS.get(name, tuple(fields[:1]))
    repeated = [
        label
        for label, rows in (("expected", expected), ("actual", actual))
        if len({tuple(r.get(k) for k in keys) for r in rows}) < len(rows)
    ]
    if repeated:
        problems.append(f"{name}: key {keys} repeats in the {' and '.join(repeated)} rows")
        return f"| {name} | – | – | key repeats | – |", []
    timing = [f for f in fields if f not in keys and (name in MEASURED or TIMING.search(f))]
    exact = [f for f in fields if f not in timing and f not in keys]
    by_key = {tuple(r.get(k) for k in keys): r for r in actual}
    matched, cells, mismatches = 0, 0, 0
    ratios: Dict[str, List[float]] = {f: [] for f in timing}
    for row in expected:
        key = tuple(row[k] for k in keys)
        other = by_key.pop(key, None)
        if other is None:
            problems.append(f"{name}: row {key} missing")
            continue
        matched += 1
        for field in exact:
            cells += 1
            if row[field] != other.get(field):
                mismatches += 1
                problems.append(
                    f"{name} {key}: {field} expected {row[field]}, got {other.get(field)}"
                )
        for field in timing:
            ratio = _ratio(row[field], other.get(field) or "")
            if ratio is not None:
                ratios[field].append(ratio)
    for key in by_key:
        problems.append(f"{name}: unexpected row {key}")
    every = [r for values in ratios.values() for r in values]
    line = f"| {name} | {matched}/{len(expected)} | {cells} | {mismatches} | {_span(every)} |"
    details = (
        []
        if name.endswith("_raw.csv")
        else [f"| {name} | {field} | {_span(values)} |" for field, values in ratios.items()]
    )
    return line, details


def machine_line(directory: str) -> str:
    path = os.path.join(directory, "machine.csv")
    if not os.path.exists(path):
        return "machine unknown"
    rows = load(path)[1]
    return "; ".join(f"{k}: {v}" for k, v in rows[0].items()) if rows else "machine unknown"


def report(expected_dir: str, actual_dir: str) -> Tuple[List[str], List[str]]:
    names = sorted(
        n
        for n in os.listdir(expected_dir)
        if n.endswith(".csv") and not n.endswith("_quick.csv") and n not in INFORMATIONAL
    )
    problems: List[str] = []
    lines = [
        "# Reproduction report",
        "",
        f"* expected: `{expected_dir}` ({machine_line(expected_dir)})",
        f"* actual: `{actual_dir}` ({machine_line(actual_dir)})",
        "",
        (
            "Counts must match exactly; timings are reported as actual/expected "
            "(median, min–max) and do not fail the check."
        ),
        "",
        "| file | rows matched | exact cells | mismatches | timing ratio |",
        "|---|---:|---:|---:|---|",
    ]
    details: List[str] = []
    for name in names:
        line, more = compare_file(name, expected_dir, actual_dir, problems)
        lines.append(line)
        details.extend(more)
    if details:
        lines += ["", "| summary file | timing column | ratio |", "|---|---|---|"] + details
    verdict = "PASS: every count matches." if not problems else f"FAIL: {len(problems)} problem(s)."
    lines += ["", f"**{verdict}**"]
    if problems:
        lines += [""] + [f"* {p}" for p in problems[:50]]
    return lines, problems


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("expected", help="directory with the committed CSV files")
    parser.add_argument("actual", help="directory with the re-generated CSV files")
    parser.add_argument("--out", help="also write the Markdown report to this file")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    lines, problems = report(args.expected, args.actual)
    text = "\n".join(lines) + "\n"
    logger.info("%s", text.rstrip())
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
