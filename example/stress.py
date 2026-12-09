"""Stress cases for the protocol: repeated invalidation, a wrong repair, a crash after the CAS.

    python3 -B -m example.stress [successive|bad-repair|crash|all] [--out CSV]

The seed repository and the scripted agents are those of the code example
(``python3 -B -m example``); each case changes one condition.

* successive: while B is still working, A publishes the tenant-scoped signature
  (S1) and then a third agent C renames DEFAULT_TENANT to DEFAULT_TENANT_ID (S2),
  so B's observation goes stale twice. Variants: reactive (notification and
  repair, twice); reactive-r1 (repair budget 1, so the second notification makes
  B abort and restart); ctr (commit-time repair: B keeps its patch and learns of
  each change only when its commit returns STALE); occ (abort and restart, twice).
* bad-repair: B's first repair is wrong. Independent validation rejects it and
  main does not move; B then fixes its patch (fix) or restarts (fallback). The
  failed repair and its validation run are counted in both variants.
* crash: the trusted process crashes right after the ref compare-and-swap. Until
  an operator runs ``python3 -m rtxn.recover``, every commit returns PAUSED and
  the ref guard rejects direct pushes. Recovery rolls A's publication forward and
  notifies B, which repairs and publishes; A's acceptance tests run on B's commit.

Each case prints its timeline and checks. ``--out`` writes one row per case and
variant with counts only (no timings), so re-runs produce identical files. The
agents are scripted stand-ins for LLM agents, so the counts are illustrative.
Exits non-zero if a check fails.
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from rtxn.coordinator import CTR, OCC, REACTIVE, CommitOutcome
from rtxn.env import Environment, TraceRow
from rtxn.gateway import Delta, Session
from rtxn.gitstore import MAIN_REF
from rtxn.validator import ValidationReport

from . import scenario as wl
from .schedules import Check, _concurrent_start, _crash, _push_bypass, _setup, _tree

logger = logging.getLogger("rtxn.example")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Agent C's task: rename the default-tenant constant that A introduced.
OLD_NAME, NEW_NAME = "DEFAULT_TENANT", "DEFAULT_TENANT_ID"
USERS_RENAMED = wl.USERS_TENANT.replace(OLD_NAME, NEW_NAME)
API_RENAMED = wl.API_TENANT.replace(OLD_NAME, NEW_NAME)
IMPORT_RENAMED = wl.IMPORT_TENANT.replace(OLD_NAME, NEW_NAME)
SERVICE_RENAMED = wl.SERVICE_TENANT.replace(OLD_NAME, NEW_NAME)
DEFAULT_ARG = f"tenant_id={OLD_NAME})"
# A wrong repair of B's caller: it passes the visible test but hard-codes a
# tenant, so B's hidden acceptance tests fail.
GREET_BAD = '''def greet(user_id):
    return format_greeting(get_user(user_id, "globex"))
'''

FIELDS = ("case", "variant", "b_calls", "wasted_calls", "b_lines", "wasted_lines",
          "repairs", "stale", "rejected", "paused", "aborts", "validations",
          "final_main", "final_tests", "checks")


# ------------------------------------------------------------------ policies
def c_rename(ws: wl.Workspace) -> None:
    """C inspects the constant's uses and renames it in both files."""
    ws.read("users.py")
    ws.search(OLD_NAME)
    ws.read("api.py")
    ws.write("users.py", USERS_RENAMED)
    ws.write("api.py", API_RENAMED)


def b_service(ws: wl.Workspace, observed_users: str) -> None:
    """scenario.b_service, extended to the renamed constant."""
    if NEW_NAME in observed_users:
        ws.write("service.py", SERVICE_RENAMED)
    else:
        wl.b_service(ws, observed_users)


def b_repair(ws: wl.Workspace, deltas: Sequence[wl.DeltaLike]) -> bool:
    """scenario.b_repair, extended to C's rename."""
    if any(d.kind == "file" and f"+{NEW_NAME} =" in d.diff for d in deltas):
        ws.edit("service.py", wl.IMPORT_TENANT, IMPORT_RENAMED)
        ws.edit("service.py", DEFAULT_ARG, f"tenant_id={NEW_NAME})")
        return True
    return wl.b_repair(ws, deltas)


# ------------------------------------------------------------------ counters
class CountingValidator:
    """Counts validation runs by shadowing ``validator.validate`` (cf. bench.common)."""

    def __init__(self, validator) -> None:
        self.runs = 0
        self.inner = validator.validate
        validator.validate = self

    def __call__(self, *args, **kwargs) -> ValidationReport:
        self.runs += 1
        return self.inner(*args, **kwargs)


