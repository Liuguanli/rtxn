"""The optional graph adapter must implement the existing store protocol."""

from __future__ import annotations

import os
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from dataclasses import asdict

from bench import store_ablation as sa
from bench import store_review as review


class ReviewPlanTests(unittest.TestCase):
    def test_graph_runs_cannot_overwrite_the_paper_archive(self) -> None:
        plan = sa.make_plan(sa.parse(["--backends", "neo4j", "--quick"]))
        self.assertEqual(plan.backends, ("neo4j",))
        self.assertNotIn("neo4j", sa.make_plan(sa.parse([])).backends)
        with self.assertRaisesRegex(SystemExit, "output"):
            sa.main(["--backends", "sqlite,neo4j", "--no-crash"])

    def test_balanced_seeds_order_and_crash_injections(self) -> None:
        cases = list(review.schedule())
        for history in sa.HISTORY:
            for agents in sa.AGENTS:
                group = [c for c in cases if c.trial < 0 and (c.agents, c.history) == (agents, history)]
                for seed in ("0", "1", "2"):
                    self.assertCountEqual([c.backend for c in group if c.seed == seed], review.DATABASES)
                for pos in range(3):
                    self.assertCountEqual([c.backend for c in group[pos::3]], review.DATABASES)
        for backend in review.DATABASES:
            crashes = [c for c in cases if c.backend == backend and c.trial >= 0]
            self.assertEqual([c.crash for c in crashes], sa.crash_schedule(review.plan()))
            self.assertEqual(Counter(c.crash[1] for c in crashes), dict.fromkeys(sa.POINTS, 5))

    def test_slow_probe_ack_and_incomplete_publication(self) -> None:
        self.assertEqual(sa.Probe(10, 5_000_000_010, 5).outcome(5), "recovered")
        self.assertEqual(sa.Probe(10, 5_000_000_011, 5).outcome(5), "stuck")
        logs = {"a0": [{"e": "c", "txn": "writer", "w": [0, 1]},
                       {"e": "ack", "txn": "writer", "seq": 1, "bases": [[0, 0], [1, 0]]}]}
        state = sa.empty_doc(2)
        state["pubs"] = [[1, "writer", [[0, 0]]]]
        self.assertEqual(review.ack_mismatches(logs, state), 1)

    def test_recovery_requires_one_matching_kill_and_rollback(self) -> None:
        case = next(c for c in review.schedule() if c.trial >= 0)
        victim = f"a{case.crash[0]}"
        logs = {f"a{i}": [{"e": "b", "txn": f"a{i}.0", "t0": 1}] for i in range(case.agents)}
        txn = victim + ".0"
        state = sa.empty_doc(1)
        sa.doc_begin(state, txn, victim)
        run = sa.Run(0, exits=dict.fromkeys(logs, 0))
        raw = {"state": state, "logs": logs, "probe": asdict(sa.Probe(10, 30, 1)),
               "load1": 0, "seconds": sa.CRASH_SECONDS, "run": asdict(run)}
        self.assertEqual(review.score(case, raw)["clean_hit"], 0)
        logs[victim].append({"e": "crash", "txn": txn, "point": case.crash[1], "t": 1_500_000_000})
        run.exits[victim], run.killed = sa.KILL_CODE, 1
        raw["run"] = asdict(run)
        self.assertEqual(review.score(case, raw)["clean_hit"], 1)
        other = next(a for a in logs if a != victim)
        raw["run"]["exits"][other] = sa.KILL_CODE
        with self.assertRaisesRegex(ValueError, "inconsistent exits"):
            review.score(case, raw)
        raw["run"]["killed"] = 2
        self.assertEqual(review.score(case, raw)["clean_hit"], 0)
        raw["run"] = asdict(run)
        self.assertEqual(review.score(case, {**raw, "logs": {**logs, other: []}})["clean_hit"], 0)
        sa.doc_commit(state, txn, [0], sa.no_hook)
        self.assertEqual(review.score(case, raw)["clean_hit"], 0)

    def test_mismatched_lock_budget_or_provenance_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "lock"):
            review.check_timeout({"db.lock.acquisition.timeout": "0s"})
        with self.assertRaisesRegex(ValueError, "configuration"):
            review.check_manifest({"plan": {"workload": {"reads": 99}}, "seeds": ["0"]})


