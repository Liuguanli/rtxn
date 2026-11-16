"""bench.robust: the order check, and its faults on one recorded CooperBench semantic
conflict (dspy 8563, features 1+2)."""
import logging
import math
import unittest

from bench import realbench as rb
from bench import robust
from bench.realbench_agents import storm_manager
from bench.realbench_data import claim_plane, task

JOB = ("dspy_task", "8563", (1, 2), "semantic", 1)


def baselines_missing():
    try:
        storm_manager()
        claim_plane()
    except ImportError as exc:
        return str(exc)
    return ""


class OrderCheck(unittest.TestCase):
    def test_serial_history_has_no_anomaly(self):
        chains = {"p": [(1, True), (2, True)]}
        self.assertEqual(robust.anomaly(chains, [(1, "p", 0), (2, "p", 1)]), "none")

    def test_lost_update_is_g2(self):
        chains = {"p": [(1, True), (2, True)]}
        self.assertEqual(robust.anomaly(chains, [(1, "p", 0), (2, "p", 0)]), "G2")

    def test_read_of_an_overwritten_version_is_g1(self):
        chains = {"p": [(1, False), (2, True), (1, True)]}
        self.assertEqual(robust.anomaly(chains, [(2, "p", 1), (1, "p", 2)]), "G1")

    def test_write_cycle_is_g0(self):
        chains = {"p": [(1, True), (2, True)], "q": [(2, True), (1, True)]}
        self.assertEqual(robust.anomaly(chains, [(1, "p", 0), (2, "p", 1)]), "G0")

    def test_unknown_read_is_unmapped(self):
        self.assertEqual(robust.anomaly({"p": [(1, True)]}, [(1, "p", -1)]), "unmapped")


@unittest.skipIf(baselines_missing(), baselines_missing())
class Faults(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.INFO)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.t = task(*JOB[:2])

    def run_job(self, method, fault):
        return robust.run(self.t, JOB[2], method, JOB[4], JOB[3], fault)

    def test_normal_runs_match_the_replay(self):
        for method in ("reactive", "storm"):
            row = self.run_job(method, "none")
            same = rb.run(self.t, JOB[2], method, JOB[4], JOB[3])
            for field in rb.FIELDS[:-1]:
                a, b = row[field], same[field]
                if not (isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b)):
                    self.assertEqual(a, b, (method, field))
            self.assertEqual(row["stuck"], "")
        self.assertEqual(self.run_job("reactive", "none")["order"], "none")

    def test_rtxn_recovery_sends_every_notification_a_crash_owed(self):
        row = self.run_job("reactive", "crash")
        self.assertGreater(row["crashes"], 0)
        self.assertEqual(row["signaled"], row["owed"])
        self.assertEqual((row["lost"], row["broken"], row["stuck"]), (0, 0, ""))

    def test_without_the_intent_recovery_sends_none_but_commit_stays_safe(self):
        row = self.run_job("reactive", "crash-nointent")
        self.assertGreater(row["crashes"], 0)
        self.assertEqual(row["signaled"], 0)
        self.assertLessEqual(row["late"], row["owed"])
        self.assertEqual((row["lost"], row["broken"], row["stuck"]), (0, 0, ""))

    def test_a_dead_agent_leaves_nothing_in_rtxn_main(self):
        row = self.run_job("reactive", "death")
        self.assertEqual(row["residue"], 0)
        storm = self.run_job("storm", "death")
        self.assertTrue(math.isnan(storm["residue"]) or storm["residue"] > 0)


if __name__ == "__main__":
    unittest.main()
