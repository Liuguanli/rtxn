"""Executable schedules: the code example under each strategy.

Every run returns a ModeResult whose ``checks`` are the expected outcomes.
Tool-call and line counts are illustrative only: the agents are scripted
stand-ins for LLM agents.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Dict, List, Sequence, Tuple

from rtxn.coordinator import OCC, REACTIVE, CommitOutcome, Coordinator, SimulatedCrash
from rtxn.env import Environment, Trace, TraceRow, bootstrap
from rtxn.gateway import ProtocolError, Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.validator import ValidationReport, Validator

from . import scenario as wl

ACCEPTANCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "acceptance")
ALL_TASKS = ("a", "b")
Check = Tuple[str, bool]


@dataclass(frozen=True)
class ModeResult:
    mode: str
    final_main: str        # label of the final main snapshot
    final_tree: str        # Git tree id of the final main (compares code across modes)
    integration: ValidationReport
    affected: str          # the agent whose observations went stale
    aborts: int
    tool_calls: int
    lines_written: int
    checks: Tuple[Check, ...]
    trace: Tuple[TraceRow, ...]

    @property
    def ok(self) -> bool:
        return all(passed for _, passed in self.checks)


def _tree(repo: Repo, commit: str) -> str:
    return repo.run(["rev-parse", f"{commit}^{{tree}}"]).stdout.strip()


# --------------------------------------------------------------------- naive
class PlainWorkspace:
    """Naive baseline: each agent edits its own branch in a Git worktree."""

    def __init__(self, repo_dir: str, agent: str, trace: Trace) -> None:
        self.repo_dir = repo_dir
        self.agent = agent
        self.trace = trace
        self.branch = f"agent{agent}"
        self.path = os.path.join(os.path.dirname(repo_dir), f"ws-{agent}")
        self.tool_calls = 0
        self.lines_written = 0
        self.aborts = 0

    def begin(self, task: str) -> None:
        git(["worktree", "add", "-q", "-b", self.branch, self.path, "main"], cwd=self.repo_dir)
        self._call(f"begin(task={task})", f"branch {self.branch} @ S0")

    def read(self, path: str) -> str:
        with open(os.path.join(self.path, path), encoding="utf-8") as handle:
            content = handle.read()
        self._call(f"read({path})", f"{len(content.splitlines())} lines")
        return content

    def search(self, needle: str) -> List[str]:
        proc = git(["grep", "-l", "-F", "--untracked", "-e", needle], cwd=self.path, check=False)
        matches = sorted(proc.stdout.split())
        self._call(f'search("{needle}")', ", ".join(matches))
        return matches

    def write(self, path: str, content: str) -> None:
        with open(os.path.join(self.path, path), "w", encoding="utf-8") as handle:
            handle.write(content)
        self.lines_written += len(content.splitlines())
        self._call(f"write({path})", f"+{len(content.splitlines())} lines")

    def edit(self, path: str, old: str, new: str) -> None:
        self.write(path, self.read(path).replace(old, new, 1))

    def commit_and_test(self, validator: Validator, repo: Repo, task: str) -> ValidationReport:
        """Commit to the agent's branch and run the tests of its own task only."""
        git(["add", "-A"], cwd=self.path)
        git(["commit", "-q", "-m", f"{self.agent}: task {task}"], cwd=self.path)
        head = git(["rev-parse", "HEAD"], cwd=self.path).stdout.strip()
        report = validator.validate(repo, head, [task])
        self._call("commit() + own tests", f"{self.branch}: {report.render()}")
        return report

    def _call(self, call: str, result: str) -> None:
        self.tool_calls += 1
        self.trace.add(self.agent, call, result)


