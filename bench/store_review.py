"""Repeated three-database supplement. Never writes the Figure 3 archive."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import chain, product
from pathlib import Path
from typing import Any, Iterator
from zipfile import ZIP_DEFLATED, ZipFile

from bench import store_ablation as sa
from bench.common import ROOT, machine
from scripts.record import git_state

DATABASES = (sa.SQLITE, sa.PG, sa.NEO4J)
SEEDS = ("0", "1", "2")
WARMUP_SECONDS = 2.0
SECONDS = {"warmup": WARMUP_SECONDS, "windows": sa.SECONDS, "crashes": sa.CRASH_SECONDS}
SOURCES = ("bench/common.py", "bench/store_ablation.py", "bench/neo4j_store.py",
           "bench/store_review.py", "rtxn/pgstore.py", "scripts/record.py")
ARCHIVE = "observations.zip"
Row = dict[str, Any]


def plan(seed: str = "0", pg: str = "") -> sa.Plan:
    return sa.Plan(DATABASES, sa.AGENTS, sa.HISTORY, sa.SECONDS, sa.TRIALS, sa.CRASH_AGENTS,
                   sa.CRASH_SECONDS, sa.STUCK_SECONDS, sa.Workload(), seed, pg)


@dataclass(frozen=True)
class Case:
    backend: str
    seed: str
    agents: int
    history: int
    trial: int = -1
    crash: tuple[int, str, float] = (-1, "", 0.0)

    @property
    def suite(self) -> str:
        if self.trial >= 0:
            return "crashes"
        return "warmup" if self.seed == "warmup" else "windows"

    @property
    def name(self) -> str:
        key = f"{self.trial:02}" if self.trial >= 0 else f"{self.seed}-{self.agents}-{self.history}"
        return f"{self.suite}/{key}-{self.backend}.json"


def rotate(offset: int) -> tuple[str, ...]:
    i = offset % len(DATABASES)
    return DATABASES[i:] + DATABASES[:i]


def schedule() -> Iterator[Case]:
    for rep, seed in enumerate(SEEDS):
        for index, (history, agents) in enumerate(product(sa.HISTORY, sa.AGENTS)):
            for backend in rotate(rep + index):
                yield Case(backend, seed, agents, history)
    for trial, crash in enumerate(sa.crash_schedule(plan())):
        for backend in rotate(trial):
            yield Case(backend, "0", sa.CRASH_AGENTS, 0, trial, crash)


def all_cases() -> Iterator[Case]:
    return chain((Case(b, "warmup", 4, 0) for b in DATABASES), schedule())


def clean_hit(row: Row) -> bool:
    checks = (*sa.CRASH_COUNTS, "errors", "hung", "torn_reads", "bad_clients", "ack_mismatches")
    return (row["hit"] == row["killed"] == row["rolled_back"] == 1
            and row["outcome"] == "recovered" and all(row[k] == 0 for k in checks))


def capture(case: Case, root: str, pg: str) -> Row:
    p = plan(case.seed, pg)
    doc = sa.prefill_doc(p.workload, case.history, p.seed)
    seconds = SECONDS[case.suite]
    key = f"crash-{case.trial}" if case.trial >= 0 else f"{case.agents}-{case.history}"
    location, _, run, logs = sa.run_once(p, case.backend, root, doc, case.agents, seconds,
                                         key, case.crash)
    try:
        if case.trial >= 0:
            state, probe = sa.probe(case.backend, location, p.workload, p.stuck_seconds)
        else:
            state, probe = sa.load_store(case.backend, location, p.workload.paths), None
    finally:
        sa.drop_store(case.backend, location)
    # Driver error messages can contain connection details. Keep all events and timestamps.
    for records in logs.values():
        for event in records:
            event.pop("msg", None)
    return {"run": asdict(run), "logs": logs, "state": state, "probe": asdict(probe) if probe else None,
            "seconds": seconds, "load1": sa._load1()}


def history_matches(case: Case, state: sa.Doc) -> bool:
    original = sa.prefill_doc(sa.Workload(), case.history, case.seed)
    if len(state["pubs"]) < case.history:
        return False
    for seq, txn, bases in original["pubs"]:
        actual = state["pubs"][seq - 1]
        if (actual[:2] != [seq, txn] or sorted(actual[2]) != sorted(bases)
                or state["txns"].get(txn) != original["txns"][txn]
                or sorted(state["reads"].get(txn, [])) != sorted(original["reads"][txn])):
            return False
    return True


def ack_mismatches(logs: sa.Logs, state: sa.Doc) -> int:
    stored = {(seq, txn): bases for seq, txn, bases in state["pubs"]}
    mismatches = 0
    for records in logs.values():
        requests = {r["txn"]: sorted(r["w"]) for r in records if r["e"] == "c"}
        for event in records:
            if event["e"] == "ack":
                txn, bases = event["txn"], event["bases"]
                if (requests.get(txn) != sorted(p for p, _ in bases)
                        or sorted(stored.get((event["seq"], txn), [])) != sorted(bases)):
                    mismatches += 1
    return mismatches


def rollback(row: Row, logs: sa.Logs, state: sa.Doc | None) -> int | str:
    if not row["hit"] or state is None:
        return ""
    events = [r for r in logs[row["victim"]] if r["e"] == "crash"]
    txn = events[0]["txn"]
    return int(len(events) == 1 and state["txns"].get(txn, [])[:2] == [row["victim"], "A"]
               and all(publisher != txn for _, publisher, _ in state["pubs"]))


def score(case: Case, raw: Row) -> Row:
    run, logs, state = sa.Run(**raw["run"]), raw["logs"], raw["state"]
    clients = {f"a{i}" for i in range(case.agents)}
    if raw["seconds"] != SECONDS[case.suite] or set(logs) != clients or set(run.exits) != clients:
        raise ValueError(f"wrong window or client population: {case.name}")
    if run.kill_code not in (-9, 9) or run.killed != list(run.exits.values()).count(run.kill_code):
        raise ValueError(f"inconsistent exits: {case.name}")
    if case.trial >= 0:
        probe = sa.Probe(**raw["probe"])
        row = sa.crash_result(case.backend, case.trial, case.crash, run, logs, state,
                              probe.outcome(sa.STUCK_SECONDS))
        row["probe_ms"] = (probe.ack_ns - probe.start_ns) / 1e6 if probe.ack_ns else ""
        row["rolled_back"] = rollback(row, logs, state)
    else:
        row = {"backend": case.backend, "agents": case.agents, "history": case.history,
               "seed": case.seed, "seconds": raw["seconds"]}
        row.update(sa.measure(logs, run.start, raw["seconds"]))
        row.update(sa.verify(logs, state))
        row["history_ok"] = int(state is not None and history_matches(case, state))
    victim = row.get("victim") if row.get("hit") else None
    row["bad_clients"] = sum(not logs[a] or run.exits[a] != (run.kill_code if a == victim else 0)
                             for a in clients)
    row["ack_mismatches"] = ack_mismatches(logs, state) if state is not None else ""
    row.update({"hung": run.hung, "killed": run.killed, "torn_reads": run.torn,
                "start": run.start, "load1": raw["load1"]})
    if case.trial >= 0:
        row["clean_hit"] = int(clean_hit(row))
    return row


def tables(rows: dict[str, list[Row]]) -> dict[str, bytes]:
    files = {}
    for suite, entries in rows.items():
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=list(entries[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(entries)
        files[suite + ".csv"] = stream.getvalue().encode()
    return files


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_timeout(graph: Row) -> None:
    if graph.get("db.lock.acquisition.timeout") not in (f"{sa.BUSY_S:g}s", f"{sa.BUSY_S * 1000:g}ms"):
        raise ValueError("set Neo4j db.lock.acquisition.timeout=5s to match both SQL clients")


def settings(pg: str, root: str) -> Row:
    import psycopg
    from bench.neo4j_store import driver

    with psycopg.connect(pg) as conn:
        sql = dict(conn.execute("""
            SELECT name, current_setting(name) FROM pg_settings WHERE name IN
            ('fsync','synchronous_commit','full_page_writes','shared_buffers','max_connections')
        """).fetchall())
    with driver() as db, db.session(database="neo4j") as session:
        graph = dict(session.run("""
            SHOW SETTINGS YIELD name, value WHERE name IN [
              'db.lock.acquisition.timeout', 'server.memory.heap.initial_size',
              'server.memory.heap.max_size', 'server.memory.pagecache.size',
              'db.tx_log.rotation.retention_policy', 'db.tx_log.rotation.size'
            ] RETURN name, value
        """).values())
    check_timeout(graph)
    conn = sqlite3.connect(Path(root) / "settings.db", timeout=sa.BUSY_S)
    try:
        sqlite = {"journal_mode": conn.execute("PRAGMA journal_mode=WAL").fetchone()[0],
                  "synchronous": conn.execute("PRAGMA synchronous").fetchone()[0],
                  "busy_timeout": conn.execute("PRAGMA busy_timeout").fetchone()[0]}
    finally:
        conn.close()
    return {sa.PG: sql, sa.NEO4J: graph, sa.SQLITE: sqlite}


def configuration() -> Row:
    public = {k: v for k, v in asdict(plan()).items() if k != "pg"}
    return {"seeds": list(SEEDS), "warmup_seconds": WARMUP_SECONDS,
            "plan": json.loads(json.dumps(public))}


def check_manifest(manifest: Row) -> None:
    if any(manifest.get(k) != v for k, v in configuration().items()):
        raise ValueError("configuration differs from the scheduled experiment")
    check_timeout(manifest["settings"][sa.NEO4J])
    git = manifest["git"]
    if git["dirty"] or not re.fullmatch("[0-9a-f]{40}", git["commit"]):
        raise ValueError("missing clean source revision")
    for name in SOURCES:
        source = subprocess.check_output(["git", "show", f"{git['commit']}:{name}"], cwd=ROOT)
        if hashlib.sha256(source).hexdigest() != manifest["code"][name]:
            raise ValueError(f"incorrect source hash for {name}")


def run(path: Path) -> None:
    pg = os.environ.get("PG_URL", "")
    if not pg.startswith(("postgresql://", "postgres://")):
        raise SystemExit("set PG_URL to a PostgreSQL scratch database")
    git = git_state()
    if git["dirty"] or not git["commit"]:
        raise SystemExit("record measurements from a clean Git checkout")
    stamp = datetime.now(timezone.utc)
    source = {name: digest(Path(ROOT) / name) for name in SOURCES}
    manifest = {
        "started_utc": stamp.isoformat(), "git": git, "code": source, "machine": machine(),
        "engines": {b: sa.engine(b, pg) for b in DATABASES},
        **configuration(),
    }
    path.mkdir(parents=True, exist_ok=False)
    rows: dict[str, list[Row]] = {}
    with tempfile.TemporaryDirectory(prefix="rtxn-review-") as root:
        manifest["settings"] = settings(pg, root)
        with ZipFile(path / ARCHIVE, "x", ZIP_DEFLATED) as archive:
            for case in all_cases():
                raw = capture(case, root, pg)
                archive.writestr(case.name, json.dumps(raw, separators=(",", ":")))
                row = score(case, raw)
                rows.setdefault(case.suite, []).append(row)
                print(case.name, row.get("commits_s", row.get("outcome")),
                      "errors", row["errors"], flush=True)
    outputs = tables(rows)
    for name, data in outputs.items():
        (path / name).write_bytes(data)
    manifest["sha256"] = {name: digest(path / name) for name in (*outputs, ARCHIVE)}
    manifest["finished_utc"] = datetime.now(timezone.utc).isoformat()
    (path / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def audit(path: Path) -> dict[str, list[Row]]:
    """Rebuild each CSV from the independent logs and final database snapshots."""
    manifest = json.loads((path / "manifest.json").read_bytes())
    check_manifest(manifest)
    rows: dict[str, list[Row]] = {}
    with ZipFile(path / ARCHIVE) as archive:
        if archive.namelist() != [case.name for case in all_cases()]:
            raise ValueError("missing, duplicated or reordered trials")
        for case in all_cases():
            row = score(case, json.loads(archive.read(case.name)))
            rows.setdefault(case.suite, []).append(row)
    for name, data in tables(rows).items():
        if data != (path / name).read_bytes():
            raise ValueError(f"{name} differs from rescored events")
    names = (ARCHIVE, "windows.csv", "crashes.csv", "warmup.csv")
    if manifest["sha256"] != {name: digest(path / name) for name in names}:
        raise ValueError("measurement file hash mismatch")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="new run directory (must not exist)")
    mode.add_argument("--audit", type=Path, help="recheck an existing run offline")
    args = parser.parse_args()
    if args.audit:
        print({k: len(v) for k, v in audit(args.audit).items()})
    else:
        run(args.out)


if __name__ == "__main__":
    main()
