"""Versioned offline comparison of transaction, memory and view checks.

Run ``python3 -B -m bench.consistency --fetch`` or supply verified checkouts
with ``--baselines DIR``. No model calls or writes to the paper's results.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from rtxn import notes
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import Environment, bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF
from scripts.record import git_state, machine

from .common import ROOT
from .xfile import _write_pass_checks

VERSION = "consistency-v1"
PINS = {
    "memtx": ("lxy1134/MEMTX_", "4e1124ccd5fd384857463020e3497aa73ec93be6"),
    "dune": ("makexine/DUNE", "ddc0a424ca7f9f033dbc471b5a1cba5f0eb96b18"),
}
COAGENT = "https://arxiv.org/abs/2606.15376v2"


@dataclass(frozen=True)
class Result:
    suite: str
    case: str
    method: str
    evidence: str
    expected: str
    observed: str
    detail: str = ""


@dataclass(frozen=True)
class Finish:
    commit_order: str
    fresh: bool
    repaired: bool
    waited: bool
    flagged: bool | None


@contextmanager
def workspace(seed: dict[str, str]) -> Iterator[Environment]:
    with tempfile.TemporaryDirectory(prefix="rtxn-comparison-") as tmp:
        checks = str(Path(tmp, "checks"))
        _write_pass_checks(checks, ("P", "C"))
        env = bootstrap(str(Path(tmp, "env")), seed, checks)
        try:
            yield env
        finally:
            env.store.close()


def contents(env: Environment) -> dict[str, str]:
    tree = env.repo.tree_map(env.repo.resolve(MAIN_REF))
    return {path: env.repo.get_blob(blob) for path, blob in tree.items()}


def publish(session: Session) -> None:
    result = session.commit()
    if result.status != "PUBLISHED":
        raise RuntimeError(result.render())


def rtxn_order(order: str) -> Finish:
    """Run both transactions with one cooperative repair if the gate detects staleness."""
    with workspace({"source": "v1", "AGENTS.md": "initial"}) as env:
        coordinator = Coordinator(env, REACTIVE)
        producer, consumer = (Session(env, coordinator, name) for name in "PC")
        commits = observed = ""
        repaired = fresh = False
        for i, actor in enumerate(order):
            step = order[:i].count(actor)
            if actor == "P":
                if step == 0:
                    producer.begin("P")
                elif step == 1:
                    producer.write("source", "v2")
                else:
                    publish(producer)
                    commits += "P"
            elif step == 0:
                consumer.begin("C")
                observed = consumer.read("source")
            elif step == 1:
                consumer.write("AGENTS.md", observed)
            else:
                result = consumer.commit()
                if result.status == "STALE":
                    consumer.refresh()
                    consumer.write("AGENTS.md", consumer.read("source"))
                    publish(consumer)
                    repaired = True
                elif result.status != "PUBLISHED":
                    raise RuntimeError(result.render())
                commits += "C"
                tree = contents(env)
                fresh = tree["source"] == tree["AGENTS.md"]
        flagged = any(note.path == "AGENTS.md" for note in notes.stale_notes(env))
        return Finish(commits, fresh, repaired, False, flagged)


def coagent(order: str, *, live: bool) -> Finish:
    """Paper model, not upstream code. One writer per object, no aborts, ideal repair.

    ROCC notifies on commit. MTPO orders the writer before trailing live readers
    at its first write (section 5.3). No ww conflicts or compensation in this trace.
    """
    committed = visible = "v1"
    observed = draft = commits = ""
    mailbox = ""
    waited = repaired = fresh = False
    for i, actor in enumerate(order):
        step = order[:i].count(actor)
        if actor == "P":
            if step == 0:
                continue
            if step == 1 and live or step == 2 and not live:
                visible = "v2"
                if observed and "C" not in commits:
                    mailbox = visible
            if step == 1:
                continue
            committed = visible
            commits += "P"
            if not waited:
                continue
        elif step == 0:
            observed = visible
            continue
        elif step == 1:
            draft = observed
            continue
        elif live and visible != committed:
            waited = True
            continue
        if mailbox:
            draft = mailbox
            repaired = True
        fresh = draft == committed
        commits += "C"
    return Finish(commits, fresh, repaired, waited, None)


def order_results() -> Iterator[Result]:
    for slots in itertools.combinations(range(6), 3):
        order = "".join("P" if i in slots else "C" for i in range(6))
        for method, evidence, result in (
            ("rtxn", "implementation", rtxn_order(order)),
            ("ROCC", "paper-model", coagent(order, live=False)),
            ("MTPO", "paper-model", coagent(order, live=True)),
        ):
            if result.commit_order not in ("PC", "CP"):
                raise RuntimeError(f"Incomplete schedule: {order}, {method}")
            yield Result(
                "commit",
                order,
                method,
                evidence,
                "fresh",
                "fresh" if result.fresh else "stale",
                json.dumps(asdict(result), sort_keys=True),
            )


def rtxn_chain(changed: str) -> list[dict[str, bool]]:
    """Register each direct edge once, without adding the transitive closure."""
    with workspace(dict.fromkeys(("root", "other", "view1", "view2", "view3"), "v1")) as env:
        for name, parent in (("view1", "root"), ("view2", "view1"), ("view3", "view2")):
            notes.record_note(env, name, [parent])
        if notes.stale_notes(env):
            raise RuntimeError("Unexpected stale view before source update")
        writer = Session(env, Coordinator(env, REACTIVE), "P")
        writer.begin("P")
        writer.write(changed, "v2")
        publish(writer)
        flagged = {n.path for n in notes.stale_notes(env)}
        return [{"stale": f"view{i}" in flagged} for i in (1, 2, 3)]


def chain_results(peers: dict[str, Any]) -> Iterator[Result]:
    for changed in ("root", "other"):
        expected = "stale" if changed == "root" else "current"
        for method, source in (
            ("rtxn", "implementation"),
            ("DUNE", "solver"),
            ("MemTX", "implementation"),
            ("MemTX+revoke", "explicit-revocation"),
        ):
            views = rtxn_chain(changed) if method == "rtxn" else peers[method][changed]
            if len(views) != 3:
                raise RuntimeError(f"Incomplete lineage result: {method}")
            for depth, signal in enumerate(views, 1):
                yield Result(
                    "lineage-change" if changed == "root" else "lineage-control",
                    f"{changed}/{depth}",
                    method,
                    source,
                    expected,
                    "stale" if signal["stale"] else "current",
                    json.dumps(signal, sort_keys=True),
                )


def slot(record: dict[str, Any]) -> tuple[str, str]:
    return record["entity"], record["attribute"]


def matches(expected: list[dict[str, Any]], view: list[dict[str, Any]]) -> bool:
    """All required slots must be present, with no conflicting active values."""
    return all(
        {json.dumps(r["value"], sort_keys=True) for r in view if slot(r) == slot(goal)}
        == {json.dumps(goal["value"], sort_keys=True)}
        for goal in expected
    )


def rtxn_memory(case: dict[str, Any], read_ids: list[str]) -> tuple[list[dict[str, Any]], str]:
    """Map one memory slot to one file and replay identical reads, writes and commit attempts."""
    initial = {r["memory_id"]: r for r in case["initial_memory"]}
    events = case["event_schedule"]
    writes = [r for e in events if e["op"] == "write_memory" for r in e["extracted_memory"]]
    keys = sorted({slot(r) for r in [*initial.values(), *writes]})
    paths = {key: f"slot{i}.json" for i, key in enumerate(keys)}
    seed = {paths[slot(r)]: json.dumps(r["value"]) for r in initial.values()}
    with workspace(seed) as env:
        coordinator = Coordinator(env, REACTIVE)
        reader = events[0]["agent"]
        agents: dict[str, Session] = {}
        decisions = []
        for event in events:
            actor, op = event["agent"], event["op"]
            name = "C" if actor == reader else "P"
            if name not in agents:
                agents[name] = Session(env, coordinator, name)
                agents[name].begin(name)
            session = agents[name]
            if op == "read_memory":
                for mid in read_ids:
                    session.read(paths[slot(initial[mid])])
            elif op == "write_memory":
                for r in event["extracted_memory"]:
                    session.write(paths[slot(r)], json.dumps(r["value"]))
            elif op == "commit":
                if len(session.writes()) != 1:
                    raise ValueError(f"Missing or ambiguous staged write in {case['case_id']}")
                result = session.commit()
                if result.status not in ("PUBLISHED", "STALE"):
                    raise RuntimeError(result.render())
                decisions.append(result.status)
            elif op != "tool_call":
                raise ValueError(f"Unsupported S2 operation: {op}")
        tree = contents(env)
        view = [
            {"entity": entity, "attribute": attr, "value": json.loads(tree[path])}
            for (entity, attr), path in paths.items()
            if path in tree
        ]
        return view, "/".join(decisions)


def memory_results(directory: Path, records: list[dict[str, Any]]) -> Iterator[Result]:
    # Released filenames do not always agree with the case_id in the trace.
    inputs = (
        json.loads(p.read_text(encoding="utf-8"))
        for p in (directory / "data/realworld_scenarios").glob("*.json")
    )
    cases = {c["case_id"]: c for c in inputs if c["scenario_type"] == "stale_late_write"}
    if not cases or len(records) != len(cases) or {r["id"] for r in records} != cases.keys():
        raise ValueError("MemTX S2 trace IDs do not match the released inputs")
    for record in records:
        name = record["id"]
        case = cases[name]
        view, decisions = rtxn_memory(case, record["read_ids"])
        expected = case["expected"]["committed_beliefs"]
        if not expected:
            raise ValueError(f"Invalid MemTX S2 case: {name}")
        suite = "S2-control" if record["variant"] == "control" else "S2-conflict"
        for method, source, actual, detail in (
            ("rtxn", "file-mapping", view, decisions),
            ("MemTX", "implementation", record["view"], "/".join(record["decisions"])),
        ):
            yield Result(
                suite,
                name,
                method,
                source,
                "correct",
                "correct" if matches(expected, actual) else "incorrect",
                detail,
            )


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "--no-pager", *args], cwd=path, text=True, timeout=120
    ).strip()


def checkout(root: Path, name: str, fetch: bool) -> dict[str, str]:
    repository, revision = PINS[name]
    path = root / name
    url = f"https://github.com/{repository}.git"
    if fetch:
        path.mkdir()
        git(path, "init", "-q")
        git(path, "fetch", "-q", "--depth=1", url, revision)
        git(path, "switch", "-q", "--detach", revision)
    if not (path / ".git").is_dir() or git(path, "rev-parse", "HEAD") != revision:
        raise ValueError(f"{name} needs a checkout at {revision}")
    if git(path, "status", "--porcelain", "--untracked-files=all", "--ignored"):
        raise ValueError(f"{name}: use a clean checkout")
    head = git(path, "ls-remote", url, "HEAD").split()[0] if fetch else "not queried"
    return {"repository": url, "revision": revision, "upstream_head": head}


def run_peer(root: Path, name: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="peer-") as tmp:
        adapter = Path(__file__).with_name("peer_adapters.py")
        env = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
        env.update(HOME=tmp, TMPDIR=tmp, USERPROFILE=tmp)
        raw = subprocess.check_output(
            [sys.executable, "-I", "-B", str(adapter), name, str(root / name)],
            text=True,
            timeout=120,
            cwd=tmp,
            env=env,
        )
    return json.loads(raw)


def source_snapshot() -> dict[str, bytes]:
    root = Path(ROOT)
    tracked = git(root, "ls-files", "rtxn/*.py", "bench/*.py", "scripts/record.py")
    paths = {*tracked.splitlines(), "bench/consistency.py", "bench/peer_adapters.py"}
    return {name: (root / name).read_bytes() for name in sorted(paths)}


def save(
    path: Path,
    rows: list[Result],
    manifest: dict[str, Any],
    sources: dict[str, bytes] | None = None,
) -> str:
    if not rows or len({(r.suite, r.case, r.method) for r in rows}) != len(rows):
        raise ValueError("Empty run or duplicate case")
    path.mkdir(parents=True, exist_ok=False)
    groups: dict[tuple[str, str, str], list[Result]] = defaultdict(list)
    with (path / "observations.csv").open("x", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=[*asdict(rows[0]), "pass"])
        writer.writeheader()
        for r in rows:
            writer.writerow({**asdict(r), "pass": int(r.observed == r.expected)})
            groups[r.suite, r.method, r.evidence].append(r)
    summary = ["suite | method | evidence | passed / checked", "---|---|---|---"]
    for (suite, method, evidence), group in sorted(groups.items()):
        passed = sum(r.expected == r.observed for r in group)
        summary.append(f"{suite} | {method} | {evidence} | {passed} / {len(group)}")
    report = "\n".join(summary) + "\n"
    (path / "summary.txt").write_text(report, encoding="utf-8")
    if sources:
        with ZipFile(path / "source.zip", "x", compression=ZIP_DEFLATED) as archive:
            for name, data in sources.items():
                archive.writestr(name, data)
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in path.iterdir()}
    (path / "manifest.json").write_text(
        json.dumps({**manifest, "sha256": hashes}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument(
        "--baselines", type=Path, help="Directory containing clean dune/ and memtx/"
    )
    sources.add_argument("--fetch", action="store_true", help="Fetch only the reviewed revisions")
    parser.add_argument("--out", type=Path, default=Path(ROOT, "build", "consistency"))
    args = parser.parse_args()
    if os.environ.get("RTXN_STORE"):
        parser.error("Unset RTXN_STORE; this suite uses isolated SQLite stores")
    run = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    revision = git_state()
    code = source_snapshot()
    with tempfile.TemporaryDirectory(prefix="peer-source-") as tmp:
        root = (args.baselines or Path(tmp)).resolve()
        versions = {name: checkout(root, name, args.fetch) for name in PINS}
        peers = {**run_peer(root, "memtx"), **run_peer(root, "dune")}
        rows = [
            *order_results(),
            *chain_results(peers),
            *memory_results(root / "memtx", peers["s2"]),
        ]
    if git_state()["commit"] != revision["commit"] or source_snapshot() != code:
        raise RuntimeError("Source changed during the run; refusing to publish mixed results")
    path = args.out / VERSION / run
    manifest = {
        "version": VERSION,
        "utc": run,
        "git": revision,
        "machine": machine(),
        "code": {name: hashlib.sha256(data).hexdigest() for name, data in code.items()},
        "peers": versions,
        "coagent_paper_model": COAGENT,
        "not_measured": ["CoAgent upstream implementation", "DRM-Bench QA", "LLM tokens", "speed"],
    }
    print(save(path, rows, manifest, code if revision["dirty"] else None))
    for name, pin in versions.items():
        if args.fetch and pin["revision"] != pin["upstream_head"]:
            print(f"Update available: {name} {pin['upstream_head']} (not executed).")
    print(f"Evidence: {path}")


if __name__ == "__main__":
    main()
