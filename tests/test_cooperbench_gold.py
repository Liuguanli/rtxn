"""bench.cooperbench_gold on synthetic run logs: failing tests, resumption, and pair verdicts."""
import os
import shutil
import tempfile
import unittest

from bench import cooperbench_gold as cg

PASS = "tests/t.py::test_a PASSED\n======== 3 passed in 0.10s ========\n"
FAIL = ("tests/t.py::test_a FAILED\nFAILED tests/t.py::test_a - assert 1 == 2\n"
        "======== 1 failed, 2 passed in 0.10s ========\n")


def ok():
    return cg.outcome(PASS, 0, 3, 0)


def bad():
    return cg.outcome(FAIL, 1, 2, 1)


def feature(f, alone, gold):
    return dict(kind="feature", repo="r", task=1, f1=f, f2=0, alone=alone, gold=gold, error=None, seconds=5.0)


def merged(f1, f2, s1, s2, kind="merged", merge="clean", error=None):
    return dict(kind=kind, repo="r", task=1, f1=f1, f2=f2, merge=merge, side1=s1, side2=s2,
                error=error, seconds=8.0)


class CooperBenchGold(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rtxn-cbg-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.log = os.path.join(self.root, "runs.jsonl")

    def test_failing_tests_in_three_formats(self):
        self.assertEqual(cg.failing_tests(FAIL), ["tests/t.py::test_a"])
        self.assertEqual(cg.failing_tests("--- FAIL: TestMux (0.00s)\n--- PASS: TestB (0.00s)\n"), ["TestMux"])
        self.assertEqual(cg.failing_tests("  \u25cf Form \u203a validates email\n  \u25cf Console\n"),
                         ["Form \u203a validates email"])
        timed_out = cg.outcome("Command timed out after 900 seconds", -1, 0, 0)
        self.assertTrue(cg.infra_failure(feature(1, timed_out, ok())))

    def test_pair_verdicts(self):
        records = [
            feature(1, bad(), ok()), feature(2, bad(), ok()), feature(5, bad(), ok()),
            feature(3, ok(), ok()),  # the tests pass without the feature
            feature(4, bad(), bad()),  # the gold patch fails its own tests
            merged(1, 2, ok(), ok()),
            merged(1, 3, ok(), ok()),
            merged(2, 5, ok(), bad()), merged(2, 5, ok(), bad(), kind="rerun"),
            merged(1, 5, bad(), ok()), merged(1, 5, ok(), ok(), kind="rerun"),
            merged(1, 4, ok(), bad()),
            merged(3, 5, ok(), ok(), merge="conflicts"),
            merged(2, 3, None, None, merge=None, error="docker: no such image"),
            merged(2, 3, ok(), ok()),  # resumed: the later record wins
            merged(2, 4, None, None, merge="missing_input"),  # the harness could not build a branch
        ]
        for rec in records:
            cg.append_log(self.log, rec)
        log = cg.read_log(self.log)
        self.assertFalse(cg.needs_rerun(log, "r", 1, 1, 2))
        self.assertTrue(cg.needs_rerun(log, "r", 1, 2, 5))
        pairs = [dict(repo="r", task="1", f1=str(a), f2=str(b), cls="samefile", shared_code_files="1")
                 for a, b in ((1, 2), (1, 3), (2, 5), (1, 5), (1, 4), (3, 5), (2, 3), (4, 5), (2, 4))]
        features, rows, summary = cg.build(log, pairs)
        got = {(r["f1"], r["f2"]): (r["verdict"], r["f1_state"], r["f2_state"]) for r in rows}
        self.assertEqual(got[(1, 2)], ("compatible", "kept", "kept"))
        self.assertEqual(got[(1, 3)], ("compatible", "kept", "kept_weak"))
        self.assertEqual(got[(2, 5)], ("semantic_conflict", "kept", "broken"))
        self.assertEqual(got[(1, 5)], ("flaky", "flaky", "kept"))
        self.assertEqual(got[(1, 4)], ("invalid", "kept", "invalid"))
        self.assertEqual(got[(3, 5)][0], "merge_conflict")
        self.assertEqual(got[(2, 3)], ("compatible", "kept", "kept_weak"))
        self.assertEqual(got[(4, 5)][0], "not_run")
        self.assertEqual(got[(2, 4)], ("setup_failed", "error", "error"))
        broken = next(r for r in rows if r["verdict"] == "semantic_conflict")
        self.assertEqual(broken["failing"], "f5:tests/t.py::test_a")
        self.assertEqual({f["feature"]: f["verdict"] for f in features},
                         {1: "OK", 2: "OK", 3: "PASSES_ON_BASE", 4: "GOLD_FAILS", 5: "OK"})
        totals = {s["measure"]: s["value"] for s in summary}
        self.assertEqual((totals["pairs_compatible"], totals["pairs_compatible_both_tests_discriminating"],
                          totals["pairs_semantic_conflict"], totals["sides_broken"],
                          totals["pairs_setup_failed"], totals["pairs_merged_cleanly"]), (3, 1, 1, 1, 1, 6))

    def test_failed_branch_setup_runs_again_only_without_git_hooks(self):
        failed = merged(2, 4, None, None, merge="missing_input")
        self.assertFalse(cg.pending(failed))
        self.assertTrue(cg.pending(failed, git_hooks=False))
        self.assertFalse(cg.pending({**failed, "git_hooks": "off"}, git_hooks=False))
        self.assertFalse(cg.pending(merged(1, 2, ok(), ok()), git_hooks=False))


if __name__ == "__main__":
    unittest.main()
