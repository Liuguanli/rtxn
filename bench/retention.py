"""Separate live repair from output registration on the frozen paper schedules."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import tempfile
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from typing import Any

from rtxn.coordinator import CTR, OCC, REACTIVE
from scripts.record import git_state, machine

from . import paper_replay, xfile
from .common import ROOT
from .consistency import Result, save, source_snapshot

VERSION = "retention-v1"
POLICIES = {
    "OCC": (OCC, False),
    "OCC+retain": (OCC, True),
    "CTR": (CTR, False),
    "CTR+retain": (CTR, True),
    "Push": (REACTIVE, False),
    "rtxn": (REACTIVE, True),
}


def signal(data: dict[str, Any]) -> str:
    """Require exact coverage on both channels, including multiplicities."""
    expected = sorted([s, o] for s, o in product(data["sources"], data["outputs"]))
    if not data["flagged"] and not data["direct"] and not data["queued"]:
        return "silent"
    versions = data["versions"]
    pins = [[s, o, versions[s][0]] for s, o in expected]
    notices = [[s, o, *versions[s], True] for s, o in expected]
    if (
        sorted(data["flagged"]) == sorted(data["outputs"])
        and sorted(data["direct"]) == expected
        and sorted(data["queued"]) == notices
        and sorted(p for p in data["pins"] if p[0] in versions) == pins
        and all(old != new for old, new in versions.values())
    ):
        return "signal"
    return "mismatch"


def replay_one(trace: paper_replay.Schedule) -> list[Result]:
    c = trace.contract
    key = f"xf:{trace.seed}:{c.dependency_id}"
    rows = []
    for method, (mode, retain) in POLICIES.items():
        data = xfile._run_xfile_rtxn(c, mode, retain, key, inspect_views=True)
        if data["p_before_c"] != int(trace.during):
            raise ValueError(f"Changed publication order: {trace.key} {method}")
        data.update(sources=c.producer_files, outputs=c.consumer_files, retained=retain)
        at_commit = data["at_commit"]
        version = "v1" if trace.during else "v0"
        if not isinstance(at_commit, dict) or any(
            at_commit[p] != version for p in c.producer_files + c.consumer_files
        ):
            outcome = "stale-at-commit"
        elif trace.during:
            outcome = "fresh"  # Count warnings separately, even for a current output.
        else:
            outcome = signal(data)
        rows.append(paper_replay.observation(trace, method, "gateway", outcome, data))
    check_execution(rows)
    return rows


def check_execution(rows: list[Result]) -> None:
    by_mode: dict[str, dict[bool, dict[str, Any]]] = {}
    for r in rows:
        mode, retained = POLICIES[r.method]
        data = json.loads(r.detail)
        if r.expected != ("fresh" if data["order"].endswith("C") else "signal"):
            raise ValueError(f"Wrong success criterion: {r.case} {r.method}")
        for actor, field in (("P", "sources"), ("C", "outputs")):
            written = {
                call[6:-1]
                for a, call, _ in data["trace"]
                if a == actor and call.startswith("write(")
            }
            if data[field] != sorted(written):
                raise ValueError(f"Wrong {field} population: {r.case} {r.method}")
        actors = "".join(a for a, _ in data["steps"])
        if not actors.startswith(data["order"]) or len(actors) != data["calls"]:
            raise ValueError(f"Different actual execution: {r.case} {r.method}")
        by_mode.setdefault(mode, {})[retained] = data
    for mode, arms in by_mode.items():
        if set(arms) != {True, False} or any(
            arms[True][k] != arms[False][k]
            for k in (
                "steps",
                "trace",
                "sources",
                "outputs",
                "calls_by_kind",
                "at_commit",
                "versions",
            )
        ):
            raise ValueError(f"Different paired execution: {rows[0].case} {mode}")


def check_pairs(rows: list[Result]) -> None:
    with Path(ROOT, "results/section4/paper_replay.csv").open(encoding="utf-8") as stream:
        controls = [r for r in csv.DictReader(stream) if r["method"] in ("OCC", "CTR", "rtxn")]
    reference = {(r["suite"], r["case"], r["method"]): r for r in controls}
    cases = {(s, c) for s, c, _ in reference}
    if len(controls) != 600 or len(cases) != 200 or len(reference) != 600:
        raise ValueError("Missing or duplicate historical controls")
    with Path(ROOT, "results/asyncodebench_dependencies.csv").open(encoding="utf-8") as stream:
        sizes = {
            f"{r['task']}/{r['dependency_id']}": (
                int(r["producer_files"]),
                int(r["consumer_files"]),
            )
            for r in csv.DictReader(stream)
            if r["disjoint"] == "1"
        }
    expected = {(s, c, m) for s, c in cases for m in POLICIES}
    if len(rows) != len(expected) or {(r.suite, r.case, r.method) for r in rows} != expected:
        raise ValueError("Missing, repeated or unmatched policy observation")
    for r in rows:
        original = json.loads(reference[r.suite, r.case, "rtxn"]["detail"])
        actual = json.loads(r.detail)
        if (len(actual["sources"]), len(actual["outputs"])) != sizes[r.case.rsplit("/", 1)[0]]:
            raise ValueError(f"Contract population differs: {r.case} {r.method}")
        if actual["order"] != original["order"]:
            raise ValueError(f"Different planned order: {r.case}")
        diagonal = reference.get((r.suite, r.case, r.method))
        if diagonal and (
            r.observed != diagonal["observed"]
            or any(actual[k] != v for k, v in json.loads(diagonal["detail"]).items())
        ):
            raise ValueError(f"Changed original observation: {r.case} {r.method}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--fetch", action="store_true")
    inputs.add_argument("--asyncodebench", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", type=Path, default=Path(ROOT, "build", "consistency"))
    args = parser.parse_args()
    if args.workers < 1 or os.environ.get("RTXN_STORE"):
        parser.error("Use positive workers and isolated SQLite stores")
    run = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    state, code = git_state(), source_snapshot()
    with tempfile.TemporaryDirectory(prefix="retention-") as tmp:
        dataset = (args.asyncodebench or Path(tmp, "AsynCodeBench")).resolve()
        traces = paper_replay.paper_schedules(dataset, args.fetch)
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            rows = [row for group in pool.map(replay_one, traces) for row in group]
        check_pairs(rows)
        if paper_replay.paper_schedules(dataset, False) != traces:
            raise RuntimeError("Dataset changed during replay")
    if state["commit"] != git_state()["commit"] or code != source_snapshot():
        raise RuntimeError("Code changed during replay")
    manifest = {
        "version": VERSION,
        "git": state,
        "utc": run,
        "machine": machine(),
        "dataset": {
            "url": paper_replay.DATASET,
            "revision": paper_replay.REVISION,
            "metrics": paper_replay.METRICS,
        },
        "workers": args.workers,
        "seeds": xfile.XFILE_SEEDS,
        "policies": POLICIES,
        "code": {path: hashlib.sha256(data).hexdigest() for path, data in code.items()},
    }
    path = args.out / VERSION / run
    print(save(path, rows, manifest, code if state["dirty"] else None))
    print(f"Evidence: {path}")


if __name__ == "__main__":
    main()
