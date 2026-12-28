"""Additional controlled checks. Does not replace or rescore consistency-v1."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

from rtxn import gc, notes
from rtxn.coordinator import REACTIVE, CheckedOutput, Coordinator, SimulatedCrash
from rtxn.env import Environment, open_environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF
from scripts.record import git_state, machine

from .common import ROOT
from .consistency import (
    Result,
    checkout,
    contents,
    matches,
    memory_results,
    publish,
    run_peer,
    save,
    slot,
    source_snapshot,
    workspace,
)

VERSION = "lifecycle-v1"
SOURCE = "latencies.csv"
CHAIN = ("conclusion", "abstract", "slides")
INITIAL = "273,130"
FAULT_PERIOD = 7
LITERAL = re.compile(r"\(entity='([^']+)', attribute='([^']+)', value='([^']*)'\)")


def scheduled_writes(events: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    actions = [e for e in events if e["op"] != "tool_call"]
    if [e["op"] for e in actions] != [
        "read_memory",
        "write_memory",
        "commit",
        "write_memory",
        "commit",
    ]:
        raise ValueError("Incomplete S2 schedule")
    read, first, finish, late, final = [e["agent"] for e in actions]
    if first == read or first != finish or late != read or final != late:
        raise ValueError("Unexpected S2 actor order")
    commands = [actions[1], actions[3]]
    if any(len(e["extracted_memory"]) != 1 for e in commands):
        raise ValueError("Expected one slot assignment per writer")
    return [e["extracted_memory"][0] for e in commands]


def checked_slots(
    initial: Sequence[dict[str, Any]],
    events: Sequence[dict[str, Any]],
    read_ids: list[str],
    first_task: str,
) -> tuple[list[dict[str, Any]], str]:
    """Only the pinned first-turn instruction can supply a literal, never the staged write."""
    literals = LITERAL.findall(first_task)
    if len(literals) > 1 or not read_ids:
        raise ValueError("Ambiguous S2 request or empty read set")
    records = {r["memory_id"]: r for r in initial}
    assignments = scheduled_writes(events)
    keys = sorted({slot(r) for r in [*initial, *assignments]})
    paths = {key: f"slot{i}.json" for i, key in enumerate(keys)}
    seed = {paths[slot(r)]: json.dumps(r["value"]) for r in initial}
    checks = {}
    if literals:
        entity, attribute, value = literals[0]
        if assignments[1].get("derived_from") or (entity, attribute) not in paths:
            raise ValueError("Incompatible fixed request")
        checks["C"] = CheckedOutput.assignment(paths[entity, attribute], json.dumps(value))
    with workspace(seed) as env:
        coordinator = Coordinator(env, REACTIVE, checks=checks)
        reader = Session(env, coordinator, "C")
        reader.begin("C")
        for mid in read_ids:
            reader.read(paths[slot(records[mid])])
        producer = Session(env, coordinator, "P")
        producer.begin("P")
        decisions = []
        for session, command in zip((producer, reader), assignments):
            session.write(paths[slot(command)], json.dumps(command["value"]))
            if len(session.writes()) != 1:
                raise RuntimeError("Missing staged assignment")
            result = session.commit()
            if result.status not in ("PUBLISHED", "STALE") or (
                session is producer and result.status != "PUBLISHED"
            ):
                raise RuntimeError(result.render())
            decisions.append(result.status)
        tree = contents(env)
        view = [
            {"entity": entity, "attribute": attr, "value": json.loads(tree[path])}
            for (entity, attr), path in paths.items()
            if path in tree
        ]
        return view, "/".join(decisions)


def assignment_results(root: Path) -> Iterator[Result]:
    records = run_peer(root, "memtx")["s2"]
    yield from memory_results(root / "memtx", records)
    cases = {
        c["case_id"]: c
        for c in (
            json.loads(p.read_text(encoding="utf-8"))
            for p in (root / "memtx/data/realworld_scenarios").glob("*.json")
        )
    }
    for record in records:
        case = cases[record["id"]]
        turn = case["llm_config"]["turns"][0]
        if turn["agent"] != case["event_schedule"][0]["agent"]:
            raise ValueError("First-turn task is not the reader request")
        view, status = checked_slots(
            case["initial_memory"], case["event_schedule"], record["read_ids"], turn["task"]
        )
        ok = matches(case["expected"]["committed_beliefs"], view)
        yield Result(
            "S2-control" if record["variant"] == "control" else "S2-conflict",
            record["id"],
            "rtxn+assignment",
            "first-turn literal" if LITERAL.search(turn["task"]) else "no literal: default",
            "correct",
            "correct" if ok else "incorrect",
            status,
        )


def ratio(text: str) -> str:
    a, b = map(int, text.split(","))
    return str(Fraction(a, b))


def measurement(step: int) -> str:
    """Vary the raw pair in each cycle while retaining two exact ratios and an ABA return."""
    if step % 4 == 0:
        return INITIAL
    factor = (step // 4 + 1) * (2 if step % 2 else 1)
    latency = 130 if step % 4 == 1 else 78
    return f"{273 * factor},{latency * factor}"


def update(env: Environment, raw: str, fault: bool) -> bool:
    writer = Session(env, Coordinator(env, REACTIVE, "after_ref" if fault else None), "writer")
    writer.begin("P")
    writer.write(SOURCE, raw)
    try:
        publish(writer)
    except SimulatedCrash:
        if not fault:
            raise
        restarted = open_environment(env.root, env.validator.acceptance_dir)
        try:
            recovery = Coordinator(restarted, REACTIVE)
            actions = recovery.recover()
            if len(actions) != 1 or recovery.recover() or gc.collect(restarted).skipped:
                return False
            head = restarted.repo.resolve(MAIN_REF)
            committed = restarted.store.conn.execute(
                "SELECT commit_oid FROM txn WHERE id=? AND state='COMMITTED'", (writer.txn,)
            ).fetchone()
            return bool(
                committed
                and committed[0] == head
                and restarted.repo.get_blob(restarted.repo.blob_at(head, SOURCE)) == raw
            )
        finally:
            restarted.store.close()
    return not fault


def score_draft(
    editor: Session, method: str, step: int, target: str, before: str, draft: str, raw: str
) -> Result:
    # In every fourth step the agent refreshes its snapshot but ignores the diff.
    ignored = step % 4 == 0
    if ignored and not any(d.target == SOURCE for d in editor.refresh().deltas):
        raise RuntimeError("Expected a source diff at refresh")
    result = editor.commit()
    if result.status not in ("PUBLISHED", "STALE", "REJECTED"):
        raise RuntimeError(result.render())
    repo = editor.env.repo
    tree = repo.tree_map(repo.resolve(MAIN_REF))
    if repo.get_blob(tree[SOURCE]) != raw:
        raise RuntimeError(f"Source mismatch at step {step}")
    if (result.status == "PUBLISHED") != (target in tree):
        raise RuntimeError(f"Commit state mismatch at step {step}")
    if target in tree and repo.get_blob(tree[target]) != draft:
        raise RuntimeError("The submitted draft changed")
    numerator, denominator = map(int, raw.split(","))
    left, right = map(int, draft.split("/"))
    valid = left * denominator == right * numerator
    label = "equivalent" if valid else "ignored" if ignored else "changed"
    return Result(
        f"gate-{label}",
        str(step),
        method,
        "script",
        "publish" if valid else "block",
        "publish" if target in tree else "block",
        json.dumps({"before": before, "after": raw, "draft": draft, "status": result.status}),
    )


def stream(steps: int, *, checked: bool, crash_every: int = FAULT_PERIOD) -> Iterator[Result]:
    """Two overlapping transactions per step in one persistent repository."""
    method = "rtxn+recompute" if checked else "rtxn"
    seed = {
        SOURCE: INITIAL,
        "other": "constant",
        "control": "constant",
        **dict.fromkeys(CHAIN, "v1"),
    }
    with workspace(seed) as env:
        for name, parent in zip(CHAIN, (SOURCE, *CHAIN)):
            notes.record_note(env, name, [parent])
        notes.record_note(env, "control", ["other"])
        for step in range(1, steps + 1):
            target = f"reports/{step}.txt"
            checks = {"C": CheckedOutput(target, (SOURCE,), ratio, "ratio-v1")} if checked else {}
            editor = Session(env, Coordinator(env, REACTIVE, checks=checks), "reader")
            editor.begin("C")
            before = editor.read(SOURCE)
            if before != measurement(step - 1):
                raise RuntimeError("Reader did not observe the previous update")
            draft = ratio(before)
            editor.write(target, draft)
            raw = measurement(step)
            fault = step % crash_every == 0
            recovered = update(env, raw, fault)
            if fault:
                yield Result(
                    "recovery", str(step), method, "after-CAS", "ok", "ok" if recovered else "error"
                )
            if not recovered:
                raise RuntimeError(f"Unrecovered source update at step {step}")
            flagged = sorted(n.path for n in notes.stale_notes(env))
            expected = sorted(CHAIN) if raw != seed[SOURCE] else []
            yield Result(
                "views", str(step), method, "exact set", ",".join(expected), ",".join(flagged)
            )
            yield score_draft(editor, method, step, target, before, draft, raw)
            if editor.txn is not None:
                editor.abort()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--baselines", type=Path)
    sources.add_argument("--fetch", action="store_true")
    parser.add_argument("--steps", type=int, default=128)
    parser.add_argument("--out", type=Path, default=Path(ROOT, "build", "consistency"))
    args = parser.parse_args()
    if args.steps < 4 or args.steps % 4:
        parser.error("--steps must be a positive multiple of four")
    if os.environ.get("RTXN_STORE"):
        parser.error("Unset RTXN_STORE; this suite uses isolated SQLite stores")
    start = datetime.now(timezone.utc)
    run = start.strftime("%Y%m%dT%H%M%S.%fZ")
    revision = git_state()
    code = source_snapshot()
    with tempfile.TemporaryDirectory(prefix="rtxn-lifecycle-") as tmp:
        root = (args.baselines or Path(tmp)).resolve()
        peer = checkout(root, "memtx", args.fetch)
        rows = list(assignment_results(root))
    for checked in (False, True):
        rows.extend(stream(args.steps, checked=checked))
    if revision["commit"] != git_state()["commit"] or code != source_snapshot():
        raise RuntimeError("Sources changed during this run")
    manifest = {
        "version": VERSION,
        "git": revision,
        "machine": machine(),
        "utc": run,
        "elapsed_s": (datetime.now(timezone.utc) - start).total_seconds(),
        "steps_per_policy": args.steps,
        "fault_period": FAULT_PERIOD,
        "not_measured": ["LLM inference", "power loss", "natural language correctness"],
        "memtx": peer,
        "code": {p: hashlib.sha256(data).hexdigest() for p, data in code.items()},
    }
    path = args.out / VERSION / run
    print(save(path, rows, manifest, code if revision["dirty"] else None))
    print(f"Evidence: {path}")


if __name__ == "__main__":
    main()
