"""Pack or check the STALE pilot without making any model calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from itertools import product
from pathlib import Path

import bench.paired_live as live
import bench.stale_live as study
from bench import asyn_summary, paired_summary, stale
from scripts.audit_section4 import require

FACTORS = (
    ("active", "retired"),
    ("breaking", "compatible"),
    (False, True),
    stale.MODES,
)
SUCCESS = ("MERGED", "PUBLISHED")
HASHES = ("draft_sha256", "updated_sha256", "prompt_sha256")
# Pin the preselected identities independently of the order of archived rows.
PILOT = (
    "iri_to_uri__rename",
    "escape__signature",
    "strip_tags__rettype",
    "base36_to_int__rename",
    "int_to_base36__signature",
    "urlencode__rettype",
    "capfirst__rename",
    "get_text_list__signature",
    "get_valid_filename__rettype",
    "normalize_newlines__rename",
    "phone2numeric__signature",
    "slugify__rettype",
)


def check_decision(row: dict) -> None:
    active = row["phase"] == "active"
    covering = row["covering_test"]
    accepted = "MERGED" if row["method"] == "mq" else "PUBLISHED"
    first_tests = "2/2 tests pass" if covering and not active else "1/1 tests pass"
    both = row["second"] == accepted
    require(
        row["first"] == accepted and row["first_tests"] == first_tests,
        "invalid first publication",
    )
    require(row["both_published"] is both, "invalid delivery count")
    require(
        row["final_ok"] is ((row["update"] == "compatible") if both else None),
        "wrong final score for frozen client",
    )
    require(
        (
            isinstance(row["pending_before_stop"], bool)
            if active
            else row["pending_before_stop"] is None
        ),
        "invalid active-reader observation",
    )
    require(
        (
            isinstance(row["flagged"], bool)
            if not active and both
            else row["flagged"] is None
        ),
        "invalid retained-output observation",
    )
    if both:
        expected = "3/3 tests pass" if covering else "2/2 tests pass"
    elif row["second"] == "REJECTED":
        require(covering, "unexpected rejection without a covering test")
        expected = "1/3 tests fail"
    else:
        require(row["second"] in ("STALE", "ABORTED"), "unknown decision")
        expected = None
    require(row["second_tests"] == expected, "invalid admission evidence")


def check_output(row: dict) -> None:
    events = row["hooks"]["B"]
    stops = [e for e in events if e["event"] == "stop"]
    require(
        len(stops) == row["stops"] > 0 and row["first_stop"] == stops[0]["outcome"],
        "invalid first stop",
    )
    early = any(e["event"] == "post" and e["t1"] <= stops[0]["t0"] for e in events)
    require(row["early_refresh"] is early, "invalid refresh time")
    published = stops[-1]["outcome"] in SUCCESS
    if published:
        require(stops[-1]["tests"] == "3/3 tests pass", "missing covering test")
    if row["held_out_pass"]:
        require(published and bool(row["published_client_sha256"]), "missing client")
    ok = published and row["changed"] == [stale.CLIENT] and row["held_out_pass"]
    require(row["outcome"] == ("output" if ok else "failure"), "wrong final outcome")


def check(screen: list[dict], replay: list[dict], trials: list[dict]) -> int:
    expected = [f"{n}__{c}" for n, c in product(stale.CALLERS, stale.CHANGES)]
    require(
        Counter(s["case"] for s in screen) == Counter(expected), "wrong case population"
    )
    cases = {s["case"]: s for s in screen}
    for s in screen:
        require(
            s["old"]
            and s["compatible"]
            and not s["breaking"]
            and s["repaired"]
            and s["admission_sha256"] != s["oracle_sha256"],
            "unverified case or overlapping tests",
        )
    keys = ("case", "phase", "update", "covering_test", "method")
    actual = Counter(tuple(r[k] for k in keys) for r in replay)
    require(actual == Counter(product(cases, *FACTORS)), "wrong replay population")
    for row in replay:
        require(
            row["draft_sha256"] == cases[row["case"]]["draft_sha256"], "wrong draft"
        )
        check_decision(row)

    runs = [
        live.Trial(*(r[k] for k in ("suite", "method", "model", "rep"))) for r in trials
    ]
    planned = product(PILOT, stale.GATES, live.NEW_PROFILES, (1,))
    require(
        Counter(runs) == Counter(live.Trial(*t) for t in planned),
        "wrong live population",
    )
    require(
        len({json.dumps(r["sessions"]["B"], sort_keys=True) for r in trials})
        == len(runs),
        "duplicated session receipt",
    )
    charge = 0
    for t, row in zip(runs, trials):
        charge += study.receipt(t, row)
        require(
            all(row[k] == cases[t.suite][k] for k in HASHES)
            and row["case_type"] == t.suite.split("__")[1]
            and row["cli"] == "GitHub Copilot CLI 1.0.124."
            and row["producer"] == ("MERGED" if t.method == "mq" else "PUBLISHED")
            and row["producer_tests"] == "1/1 tests pass"
            and row["covering_test"] is True
            and row["session_credits"] is None,
            f"unmatched trial: {t.path}",
        )
        check_output(row)
    require(charge <= study.MAX_BUDGET * study.NANO, "budget exceeded")
    return charge


def decisions(rows: list[dict]) -> list[dict]:
    result = []
    for phase, update, covering, method in product(*FACTORS):
        factors = {
            "phase": phase,
            "update": update,
            "covering_test": covering,
            "method": method,
        }
        group = [r for r in rows if all(r[k] == v for k, v in factors.items())]
        both = [r for r in group if r["both_published"]]
        result.append(
            {
                **factors,
                "n": len(group),
                "pending": (
                    sum(r["pending_before_stop"] for r in group)
                    if phase == "active"
                    else None
                ),
                "aborted": sum(r["second"] == "ABORTED" for r in group),
                "stale": sum(r["second"] == "STALE" for r in group),
                "rejected": sum(r["second"] == "REJECTED" for r in group),
                "both_published": len(both),
                "flagged": (
                    sum(r["flagged"] for r in both)
                    if phase == "retired" and both
                    else None
                ),
                "correct": sum(r["final_ok"] for r in both) if both else None,
            }
        )
    return result


def cells(rows: list[dict]) -> list[dict]:
    result = []
    for cell in asyn_summary.tabulate(rows):
        group = [
            r
            for r in rows
            if r["model"] == cell["model"] and r["method"] == cell["method"]
        ]
        result.append(
            {
                **cell,
                "pending": sum(r["pending"] for r in group),
                "early_refresh": sum(r["early_refresh"] for r in group),
                "first_stop_correct": sum(
                    r["first_stop"] in SUCCESS and r["outcome"] == "output"
                    for r in group
                ),
                "first_stop_blocked": sum(
                    r["first_stop"] not in SUCCESS for r in group
                ),
                "tokens_total": sum(asyn_summary.tokens(r) for r in group),
                "wall_s_total": round(sum(r["wall_s"] for r in group), 3),
            }
        )
    return result


def check_clients(trials: list[dict], clients: dict[str, str]) -> None:
    hashes = {r["published_client_sha256"] for r in trials} - {None}
    require(
        clients.keys() == hashes
        and all(stale.digest(s) == k for k, s in clients.items()),
        "missing, modified or extra published client",
    )


def regrade(
    data: Path, screen: list[dict], trials: list[dict], clients: dict[str, str]
) -> None:
    """Explicit opt-in only. Never run recorded client code in the default audit."""
    if sys.platform != "darwin":
        raise ValueError("client replay requires the macOS grading sandbox")
    cases = {c.key: c for c in stale.cases(data)}
    require(
        [stale.screen(c) for c in cases.values()] == screen, "changed inputs or tests"
    )
    for row in trials:
        key = row["published_client_sha256"]
        if key is None:
            continue
        case = cases[row["suite"]]
        require(
            stale.grade(case, "breaking", clients[key], smoke=True)[0],
            "failed admission",
        )
        require(
            stale.grade(case, "breaking", clients[key])
            == (row["held_out_pass"], row["failure_type"]),
            "held-out test verdict changed",
        )


def pack(root: Path, screen: list[dict]) -> tuple[list[dict], dict[str, str]]:
    selected = json.loads((root / "selection.json").read_bytes())
    require(
        tuple(s["case"] for s in selected) == PILOT
        and all(s in screen for s in selected),
        "changed live selection",
    )
    plan = [
        live.Trial(s["case"], m, model, 1)
        for s, m, model in product(selected, stale.GATES, live.NEW_PROFILES)
    ]
    study.check_scope(root, plan)
    study.reserve(root, study.MAX_BUDGET, 0)
    rows = []
    clients = {}
    for t in plan:
        path = root / t.path
        row = json.loads(path.read_bytes())
        study.receipt(t, row)
        worker = json.loads(path.with_suffix(".worker").read_bytes())
        require(all(row[k] == v for k, v in worker.items()), "changed worker record")
        client = path.with_suffix(".client")
        text = client.read_text() if client.exists() else ""
        digest = stale.digest(text) if text else None
        require(digest == row["published_client_sha256"], "changed client")
        if digest:
            clients[digest] = text
        rows.append(row)
    return rows, clients


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, help="private directory from stale_live")
    parser.add_argument("--replay", type=Path, help="offline directory from stale")
    parser.add_argument(
        "--data",
        type=Path,
        help="opt in to sandboxed client regrading with the pinned inputs",
    )
    parser.add_argument("--out", type=Path, default=paired_summary.BASE / "stale-pilot")
    args = parser.parse_args()
    if bool(args.pack) != bool(args.replay):
        parser.error("--pack and --replay must be supplied together")
    source = args.replay or args.out
    screen = live.records(source / "screen.jsonl")
    replay = live.records(source / "offline.jsonl")
    if args.pack:
        trials, clients = pack(args.pack, screen)
    else:
        trials = live.records(source / "trials.jsonl")
        clients = json.loads((source / "clients.json").read_bytes())
    charge = check(screen, replay, trials)
    check_clients(trials, clients)
    files = {
        "screen.jsonl": (source / "screen.jsonl").read_bytes(),
        "offline.jsonl": (source / "offline.jsonl").read_bytes(),
        "trials.jsonl": "".join(json.dumps(r) + "\n" for r in trials).encode(),
        "clients.json": (json.dumps(clients, indent=2, sort_keys=True) + "\n").encode(),
        "cells.csv": paired_summary.csv_bytes(cells(trials)),
        "decisions.csv": paired_summary.csv_bytes(decisions(replay)),
    }
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    files["sha256.json"] = (
        json.dumps(hashes, indent=2, sort_keys=True) + "\n"
    ).encode()
    if args.pack:
        args.out.mkdir(parents=True, exist_ok=False)
    for name, content in files.items():
        if args.pack:
            (args.out / name).write_bytes(content)
        else:
            require(
                (args.out / name).read_bytes() == content, f"changed evidence: {name}"
            )
    if args.data:
        regrade(args.data, screen, trials, clients)
    print(
        len(screen),
        "cases,",
        len(replay),
        "observations,",
        len(trials),
        "sessions,",
        charge / study.NANO,
        "credits",
    )


if __name__ == "__main__":
    main()
