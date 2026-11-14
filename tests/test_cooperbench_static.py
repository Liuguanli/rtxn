"""bench.cooperbench_static on synthetic gold patches: classification and summary."""
import json
import os
import shutil
import tempfile
import unittest

from bench import cooperbench_static as cb

PY_SIG_OLD = "def get_user(id):\n"
PY_SIG_NEW = "def get_user(id, tenant_id):\n"


def patch(files):
    """A unified diff touching ``files``: {path: (removed_lines, added_lines)}."""
    out = []
    for path, (rem, add) in files.items():
        out.append(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n")
        out.extend("-" + ln for ln in rem)
        out.extend("+" + ln for ln in add)
    return "".join(out)


class CooperBenchStatic(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rtxn-cb-")
        self.addCleanup(shutil.rmtree, self.root, True)

    def _write(self, repo, task, feature, files):
        d = os.path.join(self.root, repo, f"task{task}", f"feature{feature}")
        os.makedirs(d)
        with open(os.path.join(d, "feature.patch"), "w", encoding="utf-8") as fh:
            fh.write(patch(files))

    def _report(self, results):
        with open(os.path.join(self.root, "gold_conflict_report.json"), "w") as fh:
            json.dump({"all_results": results}, fh)

    def test_classes(self):
        # f1 changes get_user's signature in users.py; f2 calls it from service.py
        # (A and B in the paper's code example)
        self._write("r", 1, 1, {"users.py": ([PY_SIG_OLD], [PY_SIG_NEW])})
        self._write("r", 1, 2, {"service.py": ([], ["def greet(uid):\n", "    return get_user(uid)\n"])})
        # f3 edits users.py too (same file, clean merge); f4 touches an unrelated file
        self._write("r", 1, 3, {"users.py": ([], ["def user_ids():\n", "    return []\n"])})
        self._write("r", 1, 4, {"billing.py": ([], ["def total(items):\n", "    return 0\n"])})
        self._report([
            dict(repo="r", task_id=1, f1=1, f2=2, has_conflict=False),
            dict(repo="r", task_id=1, f1=1, f2=3, has_conflict=False),
            dict(repo="r", task_id=1, f1=1, f2=4, has_conflict=False),
            dict(repo="r", task_id=1, f1=3, f2=4, has_conflict=True),
            dict(repo="r", task_id=1, f1=2, f2=3, has_conflict=False, patch2_apply_failed=True),
        ])
        rows = {(r["f1"], r["f2"]): r for r in cb.classify(self.root)}
        self.assertEqual(rows[(1, 2)]["cls"], "crossref")
        self.assertEqual(rows[(1, 2)]["crossref_sig"], "get_user")
        self.assertEqual(rows[(1, 3)]["cls"], "samefile")
        self.assertEqual(rows[(1, 3)]["shared"], "users.py")
        self.assertEqual(rows[(1, 3)]["shared_code_files"], 1)
        self.assertEqual(rows[(1, 4)]["cls"], "disjoint")
        self.assertEqual(rows[(3, 4)]["cls"], "textual")  # the dataset's verdict wins
        # the checker merged nothing, so "no conflict" is not a merge result
        self.assertEqual((rows[(2, 3)]["cls"], rows[(2, 3)]["apply_failed"]), ("unverified", 1))
        summary = {s["measure"]: s["value"] for s in cb.summarize(list(rows.values()))}
        self.assertEqual((summary["pairs_textual"], summary["pairs_unverified"], summary["pairs_samefile"],
                          summary["pairs_crossref"], summary["pairs_disjoint"]), (1, 1, 1, 1, 1))
        self.assertEqual(summary["clean_sharing_code_file"] + summary["clean_sharing_only_init_or_index"], 3)
        self.assertEqual(summary["features"], 4)
        self.assertEqual(summary["files_per_feature_median"], 1)

    def test_init_only_overlap_is_not_a_code_file(self):
        self._write("r", 2, 1, {"pkg/__init__.py": ([], ["from .a import A\n"])})
        self._write("r", 2, 2, {"pkg/__init__.py": ([], ["from .b import B\n"])})
        self._report([dict(repo="r", task_id=2, f1=1, f2=2, has_conflict=False)])
        row = cb.classify(self.root)[0]
        self.assertEqual(row["cls"], "samefile")
        self.assertEqual(row["shared_code_files"], 0)

    def test_definitions_in_four_languages(self):
        self.assertEqual(cb.defs_in("func (m *Mux) Handle(p string) {"), {"Handle"})
        self.assertEqual(cb.defs_in("    pub fn first(&self) -> StrResult<Str> {"), {"first"})
        self.assertEqual(cb.defs_in("export const createFormControl = () => {"), {"createFormControl"})
        self.assertEqual(cb.defs_in("class TenantUser:"), {"TenantUser"})
        self.assertEqual(cb.defs_in("def __init__(self):"), set())  # dunder and stop words skipped


if __name__ == "__main__":
    unittest.main()
