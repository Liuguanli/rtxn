"""Store ablation: one commit protocol over database and file metadata stores.

Why keep rtxn's transaction metadata in a database rather than in files?  This
benchmark runs the SAME logical commit protocol over several metadata stores
from many closed-loop agent processes and checks the outcome against ground
truth kept outside the store (every client's own append-only log).

Usage (from the repository root)::

    uv run --no-project --python 3.12 python -B -m bench.store_ablation --quick
    uv run --no-project --python 3.12 python -B -m bench.store_ablation
    uv run --no-project --python 3.12 --with 'psycopg[binary]==3.2.13' \\
        python -B -m bench.store_ablation --pg "$PG_URL"

``--quick`` is a smoke run (< 60 s) that prints and writes nothing; a full run
writes ``results/store_ablation.csv`` (one row per backend, agents N and
prefilled history H), ``results/store_ablation_crash.csv`` (one row per
backend) and ``results/store_ablation_crash_trials.csv`` (one row per trial).
``--pg URL`` adds the ``pg`` backend (psycopg 3 is imported lazily).
Use ``--quick --backends neo4j`` for the optional graph adapter and
``python -m bench.store_review`` for its separate repeated measurements.

Protocol (identical for every backend).  State: per-path current version
and last-writer seq; transactions (agent, ACTIVE/DONE/ABORTED, snapshot =
last seq at begin); read sets (txn, path, version read); publications (seq,
txn, paths written with their base versions); notifications (txn notified,
publication seq, path).  Every agent is an OS process (spawn) that loops:
``begin`` registers an ACTIVE transaction; ``read`` records R paths, one
store call each, drawn from P paths with a hot set (each draw is one of the
HOT hottest paths with probability HOT_SHARE, else uniform); the agent thinks
uniform(0, THINK) ms before every read and before the commit; ``commit``
writes W paths in ONE atomic step: (a) stale check -- every recorded read
version equals the current version and no written path changed after the
snapshot, else the transaction is ABORTED; (b) bump the written versions;
(c) append the publication with seq = last seq + 1; (d) notify every OTHER
ACTIVE transaction that recorded a read of a written path; (e) mark the
transaction DONE and return ACK(seq).  Clients log every call (begin, read,
commit request, ACK/abort, error) with time.time_ns() stamps to their own
JSONL file, one os.write per record.

Backends:

* ``sqlite``: SQLite in WAL mode, 5 s busy timeout, one BEGIN IMMEDIATE
  transaction per call, as ``rtxn.store``; tables keyed and indexed on
  read_set(path) and txn(state).
* ``pg``: the same schema on PostgreSQL; every call is one transaction that
  first takes a transaction-scoped advisory lock, as ``rtxn.pgstore``
  (lock_timeout 5 s).
* ``neo4j`` (opt-in only): native version, read, publication and notification
  edges; a write lock on a per-run head serializes each call.
* ``json-nolock``: one JSON file holding the whole state; every call is a
  read-modify-write with no lock (a naive script); a read that fails to
  parse is retried 20 times, 1 ms apart (``torn_reads``).
* ``json-lockfile``: the same file guarded by a lock file created with
  O_CREAT|O_EXCL (like git's index.lock), retried every ~1 ms and removed
  after the call; the JSON is rewritten in place.  Nothing breaks a stale
  lock (as git, which asks a human to remove index.lock).
* ``json-flock``: fcntl.flock(LOCK_EX) around the read-modify-write; the JSON
  is rewritten in place (truncate + write).
* ``json-atomic``: flock + write a temporary file + fsync + os.replace +
  fsync of the directory: the correctly engineered file store.
* ``per-agent``: each agent appends its own records (begin, reads, commit
  with its publication and the notifications it creates, abort) to its own
  JSONL file with O_APPEND and no global lock; the state is the merge of all
  files, which every call rescans incrementally; the stale check and
  seq = max seq + 1 use that merged view.

The JSON stores keep the full state (all transactions, read sets,
publications and notifications), as rtxn's database keeps its history, and
are written in two chunks with a flush between them, so a crash can land
mid-write.  A history of H committed transactions (R reads each, no
notifications) is prefilled directly.

Invariants, from the client logs and the final store:

* ``lost_acked``: ACKed commits whose publication is not in the final store.
* ``dup_seq``: accepted publications (in the store or ACKed) that share a
  seq, counted beyond the first.
* ``order_violations``: ACKed pairs where X was ACKed before Y began (real
  time) but seq(X) >= seq(Y).
* ``lost_updates``: write-write races (two accepted publications of one path
  from the same base version, counted beyond the first) plus stale accepts
  (an ACKed commit that recorded a read of version v although an accepted
  publication ordered before it -- by seq, or ACKed before the commit was
  sent -- had already overwritten version v or a later one).
* ``missed_notifications``: an ACKed publication P in the store overwrote
  version b of path p; a transaction T of another agent recorded a read of
  p at a version <= b before P's ACK and sent its commit after P's ACK (or
  never), so T was ACTIVE when P committed; the store has no notification
  (T, P, p).  ``notes_expected`` counts such pairs.
* ``corrupt``: the final store cannot be loaded (e.g., a JSON decode error).
  The store-based checks above are then blank and the ACK-based ones use the
  ACKs alone.
* ``partial``: half-applied commits visible in the store: a publication whose
  transaction is not DONE, a DONE transaction without a publication, a path
  whose current version or last seq disagrees with its publications, a
  notification without its publication, or a publication that overwrote a
  version read by a still-ACTIVE transaction without notifying it.

Cost: commits/s (ACKs), store calls/s, abort rate, p50/p95 commit latency
(ACK or abort) and p50 read latency (ms), over calls that start and end
within the measured window of SECONDS.

Crash trials (H = 0): N agents run for a few seconds; one random agent
SIGKILLs itself at a crash point inside a commit that passed the stale check:
``checked`` (just after the check), ``bumped`` (after the versions were bumped,
before the publication), ``half`` (files: after the first chunk of the state
file or commit record; SQL: after the publication rows, before the
notifications) or ``final`` (files: after the whole write, before unlock or
rename; SQL: before COMMIT).  For the JSON stores ``checked`` and ``bumped``
are in memory, before anything is written.  A fresh process then loads the
store (invariants) and tries to commit within STUCK seconds: ``recovered``
if it gets an ACK, ``stuck`` if a lock blocks it, ``probe_failed`` otherwise
(e.g., an unreadable store).  Only process crashes are injected; power loss
is not.
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import multiprocessing as mp
import os
import queue
import random
import shutil
import signal
import sqlite3
import sys
import time
import traceback
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import (Any, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional,
                    Sequence, Set, Tuple)

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from bench.common import Busy, StoreError, machine, scratch, write_csv

SQLITE, PG, NEO4J = "sqlite", "pg", "neo4j"
NOLOCK, LOCKFILE, FLOCK, ATOMIC = "json-nolock", "json-lockfile", "json-flock", "json-atomic"
PER_AGENT = "per-agent"
JSON_BACKENDS = (NOLOCK, LOCKFILE, FLOCK, ATOMIC)
FILE_BACKENDS = JSON_BACKENDS + (PER_AGENT,)
BACKENDS = (SQLITE, PG) + FILE_BACKENDS
OPTIONAL = (NEO4J,)
POINTS = ("checked", "bumped", "half", "final")

AGENTS = (1, 4, 16, 64)
HISTORY = (0, 10000)
SECONDS = 5.0
TRIALS = 20
CRASH_AGENTS = 8
CRASH_SECONDS = 2.0
STUCK_SECONDS = 5.0
TORN_RETRIES = 20
BUSY_S = 5.0
ERROR_PAUSE_S = 0.01
START_DELAY_S = 0.2
READY_S = 300.0
GRACE_S = 30.0
INF = float("inf")
KILL_CODE = -signal.SIGKILL if hasattr(signal, "SIGKILL") else 9

Doc = Dict[str, Any]
Hook = Callable[[str], None]
Commit = Optional[Tuple[int, List[List[int]]]]
Logs = Dict[str, List[Dict[str, Any]]]


class Corrupt(StoreError):
    """The store's state cannot be parsed."""


class Stopped(Exception):
    """The run's deadline passed while waiting for a lock file."""


