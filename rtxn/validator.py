"""Independent validator: runs trusted tests on the exact candidate commit.

By default it runs ``unittest`` on the candidate's ``tests/`` and on the hidden
``task_<task>.py`` files of the acceptance directory. If that directory holds a
``suite.json``, it runs pytest instead, once per task, in the style of CooperBench:
the trusted copy of the reset paths (``tests/``) replaces the candidate's, the
task's hidden ``task_<task>.patch`` is applied, and the configured test files run
against the candidate's sources.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .gitstore import Repo
from .substrate import (
    IGNORED_DIRS,
    STATE_ROOT_ARTIFACTS,
    STATE_ROOT_DIRS,
    is_strict_subpath,
    same_or_subpath,
    same_path,
)

_HIDDEN = "_acceptance"
_TASK_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_TIMEOUT_S = 60
_ERROR_LINE = re.compile(r"^(\w+(?:Error|Exception)): .*$", re.MULTILINE)
_SUITE = "suite.json"
_SUMMARY_LIMIT = 2000
_PYTEST_COUNT = re.compile(r"(\d+) (passed|failed|errors?)\b")
_PYTEST_FAILURE = re.compile(r"^(?:FAILED|ERROR) \S.*$", re.MULTILINE)
_PYTEST_SECTION = re.compile(r"^=+ (?:FAILURES|ERRORS) =+$(.*?)(?=^=+ )", re.MULTILINE | re.DOTALL)


@dataclass(frozen=True)
class Suite:
    """A pytest suite with hidden per-task test patches (``suite.json``)."""

    python: str
    base: str  # trusted copies of the reset paths
    reset: tuple[str, ...]
    args: tuple[str, ...]  # test files (and options) passed to pytest
    pythonpath: str  # the candidate's import root, e.g. ``src``
    timeout_s: int

    @classmethod
    def load(cls, acceptance_dir: str) -> Suite | None:
        path = os.path.join(acceptance_dir, _SUITE)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as handle:
            spec = json.load(handle)
        return cls(
            python=spec["python"],
            base=os.path.join(acceptance_dir, spec.get("base", "base")),
            reset=tuple(spec.get("reset", ["tests"])),
            args=tuple(spec["args"]),
            pythonpath=spec.get("pythonpath", "src"),
            timeout_s=int(spec.get("timeout_s", 300)),
        )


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
            if member.issym() or member.islnk() or not is_strict_subpath(target, root):
                raise ValueError(f"unsafe archive member: {member.name}")
        if sys.version_info >= (3, 12):
            tar.extractall(dest, filter="data")
        else:
            tar.extractall(dest)


def _copy_regular_no_follow(src_path: str, dst_path: str) -> bool:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(src_path, flags)
    except OSError:
        return False
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            os.close(fd)
            return False
        r_handle = os.fdopen(fd, "rb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    with r_handle, open(dst_path, "wb") as w_handle:
        shutil.copyfileobj(r_handle, w_handle)
    if os.name != "nt" and fst.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
        os.chmod(dst_path, 0o755)
    return True


def _safe_copy_workspace(
    workspace_dir: str,
    dest: str,
    exclude_roots: Sequence[str] = (),
) -> None:
    """Copy regular in-root workspace files into ``dest`` without following symlinks."""
    ws_real = os.path.realpath(workspace_dir)
    dest_real = os.path.realpath(dest)
    raw_excl = [dest_real, *(os.path.realpath(p) for p in exclude_roots if p)]
    blocked = [p for p in raw_excl if is_strict_subpath(p, ws_real)]
    same_root = any(same_path(ws_real, p) for p in raw_excl)
    os.makedirs(dest, exist_ok=True)
    for cur_root, dirs, files in os.walk(ws_real, topdown=True, followlinks=False):
        at_ws_root = same_path(cur_root, ws_real)
        kept_dirs: list[str] = []
        for dname in sorted(dirs):
            if dname in IGNORED_DIRS or dname == _HIDDEN:
                continue
            if same_root and at_ws_root and dname in STATE_ROOT_DIRS:
                continue
            dfull = os.path.join(cur_root, dname)
            if os.path.islink(dfull):
                continue
            dreal = os.path.realpath(dfull)
            if not is_strict_subpath(dreal, ws_real) or any(
                same_or_subpath(dreal, b) for b in blocked
            ):
                continue
            kept_dirs.append(dname)
        dirs[:] = kept_dirs

        rel_dir = os.path.relpath(cur_root, ws_real)
        target_dir = dest if rel_dir == "." else os.path.join(dest, rel_dir)
        os.makedirs(target_dir, exist_ok=True)
        for fname in sorted(files):
            if fname.endswith((".pyc", ".pyo", ".tmp")):
                continue
            if same_root and at_ws_root and fname in STATE_ROOT_ARTIFACTS:
                continue
            full = os.path.join(cur_root, fname)
            if os.path.islink(full):
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or not is_strict_subpath(
                os.path.realpath(full), ws_real
            ):
                continue
            _copy_regular_no_follow(full, os.path.join(target_dir, fname))


def _check_tasks(tasks: Sequence[str]) -> ValidationReport | None:
    for task in tasks:
        if not _TASK_RE.fullmatch(task) or task in (".", ".."):
            return ValidationReport(False, 1, 1, f"invalid task identifier: {task!r}")
    return None


class Validator:
    """Visible ``tests/`` plus hidden per-task acceptance tests the agents never see."""

    def __init__(self, acceptance_dir: str, work_root: str) -> None:
        self.acceptance_dir = acceptance_dir
        self.work_root = work_root
        self.suite = Suite.load(acceptance_dir)
        os.makedirs(work_root, exist_ok=True)

    def _run_populated(
        self, populate: Callable[[str], None], tasks: Sequence[str]
    ) -> ValidationReport:
        bad = _check_tasks(tasks)
        if bad is not None:
            return bad
        if self.suite is not None:
            return self._validate_suite_populated(self.suite, populate, tasks)
        with tempfile.TemporaryDirectory(dir=self.work_root) as sandbox:
            src = os.path.join(sandbox, "src")
            populate(src)
            hidden = os.path.join(src, _HIDDEN)
            shutil.rmtree(hidden, ignore_errors=True)
            os.makedirs(hidden)
            open(os.path.join(hidden, "__init__.py"), "w", encoding="utf-8").close()
            for task in sorted(set(tasks)):
                task_file = os.path.join(self.acceptance_dir, f"task_{task}.py")
                if not os.path.isfile(task_file):
                    return ValidationReport(False, 1, 1, f"missing acceptance test: task_{task}.py")
                shutil.copy(task_file, os.path.join(hidden, f"test_task_{task}.py"))
            reports = [
                self._run(src, suite)
                for suite in ("tests", _HIDDEN)
                if os.path.isdir(os.path.join(src, suite))
            ]
        failed = sum(r.failed for r in reports)
        summary = next((r.summary for r in reports if not r.passed), "")
        return ValidationReport(failed == 0, sum(r.total for r in reports), failed, summary)

    def validate(self, repo: Repo, commit: str, tasks: Sequence[str]) -> ValidationReport:
        bad = _check_tasks(tasks)
        if bad is not None:
            return bad
        if self.suite is not None:
            return self._validate_suite(self.suite, repo, commit, tasks)

        def _from_archive(dest: str) -> None:
            archive = os.path.join(os.path.dirname(dest), "candidate.tar")
            repo.run(["archive", "--format=tar", "-o", archive, commit])
            _safe_extract(archive, dest)

        return self._run_populated(_from_archive, tasks)

    def validate_directory(
        self,
        workspace_dir: str,
        tasks: Sequence[str],
        exclude_roots: Sequence[str] = (),
    ) -> ValidationReport:
        """Validate a plain filesystem directory snapshot without requiring Git."""
        ws_real = os.path.realpath(workspace_dir)
        all_excluded = (self.work_root, *exclude_roots)
        return self._run_populated(
            lambda dest: _safe_copy_workspace(ws_real, dest, exclude_roots=all_excluded),
            tasks,
        )

    @staticmethod
    def _run(src: str, suite: str) -> ValidationReport:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", suite, "-t", "."],
            cwd=src,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
        )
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
    def _validate_suite_populated(
        self,
        suite: Suite,
        populate: Callable[[str], None],
        tasks: Sequence[str],
    ) -> ValidationReport:
        reports: list[ValidationReport] = []
        with tempfile.TemporaryDirectory(dir=self.work_root) as sandbox:
            for task in sorted(set(tasks)):
                src = os.path.join(sandbox, task)
                populate(src)
                for rel in suite.reset:
                    shutil.rmtree(os.path.join(src, rel), ignore_errors=True)
                    shutil.copytree(os.path.join(suite.base, rel), os.path.join(src, rel))
                patch = os.path.join(self.acceptance_dir, f"task_{task}.patch")
                if os.path.exists(patch) and not _apply(src, patch):
                    reports.append(
                        ValidationReport(False, 1, 1, f"the hidden tests of {task} do not apply")
                    )
                    continue
                reports.append(_pytest(suite, src))
        failed = sum(r.failed for r in reports)
        summary = "; ".join(r.summary for r in reports if not r.passed)
        return ValidationReport(
            failed == 0, sum(r.total for r in reports), failed, summary[:_SUMMARY_LIMIT]
        )

    def _validate_suite(
        self, suite: Suite, repo: Repo, commit: str, tasks: Sequence[str]
    ) -> ValidationReport:
        with tempfile.TemporaryDirectory(dir=self.work_root) as archive_box:
            archive = os.path.join(archive_box, "candidate.tar")
            repo.run(["archive", "--format=tar", "-o", archive, commit])
            return self._validate_suite_populated(
                suite, lambda dest: _safe_extract(archive, dest), tasks
            )


def _apply(src: str, patch: str) -> bool:
    """Apply the trusted patch to the isolated tree. Only the three-way fallback needs Git metadata."""
    plain = subprocess.run(
        ["git", "apply", "--no-index", "--ignore-whitespace", "--ignore-space-change", patch],
        cwd=src, capture_output=True, text=True, check=False,
        env=dict(os.environ, GIT_CEILING_DIRECTORIES=os.path.dirname(os.path.realpath(src))),
    )
    if plain.returncode == 0:
        return True
    subprocess.run(["git", "init", "-q"], cwd=src, check=True, capture_output=True)
    return subprocess.run(
        ["git", "apply", "--3way", patch], cwd=src, capture_output=True, text=True, check=False
    ).returncode == 0


def _pytest(suite: Suite, src: str) -> ValidationReport:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env.update(
        PYTHONPATH=os.path.join(src, suite.pythonpath), PYTHONDONTWRITEBYTECODE="1", COLUMNS="400"
    )  # summary lines keep their messages, whatever the caller
    try:
        proc = subprocess.run(
            [
                suite.python,
                "-m",
                "pytest",
                "-q",
                "--tb=short",
                "-rfE",
                "-p",
                "no:cacheprovider",
                *suite.args,
            ],
            cwd=src,
            env=env,
            capture_output=True,
            text=True,
            timeout=suite.timeout_s,
        )
    except subprocess.TimeoutExpired:
        return ValidationReport(False, 1, 1, f"the tests timed out after {suite.timeout_s} s")
    report = proc.stdout.strip()  # pytest's report; stderr may follow its summary line
    counts = {
        kind.rstrip("s"): int(n)
        for n, kind in _PYTEST_COUNT.findall(report.splitlines()[-1] if report else "")
    }
    passed, failed = counts.get("passed", 0), counts.get("failed", 0) + counts.get("error", 0)
    if proc.returncode != 0 and failed == 0:  # e.g. a collection or import error
        failed = 1
    failures = _PYTEST_FAILURE.findall(report)
    if not failures:
        out = (proc.stdout + proc.stderr).strip()
        return ValidationReport(
            failed == 0, passed + failed, failed, "" if failed == 0 else out[-200:]
        )
    # As in a CI log: each failure's short traceback (the failing line and its values).
    tracebacks = "\n".join(
        re.sub(r"_{4,}", "___", m.group(1).strip()) for m in _PYTEST_SECTION.finditer(report)
    )
    summary = "; ".join(failures) + (f"\n{tracebacks}" if tracebacks else "")
    return ValidationReport(failed == 0, passed + failed, failed, summary)
