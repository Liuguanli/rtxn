"""Transaction metadata store (the transaction manager's database).

SQLite is the default (standard library only). Setting ``RTXN_STORE`` to a
``postgresql://`` URL puts each new environment in its own PostgreSQL schema
(see ``pgstore``); the schema, statements, and locking semantics are the same.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Iterator, Optional

STORE_ENV = "RTXN_STORE"
BUSY_TIMEOUT_MS = 30000

SCHEMA = """
CREATE TABLE IF NOT EXISTS txn(
  id TEXT PRIMARY KEY, agent TEXT NOT NULL, task TEXT NOT NULL,
  snapshot TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('ACTIVE','PAUSED','REPAIR','COMMITTED','ABORTED','NOTE')),
  workspace TEXT NOT NULL, commit_oid TEXT,
  refreshed INTEGER NOT NULL DEFAULT 0, step_seq INTEGER NOT NULL DEFAULT 0,
  output_rule TEXT, view_paths TEXT);
CREATE TABLE IF NOT EXISTS read_set(
  txn TEXT NOT NULL REFERENCES txn(id), path TEXT NOT NULL, blob TEXT NOT NULL,
  obs_seq INTEGER NOT NULL DEFAULT 0, obs_blob TEXT,
  is_input INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (txn, path));
CREATE TABLE IF NOT EXISTS predicate_read(
  txn TEXT NOT NULL REFERENCES txn(id), pattern TEXT NOT NULL, result TEXT NOT NULL,
  obs_seq INTEGER NOT NULL DEFAULT 0, obs_result TEXT,
  PRIMARY KEY (txn, pattern));
CREATE TABLE IF NOT EXISTS projection_read(
  txn TEXT NOT NULL REFERENCES txn(id), path TEXT NOT NULL, query TEXT NOT NULL,
  blob TEXT NOT NULL, digest TEXT NOT NULL,
  obs_seq INTEGER NOT NULL DEFAULT 0, obs_blob TEXT,
  PRIMARY KEY (txn, path, query));
CREATE TABLE IF NOT EXISTS write_set(
  txn TEXT NOT NULL REFERENCES txn(id), path TEXT NOT NULL,
  base_blob TEXT NOT NULL, new_blob TEXT NOT NULL, conflict INTEGER NOT NULL DEFAULT 0,
  write_seq INTEGER NOT NULL DEFAULT 0, obs_seq INTEGER NOT NULL DEFAULT 0, obs_blob TEXT,
  note_deps TEXT, was_read INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (txn, path));
CREATE TABLE IF NOT EXISTS notification(
  id INTEGER PRIMARY KEY AUTOINCREMENT, txn TEXT NOT NULL REFERENCES txn(id),
  cause TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('file','search')),
  target TEXT NOT NULL, old_value TEXT NOT NULL, new_value TEXT NOT NULL,
  delivered INTEGER NOT NULL DEFAULT 0,
  UNIQUE (txn, kind, target, new_value));
CREATE TABLE IF NOT EXISTS publication(
  id INTEGER PRIMARY KEY AUTOINCREMENT, txn TEXT NOT NULL REFERENCES txn(id),
  ref TEXT NOT NULL, old_oid TEXT NOT NULL, new_oid TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('VALIDATED','PUBLISHED','FAILED')));
CREATE TABLE IF NOT EXISTS event_log(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, txn TEXT,
  kind TEXT NOT NULL, detail TEXT NOT NULL);
