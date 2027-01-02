"""Pack or verify the adapted AsynCodeBench results without invoking agents."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from statistics import median, quantiles

from bench import asyn_live as study
from bench import paired_live as live
from bench import paired_summary as audit
from pilot.run import redact
from scripts.audit_section4 import require


def check_output(row: dict, spec: dict) -> None:
    require(row["source"] == spec["source"], "wrong task revision")
    report = row["tests"]
    counts = report["counts"]
    if report["passed"]:
        require(
            report["exit"] == 0
            and counts.get("passed", 0) + counts.get("skipped", 0) == spec["tests"]
            and counts.get("skipped", 0) <= spec["skipped"]
            and not counts.get("failed")
            and not counts.get("error")
            and set(report["probes"]) == set(spec["probes"])
            and all(report["probes"].values()),
            "unsubstantiated passing suite",
        )
    else:
        require(
            report.get("timeout")
            or report.get("exit") in (1, 2)
            or (report.get("exit") == 4 and report.get("collection_error")),
            "unsubstantiated failing suite",
        )
    published = set(row["published"])
    expected = {
        a
        for a, events in row["hooks"].items()
        if events
        and events[-1].get("outcome", "").partition(" ")[0] in ("MERGED", "PUBLISHED")
    }
    require(published == expected, "publication mismatch")
    violations = {
        a: sorted(set(paths) - set(spec["paths"][a]))
        for a, paths in row["published"].items()
    }
    require(violations == row["out_of_scope"], "incorrect worker ownership")
    success = (
        report["passed"]
        and len(published) == 2
        and not any(violations.values())
        and not row.get("cutoff")
    )
    require(
        row["outcome"] == ("output" if success else "failure"),
        "incorrect final verdict",
    )


def check(rows: list[dict], tasks: dict) -> None:
    trials = [
        live.Trial(*(r[k] for k in ("suite", "method", "model", "rep"))) for r in rows
    ]
    require(Counter(trials) == Counter(study.plan()), "invalid live task population")
    require(len({r["cli"] for r in rows}) == 1, "mixed CLI versions")
    require(set(tasks) == set(study.TASKS), "incomplete task catalog")
    for trial, row in zip(trials, rows):
        require(set(row["sessions"]) == {"A", "B"}, "incorrect worker count")
        for session in row["sessions"].values():
            require(
                session["model"] == trial.model
                and session["credit_status"] == "complete"
                and session["totalNanoAiu"] > 0
                and session["usage"]["inputTokens"] > 0
                and session["requests"] > 0,
                "invalid model receipt",
            )
        if row.get("cutoff") == "timeout":
            require(row["wall_s"] >= trial.timeout, "early timeout")
        elif row.get("cutoff") == "credits":
            require(
                any(
                    s["totalNanoAiu"] >= live.SESSION_CREDITS * study.NANO
                    for s in row["sessions"].values()
                ),
                "unsubstantiated credit cutoff",
            )
        else:
            require(not row.get("cutoff"), "unknown cutoff")
            live.require_trace(trial, row)
        audit.check_timing(trial, row)
        check_output(row, tasks[trial.suite])


def tokens(row: dict) -> int:
    return sum(
        s["usage"]["inputTokens"] + s["usage"]["outputTokens"]
        for s in row["sessions"].values()
    )


def tabulate(rows: list[dict]) -> list[dict]:
    result = []
    for model in sorted({r["model"] for r in rows}):
        group = [r for r in rows if r["model"] == model]
        successes = Counter(
            (r["suite"], r["rep"]) for r in group if r["outcome"] == "output"
        )
        for method in study.METHODS:
            runs = [r for r in group if r["method"] == method]
            matched = [
                r for r in runs if successes[r["suite"], r["rep"]] == len(study.METHODS)
            ]
            cell = {
                "model": model,
                "method": method,
                "n": len(runs),
                "outputs": sum(r["outcome"] == "output" for r in runs),
                "matched": len(matched),
            }
            for metric, value in (
                ("tokens", tokens),
                ("wall_s", lambda r: r["wall_s"]),
            ):
                costs = [value(r) for r in runs]
                low, mid, high = (
                    quantiles(costs, n=4, method="inclusive")
                    if len(costs) > 1
                    else [costs[0]] * 3
                )
                cell.update(
                    {
                        f"{metric}_q1": low,
                        f"{metric}_median": mid,
                        f"{metric}_q3": high,
                        f"matched_{metric}": (
                            median(value(r) for r in matched) if matched else None
                        ),
                    }
                )
            result.append(cell)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path)
    parser.add_argument("--out", type=Path, default=audit.BASE / "asyn-live")
    args = parser.parse_args()
    if args.pack:
        require(not any(args.pack.rglob("*.diagnostic")), "unreviewed diagnostic")
        rows = [json.loads((args.pack / t.path).read_bytes()) for t in study.plan()]
    else:
        rows = live.records(args.out / "trials.jsonl")
    catalog = (args.pack or args.out) / "tasks.json"
    check(rows, json.loads(catalog.read_bytes()))
    text = redact("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    require(
        not any(p in text for p in ("/Users/", "/home/", "/tmp/", "/var/folders/")),
        "remove local paths before publishing",
    )
    files = {
        "tasks.json": catalog.read_bytes(),
        "trials.jsonl": text.encode(),
        "cells.csv": audit.csv_bytes(tabulate(rows)),
    }
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    files["sha256.json"] = (
        json.dumps(hashes, indent=2, sort_keys=True) + "\n"
    ).encode()
    if args.pack:
        args.out.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        if args.pack:
            (args.out / name).write_bytes(data)
        else:
            require((args.out / name).read_bytes() == data, f"changed evidence: {name}")
    print(len(rows), "trials", Counter(r["outcome"] for r in rows))


if __name__ == "__main__":
    main()
