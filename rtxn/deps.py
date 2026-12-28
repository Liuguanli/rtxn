"""Dependency tracking: which observed versions are no longer current.

Every record of a transaction (point reads, write bases, predicate results) is
taken at the transaction's snapshot; ``refresh`` re-records all of them at the
new snapshot. A record can therefore only become stale through a path that
changed between the snapshot and the commit being validated. Two strategies:

* ``full``  re-reads the whole tree and re-runs every search (reference);
* ``delta`` (default) inspects only ``diff(snapshot, commit)`` and, on
  publication, finds affected transactions through the ``path`` indexes.
Both return the same stale dependencies (see ``tests/test_deps.py``). Diffs, trees,
search results and blob contents are cached by commit id: Git objects are
immutable, so a cached entry can never become stale.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Dict,
    Generic,
    Hashable,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
    TypeVar,
)

from .gitstore import NULL_OID, Repo
from .projections import evaluate_projection

FULL = "full"
DELTA = "delta"
_LIVE = "('ACTIVE','PAUSED','REPAIR','NOTE')"
V = TypeVar("V")
Changed = Mapping[str, Tuple[str, str]]


def reconcile_directory_reads(
    conn: Any, txn: str, current: Mapping[str, str], read_text: Callable[[str], str | None]
) -> None:
    """Recheck a single directory reader, independently of the last global scan."""
    observed = dict(conn.execute("SELECT path, blob FROM read_set WHERE txn=?", (txn,)))
    for path, query, old, digest in conn.execute(
        "SELECT path, query, blob, digest FROM projection_read WHERE txn=?", (txn,)
    ).fetchall():
        new = current.get(path, NULL_OID)
        if path in observed or new == old:
            continue
        text = read_text(new) if new != NULL_OID else None
        projection = evaluate_projection(text, query) if text is not None else None
        if projection is None or projection.digest != digest:
            observed[path] = old

    stale = {
        path: (old, current.get(path, NULL_OID))
        for path, old in observed.items()
        if old != current.get(path, NULL_OID)
    }
    for nid, path, old, new in conn.execute(
        "SELECT id, target, old_value, new_value FROM notification "
        "WHERE txn=? AND kind='file' AND delivered=0",
        (txn,),
    ).fetchall():
        if stale.get(path) == (old, new):
            del stale[path]  # Preserve the actual writer and the original notice ID.
        else:
            conn.execute("DELETE FROM notification WHERE id=?", (nid,))
    for path, (old, new) in sorted(stale.items()):
        conn.execute(
            "INSERT INTO notification(txn, cause, kind, target, old_value, new_value) "
            "VALUES (?, 'external', 'file', ?, ?, ?) "
            "ON CONFLICT(txn, kind, target, new_value) DO UPDATE SET "
            "old_value=excluded.old_value, cause=excluded.cause, delivered=0",
            (txn, path, old, new),
        )
    conn.execute(
        "UPDATE txn SET state=CASE WHEN EXISTS "
        "(SELECT 1 FROM notification WHERE txn=? AND delivered=0) THEN 'REPAIR' ELSE 'ACTIVE' END "
        "WHERE id=? AND state IN ('ACTIVE','REPAIR')",
        (txn, txn),
    )


def decode_blob_bytes(raw: bytes) -> Optional[str]:
    """Decode Git blob bytes with normalized LF line endings, or ``None`` if binary."""
    try:
        return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None


@dataclass(frozen=True)
class StaleDep:
    kind: str  # 'file' (point read / write base) or 'search' (predicate read)
    target: str  # path or search pattern
    old_value: str  # observed blob id / result set
    new_value: str  # value in the commit being validated against

    def describe(self) -> str:
        return self.target if self.kind == "file" else f"search {self.target!r}"


class _Lru(Generic[V]):
    """Bounded memo table; keys name immutable Git objects."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self._data: "OrderedDict[Hashable, V]" = OrderedDict()

    def get(self, key: Hashable, compute: Callable[[], V]) -> V:
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        value = compute()
        self._data[key] = value
        if len(self._data) > self.capacity:
            self._data.popitem(last=False)
        return value


def _incremental(needle: str) -> bool:
    """Whether ``git grep -F -l`` equals byte-substring containment for ``needle``."""
    return bool(needle) and "\n" not in needle


