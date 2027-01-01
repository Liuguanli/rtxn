"""Extend the two-file tests to recorded-path ROCC and native MemTX slots."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from itertools import combinations
from pathlib import Path
from typing import Any

from bench import consistency, paper_replay
from bench import interleavings as tests
from scripts.record import git_state

Tree = dict[str, str]
METHODS = ("ROCC", "MemTX", "MemTX+revoke")


class Reads:
    """A literal search supplies matching paths, not an invented range-lock API."""

    def __init__(self, tree: Tree) -> None:
        self.tree = tree
        self.paths: set[str] = set()

    def begin(self, task: str) -> None:
        pass

    def read(self, path: str) -> str:
        self.paths.add(path)
        return self.tree[path]

    def search(self, pattern: str) -> list[str]:
        return sorted(k for k, text in self.tree.items() if pattern in text)


class Mailboxes:
    """Local ROCC projection. Pending notices reopen the original attempt."""

    def __init__(self) -> None:
        self.active: dict[str, set[str]] = {}
        self.pending: set[str] = set()

    def read(self, actor: str, path: str) -> None:
        self.active.setdefault(actor, set()).add(path)

    def publish(self, actor: str, paths: set[str]) -> list[str]:
        self.active.pop(actor, None)
        recipients = sorted(a for a, reads in self.active.items() if paths & reads)
        self.pending.update(recipients)
        return recipients


class Slots:
    def __init__(self, manager: Any, tree: Tree, revoke: bool) -> None:
        self.db = manager
        self.revoke = revoke
        self.tx: dict[str, str] = {"seed": manager.begin_tx("seed", "seed", "high")}
        self.ids: dict[str, Tree] = {"seed": {}}
        self.stage("seed", tree, set())
        if self.db.validate_and_commit(self.tx["seed"])["status"] != "committed":
            raise RuntimeError("seed failed")

    def visible(self) -> Tree:
        rows = self.db.current_belief_view({}, "evaluation")
        state = {r["attribute"]: r["value"] for r in rows}
        if len(state) != len(rows):
            raise RuntimeError("multiple visible versions in a slot")
        return state

    def read(self, actor: str) -> Tree:
        tx = self.db.begin_tx(actor, actor, "high")
        self.tx[actor] = tx
        rows = self.db.retrieve(tx, "repository", {}, "read", top_k=16)
        self.ids[actor] = {r["attribute"]: r["memory_id"] for r in rows}
        return {r["attribute"]: r["value"] for r in rows}

    def stage(self, actor: str, edits: Tree, reads: set[str]) -> None:
        parents = [self.ids[actor][p] for p in sorted(reads - edits.keys())]
        for path, text in edits.items():
            row = {
                "entity": "repository",
                "attribute": path,
                "value": text,
                "memory_id": f"{actor}/{path}",
                "derived_from": parents,
                "node_type": "summary" if parents else "belief",
                "source": {"type": "system", "id": "file", "authority": 1.0},
            }
            if self.db.stage_write(self.tx[actor], {}, [row]) != [row["memory_id"]]:
                raise RuntimeError("missing staged write")

    def commit(self, actor: str, edits: Tree) -> dict[str, Any]:
        revocations = []
        if self.revoke:
            for path in edits:
                old = self.ids[actor].get(path)
                if old:
                    result = self.db.abort_memory(old, "explicit source correction")
                    if result["status"] != "revoked":
                        raise RuntimeError(f"revocation failed: {old}")
                    revocations.append(result["rolled_back_ids"])
        return {
            **self.db.validate_and_commit(self.tx[actor]),
            "revocations": revocations,
        }


def matches(safe: bool, status: str, before: Tree, after: Tree, edits: Tree) -> bool:
    if safe:
        return status == "committed" and after == {**before, **edits}
    return status in ("aborted", "reopened") and after == before


def run_order(
    case: str, method: str, order: str, manager: Any = None
) -> dict[str, Any]:
    state = tests.SEEDS[case].copy()
    if method not in METHODS or Counter(order) != Counter("aaabbb"):
        raise ValueError("unknown policy or invalid order")
    slots = (
        None if method == "ROCC" else Slots(manager, state, method == "MemTX+revoke")
    )
    mail = Mailboxes()
    drafts, reads, events = {}, {}, []
    for index, actor in enumerate(order):
        phase = order[:index].count(actor)
        who = tests.TASKS.index(actor)
        if phase == 0:
            session = Reads(slots.read(actor) if slots else state.copy())
            drafts[actor] = tests.observe(session, case, who)
            reads[actor] = session.paths
            for name in sorted(session.paths):
                mail.read(actor, name)
        elif phase == 1:
            if slots:
                slots.stage(actor, drafts[actor], reads[actor])
        else:
            before, writes = state, drafts[actor]
            if slots:
                result = slots.commit(actor, writes)
                state = slots.visible()
            elif actor in mail.pending:
                result = {"status": "reopened"}
            else:
                result = {
                    "status": "committed",
                    "notify": mail.publish(actor, set(writes)),
                }
                state = {**before, **writes}
            safe = tests.valid(case, who, {**before, **writes})
            events.append(
                {
                    "actor": actor,
                    "before": before,
                    "writes": writes,
                    "after": state,
                    "reads": sorted(reads[actor]),
                    "decision": result,
                    "safe": safe,
                    "ok": matches(safe, result["status"], before, state, writes),
                }
            )
    return {
        "case": case,
        "method": method,
        "order": order,
        "commits": events,
        "pass": all(event["ok"] for event in events),
    }


def rocc_signals(trace: paper_replay.Schedule) -> dict[str, Any]:
    mail = Mailboxes()
    staged: dict[str, set[str]] = {"C": set(), "P": set()}
    deliveries = {}
    for actor, op, path in trace.actions():
        if op == "read":
            mail.read(actor, path)
        elif op == "stage":
            staged[actor].add(path)
        elif op == "commit":
            deliveries[actor] = mail.publish(actor, staged[actor])
    if "".join(deliveries) != ("PC" if trace.during else "CP"):
        raise ValueError(f"wrong commit order for {trace.key}")
    if trace.during:
        reference = paper_replay.rocc(trace)
        if bool(deliveries["P"]) != json.loads(reference.detail)["repaired"]:
            raise ValueError("disagreement with the original active-reader model")
    return {
        "case": trace.key,
        "order": trace.order,
        "window": trace.window,
        "recipients": deliveries["P"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baselines", type=Path, required=True)
    parser.add_argument("--asyncodebench", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    pin = consistency.checkout(args.baselines, "memtx", False)
    sys.path.insert(0, str((args.baselines / "memtx/src").resolve()))
    from memtx.memtx_manager import MemTXManager

    rows = []
    for case in tests.SEEDS:
        for positions in combinations(range(6), 3):
            order = "".join("a" if i in positions else "b" for i in range(6))
            for method in METHODS:
                rows.append(
                    run_order(
                        case,
                        method,
                        order,
                        None if method == "ROCC" else MemTXManager(),
                    )
                )
    signals = [
        rocc_signals(s) for s in paper_replay.paper_schedules(args.asyncodebench, False)
    ]
    report = {
        "git": git_state(),
        "memtx": pin,
        "rocc_model": consistency.COAGENT,
        "driver_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "dataset": paper_replay.REVISION,
        "litmus": rows,
        "rocc": signals,
    }
    args.out.parent.mkdir(exist_ok=True, parents=True)
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=1, sort_keys=True)
        stream.write("\n")
    print(Counter((r["case"], r["method"], r["pass"]) for r in rows))
    print(Counter((r["window"], bool(r["recipients"])) for r in signals))


if __name__ == "__main__":
    main()