class Ledger:
    """The affected agent B: commit outcomes, repairs, and work it discards."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.outcomes: Dict[str, int] = {}
        self.repairs = 0
        self.wasted_calls = 0
        self.wasted_lines = 0
        self._start = (0, 0)  # B's counters when its current transaction began

    def commit(self) -> CommitOutcome:
        outcome = self.session.commit()
        self.outcomes[outcome.status] = self.outcomes.get(outcome.status, 0) + 1
        if outcome.status == "ABORTED":
            self._discard()
        return outcome

    def repair(self, deltas: Sequence[Delta]) -> bool:
        repaired = b_repair(self.session, deltas)
        self.repairs += int(repaired)
        return repaired

    def patch(self, *edits: Tuple[str, str]) -> None:
        """One repair made of anchored edits to service.py."""
        for old, new in edits:
            self.session.edit("service.py", old, new)
        self.repairs += 1

    def abort(self) -> None:
        self.session.abort()
        self._discard()

    def restart(self) -> None:
        """Begin again at the current main and redo B's whole task."""
        b = self.session
        self._start = (b.tool_calls, b.lines_written)
        b.begin("b")
        observed = wl.b_inspect(b)
        wl.b_helpers(b)
        b_service(b, observed)

    def _discard(self) -> None:
        calls, lines = self._start
        self.wasted_calls += self.session.tool_calls - calls
        self.wasted_lines += self.session.lines_written - lines


@dataclass(frozen=True)
class StressResult:
    case: str
    variant: str
    final_tree: str
    integration: ValidationReport
    row: Dict[str, str]
    checks: Tuple[Check, ...]
    trace: Tuple[TraceRow, ...]

    @property
    def ok(self) -> bool:
        return all(passed for _, passed in self.checks)


def _finish(case: str, variant: str, env: Environment, ledger: Ledger,
            counter: CountingValidator, tasks: Sequence[str],
            checks: Sequence[Check]) -> StressResult:
    try:
        main = env.repo.resolve(MAIN_REF)
        integration = counter.inner(env.repo, main, tasks)  # not counted: CI, not the protocol
        env.trace.at("end")
        env.trace.add("CI", "integration tests on main", integration.render())
        checks = tuple(checks) + (("final main passes all acceptance tests", integration.passed),)
        b, outcomes = ledger.session, ledger.outcomes
        counts = {"b_calls": b.tool_calls, "wasted_calls": ledger.wasted_calls,
                  "b_lines": b.lines_written, "wasted_lines": ledger.wasted_lines,
                  "repairs": ledger.repairs, "stale": outcomes.get("STALE", 0),
                  "rejected": outcomes.get("REJECTED", 0), "paused": outcomes.get("PAUSED", 0),
                  "aborts": b.aborts, "validations": counter.runs}
        row = {"case": case, "variant": variant, **{k: str(v) for k, v in counts.items()},
               "final_main": env.labels.name(main),
               "final_tests": f"{integration.total - integration.failed}/{integration.total}",
               "checks": f"{sum(ok for _, ok in checks)}/{len(checks)}"}
        return StressResult(case, variant, _tree(env.repo, main), integration, row, checks,
                            tuple(env.trace.rows))
    finally:
        env.store.close()


def _published(env: Environment, txn: str) -> bool:
    return env.store.conn.execute("SELECT COUNT(*) FROM publication WHERE txn=?",
                                  (txn,)).fetchone()[0] > 0


def _intents(env: Environment) -> int:
    return env.store.conn.execute(
        "SELECT COUNT(*) FROM publication WHERE state='VALIDATED'").fetchone()[0]


def _notifies_b(outcome: CommitOutcome) -> bool:
    return any(n.startswith("B") for n in outcome.notified)


def _service_at_main(env: Environment) -> str:
    return env.repo.get_blob(env.repo.blob_at(env.repo.resolve(MAIN_REF), "service.py"))


# ------------------------------------------------------ successive invalidation
SUCCESSIVE = {"reactive": REACTIVE, "reactive-r1": REACTIVE, "ctr": CTR, "occ": OCC}


def _react(ledger: Ledger, variant: str, may_repair: bool) -> None:
    """B's response to a publication that invalidated its observation of users.py."""
    if variant in ("ctr", "occ"):
        if ledger.commit().status == "ABORTED":  # B learns of the change only here
            ledger.restart()
            return
    if not may_repair:
        ledger.abort()
        ledger.restart()
        return
    ledger.repair(ledger.session.refresh().deltas)