@dataclass(frozen=True)
class Workload:
    paths: int = 1000
    reads: int = 8
    writes: int = 2
    think_ms: float = 2.0
    hot: int = 20
    hot_share: float = 0.2

    def draw(self, rng: random.Random, k: int) -> List[int]:
        chosen: List[int] = []
        while len(chosen) < k:
            hot = rng.random() < self.hot_share
            path = rng.randrange(self.hot if hot else self.paths)
            if path not in chosen:
                chosen.append(path)
        return chosen

    def think(self, rng: random.Random) -> None:
        if self.think_ms > 0:
            time.sleep(rng.uniform(0.0, self.think_ms) / 1000)


def no_hook(point: str) -> None:
    return None


DOC_KEYS = ("seq", "versions", "txns", "reads", "pubs", "notes")


def empty_doc(paths: int) -> Doc:
    return {"seq": 0, "versions": [[0, 0] for _ in range(paths)], "txns": {},
            "reads": {}, "pubs": [], "notes": []}


def check_doc(doc: Any) -> Doc:
    if not isinstance(doc, dict) or any(key not in doc for key in DOC_KEYS):
        raise Corrupt("state is not a store document")
    return doc


def doc_begin(doc: Doc, txn: str, agent: str) -> None:
    doc["txns"][txn] = [agent, "A", doc["seq"]]


def doc_read(doc: Doc, txn: str, path: int) -> int:
    version = doc["versions"][path][0]
    doc["reads"].setdefault(txn, []).append([path, version])
    return version


def doc_commit(doc: Doc, txn: str, writes: Sequence[int], hook: Hook) -> Commit:
    entry = doc["txns"].get(txn)
    if entry is None or entry[1] != "A":
        raise StoreError(f"transaction {txn} is not active")
    versions = doc["versions"]
    reads = doc["reads"].get(txn, [])
    if any(versions[p][0] != v for p, v in reads) or any(versions[p][1] > entry[2] for p in writes):
        entry[1] = "X"
        return None
    hook("checked")
    seq = doc["seq"] + 1
    bases = [[p, versions[p][0]] for p in writes]
    for p in writes:
        versions[p] = [versions[p][0] + 1, seq]
    hook("bumped")
    doc["seq"] = seq
    doc["pubs"].append([seq, txn, bases])
    doc["notes"].extend(_doc_notes(doc, txn, seq, writes))
    entry[1] = "D"
    return seq, bases


def _doc_notes(doc: Doc, txn: str, seq: int, writes: Sequence[int]) -> List[List[Any]]:
    written = set(writes)
    return [[other, seq, p] for other, entry in doc["txns"].items()
            if entry[1] == "A" and other != txn
            for p, _ in doc["reads"].get(other, []) if p in written]


def prefill_doc(workload: Workload, history: int, seed: str) -> Doc:
    """H committed transactions with R reads each, built directly (O(H))."""
    rng = random.Random(f"{seed}-history")
    doc = empty_doc(workload.paths)
    versions = doc["versions"]
    for k in range(history):
        txn, seq = f"h.{k}", doc["seq"] + 1
        doc["txns"][txn] = ["h", "D", doc["seq"]]
        doc["reads"][txn] = [[p, versions[p][0]] for p in workload.draw(rng, workload.reads)]
        writes = workload.draw(rng, workload.writes)
        doc["pubs"].append([seq, txn, [[p, versions[p][0]] for p in writes]])
        for p in writes:
            versions[p] = [versions[p][0] + 1, seq]
        doc["seq"] = seq
    return doc


SCHEMA = """
CREATE TABLE item (path INTEGER PRIMARY KEY, version INTEGER NOT NULL, seq INTEGER NOT NULL);
CREATE TABLE txn (id TEXT PRIMARY KEY, agent TEXT NOT NULL, state TEXT NOT NULL,
                  snap INTEGER NOT NULL);
CREATE TABLE read_set (txn TEXT NOT NULL, path INTEGER NOT NULL, version INTEGER NOT NULL,
                       PRIMARY KEY (txn, path));
CREATE TABLE publication (seq INTEGER PRIMARY KEY, txn TEXT NOT NULL);
CREATE TABLE pub_path (seq INTEGER NOT NULL, path INTEGER NOT NULL, base INTEGER NOT NULL,
                       PRIMARY KEY (seq, path));
CREATE TABLE notification (txn TEXT NOT NULL, seq INTEGER NOT NULL, path INTEGER NOT NULL,
                           PRIMARY KEY (txn, seq, path));
CREATE INDEX read_set_path ON read_set (path);
CREATE INDEX txn_state ON txn (state);
"""
TABLES = ("item", "txn", "read_set", "publication", "pub_path", "notification")


def doc_rows(doc: Doc) -> Iterator[Tuple[str, List[Tuple[Any, ...]]]]:
    yield "item", [(p, v, s) for p, (v, s) in enumerate(doc["versions"])]
    yield "txn", [(t, a, s, n) for t, (a, s, n) in doc["txns"].items()]
    yield "read_set", [(t, p, v) for t, rows in doc["reads"].items() for p, v in rows]
    yield "publication", [(s, t) for s, t, _ in doc["pubs"]]
    yield "pub_path", [(s, p, b) for s, _, bases in doc["pubs"] for p, b in bases]
    yield "notification", [(t, s, p) for t, s, p in doc["notes"]]


def load_sql(conn: Any) -> Doc:
    def rows(sql: str) -> List[Any]:
        return conn.execute(sql).fetchall()
    doc = empty_doc(0)
    doc["versions"] = [[v, s] for _, v, s in rows("SELECT path, version, seq FROM item ORDER BY path")]
    doc["txns"] = {t: [a, s, n] for t, a, s, n in rows("SELECT id, agent, state, snap FROM txn")}
    for t, p, v in rows("SELECT txn, path, version FROM read_set"):
        doc["reads"].setdefault(t, []).append([p, v])
    bases: Dict[int, List[List[int]]] = defaultdict(list)
    for s, p, b in rows("SELECT seq, path, base FROM pub_path ORDER BY seq, path"):
        bases[s].append([p, b])
    doc["pubs"] = [[s, t, bases.get(s, [])] for s, t in rows("SELECT seq, txn FROM publication ORDER BY seq")]
    doc["notes"] = [[t, s, p] for t, s, p in rows("SELECT txn, seq, path FROM notification")]
    doc["seq"] = max((pub[0] for pub in doc["pubs"]), default=0)
    return doc


class SqlClient:
    """One agent's connection; every call is one serialized transaction."""

    def __init__(self, location: str, agent: str, hook: Hook) -> None:
        self.location, self.agent, self.hook = location, agent, hook
        self.deadline = INF
        self.torn = 0
        self.conn = self.connect()

    def connect(self) -> Any:
        raise NotImplementedError

    def atomic(self, body: Callable[[], Any]) -> Any:
        raise NotImplementedError

    def sql(self, text: str) -> str:
        return text

    def run(self, text: str, params: Sequence[Any] = ()) -> Any:
        return self.conn.execute(self.sql(text), tuple(params))

    def one(self, text: str, params: Sequence[Any] = ()) -> Any:
        return self.run(text, params).fetchone()

    def many(self, text: str, rows: Sequence[Sequence[Any]]) -> None:
        self.conn.cursor().executemany(self.sql(text), rows)

    def begin(self, txn: str) -> None:
        def body() -> None:
            snap = self.one("SELECT COALESCE(MAX(seq), 0) FROM publication")[0]
            self.run("INSERT INTO txn (id, agent, state, snap) VALUES (?, ?, 'A', ?)",
                     (txn, self.agent, snap))
        self.atomic(body)

    def read(self, txn: str, path: int) -> int:
        def body() -> int:
            version = self.one("SELECT version FROM item WHERE path = ?", (path,))[0]
            self.run("INSERT INTO read_set (txn, path, version) VALUES (?, ?, ?) ON CONFLICT "
                     "(txn, path) DO UPDATE SET version = excluded.version", (txn, path, version))
            return int(version)
        return self.atomic(body)

    def commit(self, txn: str, writes: Sequence[int]) -> Commit:
        return self.atomic(lambda: self._commit(txn, list(writes)))

    def _stale(self, txn: str, snap: int, items: Dict[int, Tuple[int, int]]) -> bool:
        changed = self.one("SELECT COUNT(*) FROM read_set r JOIN item i ON i.path = r.path "
                           "WHERE r.txn = ? AND i.version <> r.version", (txn,))[0]
        return bool(changed) or any(seq > snap for _, seq in items.values())

    def _commit(self, txn: str, writes: List[int]) -> Commit:
        row = self.one("SELECT state, snap FROM txn WHERE id = ?", (txn,))
        if row is None or row[0] != "A":
            raise StoreError(f"transaction {txn} is not active")
        marks = ", ".join("?" * len(writes))
        items = {p: (v, s) for p, v, s in self.run(
            f"SELECT path, version, seq FROM item WHERE path IN ({marks})", writes).fetchall()}
        if self._stale(txn, row[1], items):
            self.run("UPDATE txn SET state = 'X' WHERE id = ?", (txn,))
            return None
        self.hook("checked")
        seq = self.one("SELECT COALESCE(MAX(seq), 0) FROM publication")[0] + 1
        bases = [[p, int(items[p][0])] for p in writes]
        self.many("UPDATE item SET version = version + 1, seq = ? WHERE path = ?",
                  [(seq, p) for p in writes])
        self.hook("bumped")
        self.run("INSERT INTO publication (seq, txn) VALUES (?, ?)", (seq, txn))
        self.many("INSERT INTO pub_path (seq, path, base) VALUES (?, ?, ?)",
                  [(seq, p, b) for p, b in bases])
        self.hook("half")
        self.run("INSERT INTO notification (txn, seq, path) SELECT r.txn, ?, r.path FROM txn t "
                 f"JOIN read_set r ON r.txn = t.id WHERE t.state = 'A' AND t.id <> ? "
                 f"AND r.path IN ({marks})", [seq, txn] + writes)
        self.run("UPDATE txn SET state = 'D' WHERE id = ?", (txn,))
        self.hook("final")
        return int(seq), bases