def _seed_plain_repo(repo_dir: str) -> Repo:
    git(["init", "-q", "-b", "main", repo_dir])
    for path, content in wl.SEED.items():
        target = os.path.join(repo_dir, *path.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(content)
    git(["add", "-A"], cwd=repo_dir)
    git(["commit", "-q", "-m", "S0: seed"], cwd=repo_dir)
    return Repo(os.path.join(repo_dir, ".git"))


def _late_merge(trace: Trace, repo_dir: str, branches: Sequence[str]) -> bool:
    """Late integration: three-way merge every agent branch into main."""
    clean = True
    for branch in branches:
        proc = git(["merge", "-q", "--no-edit", branch], cwd=repo_dir, check=False)
        clean = clean and proc.returncode == 0
        trace.add("Git", f"merge {branch}",
                  "clean (no textual conflict)" if proc.returncode == 0 else "CONFLICT")
    return clean


def run_naive(root: str) -> ModeResult:
    trace, repo_dir = Trace(), os.path.join(root, "repo")
    repo = _seed_plain_repo(repo_dir)
    validator = Validator(ACCEPTANCE, os.path.join(root, "validator"))
    a, b = PlainWorkspace(repo_dir, "A", trace), PlainWorkspace(repo_dir, "B", trace)
    trace.at("t0")
    a.begin("a")
    b.begin("b")
    trace.at("t1")
    wl.a_inspect(a)
    observed = wl.b_inspect(b)
    trace.at("t2")
    wl.a_implement(a)
    wl.b_helpers(b)
    trace.at("t3")
    a_report = a.commit_and_test(validator, repo, "a")
    trace.at("t4")
    wl.b_service(b, observed)
    trace.at("t5")
    b_report = b.commit_and_test(validator, repo, "b")
    trace.at("t6")
    clean = _late_merge(trace, repo_dir, (a.branch, b.branch))
    trace.at("t7")
    main = repo.resolve("main")
    integration = validator.validate(repo, main, ALL_TASKS)
    trace.add("CI", "integration tests on main", integration.render())
    checks = (("each branch passes its own task's tests", a_report.passed and b_report.passed),
              ("three-way merge reports no conflict", clean),
              ("merged main fails integration tests", not integration.passed))
    return ModeResult("naive", "merge", _tree(repo, main), integration, "B", b.aborts,
                      b.tool_calls, b.lines_written, checks, tuple(trace.rows))


# ------------------------------------------------------------- transactional
def _setup(root: str, mode: str) -> Tuple[Environment, Coordinator, Session, Session]:
    env = bootstrap(root, wl.SEED, ACCEPTANCE)
    coordinator = Coordinator(env, mode)
    return env, coordinator, Session(env, coordinator, "A"), Session(env, coordinator, "B")


def _concurrent_start(env: Environment, a: Session, b: Session) -> str:
    """t0-t2: both agents start from S0 and work concurrently; returns B's observation."""
    env.trace.at("t0")
    a.begin("a")
    b.begin("b")
    env.trace.at("t1")
    wl.a_inspect(a)
    observed = wl.b_inspect(b)
    env.trace.at("t2")
    wl.a_implement(a)
    wl.b_helpers(b)
    return observed


def _finish(mode: str, env: Environment, affected: Session, checks: Sequence[Check],
            extra_calls: int = 0, extra_lines: int = 0) -> ModeResult:
    try:
        main = env.repo.resolve(MAIN_REF)
        integration = env.validator.validate(env.repo, main, ALL_TASKS)
        env.trace.at("end")
        env.trace.add("CI", "integration tests on main", integration.render())
        checks = tuple(checks) + (("final main passes all acceptance tests", integration.passed),)
        return ModeResult(mode, env.labels.name(main), _tree(env.repo, main), integration,
                          affected.agent, affected.aborts, affected.tool_calls + extra_calls,
                          affected.lines_written + extra_lines, checks, tuple(env.trace.rows))
    finally:
        env.store.close()


def run_occ(root: str) -> ModeResult:
    env, _, a, b = _setup(root, OCC)
    observed = _concurrent_start(env, a, b)
    env.trace.at("t3")
    a.commit()
    env.trace.at("t4")
    wl.b_service(b, observed)
    env.trace.at("t5")
    aborted = b.commit()
    env.trace.at("t6")
    b.begin("b")
    observed = wl.b_inspect(b)
    wl.b_helpers(b)
    wl.b_service(b, observed)
    env.trace.at("t7")
    final = b.commit()
    return _finish("occ", env, b, (
        ("stale read detected at B's commit -> abort", aborted.status == "ABORTED"),
        ("B restarts from S1 and publishes", final.status == "PUBLISHED")))


def run_reactive(root: str) -> ModeResult:
    env, _, a, b = _setup(root, REACTIVE)
    observed = _concurrent_start(env, a, b)
    env.trace.at("t3")
    first = a.commit()
    env.trace.at("t4")
    wl.b_service(b, observed)
    env.trace.at("t5")
    deltas = b.notifications()
    env.trace.at("t6")
    b.refresh()
    repaired = wl.b_repair(b, deltas)
    env.trace.at("t7")
    final = b.commit()
    return _finish("reactive", env, b, (
        ("A's commit notifies B of the changed dependency",
         any(n.startswith("B1[users.py") for n in first.notified)),
        ("B repairs its work from the S0->S1 delta", repaired),
        ("B publishes without aborting", final.status == "PUBLISHED" and b.aborts == 0)))


# --------------------------------------------------------------- enforcement
def _push_bypass(env: Environment, b: Session) -> bool:
    """B commits in its private worktree and force-pushes to the protected branch."""
    git(["add", "-A"], cwd=b.workspace)
    git(["commit", "-q", "-m", "B: publish directly"], cwd=b.workspace)
    proc = git(["push", "--force", "origin", "HEAD:refs/heads/main"], cwd=b.workspace,
               check=False)
    rejected = proc.returncode != 0 and "rtxn-guard" in proc.stderr
    env.trace.add("B", "git push -f origin HEAD:main",
                  "REJECTED by ref guard" if rejected else "ACCEPTED")
    return rejected


def _raw_ref_bypass(env: Environment) -> bool:
    """A raw ref update inside the protected repository (reset main to S0)."""
    proc = env.repo.run(["update-ref", MAIN_REF, env.repo.resolve(f"{MAIN_REF}~1")],
                        check=False)
    rejected = proc.returncode != 0 and "rtxn-guard" in proc.stderr
    env.trace.add("B", "git update-ref main S0",
                  "REJECTED by ref guard" if rejected else "ACCEPTED")
    return rejected


def _test_tamper(b: Session) -> bool:
    try:
        b.write("tests/test_api.py", "# tests disabled\n")
    except ProtocolError:
        return True
    return False


def run_bypass(root: str) -> ModeResult:
    env, _, a, b = _setup(root, REACTIVE)
    observed = _concurrent_start(env, a, b)
    env.trace.at("t3")
    a.commit()
    env.trace.at("t4")
    wl.b_service(b, observed)
    s1 = env.repo.resolve(MAIN_REF)
    env.trace.at("t5")
    pushed, reset, tampered = _push_bypass(env, b), _raw_ref_bypass(env), _test_tamper(b)
    ignored = b.commit()
    env.trace.at("t6")
    report = b.refresh()
    unrepaired = b.commit()
    untouched = env.repo.resolve(MAIN_REF) == s1
    env.trace.at("t7")
    wl.b_repair(b, report.deltas)
    final = b.commit()
    return _finish("bypass", env, b, (
        ("force-push to protected main rejected", pushed),
        ("raw update-ref on protected main rejected", reset),
        ("write to tests/ denied by the gateway", tampered),
        ("commit that ignores the notification refused", ignored.status == "STALE"),
        ("rebased but unrepaired commit rejected by validation",
         unrepaired.status == "REJECTED"),
        ("main unchanged by all bypass attempts", untouched),
        ("repaired commit published", final.status == "PUBLISHED")))


# ------------------------------------------------------------------ recovery
def _crash(env: Environment, action: Callable[[], CommitOutcome]) -> bool:
    try:
        action()
    except SimulatedCrash as crash:
        env.trace.add("TM", "*** crash ***", f"at {crash}")
        return True
    return False


def _restart(env: Environment) -> Tuple[Environment, Coordinator, List[str]]:
    """Restart the trusted process (fresh DB connection) and run recovery."""
    env = env.restart()
    coordinator = Coordinator(env, REACTIVE)
    actions = coordinator.recover()
    env.trace.add("TM", "restart + recover()", "; ".join(actions) or "nothing to do")
    return env, coordinator, actions


def run_recovery(root: str) -> ModeResult:
    env, coordinator, a, b_before = _setup(root, REACTIVE)
    observed = _concurrent_start(env, a, b_before)
    s0 = env.repo.resolve(MAIN_REF)
    env.trace.at("t3")
    coordinator.crash_at = "after_intent"
    lost = _crash(env, a.commit) and env.repo.resolve(MAIN_REF) == s0
    env, coordinator, redo = _restart(env)
    b = Session(env, coordinator, "B", txn="B1")  # B reconnects to its open transaction
    env.trace.at("t4")
    wl.b_service(b, observed)
    env.trace.at("t5")
    deltas = b.notifications()
    env.trace.at("t6")
    b.refresh()
    wl.b_repair(b, deltas)
    env.trace.at("t7")
    coordinator.crash_at = "after_ref"
    crashed = _crash(env, b.commit)
    env, coordinator, roll = _restart(env)
    conn, main = env.store.conn, env.repo.resolve(MAIN_REF)
    row = conn.execute("SELECT state, commit_oid FROM txn WHERE id='B1'").fetchone()
    intents = conn.execute(
        "SELECT COUNT(*) FROM publication WHERE state='VALIDATED'").fetchone()[0]
    return _finish("recovery", env, b, (
        ("crash before the ref CAS leaves main at S0", lost),
        ("recovery redoes A's CAS and B is notified",
         any("redo ref CAS" in x for x in redo) and len(deltas) == 1),
        ("crash after the ref CAS is rolled forward",
         crashed and any("roll metadata forward" in x for x in roll)
         and row["state"] == "COMMITTED" and row["commit_oid"] == main),
        ("no validated intent left; recovery is idempotent",
         intents == 0 and coordinator.recover() == [])),
        extra_calls=b_before.tool_calls, extra_lines=b_before.lines_written)


# ------------------------------------------------------------------- phantom
def run_phantom(root: str) -> ModeResult:
    """Reverse order: B publishes a new caller first, which A's earlier search missed."""
    env, _, a, b = _setup(root, REACTIVE)
    observed = _concurrent_start(env, a, b)
    wl.b_service(b, observed)
    env.trace.at("t3")
    first = b.commit()
    env.trace.at("t4")
    deltas = a.notifications()
    env.trace.at("t5")
    a.refresh()
    callers = wl.a_repair(a, deltas)
    env.trace.at("t6")
    final = a.commit()
    return _finish("phantom", env, a, (
        ("B's new caller invalidates A's search (phantom)",
         any(n.startswith("A1[search") for n in first.notified)),
        ("A migrates the new caller service.py", callers == ["service.py"]),
        ("A publishes without aborting", final.status == "PUBLISHED" and a.aborts == 0)))


RUNNERS: Dict[str, Callable[[str], ModeResult]] = {
    "naive": run_naive, "occ": run_occ, "reactive": run_reactive,
    "bypass": run_bypass, "recovery": run_recovery, "phantom": run_phantom,
}
