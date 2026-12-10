"""Unit and TLC integration tests for formal/AgentConcurrency.tla and formal/check.py."""

from __future__ import annotations

import csv
import os
import tempfile
import unittest
from dataclasses import replace

from formal import check


class TestFormalVerification(unittest.TestCase):
    def test_tla_spec_and_configs_present(self) -> None:
        self.assertTrue(os.path.exists(check.SPEC_FILE))
        with open(check.SPEC_FILE, encoding="utf-8") as handle:
            spec_text = handle.read()
        for token in (
            "SnapshotConsistency",
            "CommitConsistency",
            "ConflictDetection",
            "NotificationIntegrity",
            "DeliverNotification",
            "ValidateLockFree",
            "PrepareIntent",
            "ExecuteRefCAS",
            "CoordinatorCrash",
            "CoordinatorRecover",
        ):
            self.assertIn(token, spec_text)
        for cfg in check.MODELS:
            cfg_path = os.path.join(check.FORMAL_DIR, cfg.cfg_file)
            self.assertTrue(os.path.exists(cfg_path), f"Missing {cfg_path}")

    def test_canonical_cross_file_example_git_vs_rtxn(self) -> None:
        """Agent 1 reads FA@v1 and modifies FB; Agent 2 modifies FA and commits FA@v2."""
        # 1. Baseline Git permits Agent 1's stale commit on FB
        git_res = check.explore_reference_model(
            mode="git", num_agents=2, num_files=2, max_commits=2, check_conflict=False
        )
        self.assertEqual(git_res.violated_invariant, "CommitConsistency")
        self.assertGreater(len(git_res.trace), 0)

        # 2. Baseline Git also fails ConflictDetection as soon as FA@v2 lands
        git_cd = check.explore_reference_model(
            mode="git", num_agents=2, num_files=2, max_commits=2, check_conflict=True
        )
        self.assertEqual(git_cd.violated_invariant, "ConflictDetection")

    def test_proposed_rtxn_exhaustive_with_delayed_notify_and_crashes(self) -> None:
        """Proposed rtxn satisfies all invariants under delayed notices, races, and crashes."""
        rtxn_res = check.explore_reference_model(
            mode="rtxn",
            num_agents=2,
            num_files=2,
            max_commits=3,
            enable_crash=True,
            check_conflict=True,
        )
        self.assertIsNone(rtxn_res.violated_invariant)
        self.assertEqual(rtxn_res.distinct_states, 49255)

    def test_scope_boundary_unreread_semantic_drift(self) -> None:
        """Skipping re-read while keeping old context violates CommitConsistency."""
        drift_res = check.explore_reference_model(
            mode="rtxn",
            num_agents=2,
            num_files=2,
            max_commits=2,
            enable_crash=False,
            check_conflict=False,
            allow_unreread_semantic_drift=True,
        )
        self.assertEqual(drift_res.violated_invariant, "CommitConsistency")

    def test_negative_invariants_and_mode_validation(self) -> None:
        with self.assertRaises(ValueError):
            check.explore_reference_model(mode="invalid")

        base = check.initial_state()
        bad_snap_ag = replace(base.agents[0], state="ACTIVE", ws_snap=(9, 9))
        bad_snap = replace(base, agents=(bad_snap_ag, base.agents[1]))
        self.assertEqual(check.check_invariants(bad_snap, "rtxn"), "SnapshotConsistency")

        bad_vr_ag = replace(base.agents[0], state="ACTIVE", view_reads=(2, 0))
        bad_vr = replace(base, agents=(bad_vr_ag, base.agents[1]))
        self.assertEqual(check.check_invariants(bad_vr, "rtxn"), "SnapshotConsistency")

        act_ag = replace(base.agents[0], state="ACTIVE")
        lost_notif = replace(
            base,
            agents=(act_ag, base.agents[1]),
            notified_since_refresh=frozenset({(0, 0)}),
            notif_pending=frozenset(),
        )
        self.assertEqual(check.check_invariants(lost_notif, "rtxn"), "NotificationIntegrity")

    def test_jar_sha256_verification_rejects_tampered_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_jar = os.path.join(tmp, "bad.jar")
            missing_jar = os.path.join(tmp, "missing.jar")
            self.assertIsNone(check.ensure_tla2tools_jar(jar_path=missing_jar, download=False))
            with open(bad_jar, "wb") as handle:
                handle.write(b"not-a-valid-tla2tools-jar")
            with self.assertRaises(ValueError):
                check.ensure_tla2tools_jar(jar_path=bad_jar, download=False)
            with self.assertRaises(ValueError):
                check.run_tlc_config("java", bad_jar, check.MODELS[0])

    def test_official_tlc_quick_suite_if_available(self) -> None:
        java_exe = check.find_java()
        jar_path = check.ensure_tla2tools_jar(download=False)
        if java_exe is None or jar_path is None:
            self.skipTest("Java or cached tla2tools.jar unavailable for offline test")
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "formal_quick.csv")
            outcomes = check.run_tlc_suite(quick=True, download_jar=False, out_csv=csv_path)
            self.assertEqual(len(outcomes), 3)
            self.assertEqual(outcomes[0].actual_verdict, "COUNTEREXAMPLE")
            self.assertEqual(outcomes[0].violated_invariant, "CommitConsistency")
            self.assertEqual(outcomes[1].actual_verdict, "COUNTEREXAMPLE")
            self.assertEqual(outcomes[1].violated_invariant, "ConflictDetection")
            self.assertEqual(outcomes[2].actual_verdict, "PASS")
            self.assertEqual(outcomes[2].distinct_states, 49255)
            with open(csv_path, encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 3)
        leaked = [name for name in os.listdir(check.FORMAL_DIR) if "_TTrace_" in name]
        self.assertEqual(leaked, [])


if __name__ == "__main__":
    unittest.main()