-- Reverse dependency indexes: which transactions observed a changed path/pattern.
CREATE INDEX IF NOT EXISTS read_set_path ON read_set(path);
CREATE INDEX IF NOT EXISTS projection_read_path ON projection_read(path);
CREATE INDEX IF NOT EXISTS write_set_path ON write_set(path);
CREATE INDEX IF NOT EXISTS predicate_pattern ON predicate_read(pattern);
CREATE INDEX IF NOT EXISTS txn_state ON txn(state);
CREATE INDEX IF NOT EXISTS pending_publication ON publication(txn) WHERE state='VALIDATED';
"""


EXTRA_COLUMNS = (
    ("txn", "refreshed", "INTEGER NOT NULL DEFAULT 0"),
    ("txn", "step_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("txn", "output_rule", "TEXT"),
    ("txn", "view_paths", "TEXT"),
    ("read_set", "obs_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("read_set", "obs_blob", "TEXT"),
    ("read_set", "is_input", "INTEGER NOT NULL DEFAULT 1"),
    ("predicate_read", "obs_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("predicate_read", "obs_result", "TEXT"),
    ("projection_read", "obs_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("projection_read", "obs_blob", "TEXT"),
    ("write_set", "write_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("write_set", "obs_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("write_set", "obs_blob", "TEXT"),
    ("write_set", "note_deps", "TEXT"),
    ("write_set", "was_read", "INTEGER NOT NULL DEFAULT 0"),
)


class BaseStore:
    conn: Any
    path: str

    def tx(self) -> AbstractContextManager[Any]:
        raise NotImplementedError

    def read_tx(self) -> AbstractContextManager[Any]:
        """Read a stable set of holders and edges without taking the writer lock."""
        raise NotImplementedError

    def log(self, agent: Optional[str], txn: Optional[str], kind: str, detail: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                (agent, txn, kind, detail),
            )

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> BaseStore:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


class Store(BaseStore):
    """SQLite: one connection in autocommit mode; ``tx()`` opens write transactions.

    ``BEGIN IMMEDIATE`` takes the database's single write lock, so write
    transactions run one at a time while readers proceed.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None)
        try:
            self.conn.row_factory = sqlite3.Row
            self.conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)
            self._ensure_paused_state()
            self._ensure_columns()
        except BaseException:
            self.conn.close()
            raise

    def _needs_paused_migration(self) -> bool:
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='txn'"
        ).fetchone()
        return row is not None and "'PAUSED'" not in (row["sql"] or "")

    def _ensure_paused_state(self) -> None:
        if not self._needs_paused_migration():
            return
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                if not self._needs_paused_migration():
                    self.conn.execute("COMMIT")
                    return
                self.conn.execute(
                    "CREATE TABLE txn_v2("
                    "id TEXT PRIMARY KEY, agent TEXT NOT NULL, task TEXT NOT NULL, "
                    "snapshot TEXT NOT NULL, "
                    "state TEXT NOT NULL CHECK "
                    "(state IN ('ACTIVE','PAUSED','REPAIR','COMMITTED','ABORTED','NOTE')), "
                    "workspace TEXT NOT NULL, commit_oid TEXT, "
                    "refreshed INTEGER NOT NULL DEFAULT 0, step_seq INTEGER NOT NULL DEFAULT 0)"
                )
                self.conn.execute(
                    "INSERT INTO txn_v2(id, agent, task, snapshot, state, workspace, commit_oid) "
                    "SELECT id, agent, task, snapshot, state, workspace, commit_oid FROM txn"
                )
                self.conn.execute("DROP TABLE txn")
                self.conn.execute("ALTER TABLE txn_v2 RENAME TO txn")
                self.conn.execute("CREATE INDEX IF NOT EXISTS txn_state ON txn(state)")
                self.conn.execute("COMMIT")
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")

    def _ensure_columns(self) -> None:
        with self.tx() as conn:
            for tbl, col, spec in EXTRA_COLUMNS:
                cols = {
                    str(r["name"])
                    for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()
                }
                if col not in cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {spec}")

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN")
        try:
            yield self.conn
        finally:
            self.conn.rollback()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")


def is_postgres(url: str) -> bool:
    return url.startswith(("postgresql://", "postgres://"))


def open_store(url: str) -> BaseStore:
    """Attach to an existing store: a SQLite file path or a PostgreSQL URL."""
    if is_postgres(url):
        from .pgstore import PgStore

        return PgStore(url)
    return Store(url)


def new_store(root: str, name: str = "txn") -> BaseStore:
    """Create the store for a new environment under ``root`` (honors ``RTXN_STORE``)."""
    base = os.environ.get(STORE_ENV, "")
    if not base:
        return Store(os.path.join(root, f"{name}.db"))
    if not is_postgres(base):
        raise ValueError(f"{STORE_ENV} must be a postgresql:// URL, got {base!r}")
    from .pgstore import PgStore, create_schema

    return PgStore(create_schema(base))
