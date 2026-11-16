"""Tables from the robustness runs (``bench.robust``).

    python -B -m bench.robust_summary

Reads ``results/robust_<phase>_raw.csv`` and, for seed 1's serial, commit-repair, and OCC
runs, ``results/realbench_pairs.csv`` and ``results/realbench_groups.csv``. Writes

  robust_variants.csv  rtxn and rtxn with one mechanism removed, on the jobs the variant
                       runs (``scope``: every seed-1 job, or the jobs with a semantic pair)
  robust_crash.csv     crashes and restarts: the notifications a crashed publication owed,
                       how many recovery sent, how many came later (and how late), and how
                       many never came; STORM's phantom rejections and stale writes
  robust_death.csv     one agent dies mid-task: the share of runs whose final tree keeps
                       some of its partial edits, survivors' outcomes, and time
  robust_order.csv     order-check outcomes per phase, method, fault, and kind of run
  robust_k.csv         ``realbench_k.csv``'s columns for k = 10 and 12 (three seeds)
  realbench_k_all.csv  ``realbench_k.csv`` followed by ``robust_k.csv``

Metrics are those of ``bench.realbench_summary`` (makespan relative to serial execution
of the same features and seed); ``lost_runs`` and ``order_*`` are % of runs.
"""
from __future__ import annotations

import argparse
import math
import os
import statistics
import sys
from collections import defaultdict
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .common import RESULTS, write_csv
from .realbench_summary import LABELS, METRICS, ORDER, by_method, key, metrics, read, \
    serial_rounds

PHASES = ("normal", "ablation", "crash", "death", "large")
ORDERS = ("none", "G0", "G1", "G2", "unmapped")
Row = Mapping[str, str]

VARIANT_FIELDS = ("variant", "label", "scope", "runs", "broken_runs", "broken_features",
                  "lost", "lost_runs", "dirty_tests", "makespan", "makespan_ci", "extra",
                  "coord", "repair", "wasted", "idle", "notifications", "aborts",
                  "rejections", *(f"order_{o}" for o in ORDERS))
CRASH_FIELDS = ("method", "fault", "label", "runs", "crashed_runs", "crashes", "owed",
                "signaled", "late", "missed", "missed_runs", "delay", "stale_writes",
                "phantom", "broken_runs", "lost", "makespan", "makespan_normal")
DEATH_FIELDS = ("method", "label", "runs", "died", "residue_runs", "residue", "broken_runs",
                "lost", "makespan", "idle", "stuck")
ORDER_FIELDS = ("phase", "method", "fault", "kind", "runs", *ORDERS)
K_FIELDS = ("i", "method", "label", "k", *METRICS)


def load(phase: str) -> List[Dict[str, str]]:
    path = os.path.join(RESULTS, f"robust_{phase}_raw.csv")
    return read(path) if os.path.exists(path) else []


def pick(rows: Sequence[Row], method: str, fault: Optional[str] = None) -> List[Row]:
    return [r for r in rows if r["method"] == method
            and (fault is None or r.get("fault", "none") == fault)]


def order_shares(rows: Sequence[Row]) -> Dict[str, float]:
    """% of runs with each order outcome (NaN when no run has one)."""
    found = [r["order"] for r in rows if r.get("order")]
    return {f"order_{o}": 100 * found.count(o) / len(found) if found else math.nan
            for o in ORDERS}


def variant(name: str, label: str, scope: str, rows: Sequence[Row],
            serial: Mapping) -> Dict[str, object]:
    m = metrics(rows, serial)
    return {"variant": name, "label": label, "scope": scope,
            **{f: m[f] for f in VARIANT_FIELDS if f in m},
            "lost_runs": 100 * sum(int(r["lost"]) > 0 for r in rows) / len(rows),
            **order_shares(rows)}


def variants(normal: Sequence[Row], ablation: Sequence[Row], base: Sequence[Row],
             serial: Mapping) -> List[Dict[str, object]]:
    """rtxn, commit repair (no early notification), OCC (no repair), and the ablated
    runs; the gate's ablation only on the jobs that have a semantic pair."""
    out = [variant("rtxn", "rtxn", "all", pick(normal, "reactive", "none"), serial)]
    for method, label in (("ctr", "no early notification (commit repair)"),
                          ("occ", "no repair (OCC aborts)")):
        rows = pick(base, method)
        if rows:
            out.append(variant(method, label, "all", rows, serial))
    notrack = pick(ablation, "reactive", "notrack")
    if notrack:
        out.append(variant("notrack", "no dependency tracking", "all", notrack, serial))
    nogate = pick(ablation, "reactive", "nogate")
    if nogate:
        jobs = {key(r) for r in nogate}
        same = [r for r in pick(normal, "reactive", "none") if key(r) in jobs]
        out.append(variant("rtxn", "rtxn", "semantic", same, serial))
        out.append(variant("nogate", "no commit gate", "semantic", nogate, serial))
    return out


def crash_rows(crash: Sequence[Row], normal: Sequence[Row],
               serial: Mapping) -> List[Dict[str, object]]:
    out = []
    for method, fault, label in (("reactive", "crash", "rtxn, intent record"),
                                 ("reactive", "crash-nointent", "rtxn, no intent record"),
                                 ("storm", "restart", "STORM, caches cleared"),
                                 ("storm", "restart-cache", "STORM, caches kept")):
        rows = pick(crash, method, fault)
        if not rows:
            continue
        num = {f: sum(int(r[f]) for r in rows)
               for f in ("crashes", "owed", "signaled", "late", "stale_writes", "phantom")}
        missed = [int(r["owed"]) - int(r["signaled"]) - int(r["late"]) for r in rows]
        late = [(int(r["late"]), float(r["delay"])) for r in rows if int(r["late"])]
        crashed = [r for r in rows if int(r["crashes"])]
        m = metrics(rows, serial)
        jobs = {key(r) for r in rows}
        before = [r for r in pick(normal, method, "none") if key(r) in jobs]
        out.append({"method": method, "fault": fault, "label": label, "runs": len(rows),
                    "crashed_runs": 100 * len(crashed) / len(rows), **num,
                    "missed": sum(missed),
                    "missed_runs": 100 * sum(x > 0 for x in missed) / len(rows),
                    "delay": (sum(n * d for n, d in late) / sum(n for n, _ in late)
                              if late else math.nan),
                    "broken_runs": m["broken_runs"], "lost": m["lost"],
                    "makespan": m["makespan"],
                    "makespan_normal": metrics(before, serial)["makespan"] if before
                    else math.nan})
    return out


