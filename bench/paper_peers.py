"""Isolated native adapters for the file-contract replay. No outcomes or answer keys as input."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def dune(sources: list[str], outputs: list[str]) -> dict[str, Any]:
    """A committed derivation followed by one atomic replacement of its input files."""
    from dune.state_graph import run_hlmrf_inference

    def node(name: str) -> dict[str, Any]:
        return {
            "node_id": name,
            "confidence": 1.0,
            "source_type": "internal" if name.startswith("view/") else "user",
        }

    def edge(child: str, parent: str, kind: str) -> dict[str, Any]:
        return {
            "src_node_id": child,
            "dst_node_id": parent,
            "relation_type": kind,
            "confidence": 1.0,
        }

    views = [f"view/{p}" for p in outputs]
    old = [f"old/{p}" for p in sources]
    new = [f"new/{p}" for p in sources]
    nodes = [node(name) for name in [*old, *views, "unrelated"]]
    edges = [edge(v, p, "depends_on") for v in views for p in old]
    first = run_hlmrf_inference({"nodes": nodes, "edges": edges}, dependency_weight=12.0)
    prior = {n["node_id"]: n for n in first["nodes"]}
    if not first["trace"]["converged"] or not all(prior[v]["state_valid"] for v in views + old):
        raise RuntimeError("DUNE: initial graph is not valid")
    graph = {
        "nodes": nodes + [node(name) for name in new],
        "edges": edges + [edge(a, b, "supersedes") for a, b in zip(new, old)],
    }
    second = run_hlmrf_inference(graph, dependency_weight=12.0, warm_start_states=prior)
    after = {n["node_id"]: n for n in second["nodes"]}
    if not second["trace"]["converged"] or any(after[p]["state_valid"] for p in old):
        raise RuntimeError("DUNE: supersession did not converge or take effect")
    if not all(after[p]["state_valid"] for p in [*new, "unrelated"]):
        raise RuntimeError("DUNE: invalid new source or disconnected control")
    return {
        "invalid": [v for v in views if not after[v]["state_valid"]],
        "currentness": [after[v]["state_current_prob"] for v in views],
    }


class MemoryRun:
    """One MemTX manager and one belief slot per path, with real reads and staged writes."""

    def __init__(self, sources: list[str], outputs: list[str], revoke: bool) -> None:
        from memtx.memtx_manager import MemTXManager

        self.manager = MemTXManager()
        self.sources = sources
        self.outputs = outputs
        self.revoke = revoke
        self.tx: dict[str, str] = {}
        self.reads: dict[str, dict[str, str]] = {}
        self.staged: dict[str, list[str]] = {}
        self.decisions: list[dict[str, Any]] = []
        self.begin("seed")
        for path in sources + outputs:
            self.stage("seed", path)
        if self.finish("seed") != "committed":
            raise RuntimeError("MemTX: initialization failed")

    def begin(self, actor: str) -> None:
        self.tx[actor] = self.manager.begin_tx(actor, actor, "high")
        self.reads[actor] = {}
        self.staged[actor] = []

    def read(self, actor: str, path: str) -> None:
        found = self.manager.retrieve(
            self.tx[actor], path, {}, "read", top_k=len(self.sources) + len(self.outputs)
        )
        matches = [r for r in found if r["attribute"] == path]
        if len(matches) != 1:
            raise RuntimeError(f"MemTX: missing or ambiguous read of {path}")
        self.reads[actor][path] = matches[0]["memory_id"]

    def stage(self, actor: str, path: str) -> None:
        parents = []
        value = "v0" if path in self.sources else "init"
        if actor == "P":
            value = "v1"
        elif actor in ("C", "retry"):
            parents = [self.reads[actor][p] for p in self.sources]
            value = "v1" if all(mid.startswith("P/") for mid in parents) else "v0"
        record = {
            "entity": "repository",
            "attribute": path,
            "memory_id": f"{actor}/{path}",
            "value": value,
            "node_type": "summary" if parents else "belief",
            "derived_from": parents,
            "source": {"type": "system", "id": "file", "authority": 1.0},
        }
        staged = self.manager.stage_write(self.tx[actor], {}, [record])
        if staged != [record["memory_id"]]:
            raise RuntimeError("MemTX: staged record does not match request")
        self.staged[actor].extend(staged)

    def finish(self, actor: str) -> str:
        paths = self.sources if actor == "P" else self.outputs
        if actor == "seed":
            paths = self.sources + self.outputs
        elif len(self.reads[actor]) != len(self.sources) + (
            0 if actor == "P" else len(self.outputs)
        ):
            raise RuntimeError("MemTX: incomplete read set")
        if self.staged[actor] != [f"{actor}/{path}" for path in paths]:
            raise RuntimeError("MemTX: incomplete output set")
        if actor == "P" and self.revoke:
            for mid in self.reads["P"].values():
                if (
                    self.manager.abort_memory(mid, "explicit source correction")["status"]
                    != "revoked"
                ):
                    raise RuntimeError("MemTX: revocation failed")
        answer = self.manager.validate_and_commit(self.tx[actor])
        decided = answer["committed_ids"] + answer["aborted_ids"]
        if sorted(decided) != sorted(self.staged[actor]) or answer["status"] == "error":
            raise RuntimeError("MemTX: incomplete commit decision")
        self.decisions.append({"actor": actor, **answer})
        return str(answer["status"])

    def visible(self) -> dict[str, str]:
        active = self.manager.current_belief_view({}, "evaluation")
        view = {r["attribute"]: r["value"] for r in active}
        if len(view) != len(active):
            raise RuntimeError("MemTX: multiple active versions of a slot")
        return view

    def run(self, actions: list[list[str]]) -> dict[str, Any]:
        at_finish: list[str | None] = []
        for actor, op, path in actions:
            if op == "begin":
                self.begin(actor)
            elif op == "read":
                self.read(actor, path)
            elif op == "stage":
                self.stage(actor, path)
            elif op == "commit":
                status = self.finish(actor)
                if actor == "P":
                    if status != "committed":
                        raise RuntimeError("MemTX: source replacement failed")
                    continue
                if status == "aborted":
                    self.begin("retry")
                    for name in self.sources + self.outputs:
                        self.read("retry", name)
                    for name in self.outputs:
                        self.stage("retry", name)
                    self.finish("retry")
                active = self.visible()
                at_finish = [active.get(name) for name in self.outputs]
            else:
                raise ValueError(f"Unexpected operation: {op}")
        final = self.visible()
        if any(final.get(path) != "v1" for path in self.sources) or not at_finish:
            raise RuntimeError("MemTX: incomplete replay")
        return {
            "reads": self.reads,
            "decisions": self.decisions[1:],
            "at_finish": at_finish,
            "hidden": [p for p in self.outputs if p not in final],
        }


def main() -> None:
    name, checkout = sys.argv[1:]
    if name not in ("memtx", "dune"):
        raise ValueError(name)
    path = Path(checkout)
    sys.path.insert(0, str(path / "src" if name == "memtx" else path))
    results = {}
    for case, spec in json.load(sys.stdin).items():
        sources, outputs = spec["sources"], spec["outputs"]
        if name == "dune":
            results[case] = dune(sources, outputs)
        else:
            results[case] = {
                label: MemoryRun(sources, outputs, revoke).run(spec["actions"])
                for label, revoke in (("MemTX", False), ("MemTX+revoke", True))
            }
    print(json.dumps(results, allow_nan=False))


if __name__ == "__main__":
    main()
