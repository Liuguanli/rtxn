"""Unit and TLC integration tests for formal/AgentConcurrency.tla and formal/check.py."""

from __future__ import annotations

import contextlib
import csv
import importlib.util
import io
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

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

    def test_all_table1_baselines_and_ablation(self) -> None:
        """Every Table 1 baseline/ablation matches its exact safety/liveness profile."""
        # Merge queue: snapshot ok, cross-file CommitConsistency violated
        mq = check.explore_reference_model(mode="mq", check_conflict=False)
        self.assertEqual(mq.violated_invariant, "CommitConsistency")

        # STORM: shared workspace violates SnapshotConsistency and CommitConsistency
        storm_snap = check.explore_reference_model(mode="storm", check_conflict=False)
        self.assertEqual(storm_snap.violated_invariant, "SnapshotConsistency")
        storm_com = check.explore_reference_model(
            mode="storm", check_snapshot=False, check_conflict=False
        )
        self.assertEqual(storm_com.violated_invariant, "CommitConsistency")

        # Claim Plane: disjoint file claims miss undeclared cross-file reads
        claim = check.explore_reference_model(mode="claim", check_conflict=False)
        self.assertEqual(claim.violated_invariant, "CommitConsistency")

        # CoAgent: streaming violates SnapshotConsistency; launch-order violates CommitConsistency
        ca_snap = check.explore_reference_model(mode="coagent", check_conflict=False)
        self.assertEqual(ca_snap.violated_invariant, "SnapshotConsistency")
        ca_ord = check.explore_reference_model(mode="coagent_wt", check_conflict=False)
        self.assertEqual(ca_ord.violated_invariant, "CommitConsistency")

        # OCC & CTR: pass Snapshot/Commit/Conflict safety, fail InFlightNotification
        occ_ok = check.explore_reference_model(mode="occ", max_commits=3)
        self.assertIsNone(occ_ok.violated_invariant)
        self.assertEqual(occ_ok.distinct_states, 32533)
        occ_nf = check.explore_reference_model(mode="occ", check_inflight_notify=True)
        self.assertEqual(occ_nf.violated_invariant, "InFlightNotification")

        ctr_ok = check.explore_reference_model(mode="ctr", max_commits=3)
        self.assertIsNone(ctr_ok.violated_invariant)
        self.assertEqual(ctr_ok.distinct_states, 43783)
        ctr_nf = check.explore_reference_model(mode="ctr", check_inflight_notify=True)
        self.assertEqual(ctr_nf.violated_invariant, "InFlightNotification")

        # Merge queue with covering test gate passes CommitConsistency
        mq_tested = check.explore_reference_model(
            mode="mq", check_conflict=False, test_covers_stale_dep=True
        )
        self.assertIsNone(mq_tested.violated_invariant)
        self.assertEqual(mq_tested.distinct_states, 15685)

        # Unconditional C1 guarantee holds even when C2 agents ignore refresh diffs (R5b)
        c1_uncond = check.explore_reference_model(
            mode="rtxn",
            max_commits=3,
            enable_crash=True,
            check_c1_only=True,
            check_conflict=False,
            check_inflight_notify=True,
            allow_unreread_semantic_drift=True,
        )
        self.assertIsNone(c1_uncond.violated_invariant)
        self.assertEqual(c1_uncond.distinct_states, 75931)

        # C2 with covering test gate also passes full CommitConsistency across R5b
        c2_tested = check.explore_reference_model(
            mode="rtxn",
            max_commits=3,
            enable_crash=True,
            check_inflight_notify=True,
            allow_unreread_semantic_drift=True,
            test_covers_stale_dep=True,
        )
        self.assertIsNone(c2_tested.violated_invariant)
        self.assertEqual(c2_tested.distinct_states, 72961)

        # 2PC ablation without pre-CAS intent row: loses post-CAS notifications on crash
        no_int = check.explore_reference_model(
            mode="rtxn_nointent", enable_crash=True, check_inflight_notify=True
        )
        self.assertEqual(no_int.violated_invariant, "InFlightNotification")

    def test_proposed_rtxn_exhaustive_with_delayed_notify_and_crashes(self) -> None:
        """Proposed rtxn satisfies all invariants under delayed notices, races, and crashes."""
        rtxn_res = check.explore_reference_model(
            mode="rtxn",
            num_agents=2,
            num_files=2,
            max_commits=3,
            enable_crash=True,
            check_conflict=True,
            check_inflight_notify=True,
        )
        self.assertIsNone(rtxn_res.violated_invariant)
        self.assertEqual(rtxn_res.distinct_states, 64267)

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

    def test_refresh_comparisons_change_only_protocol_within_each_pair(self) -> None:
        folder = Path(check.FORMAL_DIR)
        matrix = folder.parent / "results/section4/refresh.csv"
        with matrix.open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        pairs: dict[str, dict[str, str]] = {}
        for row in rows:
            mode = row["mode"]
            cfg = (folder / row["config"]).read_text(encoding="utf-8")
            self.assertIn(f'Mode = "{mode}"', cfg)
            pair = pairs.setdefault(row["scenario"], {})
            self.assertNotIn(mode, pair)
            pair[mode] = cfg.replace(f'Mode = "{mode}"', 'Mode = "paired"')
        for scenario, pair in pairs.items():
            with self.subTest(scenario=scenario):
                self.assertEqual(set(pair), {"ctr", "rtxn"})
                self.assertEqual(pair["ctr"], pair["rtxn"])
        ignored = pairs["ignored"]["rtxn"]
        self.assertEqual(
            ignored.replace("TestCoversStaleDep = FALSE", "TestCoversStaleDep = TRUE"),
            pairs["covered"]["rtxn"],
        )
        self.assertEqual(
            ignored.replace(
                "AllowUncooperativeC2 = TRUE", "AllowUncooperativeC2 = FALSE"
            ),
            pairs["repair"]["rtxn"],
        )

    def test_negative_invariants_and_mode_validation(self) -> None:
        with self.assertRaises(ValueError):
            check.explore_reference_model(mode="invalid")

        base = check.initial_state()
        bad_snap_ag = replace(base.agents[0], state="ACTIVE", ws_snap=(9, 9))
        bad_snap = replace(base, agents=(bad_snap_ag, base.agents[1]))
        self.assertEqual(
            check.check_invariants(bad_snap, "rtxn"), "SnapshotConsistency"
        )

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
        self.assertEqual(
            check.check_invariants(lost_notif, "rtxn"), "NotificationIntegrity"
        )

    def test_jar_sha256_verification_rejects_tampered_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_jar = os.path.join(tmp, "bad.jar")
            missing_jar = os.path.join(tmp, "missing.jar")
            self.assertIsNone(
                check.ensure_tla2tools_jar(jar_path=missing_jar, download=False)
            )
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
            traces_dir = os.path.join(tmp, "traces")
            outcomes = check.run_tlc_suite(
                quick=True,
                download_jar=False,
                out_csv=csv_path,
                traces_dir=traces_dir,
            )
            self.assertEqual(len(outcomes), 18)
            self.assertEqual(len(os.listdir(traces_dir)), 18)
            with open(
                os.path.join(traces_dir, "baseline-git-commit.log"), encoding="utf-8"
            ) as handle:
                git_log = handle.read()
            self.assertIn("Error: Invariant CommitConsistency is violated.", git_log)
            self.assertIn("State 1: <Initial predicate>", git_log)
            self.assertNotIn("Parsing file ", git_log)
            self.assertNotIn("Starting... (", git_log)
            self.assertNotIn("Finished in ", git_log)
            by_name = {o.config: o for o in outcomes}
            self.assertEqual(
                by_name["baseline-git-commit"].violated_invariant, "CommitConsistency"
            )
            self.assertEqual(
                by_name["baseline-mq-commit"].violated_invariant, "CommitConsistency"
            )
            self.assertEqual(
                by_name["baseline-mq-tested-safety"].actual_verdict, "PASS"
            )
            self.assertEqual(
                by_name["baseline-storm-snapshot"].violated_invariant,
                "SnapshotConsistency",
            )
            self.assertEqual(
                by_name["baseline-storm-commit"].violated_invariant, "CommitConsistency"
            )
            self.assertEqual(
                by_name["baseline-claim-commit"].violated_invariant, "CommitConsistency"
            )
            self.assertEqual(
                by_name["baseline-coagent-snapshot"].violated_invariant,
                "SnapshotConsistency",
            )
            self.assertEqual(
                by_name["baseline-coagent-order"].violated_invariant,
                "CommitConsistency",
            )
            self.assertEqual(by_name["baseline-occ-safety"].actual_verdict, "PASS")
            self.assertEqual(
                by_name["baseline-occ-notify"].violated_invariant,
                "InFlightNotification",
            )
            self.assertEqual(by_name["baseline-ctr-safety"].actual_verdict, "PASS")
            self.assertEqual(
                by_name["baseline-ctr-notify"].violated_invariant,
                "InFlightNotification",
            )
            self.assertEqual(
                by_name["ablation-rtxn-nointent"].violated_invariant,
                "InFlightNotification",
            )
            self.assertEqual(
                by_name["proposed-rtxn-c1-unconditional"].actual_verdict, "PASS"
            )
            self.assertEqual(
                by_name["scope-boundary-c2-untested"].violated_invariant,
                "CommitConsistency",
            )
            self.assertEqual(by_name["proposed-rtxn-c2-tested"].actual_verdict, "PASS")
            self.assertEqual(by_name["proposed-rtxn-2a-crash"].actual_verdict, "PASS")
            self.assertEqual(by_name["proposed-rtxn-2a-crash"].distinct_states, 64267)
            with open(csv_path, encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 18)
        leaked = [
            name
            for name in os.listdir(check.FORMAL_DIR)
            if "_TTrace_" in name or name == "states"
        ]
        self.assertEqual(leaked, [])

    def test_sanitize_tlc_output_deterministic_offline(self) -> None:
        raw = (
            "TLC2 Version 2.19\r\n"
            "Running breadth-first search Model-Checking with fp 99 and seed 42\r\n"
            "Parsing file /tmp/rtxn-tlc-x/AgentConcurrency.tla\r\n"
            "Starting... (2026-12-14 20:00:00)\r\n"
            "Finished computing initial states: 1 distinct state generated at 2026-12-14 20:00:00.\r\n"
            "Progress(10) at 2026-12-14 20:00:01: 500 states generated\r\n"
            "Model checking completed. No error has been found.\r\n"
            "  based on the actual fingerprints: val = 1.2E-9\r\n"
            "9999 states generated, 6032551 distinct states found, 0 states left on queue.\r\n"
            "The depth of the complete state graph search is 32.\r\n"
            "The average outdegree of the complete state graph is 2.\r\n"
            "Finished in 69s at (2026-12-14 20:01:09)\r\n"
        )
        cleaned = check.sanitize_tlc_output(raw, workers="auto")
        self.assertIn(
            "Finished computing initial states: 1 distinct state generated.", cleaned
        )
        self.assertIn("6032551 distinct states found.", cleaned)
        self.assertNotIn("/tmp/", cleaned)
        self.assertNotIn("Starting...", cleaned)
        self.assertNotIn("Progress(", cleaned)
        self.assertNotIn("depth of the complete", cleaned)
        self.assertNotIn("Finished in ", cleaned)
        self.assertEqual(check.sanitize_tlc_output("Starting... (now)\n"), "")

    def test_frontier_summary_cli_with_and_without_logs(self) -> None:
        script_path = os.path.join(check.REPO_ROOT, "scripts", "frontier_summary.py")
        spec = importlib.util.spec_from_file_location("frontier_summary", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        import sys

        sys.modules["frontier_summary"] = mod
        spec.loader.exec_module(mod)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.main(["--check"])
        self.assertEqual(rc, 0)
        self.assertIn("171 frontier / 228 archive runs, 0 violation(s)", buf.getvalue())

        missing_logs = Path("/nonexistent-rtxn-logs-dir")
        buf2 = io.StringIO()
        with (
            mock.patch.object(mod, "LOGS_DIR", missing_logs),
            contextlib.redirect_stdout(buf2),
        ):
            rc2 = mod.main([])
        self.assertEqual(rc2, 0)
        self.assertIn("### Frontier 3-Model Cohort", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
