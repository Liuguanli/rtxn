"""Read-only checks on paper evidence. A failed trial is data, not an audit failure."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import statistics
from collections import Counter, defaultdict
from itertools import combinations, product
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from bench import retention
from bench.consistency import COAGENT, PINS, Result
from bench.paper_replay import DATASET, FILE_METHODS, MEMORY_METHODS, METRICS, REVISION
from bench.rtxn_scale import VIOLATIONS
from pilot.summarize import usage
from scripts.frontier_summary import FRONTIER_MODELS, LOGS_DIR, RESULTS_DIR

LOGS = LOGS_DIR / "section4"
RESULTS = RESULTS_DIR / "section4"
# The two sanitized witnesses have the same action suffix but different protocol state.
REFRESH_WITNESSES = {
    "ctr": "aa34117b9192abea58e954b3fa53da97121bf4813b2c3d6b378eb3e177c3d654",
    "rtxn": "2d43c34e800f2255572212d78b7415a6d6538de7ade5d6c4b277334832545cfc",
}
# Original LF-normalized CSV in 6d6abc6. The console rounds the rejection breakdown.
PROCESS_SHA256 = "b6177b8961756cff0ba3f66593eeac87a731c7ac5ee30627c3ed9ffd2144cac4"
SUITES = {
    "consistency-v1": ("consistency_v1.csv", 114),
    "lifecycle-v1": ("lifecycle_v1.csv", 593),
    "paper-replay-v1": ("paper_replay.csv", 1600),
    retention.VERSION: ("retention.csv", 1200),
}
WORKLOADS = {
    "fig1": "Sales (worktrees)",
    "notes": "Note",
    "cooper": "Click",
    "equal_gate": "Paper (equal checks)",
    "unbarriered": "Paper (no barrier)",
}
Row = dict[str, str]
LEGACY_MANIFESTS = {
    "e4604e0d51f715c70f28fe80b51c58eb740b26f29c3381e39140c84c60befe59",
    "297d6c006ca07aaf6062b5ddf59a4c71b27eef78378556e80badbdc9dc47192b",
}


def rows(path: Path) -> list[Row]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def check_provenance(root: Path, manifest: dict[str, Any]) -> None:
    version = manifest.get("version")
    git = manifest.get("git", {})
    sources = manifest.get("code", {})
    required = {"rtxn/coordinator.py", "rtxn/notes.py", "bench/consistency.py"}
    require(
        version == root.parent.name
        and version in SUITES
        and bool(re.fullmatch("[0-9a-f]{40}", git.get("commit", "")))
        and isinstance(git.get("dirty"), bool)
        and required <= sources.keys()
        and all(re.fullmatch("[0-9a-f]{64}", d) for d in sources.values()),
        f"Missing revision or source hashes in manifest: {root}",
    )
    if git["dirty"] and "source.zip" not in manifest["sha256"]:
        digest = hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()
        require(digest in LEGACY_MANIFESTS, f"Missing dirty source snapshot: {root}")
        print(f"{root.name}: historical preflight only, incomplete source provenance")
    if version == "lifecycle-v1":
        peers = {"memtx": manifest.get("memtx", {})}
        required.add("bench/lifecycle.py")
        require(
            manifest.get("steps_per_policy") == 128 and manifest.get("fault_period") == 7,
            "Different lifecycle configuration",
        )
    elif version == retention.VERSION:
        peers = {}
        required.update(("rtxn/gateway.py", "rtxn/store.py", "bench/retention.py"))
        require(
            manifest.get("policies") == {k: list(v) for k, v in retention.POLICIES.items()},
            f"Different retention policies: {root}",
        )
    else:
        peers = manifest.get("peers", {})
        require(
            set(peers) == set(PINS) and manifest.get("coagent_paper_model") == COAGENT,
            f"Missing peer provenance: {root}",
        )
    if version in ("paper-replay-v1", retention.VERSION):
        required.update(("bench/paper_replay.py", "bench/xfile.py"))
        require(
            manifest.get("dataset") == {"url": DATASET, "revision": REVISION, "metrics": METRICS}
            and manifest.get("seeds") == [1, 2, 3, 4, 5],
            f"Incorrect replay inputs: {root}",
        )
        if version == "paper-replay-v1":
            required.add("bench/paper_peers.py")
            require(
                manifest.get("dune")
                == {"dependency_weight": 12, "confidence": 1, "warm_start": True},
                f"Incorrect DUNE settings: {root}",
            )
    else:
        required.add("bench/peer_adapters.py")
    require(required <= sources.keys(), f"Missing measured source: {root}")
    for name, pin in peers.items():
        repo, revision = PINS[name]
        require(
            pin.get("repository") == f"https://github.com/{repo}.git"
            and pin.get("revision") == revision,
            f"Unexpected peer pin: {root} {name}",
        )


def checked_run(root: Path) -> list[Row]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    digests = manifest["sha256"]
    require(
        manifest["utc"] == root.name
        and {"observations.csv", "summary.txt"} <= digests.keys()
        and digests.keys() <= {"observations.csv", "summary.txt", "source.zip"},
        f"Invalid manifest: {root}",
    )
    check_provenance(root, manifest)
    for name, digest in digests.items():
        require(
            hashlib.sha256((root / name).read_bytes()).hexdigest() == digest,
            f"Changed {root / name}",
        )
    if "source.zip" in digests:
        with ZipFile(root / "source.zip") as archive:
            require(
                sorted(archive.namelist()) == sorted(manifest["code"]), "Incomplete source archive"
            )
            for name, digest in manifest["code"].items():
                require(hashlib.sha256(archive.read(name)).hexdigest() == digest, f"Changed {name}")
    data = rows(root / "observations.csv")
    require(
        len({(r["suite"], r["case"], r["method"]) for r in data}) == len(data) > 0,
        f"Missing or duplicate case: {root}",
    )
    for row in data:
        require(int(row["pass"]) == int(row["expected"] == row["observed"]), f"Bad verdict: {row}")
    return data


def compare_observations(reference: list[Row], recorded: list[Row]) -> None:
    def keyed(data: list[Row]) -> dict[tuple[str, str, str], Row]:
        return {(r["suite"], r["case"], r["method"]): r for r in data}

    old, new = keyed(reference), keyed(recorded)
    require(
        len(old) == len(reference) == len(new) == len(recorded) and old.keys() == new.keys(),
        "Different or repeated case keys",
    )
    for key, row in old.items():
        require(row == new[key], f"Changed observation, schedule or decision trace: {key}")


def audit_runs(base: Path) -> None:
    for version, (file, count) in SUITES.items():
        directories = sorted(p for p in (base / version).iterdir() if p.is_dir())
        require(bool(directories), f"Missing {version} under {base}")
        reference = rows(RESULTS / file)
        for path in directories:
            require((path / "manifest.json").is_file(), f"Missing manifest in {path}")
            recorded = checked_run(path)
            require(len(recorded) == count, f"Incomplete {path}")
            if path == directories[-1]:
                compare_observations(reference, recorded)
        print(f"{version}: {count} observations, {len(directories)} run(s) checked")


def live_score(suite: str, row: Row) -> tuple[str, str]:
    key = "passed_gate" if suite == "equal_gate" else "correct"
    if suite == "unbarriered":
        timing = row["schedule_class"]
        require(timing in {"P1_overlap", "P2_b_first"}, f"Unknown timing: {timing}")
        key = "p2_note_flagged_main" if timing == "P2_b_first" else "eval_consistent_main"
    require(row[key] in ("0", "1"), f"Missing verdict: {row}")
    success = "registered_note_alert" if key == "p2_note_flagged_main" else "output"
    return key, success if row[key] == "1" else "failure"


def check_editor_gate(folder: Path, method: str) -> None:
    reports = []
    for path in folder.glob("B*-hook.events.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            outcome = event.get("outcome") or ""
            if event.get("event") != "stop":
                continue
            if outcome == "MERGED":
                reports.append(event["tests"])
            elif outcome.startswith("PUBLISHED"):
                reports.append(outcome.partition("(")[2].partition(")")[0])
    expected = "9/9 tests pass" if method == "mq" else "8/8 tests pass"
    require(reports == [expected], f"Unexpected editor hook checks: {folder}")


def check_log(suite: str, row: Row, key: str) -> int:
    folder = LOGS_DIR / suite / row["model"] / row["run"]
    events = {p.name.split("-")[0] for p in folder.glob("*-events.jsonl") if p.stat().st_size}
    expected = {"C"} if suite == "notes" else {"A", "B"}
    if suite == "equal_gate" and int(row["b_restarts"]):
        expected.add("B2")
    require(events == expected, f"Missing or additional sessions under {folder}")
    for agent in expected:
        require((folder / f"{agent}-usage.json").stat().st_size > 0, f"Missing usage: {folder}")
    name = "final.json" if key == "correct" else "summary.json"
    state = json.loads((folder / name).read_text(encoding="utf-8"))
    if suite == "unbarriered":
        require(row["schedule_class"] == state["schedule_class"], f"Timing changed: {folder}")
        value = (
            state["note_flagged"]
            if key == "p2_note_flagged_main"
            else (
                state["a_updated_csv"]
                and state["b_wrote_eval"]
                and state["abs_state"] == "fresh"
                and state["eval_state"] == "fresh"
            )
        )
    else:
        value = state["passed" if key == "correct" else key]
    require(int(value) == int(row[key]), f"Outcome changed: {folder}")
    if suite == "equal_gate":
        check_editor_gate(folder, row["cell"])
    if suite == "cooper":
        raw = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        require(round(raw["wall_s"], 1) == float(row["wall_s"]), f"Click time: {folder}")
    if suite in ("notes", "equal_gate"):
        metric = "c_tokens" if suite == "notes" else "b_tokens"
        work = [usage(str(folder), a) for a in expected - {"A"}]
        total = sum(int(u["input"]) + int(u["output"]) for u in work)
        timing = (
            state
            if suite == "equal_gate"
            else json.loads((folder / "run.json").read_text(encoding="utf-8"))
        )
        require(
            total == int(row[metric]) and float(row["wall_s"]) == float(timing["wall_s"]),
            f"Cost mismatch: {folder}",
        )
    return len(events)


def audit_live() -> None:
    measured = []
    sessions = 0
    for suite, label in WORKLOADS.items():
        source = f"{suite}_runs.csv"
        for row in rows(RESULTS_DIR / source):
            if row["model"] not in FRONTIER_MODELS:
                continue
            key, outcome = live_score(suite, row)
            sessions += check_log(suite, row, key)
            cell = row["cell"]
            workload = (
                "Sales (shared)" if suite == "fig1" and cell in ("storm", "shared") else label
            )
            method = {"baseline": "git", "reactive": "rtxn", "shared": "rtxn"}.get(cell, cell)
            measured.append(
                {
                    "source": source,
                    "model": row["model"],
                    "run": row["run"],
                    "workload": workload,
                    "method": method,
                    "check": key,
                    "value": row[key],
                    "outcome": outcome,
                }
            )
    ledger = rows(LOGS / "archived-live/live-outcomes.csv")
    require(sessions == 333 and len(measured) == 171, "Incomplete live cohort")
    require(measured == ledger, "Per-trial live ledger differs from the archived runs")
    require(
        len({(r["source"], r["model"], r["run"]) for r in ledger}) == len(ledger),
        "Duplicate live trial",
    )
    print(
        f"Copilot: {len(ledger)} runs, {sessions} invocations, {dict(Counter(r['outcome'] for r in ledger))}"
    )


def audit_savings() -> None:
    derived = rows(LOGS / "archived-live/figure5.csv")
    keys = {(r["task"], r["model"], r["baseline"], r["metric"]) for r in derived}
    models = (*FRONTIER_MODELS, "pooled")
    expected = set(product(["equal_gate"], models, ["mq", "ctr", "occ"], ["b_tokens", "wall_s"]))
    expected.update(product(["notes"], models, ["git"], ["c_tokens", "wall_s"]))
    require(keys == expected and len(keys) == len(derived), "Incorrect efficiency population")
    for item in derived:
        task, model, metric = item["task"], item["model"], item["metric"]
        cohort = FRONTIER_MODELS if model == "pooled" else (model,)
        values = [r for r in rows(RESULTS_DIR / f"{task}_runs.csv") if r["model"] in cohort]
        medians = []
        for method, field in ((item["baseline"], "baseline_median"), ("rtxn", "rtxn_median")):
            sample = [float(r[metric]) for r in values if r["cell"] == method]
            require(len(sample) == 3 * len(cohort), f"Incomplete median: {item}")
            medians.append(statistics.median(sample))
            require(medians[-1] == float(item[field]), f"Median mismatch: {item}")
        require(
            round(100 * (1 - medians[1] / medians[0]), 1) == float(item["saved_pct"]),
            f"Saving mismatch: {item}",
        )
    print("Efficiency: all 32 pooled and per-model medians and savings match")
    click = rows(RESULTS_DIR / "cooper_runs.csv")
    click_medians = {}
    for method in ("mq", "occ", "ctr", "reactive"):
        sample = [
            float(r["wall_s"])
            for r in click
            if r["model"] in FRONTIER_MODELS and r["cell"] == method
        ]
        require(len(sample) == 9, f"Incomplete Click sample: {method}")
        click_medians[method] = statistics.median(sample)
    print(f"Click median wall seconds: {click_medians}")


def audit_handoff() -> None:
    early = ("early", "none", "0")
    late = ("late", "none", "0")
    explicit = ("explicit", "none", "0")
    declared = {
        ("declared", s, str(int(s != "none"))) for s in ("none", "after_intent", "after_ref")
    }
    for label in ("before", "after"):
        data = rows(LOGS / "checks" / f"handoff-{label}.csv")
        expected = {early, late, explicit} | (declared if label == "after" else set())
        actual = {(r["registration"], r["stop"], r["recovered"]) for r in data}
        require(
            actual == expected and len(data) == len(actual), f"Incomplete handoff probe: {label}"
        )
        for r in data:
            correct = ("1", "1", "1")
            if label == "before" and r["registration"] != "early":
                correct = ("0", "0", "0") if r["registration"] == "late" else ("1", "1", "0")
            require(
                (r["original_pin"], r["pull"], r["notice"]) == correct,
                f"Unexpected handoff evidence: {label} {r}",
            )
    print("Handoff: 3 original and 6 current traces, including both recovery points")


def audit_ratio_flags() -> None:
    stream = rows(RESULTS / "lifecycle_v1.csv")
    for policy in ("rtxn", "rtxn+recompute"):
        sample = [r for r in stream if r["method"] == policy]
        flags = {r["case"]: r["observed"] for r in sample if r["suite"] == "views"}
        gates = {
            r["case"]: json.loads(r["detail"]) for r in sample if r["suite"].startswith("gate-")
        }
        require(len(gates) == 128 and gates.keys() == flags.keys(), f"Missing updates: {policy}")
        initial = gates["1"]["before"]
        a, b = map(int, initial.split(","))
        unchanged = [
            step
            for step, g in gates.items()
            for x, y in [map(int, g["after"].split(","))]
            if g["after"] != initial and a * y == b * x
        ]
        require(
            len(unchanged) == 32
            and all(flags[s] == "abstract,conclusion,slides" for s in unchanged),
            f"Unexpected flags for changes preserving the initial ratio: {policy}",
        )
    print("Both policies flag all 32 changed inputs preserving the initial ratio")


def audit_retention() -> None:
    raw = rows(RESULTS / "retention.csv")
    records = [Result(**{k: v for k, v in r.items() if k != "pass"}) for r in raw]
    retention.check_pairs(records)
    groups: dict[str, list[Result]] = defaultdict(list)
    for record in records:
        groups[record.case].append(record)
    calls: dict[str, dict[str, int]] = defaultdict(dict)
    totals: dict[str, Counter[str]] = defaultdict(Counter)
    for case, group in groups.items():
        retention.check_execution(group)
        for row in group:
            d = json.loads(row.detail)
            during = row.suite == "fresh-at-commit"
            require(
                d["retained"] == retention.POLICIES[row.method][1]
                and d["p_before_c"] == int(during)
                and sum(d["calls_by_kind"].values()) == d["calls"],
                f"Invalid policy, order or call count: {case}",
            )
            current = all(
                d["at_commit"][p] == ("v1" if during else "v0") for p in d["sources"] + d["outputs"]
            )
            outcome = ("fresh" if during else retention.signal(d)) if current else "stale-at-commit"
            require(
                outcome == row.observed, f"Incorrect version or edge result: {case} {row.method}"
            )
            counts = totals[row.method]
            if during:
                calls[row.method][case] = d["calls"]
                counts["current_outputs"] += len(d["outputs"])
                counts["warnings"] += len(d["flagged"])
                counts["warned_schedules"] += bool(d["flagged"])
            else:
                counts["stale_outputs"] += len(d["outputs"])
                counts["flagged"] += len(d["flagged"])
                counts["edges"] += len(d["outputs"]) * len(d["sources"])
                counts["queued"] += len(d["queued"])
    for method, counts in totals.items():
        require(len(calls[method]) == 103, f"Missing producer-first calls: {method}")
        print(f"{method}: {statistics.mean(calls[method].values()):.2f} calls, {dict(counts)}")
    delta = [calls["CTR+retain"][k] - v for k, v in calls["rtxn"].items()]
    print(
        "Push vs CTR with retention (fewer/tied/more):",
        sum(v > 0 for v in delta),
        delta.count(0),
        sum(v < 0 for v in delta),
    )


def check_refresh_settings(row: Row) -> None:
    scenario = row["scenario"]
    three = scenario in {"c1", "covered3"}
    path = RESULTS_DIR.parent / "formal" / row["config"]
    settings, _, checks = path.read_text(encoding="utf-8").partition("\nINVARIANTS\n")
    lines = {line.strip() for line in settings.splitlines()}
    invariant = "C1CommitConsistency" if scenario == "c1" else "CommitConsistency"
    require(
        row["agents"] == ("3" if three else "2")
        and row["files"] == row["max_commits"] == "2"
        and row["workers"] == ("auto" if three else "1")
        and row["invariant"] == invariant
        and checks.split() == ["TypeOK", "SnapshotConsistency", invariant]
        and f'Mode = "{row["mode"]}"' in lines
        and ("Agents = {A1, A2, A3}" if three else "Agents = {A1, A2}") in lines
        and ("SYMMETRY AgentFileSymmetry" in lines) == three
        and {"Files = {FA, FB}", "MaxCommits = 2"} <= lines,
        f"Incorrect refresh settings: {path}",
    )
    for flag, field, enabled in (
        ("EnableCrash", "crash_enabled", three),
        ("AllowUncooperativeC2", "allow_ignored_diff", scenario != "repair"),
        ("TestCoversStaleDep", "covering_test", scenario in {"covered", "covered3"}),
    ):
        require(
            row[field] == ("1" if enabled else "0")
            and f"{flag} = {'TRUE' if enabled else 'FALSE'}" in lines,
            f"Incorrect refresh settings for {flag}: {path}",
        )


def check_refresh_witness(row: Row, text: str) -> None:
    actions = re.findall(r"^State \d+: <(\w+)", text, re.MULTILINE)
    require(
        row["verdict"] == "COUNTEREXAMPLE"
        and hashlib.sha256(text.encode("utf-8")).hexdigest() == REFRESH_WITNESSES[row["mode"]]
        and actions[-5:]
        == [
            "RejectStaleAtGate",
            "RefreshSnapshot",
            "ValidateLockFree",
            "PrepareIntent",
            "ExecuteRefCAS",
        ]
        and "staleCommitHappened = TRUE" in text
        and "c1StaleCommitHappened = TRUE" not in text,
        f"Missing ignored-diff refresh witness: {row['config']}",
    )


def audit_tlc() -> None:
    for path, folder, count in (
        (RESULTS_DIR / "formal_verification.csv", "formal-traces", 20),
        (RESULTS / "two_files.csv", "paired-traces", 21),
        (RESULTS / "refresh.csv", "refresh-traces", 10),
    ):
        configs = rows(path)
        require(len({r["config"] for r in configs}) == len(configs) == count, f"Incomplete {path}")
        if folder == "refresh-traces":
            scenarios = ("c1", "covered3", "ignored", "covered", "repair")
            require(
                {(r["scenario"], r["mode"]) for r in configs}
                == set(product(scenarios, ("ctr", "rtxn"))),
                "Missing or duplicate refresh pair",
            )
        for row in configs:
            log = LOGS / "checks" / folder / (row["config"] + ".log")
            text = log.read_text(encoding="utf-8")
            verdict = row.get("actual_verdict", row.get("verdict"))
            require(
                text.count("Model checking completed.") + text.count("Error: Invariant ") == 1,
                f"Ambiguous TLC verdict: {log}",
            )
            if verdict == "PASS":
                require(
                    "Model checking completed. No error has been found." in text
                    and "Error:" not in text,
                    f"No pass: {log}",
                )
            else:
                invariant = row.get("invariant") or row["violated_invariant"]
                require(
                    verdict == "COUNTEREXAMPLE"
                    and f"Error: Invariant {invariant} is violated." in text,
                    f"No witness: {log}",
                )
            states = re.findall(r"([\d,]+) distinct states found", text)
            require(
                len(states) == 1 and states[0].replace(",", "") == row["distinct_states"],
                f"State count mismatch: {log}",
            )
            if folder == "refresh-traces":
                check_refresh_settings(row)
                if row["scenario"] == "ignored":
                    check_refresh_witness(row, text)
    print("TLC: 20 original checks, 21 disjoint checks and 5 CTR/rtxn pairs match the traces")


def interleavings() -> list[Row]:
    data = rows(RESULTS / "interleavings.csv")
    orders = {
        "".join("a" if i in indices else "b" for i in range(6))
        for indices in combinations(range(6), 3)
    }
    population = set(product(("skew", "phantom"), ("git", "mq", "occ", "ctr", "reactive"), orders))
    keys = {(r["case"], r["method"], r["order"]) for r in data}
    require(keys == population and len(keys) == len(data), "Missing or duplicate interleaving")
    for r in data:
        matches = []
        for index in ("1", "2"):
            decision, oracle = r["decision" + index], r["oracle" + index]
            require(
                decision in ("PUBLISHED", "ABORTED", "STALE") and oracle in ("accept", "block"),
                "Unknown decision or oracle",
            )
            matches.append((decision == "PUBLISHED") == (oracle == "accept"))
        require(int(r["pass"]) == int(all(matches)), f"Inconsistent interleaving: {r}")
    return data


def audit_table() -> None:
    counts: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for row in rows(LOGS / "archived-live/live-outcomes.csv"):
        counts[row["workload"], row["method"]][row["outcome"]] += 1
    for row in interleavings():
        task = "Write skew" if row["case"] == "skew" else "Phantom"
        method = "rtxn" if row["method"] == "reactive" else row["method"]
        counts[task, method]["output" if int(row["pass"]) else "failure"] += 1
    schedules: dict[str, set[str]] = defaultdict(set)
    methods: dict[str, set[str]] = defaultdict(set)
    for row in rows(RESULTS / "paper_replay.csv"):
        key = row["case"]
        order = json.loads(row["detail"])["order"]
        schedules[key].add(order)
        methods[key].add(row["method"])
        during = order.endswith("C")
        require(
            row["suite"] == ("fresh-at-commit" if during else "stale-view"), f"Wrong window: {key}"
        )
        if row["method"] in FILE_METHODS:
            task = "Stale read" if during else "Stale view"
            counts[task, row["method"].lower()]["output" if int(row["pass"]) else "failure"] += 1
    contracts = rows(RESULTS_DIR / "asyncodebench_dependencies.csv")
    expected = {
        f"{r['task']}/{r['dependency_id']}/{s}"
        for r in contracts
        if r["disjoint"] == "1"
        for s in range(1, 6)
    }
    require(schedules.keys() == expected and len(expected) == 200, "Unmatched contract population")
    for key, orders in schedules.items():
        require(len(orders) == 1, f"Unmatched schedules: {key}")
        extra = "ROCC" if next(iter(orders)).endswith("C") else "DUNE"
        require(
            methods[key] == {*FILE_METHODS, *MEMORY_METHODS, extra}, f"Incomplete methods: {key}"
        )
    table = rows(LOGS / "archived-live/table3.csv")
    require(
        len(table) == len(counts) == 39
        and {(r["test"], r["method"]) for r in table} == counts.keys(),
        "Missing or duplicate original Table 3 cell",
    )
    for r in table:
        actual = counts[r["test"], r["method"]]
        checks = (
            sum(actual.values()),
            actual["output"],
            actual["registered_note_alert"],
            actual["failure"],
        )
        require(
            checks
            == tuple(
                int(r[f])
                for f in ("trials", "passes_excluding_live_alert", "live_alerts_passed", "failures")
            ),
            f"Cell mismatch: {r}",
        )
    print(
        "Table 3: 39 original cells reconciled, 200 matched schedules including all applicable peers"
    )


def audit_windows() -> None:
    log = (LOGS / "checks/release-scale.log").read_text(encoding="utf-8")
    snapshot = RESULTS / "rtxn_scale.csv"
    data = snapshot.read_bytes().replace(b"\r\n", b"\n")
    require(hashlib.sha256(data).hexdigest() == PROCESS_SHA256, "Changed process snapshot")
    runs = [r for r in rows(snapshot) if r["row"] == "run"]
    keys = {(int(r["agents"]), int(r["seed"])) for r in runs}
    require(len(runs) == 9 and keys == set(product((2, 4, 8), range(3))), "Missing process window")
    for r in runs:
        agents, seed = r["agents"], r["seed"]
        calls = sum(int(r[k]) for k in ("acked_edits", "stale", "retry_later", "conflict"))
        require(
            float(r["seconds"]) == 10
            and r["validator"] == "tests"
            and int(r["commit_calls"]) == calls
            and r["publications"] == r["acked_edits"],
            f"Invalid process window: {agents}/{seed}",
        )
        errors = sum(int(r[k]) for k in VIOLATIONS)
        line = (
            f"tests N={agents:<2} seed={seed}: {r['acked_edits']} acked "
            f"({float(r['goodput']):.1f}/s), {float(r['rejections_per_acked']):.2f} rej/ack, "
            f"{r['retries_exhausted']} gave up, {errors} violations, "
            f"{r['stalled_agents']} stalled, {r['errors']} errors"
        )
        require(log.splitlines().count(line) == 1, f"Process log mismatch: {agents}/{seed}")
    print(
        "Process audit:",
        {
            k: sum(int(r[k]) for r in runs)
            for k in ("acked_edits", "retry_later", "lost_edits", "duplicate_edits")
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-dir", type=Path, help="also compare the latest fresh runs")
    args = parser.parse_args()
    audit_live()
    audit_savings()
    audit_tlc()
    audit_handoff()
    audit_ratio_flags()
    audit_runs(LOGS)
    audit_table()
    audit_retention()
    audit_windows()
    if args.replay_dir:
        audit_runs(args.replay_dir)


if __name__ == "__main__":
    main()
