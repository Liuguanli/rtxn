"""bench.rtxn_scale: the conflict resolution, the offline audit, and one short run."""
import os
import shutil
import tempfile
import unittest

from bench import rtxn_scale
from bench.storm_scale import NAMES
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.env import open_environment
from rtxn.gateway import Session
from rtxn.gitstore import NULL_OID, git


class Union(unittest.TestCase):
    def test_keeps_both_appended_lines_of_a_real_merge_file_conflict(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        texts = {"ours": "# base\nvalue = 0\n# tok a01t 1\n", "base": "# base\nvalue = 0\n",
                 "theirs": "# base\nvalue = 0\n# tok a02t 4\n"}
        paths = []
        for name in ("ours", "base", "theirs"):
            paths.append(os.path.join(tmp, name))
            with open(paths[-1], "w", encoding="utf-8") as handle:
                handle.write(texts[name])
        merged = git(["merge-file", "-p", "-L", "tentative", "-L", "snapshot", "-L", "main"]
                     + paths, check=False).stdout
        self.assertIn("<<<<<<< tentative", merged)
        self.assertEqual(rtxn_scale.union(merged),
                         "# base\nvalue = 0\n# tok a02t 4\n# tok a01t 1\n")


class Audit(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.s0 = rtxn_scale.build(self.root)
        env = open_environment(self.root, os.path.join(self.root, "acceptance"))
        self.addCleanup(env.store.close)
        session = Session(env, Coordinator(env, REACTIVE), "a00t")
        self.txn = session.begin(rtxn_scale.TASK)
        session.write(NAMES[0], session.read(NAMES[0]) + "# tok a00t 1\n")
        self.assertEqual(session.commit().status, "PUBLISHED")
        self.env = env

    def test_a_clean_publication_passes_and_a_tampered_read_is_flagged(self):
        found, final = rtxn_scale.audit(self.root, self.s0)
        self.assertEqual(found["publications"], 1)
        self.assertEqual(sum(found[k] for k in rtxn_scale.VIOLATIONS), 0)
        files = rtxn_scale.check_files(self.env.repo, final, [(NAMES[0], "# tok a00t 1")])
        self.assertEqual(sum(files.values()), 0)
        missing = rtxn_scale.check_files(self.env.repo, final, [(NAMES[1], "# tok a00t 2")])
        self.assertEqual((missing["lost_edits"], missing["phantom_edits"]), (1, 1))
        with self.env.store.tx() as c:
            c.execute("UPDATE read_set SET blob=? WHERE txn=?", (NULL_OID, self.txn))
        found, _ = rtxn_scale.audit(self.root, self.s0)
        self.assertEqual(found["audit_read"], 1)


class ShortRun(unittest.TestCase):
    def test_two_agents_publish_consistently(self):
        secs = 8.0 if os.name == "nt" else 1.5
        row = rtxn_scale.run_point(rtxn_scale.Config(2, 0, secs, rtxn_scale.NONE))
        self.assertEqual(row["errors"], 0, row["error_kinds"])
        self.assertGreater(row["acked_edits"], 0)
        self.assertEqual(row["publications"], row["acked_edits"])
        self.assertEqual(rtxn_scale.violations(row), 0)


if __name__ == "__main__":
    unittest.main()
