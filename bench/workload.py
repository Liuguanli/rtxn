"""A synthetic concurrent multi-agent coding workload under six strategies (not in the paper).

    python3 -B -m bench.workload [--quick] [--jobs N] [--seeds K]

N scripted agents change one shared repository at the same time. Half of them
are *providers*: provider k adds a ``unit`` parameter to ``fn_k_a`` in
``mod_k.py`` and migrates every caller it can find with a search. The others
are *consumers*: each adds ``deps`` feature files (``feature_<task>.py``, then
``feature_<task>_<j>.py``) that call one library function with the signature it
read, spread over its work. A consumer is TRUE (it calls ``fn_k_a`` of a provider, a real semantic
dependency), FALSE (it calls ``fn_k_b`` in a provider's file, which the change
does not affect), or NONE (it calls a module that no provider changes). Every
agent also writes ``work`` independent files, the bulk of a coding task.

serial    one agent at a time through the gateway (the reference result)
naive     private Git worktrees, own tests per branch, late three-way merge
occ       gateway with MVCC + OCC: a stale dependency aborts; the agent restarts
notify    gateway notifications, but the agent restarts on any notification
ctr       commit-time repair: no notifications while working; a commit that hits a
          stale dependency returns STALE with the changes, the agent keeps its
          patch, repairs it, and commits again (same gate, tests, and budget)
reactive  gateway notifications + incremental repair (the proposed design)

The agents are deterministic scripts, not LLMs: a tool call stands in for an
LLM turn, and repair succeeds because the scripted policy is correct. Hidden
per-task acceptance tests, which the agents never see, judge the integrated
result. Agents of the parallel strategies take one tool call per round in a
seeded random order, so makespan is the number of rounds (sequential calls).
"""
from __future__ import annotations

import argparse
import csv
import os
import random
import re
import shutil
import statistics
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from typing import Callable, Dict, Generator, List, Mapping, Optional, Sequence, Tuple

from example.schedules import PlainWorkspace
from rtxn.coordinator import CTR, OCC, REACTIVE, Coordinator
from rtxn.env import Trace, bootstrap
from rtxn.gateway import Delta, Session
from rtxn.gitstore import MAIN_REF, Repo, git
from rtxn.validator import Validator

from .common import RESULTS, TimedValidator, scratch, timed, write_csv

SERIAL, NAIVE, NOTIFY = "serial", "naive", "notify"
STRATEGIES = (SERIAL, NAIVE, OCC, NOTIFY, CTR, REACTIVE)
PROVIDER, TRUE, FALSE, NONE = "provider", "true", "false", "none"
WORK = (10, 30)       # independent work units per agent (tool calls)
MAX_ATTEMPTS = 20     # restarts before an agent gives up
MAX_COMMITS = 20      # commit calls per attempt
SEEDS = (1, 2, 3)

Steps = Generator[None, None, object]


@dataclass(frozen=True)
class Config:
    agents: int
    p_true: float           # fraction of consumers with a real dependency on a provider
    p_false: float = 0.0    # fraction that only share a file with a provider
    timing: float = 1.0     # scales provider work: >1 publishes the API change later
    seed: int = 1
    deps: int = 1           # consumer files that call the function the consumer read


@dataclass(frozen=True)
class Spec:
    task: str
    kind: str
    module: int
    fn: str
    work: int
    cut: int  # work units done before the agent writes its main change
    deps: int = 1  # dependent files of a consumer, written from unit ``cut`` on

    @property
    def name(self) -> str:
        return f"fn_{self.module:03d}_{self.fn}"

    @property
    def mod_path(self) -> str:
        return f"mod_{self.module:03d}.py"

    def dep_name(self, j: int) -> str:
        return f"feature_{self.task}" + (f"_{j}" if j else "")

    def dep_path(self, j: int) -> str:
        return f"{self.dep_name(j)}.py"

    def dep_unit(self, j: int) -> int:
        """The work unit after which dependent file ``j`` is written."""
        return self.cut + j * (self.work - self.cut) // self.deps