def run_successive(root: str, variant: str) -> StressResult:
    env, coordinator, a, b = _setup(root, SUCCESSIVE[variant])
    counter, ledger = CountingValidator(env.validator), Ledger(b)
    c = Session(env, coordinator, "C")
    observed = _concurrent_start(env, a, b)
    env.trace.at("t3")
    first = a.commit()
    env.trace.at("t4")
    b_service(b, observed)
    env.trace.at("t5")
    _react(ledger, variant, may_repair=True)
    c.begin("c")
    c_rename(c)
    env.trace.at("t6")
    second = c.commit()
    env.trace.at("t7")
    _react(ledger, variant, may_repair=variant != "reactive-r1")
    env.trace.at("t8")
    final = ledger.commit()
    if variant in ("reactive", "reactive-r1"):
        told = ("both publications notify B", _notifies_b(first) and _notifies_b(second))
    else:
        told = ("no notification: B learns of each change at its commit",
                not first.notified and not second.notified)
    expected = {
        "reactive": ("B repairs twice and never aborts", ledger.repairs == 2 and b.aborts == 0),
        "reactive-r1": ("B repairs once, then exceeds its budget and restarts at S2",
                        ledger.repairs == 1 and b.aborts == 1 and ledger.wasted_calls > 0),
        "ctr": ("two commits return STALE; B repairs twice and never aborts",
                ledger.outcomes.get("STALE") == 2 and ledger.repairs == 2 and b.aborts == 0),
        "occ": ("two commits abort; B restarts twice",
                b.aborts == 2 and ledger.wasted_calls > 0),
    }[variant]
    return _finish("successive", variant, env, ledger, counter, ("a", "b", "c"), (
        ("C's rename publishes S2 while B is still working", second.status == "PUBLISHED"),
        told, expected,
        ("B publishes the caller of the renamed API",
         final.status == "PUBLISHED" and _service_at_main(env) == SERVICE_RENAMED)))


# ------------------------------------------------------------ wrong repair
def run_bad_repair(root: str, variant: str) -> StressResult:
    env, _, a, b = _setup(root, REACTIVE)
    counter, ledger = CountingValidator(env.validator), Ledger(b)
    observed = _concurrent_start(env, a, b)
    env.trace.at("t3")
    a.commit()
    s1 = env.repo.resolve(MAIN_REF)
    env.trace.at("t4")
    b_service(b, observed)
    env.trace.at("t5")
    b.refresh()
    ledger.patch((wl.GREET_V0, GREET_BAD))
    env.trace.at("t6")
    rejected = ledger.commit()
    held = env.repo.resolve(MAIN_REF) == s1 and not _published(env, "B1")
    env.trace.at("t7")
    if variant == "fix":
        ledger.patch((wl.IMPORT_V0, wl.IMPORT_TENANT), (GREET_BAD, wl.GREET_TENANT))
    else:
        ledger.abort()
        ledger.restart()
    env.trace.at("t8")
    final = ledger.commit()
    expected = {
        "fix": ("B fixes its patch after the rejection and publishes without aborting",
                final.status == "PUBLISHED" and b.aborts == 0),
        "fallback": ("B falls back to a restart and publishes; discarded work counted",
                     final.status == "PUBLISHED" and b.aborts == 1 and ledger.wasted_calls > 0),
    }[variant]
    return _finish("bad-repair", variant, env, ledger, counter, ("a", "b"), (
        ("wrong repair rejected by independent validation",
         rejected.status == "REJECTED" and rejected.detail.startswith("validation")),
        ("main stays at S1 and no publication is recorded for B", held),
        expected,
        ("final service.py is the correct caller", _service_at_main(env) == wl.SERVICE_TENANT)))


