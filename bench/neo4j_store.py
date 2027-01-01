"""Native Neo4j adapter for the metadata experiment, not a runtime store."""

from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, Sequence

import neo4j
from neo4j.exceptions import DriverError, Neo4jError

from bench.common import Busy, StoreError


def driver() -> neo4j.Driver:
    try:
        uri = os.environ["RTXN_NEO4J_URI"]
        password = os.environ["RTXN_NEO4J_PASSWORD"]
    except KeyError as exc:
        raise ValueError(f"Set {exc.args[0]} for a dedicated scratch graph") from exc
    return neo4j.GraphDatabase.driver(
        uri, auth=(os.getenv("RTXN_NEO4J_USER", "neo4j"), password),
        telemetry_disabled=True, max_transaction_retry_time=0, connection_timeout=5,
    )


def server_version() -> str:
    with driver() as db, db.session(database="neo4j") as session:
        name, version = session.run(
            "CALL dbms.components() YIELD edition, versions RETURN edition, versions[0]"
        ).single(strict=True)
    return f"Neo4j {name} {version} with neo4j {neo4j.__version__}"


SCHEMA = (
    "CREATE CONSTRAINT IF NOT EXISTS FOR (h:RxHead) REQUIRE h.run IS UNIQUE",
    "CREATE CONSTRAINT IF NOT EXISTS FOR (i:RxItem) REQUIRE (i.run, i.path) IS UNIQUE",
    "CREATE CONSTRAINT IF NOT EXISTS FOR (t:RxTxn) REQUIRE (t.run, t.id) IS UNIQUE",
    "CREATE CONSTRAINT IF NOT EXISTS FOR (p:RxPub) REQUIRE (p.run, p.seq) IS UNIQUE",
    "CREATE INDEX IF NOT EXISTS FOR (t:RxTxn) ON (t.run, t.state)",
)

PREFILL = {
    "item": "CREATE (:RxBench:RxItem {run:$run, path:r[0], version:r[1], seq:r[2]})",
    "txn": "CREATE (:RxBench:RxTxn {run:$run, id:r[0], agent:r[1], state:r[2], snap:r[3]})",
    "read_set": """
        MATCH (t:RxTxn {run:$run, id:r[0]}) MATCH (i:RxItem {run:$run, path:r[1]})
        CREATE (t)-[:OBSERVED {version:r[2]}]->(i)""",
    "publication": """
        MATCH (t:RxTxn {run:$run, id:r[1]})
        CREATE (t)-[:PUBLISHED]->(:RxBench:RxPub {run:$run, seq:r[0]})""",
    "pub_path": """
        MATCH (p:RxPub {run:$run, seq:r[0]}) MATCH (i:RxItem {run:$run, path:r[1]})
        CREATE (p)-[:WROTE {base:r[2]}]->(i)""",
    "notification": """
        MATCH (t:RxTxn {run:$run, id:r[0]}) MATCH (p:RxPub {run:$run, seq:r[1]})
        CREATE (p)-[:NOTIFIED {path:r[2]}]->(t)""",
}


def create_graph(seq: int, tables: Iterable[tuple[str, list[tuple[Any, ...]]]]) -> str:
    run = uuid.uuid4().hex
    with driver() as db, db.session(database="neo4j") as session:
        for statement in SCHEMA:
            session.run(statement).consume()
        session.run("CALL db.awaitIndexes(60)").consume()
        session.run("CREATE (:RxBench:RxHead {run:$run, seq:$seq})", run=run, seq=seq).consume()
        try:
            for table, rows in tables:
                for start in range(0, len(rows), 4000):
                    session.run("UNWIND $rows AS r " + PREFILL[table],
                                run=run, rows=rows[start:start + 4000]).consume()
        except BaseException:
            drop_graph(run)
            raise
    return run


def drop_graph(run: str) -> None:
    if uuid.UUID(hex=run).hex != run:
        raise ValueError("not a benchmark run ID")
    with driver() as db, db.session(database="neo4j") as session:
        session.run("""
            MATCH (n:RxBench {run:$run})
            CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 1000 ROWS
        """, run=run).consume()


def load_graph(run: str, paths: int) -> dict[str, Any] | None:
    """Read the persisted graph, independently of the client acknowledgments."""
    try:
        with driver() as db, db.session(database="neo4j") as session:
            def rows(query: str) -> list[list[Any]]:
                return session.run(query, run=run).values()

            head = rows("MATCH (h:RxHead {run:$run}) RETURN h.seq")
            items = rows("MATCH (i:RxItem {run:$run}) RETURN i.path, i.version, i.seq ORDER BY i.path")
            if not head or [i[0] for i in items] != list(range(paths)):
                return None
            txns = rows("MATCH (t:RxTxn {run:$run}) RETURN t.id, t.agent, t.state, t.snap")
            reads: dict[str, list[list[int]]] = {}
            for txn, path, version in rows("""
                MATCH (t:RxTxn {run:$run})-[r:OBSERVED]->(i:RxItem)
                RETURN t.id, i.path, r.version
            """):
                reads.setdefault(txn, []).append([path, version])
            pubs = rows("""
                MATCH (p:RxPub {run:$run})
                OPTIONAL MATCH (t:RxTxn)-[:PUBLISHED]->(p)
                OPTIONAL MATCH (p)-[w:WROTE]->(i:RxItem)
                WITH p, t, w, i ORDER BY i.path
                RETURN p.seq, t.id, collect(CASE WHEN w IS NOT NULL THEN [i.path, w.base] END)
                ORDER BY p.seq
            """)
            notes = rows("""
                MATCH (p:RxPub {run:$run})-[n:NOTIFIED]->(t:RxTxn)
                RETURN t.id, p.seq, n.path
            """)
            if head[0][0] != (pubs[-1][0] if pubs else 0):
                return None
            return {"seq": head[0][0], "versions": [row[1:] for row in items],
                    "txns": {row[0]: row[1:] for row in txns}, "reads": reads,
                    "pubs": pubs, "notes": notes}
    except (DriverError, Neo4jError):
        return None