@unittest.skipUnless(os.environ.get("RTXN_NEO4J_URI"), "set RTXN_NEO4J_URI for a scratch graph")
class GraphProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.work = sa.Workload(paths=12, reads=3, writes=2, hot=3)
        self.doc = sa.prefill_doc(self.work, 8, "matched")
        self.location = sa.create_store("neo4j", "", self.doc, "")
        self.addCleanup(sa.drop_store, "neo4j", self.location)

    def client(self, agent: str, hook=sa.no_hook):
        client = sa.open_client("neo4j", self.location, agent, hook, self.work)
        self.addCleanup(client.close)
        return client

    def test_namespace_cleanup_leaves_prefilled_peer_intact(self) -> None:
        peer = sa.create_store("neo4j", "", self.doc, "")
        sa.drop_store("neo4j", peer)
        state = sa.load_store("neo4j", self.location, self.work.paths)
        self.assertEqual(state["txns"], self.doc["txns"])
        self.assertEqual(state["versions"], self.doc["versions"])
        for txn, paths in self.doc["reads"].items():
            self.assertCountEqual(state["reads"][txn], paths)
        for seq, txn, bases in self.doc["pubs"]:
            self.assertEqual(state["pubs"][seq - 1], [seq, txn, sorted(bases)])

    def test_stale_reads_blind_writes_and_exact_notifications(self) -> None:
        reader, writer, blind = (self.client(agent) for agent in "rwb")
        reader.begin("r")
        blind.begin("b")
        for path in (0, 1, 1):
            self.assertEqual(reader.read("r", path), self.doc["versions"][path][0])
        writer.begin("w")
        writer.read("w", 0)
        seq, bases = writer.commit("w", [1, 0])
        self.assertEqual(seq, 9)
        self.assertEqual(bases, [[p, self.doc["versions"][p][0]] for p in (1, 0)])
        self.assertIsNone(reader.commit("r", [3, 4]))
        self.assertIsNone(blind.commit("b", [0, 2]))
        state = sa.load_store("neo4j", self.location, self.work.paths)
        self.assertCountEqual(state["notes"], [["r", 9, 0], ["r", 9, 1]])
        self.assertEqual(state["pubs"][-1], [9, "w", list(reversed(bases))])
        self.assertEqual(state["txns"]["b"][1], "X")
        self.assertEqual(sa.partial(state), 0)

    def test_failure_at_each_publication_step_rolls_back(self) -> None:
        for point in sa.POINTS:
            def interrupt(step: str) -> None:
                if step == point:
                    raise RuntimeError("injected stop")

            with self.subTest(point=point), closing(
                sa.open_client("neo4j", self.location, point, interrupt, self.work)
            ) as client:
                client.begin(point)
                with self.assertRaisesRegex(RuntimeError, "injected stop"):
                    client.commit(point, [0, 1])
                state = sa.load_store("neo4j", self.location, self.work.paths)
                self.assertEqual(state["versions"], self.doc["versions"])
                self.assertEqual(state["seq"], self.doc["seq"])
                self.assertEqual(state["txns"][point][1], "A")

    def test_spawned_agents_share_a_single_history(self) -> None:
        plan = sa.Plan(("neo4j",), (3,), (8,), 1.5, 0, 3, 1.0, 5.0, self.work, "matched")
        with tempfile.TemporaryDirectory() as tmp:
            row = sa.concurrency_row(plan, "neo4j", tmp, self.doc, 3, 8)
        self.assertGreater(row["commits"], 0)
        for key in (*sa.CRASH_COUNTS, "errors", "hung"):
            self.assertEqual(row[key], 0, key)