# ------------------------------------------------------- crash after the CAS
def _recover_cli(env: Environment) -> Tuple[int, str]:
    """The operator's recovery command, run as a separate process."""
    proc = subprocess.run([sys.executable, "-B", "-m", "rtxn.recover", "--root", env.root],
                          cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    out = proc.stdout.strip()
    env.trace.add("Op", "python3 -m rtxn.recover",
                  f"exit {proc.returncode}: " + "; ".join(out.splitlines()))
    return proc.returncode, out


def run_crash(root: str, variant: str) -> StressResult:
    env, coordinator, a, b = _setup(root, REACTIVE)
    counter, ledger = CountingValidator(env.validator), Ledger(b)
    observed = _concurrent_start(env, a, b)
    s0 = env.repo.resolve(MAIN_REF)
    env.trace.at("t3")
    coordinator.crash_at = "after_ref"
    crashed = _crash(env, a.commit)
    s1, intents = env.repo.resolve(MAIN_REF), _intents(env)
    env.trace.at("t4")
    b_service(b, observed)
    env.trace.at("t5")
    paused = ledger.commit()
    pushed = _push_bypass(env, b)
    held = env.repo.resolve(MAIN_REF) == s1 and not _published(env, "B1")
    env.trace.at("t6")
    code, out = _recover_cli(env)
    env.labels.sync(env.repo)  # display names only: S1 was published by the crashed process
    env.trace.at("t7")
    deltas = b.refresh().deltas
    ledger.repair(deltas)
    env.trace.at("t8")
    final = ledger.commit()
    again, out_again = _recover_cli(env)
    return _finish("crash", variant, env, ledger, counter, ("a", "b"), (
        ("crash after the ref CAS: main moved, one intent unresolved",
         crashed and s1 != s0 and intents == 1),
        ("B's commit returns PAUSED and main stays at S1", paused.status == "PAUSED" and held),
        ("direct push during the pause rejected by the ref guard", pushed),
        ("operator recovery rolls A's publication forward",
         code == 0 and "roll metadata forward" in out and "unresolved intents: 0" in out),
        ("B is notified, repairs, and publishes; A's tests run on B's commit (5/5)",
         len(deltas) == 1 and final.status == "PUBLISHED" and "5/5" in final.detail),
        ("recovery is idempotent", again == 0 and "nothing to do" in out_again)))


# ----------------------------------------------------------------- driver
Runner = Callable[[str, str], StressResult]
CASES: Dict[str, Tuple[Runner, Tuple[str, ...], str]] = {
    "successive": (run_successive, tuple(SUCCESSIVE),
                   "Successive invalidation: A's signature change, then C's rename"),
    "bad-repair": (run_bad_repair, ("fix", "fallback"),
                   "A wrong repair is rejected; B fixes it or falls back to a restart"),
    "crash": (run_crash, ("reactive",),
              "Crash after the ref CAS: commits pause until operator recovery"),
}


def run_case(case: str, variant: str, workdir: Optional[str] = None) -> StressResult:
    runner, _, title = CASES[case]
    logger.info("\n== %s/%s: %s ==", case, variant, title)
    if workdir:
        root = os.path.join(workdir, f"{case}-{variant}")
        os.makedirs(root)
        result = runner(root, variant)
    else:
        with tempfile.TemporaryDirectory(prefix=f"rtxn-{case}-") as root:
            result = runner(root, variant)
    for description, passed in result.checks:
        logger.info("  [%s] %s", "ok" if passed else "FAIL", description)
    return result


def run_all(cases: Sequence[str], workdir: Optional[str] = None) -> List[StressResult]:
    return [run_case(case, variant, workdir)
            for case in cases for variant in CASES[case][1]]


def write_rows(path: str, results: Sequence[StressResult]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(r.row for r in results)


def summarize(results: Sequence[StressResult]) -> None:
    columns = ("case", "variant", "b_calls", "wasted_calls", "repairs", "stale", "rejected",
               "paused", "aborts", "validations", "final_main", "final_tests", "checks")
    logger.info("\n%s", "  ".join(f"{c:>12}" if i > 1 else f"{c:<12}"
                                   for i, c in enumerate(columns)))
    for r in results:
        logger.info("%s", "  ".join(f"{r.row[c]:>12}" if i > 1 else f"{r.row[c]:<12}"
                                     for i, c in enumerate(columns)))
    logger.info("(b_calls: tool calls by B, including discarded work; validations: runs "
                "triggered by commits; scripted agents, illustrative only)")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m example.stress",
                                     description=__doc__.splitlines()[0])
    parser.add_argument("case", nargs="?", default="all", choices=sorted(CASES) + ["all"])
    parser.add_argument("--out", help="write the per-variant counts to this CSV file")
    parser.add_argument("--workdir", help="keep repositories and txn.db under this new directory")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    if args.workdir:
        os.makedirs(args.workdir)
    results = run_all(list(CASES) if args.case == "all" else [args.case], args.workdir)
    summarize(results)
    if args.out:
        write_rows(args.out, results)
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
