"""Unit tests for cross-file AsynCodeBench replay and CoAgent launch-order comparison."""
from __future__ import annotations

import unittest

from bench import xfile


class TestXfileBench(unittest.TestCase):
    def test_unforced_cross_file_replay_distinguishes_p1_and_p2(self) -> None:
        rows, summary = xfile.run_xfile_replay(limit=4, seeds=(1, 2))
        self.assertGreater(len(rows), 0)
        by_method = {r["method"]: r for r in summary}
        for name in ("git", "mq", "occ", "ctr", "coagent", "reactive", "rtxn_view"):
            self.assertIn(name, by_method)

        # Whenever Producer publishes while Consumer is in flight (P1 window),
        # Git/MQ publish stale outputs, while OCC/CTR/reactive publish 0 in-flight stale outputs.
        self.assertGreater(float(by_method["mq"]["inflight_stale_pct"]), 0.0)
        self.assertEqual(float(by_method["occ"]["inflight_stale_pct"]), 0.0)
        self.assertEqual(float(by_method["ctr"]["inflight_stale_pct"]), 0.0)
        self.assertEqual(float(by_method["reactive"]["inflight_stale_pct"]), 0.0)
        self.assertLessEqual(
            float(by_method["reactive"]["makespan_rel"]),
            float(by_method["ctr"]["makespan_rel"]),
        )

        # Post-publication source updates (Consumer commits before Producer: P2 window)
        # leave derived files unflagged under transaction-only methods, whereas pinning
        # derived outputs as NOTE views flags 100% of post-commit stale outputs.
        self.assertGreater(float(by_method["reactive"]["unflagged_total_stale_pct"]), 0.0)
        self.assertEqual(float(by_method["rtxn_view"]["unflagged_total_stale_pct"]), 0.0)

    def test_coagent_launch_order_vs_publication_order_on_cooperbench(self) -> None:
        summary = xfile.run_coagent_comparison(limit=3, seeds=(1, 2))
        by_method = {r["method"]: r for r in summary}
        self.assertIn("coagent_stream", by_method)
        self.assertIn("coagent_wt", by_method)
        self.assertIn("reactive", by_method)
        # Publication-order rtxn avoids launch-order straggler waiting on worktrees and never publishes broken merges.
        self.assertGreater(int(by_method["coagent_stream"]["semantic_runs"]), 0)
        self.assertEqual(int(by_method["coagent_stream"]["lost"]), 0)
        self.assertEqual(int(by_method["coagent_wt"]["lost"]), 0)
        self.assertEqual(int(by_method["reactive"]["broken"]), 0)
        self.assertEqual(int(by_method["coagent_wt"]["broken"]), 0)
        self.assertLessEqual(
            float(by_method["reactive"]["makespan_rel"]),
            float(by_method["coagent_wt"]["makespan_rel"]),
        )


if __name__ == "__main__":
    unittest.main()
