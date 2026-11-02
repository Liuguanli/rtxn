"""Independent validator: runs trusted tests on the exact candidate commit."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from typing import Sequence

from .gitstore import Repo

_HIDDEN = "_acceptance"
_TIMEOUT_S = 60
_ERROR_LINE = re.compile(r"^(\w+(?:Error|Exception)): .*$", re.MULTILINE)


@dataclass(frozen=True)
class ValidationReport:
    passed: bool
    total: int
    failed: int
    summary: str

    def render(self) -> str:
        if self.passed:
            return f"{self.total}/{self.total} tests pass"
        return f"{self.failed}/{self.total} tests fail: {self.summary}"


def _safe_extract(archive: str, dest: str) -> None:
    root = os.path.realpath(dest)
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            target = os.path.realpath(os.path.join(dest, member.name))
            if member.issym() or member.islnk() or not target.startswith(root + os.sep):
                raise ValueError(f"unsafe archive member: {member.name}")
        tar.extractall(dest)


class Validator:
    """Visible ``tests/`` plus hidden per-task acceptance tests the agents never see."""

    def __init__(self, acceptance_dir: str, work_root: str) -> None:
        self.acceptance_dir = acceptance_dir
        self.work_root = work_root
        os.makedirs(work_root, exist_ok=True)

    def validate(self, repo: Repo, commit: str, tasks: Sequence[str]) -> ValidationReport:
        with tempfile.TemporaryDirectory(dir=self.work_root) as sandbox:
            archive = os.path.join(sandbox, "candidate.tar")
            src = os.path.join(sandbox, "src")
            repo.run(["archive", "--format=tar", "-o", archive, commit])
            _safe_extract(archive, src)
            hidden = os.path.join(src, _HIDDEN)
            shutil.rmtree(hidden, ignore_errors=True)
            os.makedirs(hidden)
            open(os.path.join(hidden, "__init__.py"), "w").close()
            for task in sorted(set(tasks)):
                shutil.copy(os.path.join(self.acceptance_dir, f"task_{task}.py"),
                            os.path.join(hidden, f"test_task_{task}.py"))
            reports = [self._run(src, suite) for suite in ("tests", _HIDDEN)
                       if os.path.isdir(os.path.join(src, suite))]
        failed = sum(r.failed for r in reports)
        summary = next((r.summary for r in reports if not r.passed), "")
        return ValidationReport(failed == 0, sum(r.total for r in reports), failed, summary)

    @staticmethod
    def _run(src: str, suite: str) -> ValidationReport:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", suite, "-t", "."],
            cwd=src, capture_output=True, text=True, timeout=_TIMEOUT_S)
        out = proc.stdout + proc.stderr
        ran = re.search(r"^Ran (\d+) tests?", out, re.MULTILINE)
        total = int(ran.group(1)) if ran else 0
        bad = re.search(r"^FAILED \((.*)\)", out, re.MULTILINE)
        failed = sum(int(n) for n in re.findall(r"=(\d+)", bad.group(1))) if bad else 0
        if proc.returncode != 0 and failed == 0:
            failed = max(total, 1)
        error = _ERROR_LINE.search(out)
        summary = error.group(0) if error else ("" if failed == 0 else out.strip()[-200:])
        return ValidationReport(failed == 0, total, failed, summary)
