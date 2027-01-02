"""Live STALE pilot: one Copilot consumer resumes a frozen draft after a scripted update."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from bench import paired_live as live
from bench import paired_summary, stale
from rtxn.env import file_lock
from rtxn.gitstore import MAIN_REF

NANO = 1_000_000_000
HEADROOM = 200
MAX_BUDGET = 3000


def select(cases: Sequence[stale.Case]) -> list[stale.Case]:
    """Input order is by fully qualified Django name, not by historical outcomes."""
    names = list(dict.fromkeys(c.name for c in cases))
    lookup = {(c.name, c.change): c for c in cases}
    return [lookup[name, stale.CHANGES[i % 3]] for i, name in enumerate(names)]


def plan(selected: list[stale.Case]) -> Iterator[live.Trial]:
    for i, case in enumerate(selected):
        models = tuple(live.NEW_PROFILES)
        for model in models if i % 2 == 0 else models[::-1]:
            offset = i % len(stale.GATES)
            for gate in stale.GATES[offset:] + stale.GATES[:offset]:
                yield live.Trial(case.key, gate, model, 1)


def receipt(t: live.Trial, data: dict) -> int:
    session = data["sessions"]["B"]
    if (
        any(data[k] != v for k, v in asdict(t).items())
        or set(data["sessions"]) != {"B"}
        or session["model"] != t.model
        or session["credit_status"] != "complete"
        or session["totalNanoAiu"] <= 0
        or session["requests"] < 1
        or session["usage"]["inputTokens"] < 1
        or session["usage"]["outputTokens"] < 0
    ):
        raise ValueError(f"invalid receipt: {t.path}")
    if not live.terminal(t, data["hooks"]["B"]):
        raise ValueError(f"missing final stop decision: {t.path}")
    paired_summary.check_timing(t, data)
    return session["totalNanoAiu"]


def check_scope(out: Path, trials: Sequence[live.Trial]) -> None:
    planned = {out / t.path for t in trials}
    recorded = set(out.rglob("r*.json"))
    if recorded - planned:
        raise ValueError("unplanned worker receipt")
    for suffix in ("worker", "client"):
        if any(
            p.with_suffix(".json") not in recorded for p in out.rglob(f"*.{suffix}")
        ):
            raise ValueError("ungraded paid attempt, inspect before resuming")


def reserve(out: Path, budget: int, count: int) -> int:
    if not 0 < budget <= MAX_BUDGET:
        raise ValueError(f"budget must be between 1 and {MAX_BUDGET} credits")
    if any(out.rglob("*.pending")):
        raise ValueError("unresolved paid attempt, no automatic retries")
    charges = []
    for f in out.glob("*/*/*/r*.json"):
        row = json.loads(f.read_bytes())
        t = live.Trial(*(row[k] for k in ("suite", "method", "model", "rep")))
        if out / t.path != f:
            raise ValueError("receipt identity mismatch")
        charges.append(receipt(t, row))
    spent = sum(charges)
    # This is a batch start guard, not a per-session credit limit.
    reserve_each = max(HEADROOM * NANO, 3 * max(charges, default=0))
    if spent + count * reserve_each > budget * NANO:
        raise ValueError(f"not enough batch headroom; billed {spent / NANO:g} credits")
    return spent


def worker(t: live.Trial, state: stale.Setup, code: live.CodeTask) -> dict:
    with ExitStack() as stack:
        start = time.monotonic()
        proc = live.launch(
            t,
            state.root,
            code.agents[1],
            "B",
            state.dirs["B"],
            stack,
            code,
            session_credits=None,
        )
        try:
            rc = proc.wait(timeout=t.timeout)
        finally:
            if proc.poll() is None:
                live.stop(proc)
        wall = time.monotonic() - start
    if rc:
        raise RuntimeError(f"Copilot exit {rc}: {t.path}")
    events = live.hooks(state.root, "B")
    # Do not publish free-form test output, tool arguments, or model transcripts.
    hooks = []
    for event in events:
        status = event.get("outcome", "").partition(" ")[0]
        tests = re.search(
            r"\d+/\d+ tests (?:pass|fail)",
            event.get("tests") or event.get("outcome", ""),
        )
        hooks.append(
            {k: v for k, v in event.items() if k in ("t0", "t1", "event", "gave_up")}
            | {"outcome": status, "tests": tests.group() if tests else None}
        )
    result = {
        **asdict(t),
        "wall_s": round(wall, 3),
        "hooks": {"B": hooks},
        "sessions": {"B": live.usage(state.root, "B", t.model)},
    }
    receipt(t, result)
    return result


def rescore(target: Path, case: stale.Case) -> None:
    """Finish a saved attempt offline without launching another model session."""
    row = json.loads(target.with_suffix(".worker").read_bytes())
    marker = target.with_suffix(".pending")
    attempt = json.loads(marker.read_bytes())
    trial = live.Trial(**attempt["trial"])
    charge = receipt(trial, row)
    if (
        trial.suite != case.key
        or target.parts[-len(trial.path.parts) :] != trial.path.parts
        or attempt.get("totalNanoAiu", charge) != charge
    ):
        raise ValueError("unmatched saved attempt")
    client_file = target.with_suffix(".client")
    client = client_file.read_text() if client_file.exists() else ""
    if (stale.digest(client) if client else None) != row["published_client_sha256"]:
        raise ValueError("missing or changed published client")
    grade, reason = (
        stale.grade(case, "breaking", client) if client else (False, "not published")
    )
    success = (
        row["changed"] == [stale.CLIENT]
        and grade
        and row["hooks"]["B"][-1]["outcome"] in ("PUBLISHED", "MERGED")
    )
    result = {
        **row,
        "held_out_pass": grade,
        "failure_type": reason,
        "outcome": "output" if success else "failure",
    }
    with target.open("x") as stream:
        json.dump(result, stream)
        stream.write("\n")
    marker.unlink()


def save_and_grade(target: Path, case: stale.Case, row: dict, client: str) -> None:
    with target.with_suffix(".worker").open("x") as stream:
        json.dump(row, stream)
    if client:
        with target.with_suffix(".client").open("x", newline="") as stream:
            stream.write(client)
    rescore(target, case)


def run(t: live.Trial, case: stale.Case, out: Path) -> None:
    target = out / t.path
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(target)
    marker = target.with_suffix(".pending")
    code = case.code()
    with stale.stage(case, t.method, "breaking", True) as state:
        status, tests = state.commit("A")
        before = state.repo.resolve(MAIN_REF)
        directory = Path(state.dirs["B"])
        if (
            status not in ("PUBLISHED", "MERGED")
            or tests != "1/1 tests pass"
            or state.read_main(stale.PROVIDER) != case.provider("breaking")
            or (directory / stale.PROVIDER).read_text() != case.provider("old")
            or (directory / stale.CLIENT).read_text() != case.caller()
        ):
            raise ValueError("missed frozen-draft boundary")
        waiting = bool(state.env and state.members["B"].pending())
        with marker.open("x") as f:
            json.dump({"trial": asdict(t), "start": time.time()}, f)
        try:
            data = worker(t, state, code)
            head = state.repo.resolve(MAIN_REF)
            changed = sorted(state.repo.changed(before, head))
            client = state.read_main(stale.CLIENT)
            events = data["hooks"]["B"]
            stops = [e for e in events if e["event"] == "stop"]
            row = {
                **data,
                "cli": live.cli_version(),
                "producer": status,
                "producer_tests": tests,
                "pending": waiting,
                "case_type": case.change,
                "covering_test": True,
                "session_credits": None,
                "draft_sha256": stale.digest(case.caller()),
                "prompt_sha256": stale.digest(code.agents[1].prompt),
                "updated_sha256": stale.digest(case.provider("breaking")),
                "early_refresh": any(
                    e["event"] == "post" and e["t1"] <= stops[0]["t0"] for e in events
                ),
                "first_stop": stops[0]["outcome"],
                "stops": len(stops),
                "changed": changed,
                "published_client_sha256": stale.digest(client) if client else None,
            }
            save_and_grade(target, case, row, client)
        except Exception as exc:
            usage = state.root / "B-usage.json"
            record = {"error": type(exc).__name__, "trial": asdict(t)}
            if usage.is_file():
                record["totalNanoAiu"] = json.loads(usage.read_bytes())["totalNanoAiu"]
            marker.write_text(json.dumps(record))
            raise


def execute(args: argparse.Namespace, selected: list[stale.Case]) -> None:
    live.use_new_models()
    cases = {c.key: c for c in selected}
    trials = list(plan(selected))
    check_scope(args.out, trials)
    todo = [t for t in trials if not (args.out / t.path).exists()]
    if args.first_group:
        todo = [t for t in todo if t in trials[:4]]
    initial = reserve(args.out, args.budget, 0)
    print("previous credits:", initial / NANO, "scheduled:", len(todo), flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, len(todo), 4):
            group = todo[start : start + 4]
            reserve(args.out, args.budget, len(group))
            list(pool.map(lambda t: run(t, cases[t.suite], args.out), group))
            print(
                group[0].suite,
                group[0].model,
                "credits:",
                reserve(args.out, args.budget, 0) / NANO,
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--budget", type=int, help="total credits across this directory"
    )
    parser.add_argument(
        "--live", action="store_true", help="spends credits on real worker sessions"
    )
    parser.add_argument(
        "--first-group", action="store_true", help="only the first four identities"
    )
    args = parser.parse_args()
    if os.environ.get("RTXN_STORE"):
        parser.error("use SQLite")
    selected = select(stale.cases(args.data))
    trials = list(plan(selected))
    if len(set(trials)) != 96 or set(Counter(c.change for c in selected).values()) != {
        4
    }:
        raise ValueError("incorrect pilot population")
    if not args.live:
        for t in trials:
            print(t.path)
        return
    if sys.platform != "darwin" or not args.budget or not 0 < args.budget <= MAX_BUDGET:
        parser.error(f"live evaluation requires macOS and --budget 1..{MAX_BUDGET}")
    if live.cli_version() != "GitHub Copilot CLI 1.0.124.":
        parser.error("unexpected CLI version")
    args.out.mkdir(parents=True, exist_ok=True)
    with file_lock(str(args.out / ".lock")):
        expected = [stale.screen(c) for c in selected]
        manifest = args.out / "selection.json"
        if manifest.exists():
            if json.loads(manifest.read_bytes()) != expected:
                raise ValueError("case inputs changed")
        else:
            manifest.write_text(json.dumps(expected, indent=2) + "\n")
        execute(args, selected)


if __name__ == "__main__":
    main()
