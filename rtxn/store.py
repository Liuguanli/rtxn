"""Transaction metadata store (the transaction manager's database).

SQLite is the default (standard library only). Setting ``RTXN_STORE`` to a
``postgresql://`` URL puts each new environment in its own PostgreSQL schema
(see ``pgstore``); the schema, statements, and locking semantics are the same.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator, Optional

STORE_ENV = "RTXN_STORE"

SCHEMA = """
CREATE TABLE IF NOT EXISTS txn(
  id TEXT PRIMARY KEY, agent TEXT NOT NULL, task TEXT NOT NULL,
  snapshot TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('ACTIVE','REPAIR','COMMITTED','ABORTED','NOTE')),
  workspace TEXT NOT NULL, commit_oid TEXT);
CREATE TABLE IF NOT EXISTS read_set(
  txn TEXT NOT NULL REFERENCES txn(id), path TEXT NOT NULL, blob TEXT NOT NULL,
  PRIMARY KEY (txn, path));
CREATE TABLE IF NOT EXISTS predicate_read(
  txn TEXT NOT NULL REFERENCES txn(id), pattern TEXT NOT NULL, result TEXT NOT NULL,
  PRIMARY KEY (txn, pattern));
CREATE TABLE IF NOT EXISTS write_set(
  txn TEXT NOT NULL REFERENCES txn(id), path TEXT NOT NULL,
  base_blob TEXT NOT NULL, new_blob TEXT NOT NULL, conflict INTEGER NOT NULL DEFAULT 0,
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
CREATE INDEX IF NOT EXISTS write_set_path ON write_set(path);
CREATE INDEX IF NOT EXISTS predicate_pattern ON predicate_read(pattern);
CREATE INDEX IF NOT EXISTS txn_state ON txn(state);
"""


class BaseStore:
    conn: Any
    path: str

    def tx(self) -> Any:
        raise NotImplementedError

    def log(self, agent: Optional[str], txn: Optional[str], kind: str, detail: str) -> None:
        with self.tx() as conn:
            conn.execute("INSERT INTO event_log(agent, txn, kind, detail) VALUES (?,?,?,?)",
                         (agent, txn, kind, detail))

    def close(self) -> None:
        self.conn.close()


class Store(BaseStore):
    """SQLite: one connection in autocommit mode; ``tx()`` opens write transactions.

    ``BEGIN IMMEDIATE`` takes the database's single write lock, so write
    transactions run one at a time while readers proceed.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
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
