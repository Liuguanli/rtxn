"""bench.store_ablation: the verifier flags each anomaly; the safe stores run clean."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from typing import Any, Dict, List, Optional

from bench import store_ablation as sa

PATHS = 10


def _doc(pubs: List[List[Any]], txns: Dict[str, List[Any]], reads: Dict[str, List[List[int]]],
         notes: Optional[List[List[Any]]] = None) -> Dict[str, Any]:
    doc = sa.empty_doc(PATHS)
    for seq, _, bases in sorted(pubs, key=lambda pub: pub[0]):
        for p, b in bases:
            doc["versions"][p] = [max(doc["versions"][p][0], b + 1), max(doc["versions"][p][1], seq)]
    doc.update({"seq": max((pub[0] for pub in pubs), default=0), "txns": txns, "reads": reads,
                "pubs": pubs, "notes": notes or []})
    return doc


def _txn(name: str, begin: int, reads: List[List[int]], commit: int,
         ack: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
    """Log records of one transaction; reads are [path, version, t1]; ack is [seq, bases, t1]."""
    records: List[Dict[str, Any]] = [{"e": "b", "txn": name, "t0": begin, "t1": begin + 1}]
    records += [{"e": "r", "txn": name, "p": p, "v": v, "t0": t1 - 1, "t1": t1} for p, v, t1 in reads]
    records.append({"e": "c", "txn": name, "w": [], "t0": commit})
    if ack is None:
        records.append({"e": "x", "txn": name, "t0": commit, "t1": commit + 5})
    else:
        records.append({"e": "ack", "txn": name, "seq": ack[0], "bases": ack[1], "t0": commit, "t1": ack[2]})
    return records


def _clean() -> Any:
    """a0.0 writes path 1 (seq 1); later a1.0 reads the new version and writes path 2 (seq 2)."""
    logs = {"a0": _txn("a0.0", 10, [[1, 0, 20]], 30, [1, [[1, 0]], 40]),
            "a1": _txn("a1.0", 50, [[1, 1, 60]], 70, [2, [[2, 0]], 80])}
    doc = _doc([[1, "a0.0", [[1, 0]]], [2, "a1.0", [[2, 0]]]],
               {"a0.0": ["a0", "D", 0], "a1.0": ["a1", "D", 1]},
               {"a0.0": [[1, 0]], "a1.0": [[1, 1]]})
    return logs, doc


ANOMALIES = ("lost_acked", "dup_seq", "order_violations", "lost_updates", "missed_notifications",
             "corrupt", "partial")


class VerifierTest(unittest.TestCase):
    def test_clean_history_has_no_anomaly(self) -> None:
        logs, doc = _clean()
        result = sa.verify(logs, doc)
        self.assertEqual({key: result[key] for key in ANOMALIES}, dict.fromkeys(ANOMALIES, 0))
        self.assertEqual(result["acked"], 2)

    def test_lost_ack(self) -> None:
        logs, doc = _clean()
        doc["pubs"].pop()
        self.assertEqual(sa.verify(logs, doc)["lost_acked"], 1)

    def test_duplicate_seq(self) -> None:
        logs, doc = _clean()
        logs["a1"][-1]["seq"] = 1
        doc["pubs"][1][0] = 1
        self.assertEqual(sa.verify(logs, doc)["dup_seq"], 1)

    def test_order_violation(self) -> None:
        logs, doc = _clean()
        logs["a0"][-1]["seq"], logs["a1"][-1]["seq"] = 2, 1
        doc["pubs"] = [[1, "a1.0", [[2, 0]]], [2, "a0.0", [[1, 0]]]]
        result = sa.verify(logs, doc)
        self.assertEqual((result["order_violations"], result["dup_seq"]), (1, 0))

    def test_write_write_race(self) -> None:
        logs = {"a0": _txn("a0.0", 10, [[3, 0, 20]], 30, [1, [[1, 0]], 40]),
                "a1": _txn("a1.0", 12, [[4, 0, 22]], 32, [2, [[1, 0]], 42])}
        doc = _doc([[1, "a0.0", [[1, 0]]], [2, "a1.0", [[1, 0]]]],
                   {"a0.0": ["a0", "D", 0], "a1.0": ["a1", "D", 0]},
                   {"a0.0": [[3, 0]], "a1.0": [[4, 0]]})
        self.assertEqual(sa.verify(logs, doc)["lost_updates"], 1)

    def test_stale_read_accepted(self) -> None:
        logs, doc = _clean()
        logs["a1"][1]["v"] = 0
        doc["reads"]["a1.0"] = [[1, 0]]
        self.assertEqual(sa.verify(logs, doc)["lost_updates"], 1)

    def test_missed_notification(self) -> None:
        logs = {"a0": _txn("a0.0", 10, [[1, 0, 20]], 30, [1, [[1, 0]], 40]),
                "a1": _txn("a1.0", 12, [[1, 0, 15]], 70)}
        txns = {"a0.0": ["a0", "D", 0], "a1.0": ["a1", "X", 0]}
        reads = {"a0.0": [[1, 0]], "a1.0": [[1, 0]]}
        missed = sa.verify(logs, _doc([[1, "a0.0", [[1, 0]]]], txns, reads))
        self.assertEqual((missed["missed_notifications"], missed["notes_expected"]), (1, 1))
        notified = sa.verify(logs, _doc([[1, "a0.0", [[1, 0]]]], txns, reads, [["a1.0", 1, 1]]))
        self.assertEqual(notified["missed_notifications"], 0)

    def test_publication_without_notification_is_partial(self) -> None:
        logs, doc = _clean()
        doc["txns"]["a2.0"] = ["a2", "A", 0]
        doc["reads"]["a2.0"] = [[2, 0]]
        self.assertEqual(sa.verify(logs, doc)["partial"], 1)

    def test_torn_json_is_corrupt(self) -> None:
        root = tempfile.mkdtemp(prefix="rtxn-ablation-test-")
        try:
            with open(os.path.join(root, "state.json"), "w") as handle:
                handle.write('{"seq": 1, "versions": [[0, 0]')
            self.assertIsNone(sa.load_store(sa.FLOCK, root, PATHS))
            client = sa.JsonClient(sa.FLOCK, root, "a0", sa.no_hook)
            try:
                with self.assertRaises(sa.Corrupt):
                    client.begin("a0.0")
            finally:
                client.close()
            logs, _ = _clean()
            result = sa.verify(logs, None)
            self.assertEqual((result["corrupt"], result["lost_acked"]), (1, ""))
        finally:
            shutil.rmtree(root, ignore_errors=True)


def _plan(backends: tuple, pg: str = "") -> Any:
    crash_s = 3.0 if os.name == "nt" else 1.0
    return sa.Plan(backends=backends, agents=(3,), history=(100,), seconds=0.6, trials=1,
                   crash_agents=3, crash_seconds=crash_s, stuck_seconds=2.0,
                   workload=sa.Workload(think_ms=1.0), seed="test", pg=pg)


class Runs(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="rtxn-ablation-test-")

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def assert_clean(self, rows: List[Dict[str, Any]]) -> None:
        for row in rows:
            with self.subTest(backend=row["backend"]):
                self.assertGreater(row["acked"], 0)
                self.assertEqual({key: row[key] for key in ANOMALIES}, dict.fromkeys(ANOMALIES, 0))
                self.assertEqual(row["hung"], 0)

    def run_clean(self, plan: Any) -> None:
        doc = sa.prefill_doc(plan.workload, 100, plan.seed)
        self.assert_clean([sa.concurrency_row(plan, backend, self.root, doc, 3, 100)
                           for backend in plan.backends])


class RunTest(Runs):
    def test_sqlite_and_json_atomic_run_clean(self) -> None:
        self.run_clean(_plan((sa.SQLITE, sa.ATOMIC)))

    def test_sqlite_recovers_from_a_crash_inside_commit(self) -> None:
        row = sa.crash_trial(_plan((sa.SQLITE,)), sa.SQLITE, self.root, 0, (0, "half", 0.02))
        self.assertEqual((row["hit"], row["outcome"]), (1, "recovered"))
        self.assertEqual((row["corrupt"], row["partial"], row["lost_acked"]), (0, 0, 0))


def _pg_url() -> str:
    url = os.environ.get("RTXN_STORE", "")
    if not url.startswith("postgres"):
        return ""
    try:
        import psycopg  # noqa: F401
    except ImportError:
        return ""
    return url


@unittest.skipUnless(_pg_url(), "set RTXN_STORE to a PostgreSQL URL and install psycopg")
class PgRunTest(Runs):
    def test_pg_runs_clean(self) -> None:
        self.run_clean(_plan((sa.PG,), _pg_url()))


if __name__ == "__main__":
    unittest.main()
