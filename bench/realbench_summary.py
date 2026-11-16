"""Tables and plot data from the CooperBench replay (``bench.realbench``).

    python -B -m bench.realbench_summary [--pairs CSV] [--groups CSV] [--no-bench]

Reads ``results/realbench_pairs.csv`` and ``results/realbench_groups.csv`` and writes

  realbench_methods.csv         one row per method and kind of run (all metrics below)
  realbench_m_<kind>.csv        the same rows for one kind, in plot order (textual,
                                semantic, clean pairs; ``all`` = every pair)
  realbench_k.csv               one row per method and number of concurrent features k
                                (k = 2 is every pair; k >= 3 are the seeded groups)
  realbench_cdf.csv             share of textual-conflict runs in which some agent had
                                learned of the conflict after x% of its planned calls
  realbench_repo.csv            per repository (textual-conflict pairs), each method's
                                makespan and extra calls, sorted by rtxn's makespan
  realbench_bench.csv           the benchmark: tasks, features, pairs, edit plans

Call metrics are totals over runs, as a percentage of the planned calls; makespan is the
mean over runs of the run's rounds divided by serial execution's rounds on the same
features and seed (the ``_ci`` columns are 95% normal half-widths).
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import statistics
import sys
from collections import defaultdict
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .common import RESULTS, write_csv

ORDER = ("naive", "mq", "claim", "storm", "occ", "ctr", "reactive", "serial")
LABELS = {"naive": "Git worktrees", "mq": "Merge queue", "claim": "Claim Plane",
          "storm": "STORM", "occ": "OCC", "ctr": "Commit repair", "reactive": "rtxn",
          "serial": "Serial"}
REPOS = {"dottxt_ai_outlines": "Outlines", "dspy": "DSPy", "go_chi": "chi",
         "huggingface_datasets": "Datasets", "llama_index": "LlamaIndex",
         "openai_tiktoken": "tiktoken", "pallets_click": "Click", "pallets_jinja": "Jinja",
         "pillow": "Pillow", "react_hook_form": "react-hook-form",
         "samuelcolvin_dirty_equals": "dirty-equals", "typst": "Typst"}
PHASES = ("work", "commit", "after", "serialized", "none", "broken")
KINDS = ("textual", "semantic", "clean", "all")
METRICS = ("runs", "plan", *PHASES, "coord", "repair", "wasted", "extra", "idle",
           "makespan", "makespan_ci", "speedup", "broken_runs", "broken_features", "lost",
           "dirty_tests", "rejections", "notifications", "aborts", "progress")
CDF_STEP = 2


def read(path: str) -> List[Dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def key(row: Mapping[str, str]) -> Tuple[str, str, str, str]:
    return row["repo"], row["task"], row["members"], row["seed"]


def serial_rounds(rows: Iterable[Mapping[str, str]]) -> Dict[Tuple[str, str, str, str], int]:
    return {key(r): int(r["makespan"]) for r in rows if r["method"] == "serial"}


def ci(values: Sequence[float]) -> float:
    return 1.96 * statistics.stdev(values) / math.sqrt(len(values)) if len(values) > 1 else 0.0


def metrics(rows: Sequence[Mapping[str, str]], serial: Mapping) -> Dict[str, object]:
    """Aggregate one method's runs (see the module docstring)."""
    n = len(rows)
    plan = sum(int(r["plan"]) for r in rows)
    total = {f: sum(int(r[f]) for r in rows)
             for f in ("coord", "repair", "wasted", "idle", "broken", "lost", "dirty_tests",
                       "rejections", "notifications", "aborts")}
    ratio = [int(r["makespan"]) / serial[key(r)] for r in rows]
    found = [float(r["progress"]) for r in rows if r["detect"] in ("work", "commit")]
    out: Dict[str, object] = {"runs": n, "plan": plan / n}
    for phase in PHASES:
        out[phase] = 100 * sum(r["detect"] == phase for r in rows) / n
    for f in ("coord", "repair", "wasted", "idle"):
        out[f] = 100 * total[f] / plan
    out["extra"] = out["coord"] + out["repair"] + out["wasted"]
    out["makespan"] = statistics.fmean(ratio)
    out["makespan_ci"] = ci(ratio)
    out["speedup"] = statistics.fmean(1 / x for x in ratio)
    out["broken_runs"] = 100 * sum(int(r["broken"]) > 0 for r in rows) / n
    out["broken_features"] = total["broken"]
    out["lost"] = total["lost"]
    for f in ("dirty_tests", "rejections", "notifications", "aborts"):
        out[f] = total[f] / n
    out["progress"] = 100 * statistics.fmean(found) if found else math.nan
    return out


def by_method(rows: Sequence[Mapping[str, str]], serial: Mapping,
              extra: Mapping[str, object]) -> List[Dict[str, object]]:
    groups: Dict[str, List[Mapping[str, str]]] = defaultdict(list)
    for r in rows:
        groups[r["method"]].append(r)
    out = []
    for i, method in enumerate(m for m in ORDER if m in groups):
        out.append({"i": i, "method": method, "label": LABELS[method], **extra,
                    **metrics(groups[method], serial)})
    return out


