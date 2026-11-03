#!/usr/bin/env python3
"""Show the publication-gate race before and after its fix, on real Git, SQLite, and tests.

    python3 scripts/gate_race.py [--fixed REV] [--before REV]

It builds two trees from ``git archive FIXED`` (default ``v0.1.0``): one as is, and
one whose ``rtxn/coordinator.py`` comes from BEFORE (default ``fa74826``, the last
commit before the fix). In each, it runs ``tests/test_coordinator.py``, whose events
force one interleaving: agent A has moved ``main`` by CAS but has not yet marked its
task committed while agent B validates. It then replays that interleaving and checks
the invariant that the final ``main`` passes the hidden tests of every committed task.
The exit code is 0 only if the fixed tree passes the test and keeps the invariant
while the older tree fails both. Standard library only.
"""
from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
import tempfile
from typing import Dict, Tuple

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VIOLATED = 3  # exit code of PROBE when the final main fails a committed task's tests

PROBE = r'''
import os, sys, tempfile, threading
from rtxn.env import bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF
from tests.test_coordinator import (CART_A, HIDDEN, SEED, WAIT_S, FinalizeAfterB,
                                    Interleaving, _agent_b)

with tempfile.TemporaryDirectory(prefix="rtxn-gate-race-run-") as root:
    acceptance = os.path.join(root, "acceptance")
    os.makedirs(acceptance)
    for name, text in HIDDEN.items():
        with open(os.path.join(acceptance, name), "w", encoding="utf-8") as handle:
            handle.write(text)
    env = bootstrap(root, SEED, acceptance)
    try:
        s0 = env.repo.resolve(MAIN_REF)
        gate, out = Interleaving(), {}
        a = Session(env, FinalizeAfterB(env, gate), "A")
        a.begin("a")
        a.read("cart.py")
        a.write("cart.py", CART_A)
        b = threading.Thread(target=_agent_b, args=(root, acceptance, s0, gate, out))
        b.start()
        try:
            gate.wait(gate.b_released)
            published = a.commit()
        finally:
            gate.release()
            b.join(WAIT_S)
        if "error" in out:
            raise out["error"]
        for event in gate.events:
            print("  " + event)
        main = env.repo.resolve(MAIN_REF)
        names = {published.commit: "A's commit"}
        if out["b"].commit:
            names[out["b"].commit] = "B's commit"
        committed = [r[0] for r in env.store.conn.execute(
            "SELECT task FROM txn WHERE state='COMMITTED' ORDER BY id")]
        report = env.validator.validate(env.repo, main, committed)
        print(f"  final main: {names.get(main, main)}; committed tasks: {committed}")
        print(f"  hidden tests of the committed tasks on the final main: {report.render()}")
        sys.exit(0 if report.passed else VIOLATED)
    finally:
        env.store.close()
'''.replace("VIOLATED", str(VIOLATED))


def _git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", REPO, *args], capture_output=True, check=True).stdout


def _extract(rev: str, dest: str) -> None:
    archive = subprocess.Popen(["git", "-C", REPO, "archive", rev], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", dest], stdin=archive.stdout, check=True)
    archive.stdout.close()
    if archive.wait() != 0:
        raise SystemExit(f"git archive {rev} failed")


def _run(tree: str, *args: str) -> int:
    sys.stdout.flush()
    return subprocess.run([sys.executable, "-B", *args], cwd=tree).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixed", default="v0.1.0", help="revision with the fix and its test")
    parser.add_argument("--before", default="fa74826",
                        help="revision whose rtxn/coordinator.py predates the fix")
    args = parser.parse_args()
    fixed = _git("rev-parse", f"{args.fixed}^{{commit}}").decode().strip()
    before = _git("rev-parse", f"{args.before}^{{commit}}").decode().strip()
    print(f"fixed tree: {args.fixed} = {fixed}")
    print(f"older tree: {args.fixed} with rtxn/coordinator.py of {args.before} = {before}")
    print(f"Python {platform.python_version()}, {_git('--version').decode().strip()}")
    codes: Dict[str, Tuple[int, int]] = {}
    with tempfile.TemporaryDirectory(prefix="rtxn-gate-race-") as work:
        for label in ("fixed", "older"):
            tree = os.path.join(work, label)
            os.mkdir(tree)
            _extract(fixed, tree)
            if label == "older":
                with open(os.path.join(tree, "rtxn", "coordinator.py"), "wb") as handle:
                    handle.write(_git("show", f"{before}:rtxn/coordinator.py"))
            print(f"\n== {label}: python3 -m unittest -v tests.test_coordinator", flush=True)
            test = _run(tree, "-m", "unittest", "-v", "tests.test_coordinator")
            print(f"\n== {label}: the same interleaving, then the final main", flush=True)
            codes[label] = (test, _run(tree, "-c", PROBE))
    if codes == {"fixed": (0, 0), "older": (1, VIOLATED)}:
        print("\nPASS: with the fix, B validates with A's hidden tests and is rejected, so "
              "main passes every committed task's tests; before the fix, B validated "
              "without them and published a main that fails A's test.")
        return 0
    print(f"\nFAIL: unexpected exit codes (test, invariant): {codes}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
