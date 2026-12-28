"""Run the pinned external libraries in a separate Python process, without rtxn imports."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any


def dune_chain(changed: str) -> list[dict[str, Any]]:
    from dune.state_graph import run_hlmrf_inference

    def node(name: str) -> dict[str, Any]:
        return {
            "node_id": name,
            "confidence": 1.0,
            "source_type": "internal" if name.startswith("view") else "user",
        }

    def edge(src: str, dst: str, kind: str) -> dict[str, Any]:
        return {
            "src_node_id": src,
            "dst_node_id": dst,
            "relation_type": kind,
            "confidence": 1.0,
        }

    views = ["view1", "view2", "view3"]
    nodes = [node(name) for name in ["root", "other", *views]]
    edges = [edge(child, parent, "depends_on") for child, parent in zip(views, ["root", *views])]
    # Use the published snapshot CLI's dependency weight, not the library fallback.
    first = run_hlmrf_inference({"nodes": nodes, "edges": edges}, dependency_weight=12.0)
    prior = {n["node_id"]: n for n in first["nodes"]}
    if not first["trace"]["converged"] or not all(n["state_valid"] for n in prior.values()):
        raise RuntimeError("DUNE: invalid initial graph")
    second = run_hlmrf_inference(
        {"nodes": [*nodes, node("new")], "edges": [*edges, edge("new", changed, "supersedes")]},
        dependency_weight=12.0,
        warm_start_states=prior,
    )
    after = {n["node_id"]: n for n in second["nodes"]}
    if not second["trace"]["converged"] or after[changed]["state_valid"]:
        raise RuntimeError("DUNE: supersession did not converge or take effect")
    return [
        {"stale": not after[name]["state_valid"], "currentness": after[name]["state_current_prob"]}
        for name in views
    ]


def memtx_chain(changed: str, revoke: bool) -> list[dict[str, Any]]:
    from memtx.memtx_manager import MemTXManager

    manager = MemTXManager()

    def commit(name: str, slot: str, parent: str | None = None) -> None:
        tx = manager.begin_tx(name, "writer", "high")
        record = {
            "memory_id": name,
            "entity": "experiment",
            "attribute": slot,
            "value": "v2" if name == "new" else "v1",
            "source": {"type": "system", "id": "experiment", "authority": 1.0},
            "node_type": "summary" if parent else "belief",
            "derived_from": [parent] if parent else [],
        }
        manager.stage_write(tx, {}, [record])
        result = manager.validate_and_commit(tx)
        if result["status"] != "committed":
            raise RuntimeError(f"MemTX failed to store {name}: {result['status']}")

    def visible() -> set[str]:
        return {r["memory_id"] for r in manager.current_belief_view({}, "evaluation")}

    commit("root", "root")
    commit("other", "other")
    views = ["view1", "view2", "view3"]
    for child, parent in zip(views, ["root", *views]):
        commit(child, child, parent)
    if not set(views).issubset(visible()):
        raise RuntimeError("MemTX: missing initial views")
    if revoke and manager.abort_memory(changed, "source correction")["status"] != "revoked":
        raise RuntimeError("MemTX: explicit source revocation failed")
    commit("new", changed)
    after = visible()
    if changed in after or "new" not in after:
        raise RuntimeError("MemTX: source not replaced")
    return [{"stale": name not in after} for name in views]


def validate_s2_trace(events: list[dict[str, Any]]) -> None:
    """A correct final value alone cannot distinguish an abort from a skipped write."""
    steps = [event for event in events if event["operation"] != "tool_call"]
    if [event["operation"] for event in steps] != [
        "read_memory",
        "write_memory",
        "commit",
        "write_memory",
        "commit",
    ]:
        raise ValueError("Incomplete S2 operation sequence")
    read, first, first_commit, late, late_commit = steps
    if not read["read_set"] or read["tx_id"] != late["tx_id"] or first["tx_id"] == late["tx_id"]:
        raise ValueError("Invalid S2 reader transaction")
    for write, commit in ((first, first_commit), (late, late_commit)):
        if len(write["write_set"]) != 1 or write["tx_id"] != commit["tx_id"]:
            raise ValueError("S2 commit without its scheduled write")
        if commit["commit_decision"] not in ("committed", "aborted"):
            raise ValueError("Invalid S2 commit decision")


def memtx_cases(root: Path) -> list[dict[str, Any]]:
    from memtx.memtx_manager import MemTXManager
    from mock_tools import MockToolEnvironment
    from scenario_loader import load_all_scenarios
    from scripted_runner import run_scenario
    from trace_logger import TraceLogger

    cases = load_all_scenarios(str(root / "data" / "realworld_scenarios"))
    selected = sorted(
        (c for c in cases if c.scenario_type == "stale_late_write"), key=lambda c: c.case_id
    )
    if len(selected) != 15 or sum(c.variant == "control" for c in selected) != 5:
        raise RuntimeError("MemTX S2 corpus changed; review the benchmark version")
    records = []
    for case in selected:
        manager = MemTXManager()
        with tempfile.TemporaryDirectory() as tmp:
            with TraceLogger(tmp, case.case_id) as log:
                result = run_scenario(case, manager, "memtx", MockToolEnvironment(), log)
            events = [json.loads(line) for line in Path(log.events_path).read_text().splitlines()]
        validate_s2_trace(events)
        decisions = [e["commit_decision"] for e in events if e["operation"] == "commit"]
        view = manager.current_belief_view(
            {"role": "evaluator", "permissions": ["all"]}, "evaluation"
        )
        records.append(
            {
                "id": case.case_id,
                "read_ids": events[0]["read_set"],
                "variant": case.variant,
                "native_success": result.task_success,
                "decisions": decisions,
                "view": [{k: r[k] for k in ("entity", "attribute", "value")} for r in view],
            }
        )
    return records


def main() -> None:
    name, directory = sys.argv[1:]
    root = Path(directory)
    updates = ("root", "other")
    output: dict[str, Any]
    if name == "dune":
        sys.path.insert(0, str(root))
        output = {"DUNE": {key: dune_chain(key) for key in updates}}
    elif name == "memtx":
        sys.path.insert(0, str(root / "src"))
        output = {
            "MemTX": {key: memtx_chain(key, False) for key in updates},
            "MemTX+revoke": {key: memtx_chain(key, True) for key in updates},
            "s2": memtx_cases(root),
        }
    else:
        raise ValueError(f"Unknown peer: {name}")
    print(json.dumps(output, allow_nan=False))


if __name__ == "__main__":
    main()
