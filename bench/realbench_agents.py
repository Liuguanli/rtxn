"""Scripted CooperBench agents under each coordination method (driven by ``bench.realbench``).

Every agent follows one plan derived from its feature's gold patch: begin, read each file the
feature touches, make one edit call per diff hunk, run its own tests, finish. The methods
differ only in what an agent sees while it works and what happens when it finishes. Calls
beyond the plan are charged to coordination, repair, or wasted work; turns spent waiting on
another agent are charged as idle.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import types
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF
from rtxn.validator import ValidationReport

from .realbench_data import Feature, Oracle, Task, Tree, admitted, claim_intent, marker, merge3

PLANNED, COORD, REPAIR, WASTED, IDLE = "planned", "coord", "repair", "wasted", "idle"
WORK, COMMIT, AFTER = "work", "commit", "after"
TEXT_EVENTS = frozenset({"notify", "stale", "abort", "reject", "merge", "blocked"})
TEST_EVENTS = frozenset({"test", "gate", "ci"})
REPAIRED = "repaired\n"
MAX_ATTEMPTS = 50
RESERVATION_ROUNDS = 5      # STORM releases a reservation after RESERVATION_TIMEOUT (30 s)
# STORM's multiagent_sync package in the checkout that ``eval/setup.sh baselines`` pins.
STORM_SYNC = os.path.join(
    os.environ.get("EVAL_ROOT", os.path.expanduser("~/Projects/metamirror-eval")),
    "baselines", "STORM", "software-agent-sdk", "openhands-agent-server", "openhands",
    "agent_server", "multiagent_sync")


@dataclass(frozen=True)
class Event:
    round: int
    agent: int
    kind: str
    phase: str
    progress: float     # share of the agent's planned calls done when it learned


@dataclass
class World:
    """State shared by the agents of one run."""

    task: Task
    members: Tuple[int, ...]
    oracle: Oracle
    paths: Tuple[str, ...]
    round: int = 0
    events: List[Event] = field(default_factory=list)
    main: Dict[str, Optional[str]] = field(default_factory=dict)  # isolated methods
    integrated: Set[int] = field(default_factory=set)
    claims: Dict[int, object] = field(default_factory=dict)       # admitted Claim Plane intents
    editing: Set[int] = field(default_factory=set)                # STORM: unfinished writers
    dirty_tests: int = 0


def world_paths(task: Task, members: Iterable[int]) -> Tuple[str, ...]:
    members = set(members)
    files = {p for n in members for p in task.features[n].files}
    markers = {marker(x, y) for x, y in task.semantic if x in members and y in members}
    return tuple(sorted(files | markers))


class Agent:
    """One scripted agent; ``run`` yields once per turn (a tool call or an idle wait)."""

    def __init__(self, world: World, n: int) -> None:
        self.world = world
        self.n = n
        self.feature: Feature = world.task.features[n]
        self.calls: Counter = Counter()
        self.attempt: Counter = Counter()
        self.done = 0
        self.phase = WORK
        self.finished = False
        self.finish_round = 0

    @property
    def plan(self) -> int:
        """begin + reads + one call per hunk + test + finish."""
        return 3 + len(self.feature.reads) + len(self.feature.steps)

    def run(self) -> Iterator[str]:
        raise NotImplementedError

    def spend(self, kind: str) -> str:
        self.calls[kind] += 1
        if kind != IDLE:
            self.attempt[kind] += 1
        if kind == PLANNED:
            self.done += 1
        return kind

    def detect(self, kind: str, phase: Optional[str] = None) -> None:
        phase = phase or self.phase
        progress = 1.0 if phase == AFTER else self.done / self.plan
        self.world.events.append(Event(self.world.round, self.n, kind, phase, progress))

    def waste_attempt(self) -> None:
        """An aborted attempt: every call it made was wasted."""
        for kind, count in self.attempt.items():
            self.calls[kind] -= count
            self.calls[WASTED] += count
        self.attempt.clear()
        self.done = 0
        self.phase = WORK

    def edit(self, view: Optional[str], path: str, k: int) -> str:
        """Hunk ``k`` applied to the file as the agent currently sees it. The agent looks at
        the file before editing, so adapting a not-yet-written hunk to others' changes is free."""
        before, after = self.feature.partial[path][k - 1], self.feature.partial[path][k]
        if after is None:
            raise ValueError(f"{self.feature.name} deletes {path}")
        if view is None:
            return after
        return merge3(before or "", after, view)[0]

    def failing(self, tree: Tree) -> List[Tuple[int, int]]:
        """Unrepaired pairs that break this agent's own tests on ``tree``."""
        semantic = self.world.task.semantic
        return [p for p in self.world.oracle.unrepaired(tree) if self.n in semantic[p]]

    def involved(self, tree: Tree) -> List[Tuple[int, int]]:
        """Unrepaired pairs that include this agent's feature (a gate or CI failure)."""
        pairs = self.world.oracle.unrepaired(tree)
        return [p for p in pairs if self.n in p] or pairs


