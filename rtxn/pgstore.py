"""PostgreSQL store: the SQLite schema and semantics on a server DBMS.

Each environment gets its own schema (``create_schema``), and its URL selects it
through ``search_path``. ``tx()`` mirrors SQLite's ``BEGIN IMMEDIATE``: it takes a
transaction-scoped advisory lock keyed by the schema, so write transactions of
one environment run one at a time, while reads run in autocommit mode. Text
columns use the "C" collation, so ``ORDER BY`` matches SQLite's byte order.

The statements stay SQLite-style (``?`` placeholders); ``PgConn`` translates
them. psycopg 3 is the only dependency and is imported lazily, e.g.::

    RTXN_STORE=postgresql:///rtxn?host=/tmp/pg uv run --with 'psycopg[binary]==3.2.13' ...
"""
from __future__ import annotations

import functools
import hashlib
import re
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, Sequence
from urllib.parse import quote

from .store import EXTRA_COLUMNS, SCHEMA, BaseStore


def _psycopg() -> Any:
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise RuntimeError("the PostgreSQL store needs psycopg 3: "
                           "pip install 'psycopg[binary]'") from exc
    return psycopg


class Row(tuple):
    """A result row readable by position and by column name, like ``sqlite3.Row``."""

    _index: dict[str, int]

    def __new__(cls, values: Sequence[Any], index: Dict[str, int]) -> "Row":
        row = super().__new__(cls, values)
        row._index = index
        return row

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            key = self._index[key]
        return tuple.__getitem__(self, key)

    def keys(self) -> list:
        return list(self._index)


def _row_factory(cursor: Any) -> Any:
    index = {column.name: i for i, column in enumerate(cursor.description or ())}
    return lambda values: Row(values, index)


@functools.lru_cache(maxsize=1024)
def _placeholders(sql: str) -> str:
    return sql.replace("%", "%%").replace("?", "%s")


def _ddl(sql: str) -> str:
    sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    return re.sub(r"\bTEXT\b", 'TEXT COLLATE "C"', sql)


class PgConn:
    """The subset of the ``sqlite3.Connection`` API that rtxn uses."""

    def __init__(self, raw: Any) -> None:
        self.raw = raw

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if sql.lstrip().upper().startswith("CREATE"):
            sql = _ddl(sql)
        if params:
            return self.raw.execute(_placeholders(sql), params)
        return self.raw.execute(sql)  # no parameters: may hold several statements

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        rows = list(rows)
        if rows:
            with self.raw.cursor() as cur:
                cur.executemany(_placeholders(sql), rows)

    def close(self) -> None:
        self.raw.close()


def _lock_key(schema: str) -> int:
    return int.from_bytes(hashlib.blake2b(schema.encode(), digest_size=8).digest(),
                          "big", signed=True)


def create_schema(base: str) -> str:
    """Create a fresh schema in the database at ``base``; return the URL selecting it."""
    if "options=" in base:
        raise ValueError("the PostgreSQL URL must not set options (rtxn sets search_path)")
    schema = "rtxn_" + uuid.uuid4().hex[:12]
    with _psycopg().connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}options={quote('-csearch_path=' + schema, safe='')}"


def drop_schema(url: str) -> None:
    """Drop the schema that ``url`` selects, as created by ``create_schema``."""
    with _psycopg().connect(url, autocommit=True) as conn:
        schema = conn.execute("SELECT current_schema()").fetchone()[0]
        if schema and schema.startswith("rtxn_"):
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


def list_schemas(base: str) -> list[str]:
    """The schemas that ``create_schema`` made in the database at ``base``."""
    with _psycopg().connect(base, autocommit=True) as conn:
        rows = conn.execute(r"SELECT nspname FROM pg_namespace WHERE nspname LIKE 'rtxn\_%'")
        return sorted(row[0] for row in rows.fetchall())


def drop_new_schemas(base: str, keep: Sequence[str]) -> int:
    """Drop the rtxn schemas not in ``keep``, e.g., those a test run created."""
    dropped = [schema for schema in list_schemas(base) if schema not in set(keep)]
    with _psycopg().connect(base, autocommit=True) as conn:
        for schema in dropped:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
    return len(dropped)


def server_version(url: str) -> str:
    psycopg = _psycopg()
    with psycopg.connect(url, autocommit=True) as conn:
        version = conn.execute("SHOW server_version").fetchone()[0]
    return f"PostgreSQL {version.split()[0]} with psycopg {psycopg.__version__}"


class PgStore(BaseStore):
    """One autocommit connection; ``tx()`` serializes write transactions."""

    def __init__(self, url: str) -> None:
        self.path = url
        raw = _psycopg().connect(url, autocommit=True, row_factory=_row_factory)
        schema = raw.execute("SELECT current_schema()").fetchone()[0]
        if schema is None:
            raw.close()
            raise ValueError(f"no schema on the search_path of {url}")
        self._key = _lock_key(schema)
        self.conn = PgConn(raw)
        with self.tx() as conn:
            conn.execute(SCHEMA)
            for tbl, col, spec in EXTRA_COLUMNS:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {_ddl(spec)}")

    @contextmanager
    def read_tx(self) -> Iterator[PgConn]:
        with self.conn.raw.transaction():
            self.conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield self.conn

    @contextmanager
    def tx(self) -> Iterator[PgConn]:
        with self.conn.raw.transaction():
            self.conn.raw.execute("SELECT pg_advisory_xact_lock(%s)", (self._key,))
            yield self.conn
