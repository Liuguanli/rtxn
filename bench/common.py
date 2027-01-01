"""Shared helpers for the benchmarks: timing, CSV output, machine description."""
from __future__ import annotations

import csv
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Callable, Dict, Iterable, List, Mapping, Sequence, Tuple, TypeVar

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = os.path.join(ROOT, "results")
T = TypeVar("T")


class StoreError(Exception):
    """A store call failed; the agent logs it and starts a new transaction."""


class Busy(StoreError):
    """The store's lock was not granted within the busy timeout."""


def timed(fn: Callable[[], T]) -> Tuple[T, float]:
    """Run ``fn`` once; return its result and the elapsed wall time in seconds."""
    start = time.perf_counter()
    result = fn()
    return result, time.perf_counter() - start


def median(values: Sequence[float]) -> float:
    return statistics.median(values) if values else float("nan")


def scratch(prefix: str) -> str:
    """A fresh scratch directory (resolved, since macOS maps /tmp to /private/tmp)."""
    return os.path.realpath(tempfile.mkdtemp(prefix=prefix))


def write_csv(name: str, rows: Iterable[Mapping[str, object]], fields: Sequence[str]) -> str:
    os.makedirs(RESULTS, exist_ok=True)
    path = os.path.join(RESULTS, name)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _fmt(row[k]) for k in fields})
    return path


def _fmt(value: object) -> object:
    return f"{value:.6g}" if isinstance(value, float) else value


def machine() -> Dict[str, str]:
    def out(cmd: List[str]) -> str:
        try:
            return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()
        except OSError:
            return ""
    cpu = out(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor()
    return {"cpu": cpu, "cores": str(os.cpu_count()), "os": platform.platform(),
            "python": sys.version.split()[0], "git": out(["git", "--version"]),
            "sqlite": sqlite3.sqlite_version}


class TimedValidator:
    """Counts and times validation runs by shadowing ``validator.validate``."""

    def __init__(self, validator) -> None:
        self.seconds: List[float] = []
        self.inner = validator.validate
        validator.validate = self

    def __call__(self, *args, **kwargs):
        report, seconds = timed(lambda: self.inner(*args, **kwargs))
        self.seconds.append(seconds)
        return report


def write_machine(name: str) -> str:
    info = machine()
    return write_csv(name, [info], list(info))
