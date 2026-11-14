"""Static pass over AsynCodeBench's annotated dependencies: do they couple disjoint files?

    python3 -B -m bench.asyncodebench_static [--metrics DIR]

AsynCodeBench's pilot manifests (``manifests/pilot/v0.3/metrics/*_async_metrics.json``)
annotate, for each task, the dependency points between two agents' subproblems: the
files the producer edits, the files the consumer edits, and the contract between them.
A point whose producer and consumer files are disjoint is the case of Figure 1: Git
merges the two edits without a conflict, and only the consumer's recorded read of the
producer's file tells it that its assumption changed.

Writes ``results/asyncodebench_dependencies.csv`` (one row per point) and
``results/asyncodebench_summary.csv``. The manifests are those of the AsynCodeBench
checkout that ``eval/setup.sh`` pins (``EVAL_ROOT``, default ``~/Projects/metamirror-eval``).
No container or model is run.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from typing import Dict, List, Optional, Sequence

from .common import write_csv

DEFAULT_METRICS = os.path.join(os.environ.get("EVAL_ROOT", os.path.expanduser("~/Projects/metamirror-eval")),
                               "AsynCodeBench", "manifests", "pilot", "v0.3", "metrics")

Row = Dict[str, object]


def classify(metrics_dir: str) -> List[Row]:
    """One row per annotated dependency point, in task order."""
    rows: List[Row] = []
    for path in sorted(glob.glob(os.path.join(metrics_dir, "*_async_metrics.json"))):
        with open(path, encoding="utf-8") as handle:
            manifest = json.load(handle)
        for point in manifest["dependency_points"]:
            producer, consumer = set(point["producer_files"]), set(point["consumer_files"])
            shared = sorted(producer & consumer)
            rows.append(dict(task=manifest["task_id"], dependency_id=point["dependency_id"],
                             dependency_type=point["dependency_type"], producer_files=len(producer),
                             consumer_files=len(consumer), shared_files=len(shared),
                             disjoint=int(not shared), shared=";".join(shared)))
    return rows


def summarize(rows: Sequence[Row]) -> List[Row]:
    n = len(rows)
    disjoint = sum(int(r["disjoint"]) for r in rows)  # type: ignore[call-overload]

    def share(value: int) -> object:
        return 100.0 * value / n if n else ""

    return [{"measure": "tasks", "value": len({r["task"] for r in rows}), "share": ""},
            {"measure": "dependencies", "value": n, "share": ""},
            {"measure": "dependencies_disjoint_files", "value": disjoint, "share": share(disjoint)},
            {"measure": "dependencies_sharing_a_file", "value": n - disjoint, "share": share(n - disjoint)}]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Static pass over AsynCodeBench dependency annotations")
    parser.add_argument("--metrics", default=DEFAULT_METRICS, help="AsynCodeBench pilot metrics directory")
    args = parser.parse_args(argv)
    rows = classify(args.metrics)
    if not rows:
        print(f"no dependency annotations under {args.metrics}; run eval/setup.sh asyncodebench",
              file=sys.stderr)
        return 2
    summary = summarize(rows)
    write_csv("asyncodebench_dependencies.csv", rows, list(rows[0]))
    write_csv("asyncodebench_summary.csv", summary, ["measure", "value", "share"])
    for s in summary:
        share = f" ({s['share']:.1f}%)" if s["share"] != "" else ""
        print(f"{s['measure']:>30}: {s['value']}{share}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