# A temporary property takes the write lock until transaction end. Subsequent
# matches depend on the locked head, not an earlier read-committed snapshot.
LOCK = """
    MATCH (h:RxHead {run:$run}) SET h.guard = true REMOVE h.guard WITH h
"""


class GraphClient:
    def __init__(self, run: str, agent: str, hook: Callable[[str], None]) -> None:
        self.run, self.agent, self.hook = run, agent, hook
        self.torn = 0
        self.db = driver()
        self.session = self.db.session(database="neo4j")
        self.session.run("RETURN 1").consume()  # Connect before the shared start barrier.

    def close(self) -> None:
        self.session.close()
        self.db.close()

    @contextmanager
    def atomic(self) -> Iterator[neo4j.Transaction]:
        try:
            with self.session.begin_transaction() as tx:
                yield tx
                tx.commit()
        except (DriverError, Neo4jError) as error:
            code = getattr(error, "code", None) or type(error).__name__
            raise (Busy if "LockAcquisitionTimeout" in code else StoreError)(code) from error

    def begin(self, txn: str) -> None:
        with self.atomic() as tx:
            tx.run(LOCK + """
                CREATE (:RxBench:RxTxn {run:h.run, id:$txn, agent:$agent, state:'A', snap:h.seq})
            """, run=self.run, txn=txn, agent=self.agent).consume()

    def read(self, txn: str, path: int) -> int:
        with self.atomic() as tx:
            result = tx.run(LOCK + """
                MATCH (t:RxTxn {run:h.run, id:$txn}) MATCH (i:RxItem {run:h.run, path:$path})
                MERGE (t)-[r:OBSERVED]->(i) SET r.version = i.version RETURN r.version
            """, run=self.run, txn=txn, path=path)
            return result.single(strict=True)[0]

    def commit(self, txn: str, writes: Sequence[int]) -> tuple[int, list[list[int]]] | None:
        with self.atomic() as tx:
            row = tx.run(LOCK + """
                MATCH (t:RxTxn {run:h.run, id:$txn, state:'A'})
                WITH h, t, EXISTS {
                    MATCH (t)-[r:OBSERVED]->(i:RxItem) WHERE i.version <> r.version
                } AS stale
                UNWIND $writes AS path MATCH (i:RxItem {run:h.run, path:path})
                RETURN h.seq, t.snap, stale, collect([i.path, i.version, i.seq])
            """, run=self.run, txn=txn, writes=writes).single()
            if row is None or len(row[3]) != len(writes):
                raise StoreError(f"invalid transaction or write set for {txn}")
            last, snap, stale, items = row
            if stale or any(seq > snap for _, _, seq in items):
                tx.run("MATCH (t:RxTxn {run:$run, id:$txn}) SET t.state='X'",
                       run=self.run, txn=txn).consume()
                return None
            self.hook("checked")
            versions = {p: v for p, v, _ in items}
            bases = [[p, versions[p]] for p in writes]
            self._publish(tx, txn, last + 1, bases)
            return last + 1, bases

    def _publish(self, tx: neo4j.Transaction, txn: str, seq: int, bases: list[list[int]]) -> None:
        params = {"run": self.run, "txn": txn, "seq": seq, "bases": bases}
        tx.run("""
            UNWIND $bases AS b MATCH (i:RxItem {run:$run, path:b[0]})
            SET i.version = i.version + 1, i.seq = $seq
        """, params).consume()
        self.hook("bumped")
        tx.run("""
            MATCH (h:RxHead {run:$run}) MATCH (t:RxTxn {run:$run, id:$txn})
            SET h.seq = $seq
            CREATE (t)-[:PUBLISHED]->(p:RxBench:RxPub {run:$run, seq:$seq})
            WITH p UNWIND $bases AS b MATCH (i:RxItem {run:$run, path:b[0]})
            CREATE (p)-[:WROTE {base:b[1]}]->(i)
        """, params).consume()
        self.hook("half")
        tx.run("""
            MATCH (t:RxTxn {run:$run, id:$txn})-[:PUBLISHED]->(p:RxPub {seq:$seq})
            SET t.state = 'D'
            WITH p, t MATCH (p)-[:WROTE]->(i:RxItem)<-[:OBSERVED]-(other:RxTxn)
            WHERE other <> t AND other.state = 'A'
            CREATE (p)-[:NOTIFIED {path:i.path}]->(other)
        """, params).consume()
        self.hook("final")