# ---------------------------------------------------------------------------- rtxn
class OracleValidator:
    """The commit gate of rtxn, answered by the recorded Docker test outcomes."""

    def __init__(self, oracle: Oracle, paths: Iterable[str]) -> None:
        self.oracle = oracle
        self.paths = tuple(paths)
        self.runs = 0

    def validate(self, repo, commit: str, tasks) -> ValidationReport:
        self.runs += 1
        blobs = repo.tree_map(commit)
        tree = {p: repo.get_blob(blobs[p]) if p in blobs else None for p in self.paths}
        among = {int(t[1:]) for t in tasks}
        broken = self.oracle.broken(tree, among)
        summary = f"broken: {', '.join(f'f{n}' for n in sorted(broken))}" if broken else "ok"
        return ValidationReport(not broken, len(among), len(broken), summary)


class RtxnAgent(Agent):
    """An agent behind the rtxn gateway (REACTIVE, CTR, or OCC coordinator)."""

    def __init__(self, world: World, n: int, session: Session) -> None:
        super().__init__(world, n)
        self.session = session
        self.workspace = ""
        self.notified = False
        self.tested = False

    def call(self, kind: str) -> str:
        """A tool call; its result carries the in-band count of pending notifications."""
        s = self.session
        self.notified = s.txn is not None and s.pending() > 0
        return self.spend(kind)

    def text(self, path: str) -> Optional[str]:
        try:
            with open(os.path.join(self.workspace, path), encoding="utf-8", newline="") as h:
                return h.read()
        except FileNotFoundError:
            return None

    def view(self) -> Dict[str, Optional[str]]:
        return {p: self.text(p) for p in self.world.paths}

    def run(self) -> Iterator[str]:
        s = self.session
        for _ in range(MAX_ATTEMPTS):
            s.begin(self.feature.name)
            self.workspace = s.workspace
            self.tested = False
            yield self.call(PLANNED)
            for path in self.feature.reads:
                yield from self.sync()
                s.read(path)
                yield self.call(PLANNED)
            for path, k in self.feature.steps:
                yield from self.sync()
                s.write(path, self.edit(self.text(path), path, k))
                yield self.call(PLANNED)
            self.phase = COMMIT
            yield from self.test(PLANNED)
            status = yield from self.commit()
            if status == "PUBLISHED":
                return
            self.waste_attempt()
        raise RuntimeError(f"{self.feature.name}: no commit after {MAX_ATTEMPTS} attempts")

    def sync(self) -> Iterator[str]:
        if self.notified:
            self.detect("notify")
            yield from self.refresh()

    def refresh(self) -> Iterator[str]:
        """refresh(); then resolve each conflicted file, one edit call per conflict."""
        s, repo = self.session, self.session.env.repo
        before = {p: (b, n) for p, b, n in s.env.store.conn.execute(
            "SELECT path, base_blob, new_blob FROM write_set WHERE txn=?", (s.txn,))}
        report = s.refresh()
        self.tested = False
        yield self.call(COORD)
        main = repo.resolve(MAIN_REF)
        for path in report.conflicts:
            base, new = before[path]
            text, count = merge3(repo.get_blob(base), repo.get_blob(new),
                                 repo.get_blob(repo.blob_at(main, path)))
            for _ in range(max(count, 1)):
                s.write(path, text)
                yield self.call(REPAIR)

    def test(self, kind: str) -> Iterator[str]:
        while True:
            yield from self.sync()
            failing = self.failing(self.view())
            yield self.call(kind)
            kind = REPAIR
            if not failing:
                self.tested = True
                return
            self.detect("test")
            for pair in failing:
                yield from self.sync()
                self.session.write(marker(*pair), REPAIRED)
                yield self.call(REPAIR)

    def candidate(self) -> Dict[str, Optional[str]]:
        """main with this transaction's tentative writes: what the commit gate tests."""
        s, repo = self.session, self.session.env.repo
        blobs = repo.tree_map(repo.resolve(MAIN_REF))
        tree = {p: repo.get_blob(blobs[p]) if p in blobs else None for p in self.world.paths}
        for path, new in s.env.store.conn.execute(
                "SELECT path, new_blob FROM write_set WHERE txn=?", (s.txn,)):
            tree[path] = repo.get_blob(new)
        return tree

    def commit(self) -> Iterator[str]:
        kind = PLANNED
        while True:
            yield from self.sync()
            if not self.tested:
                yield from self.test(REPAIR)
                continue
            gate = self.candidate()
            outcome = self.session.commit()
            if outcome.status == "PUBLISHED":
                self.finished = True
                yield self.spend(kind)
                return outcome.status
            yield self.call(kind)
            kind = REPAIR
            if outcome.status == "ABORTED":
                self.detect("abort")
                return outcome.status
            if outcome.status == "STALE":
                self.detect("stale")
                yield from self.refresh()
            elif outcome.status == "REJECTED":
                self.detect("gate")
                for pair in self.involved(gate):
                    yield from self.sync()
                    self.session.write(marker(*pair), REPAIRED)
                    yield self.call(REPAIR)
                self.tested = False
            elif outcome.status != "RETRY_LATER":
                raise RuntimeError(f"{self.feature.name}: {outcome.render()}")


