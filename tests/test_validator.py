"""The validator's pytest mode (``suite.json``): hidden test patches, as in CooperBench."""
from __future__ import annotations

import difflib
import json
import os
import subprocess
import tempfile
import unittest
from typing import Dict

from rtxn.gitstore import Repo, git
from rtxn.validator import Validator, _apply

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = os.path.join(ROOT, "build", "cooper", "venv", "bin", "python")  # pilot.cooper_tasks
TEST = "from pkg import double\n\n\ndef test_double():\n    assert double(2) == 4\n"
HIDDEN = TEST + "\n\ndef test_triple():\n    from pkg import triple\n    assert triple(2) == 6\n"
GOOD = "def double(x):\n    return 2 * x\n\n\ndef triple(x):\n    return 3 * x\n"


def _has_pytest() -> bool:
    return os.path.exists(PYTHON) and subprocess.run(
        [PYTHON, "-c", "import pytest"], capture_output=True).returncode == 0


class HiddenPatch(unittest.TestCase):
    def test_clean_patch_does_not_need_nested_git_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "candidate")
            os.mkdir(src)
            target = os.path.join(src, "test_pkg.py")
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(TEST)
            patch = os.path.join(tmp, "tests.patch")
            with open(patch, "w", encoding="utf-8") as stream:
                stream.writelines(difflib.unified_diff(TEST.splitlines(True), HIDDEN.splitlines(True),
                                                       "a/test_pkg.py", "b/test_pkg.py"))
            self.assertTrue(_apply(src, patch))
            with open(target, encoding="utf-8") as stream:
                self.assertEqual(stream.read(), HIDDEN)
            self.assertFalse(os.path.exists(os.path.join(src, ".git")))


@unittest.skipUnless(_has_pytest(), "needs build/cooper/venv: "
                     "python3 -B -c 'from pilot import cooper_tasks; cooper_tasks.prepare()'")
class SuiteMode(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        acceptance = os.path.join(self.tmp, "acceptance")
        self._write(os.path.join(acceptance, "base"), {"tests/test_pkg.py": TEST})
        patch = "".join(difflib.unified_diff(TEST.splitlines(True), HIDDEN.splitlines(True),
                                             "a/tests/test_pkg.py", "b/tests/test_pkg.py"))
        self._write(acceptance, {
            "task_t.patch": patch,
            "suite.json": json.dumps({"python": PYTHON, "base": "base", "reset": ["tests"],
                                      "args": ["tests"], "pythonpath": "src", "timeout_s": 60})})
        self.validator = Validator(acceptance, os.path.join(self.tmp, "validator"))
        self.repo = os.path.join(self.tmp, "repo")
        git(["init", "-q", "-b", "main", self.repo])

    @staticmethod
    def _write(root: str, files: Dict[str, str]) -> None:
        for path, content in files.items():
            target = os.path.join(root, *path.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(content)

    def _commit(self, files: Dict[str, str]) -> str:
        self._write(self.repo, files)
        git(["add", "-A"], cwd=self.repo)
        git(["commit", "-q", "-m", "candidate"], cwd=self.repo)
        return git(["rev-parse", "HEAD"], cwd=self.repo).stdout.strip()

    def _validate(self, files: Dict[str, str]):
        return self.validator.validate(Repo(os.path.join(self.repo, ".git")),
                                       self._commit(files), ["t"])

    def test_hidden_patch_runs_against_candidate_sources(self) -> None:
        report = self._validate({"src/pkg/__init__.py": GOOD, "tests/test_pkg.py": TEST})
        self.assertEqual((report.passed, report.total), (True, 2), report.render())

    def test_failure_names_the_hidden_test(self) -> None:
        report = self._validate({"src/pkg/__init__.py": GOOD.replace("3 * x", "x"),
                                 "tests/test_pkg.py": TEST})
        self.assertFalse(report.passed)
        self.assertEqual(report.failed, 1)
        self.assertIn("tests/test_pkg.py::test_triple", report.summary)
        self.assertIn("assert triple(2) == 6", report.summary)  # the CI-style traceback

    def test_candidate_test_edits_are_ignored(self) -> None:
        report = self._validate({"src/pkg/__init__.py": GOOD.replace("2 * x", "x"),
                                 "tests/test_pkg.py": "def test_nothing():\n    pass\n"})
        self.assertFalse(report.passed)
        self.assertIn("test_double", report.summary)


if __name__ == "__main__":
    unittest.main()
