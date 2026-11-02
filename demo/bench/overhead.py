"""Benchmarks A and B: gateway overhead vs repository size; publication fan-out.

    cd demo && python3 -B -m bench.overhead [--quick]

A  For repositories of 1k-64k files, one transaction begins, reads 50 files,
   runs 2 searches, writes 2 files and commits. Its dependencies are checked
   against an unpublished commit that rewrites 10 files, with the reference
   (full) and the incremental (delta) strategy; both must agree.
B  N active transactions (20 point reads + 1 search each) are registered; one
   publication rewrites 10 files. We time finding, validating and notifying
   the affected transactions, inside a rolled-back transaction so that every
   repetition starts from the same state.
"""
from __future__ import annotations

import argparse
import random
import shutil
import sqlite3
from typing import Dict, List, Sequence, Tuple

from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.deps import DELTA, FULL, DependencyTracker, StaleDep
from rtxn.env import Environment
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.store import Store

from . import synth
from .common import TimedValidator, median, scratch, timed, write_csv, write_machine

CHANGED = 10
READS = 50
READS_PER_TXN = 20
Row = Dict[str, object]


def _key(deps: Sequence[StaleDep]) -> List[Tuple[str, str, str]]:
    return sorted((d.kind, d.target, d.new_value) for d in deps)


def _ms(seconds: float) -> float:
    return seconds * 1e3


# ------------------------------------------------------------- benchmark A
def _one_transaction(env: Environment, coordinator: Coordinator, files: int, rep: int,
                     changed: List[int], rng: random.Random,
                     validations: TimedValidator) -> Row:
    session = Session(env, coordinator, f"r{rep}")
    _, begin_s = timed(lambda: session.begin("x"))
    workspace = session.workspace
    others = rng.sample(range(files), READS)
    reads = changed[:2] + [i for i in others if i not in changed][:READS - 2]
    read_s = [timed(lambda p=synth.path_of(i): session.read(p))[1] for i in reads]
    patterns = (synth.pattern_of(changed[0] + 1), synth.pattern_of(changed[0] + 7))
    search_s = [timed(lambda q=q: session.search(q))[1] for q in patterns]
    write_s = [timed(lambda k=k: session.write(f"bench/r{rep}_{k}.py", f"x = {k}\n"))[1]
               for k in range(2)]
    candidate = synth.change(env.repo, env.repo.resolve(MAIN_REF), changed)
    conn = env.store.conn
    full, full_s = timed(lambda: DependencyTracker(env.repo, FULL).stale(
        conn, session.txn, candidate))
    delta, delta_s = timed(lambda: DependencyTracker(env.repo, DELTA).stale(
        conn, session.txn, candidate))
    if _key(full) != _key(delta) or len(delta) != 3:
        raise AssertionError(f"full {_key(full)} != delta {_key(delta)} (expected 3)")
    validations.seconds.clear()
    outcome, commit_s = timed(session.commit)
    if outcome.status != "PUBLISHED":
        raise AssertionError(outcome.render())
    git(["worktree", "remove", "--force", workspace], cwd=env.staging)
    return {"rep": rep, "begin_ms": _ms(begin_s), "read_ms": _ms(median(read_s)),
            "search_ms": _ms(median(search_s)), "write_ms": _ms(median(write_s)),
            "stale_full_ms": _ms(full_s), "stale_delta_ms": _ms(delta_s),
            "commit_ms": _ms(commit_s), "validate_ms": _ms(sum(validations.seconds)),
            "stale_deps": len(delta)}


def repo_size(files: int, reps: int) -> List[Row]:
    root = scratch(f"rtxn-a{files}-")
    try:
        env, build_s = timed(lambda: synth.build(root, files))
        coordinator = Coordinator(env, REACTIVE)
        validations = TimedValidator(env.validator)
        rng = random.Random(files)
        changed = synth.spread(files, CHANGED)
        rows = [_one_transaction(env, coordinator, files, rep, changed, rng, validations)
                for rep in range(reps)]
        env.store.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    for row in rows:
        row.update(files=files, build_s=build_s)
    return rows


# ------------------------------------------------------------- benchmark B
def _register(store: Store, repo: Repo, s0: str, count: int, files: int,
              rng: random.Random) -> None:
    """``count`` active transactions at S0 with random point reads and one search."""
    tree = repo.tree_map(s0)
    results = {j: "\n".join(repo.grep(s0, synth.pattern_of(j)))
               for j in range(synth.PATTERNS)}
    with store.tx() as c:
        for t in range(count):
            txn = f"t{t:05d}"
            c.execute("INSERT INTO txn(id, agent, task, snapshot, state, workspace) "
                      "VALUES (?, 'sim', 'x', ?, 'ACTIVE', '-')", (txn, s0))
            paths = [synth.path_of(i) for i in rng.sample(range(files), READS_PER_TXN)]
            c.executemany("INSERT INTO read_set(txn, path, blob) VALUES (?,?,?)",
                          [(txn, p, tree[p]) for p in paths])
            j = rng.randrange(synth.PATTERNS)
            c.execute("INSERT INTO predicate_read(txn, pattern, result) VALUES (?,?,?)",
                      (txn, synth.pattern_of(j), results[j]))