# ------------------------------------------------------------------ workload
def make_specs(cfg: Config) -> List[Spec]:
    """Agent tasks; the random draws do not depend on p_true, p_false, or timing."""
    providers = max(1, cfg.agents // 2)
    consumers = cfg.agents - providers
    stable = max(4, providers)
    n_true, n_false = int(cfg.p_true * consumers + .5), int(cfg.p_false * consumers + .5)
    if n_true + n_false > consumers:
        raise ValueError(f"p_true + p_false > 1 in {cfg}")
    rng = random.Random(f"specs-{cfg.agents}-{cfg.seed}")
    specs = []
    for k in range(providers):
        work = max(1, int(cfg.timing * rng.randint(*WORK) + .5))
        specs.append(Spec(f"p{k:02d}", PROVIDER, k, "a", work, int(rng.random() * work + .5)))
    ranks = list(range(consumers))
    random.Random(f"kinds-{cfg.agents}-{cfg.seed}").shuffle(ranks)  # TRUE sets are nested
    for j in range(consumers):
        provider, other = rng.randrange(providers), providers + rng.randrange(stable)
        fn, work = rng.choice("ab"), rng.randint(*WORK)
        cut = int(rng.random() * work + .5)
        rank = ranks[j]
        if rank < n_true:
            kind, module, fn = TRUE, provider, "a"
        elif rank < n_true + n_false:
            kind, module, fn = FALSE, provider, "b"
        else:
            kind, module = NONE, other
        specs.append(Spec(f"c{j:02d}", kind, module, fn, work, cut, cfg.deps))
    return specs


def modules(specs: Sequence[Spec]) -> int:
    providers = sum(s.kind == PROVIDER for s in specs)
    return providers + max(4, providers)


def mod_source(i: int, v1: bool = False) -> str:
    fn_a = (f"def fn_{i:03d}_a(x, unit):\n    return x * unit + {i + 1}\n" if v1 else
            f"def fn_{i:03d}_a(x):\n    return x + {i + 1}\n")
    fn_b = f"def fn_{i:03d}_b(x):\n    return x - {i + 1}\n"
    return ("DEFAULT_UNIT = 1\n\n\n" if v1 else "") + fn_a + "\n\n" + fn_b


def feature_source(spec: Spec, new_signature: bool, j: int = 0) -> str:
    imports = f"DEFAULT_UNIT, {spec.name}" if new_signature else spec.name
    call = f"{spec.name}(x, DEFAULT_UNIT)" if new_signature else f"{spec.name}(x)"
    return (f"from mod_{spec.module:03d} import {imports}\n\n\n"
            f"def {spec.dep_name(j)}(x):\n    return {call} * 2\n")


def migration(name: str) -> Tuple[Tuple[str, str], ...]:
    """The two edits that move a caller of ``name`` to the new signature."""
    return ((f"import {name}\n", f"import DEFAULT_UNIT, {name}\n"),
            (f"{name}(x)", f"{name}(x, DEFAULT_UNIT)"))


def step_path(task: str, k: int) -> str:
    return f"work/{task}/step_{k:03d}.py"


def step_source(task: str, k: int) -> str:
    return f"# {task}: unit {k}\nSTEP = {k}\n"


def seed_files(specs: Sequence[Spec]) -> Dict[str, str]:
    count = modules(specs)
    files = {"tests/__init__.py": ""}
    lines = ["import unittest\n\n"]
    asserts = []
    for i in range(count):
        files[f"mod_{i:03d}.py"] = mod_source(i)
        files[f"api_{i:03d}.py"] = (f"from mod_{i:03d} import fn_{i:03d}_a\n\n\n"
                                    f"def handle_{i:03d}(x):\n    return fn_{i:03d}_a(x)\n")
        lines.append(f"from api_{i:03d} import handle_{i:03d}\n")
        asserts.append(f"        self.assertEqual(handle_{i:03d}(5), {5 + i + 1})\n")
    files["tests/test_api.py"] = ("".join(lines) + "\n\nclass Api(unittest.TestCase):\n"
                                  "    def test_handlers(self):\n" + "".join(asserts))
    return files


def acceptance_files(specs: Sequence[Spec]) -> Dict[str, str]:
    """Hidden tests: the provider's new signature and each consumer's feature value."""
    files = {}
    for s in specs:
        i = s.module
        if s.kind == PROVIDER:
            body = (f"from api_{i:03d} import handle_{i:03d}\nfrom mod_{i:03d} import {s.name}\n"
                    f"\n\nclass Task(unittest.TestCase):\n"
                    f"    def test_unit_parameter(self):\n"
                    f"        self.assertEqual({s.name}(5, 3), {15 + i + 1})\n\n"
                    f"    def test_handler(self):\n"
                    f"        self.assertEqual(handle_{i:03d}(5), {5 + i + 1})\n")
        else:
            expected = (5 + i + 1) * 2 if s.fn == "a" else (5 - i - 1) * 2
            names = [s.dep_name(j) for j in range(s.deps)]
            body = ("".join(f"from {n} import {n}\n" for n in names) +
                    "\n\nclass Task(unittest.TestCase):\n    def test_feature(self):\n" +
                    "".join(f"        self.assertEqual({n}(5), {expected})\n" for n in names))
        files[f"task_{s.task}.py"] = "import unittest\n\n" + body
    return files


def write_tree(base: str, files: Mapping[str, str]) -> None:
    for path, content in files.items():
        target = os.path.join(base, *path.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(content)


# -------------------------------------------------------------------- agents
class _Restart(Exception):
    """The agent abandons its attempt and starts the task again."""


class Agent:
    """A scripted coding agent; ``run`` yields after every tool call."""

    def __init__(self, spec: Spec, ws, strategy: str, commit: Callable[[], str]) -> None:
        self.spec, self.ws, self.strategy, self.commit = spec, ws, strategy, commit
        self.status = ""
        self.wasted = self.repair = self.aborts = self.stale = 0
        self.notifications = self.irrelevant = 0
        self.written = False

    @property
    def calls(self) -> int:
        return self.ws.tool_calls

    def run(self) -> Steps:
        for _ in range(MAX_ATTEMPTS):
            start = self.ws.tool_calls
            try:
                self.status = yield from self._attempt()
                return
            except _Restart:
                self.aborts += 1
                self.wasted += self.ws.tool_calls - start
        self.status = "GAVE_UP"

    def _attempt(self) -> Steps:
        raise NotImplementedError

    def _apply(self, delta: Delta) -> Steps:
        """Repair the work affected by ``delta``; return whether it mattered."""
        raise NotImplementedError

    def _call(self, tool: Callable, *args: str) -> Steps:
        result = tool(*args)
        yield
        return result

    def _work(self, lo: int, hi: int) -> Steps:
        for k in range(lo, hi):
            yield from self._call(self.ws.write, step_path(self.spec.task, k),
                                  step_source(self.spec.task, k))
            yield from self._check()

    def _migrate(self, path: str) -> Steps:
        for old, new in migration(self.spec.name):
            yield from self._call(self.ws.edit, path, old, new)

    def _check(self) -> Steps:
        """React to the pending-notification footer of the last tool result."""
        pending = self.ws.pending()
        if not pending:
            return
        if self.strategy == NOTIFY:
            yield from self._restart(pending)
        else:
            yield from self._react()

    def _restart(self, pending: int) -> Steps:
        self.notifications += pending
        if self.spec.kind == FALSE:
            self.irrelevant += pending
        yield from self._call(self.ws.abort)
        raise _Restart

    def _react(self) -> Steps:
        start = self.ws.tool_calls
        deltas = yield from self._call(self.ws.notifications)
        report = yield from self._call(self.ws.refresh)
        for delta in [*deltas, *report.deltas]:
            self.notifications += 1
            if not (yield from self._apply(delta)):
                self.irrelevant += 1
        self.repair += self.ws.tool_calls - start

    def _publish(self) -> Steps:
        for _ in range(MAX_COMMITS):
            yield from self._check()
            status = yield from self._call(self.commit)
            if status == "STALE":
                self.stale += 1
                if self.strategy == NOTIFY:
                    yield from self._restart(self.ws.pending())
                self.repair += 1
                yield from self._react()
            elif status == "ABORTED":
                raise _Restart
            elif status != "RETRY_LATER":
                return status
        return "GAVE_UP"


class Provider(Agent):
    """Changes ``fn_k_a(x)`` to ``fn_k_a(x, unit)`` and migrates every caller found."""

    @property
    def needle(self) -> str:
        return f"{self.spec.name}("

    def _attempt(self) -> Steps:
        spec = self.spec
        self.callers: List[str] = []
        self.migrated: set = set()
        self.written = False
        yield from self._call(self.ws.begin, spec.task)
        yield from self._call(self.ws.read, spec.mod_path)
        found = yield from self._call(self.ws.search, self.needle)
        for path in found:
            if path != spec.mod_path:
                yield from self._call(self.ws.read, path)
                self.callers.append(path)
        yield from self._work(0, spec.cut)
        yield from self._call(self.ws.write, spec.mod_path, mod_source(spec.module, v1=True))
        self.written = True
        for path in list(self.callers):
            yield from self._migrate_caller(path)
        yield from self._check()
        yield from self._work(spec.cut, spec.work)
        return (yield from self._publish())

    def _migrate_caller(self, path: str) -> Steps:
        if path not in self.migrated:
            self.migrated.add(path)
            yield from self._migrate(path)

    def _apply(self, delta: Delta) -> Steps:
        if delta.kind != "search" or delta.target != self.needle:
            return False
        added = [line[1:] for line in delta.diff.splitlines() if line.startswith("+")]
        fresh = [p for p in added if p != self.spec.mod_path and p not in self.callers]
        for path in fresh:  # a new caller appeared: inspect it and migrate it
            yield from self._call(self.ws.read, path)
            self.callers.append(path)
            if self.written:
                yield from self._migrate_caller(path)
        return bool(fresh)


class Consumer(Agent):
    """Adds feature files that call one library function with the signature it observed."""

    def _attempt(self) -> Steps:
        spec = self.spec
        self.styles: Dict[str, bool] = {}  # dependent file -> uses the new signature
        yield from self._call(self.ws.begin, spec.task)
        source = yield from self._call(self.ws.read, spec.mod_path)
        self.new_signature = f"def {spec.name}(x, unit):" in source
        done = 0
        for j in range(spec.deps):
            unit = spec.dep_unit(j)
            yield from self._work(done, unit)
            done = unit
            path = spec.dep_path(j)
            yield from self._call(self.ws.write, path,
                                  feature_source(spec, self.new_signature, j))
            self.styles[path] = self.new_signature
            yield from self._check()
        yield from self._work(done, spec.work)
        return (yield from self._publish())

    def _apply(self, delta: Delta) -> Steps:
        spec = self.spec
        if delta.kind != "file" or delta.target != spec.mod_path:
            return False
        changed = re.search(rf"^\+def {spec.name}\((.*)\):$", delta.diff, re.MULTILINE)
        if changed is None:  # the function this agent calls is untouched
            return False
        self.new_signature = "unit" in changed.group(1)
        for path, style in list(self.styles.items()):  # only the files written so far
            if style != self.new_signature:
                if not self.new_signature:
                    raise AssertionError(f"{spec.task}: no migration back to the old signature")
                yield from self._migrate(path)
                self.styles[path] = True
        return True


def make_agent(spec: Spec, ws, strategy: str, commit: Callable[[], str]) -> Agent:
    return (Provider if spec.kind == PROVIDER else Consumer)(spec, ws, strategy, commit)


class _Worktree(PlainWorkspace):
    """The naive baseline's private worktree, with nested paths and anchored edits."""

    def write(self, path: str, content: str) -> None:
        os.makedirs(os.path.dirname(os.path.join(self.path, path)), exist_ok=True)
        super().write(path, content)

    def edit(self, path: str, old: str, new: str) -> None:
        with open(os.path.join(self.path, path), encoding="utf-8") as handle:
            content = handle.read()
        if content.count(old) != 1:
            raise ValueError(f"edit anchor must occur exactly once in {path}")
        super().write(path, content.replace(old, new, 1))

    @staticmethod
    def pending() -> int:
        return 0


# ---------------------------------------------------------------- schedulers
def lockstep(agents: Sequence[Agent], rng: random.Random) -> List[Agent]:
    """Each round, every running agent makes one tool call (seeded random order)."""
    running = [(agent, agent.run()) for agent in agents]
    finished: List[Agent] = []
    while running:
        rng.shuffle(running)
        still = []
        for agent, steps in running:
            try:
                next(steps)
            except StopIteration:
                finished.append(agent)
            else:
                still.append((agent, steps))
        running = still
    return finished


def one_by_one(agents: Sequence[Agent], rng: random.Random) -> List[Agent]:
    order = list(agents)
    rng.shuffle(order)
    for agent in order:
        for _ in agent.run():
            pass
    return order


# ---------------------------------------------------------------- strategies
@dataclass(frozen=True)
class Outcome:
    agents: Tuple[Agent, ...]
    repo: Repo
    validation_s: Tuple[float, ...]
    wall_s: float
    clean_merge: bool = True


def run_gateway(root: str, specs: Sequence[Spec], strategy: str, acceptance: str,
                rng: random.Random) -> Outcome:
    env = bootstrap(root, seed_files(specs), acceptance)
    try:
        timer = TimedValidator(env.validator)
        coordinator = Coordinator(env, strategy if strategy in (OCC, CTR) else REACTIVE)
        agents = []
        for spec in specs:
            session = Session(env, coordinator, spec.task)
            agents.append(make_agent(spec, session, strategy,
                                     lambda s=session: s.commit().status))
        schedule = one_by_one if strategy == SERIAL else lockstep
        _, wall = timed(lambda: schedule(agents, rng))
        return Outcome(tuple(agents), env.repo, tuple(timer.seconds), wall)
    finally:
        env.store.close()


def run_naive(root: str, specs: Sequence[Spec], acceptance: str,
              rng: random.Random) -> Outcome:
    repo_dir = os.path.join(root, "repo")
    git(["init", "-q", "-b", "main", repo_dir])
    write_tree(repo_dir, seed_files(specs))
    git(["add", "-A"], cwd=repo_dir)
    git(["commit", "-q", "-m", "S0: seed"], cwd=repo_dir)
    repo = Repo(os.path.join(repo_dir, ".git"))
    validator = Validator(acceptance, os.path.join(root, "validator"))
    timer = TimedValidator(validator)
    trace, agents = Trace(), []
    for spec in specs:
        ws = _Worktree(repo_dir, spec.task, trace)
        agents.append(make_agent(spec, ws, NAIVE, lambda w=ws, t=spec.task: (
            "PUBLISHED" if w.commit_and_test(validator, repo, t).passed else "REJECTED")))

    def schedule_and_merge() -> bool:
        clean = True
        for agent in lockstep(agents, rng):  # late integration, in finishing order
            merged = git(["merge", "-q", "--no-edit", agent.ws.branch], cwd=repo_dir,
                         check=False).returncode == 0
            if not merged:
                git(["merge", "--abort"], cwd=repo_dir, check=False)
            clean = clean and merged
        return clean

    clean, wall = timed(schedule_and_merge)
    return Outcome(tuple(agents), repo, tuple(timer.seconds), wall, clean)


def judge(root: str, acceptance: str, repo: Repo, tasks: Sequence[str]) -> int:
    """Number of tasks whose hidden acceptance tests pass on the final main."""
    oracle = Validator(acceptance, os.path.join(root, "oracle"))
    main = repo.resolve(MAIN_REF)
    if oracle.validate(repo, main, tasks).passed:
        return len(tasks)
    return sum(oracle.validate(repo, main, [task]).passed for task in tasks)


def run_one(cfg: Config, strategy: str) -> Dict[str, object]:
    specs = make_specs(cfg)
    rng = random.Random(f"sched-{cfg.agents}-{cfg.seed}")
    root = scratch(f"rtxn-wl-{strategy}-")
    try:
        acceptance = os.path.join(root, "acceptance")
        write_tree(acceptance, acceptance_files(specs))
        outcome = (run_naive(root, specs, acceptance, rng) if strategy == NAIVE else
                   run_gateway(root, specs, strategy, acceptance, rng))
        tasks = [s.task for s in specs]
        tasks_ok = judge(root, acceptance, outcome.repo, tasks)
        tree = outcome.repo.run(["rev-parse", "main^{tree}"]).stdout.strip()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    agents = outcome.agents
    calls = [a.calls for a in agents]
    return dict(
        asdict(cfg), strategy=strategy, tasks=len(tasks), tasks_ok=tasks_ok,
        integrated=int(tasks_ok == len(tasks)),
        true_deps=sum(s.kind == TRUE for s in specs),
        false_deps=sum(s.kind == FALSE for s in specs),
        tool_calls=sum(calls), wasted_calls=sum(a.wasted for a in agents),
        repair_calls=sum(a.repair for a in agents), aborts=sum(a.aborts for a in agents),
        stale_commits=sum(a.stale for a in agents),
        notifications=sum(a.notifications for a in agents),
        irrelevant=sum(a.irrelevant for a in agents),
        false_notifications=sum(a.notifications for a in agents if a.spec.kind == FALSE),
        validations=len(outcome.validation_s), validation_s=sum(outcome.validation_s),
        makespan=sum(calls) if strategy == SERIAL else max(calls),
        wall_s=outcome.wall_s,
        unfinished=sum(a.status != "PUBLISHED" for a in agents),
        clean_merge=int(outcome.clean_merge), tree=tree)


def _job(job: Tuple[Config, str]) -> Dict[str, object]:
    return run_one(*job)


# ------------------------------------------------------------------- reports
RAW_FIELDS = ("strategy", "agents", "p_true", "p_false", "timing", "deps", "seed", "tasks",
              "tasks_ok", "integrated", "true_deps", "false_deps", "tool_calls",
              "wasted_calls", "repair_calls", "aborts", "stale_commits", "notifications",
              "irrelevant",
              "false_notifications", "validations", "validation_s", "makespan", "wall_s",
              "unfinished", "clean_merge", "tree")
METRICS = {"success": lambda r: 100.0 * r["tasks_ok"] / r["tasks"],
           "calls": lambda r: r["tool_calls"], "wasted": lambda r: r["wasted_calls"],
           "repair": lambda r: r["repair_calls"], "makespan": lambda r: r["makespan"],
           "aborts": lambda r: r["aborts"], "stale": lambda r: r["stale_commits"],
           "notifications": lambda r: r["notifications"],
           "irrelevant": lambda r: r["irrelevant"], "validations": lambda r: r["validations"],
           "validation_s": lambda r: r["validation_s"], "wall_s": lambda r: r["wall_s"]}
BASE = Config(agents=8, p_true=0.5)
# name -> (varied field, values, fixed overrides)
SWEEPS = {"conflict": ("p_true", (0.0, 0.25, 0.5, 0.75, 1.0), {}),
          "agents": ("agents", (4, 8, 16, 32), {}),
          "false": ("p_false", (0.0, 0.25, 0.5, 0.75, 1.0), {"p_true": 0.0}),
          "timing": ("timing", (0.25, 0.5, 1.0, 2.0, 4.0), {}),
          "deps": ("deps", (1, 2, 4, 8, 16), {})}
# Dependent files x provider timing, for every strategy: where early notification pays off.
GRID = (("deps", (1, 2, 4, 8, 16)), ("timing", (0.25, 0.5, 1.0, 2.0, 4.0)))


def sweep_configs(name: str, seed: int) -> List[Config]:
    field, values, fixed = SWEEPS[name]
    return [replace(BASE, seed=seed, **fixed, **{field: v}) for v in values]


def grid_configs(seed: int) -> List[Config]:
    (f1, v1), (f2, v2) = GRID
    return [replace(BASE, seed=seed, **{f1: a, f2: b}) for a in v1 for b in v2]


def config_key(row: Mapping[str, object]) -> Tuple:
    return tuple(row[k] for k in ("agents", "p_true", "p_false", "timing", "deps", "seed"))


def check(rows: Sequence[Mapping[str, object]]) -> List[str]:
    """Expected outcomes; a violation is a bug in the prototype or the workload."""
    reference = {config_key(r): r["tree"] for r in rows if r["strategy"] == SERIAL}
    problems = []
    for r in rows:
        tag = f"{r['strategy']} {config_key(r)}"
        if r["unfinished"]:
            problems.append(f"{tag}: {r['unfinished']} agent(s) did not publish")
        if r["strategy"] == NAIVE:
            if r["tasks"] - r["tasks_ok"] != r["true_deps"] or not r["clean_merge"]:
                problems.append(f"{tag}: expected exactly the TRUE consumers to fail "
                                f"after a clean merge")
            continue
        if not r["integrated"]:
            problems.append(f"{tag}: final main fails acceptance tests")
        if reference.get(config_key(r), r["tree"]) != r["tree"]:
            problems.append(f"{tag}: final code differs from the serial result")
        if r["strategy"] == SERIAL and (r["aborts"] or r["notifications"]):
            problems.append(f"{tag}: serial execution saw a conflict")
        if r["strategy"] == OCC and r["notifications"]:
            problems.append(f"{tag}: OCC sent notifications")
        if r["strategy"] in (CTR, REACTIVE) and r["aborts"]:
            problems.append(f"{tag}: {r['strategy']} transactions restarted")
        if r["strategy"] in (CTR, REACTIVE) and r["irrelevant"] != r["false_notifications"]:
            problems.append(f"{tag}: repair policy misjudged notification relevance")
    return problems


def summarize(rows: Sequence[Mapping[str, object]], name: str,
              seeds: Sequence[int]) -> List[Dict[str, object]]:
    field, values, _ = SWEEPS[name]
    wanted = {config_key(asdict(c)) for s in seeds for c in sweep_configs(name, s)}
    out = []
    for value in values:
        line: Dict[str, object] = {"x": value}
        for strategy in STRATEGIES:
            group = [r for r in rows if r["strategy"] == strategy and r[field] == value
                     and config_key(r) in wanted]
            for metric, get in METRICS.items():
                line[f"{strategy}_{metric}"] = float(statistics.mean(get(r) for r in group))
        out.append(line)
    return out


def summarize_grid(rows: Sequence[Mapping[str, object]],
                   seeds: Sequence[int]) -> List[Dict[str, object]]:
    (f1, v1), (f2, v2) = GRID
    wanted = {config_key(asdict(c)) for s in seeds for c in grid_configs(s)}
    out = []
    for a in v1:
        for b in v2:
            line: Dict[str, object] = {"x": a, "y": b}
            for strategy in STRATEGIES:
                group = [r for r in rows if r["strategy"] == strategy and r[f1] == a
                         and r[f2] == b and config_key(r) in wanted]
                for metric, get in METRICS.items():
                    line[f"{strategy}_{metric}"] = float(statistics.mean(get(r) for r in group))
            out.append(line)
    return out


BREAKDOWN_DEPS = (1, 16)  # the default and the largest number of dependent files


def summarize_breakdown(rows: Sequence[Mapping[str, object]],
                        seeds: Sequence[int]) -> List[Dict[str, object]]:
    """Where each strategy's tool calls go at BASE, with 1 and with 16 dependent files."""
    out = []
    for deps in BREAKDOWN_DEPS:
        wanted = {config_key(asdict(replace(BASE, seed=s, deps=deps))) for s in seeds}
        for strategy in STRATEGIES:
            group = [r for r in rows if r["strategy"] == strategy and config_key(r) in wanted]
            mean = {m: float(statistics.mean(METRICS[m](r) for r in group))
                    for m in ("calls", "wasted", "repair", "makespan", "success")}
            out.append({"deps": deps, "strategy": strategy,
                        "task": mean["calls"] - mean["wasted"] - mean["repair"], **mean})
    return out


def load_raw(path: str = os.path.join(RESULTS, "workload_raw.csv")) -> List[Dict[str, object]]:
    """``workload_raw.csv`` with the int/float values that check() and the summaries expect."""
    with open(path, newline="", encoding="utf-8") as handle:
        return [{k: v if k in ("strategy", "tree") else (int(v) if v.lstrip("-").isdigit()
                                                         else float(v))
                 for k, v in row.items()} for row in csv.DictReader(handle)]


def write_summaries(rows: Sequence[Mapping[str, object]], seeds: Sequence[int]) -> None:
    for name in SWEEPS:
        summary = summarize(rows, name, seeds)
        write_csv(f"workload_{name}.csv", summary, list(summary[0]))
        print(f"wrote results/workload_{name}.csv")
    for name, summary in (("grid", summarize_grid(rows, seeds)),
                          ("breakdown", summarize_breakdown(rows, seeds))):
        write_csv(f"workload_{name}.csv", summary, list(summary[0]))
        print(f"wrote results/workload_{name}.csv")


def print_rows(rows: Sequence[Mapping[str, object]]) -> None:
    cols = ("strategy", "tasks_ok", "tasks", "tool_calls", "wasted_calls", "repair_calls",
            "aborts", "stale_commits", "notifications", "irrelevant", "validations",
            "makespan")
    print(" ".join(f"{c:>13}" for c in cols))
    for r in rows:
        print(" ".join(f"{r[c]:>13}" for c in cols))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Synthetic concurrent agent workload")
    parser.add_argument("--quick", action="store_true", help="one small configuration")
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    parser.add_argument("--seeds", type=int, default=len(SEEDS))
    parser.add_argument("--summarize", action="store_true",
                        help="only recompute the summaries from results/workload_raw.csv")
    args = parser.parse_args(argv)
    if args.quick:
        rows = [run_one(Config(4, 0.5), strategy) for strategy in STRATEGIES]
        print_rows(rows)
    elif args.summarize:
        rows = load_raw()
        write_summaries(rows, sorted({int(r["seed"]) for r in rows}))
    else:
        seeds = tuple(range(1, args.seeds + 1))
        configs = {c for name in SWEEPS for s in seeds for c in sweep_configs(name, s)}
        configs |= {c for s in seeds for c in grid_configs(s)}
        jobs = sorted(((c, s) for c in configs for s in STRATEGIES),
                      key=lambda j: (-j[0].agents, -j[0].timing, -j[0].deps, j[1]))
        rows = []
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            futures = [pool.submit(_job, job) for job in jobs]
            for done, future in enumerate(as_completed(futures), 1):
                rows.append(future.result())
                print(f"\r{done}/{len(jobs)} runs", end="", file=sys.stderr, flush=True)
        print(file=sys.stderr)
        rows.sort(key=lambda r: (config_key(r), STRATEGIES.index(r["strategy"])))
        write_csv("workload_raw.csv", rows, RAW_FIELDS)
        write_summaries(rows, seeds)
    problems = check(rows)
    for problem in problems:
        print("VIOLATION", problem)
    print(f"{len(rows)} runs, {len(problems)} violation(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
