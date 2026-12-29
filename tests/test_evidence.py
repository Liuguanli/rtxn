"""Archived benchmark failures are measurements. Missing or inconsistent records are not."""

from __future__ import annotations

import csv
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import audit_section4 as audit


class EvidenceTests(unittest.TestCase):
    def test_merged_and_published_counts_cannot_be_swapped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            event = {"event": "stop", "outcome": "MERGED", "tests": "8/8 tests pass"}
            Path(tmp, "B-hook.events.jsonl").write_text(json.dumps(event), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hook checks"):
                audit.check_editor_gate(Path(tmp), "mq")

    def test_handoff_audit_rejects_a_false_recovery_credit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checks = Path(tmp, "checks")
            checks.mkdir()
            for source in (audit.LOGS / "checks").glob("handoff-*.csv"):
                content = source.read_text(encoding="utf-8")
                (checks / source.name).write_text(
                    content.replace("after_ref,1,1,1,1", "after_ref,1,0,0,0"), encoding="utf-8"
                )
            with (
                patch.object(audit, "LOGS", Path(tmp)),
                self.assertRaisesRegex(ValueError, "handoff"),
            ):
                audit.audit_handoff()

    def test_refresh_witness_cannot_be_reassigned_or_concatenated(self) -> None:
        folder = audit.LOGS / "checks/refresh-traces"
        ctr = (folder / "RefreshCtrIgnored.cfg.log").read_text(encoding="utf-8")
        rows = audit.rows(audit.RESULTS / "refresh.csv")
        ignored = {r["mode"]: r for r in rows if r["scenario"] == "ignored"}
        other = (folder / "ScopeBoundaryC2IgnoreDiff.cfg.log").read_text(encoding="utf-8")
        passed = (folder / "RefreshCtrCovered.cfg.log").read_text(encoding="utf-8")
        for trace in (other, ctr + passed):
            with (
                self.subTest(trace=trace[-110:]),
                self.assertRaisesRegex(ValueError, "refresh witness"),
            ):
                audit.check_refresh_witness(ignored["ctr"], trace)

    def test_c1_only_cannot_silently_check_all_commits(self) -> None:
        row = next(r for r in audit.rows(audit.RESULTS / "refresh.csv") if r["scenario"] == "c1")
        source = (audit.RESULTS_DIR.parent / "formal" / row["config"]).read_text(encoding="utf-8")
        with (
            patch.object(Path, "read_text", return_value=source + "    CommitConsistency\n"),
            self.assertRaisesRegex(ValueError, "refresh settings"),
        ):
            audit.check_refresh_settings(row)

    def test_ignored_diff_needs_a_refresh_witness_not_just_a_state_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checks = Path(tmp, "checks")
            shutil.copytree(audit.LOGS / "checks", checks)
            trace = checks / "refresh-traces/RefreshCtrIgnored.cfg.log"
            text = trace.read_text(encoding="utf-8")
            trace.write_text(text.replace("<RefreshSnapshot ", "<RepairWrite "), encoding="utf-8")
            with (
                patch.object(audit, "LOGS", Path(tmp)),
                self.assertRaisesRegex(ValueError, "refresh witness"),
            ):
                audit.audit_tlc()

    def test_refresh_audit_rejects_a_mislabeled_covering_test(self) -> None:
        original = audit.rows

        def mislabeled(path: Path) -> list[audit.Row]:
            return [
                {**r, "covering_test": "1"} if r.get("scenario") == "ignored" else r
                for r in original(path)
            ]

        with (
            patch.object(audit, "rows", mislabeled),
            self.assertRaisesRegex(ValueError, "refresh settings"),
        ):
            audit.audit_tlc()

    def test_an_exact_historical_copy_is_identified_by_content_not_location(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original = min((audit.LOGS / "consistency-v1").iterdir())
            root = Path(tmp, original.parent.name, original.name)
            shutil.copytree(original, root)
            self.assertTrue(audit.checked_run(root))
            manifest = root / "manifest.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["git"]["commit"] = "f" * 40
            manifest.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Missing dirty source snapshot"):
                audit.checked_run(root)

    def test_newer_directory_cannot_disappear_by_losing_its_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original = max((audit.LOGS / "consistency-v1").iterdir())
            root = Path(tmp, original.parent.name)
            shutil.copytree(original, root / original.name)
            (root / "20900101T000000.000001Z").mkdir()
            with (
                patch.object(audit, "SUITES", {"consistency-v1": audit.SUITES["consistency-v1"]}),
                self.assertRaisesRegex(ValueError, "manifest"),
            ):
                audit.audit_runs(Path(tmp))

    def test_relabeling_a_stale_commit_as_a_retry_preserves_totals_but_fails_audit(self) -> None:
        data = audit.rows(audit.RESULTS / "rtxn_scale.csv")
        row = next(r for r in data if r["row"] == "run" and int(r["stale"]) > 0)
        row["stale"] = str(int(row["stale"]) - 1)
        row["retry_later"] = str(int(row["retry_later"]) + 1)
        with tempfile.TemporaryDirectory() as tmp, patch.object(audit, "RESULTS", Path(tmp)):
            with Path(tmp, "rtxn_scale.csv").open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(row), lineterminator="\n")
                writer.writeheader()
                writer.writerows(data)
            with self.assertRaisesRegex(ValueError, "process snapshot"):
                audit.audit_windows()

    def test_preserves_losses_but_rejects_changes_to_measured_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original = max((audit.LOGS / "consistency-v1").iterdir())
            root = Path(tmp, original.parent.name, original.name)
            shutil.copytree(original, root)
            self.assertTrue(any(r["pass"] == "0" for r in audit.checked_run(root)))
            csv_file = root / "observations.csv"
            csv_file.write_bytes(csv_file.read_bytes().replace(b"incorrect", b"correct"))
            with self.assertRaisesRegex(ValueError, "observations.csv"):
                audit.checked_run(root)

    def test_dropping_the_observation_digest_is_not_a_valid_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "manifest.json").write_text(
                json.dumps({"sha256": {}, "utc": root.name}), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "manifest"):
                audit.checked_run(root)

    def test_manifest_without_revision_or_peer_pins_is_not_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original = max((audit.LOGS / "consistency-v1").iterdir())
            root = Path(tmp, original.parent.name, original.name)
            shutil.copytree(original, root)
            p = root / "manifest.json"
            m = json.loads(p.read_text(encoding="utf-8"))
            for field in ("git", "code", "peers", "version"):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    p.write_text(
                        json.dumps({k: v for k, v in m.items() if k != field}), encoding="utf-8"
                    )
                    audit.checked_run(root)

    def test_same_verdict_cannot_hide_a_changed_order_or_retry(self) -> None:
        original = {
            "suite": "fresh",
            "case": "a",
            "method": "MemTX",
            "detail": '{"order":"CP","decisions":["aborted","committed"]}',
            "pass": "1",
        }
        for detail in (
            '{"order":"PC","decisions":["aborted","committed"]}',
            '{"order":"CP","decisions":["committed"]}',
        ):
            with self.assertRaises(ValueError):
                audit.compare_observations([original], [{**original, "detail": detail}])

    def test_efficiency_cannot_swap_a_frontier_model_for_an_excluded_model(self) -> None:
        data = audit.rows(audit.LOGS / "archived-live/figure5.csv")
        altered = [
            {**r, "model": "claude-haiku-4.5"} if r["model"] == "claude-opus-5.5" else r
            for r in data
        ]
        with (
            patch.object(audit, "rows", return_value=altered),
            self.assertRaisesRegex(ValueError, "efficiency"),
        ):
            audit.audit_savings()

    def test_p1_stale_text_does_not_get_credit_for_a_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(audit, "LOGS_DIR", Path(tmp)):
            folder = Path(tmp, "unbarriered", "sample", "run")
            folder.mkdir(parents=True)
            for actor in ("A", "B"):
                for suffix in ("events.jsonl", "usage.json"):
                    (folder / f"{actor}-{suffix}").write_text("{}", encoding="utf-8")
            state = {
                "schedule_class": "P1_overlap",
                "abs_state": "fresh",
                "eval_state": "stale",
                "a_updated_csv": 1,
                "b_wrote_eval": 1,
                "consistent_or_flagged_main": 1,
                "note_flagged": 1,
            }
            (folder / "summary.json").write_text(json.dumps(state), encoding="utf-8")
            row = {
                "model": "sample",
                "run": "run",
                "schedule_class": "P1_overlap",
                "eval_consistent_main": "0",
            }
            self.assertEqual(audit.check_log("unbarriered", row, "eval_consistent_main"), 2)

    def test_after_completion_scores_an_alert_and_never_calls_it_correct_text(self) -> None:
        row = {
            "schedule_class": "P2_b_first",
            "p2_note_flagged_main": "1",
            "eval_consistent_main": "0",
        }
        self.assertEqual(
            audit.live_score("unbarriered", row), ("p2_note_flagged_main", "registered_note_alert")
        )
        in_flight = {**row, "schedule_class": "P1_overlap"}
        self.assertEqual(
            audit.live_score("unbarriered", in_flight), ("eval_consistent_main", "failure")
        )
        with self.assertRaises(ValueError):
            audit.live_score("unbarriered", {**row, "schedule_class": "unknown"})