def _publish_effects(conn: sqlite3.Connection, tracker: DependencyTracker,
                     old: str, new: str) -> Tuple[int, Dict[str, List[Tuple[str, str, str]]]]:
    """What ``Coordinator.finalize`` does for dependents after a publication."""
    candidates = tracker.affected(conn, old, new)
    notified = {}
    for txn in candidates:
        fresh = tracker.notify(conn, txn, new, tracker.stale(conn, txn, new))
        if fresh:
            conn.execute("UPDATE txn SET state='REPAIR' WHERE id=?", (txn,))
            notified[txn] = _key(fresh)
    return len(candidates), notified


def fanout(files: int, sizes: Sequence[int], reps: int) -> List[Row]:
    root = scratch("rtxn-b-")
    rows: List[Row] = []
    try:
        env = synth.build(root, files)
        s0 = env.repo.resolve(MAIN_REF)
        s1 = synth.change(env.repo, s0, synth.spread(files, CHANGED))
        for count in sizes:
            store = Store(f"{root}/fanout{count}.db")
            _register(store, env.repo, s0, count, files, random.Random(count))
            expected = None
            for rep in range(reps):
                for strategy in (FULL, DELTA):
                    tracker = DependencyTracker(env.repo, strategy)  # cold caches
                    store.conn.execute("BEGIN IMMEDIATE")
                    try:
                        (candidates, notified), seconds = timed(
                            lambda: _publish_effects(store.conn, tracker, s0, s1))
                    finally:
                        store.conn.execute("ROLLBACK")
                    if expected is None:
                        expected = notified
                    elif notified != expected:
                        raise AssertionError(f"{strategy}: notifications differ (N={count})")
                    rows.append({"txns": count, "strategy": strategy, "rep": rep,
                                 "ms": _ms(seconds), "candidates": candidates,
                                 "notified": len(notified)})
            store.close()
        env.store.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return rows


# ----------------------------------------------------------------- driver
A_FIELDS = ("files", "rep", "build_s", "begin_ms", "read_ms", "search_ms", "write_ms",
            "stale_full_ms", "stale_delta_ms", "commit_ms", "validate_ms", "stale_deps")
A_METRICS = A_FIELDS[3:-1]


def _summary_a(rows: List[Row]) -> List[Row]:
    out = []
    for files in sorted({r["files"] for r in rows}):
        group = [r for r in rows if r["files"] == files]
        out.append({"files": files, **{m: median([r[m] for r in group]) for m in A_METRICS}})
    return out


def _summary_b(rows: List[Row]) -> List[Row]:
    out = []
    for count in sorted({r["txns"] for r in rows}):
        row: Row = {"txns": count}
        for strategy in (FULL, DELTA):
            group = [r for r in rows if r["txns"] == count and r["strategy"] == strategy]
            row[f"{strategy}_ms"] = median([r["ms"] for r in group])
            row[f"{strategy}_candidates"] = group[0]["candidates"]
            row["notified"] = group[0]["notified"]  # equal for both (asserted)
        out.append(row)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="small sizes (smoke test)")
    args = parser.parse_args()
    sizes = (1000, 4000) if args.quick else (1000, 4000, 16000, 64000)
    txns = (10, 100) if args.quick else (10, 100, 1000, 10000)
    reps = 2 if args.quick else 5
    suffix = "_quick" if args.quick else ""
    a_rows = [row for files in sizes for row in repo_size(files, reps)]
    write_csv(f"overhead_repo_size_raw{suffix}.csv", a_rows, A_FIELDS)
    summary_a = _summary_a(a_rows)
    write_csv(f"overhead_repo_size{suffix}.csv", summary_a, ("files",) + A_METRICS)
    b_rows = fanout(4000, txns, 2 if args.quick else 3)
    write_csv(f"overhead_fanout_raw{suffix}.csv", b_rows,
              ("txns", "strategy", "rep", "ms", "candidates", "notified"))
    summary_b = _summary_b(b_rows)
    write_csv(f"overhead_fanout{suffix}.csv", summary_b,
              ("txns", "full_ms", "delta_ms", "full_candidates", "delta_candidates",
               "notified"))
    write_machine(f"machine{suffix}.csv")
    for row in summary_a + summary_b:
        print(", ".join(f"{k}={v:.3g}" if isinstance(v, float) else f"{k}={v}"
                        for k, v in row.items()))


if __name__ == "__main__":
    main()