class DependencyTracker:
    """Value-based validation of a transaction's read, write and predicate sets."""

    def __init__(self, repo: Repo, strategy: str = DELTA) -> None:
        if strategy not in (FULL, DELTA):
            raise ValueError(f"unknown strategy {strategy!r}")
        self.repo = repo
        self.strategy = strategy
        self._diffs: _Lru[Changed] = _Lru(64)
        self._contents: _Lru[Dict[str, bytes]] = _Lru(64)
        self._trees: _Lru[Dict[str, str]] = _Lru(2)
        self._greps: _Lru[str] = _Lru(1024)

    # ------------------------------------------------------------ validation
    def stale(self, conn: Any, txn: str, commit: str) -> List[StaleDep]:
        """Dependencies of ``txn`` whose value in ``commit`` differs from the observed one."""
        if self.strategy == FULL or txn.startswith("note:"):
            return self._stale_full(conn, txn, commit)
        snapshot = conn.execute("SELECT snapshot FROM txn WHERE id=?", (txn,)).fetchone()[0]
        return self._stale_delta(conn, txn, snapshot, commit)

    def affected(self, conn: Any, old: str, new: str) -> List[str]:
        """Active transactions that may hold a dependency changed by ``old -> new``.

        Transactions not returned have no dependency on the change, so validating
        them against ``new`` cannot produce a notification they have not received.
        """
        if self.strategy == FULL:
            return [
                r[0] for r in conn.execute(f"SELECT id FROM txn WHERE state IN {_LIVE} ORDER BY id")
            ]
        changed = self._changed(old, new)
        if not changed:
            return []
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS delta_path(path TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM delta_path")
        conn.executemany("INSERT INTO delta_path(path) VALUES (?)", [(p,) for p in changed])
        hits: Set[str] = {
            r[0]
            for r in conn.execute(
                f"SELECT r.txn FROM read_set r JOIN delta_path d ON d.path = r.path "
                f"JOIN txn t ON t.id = r.txn WHERE t.state IN {_LIVE} UNION "
                f"SELECT w.txn FROM write_set w JOIN delta_path d ON d.path = w.path "
                f"JOIN txn t ON t.id = w.txn WHERE t.state IN {_LIVE} UNION "
                f"SELECT n.txn FROM notification n JOIN delta_path d "
                f"ON n.kind = 'file' AND d.path = n.target "
                f"JOIN txn t ON t.id = n.txn WHERE t.state IN {_LIVE}"
            )
        }
        patterns = [
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT p.pattern FROM predicate_read p JOIN txn t ON t.id = p.txn "
                f"WHERE t.state IN {_LIVE}"
            )
        ]
        proj_rows = conn.execute(
            f"SELECT pr.txn, pr.path, pr.query, pr.digest "
            f"FROM projection_read pr JOIN delta_path d ON d.path = pr.path "
            f"JOIN txn t ON t.id = pr.txn WHERE t.state IN {_LIVE}"
        ).fetchall()
        contents: Dict[str, bytes] = {}
        if patterns or proj_rows:
            contents = self._changed_contents(old, new)
        if patterns:
            moved = [
                p
                for p in patterns
                if not _incremental(p)
                or any(
                    (p.encode() in contents[a]) != (p.encode() in contents[b])
                    for a, b in changed.values()
                )
            ]
            for pattern in moved:
                hits.update(
                    r[0]
                    for r in conn.execute(
                        f"SELECT p.txn FROM predicate_read p JOIN txn t ON t.id = p.txn "
                        f"WHERE p.pattern = ? AND t.state IN {_LIVE}",
                        (pattern,),
                    )
                )
        for p_txn, p_path, p_query, p_digest in proj_rows:
            _, new_oid = changed[p_path]
            if new_oid == NULL_OID:
                hits.add(p_txn)
                continue
            new_src = decode_blob_bytes(contents[new_oid])
            if new_src is None:
                hits.add(p_txn)
                continue
            res = evaluate_projection(new_src, p_query)
            if res is None or res.digest != p_digest:
                hits.add(p_txn)
        return sorted(hits)

    # ---------------------------------------------------------------- caches
    def _changed(self, old: str, new: str) -> Changed:
        return self._diffs.get((old, new), lambda: self.repo.changed(old, new))

    def _changed_contents(self, old: str, new: str) -> Dict[str, bytes]:
        """Old and new contents of every blob in ``diff(old, new)`` (one batch read)."""
        return self._contents.get(
            (old, new),
            lambda: self.repo.cat_blobs(
                [oid for pair in self._changed(old, new).values() for oid in pair]
            ),
        )

    def _tree_map(self, commit: str) -> Dict[str, str]:
        return self._trees.get(commit, lambda: self.repo.tree_map(commit))

    def _grep(self, commit: str, pattern: str) -> str:
        return self._greps.get(
            (commit, pattern), lambda: "\n".join(self.repo.grep(commit, pattern))
        )

    # ------------------------------------------------------------ strategies
    @staticmethod
    def _records(conn: Any, txn: str) -> List[Tuple[str, str]]:
        return conn.execute(
            "SELECT path, blob FROM read_set WHERE txn=? UNION "
            "SELECT path, base_blob FROM write_set WHERE txn=? "
            "AND path NOT IN (SELECT path FROM read_set WHERE txn=?) ORDER BY 1",
            (txn, txn, txn),
        ).fetchall()

    @staticmethod
    def _predicates(conn: Any, txn: str) -> List[Tuple[str, str]]:
        return conn.execute(
            "SELECT pattern, result FROM predicate_read WHERE txn=? ORDER BY pattern", (txn,)
        ).fetchall()

    @staticmethod
    def _projections(conn: Any, txn: str) -> List[Tuple[str, str, str, str]]:
        return conn.execute(
            "SELECT path, query, blob, digest FROM projection_read "
            "WHERE txn=? ORDER BY path, query",
            (txn,),
        ).fetchall()

    def _check_projection(
        self,
        query: str,
        old_blob: str,
        old_digest: str,
        current_blob: str,
        blob_cache: Optional[Mapping[str, bytes]] = None,
    ) -> bool:
        if current_blob == old_blob:
            return False
        if current_blob == NULL_OID or old_blob == NULL_OID:
            return True
        raw = (
            blob_cache[current_blob]
            if blob_cache is not None and current_blob in blob_cache
            else self.repo.cat_blobs([current_blob])[current_blob]
        )
        src = decode_blob_bytes(raw)
        if src is None:
            return True
        res = evaluate_projection(src, query)
        return res is None or res.digest != old_digest

    def _stale_full(self, conn: Any, txn: str, commit: str) -> List[StaleDep]:
        tree = self._tree_map(commit)
        found: List[StaleDep] = []
        seen_files: Set[str] = set()
        for path, observed in self._records(conn, txn):
            current = tree.get(path, NULL_OID)
            if current != observed:
                found.append(StaleDep("file", path, observed, current))
                seen_files.add(path)
        for path, query, old_blob, old_digest in self._projections(conn, txn):
            if path in seen_files:
                continue
            current = tree.get(path, NULL_OID)
            if self._check_projection(query, old_blob, old_digest, current):
                found.append(StaleDep("file", path, old_blob, current))
                seen_files.add(path)
        for pattern, observed in self._predicates(conn, txn):
            current = self._grep(commit, pattern)
            if current != observed:
                found.append(StaleDep("search", pattern, observed, current))
        return found

    def _stale_delta(self, conn: Any, txn: str, snapshot: str, commit: str) -> List[StaleDep]:
        changed = self._changed(snapshot, commit)
        if not changed:
            return []
        found: List[StaleDep] = []
        seen_files: Set[str] = set()
        for path, observed in self._records(conn, txn):
            if path in changed and changed[path][1] != observed:
                found.append(StaleDep("file", path, observed, changed[path][1]))
                seen_files.add(path)
        projections = self._projections(conn, txn)
        predicates = self._predicates(conn, txn)
        contents: Dict[str, bytes] = {}
        if predicates or projections:
            contents = self._changed_contents(snapshot, commit)
        for path, query, old_blob, old_digest in projections:
            if path not in changed or path in seen_files:
                continue
            current = changed[path][1]
            if self._check_projection(query, old_blob, old_digest, current, contents):
                found.append(StaleDep("file", path, old_blob, current))
                seen_files.add(path)
        for pattern, observed in predicates:
            if _incremental(pattern):
                needle = pattern.encode()
                result = {p for p in observed.split("\n") if p and p not in changed}
                result.update(p for p, (_, new) in changed.items() if needle in contents[new])
                current = "\n".join(sorted(result))
            else:
                current = self._grep(commit, pattern)
            if current != observed:
                found.append(StaleDep("search", pattern, observed, current))
        return found

    # ---------------------------------------------------------- notification
    @staticmethod
    def notify(conn: Any, txn: str, cause: str, deps: List[StaleDep]) -> List[StaleDep]:
        """Queue one notification per newly stale dependency; returns the new ones."""
        fresh = []
        for dep in deps:
            conn.execute(
                "DELETE FROM notification WHERE txn=? AND kind=? AND target=? "
                "AND new_value<>? AND delivered=1",
                (txn, dep.kind, dep.target, dep.new_value),
            )
            cur = conn.execute(
                "INSERT INTO notification(txn, cause, kind, target, old_value, new_value) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(txn, kind, target, new_value) DO NOTHING",
                (txn, cause, dep.kind, dep.target, dep.old_value, dep.new_value),
            )
            if cur.rowcount == 1:
                fresh.append(dep)
        return fresh