class SqliteClient(SqlClient):
    """SQLite in WAL mode; BEGIN IMMEDIATE serializes writers (as rtxn.store)."""

    def connect(self) -> Any:
        conn = sqlite3.connect(sqlite_file(self.location), isolation_level=None, timeout=BUSY_S)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def atomic(self, body: Callable[[], Any]) -> Any:
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            result = body()
            self.conn.execute("COMMIT")
            return result
        except sqlite3.Error as error:
            self._rollback()
            text = str(error)
            busy = isinstance(error, sqlite3.OperationalError) and ("locked" in text or "busy" in text)
            raise (Busy if busy else StoreError)(text) from error
        except BaseException:
            self._rollback()
            raise

    def _rollback(self) -> None:
        if self.conn.in_transaction:
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def _psycopg() -> Any:
    import psycopg
    return psycopg


def pg_lock_key(url: str) -> int:
    digest = hashlib.blake2b(url.encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


class PgClient(SqlClient):
    """PostgreSQL; a transaction-scoped advisory lock serializes writers (as rtxn.pgstore)."""

    def connect(self) -> Any:
        conn = _psycopg().connect(self.location, autocommit=True)
        conn.execute(f"SET lock_timeout = '{int(BUSY_S * 1000)}ms'")
        self.key = pg_lock_key(self.location)
        return conn

    def sql(self, text: str) -> str:
        return text.replace("?", "%s")

    def atomic(self, body: Callable[[], Any]) -> Any:
        psycopg = _psycopg()
        try:
            with self.conn.transaction():
                self.conn.execute("SELECT pg_advisory_xact_lock(%s)", (self.key,))
                return body()
        except (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled) as error:
            raise Busy(str(error)) from error
        except psycopg.Error as error:
            raise StoreError(str(error)) from error


def sqlite_file(location: str) -> str:
    return os.path.join(location, "store.db")


def create_sqlite(location: str, doc: Doc) -> str:
    os.makedirs(location, exist_ok=True)
    conn = sqlite3.connect(sqlite_file(location), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        conn.execute("BEGIN")
        for table, rows in doc_rows(doc):
            if rows:
                marks = ", ".join("?" * len(rows[0]))
                conn.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
        conn.execute("COMMIT")
        conn.execute("ANALYZE")
    finally:
        conn.close()
    return location


def create_pg(base: str, doc: Doc) -> str:
    from rtxn.pgstore import create_schema
    url = create_schema(base)
    with _psycopg().connect(url, autocommit=True) as conn:
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        with conn.transaction():
            for table, rows in doc_rows(doc):
                with conn.cursor().copy(f"COPY {table} FROM STDIN") as copy:
                    for row in rows:
                        copy.write_row(row)
        conn.execute("ANALYZE")
    return url


class JsonClient:
    """The whole state in one JSON file; every call is a locked read-modify-write."""

    def __init__(self, backend: str, location: str, agent: str, hook: Hook) -> None:
        self.backend, self.location, self.agent, self.hook = backend, location, agent, hook
        self.deadline = INF
        self.torn = 0
        self.state = os.path.join(location, "state.json")
        self.lock_path = os.path.join(location, "state.json.lock")
        self.lock_fd = -1
        if backend in (FLOCK, ATOMIC):
            self.lock_fd = os.open(
                os.path.join(location, "state.flock"),
                os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0),
                0o644,
            )

    def begin(self, txn: str) -> None:
        self.change(lambda doc: doc_begin(doc, txn, self.agent))

    def read(self, txn: str, path: int) -> int:
        return self.change(lambda doc: doc_read(doc, txn, path))

    def commit(self, txn: str, writes: Sequence[int]) -> Commit:
        return self.change(lambda doc: doc_commit(doc, txn, writes, self.hook), commit=True)

    def change(self, body: Callable[[Doc], Any], commit: bool = False) -> Any:
        with self.locked():
            doc = self.load()
            try:
                result = body(doc)
            except (KeyError, IndexError, TypeError, ValueError) as error:
                raise Corrupt(f"bad state: {error!r}") from error
            self.write(doc, self.hook if commit and result is not None else no_hook)
            return result

    @contextmanager
    def locked(self) -> Iterator[None]:
        if self.backend == LOCKFILE:
            self.acquire_lock_file()
            try:
                yield
            finally:
                os.unlink(self.lock_path)
        elif self.lock_fd >= 0:
            if os.name == "nt":
                while True:
                    try:
                        os.lseek(self.lock_fd, 0, os.SEEK_SET)
                        msvcrt.locking(self.lock_fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.005)
                try:
                    yield
                finally:
                    try:
                        os.lseek(self.lock_fd, 0, os.SEEK_SET)
                        msvcrt.locking(self.lock_fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                fcntl.flock(self.lock_fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
        else:
            yield

    def close(self) -> None:
        if self.lock_fd >= 0:
            try:
                os.close(self.lock_fd)
            except OSError:
                pass
            self.lock_fd = -1

    def acquire_lock_file(self) -> None:
        while True:
            try:
                os.close(os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
                return
            except FileExistsError:
                if time.time() > self.deadline:
                    raise Stopped("the lock file is still held at the deadline") from None
                time.sleep(random.uniform(0.0005, 0.0015))

    def load(self) -> Doc:
        attempts = TORN_RETRIES if self.backend == NOLOCK else 1
        last: Optional[BaseException] = None
        for attempt in range(attempts):
            try:
                with open(self.state, "rb") as handle:
                    return check_doc(json.loads(handle.read()))
            except (ValueError, OSError, Corrupt) as error:
                last = error
            if attempt + 1 < attempts:
                self.torn += 1
                time.sleep(0.001)
        raise Corrupt(f"unreadable state: {last!r}")

    def write(self, doc: Doc, hook: Hook) -> None:
        data = json.dumps(doc, separators=(",", ":")).encode()
        target = self.state + ".tmp" if self.backend == ATOMIC else self.state
        with open(target, "wb") as handle:
            handle.write(data[:len(data) // 2])
            handle.flush()
            hook("half")
            handle.write(data[len(data) // 2:])
            handle.flush()
            if self.backend == ATOMIC:
                os.fsync(handle.fileno())
        hook("final")
        if self.backend == ATOMIC:
            os.replace(target, self.state)
            sync_dir(self.location)


def sync_dir(path: str) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load_json(location: str) -> Doc:
    try:
        with open(os.path.join(location, "state.json"), "rb") as handle:
            return check_doc(json.loads(handle.read()))
    except (ValueError, OSError) as error:
        raise Corrupt(f"unreadable state: {error!r}") from error


def dumps_line(record: List[Any]) -> bytes:
    return (json.dumps(record, separators=(",", ":")) + "\n").encode()


class AgentView:
    """Incremental merge of every agent's append-only file."""

    def __init__(self, folder: str, paths: int) -> None:
        self.folder = folder
        self.files: Dict[str, List[Any]] = {}
        self.base = [-1] * paths
        self.last = [0] * paths
        self.seq = 0
        self.snaps: Dict[str, int] = {}
        self.active: Dict[str, List[Tuple[int, int]]] = {}
        self.readers: Dict[int, Set[str]] = defaultdict(set)

    def refresh(self) -> None:
        for name in sorted(os.listdir(self.folder)):
            if name.endswith(".jsonl"):
                self.scan(name)

    def scan(self, name: str) -> None:
        entry = self.files.get(name)
        if entry is None:
            rflags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            entry = self.files[name] = [os.open(os.path.join(self.folder, name), rflags), 0, b""]
        fd, offset, tail = entry
        size = os.fstat(fd).st_size
        if size <= offset:
            return
        if hasattr(os, "pread"):
            chunk = os.pread(fd, size - offset, offset)
        else:
            os.lseek(fd, offset, os.SEEK_SET)
            chunk = os.read(fd, size - offset)
        lines = (tail + chunk).split(b"\n")
        entry[1], entry[2] = size, lines.pop()
        for line in lines:
            try:
                self.apply(json.loads(line))
            except (ValueError, KeyError, IndexError, TypeError) as error:
                raise Corrupt(f"bad record in {name}: {error!r}") from error

    def apply(self, record: List[Any]) -> None:
        kind, txn = record[0], record[1]
        if kind == "b":
            self.snaps[txn], self.active[txn] = record[2], []
        elif kind == "r":
            self.active.setdefault(txn, []).append((record[2], record[3]))
            self.readers[record[2]].add(txn)
        elif kind == "c":
            for p, b in record[3]:
                self.base[p], self.last[p] = max(self.base[p], b), max(self.last[p], record[2])
            self.seq = max(self.seq, record[2])
            self.finish(txn)
        elif kind == "a":
            self.finish(txn)

    def finish(self, txn: str) -> None:
        for p, _ in self.active.pop(txn, []):
            self.readers[p].discard(txn)
        self.snaps.pop(txn, None)


class AgentClient:
    """Appends to its own JSONL file; reads the merge of every agent's file."""

    def __init__(self, location: str, agent: str, hook: Hook, paths: int) -> None:
        folder = os.path.join(location, "agents")
        self.hook = hook
        self.deadline = INF
        self.torn = 0
        self.fd = os.open(
            os.path.join(folder, f"{agent}.jsonl"),
            os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0),
            0o644,
        )
        self.view = AgentView(folder, paths)
        self.view.refresh()

    def append(self, record: List[Any]) -> None:
        os.write(self.fd, dumps_line(record))

    def begin(self, txn: str) -> None:
        self.view.refresh()
        self.append(["b", txn, self.view.seq])

    def read(self, txn: str, path: int) -> int:
        self.view.refresh()
        version = self.view.base[path] + 1
        self.append(["r", txn, path, version])
        return version

    def commit(self, txn: str, writes: Sequence[int]) -> Commit:
        view = self.view
        view.refresh()
        if txn not in view.snaps:
            raise StoreError(f"transaction {txn} is not active")
        reads = view.active.get(txn, [])
        if (any(view.base[p] + 1 != v for p, v in reads)
                or any(view.last[p] > view.snaps[txn] for p in writes)):
            self.append(["a", txn])
            return None
        self.hook("checked")
        seq = view.seq + 1
        bases = [[p, view.base[p] + 1] for p in writes]
        self.hook("bumped")
        notes = sorted([t, p] for p in writes for t in view.readers.get(p, ()) if t != txn)
        line = dumps_line(["c", txn, seq, bases, notes])
        os.write(self.fd, line[:len(line) // 2])
        self.hook("half")
        os.write(self.fd, line[len(line) // 2:])
        self.hook("final")
        return seq, bases


def agent_records(doc: Doc) -> Iterator[List[Any]]:
    for txn, (_, _, snap) in doc["txns"].items():
        yield ["b", txn, snap]
        for p, v in doc["reads"].get(txn, []):
            yield ["r", txn, p, v]
    for seq, txn, bases in doc["pubs"]:
        yield ["c", txn, seq, bases, []]


def create_agent_files(location: str, doc: Doc) -> str:
    folder = os.path.join(location, "agents")
    os.makedirs(folder, exist_ok=True)
    if doc["txns"]:
        with open(os.path.join(folder, "h.jsonl"), "wb") as handle:
            handle.write(b"".join(dumps_line(record) for record in agent_records(doc)))
    return location


def load_agents(location: str, paths: int) -> Doc:
    doc = empty_doc(paths)
    folder = os.path.join(location, "agents")
    try:
        for name in sorted(os.listdir(folder)):
            if name.endswith(".jsonl"):
                with open(os.path.join(folder, name), "rb") as handle:
                    lines = handle.read().split(b"\n")[:-1]
                for line in lines:
                    _apply_record(doc, json.loads(line), name[:-len(".jsonl")])
    except (ValueError, OSError, KeyError, IndexError, TypeError) as error:
        raise Corrupt(f"unreadable agent files: {error!r}") from error
    doc["pubs"].sort(key=lambda pub: pub[0])
    for seq, _, bases in doc["pubs"]:
        for p, b in bases:
            old = doc["versions"][p]
            doc["versions"][p] = [max(old[0], b + 1), max(old[1], seq)]
    doc["seq"] = max((pub[0] for pub in doc["pubs"]), default=0)
    return doc


def _apply_record(doc: Doc, record: List[Any], agent: str) -> None:
    kind, txn = record[0], record[1]
    if kind == "b":
        doc["txns"][txn] = [agent, "A", record[2]]
    elif kind == "r":
        doc["reads"].setdefault(txn, []).append([record[2], record[3]])
    elif kind == "c":
        doc["pubs"].append([record[2], txn, record[3]])
        doc["notes"].extend([t, record[2], p] for t, p in record[4])
        doc["txns"].setdefault(txn, [agent, "A", 0])[1] = "D"
    elif kind == "a":
        doc["txns"].setdefault(txn, [agent, "A", 0])[1] = "X"


def open_client(backend: str, location: str, agent: str, hook: Hook, workload: Workload) -> Any:
    if backend == SQLITE:
        return SqliteClient(location, agent, hook)
    if backend == PG:
        return PgClient(location, agent, hook)
    if backend == NEO4J:
        from bench.neo4j_store import GraphClient
        return GraphClient(location, agent, hook)
    if backend == PER_AGENT:
        return AgentClient(location, agent, hook, workload.paths)
    return JsonClient(backend, location, agent, hook)


def create_store(backend: str, location: str, doc: Doc, pg_url: str) -> str:
    if backend == SQLITE:
        return create_sqlite(location, doc)
    if backend == PG:
        return create_pg(pg_url, doc)
    if backend == NEO4J:
        from bench.neo4j_store import create_graph
        return create_graph(doc["seq"], doc_rows(doc))
    if backend == PER_AGENT:
        return create_agent_files(location, doc)
    os.makedirs(location, exist_ok=True)
    with open(os.path.join(location, "state.json"), "wb") as handle:
        handle.write(json.dumps(doc, separators=(",", ":")).encode())
    return location


def load_store(backend: str, location: str, paths: int) -> Optional[Doc]:
    """The final state, or None if the store cannot be read (corrupt)."""
    try:
        if backend == SQLITE:
            conn = sqlite3.connect(sqlite_file(location), isolation_level=None, timeout=BUSY_S)
            try:
                return load_sql(conn)
            finally:
                conn.close()
        if backend == PG:
            return load_pg(location)
        if backend == NEO4J:
            from bench.neo4j_store import load_graph
            return load_graph(location, paths)
        if backend == PER_AGENT:
            return load_agents(location, paths)
        return load_json(location)
    except (Corrupt, sqlite3.Error):
        return None


def load_pg(url: str) -> Optional[Doc]:
    psycopg = _psycopg()
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            return load_sql(conn)
    except psycopg.Error:
        return None


def store_kb(backend: str, location: str) -> float:
    if backend == NEO4J:
        return float("nan")  # The database files are shared by all run namespaces.
    if backend == PG:
        with _psycopg().connect(location, autocommit=True) as conn:
            size = conn.execute("SELECT COALESCE(SUM(pg_total_relation_size(c.oid)), 0) FROM pg_class c "
                                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                                "WHERE n.nspname = current_schema() AND c.relkind = 'r'").fetchone()[0]
        return int(size) / 1024
    total = 0
    for folder, _, names in os.walk(location):
        total += sum(os.path.getsize(os.path.join(folder, name)) for name in names
                     if not name.endswith((".lock", ".flock")))
    return total / 1024


def drop_store(backend: str, location: str) -> None:
    if backend == PG:
        from rtxn.pgstore import drop_schema
        drop_schema(location)
    elif backend == NEO4J:
        from bench.neo4j_store import drop_graph
        drop_graph(location)
    else:
        shutil.rmtree(location, ignore_errors=True)


def engine(backend: str, location: str) -> str:
    if backend == SQLITE:
        return f"SQLite {sqlite3.sqlite_version}"
    if backend == PG:
        from rtxn.pgstore import server_version
        return server_version(location)
    if backend == NEO4J:
        from bench.neo4j_store import server_version
        return server_version()
    return "files"


class Log:
    """The client's own ground-truth log, one os.write per JSON line."""

    def __init__(self, path: str) -> None:
        self.fd = os.open(
            path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o644
        )

    def write(self, **record: Any) -> None:
        os.write(self.fd, (json.dumps(record, separators=(",", ":")) + "\n").encode())


class Crash:
    """A hook that SIGKILLs this process at one crash point after time ``at``."""

    def __init__(self, point: str, log: Log) -> None:
        self.point, self.log = point, log
        self.at = INF
        self.txn = ""

    def __call__(self, point: str) -> None:
        if point == self.point and time.time() >= self.at:
            self.log.write(e="crash", txn=self.txn, point=point, t=time.time_ns())
            if hasattr(signal, "SIGKILL"):
                os.kill(os.getpid(), signal.SIGKILL)
            else:
                os._exit(9)


@dataclass(frozen=True)
class AgentSpec:
    backend: str
    location: str
    agent: str
    log: str
    workload: Workload
    seconds: float
    seed: str
    crash_point: str = ""
    crash_after: float = 0.0


def agent_main(spec: AgentSpec, start: Any, go: Any, out: Any) -> None:
    try:
        log = Log(spec.log)
        crash = Crash(spec.crash_point, log)
        client = open_client(spec.backend, spec.location, spec.agent, crash, spec.workload)
        out.put(("ready", spec.agent, ""))
        go.wait()
        time.sleep(max(0.0, start.value - time.time()))
        client.deadline = start.value + spec.seconds
        crash.at = start.value + spec.crash_after
        try:
            run_txns(client, spec, log, crash)
        finally:
            if spec.backend == NEO4J:
                client.close()
        out.put(("done", spec.agent, str(client.torn)))
    except BaseException:
        out.put(("error", spec.agent, traceback.format_exc()))


def run_txns(client: Any, spec: AgentSpec, log: Log, crash: Crash) -> None:
    rng = random.Random(spec.seed)
    k = 0
    while time.time() < client.deadline:
        txn = f"{spec.agent}.{k}"
        crash.txn, k = txn, k + 1
        try:
            one_txn(client, spec.workload, rng, log, txn)
        except Stopped:
            log.write(e="stop", txn=txn, t=time.time_ns())
            return
        except StoreError:
            time.sleep(ERROR_PAUSE_S)


def timed(log: Log, kind: str, txn: str, call: Callable[[], Any]) -> Tuple[Any, int, int]:
    t0 = time.time_ns()
    try:
        result = call()
    except StoreError as error:
        log.write(e="err", call=kind, txn=txn, t0=t0, t1=time.time_ns(), msg=str(error)[:200])
        raise
    return result, t0, time.time_ns()


def one_txn(client: Any, workload: Workload, rng: random.Random, log: Log, txn: str) -> None:
    reads, writes = workload.draw(rng, workload.reads), workload.draw(rng, workload.writes)
    _, t0, t1 = timed(log, "begin", txn, lambda: client.begin(txn))
    log.write(e="b", txn=txn, t0=t0, t1=t1)
    for path in reads:
        workload.think(rng)
        if time.time() >= client.deadline:
            return
        version, t0, t1 = timed(log, "read", txn, lambda: client.read(txn, path))
        log.write(e="r", txn=txn, p=path, v=version, t0=t0, t1=t1)
    workload.think(rng)
    if time.time() >= client.deadline:
        return
    log.write(e="c", txn=txn, w=writes, t0=time.time_ns())
    result, t0, t1 = timed(log, "commit", txn, lambda: client.commit(txn, writes))
    if result is None:
        log.write(e="x", txn=txn, t0=t0, t1=t1)
    else:
        log.write(e="ack", txn=txn, seq=result[0], bases=result[1], t0=t0, t1=t1)


@dataclass
class Run:
    start: float
    killed: int = 0
    hung: int = 0
    torn: int = 0
    exits: Dict[str, Optional[int]] = field(default_factory=dict)
    kill_code: int = KILL_CODE


def run_agents(specs: Sequence[AgentSpec], seconds: float) -> Run:
    """Start every agent, release them together, and wait for the deadline."""
    ctx = mp.get_context("spawn")
    start, go, out = ctx.Value("d", 0.0), ctx.Event(), ctx.Queue()
    procs = [ctx.Process(target=agent_main, args=(spec, start, go, out), daemon=True) for spec in specs]
    for proc in procs:
        proc.start()
    run = Run(0.0)
    try:
        _wait_ready(out, len(procs))
        start.value = time.time() + START_DELAY_S
        run.start = start.value
        go.set()
        run.torn = _drain(out, procs, run.start + seconds + GRACE_S)
    finally:
        run.hung = _stop(procs)
    run.exits = {spec.agent: proc.exitcode for spec, proc in zip(specs, procs)}
    run.killed = sum(code == run.kill_code for code in run.exits.values())
    return run


def _wait_ready(out: Any, count: int) -> None:
    limit = time.time() + READY_S
    for _ in range(count):
        kind, agent, text = out.get(timeout=max(0.1, limit - time.time()))
        if kind == "error":
            raise RuntimeError(f"agent {agent} failed to start:\n{text}")


def _drain(out: Any, procs: Sequence[Any], limit: float) -> int:
    torn = 0
    while time.time() < limit:
        try:
            kind, agent, text = out.get(timeout=0.2)
        except queue.Empty:
            if all(proc.exitcode is not None for proc in procs):
                return torn
            continue
        if kind == "error":
            raise RuntimeError(f"agent {agent} failed:\n{text}")
        torn += int(text)
    return torn


def _stop(procs: Sequence[Any]) -> int:
    hung = 0
    for proc in procs:
        proc.join(timeout=1.0)
        if proc.is_alive():
            hung += 1
            proc.terminate()
            proc.join(timeout=5.0)
    return hung


def read_log(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, "rb") as handle:
        lines = handle.read().split(b"\n")[:-1]
    return [json.loads(line) for line in lines if line]


@dataclass
class Txn:
    agent: str
    begin: float = INF
    reads: List[Tuple[int, int, int]] = field(default_factory=list)
    commit: float = INF
    seq: int = -1
    bases: Dict[int, int] = field(default_factory=dict)
    ack: float = INF


class Pub(NamedTuple):
    txn: str
    seq: int
    bases: Dict[int, int]
    ack: float
    agent: str
    stored: bool


def parse_logs(logs: Logs) -> Dict[str, Txn]:
    txns: Dict[str, Txn] = {}
    for agent, records in logs.items():
        for rec in records:
            if "txn" not in rec or rec["e"] not in ("b", "r", "c", "ack"):
                continue
            txn = txns.setdefault(rec["txn"], Txn(agent))
            if rec["e"] == "b":
                txn.begin = rec["t0"]
            elif rec["e"] == "r":
                txn.reads.append((rec["p"], rec["v"], rec["t1"]))
            elif rec["e"] == "c":
                txn.commit = rec["t0"]
            else:
                txn.seq, txn.ack = rec["seq"], rec["t1"]
                txn.bases = {p: b for p, b in rec["bases"]}
    return txns


def accepted(txns: Dict[str, Txn], doc: Optional[Doc]) -> Dict[str, Pub]:
    """Publications in the store plus ACKed commits (the ACK wins for its txn)."""
    pubs: Dict[str, Pub] = {}
    if doc is not None:
        for seq, txn, bases in doc["pubs"]:
            agent = doc["txns"].get(txn, ["?"])[0]
            pubs[txn] = Pub(txn, seq, {p: b for p, b in bases}, INF, agent, True)
    for name, txn in txns.items():
        if txn.seq >= 0:
            old = pubs.get(name)
            pubs[name] = Pub(name, txn.seq, txn.bases, txn.ack, txn.agent,
                             old is not None and old.seq == txn.seq)
    return pubs


def verify(logs: Logs, doc: Optional[Doc]) -> Dict[str, Any]:
    txns = parse_logs(logs)
    pubs = accepted(txns, doc)
    acked = [pub for pub in pubs.values() if pub.ack < INF]
    result: Dict[str, Any] = {
        "acked": len(acked), "corrupt": int(doc is None), "lost_acked": "",
        "dup_seq": dup_seq(pubs.values()), "order_violations": order_violations(txns, acked),
        "lost_updates": ww_races(pubs.values()) + stale_accepts(txns, pubs),
        "missed_notifications": "", "notes_expected": "", "partial": ""}
    if doc is not None:
        result["lost_acked"] = sum(1 for pub in acked if not pub.stored)
        result.update(notifications(txns, pubs, doc))
        result["partial"] = partial(doc)
    return result


def dup_seq(pubs: Iterable[Pub]) -> int:
    return sum(n - 1 for n in Counter(pub.seq for pub in pubs).values())


def ww_races(pubs: Iterable[Pub]) -> int:
    counts = Counter((p, b) for pub in pubs for p, b in pub.bases.items())
    return sum(n - 1 for n in counts.values())


def order_violations(txns: Dict[str, Txn], acked: Sequence[Pub]) -> int:
    """Pairs with ack(X) < begin(Y) and seq(X) >= seq(Y), by a Fenwick sweep."""
    rank = {seq: i + 1 for i, seq in enumerate(sorted({pub.seq for pub in acked}))}
    tree = [0] * (len(rank) + 1)
    by_ack = sorted(acked, key=lambda pub: pub.ack)
    count = inserted = 0
    for y in sorted(acked, key=lambda pub: txns[pub.txn].begin):
        while inserted < len(by_ack) and by_ack[inserted].ack < txns[y.txn].begin:
            _fenwick_add(tree, rank[by_ack[inserted].seq])
            inserted += 1
        count += inserted - _fenwick_sum(tree, rank[y.seq] - 1)
    return count


def _fenwick_add(tree: List[int], i: int) -> None:
    while i < len(tree):
        tree[i] += 1
        i += i & -i


def _fenwick_sum(tree: List[int], i: int) -> int:
    total = 0
    while i > 0:
        total += tree[i]
        i -= i & -i
    return total


class Prefix:
    """Top-2 distinct base versions among writers ordered before a key."""

    def __init__(self, items: List[Tuple[float, int]]) -> None:
        items.sort()
        self.keys: List[float] = []
        self.tops: List[Tuple[int, int]] = []
        first = second = -1
        for key, base in items:
            if base > first:
                first, second = base, first
            elif first > base > second:
                second = base
            self.keys.append(key)
            self.tops.append((first, second))

    def before(self, key: float, exclude: Optional[int]) -> int:
        i = bisect.bisect_left(self.keys, key)
        if i == 0:
            return -1
        first, second = self.tops[i - 1]
        return second if first == exclude else first


def stale_accepts(txns: Dict[str, Txn], pubs: Dict[str, Pub]) -> int:
    """ACKed commits whose read was overwritten by a publication ordered before them."""
    by_seq: Dict[int, List[Tuple[float, int]]] = defaultdict(list)
    by_ack: Dict[int, List[Tuple[float, int]]] = defaultdict(list)
    for pub in pubs.values():
        for p, b in pub.bases.items():
            by_seq[p].append((pub.seq, b))
            if pub.ack < INF:
                by_ack[p].append((pub.ack, b))
    seq_index = {p: Prefix(items) for p, items in by_seq.items()}
    ack_index = {p: Prefix(items) for p, items in by_ack.items()}
    stale = 0
    for pub in pubs.values():
        if pub.ack == INF:
            continue
        txn = txns[pub.txn]
        for p, v, _ in txn.reads:
            exclude = pub.bases.get(p)
            newer = max(seq_index[p].before(pub.seq, exclude) if p in seq_index else -1,
                        ack_index[p].before(txn.commit, exclude) if p in ack_index else -1)
            if newer >= v:
                stale += 1
                break
    return stale


def notifications(txns: Dict[str, Txn], pubs: Dict[str, Pub], doc: Doc) -> Dict[str, int]:
    notes = {(t, s, p) for t, s, p in doc["notes"]}
    by_path: Dict[int, List[Tuple[float, int, int, str]]] = defaultdict(list)
    for pub in pubs.values():
        if pub.stored and pub.ack < INF:
            for p, b in pub.bases.items():
                by_path[p].append((pub.ack, pub.seq, b, pub.agent))
    times = {p: [item[0] for item in sorted(items)] for p, items in by_path.items()}
    for items in by_path.values():
        items.sort()
    expected = missed = 0
    for name, txn in txns.items():
        for p, v, t1 in txn.reads:
            if p not in by_path:
                continue
            lo, hi = bisect.bisect_right(times[p], t1), bisect.bisect_left(times[p], txn.commit)
            for _, seq, base, agent in by_path[p][lo:hi]:
                if agent != txn.agent and v <= base:
                    expected += 1
                    missed += (name, seq, p) not in notes
    return {"notes_expected": expected, "missed_notifications": missed}


def partial(doc: Doc) -> int:
    """Half-applied commits visible in the store."""
    txns, pubs = doc["txns"], doc["pubs"]
    published = {txn for _, txn, _ in pubs}
    count = sum(1 for _, txn, _ in pubs if txns.get(txn, ["", ""])[1] != "D")
    count += sum(1 for txn, entry in txns.items() if entry[1] == "D" and txn not in published)
    count += version_mismatches(doc)
    pub_paths = {(seq, p) for seq, _, bases in pubs for p, _ in bases}
    count += sum(1 for _, seq, p in doc["notes"] if (seq, p) not in pub_paths)
    return count + unnotified(doc)


def version_mismatches(doc: Doc) -> int:
    derived = [[0, 0] for _ in doc["versions"]]
    for seq, _, bases in doc["pubs"]:
        for p, b in bases:
            derived[p] = [max(derived[p][0], b + 1), max(derived[p][1], seq)]
    return sum(1 for have, want in zip(doc["versions"], derived) if list(have) != want)


def unnotified(doc: Doc) -> int:
    """Publications that overwrote a version read by a still-ACTIVE txn, without a note."""
    notes = {(t, s, p) for t, s, p in doc["notes"]}
    by_path: Dict[int, List[Tuple[int, int]]] = defaultdict(list)
    for seq, _, bases in doc["pubs"]:
        for p, b in bases:
            by_path[p].append((b, seq))
    count = 0
    for txn, entry in doc["txns"].items():
        if entry[1] == "A":
            for p, v in doc["reads"].get(txn, []):
                count += sum(1 for b, seq in by_path.get(p, []) if b >= v and (txn, seq, p) not in notes)
    return count


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def measure(logs: Logs, start: float, seconds: float) -> Dict[str, Any]:
    """Cost over calls that start and end within [start, start + seconds]."""
    lo, hi = int(start * 1e9), int((start + seconds) * 1e9)
    latency: Dict[str, List[float]] = defaultdict(list)
    errors = 0
    for records in logs.values():
        for rec in records:
            errors += rec["e"] == "err"
            if rec["e"] in ("b", "r", "ack", "x") and rec["t0"] >= lo and rec["t1"] <= hi:
                latency[rec["e"]].append((rec["t1"] - rec["t0"]) / 1e6)
    commits, aborts = len(latency["ack"]), len(latency["x"])
    finished = latency["ack"] + latency["x"]
    calls = sum(len(values) for values in latency.values())
    return {"txns": len(latency["b"]), "commits": commits, "aborts": aborts,
            "abort_rate": aborts / len(finished) if finished else float("nan"), "errors": errors,
            "commits_s": commits / seconds, "calls_s": calls / seconds,
            "commit_p50_ms": _percentile(finished, 0.5), "commit_p95_ms": _percentile(finished, 0.95),
            "read_p50_ms": _percentile(latency["r"], 0.5)}


@dataclass(frozen=True)
class Plan:
    backends: Tuple[str, ...]
    agents: Tuple[int, ...]
    history: Tuple[int, ...]
    seconds: float
    trials: int
    crash_agents: int
    crash_seconds: float
    stuck_seconds: float
    workload: Workload
    seed: str
    pg: str = field(default="", repr=False)


def run_once(plan: Plan, backend: str, root: str, doc: Doc, agents: int, seconds: float,
             seeds: str, crash: Tuple[int, str, float] = (-1, "", 0.0)) -> Tuple[str, str, Run, Logs]:
    """Create a store, run N agents on it, and return (location, logs dir, run, logs)."""
    name = f"{backend}-{seeds}"
    location = create_store(backend, os.path.join(root, name), doc, plan.pg)
    logs_dir = os.path.join(root, f"logs-{name}")
    os.makedirs(logs_dir, exist_ok=True)
    specs = [AgentSpec(backend, location, f"a{i}", os.path.join(logs_dir, f"a{i}.jsonl"), plan.workload,
                       seconds, f"{plan.seed}-{seeds}-a{i}",
                       crash[1] if i == crash[0] else "", crash[2]) for i in range(agents)]
    try:
        run = run_agents(specs, seconds)
    except BaseException:
        drop_store(backend, location)
        raise
    logs = {spec.agent: read_log(spec.log) for spec in specs}
    shutil.rmtree(logs_dir, ignore_errors=True)
    return location, logs_dir, run, logs


def concurrency_row(plan: Plan, backend: str, root: str, doc: Doc, agents: int,
                    history: int) -> Dict[str, Any]:
    location, _, run, logs = run_once(plan, backend, root, doc, agents, plan.seconds,
                                      f"{agents}-{history}")
    try:
        state = load_store(backend, location, plan.workload.paths)
        row = {"backend": backend, "agents": agents, "history": history, "seconds": plan.seconds}
        row.update(measure(logs, run.start, plan.seconds))
        row.update(verify(logs, state))
        row.update({"torn_reads": run.torn, "hung": run.hung,
                    "store_kb": store_kb(backend, location), "engine": engine(backend, location)})
    finally:
        drop_store(backend, location)
    return row


def _load1() -> float:
    return os.getloadavg()[0] if hasattr(os, "getloadavg") else float("nan")


def concurrency(plan: Plan, root: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for history in plan.history:
        doc = prefill_doc(plan.workload, history, plan.seed)
        for agents in plan.agents:
            for backend in plan.backends:
                row = concurrency_row(plan, backend, root, doc, agents, history)
                row.update({"load1": _load1()})
                rows.append(row)
                print(f"  {backend:>13} N={agents:<3} H={history:<6} commits/s={row['commits_s']:.0f} "
                      f"lost_acked={row['lost_acked']} lost_updates={row['lost_updates']} "
                      f"corrupt={row['corrupt']} load={row['load1']:.1f}", file=sys.stderr, flush=True)
    return rows


@dataclass(frozen=True)
class Probe:
    start_ns: int = 0
    ack_ns: int = 0
    seq: int = 0
    error: str = ""

    def outcome(self, stuck_s: float) -> str:
        if self.error:
            return "probe_failed"
        if self.seq > 0 and 0 < self.start_ns <= self.ack_ns <= self.start_ns + int(stuck_s * 1e9):
            return "recovered"
        return "stuck"


def probe_main(backend: str, location: str, workload: Workload, stuck_s: float, out: Any) -> None:
    try:
        out.put(("state", load_store(backend, location, workload.paths)))
        out.put(("outcome", probe_commit(backend, location, workload, stuck_s)))
    except BaseException as error:
        out.put(("outcome", Probe(error=type(error).__name__)))


def probe_commit(backend: str, location: str, workload: Workload, stuck_s: float) -> Probe:
    """Time the first new transaction through receipt of its ACK, after connection."""
    client = open_client(backend, location, "probe", no_hook, workload)
    try:
        return _probe_client(client, workload, stuck_s)
    finally:
        if backend == NEO4J:
            client.close()


def _probe_client(client: Any, workload: Workload, stuck_s: float) -> Probe:
    rng = random.Random("probe")
    start = time.monotonic_ns()
    client.deadline = time.time() + stuck_s
    k = 0
    while time.time() < client.deadline:
        txn, k = f"probe.{k}", k + 1
        try:
            client.begin(txn)
            for path in workload.draw(rng, workload.reads):
                client.read(txn, path)
            ack = client.commit(txn, workload.draw(rng, workload.writes))
            if ack is not None:
                return Probe(start, time.monotonic_ns(), ack[0])
        except (Stopped, Busy):
            return Probe(start)
        except StoreError as error:
            return Probe(start, error=type(error).__name__)
    return Probe(start)


def probe(backend: str, location: str, workload: Workload, stuck_s: float) -> Tuple[Optional[Doc], Probe]:
    """Load the store and try to commit, in a fresh process with a watchdog."""
    ctx = mp.get_context("spawn")
    out = ctx.Queue()
    proc = ctx.Process(target=probe_main, args=(backend, location, workload, stuck_s, out), daemon=True)
    proc.start()
    state: Optional[Doc] = None
    outcome = Probe()
    limit = time.time() + stuck_s + GRACE_S
    try:
        while time.time() < limit:
            kind, value = out.get(timeout=max(0.1, limit - time.time()))
            if kind == "state":
                state = value
            else:
                outcome = value
                break
    except queue.Empty:
        outcome = Probe()
    proc.join(timeout=2.0)
    if proc.is_alive():
        proc.terminate()
        proc.join(timeout=5.0)
    return state, outcome


def crash_schedule(plan: Plan) -> List[Tuple[int, str, float]]:
    """(victim, crash point, offset s); balanced over points, the same for every backend."""
    rng = random.Random(f"{plan.seed}-crash")
    points = [POINTS[i % len(POINTS)] for i in range(plan.trials)]
    rng.shuffle(points)
    return [(rng.randrange(plan.crash_agents), point, rng.uniform(0.2, 0.6) * plan.crash_seconds)
            for point in points]


def crash_trial(plan: Plan, backend: str, root: str, trial: int,
                crash: Tuple[int, str, float]) -> Dict[str, Any]:
    empty = empty_doc(plan.workload.paths)
    location, _, run, logs = run_once(plan, backend, root, empty, plan.crash_agents,
                                      plan.crash_seconds, f"crash-{trial}", crash)
    try:
        state, outcome = probe(backend, location, plan.workload, plan.stuck_seconds)
    finally:
        drop_store(backend, location)
    return crash_result(backend, trial, crash, run, logs, state, outcome.outcome(plan.stuck_seconds))


def crash_result(backend: str, trial: int, crash: Tuple[int, str, float], run: Run,
                 logs: Logs, state: Optional[Doc], outcome: str) -> Dict[str, Any]:
    victim = f"a{crash[0]}"
    hit = run.exits.get(victim) == run.kill_code and any(
        rec["e"] == "crash" and rec["point"] == crash[1] and rec["t"] >= int((run.start + crash[2]) * 1e9)
        for rec in logs.get(victim, []))
    row = {"backend": backend, "trial": trial, "point": crash[1], "victim": victim,
           "crash_after_s": crash[2], "hit": int(hit), "outcome": outcome.split(":")[0],
           "hung": run.hung}
    row.update(verify(logs, state))
    row.update({"errors": sum(rec["e"] == "err" for records in logs.values() for rec in records)})
    return row


CRASH_COUNTS = ("corrupt", "partial", "lost_acked", "dup_seq", "order_violations", "lost_updates",
                "missed_notifications")


def crash_summary(backend: str, trials: List[Dict[str, Any]], version: str) -> Dict[str, Any]:
    row: Dict[str, Any] = {"backend": backend, "trials": len(trials)}
    for point in POINTS:
        row[f"hit_{point}"] = sum(1 for t in trials if t["hit"] and t["point"] == point)
    row["not_hit"] = sum(1 for t in trials if not t["hit"])
    for key in CRASH_COUNTS:
        row[key] = sum(1 for t in trials if t[key] not in ("", 0))
    for outcome in ("stuck", "recovered", "probe_failed"):
        row[outcome] = sum(1 for t in trials if t["outcome"] == outcome)
    row.update({"acked": sum(t["acked"] for t in trials), "errors": sum(t["errors"] for t in trials),
                "engine": version, "load1": _load1()})
    return row


def crashes(plan: Plan, root: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    summary: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []
    schedule = crash_schedule(plan)
    for backend in plan.backends:
        trials = [crash_trial(plan, backend, root, i, crash) for i, crash in enumerate(schedule)]
        rows.extend(trials)
        summary.append(crash_summary(backend, trials, engine(backend, plan.pg)))
        print(f"  crash {backend:>13} " + " ".join(f"{k}={summary[-1][k]}" for k in
              ("corrupt", "partial", "lost_acked", "stuck", "recovered", "probe_failed")),
              file=sys.stderr, flush=True)
    return summary, rows


COST = ("txns", "commits", "aborts", "abort_rate", "errors", "commits_s", "calls_s",
        "commit_p50_ms", "commit_p95_ms", "read_p50_ms")
CHECKS = ("acked", "lost_acked", "dup_seq", "order_violations", "lost_updates",
          "missed_notifications", "notes_expected", "corrupt", "partial")
MACHINE = ("cpu", "cores", "os", "python", "sqlite")
FIELDS = (("backend", "agents", "history", "seconds") + COST + CHECKS
          + ("torn_reads", "hung", "store_kb", "engine", "load1") + MACHINE)
CRASH_FIELDS = (("backend", "trials") + tuple(f"hit_{p}" for p in POINTS) + ("not_hit",)
                + CRASH_COUNTS + ("stuck", "recovered", "probe_failed", "acked", "errors",
                                  "engine", "load1") + MACHINE)
TRIAL_FIELDS = (("backend", "trial", "point", "victim", "crash_after_s", "hit", "outcome", "hung",
                 "errors") + CHECKS)


def _cell(value: Any) -> str:
    if isinstance(value, float):
        return "nan" if value != value else (f"{value:.0f}" if abs(value) >= 100 else f"{value:.3g}")
    return str(value)


def table(rows: Sequence[Dict[str, Any]], columns: Sequence[Tuple[str, str]]) -> str:
    cells = [[title for title, _ in columns]] + [[_cell(row[key]) for _, key in columns] for row in rows]
    widths = [max(len(line[i]) for line in cells) for i in range(len(columns))]
    return "\n".join("  ".join(cell.rjust(width) for cell, width in zip(line, widths)) for line in cells)


COST_TABLE = (("backend", "backend"), ("N", "agents"), ("H", "history"), ("commit/s", "commits_s"),
              ("call/s", "calls_s"), ("abort", "abort_rate"), ("p50ms", "commit_p50_ms"),
              ("p95ms", "commit_p95_ms"), ("read50", "read_p50_ms"), ("err", "errors"),
              ("acked", "acked"), ("lostACK", "lost_acked"), ("dupseq", "dup_seq"),
              ("order", "order_violations"), ("lostupd", "lost_updates"),
              ("missed", "missed_notifications"), ("expect", "notes_expected"),
              ("corrupt", "corrupt"), ("partial", "partial"))
CRASH_TABLE = (("backend", "backend"), ("trials", "trials"), ("chk", "hit_checked"),
               ("bump", "hit_bumped"), ("half", "hit_half"), ("final", "hit_final"),
               ("nohit", "not_hit"), ("corrupt", "corrupt"), ("partial", "partial"),
               ("lostACK", "lost_acked"), ("dupseq", "dup_seq"), ("lostupd", "lost_updates"),
               ("missed", "missed_notifications"), ("stuck", "stuck"), ("recov", "recovered"),
               ("failed", "probe_failed"))


def _ints(text: str, default: Tuple[int, ...]) -> Tuple[int, ...]:
    return tuple(int(x) for x in text.split(",")) if text else default


def make_plan(args: argparse.Namespace) -> Plan:
    quick = args.quick
    backends = tuple(args.backends.split(",")) if args.backends else (
        ((SQLITE, PG) if args.pg else (SQLITE,)) + FILE_BACKENDS)
    unknown = [b for b in backends if b not in BACKENDS + OPTIONAL]
    if unknown or (PG in backends and not args.pg):
        raise SystemExit(f"unknown backends {unknown} (pg needs --pg URL)" if unknown else "pg needs --pg URL")
    workload = Workload(args.paths, args.reads, args.writes, args.think_ms, args.hot, args.hot_share)
    if workload.paths < max(workload.reads, workload.writes) or workload.hot < 1:
        raise SystemExit("need paths >= reads, writes and hot >= 1")

    def pick(value: Any, full: Any, smoke: Any) -> Any:
        return value if value is not None else (smoke if quick else full)
    return Plan(backends, _ints(args.agents, (4,) if quick else AGENTS),
                _ints(args.history, (0, 1000) if quick else HISTORY),
                pick(args.seconds, SECONDS, 1.0), pick(args.trials, TRIALS, 1),
                pick(args.crash_agents, CRASH_AGENTS, 4), pick(args.crash_seconds, CRASH_SECONDS, 1.0),
                pick(args.stuck_seconds, STUCK_SECONDS, 2.0), workload, args.seed, args.pg)


def parse(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--quick", action="store_true", help="smoke run (< 60 s); writes no files")
    parser.add_argument("--pg", default="", help="PostgreSQL URL; adds the pg backend")
    parser.add_argument("--backends", default="", help=f"comma-separated subset of {','.join(BACKENDS)}; neo4j with --quick")
    parser.add_argument("--agents", default="", help="comma-separated agent counts (default 1,4,16,64)")
    parser.add_argument("--history", default="", help="comma-separated prefilled txns (default 0,10000)")
    parser.add_argument("--seconds", type=float, default=None, help=f"per configuration (default {SECONDS})")
    parser.add_argument("--trials", type=int, default=None, help=f"crash trials per backend ({TRIALS})")
    parser.add_argument("--crash-agents", type=int, default=None, help=f"default {CRASH_AGENTS}")
    parser.add_argument("--crash-seconds", type=float, default=None, help=f"default {CRASH_SECONDS}")
    parser.add_argument("--stuck-seconds", type=float, default=None, help=f"default {STUCK_SECONDS}")
    parser.add_argument("--paths", type=int, default=1000)
    parser.add_argument("--reads", type=int, default=8)
    parser.add_argument("--writes", type=int, default=2)
    parser.add_argument("--think-ms", type=float, default=2.0)
    parser.add_argument("--hot", type=int, default=20)
    parser.add_argument("--hot-share", type=float, default=0.2)
    parser.add_argument("--seed", default="0")
    parser.add_argument("--no-crash", action="store_true", help="skip the crash trials")
    parser.add_argument("--only-crash", action="store_true", help="run only the crash trials")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse(argv)
    plan = make_plan(args)
    if NEO4J in plan.backends and not args.quick:
        raise SystemExit("use --quick or python -m bench.store_review for separate Neo4j output")
    info = machine()
    began = time.time()
    _la = os.getloadavg() if hasattr(os, "getloadavg") else "n/a"
    print(f"{info}; load {_la}; {plan}", file=sys.stderr, flush=True)
    root = scratch("rtxn-ablation-")
    try:
        rows = [] if args.only_crash else concurrency(plan, root)
        summary, trials = ([], []) if args.no_crash else crashes(plan, root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    for row in rows + summary:
        row.update({key: info[key] for key in MACHINE})
    if not args.quick:
        if rows:
            print(write_csv("store_ablation.csv", rows, FIELDS), file=sys.stderr)
        if summary:
            print(write_csv("store_ablation_crash.csv", summary, CRASH_FIELDS), file=sys.stderr)
            print(write_csv("store_ablation_crash_trials.csv", trials, TRIAL_FIELDS), file=sys.stderr)
    if rows:
        print(table(rows, COST_TABLE))
    if summary:
        print(table(summary, CRASH_TABLE))
    _la2 = os.getloadavg() if hasattr(os, "getloadavg") else "n/a"
    print(f"total {time.time() - began:.0f} s; load {_la2}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
