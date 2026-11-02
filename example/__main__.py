"""Replay the paper's running example in one mode or in all six.

    python3 -B -m example [naive|occ|reactive|bypass|recovery|phantom|all] [--workdir DIR]

Each mode runs the two-agent example in a fresh temporary directory (or under
``--workdir`` to keep the Git repositories and the SQLite metadata for inspection),
prints the execution timeline and the expected-outcome checks, and exits non-zero
if any check fails.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
from typing import List, Optional, Sequence

from .schedules import RUNNERS, ModeResult

logger = logging.getLogger("rtxn.example")

DESCRIPTIONS = {
    "naive": "Naive multi-agent: Git worktrees + late three-way merge",
    "occ": "MVCC + OCC: stale read detected at commit -> abort and retry",
    "reactive": "Ours: MVCC + OCC + notification -> incremental repair",
    "bypass": "Enforcement: direct publication and test tampering are rejected",
    "recovery": "Crash recovery around the atomic ref compare-and-swap",
    "phantom": "Predicate (search) dependency: a new caller appears",
}


def run_mode(mode: str, workdir: Optional[str]) -> ModeResult:
    logger.info("\n== %s: %s ==", mode, DESCRIPTIONS[mode])
    if workdir:
        root = os.path.join(workdir, mode)
        os.makedirs(root)
        result = RUNNERS[mode](root)
    else:
        with tempfile.TemporaryDirectory(prefix=f"rtxn-{mode}-") as root:
            result = RUNNERS[mode](root)
    for description, passed in result.checks:
        logger.info("  [%s] %s", "ok" if passed else "FAIL", description)
    return result


def summarize(results: Sequence[ModeResult]) -> None:
    logger.info("\n%-9s%-7s%-13s%-7s%7s%7s%7s  %s", "mode", "main", "integration",
                "agent", "aborts", "calls", "lines", "checks")
    for r in results:
        passed = sum(ok for _, ok in r.checks)
        tests = f"{r.integration.total - r.integration.failed}/{r.integration.total} pass"
        logger.info("%-9s%-7s%-13s%-7s%7d%7d%7d  %d/%d %s", r.mode, r.final_main, tests,
                    r.affected, r.aborts, r.tool_calls, r.lines_written, passed,
                    len(r.checks), "ok" if r.ok else "FAILED")
    logger.info("(calls/lines: tool calls and lines written by the affected agent; "
                "scripted agents, illustrative only)")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m example",
                                     description=__doc__.splitlines()[0])
    parser.add_argument("mode", nargs="?", default="all", choices=sorted(RUNNERS) + ["all"])
    parser.add_argument("--workdir", help="keep repositories and txn.db under this new directory")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    if args.workdir:
        os.makedirs(args.workdir)
    modes = list(RUNNERS) if args.mode == "all" else [args.mode]
    results = [run_mode(mode, args.workdir) for mode in modes]
    summarize(results)
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
