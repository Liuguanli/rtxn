"""Pack or independently rescore the two-model Section 4.2–4.3 measurements."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
from collections import Counter
from itertools import product
from math import isfinite
from pathlib import Path
from statistics import median
from typing import Any

from bench import paired_live as live
from bench import realbench_summary as rounds
from bench import scan_compare as scan
from bench.common import ROOT
from pilot import fig1_summary
from pilot.run import redact
from scripts.audit_section4 import checked_run, compare_observations, require, rows

BASE = Path(ROOT) / "logs/paired"
RESULTS = Path(ROOT) / "results"
Row = dict[str, Any]
# The measured runner predates the stricter TLC exit-code check.
TLC_RUNNERS = {
    "2b57f3f71225bb5082001b9dd35bf23cef28b0ac": "9e395e7a03e531d39477faf2f07fddcc7ef8609b5e49427ec13a2371c7975184"
}


def population(data: list[Row]) -> None:
    actual = Counter(
        live.Trial(*(r[k] for k in ("suite", "method", "model", "rep"))) for r in data
    )
    require(
        actual == Counter(live.plan()),
        "missing, duplicated or out-of-cohort live trial",
    )


def writer_tokens(sessions: Row) -> int:
    return sum(
        s["usage"]["inputTokens"] + s["usage"]["outputTokens"]
        for tag, s in sessions.items()
        if tag in ("B", "B2", "C")
    )


def check_publication(row: Row) -> None:
    facts = row["facts"]
    method = row["method"]
    stops = [
        (e["t1"], name, e["outcome"])
        for name, events in row["hooks"].items()
        for e in events
        if e.get("event") == "stop"
        and (
            e.get("outcome", "").startswith("PUBLISHED ")
            or e.get("outcome") == "MERGED"
        )
    ]
    if method in ("git", "storm"):
        order = row["finish"]
    elif method == "mq":
        order = [name for _, name, _ in sorted(stops)]
    else:
        order = [
            name
            for _, name, event in sorted(
                stops, key=lambda x: int(x[2].split()[1][1:].rstrip(";"))
            )
        ]
    require(
        facts["reader_first"] == (order[:1] == ["B"]), "incorrect publication order"
    )
    notified = method in ("occ", "ctr", "rtxn") and any(
        name == "A"
        and re.search(r"note:AGENTS\.md\[[^]]*results/point_lookup\.csv", text)
        for _, name, text in stops
    )
    if order == ["B", "A"] and facts.get("note") == "stale":
        require(facts["flagged"] == notified, "incorrect note alert")
    if facts["flagged"]:
        require(
            notified,
            "unsubstantiated note alert",
        )
    if row.get("outcome") == "alert":
        require(
            order == ["B", "A"] and facts["flagged"],
            "alert requires earlier publication",
        )


def click_evidence(scores: Row) -> bool:
    totals = {"close": 68, "onexit": 76}
    return scores.keys() == totals.keys() and all(
        text == f"{totals[task]}/{totals[task]} tests pass"
        or re.match(r"[1-9]\d*/[1-9]\d* tests fail: (?:FAILED|ERROR) ", text)
        for task, text in scores.items()
    )


def check_timing(trial: live.Trial, row: Row) -> None:
    starts = {tag: live.session_start(s) for tag, s in row["sessions"].items()}
    # Session timestamps bound the run from below. Both clocks round to milliseconds.
    tolerance = 0.002
    end = min(starts.values()) + row["wall_s"] + tolerance
    hooks = row["hooks"]
    require(
        isfinite(end)
        and all(
            starts[name] - tolerance <= event["t0"] <= event["t1"] <= end
            for name, events in hooks.items()
            for event in events
        ),
        f"wall time does not cover hook events: {trial.path}",
    )
    if trial.barrier:
        hold = row["barrier"][0]
        require(
            starts["B"]
            <= hold["t0"]
            <= starts["A"]
            <= hooks["A"][-1]["t1"]
            <= hold["t1"]
            <= hooks["B"][-1]["t1"]
            and hold["held"]["waited_s"] <= hold["t1"] - hold["t0"] + tolerance,
            f"inconsistent barrier timing: {trial.path}",
        )


def check_paper(row: Row) -> None:
    files, facts = row["files"], row["facts"]
    for key, path in (
        ("abstract", "paper/abstract.tex"),
        ("eval", "paper/eval.tex"),
        ("note", "AGENTS.md"),
    ):
        require(
            live.free._classify_claim(files.get(path)) == facts[key], "claim changed"
        )
    require(
        live.current_csv(files.get("results/point_lookup.csv", ""))
        == facts["producer"],
        "producer outcome changed",
    )
    check_publication(row)


def check_output(trial: live.Trial, row: Row) -> None:
    files = row["files"]
    if trial.suite in ("sales", "shared"):
        report = fig1_summary._TOTAL.search(files.get("results.md", ""))
        require(
            files.get("data.csv") == fig1_summary.SEED["source/orders.csv"]
            and report is not None
            and float(report.group(1).replace(",", "")) == fig1_summary.NEW_TOTAL
            and fig1_summary.analysis_state(files.get("analysis.md")) == "fresh",
            f"incorrect Sales output: {trial.path}",
        )
        return
    evaluation = files.get("paper/eval.tex", "")
    require(
        live.current_csv(files.get("results/point_lookup.csv", ""))
        and "AGENTS.md" in files
        and re.search(r"\b100\b", evaluation) is not None
        and re.search(r"\b130\b", evaluation) is not None
        and re.search(r"\b1\.3\s*(?:\\times|x|\b)", evaluation) is not None,
        f"incorrect evaluation: {trial.path}",
    )
    if trial.suite == "checks":
        require(
            all(row["facts"][k] == "fresh" for k in ("abstract", "eval", "note"))
            and bool(files.get("paper/discussion.tex", "").strip())
            and re.search(r"\b100\b", files["AGENTS.md"]) is not None,
            f"incorrect cross-file output: {trial.path}",
        )


def checked_result(trial: live.Trial, row: Row) -> str:
    scores = row["tests"]
    if trial.suite == "click":
        require(
            isinstance(scores, dict) and click_evidence(scores),
            "incomplete Click acceptance suite",
        )
        return (
            "failure" if any(" tests fail:" in s for s in scores.values()) else "output"
        )
    if trial.suite == "checks":
        # Two visible tests and five cross-file checks, plus any agent-written tests.
        minimum = {"paper": 7}
        scores = {"paper": scores}
    elif trial.suite == "note":
        minimum = {"note": 3, "rerun": 3, "eval": 4}
    else:
        minimum = {"reload": 3, "analysis": 3}
    require(
        isinstance(scores, dict) and scores.keys() == minimum.keys(),
        f"incomplete acceptance suite: {trial.path}",
    )
    passed = True
    for task, count in minimum.items():
        match = re.fullmatch(
            r"(\d+)/(\d+) tests (pass|fail: .+)", scores[task], re.DOTALL
        )
        if not match:
            raise ValueError(f"invalid {task} report: {trial.path}")
        n, total = int(match[1]), int(match[2])
        ok = match[3] == "pass"
        require(
            total >= count and 0 < n <= total and (not ok or n == total),
            f"incomplete {task} checks: {trial.path}",
        )
        passed = passed and ok
    if passed:
        check_output(trial, row)
    return "output" if passed else "failure"


def check_live(data: list[Row]) -> None:
    population(data)
    for row in data:
        trial = live.Trial(*(row[k] for k in ("suite", "method", "model", "rep")))
        sessions = row["sessions"]
        expected = {"C"} if trial.suite == "note" else {"A", "B"}
        if "B2" in sessions:
            expected.add("B2")
        require(
            set(sessions) == expected and row["wall_s"] > 0,
            f"bad sessions: {trial.path}",
        )
        live.require_trace(trial, row)
        check_timing(trial, row)
        for s in sessions.values():
            require(
                s["model"] == trial.model
                and s["credit_status"] == "complete"
                and s["requests"] > 0
                and s["usage"]["inputTokens"] > 0,
                f"bad usage: {trial.path}",
            )
        if trial.suite in ("checks", "free"):
            check_paper(row)
        verdict = (
            live.free_result(row["facts"])
            if trial.suite == "free"
            else checked_result(trial, row)
        )
        require(
            bool(row.get("budget_exhausted")) == live.exhausted(trial, row),
            "incorrect budget outcome",
        )
        if row.get("budget_exhausted"):
            verdict = "failure"
        require(row["outcome"] == verdict, f"incorrect outcome: {trial.path}")


def scan_verdict(folder: Path) -> str:
    messages = [
        e["data"]["content"]
        for e in live.records(folder / "events.jsonl")
        if e["type"] == "assistant.message" and e["data"].get("content")
    ]
    statuses = scan._STATUS_RE.findall(messages[-1]) if messages else []
    require(bool(statuses), f"missing scan decision: {folder}")
    return statuses[-1].upper()


def scan_stats(data: list[Row]) -> Row:
    keys = list(product(live.MODELS, (1, 2, 3)))
    require(
        Counter((r["model"], r["rep"], r["step"]) for r in data)
        == Counter((*pair, step) for pair in keys for step in scan.STEPS),
        "wrong scan population",
    )
    sequences = [[r for r in data if (r["model"], r["rep"]) == k] for k in keys]
    return {
        "sequences": len(keys),
        "tokens": median(sum(r["tokens"] for r in group) for group in sequences),
        "seconds": median(
            sum(r["wall_ms"] for r in group) / 1000 for group in sequences
        ),
        "hits": sum(r["flagged_changed"] for r in data if r["step"] == 4),
        "false_alarms": sum(r["flagged_changed"] for r in data if r["step"] < 4),
    }


def scan_records(source: Path) -> list[Row]:
    result = []
    for model, rep, step in product(live.MODELS, (1, 2, 3), scan.STEPS):
        folder = source / model / f"rep{rep}-step{step}"
        r = json.loads((folder / "summary.json").read_bytes())
        cost = json.loads((folder / "usage.json").read_bytes())
        require(
            (r["model_id"], r["rep"], r["step"], r["exit"]) == (model, rep, step, 0)
            and set(cost["modelMetrics"]) == {model}
            and cost["aiCreditsStatus"] == "complete",
            f"invalid scan: {folder}",
        )
        usage = cost["modelMetrics"][model]["usage"]
        require(
            r["tokens"] == usage["inputTokens"] + usage["outputTokens"]
            and r["flagged_changed"]
            == scan._assistant_flagged_changed(str(folder / "events.jsonl")),
            "scan usage or verdict mismatch",
        )
        result.append(
            {
                **r,
                "model": model,
                "usage": usage,
                "started": cost["sessionStartTime"],
                "status": scan_verdict(folder),
            }
        )
    return result


def tabulate(data: list[Row]) -> list[Row]:
    result = []
    for suite, methods in live.MATRIX.items():
        for method in methods:
            for model in (*live.MODELS, "pooled"):
                group = [
                    r
                    for r in data
                    if (r["suite"], r["method"]) == (suite, method)
                    and model in (r["model"], "pooled")
                ]
                counts = Counter(r["outcome"] for r in group)
                result.append(
                    {
                        "suite": suite,
                        "method": method,
                        "model": model,
                        "n": len(group),
                        "outputs": counts["output"],
                        "alerts": counts["alert"],
                        "failures": counts["failure"],
                        "writer_tokens": median(
                            writer_tokens(r["sessions"]) for r in group
                        ),
                        "session_wall_s": median(r["wall_s"] for r in group),
                    }
                )
    return result


def savings(cells: list[Row]) -> list[Row]:
    lookup = {(r["suite"], r["method"], r["model"]): r for r in cells}
    result = []
    for suite, baselines in (("checks", ("mq", "occ", "ctr")), ("note", ("git",))):
        for method, model in product(baselines, (*live.MODELS, "pooled")):
            source, target = (lookup[suite, b, model] for b in (method, "rtxn"))
            record = {"suite": suite, "baseline": method, "model": model}
            for key in ("writer_tokens", "session_wall_s"):
                if suite == "note" and key == "session_wall_s":
                    record[key + "_saved_pct"] = ""
                    continue
                record[key + "_saved_pct"] = round(
                    100 * (1 - target[key] / source[key]), 1
                )
            result.append(record)
    return result


def cooper() -> list[Row]:
    data = rows(RESULTS / "realbench_pairs.csv") + rows(
        RESULTS / "realbench_groups.csv"
    )
    serial = rounds.serial_rounds(data)
    require(
        len(serial) == 3078
        and Counter((rounds.key(r), r["method"]) for r in data)
        == Counter(product(serial, rounds.ORDER)),
        "unmatched CooperBench schedules",
    )
    report = []
    for k in (2, 3, 4, 6, 8):
        group = [r for r in data if int(r["k"]) == k]
        for r in rounds.by_method(group, serial, {"k": k}):
            failed = sum(
                int(x["broken"]) > 0 for x in group if x["method"] == r["method"]
            )
            report.append(
                {
                    **{
                        name: r[name]
                        for name in ("method", "k", "runs", "makespan", "makespan_ci")
                    },
                    "broken": failed,
                }
            )
    return report


def audit_direct() -> None:
    root = BASE / "direct"
    for dataset, original in (
        ("paper-replay-v1", "paper_replay"),
        ("retention-v1", "retention"),
        ("lifecycle-v1", "lifecycle_v1"),
    ):
        (folder,) = (root / dataset).iterdir()
        compare_observations(
            rows(RESULTS / "section4" / (original + ".csv")), checked_run(folder)
        )
    runs = rows(root / "interleavings.csv")
    require(
        runs == rows(RESULTS / "section4/interleavings.csv"), "different file decisions"
    )
    expected = {
        (r["case"], r["order"]): [r["oracle1"], r["oracle2"]]
        for r in runs
        if r["method"] == "occ"
    }
    from bench import paired_litmus as lit

    peer = json.loads((root / "peer-litmus.json").read_bytes())
    require(
        Counter(((r["case"], r["order"]), r["method"]) for r in peer["litmus"])
        == Counter(product(expected, lit.METHODS)),
        "incomplete peer interleavings",
    )
    for r in peer["litmus"]:
        events = r["commits"]
        require(
            ["accept" if e["safe"] else "block" for e in events]
            == expected[r["case"], r["order"]],
            "peer oracle changed",
        )
        require(
            r["pass"]
            == all(
                lit.matches(
                    e["safe"],
                    e["decision"]["status"],
                    e["before"],
                    e["after"],
                    e["writes"],
                )
                for e in events
            ),
            "changed peer outcome",
        )
    replay = rows(RESULTS / "section4/paper_replay.csv")
    orders = {
        r["case"]: (r["suite"], json.loads(r["detail"])["order"])
        for r in replay
        if r["method"] == "rtxn"
    }
    repaired = {
        r["case"]
        for r in replay
        if r["method"] == "ROCC" and json.loads(r["detail"])["repaired"]
    }
    require(
        Counter(r["case"] for r in peer["rocc"]) == Counter(orders.keys()),
        "wrong ROCC population",
    )
    for r in peer["rocc"]:
        require(
            (r["window"], r["order"]) == orders[r["case"]]
            and r["recipients"] == (["C"] if r["case"] in repaired else []),
            "incorrect ROCC order or recipient",
        )


def state_count(text: str) -> int:
    hits = re.findall(
        r"^(?:\d+ states generated, )?(\d+) distinct states found[,.]",
        text,
        re.MULTILINE,
    )
    require(len(hits) == 1, "missing or ambiguous final TLC count")
    return int(hits[0])


def audit_tlc() -> None:
    from formal import paired

    root = BASE / "formal"
    manifest = json.loads((root / "manifest.json").read_bytes())
    sources = {
        p: hashlib.sha256((paired.HERE / p).read_bytes()).hexdigest()
        for p in (*paired.SPECS, "check.py", "paired.py")
    }
    sources["paired.py"] = TLC_RUNNERS.get(
        manifest["git"]["commit"], sources["paired.py"]
    )
    require(
        manifest["jar"] == paired.check.TLA2TOOLS_SHA256
        and not manifest["git"]["dirty"]
        and manifest["source"] == sources,
        "TLC model, driver or jar differs",
    )
    data = rows(root / "checks.csv")
    require(len(data) == len(list(paired.cases())), "missing TLC run")
    for case, row in zip(paired.cases(), data):
        log = root / (case.name + ".log")
        text = log.read_text(encoding="utf-8")
        require(
            hashlib.sha256(log.read_bytes()).hexdigest() == row["sha256"]
            and text.startswith(case.config + "\n")
            and row["log"] == log.name
            and [row["group"], row["method"], row["invariant"]]
            == [case.group, case.method, case.invariant]
            and int(row["agents"]) == case.agents
            and row["workers"] == case.workers
            and int(row["states"]) == state_count(text)
            and paired.verdict(text, int(row["exit"]), case.invariant)
            == row["verdict"],
            f"inconsistent TLC trace: {log}",
        )


def csv_bytes(data: list[Row]) -> bytes:
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=list(data[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(data)
    return stream.getvalue().encode()


def report(trials: list[Row], scans: list[Row], program: list[Row]) -> dict[str, bytes]:
    check_live(trials)
    cells = tabulate(trials)
    for r in scans:
        require(
            r["status"] in ("CLEAN", "CHANGED")
            and r["flagged_changed"] == int(r["status"] == "CHANGED")
            and r["tokens"] == r["usage"]["inputTokens"] + r["usage"]["outputTokens"]
            and r["model_id"] == r["model"]
            and r["exit"] == 0,
            "invalid recorded scan",
        )
    stats = scan_stats(scans)
    software = [scan.StepRecord(**r) for r in program]
    _, scan_summary = scan.summarize_records(software)
    methods = (
        "git",
        "mq",
        "storm",
        "claim",
        "coagent",
        "occ",
        "ctr",
        "rtxn-sqlite",
        "rtxn-pg",
    )
    require(
        Counter((r.method_id, r.rep, r.step) for r in software)
        == Counter(product(methods, range(1, 6), scan.STEPS)),
        "missing program scans",
    )
    return {
        "cells.csv": csv_bytes(cells),
        "savings.csv": csv_bytes(savings(cells)),
        "cooper.csv": csv_bytes(cooper()),
        "scan.csv": csv_bytes([stats]),
        "program.csv": csv_bytes(scan_summary),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pack", type=Path, help="new measurements: live/, scan/, program-scans.json"
    )
    parser.add_argument("--new-models", action="store_true", help="Opus 5.6 and Astra")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.new_models:
        live.use_new_models()
    if args.out is None:
        args.out = BASE / ("live-new" if args.new_models else "live")
    audit_direct()
    audit_tlc()
    if args.pack:
        trials = [
            json.loads((args.pack / "live" / t.path).read_bytes()) for t in live.plan()
        ]
        scans = scan_records(args.pack / "scan")
        program = json.loads((args.pack / "program-scans.json").read_bytes())
        outputs = report(trials, scans, program)
        args.out.mkdir(parents=True, exist_ok=False)
        for name, items in (("trials", trials), ("scans", scans), ("program", program)):
            payload = redact(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in items)
            )
            if any(
                marker in payload for marker in ("/Users/", "/private/tmp/", "/home/")
            ):
                raise ValueError(f"remove local paths before publishing {name}")
            (args.out / f"{name}.jsonl").write_text(payload, encoding="utf-8")
        for name, payload in outputs.items():
            (args.out / name).write_bytes(payload)
        hashes = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in args.out.iterdir()
        }
        (args.out / "sha256.json").write_text(
            json.dumps(hashes, sort_keys=True, indent=2) + "\n"
        )
    else:
        trials, scans, program = (
            live.records(args.out / f"{name}.jsonl")
            for name in ("trials", "scans", "program")
        )
        outputs = report(trials, scans, program)
        hashes = json.loads((args.out / "sha256.json").read_bytes())
        for name in (*outputs, "trials.jsonl", "scans.jsonl", "program.jsonl"):
            payload = (args.out / name).read_bytes()
            require(
                hashlib.sha256(payload).hexdigest() == hashes[name]
                and outputs.get(name, payload) == payload,
                f"changed evidence: {name}",
            )
    print(
        len(trials),
        "trials,",
        sum(len(r["sessions"]) for r in trials),
        "agent sessions",
    )
    print(Counter(r["outcome"] for r in trials), scan_stats(scans))


if __name__ == "__main__":
    main()