# ------------------------------------------------------- Git, merge queue, Claim Plane
def merge_trees(base: Tree, ours: Tree, theirs: Tree) -> Tuple[Dict[str, Optional[str]], int]:
    """Three-way merge of two trees (conflicts resolved by union) and the conflict count."""
    out, total = dict(theirs), 0
    for path in set(ours) | set(base):
        mine, old = ours.get(path), base.get(path)
        if mine == old or mine is None:
            continue
        current = theirs.get(path)
        text, count = merge3(old or "", mine, current if current is not None else old or "")
        out[path] = text
        total += count
    return out, total


class IsolatedAgent(Agent):
    """A private clone integrated at finish: plain Git (no CI), a merge queue that runs CI on
    every candidate, or Claim Plane admission in front of that merge queue."""

    def __init__(self, world: World, n: int, ci: bool, claim: bool) -> None:
        super().__init__(world, n)
        self.ci = ci
        self.claim = claim

    def run(self) -> Iterator[str]:
        w = self.world
        if self.claim:
            intent = claim_intent(self.feature, f"a{self.n}")
            yield self.spend(COORD)
            if not admitted(intent, w.claims.values()):
                self.detect("blocked")
                while not admitted(intent, w.claims.values()):
                    yield self.spend(IDLE)
            w.claims[self.n] = intent
        start = dict(w.main)
        view = dict(start)
        yield self.spend(PLANNED)
        for _ in self.feature.reads:
            yield self.spend(PLANNED)
        for path, k in self.feature.steps:
            view[path] = self.edit(view.get(path), path, k)
            yield self.spend(PLANNED)
        self.phase = COMMIT
        yield from self.test(view, PLANNED)
        kind = PLANNED
        while True:
            # The main this attempt merged is the next attempt's merge base, even if other
            # agents integrate before this agent's next turn.
            main = dict(w.main)
            merged, conflicts = merge_trees(start, view, main)
            if conflicts:
                self.detect("merge", AFTER)
                yield self.spend(kind)
                kind = REPAIR
                start, view = main, merged
                yield from self.reopen(conflicts)
                yield from self.test(view, REPAIR, AFTER)
                continue
            failing = self.involved(merged) if self.ci else []
            if failing:
                self.detect("ci", AFTER)
                yield self.spend(kind)
                kind = REPAIR
                start, view = main, dict(merged)
                yield from self.reopen(0)
                for pair in failing:
                    view[marker(*pair)] = REPAIRED
                    yield self.spend(REPAIR)
                yield from self.test(view, REPAIR, AFTER)
                continue
            w.main = merged
            w.integrated.add(self.n)
            w.claims.pop(self.n, None)
            self.finished = True
            yield self.spend(kind)
            return

    def reopen(self, conflicts: int) -> Iterator[str]:
        """A finished agent picks its task up again: begin, re-read, resolve each conflict."""
        for _ in range(1 + len(self.feature.reads) + conflicts):
            yield self.spend(REPAIR)

    def test(self, view: Dict[str, Optional[str]], kind: str,
             phase: Optional[str] = None) -> Iterator[str]:
        while True:
            failing = self.failing(view)
            yield self.spend(kind)
            kind = REPAIR
            if not failing:
                return
            self.detect("test", phase)
            for pair in failing:
                view[marker(*pair)] = REPAIRED
                yield self.spend(REPAIR)


