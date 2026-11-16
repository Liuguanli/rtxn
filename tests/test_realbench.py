"""bench.realbench on one recorded CooperBench semantic conflict (dspy 8563, features 1+2)."""
import io
import json
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from bench import realbench as rb
from bench.realbench_agents import storm_manager
from bench.realbench_data import Oracle, claim_plane, marker, merge3, task


def available_methods():
    """rb.METHODS without the baselines that cannot load here (no ``eval/setup.sh baselines``
    checkout, or Python older than 3.10)."""
    missing = set()
    for method, load in (("storm", storm_manager), ("claim", claim_plane)):
        try:
            load()
        except ImportError:
            missing.add(method)
    return tuple(m for m in rb.METHODS if m not in missing)


class RealBench(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.INFO)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_merge3_counts_overlaps_and_resolves_by_union(self):
        base = "a\nb\nc\n"
        text, count = merge3(base, "a\nB1\nc\n", "a\nB2\nc\n")
        self.assertEqual(count, 1)
        self.assertEqual(text, "a\nB1\nB2\nc\n")
        self.assertEqual(merge3(base, "a\nb\nc\nd\n", "z\nb\nc\n"), ("z\nb\nc\nd\n", 0))
        self.assertEqual(merge3(base, "x\n", base), ("x\n", 0))

    def test_execute_resumes_from_journal_and_reruns_a_torn_entry(self):
        spec = ("no_such_repo", "0", (1, 2), "clean", 1)  # running it would raise
        rows = [{"repo": "no_such_repo", "task": "0", "k": 2, "members": "1+2", "seed": 1,
                 "method": "serial"}]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "journal.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"key": rb.job_key(spec), "rows": rows}) + "\n")
                handle.write('{"key": "torn')
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(rb.execute([spec], 1, "t", path), rows)
        self.assertIn("incomplete entry", out.getvalue())

    def test_oracle_breaks_the_pair_until_its_repair(self):
        t = task("dspy_task", "8563")
        oracle = Oracle(t, frozenset((1, 2)))
        tree = {}
        for path in rb.world_paths(t, (1, 2)):
            base = t.base.get(path)
            one, two = (t.features[n].after(path) if path in t.features[n].files else base
                        for n in (1, 2))
            tree[path] = None if one is None and two is None else merge3(
                base or "", one or "", two or "")[0]
        self.assertEqual(oracle.broken(tree, (1, 2)), frozenset({2}))
        self.assertEqual(oracle.broken({**tree, marker(1, 2): "repaired\n"}, (1, 2)), frozenset())
        self.assertEqual(Oracle(t, frozenset((1,))).broken(tree, (1, 2)), frozenset())

    def test_every_method_keeps_both_features_and_gated_ones_repair(self):
        methods = available_methods()
        t = task("dspy_task", "8563")
        rows = {m: rb.run(t, (1, 2), m, 1, "semantic") for m in methods}
        for method, row in rows.items():
            self.assertEqual(row["lost"], 0, method)
            self.assertEqual(row["planned"], row["plan"], method)
        self.assertEqual(rows["naive"]["broken"], 1)
        self.assertEqual(rows["naive"]["detect"], "broken")
        for method in ("serial", "occ", "ctr", "reactive", "mq", "claim"):
            if method in rows:
                self.assertEqual(rows[method]["broken"], 0, method)
        self.assertEqual(rows["mq"]["detect"], "after")
        self.assertEqual(rows["reactive"]["detect"], "commit")

    def test_isolated_agents_keep_features_integrated_while_they_repair(self):
        t = task("dottxt_ai_outlines_task", "1371")
        for method in ("naive", "mq"):
            self.assertEqual(rb.run(t, (1, 2, 3), method, 3, "group")["lost"], 0, method)


if __name__ == "__main__":
    unittest.main()