def death_rows(death: Sequence[Row], serial: Mapping) -> List[Dict[str, object]]:
    out = []
    for method in (m for m in ORDER if pick(death, m)):
        rows = pick(death, method)
        died = [r for r in rows if r["death_round"]]
        left = [float(r["residue"]) for r in died if not math.isnan(float(r["residue"]))]
        m = metrics(rows, serial)
        out.append({"method": method, "label": LABELS[method], "runs": len(rows),
                    "died": len(died),
                    "residue_runs": 100 * sum(x > 0 for x in left) / len(left) if left
                    else math.nan,
                    "residue": 100 * statistics.fmean(left) if left else math.nan,
                    "broken_runs": m["broken_runs"], "lost": m["lost"],
                    "makespan": m["makespan"], "idle": m["idle"],
                    "stuck": sum(bool(r["stuck"]) for r in rows)})
    return out


def stuck_rows(phases: Mapping[str, Sequence[Row]]) -> List[str]:
    """Runs that could not finish (``stuck`` holds the reason), per phase/method/fault."""
    count: Dict[Tuple[str, str, str], List[str]] = defaultdict(list)
    for phase, rows in phases.items():
        for r in rows:
            if r["stuck"]:
                count[(phase, r["method"], r["fault"])].append(r["stuck"])
    return [f"{p}/{m}/{f}: {len(why)} ({sorted(set(why))[:3]})"
            for (p, m, f), why in sorted(count.items())]


def order_rows(phases: Mapping[str, Sequence[Row]]) -> List[Dict[str, object]]:
    out = []
    for phase, rows in phases.items():
        cells: Dict[Tuple[str, str], List[Row]] = defaultdict(list)
        for r in rows:
            if r.get("order"):
                cells[(r["method"], r["fault"])].append(r)
        for (method, fault), group in sorted(cells.items(),
                                             key=lambda c: (ORDER.index(c[0][0]), c[0][1])):
            kinds = sorted({r["kind"] for r in group})
            for kind in ("all", *kinds):
                part = [r for r in group if kind == "all" or r["kind"] == kind]
                found = [r["order"] for r in part]
                out.append({"phase": phase, "method": method, "fault": fault, "kind": kind,
                            "runs": len(part),
                            **{o: 100 * found.count(o) / len(found) for o in ORDERS}})
    return out


def k_rows(large: Sequence[Row]) -> List[Dict[str, object]]:
    serial = serial_rounds(large)
    out: List[Dict[str, object]] = []
    for k in sorted({int(r["k"]) for r in large}):
        out.extend(by_method([r for r in large if int(r["k"]) == k], serial, {"k": k}))
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pairs", default=os.path.join(RESULTS, "realbench_pairs.csv"))
    parser.add_argument("--groups", default=os.path.join(RESULTS, "realbench_groups.csv"))
    args = parser.parse_args(argv)

    phases = {p: load(p) for p in PHASES}
    if not any(phases.values()):
        print("robust_summary: no results/robust_<phase>_raw.csv; run bench.robust first",
              file=sys.stderr)
        return 1
    base = [r for path in (args.pairs, args.groups) if os.path.exists(path)
            for r in read(path) if r["seed"] == "1"]
    serial = serial_rounds(base)

    tables = []
    if phases["normal"]:
        rows = variants(phases["normal"], phases["ablation"], base, serial)
        write_csv("robust_variants.csv", rows, VARIANT_FIELDS)
        tables.append(("variants", rows, VARIANT_FIELDS))
    if phases["crash"]:
        rows = crash_rows(phases["crash"], phases["normal"], serial)
        write_csv("robust_crash.csv", rows, CRASH_FIELDS)
        tables.append(("crash", rows, CRASH_FIELDS))
    if phases["death"]:
        rows = death_rows(phases["death"], serial)
        write_csv("robust_death.csv", rows, DEATH_FIELDS)
        tables.append(("death", rows, DEATH_FIELDS))
    rows = order_rows({p: r for p, r in phases.items() if r})
    write_csv("robust_order.csv", rows, ORDER_FIELDS)
    tables.append(("order", [r for r in rows if r["kind"] == "all"], ORDER_FIELDS))
    if phases["large"]:
        rows = k_rows(phases["large"])
        write_csv("robust_k.csv", rows, K_FIELDS)
        tables.append(("k", rows, ("method", "k", "runs", "makespan", "extra", "idle",
                                   "broken_runs", "lost", "dirty_tests", "rejections")))
        k_path = os.path.join(RESULTS, "realbench_k.csv")
        if os.path.exists(k_path):
            write_csv("realbench_k_all.csv", [*read(k_path), *rows], K_FIELDS)

    for name, rows, fields in tables:
        print(f"== {name}")
        for row in rows:
            print("  " + " ".join(f"{f}={row[f]:.3g}" if isinstance(row[f], float)
                                  else f"{f}={row[f]}" for f in fields))
    print("== stuck runs")
    for line in stuck_rows(phases) or ["  none"]:
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