# ---------------------------------------------------------------------------- STORM
def storm_manager():
    """STORM's real Manager class (multiagent_sync), quiet.

    Only the package's three standard-library modules are loaded, as package ``stormsync``,
    without the rest of the OpenHands SDK. Raises ImportError if they are missing or Python
    is older than 3.10, which their annotations need."""
    if sys.version_info < (3, 10):
        raise ImportError("STORM's multiagent_sync needs Python 3.10 or later")
    if not os.path.isfile(os.path.join(STORM_SYNC, "manager.py")):
        raise ImportError(f"no STORM checkout at {STORM_SYNC}: run bash eval/setup.sh baselines")
    if "stormsync" not in sys.modules:
        package = types.ModuleType("stormsync")
        package.__path__ = [STORM_SYNC]
        sys.modules["stormsync"] = package
    from stormsync import manager
    logging.getLogger(manager.__name__).setLevel(logging.WARNING)
    manager.RESERVATION_TIMEOUT = 0.001     # the replay waits RESERVATION_ROUNDS turns instead
    return manager.Manager


class StormAgent(Agent):
    """An agent on STORM's shared workspace, using its editor's cache discipline: an edit
    applies to the content the agent last saw and is rejected if that file, or any other file
    the agent has seen, changed since; the rejection returns fresh content to retry on."""

    def __init__(self, world: World, n: int, manager, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(world, n)
        self.manager = manager
        self.loop = loop
        self.name = f"a{n}"
        self.versions: Dict[str, int] = {}
        self.content: Dict[str, str] = {}

    def disk(self) -> Dict[str, Optional[str]]:
        out: Dict[str, Optional[str]] = {}
        for path in self.world.paths:
            full = os.path.join(str(self.manager.workspace), path)
            if os.path.exists(full):
                with open(full, encoding="utf-8", newline="") as handle:
                    out[path] = handle.read()
            else:
                out[path] = None
        return out

    def run(self) -> Iterator[str]:
        yield self.spend(PLANNED)
        for path in self.feature.reads:
            read = self.loop.run_until_complete(self.manager.read_file(self.name, path))
            self.versions[path], self.content[path] = read.version, read.content
            yield self.spend(PLANNED)
        for path, k in self.feature.steps:
            yield from self.write(path, lambda view, p=path, i=k: self.edit(view, p, i), PLANNED)
            self.world.editing.add(self.n)
        self.phase = COMMIT
        kind = PLANNED
        while True:
            if self.world.editing - {self.n}:
                self.world.dirty_tests += 1
            failing = self.failing(self.disk())
            yield self.spend(kind)
            kind = REPAIR
            if not failing:
                break
            self.detect("test")
            for pair in failing:
                yield from self.write(marker(*pair), lambda view: REPAIRED, REPAIR)
        self.world.editing.discard(self.n)
        self.finished = True
        yield self.spend(PLANNED)

    def write(self, path: str, make: Callable[[Optional[str]], str], kind: str) -> Iterator[str]:
        waited = 0
        while True:
            holder = self.manager._guard(path).reservation_holder
            if holder and holder != self.name and waited < RESERVATION_ROUNDS:
                waited += 1
                yield self.spend(IDLE)
                continue
            if path not in self.content and path in self.manager.files:
                read = self.loop.run_until_complete(self.manager.read_file(self.name, path))
                self.versions[path], self.content[path] = read.version, read.content
            current = self.content.get(path)
            version = self.versions.get(path, 0)
            new = make(current)
            response = self.loop.run_until_complete(self.manager.write_file(
                self.name, path, new, expected_version=version,
                snapshot=dict(self.versions), base_content=current))
            if response.success:
                self.versions[path] = response.new_version or version + 1
                self.content[path] = new
                yield self.spend(kind)
                return
            self.detect("reject")
            for stale in response.stale_files or ():
                self.versions.pop(stale.path, None)
                self.content.pop(stale.path, None)
            if response.current_content is not None:
                self.content[path] = response.current_content
                if response.current_version is not None:
                    self.versions[path] = response.current_version
            yield self.spend(WASTED)
