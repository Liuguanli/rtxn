"""bench.asyncodebench_static on synthetic dependency annotations."""
import json
import os
import shutil
import tempfile
import unittest

from bench import asyncodebench_static as acb


def point(name, producer, consumer):
    return {"dependency_id": name, "dependency_type": "interface_dependency",
            "producer_files": producer, "consumer_files": consumer}


class AsynCodeBenchStatic(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rtxn-acb-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def _manifest(self, task, points):
        with open(os.path.join(self.root, f"commit0_{task}_async_metrics.json"), "w") as fh:
            json.dump({"task_id": f"commit0:{task}", "dependency_points": points}, fh)

    def test_disjoint_and_shared_files(self):
        self._manifest("a", [point("a.keys", ["keys.py"], ["func.py"]),
                             point("a.both", ["util.py"], ["util.py", "tests/test_util.py"])])
        self._manifest("b", [point("b.api", ["api.py", "models.py"], ["client.py"])])
        rows = acb.classify(self.root)
        self.assertEqual([(r["dependency_id"], r["disjoint"], r["shared"]) for r in rows],
                         [("a.keys", 1, ""), ("a.both", 0, "util.py"), ("b.api", 1, "")])
        totals = {s["measure"]: s["value"] for s in acb.summarize(rows)}
        self.assertEqual((totals["tasks"], totals["dependencies"], totals["dependencies_disjoint_files"]),
                         (2, 3, 2))
        self.assertEqual(acb.main(["--metrics", os.path.join(self.root, "missing")]), 2)


if __name__ == "__main__":
    unittest.main()
