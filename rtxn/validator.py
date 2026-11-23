"""Independent validator: runs trusted tests on the exact candidate commit.

By default it runs ``unittest`` on the candidate's ``tests/`` and on the hidden
``task_<task>.py`` files of the acceptance directory. If that directory holds a
``suite.json``, it runs pytest instead, once per task, in the style of CooperBench:
the trusted copy of the reset paths (``tests/``) replaces the candidate's, the
task's hidden ``task_<task>.patch`` is applied, and the configured test files run
against the candidate's sources.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from .gitstore import Repo

_HIDDEN = "_acceptance"
_TIMEOUT_S = 60
_ERROR_LINE = re.compile(r"^(\w+(?:Error|Exception)): .*$", re.MULTILINE)
_SUITE = "suite.json"
_SUMMARY_LIMIT = 2000
_PYTEST_COUNT = re.compile(r"(\d+) (passed|failed|errors?)\b")
_PYTEST_FAILURE = re.compile(r"^(?:FAILED|ERROR) \S.*$", re.MULTILINE)
_PYTEST_SECTION = re.compile(r"^=+ (?:FAILURES|ERRORS) =+$(.*?)(?=^=+ )",
                             re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class Suite:
    """A pytest suite with hidden per-task test patches (``suite.json``)."""
    python: str
    base: str                  # trusted copies of the reset paths
    reset: Tuple[str, ...]
    args: Tuple[str, ...]      # test files (and options) passed to pytest
    pythonpath: str            # the candidate's import root, e.g. ``src``
    timeout_s: int

    @classmethod
    def load(cls, acceptance_dir: str) -> Optional["Suite"]:
        path = os.path.join(acceptance_dir, _SUITE)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as handle:
            spec = json.load(handle)
        return cls(python=spec["python"],
                   base=os.path.join(acceptance_dir, spec.get("base", "base")),
                   reset=tuple(spec.get("reset", ["tests"])), args=tuple(spec["args"]),
                   pythonpath=spec.get("pythonpath", "src"),
                   timeout_s=int(spec.get("timeout_s", 300)))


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
        self.suite = Suite.load(acceptance_dir)
        os.makedirs(work_root, exist_ok=True)

    def validate(self, repo: Repo, commit: str, tasks: Sequence[str]) -> ValidationReport:
        if self.suite is not None:
            return self._validate_suite(self.suite, repo, commit, tasks)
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

    # ---------------------------------------------------------------- suite mode
    def _validate_suite(self, suite: Suite, repo: Repo, commit: str,
                        tasks: Sequence[str]) -> ValidationReport:
        reports: List[ValidationReport] = []
        with tempfile.TemporaryDirectory(dir=self.work_root) as sandbox:
            archive = os.path.join(sandbox, "candidate.tar")
            repo.run(["archive", "--format=tar", "-o", archive, commit])
            for task in sorted(set(tasks)):
                src = os.path.join(sandbox, task)
                _safe_extract(archive, src)
                for rel in suite.reset:
                    shutil.rmtree(os.path.join(src, rel), ignore_errors=True)
                    shutil.copytree(os.path.join(suite.base, rel), os.path.join(src, rel))
                patch = os.path.join(self.acceptance_dir, f"task_{task}.patch")
                if os.path.exists(patch) and not _apply(src, patch):
                    reports.append(ValidationReport(False, 1, 1,
                                                    f"the hidden tests of {task} do not apply"))
                    continue
                reports.append(_pytest(suite, src))
        failed = sum(r.failed for r in reports)
        summary = "; ".join(r.summary for r in reports if not r.passed)
        return ValidationReport(failed == 0, sum(r.total for r in reports), failed,
                                summary[:_SUMMARY_LIMIT])


def _apply(src: str, patch: str) -> bool:
    """Apply a hidden test patch as CooperBench's runner does (``src`` is its own repo)."""
    subprocess.run(["git", "init", "-q"], cwd=src, check=True, capture_output=True)
    for extra in (["--ignore-whitespace", "--ignore-space-change"], ["--3way"]):
        proc = subprocess.run(["git", "apply", *extra, patch], cwd=src,
                              capture_output=True, text=True)
        if proc.returncode == 0:
            return True
    return False


def _pytest(suite: Suite, src: str) -> ValidationReport:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env.update(PYTHONPATH=os.path.join(src, suite.pythonpath), PYTHONDONTWRITEBYTECODE="1",
               COLUMNS="400")  # summary lines keep their messages, whatever the caller
    try:
        proc = subprocess.run(
            [suite.python, "-m", "pytest", "-q", "--tb=short", "-rfE", "-p", "no:cacheprovider",
             *suite.args], cwd=src, env=env, capture_output=True, text=True,
            timeout=suite.timeout_s)
    except subprocess.TimeoutExpired:
        return ValidationReport(False, 1, 1, f"the tests timed out after {suite.timeout_s} s")
    report = proc.stdout.strip()  # pytest's report; stderr may follow its summary line
    counts = {kind.rstrip("s"): int(n) for n, kind in
              _PYTEST_COUNT.findall(report.splitlines()[-1] if report else "")}
    passed, failed = counts.get("passed", 0), counts.get("failed", 0) + counts.get("error", 0)
    if proc.returncode != 0 and failed == 0:  # e.g. a collection or import error
        failed = 1
    failures = _PYTEST_FAILURE.findall(report)
    if not failures:
        out = (proc.stdout + proc.stderr).strip()
        return ValidationReport(failed == 0, passed + failed, failed,
                                "" if failed == 0 else out[-200:])
    # As in a CI log: each failure's short traceback (the failing line and its values).
    tracebacks = "\n".join(re.sub(r"_{4,}", "___", m.group(1).strip())
                           for m in _PYTEST_SECTION.finditer(report))
    summary = "; ".join(failures) + (f"\n{tracebacks}" if tracebacks else "")
    return ValidationReport(failed == 0, passed + failed, failed, summary)