def cdf(rows: Sequence[Mapping[str, str]]) -> List[Dict[str, object]]:
    """Per method, % of runs whose conflict some agent learned of by x% of its plan;
    a conflict found after the agent finished counts at x = 100."""
    groups: Dict[str, List[float]] = defaultdict(list)
    runs: Dict[str, int] = defaultdict(int)
    for r in rows:
        runs[r["method"]] += 1
        if r["detect"] in ("work", "commit", "after"):
            groups[r["method"]].append(100 * float(r["progress"]))
    methods = [m for m in ORDER if m in runs]
    out = []
    for x in range(0, 101, CDF_STEP):
        row: Dict[str, object] = {"x": x}
        for m in methods:
            row[m] = 100 * sum(p <= x + 1e-9 for p in groups[m]) / runs[m]
        out.append(row)
    return out


def repo_rows(rows: Sequence[Mapping[str, str]], serial: Mapping) -> List[Dict[str, object]]:
    """One row per repository: each method's makespan and extra calls (wide, for a dot plot),
    sorted by rtxn's makespan."""
    groups: Dict[str, Dict[str, List[Mapping[str, str]]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        groups[r["repo"].replace("_task", "")][r["method"]].append(r)
    out = []
    for repo, methods in groups.items():
        row: Dict[str, object] = {"repo": repo, "label": REPOS.get(repo, repo), "pairs": len(
            {(r["task"], r["members"]) for r in next(iter(methods.values()))})}
        for m in ORDER:
            if m in methods:
                result = metrics(methods[m], serial)
                row[f"{m}_makespan"], row[f"{m}_extra"] = result["makespan"], result["extra"]
        out.append(row)
    out.sort(key=lambda row: row.get("reactive_makespan", 0))
    for i, row in enumerate(out):
        row["i"] = i
    return out


def bench_rows() -> List[Dict[str, object]]:
    """CooperBench as the replay sees it: per repository, and in total."""
    from .realbench_data import pairs, task
    per: Dict[str, Dict[str, object]] = defaultdict(lambda: defaultdict(int))
    feats: Dict[str, List[Tuple[int, int, int]]] = defaultdict(list)
    seen = set()
    for repo, number, f1, f2 in pairs():
        t = task(repo, number)
        pair = (min(f1, f2), max(f1, f2))
        kind = "textual" if pair in t.textual else "semantic" if pair in t.semantic else "clean"
        for group in (repo, "total"):
            per[group]["pairs"] += 1
            per[group][kind] += 1
            if (repo, number) not in seen:
                per[group]["tasks"] += 1
        if (repo, number) not in seen:
            seen.add((repo, number))
            for f in t.features.values():
                stats = (len(f.files), len(f.steps), 3 + len(f.reads) + len(f.steps))
                feats[repo].append(stats)
                feats["total"].append(stats)
    out = []
    for group in sorted(per, key=lambda g: (g == "total", g)):
        files, hunks, plan = zip(*feats[group])
        row = {"repo": group.replace("_task", ""), "features": len(feats[group]),
               "files": statistics.fmean(files), "hunks": statistics.fmean(hunks),
               "plan": statistics.fmean(plan), "plan_max": max(plan)}
        row.update({f: per[group][f] for f in ("tasks", "pairs", "textual", "clean", "semantic")})
        row["clean"] += row["semantic"]   # pairs that merge cleanly, including semantic ones
        out.append(row)
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pairs", default=os.path.join(RESULTS, "realbench_pairs.csv"))
    parser.add_argument("--groups", default=os.path.join(RESULTS, "realbench_groups.csv"))
    parser.add_argument("--no-bench", action="store_true", help="skip realbench_bench.csv")
    args = parser.parse_args(argv)

    pair_rows = read(args.pairs)
    serial = serial_rounds(pair_rows)
    fields = ("i", "method", "label", "kind", *METRICS)
    table: List[Dict[str, object]] = []
    for kind in KINDS:
        rows = [r for r in pair_rows if kind == "all" or r["kind"] == kind]
        out = by_method(rows, serial, {"kind": kind})
        write_csv(f"realbench_m_{kind}.csv", out, fields)
        table.extend(out)

    k_rows = by_method(pair_rows, serial, {"k": 2})
    if os.path.exists(args.groups):
        group_rows = read(args.groups)
        serial_g = serial_rounds(group_rows)
        for k in sorted({int(r["k"]) for r in group_rows}):
            rows = [r for r in group_rows if int(r["k"]) == k]
            k_rows.extend(by_method(rows, serial_g, {"k": k}))
            table.extend(by_method(rows, serial_g, {"kind": f"group{k}"}))
    write_csv("realbench_methods.csv", table, fields)
    write_csv("realbench_k.csv", k_rows, ("i", "method", "label", "k", *METRICS))
    textual = [r for r in pair_rows if r["kind"] == "textual"]
    methods = [m for m in ORDER if any(r["method"] == m for r in pair_rows)]
    write_csv("realbench_cdf.csv", cdf(textual), ("x", *methods))
    write_csv("realbench_repo.csv", repo_rows(textual, serial),
              ("i", "repo", "label", "pairs", *[f"{m}_makespan" for m in methods],
               *[f"{m}_extra" for m in methods]))
    if not args.no_bench:
        write_csv("realbench_bench.csv", bench_rows(),
                  ("repo", "tasks", "features", "pairs", "textual", "clean", "semantic",
                   "files", "hunks", "plan", "plan_max"))

    show = ("runs", "work", "commit", "after", "serialized", "none", "broken", "extra",
            "coord", "repair", "wasted", "idle", "makespan", "broken_runs", "lost", "progress")
    for row in table:
        print(f"{row['kind']:9} {row['label']:14} " + " ".join(
            f"{k}={row[k]:.3g}" if isinstance(row[k], float) else f"{k}={row[k]}" for k in show))
    return 0


if __name__ == "__main__":
    sys.exit(main())
