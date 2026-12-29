"""Robustness of the coordination methods in the CooperBench replay: ablation, faults,
ordering, and scale.

Every run reuses ``bench.realbench``: the same jobs, scripted agents, round schedule, and
recorded test outcomes. Each phase changes one thing:

normal    rtxn (REACTIVE), STORM, the merge queue, Claim Plane, and plain Git, as in the
          replay, plus the order check below.
ablation  rtxn without its commit gate (every validation passes; jobs with a semantic pair
          only) or without dependency tracking (nothing is ever stale, so nothing is
          notified or refreshed).
crash     rtxn's trusted process crashes inside the first two publications (after the
          intent, then after the ref update) and restarts with recovery; or the same
          without the intent record, so the ref moves first and the metadata follows.
          STORM's Manager restarts after each of the first two agents finishes, with the
          agents' caches cleared or kept.
death     one seeded agent dies after half of its edits and never returns.
large     groups of 10 and 12 features, every method, three seeds.

The order check builds each run's direct serialization graph at file granularity (Adya):
a version chain per file from the installed writes and, per agent, the version of each
of its files that its final writes were based on. ``none`` means the history is conflict
serializable; ``G0`` (a write cycle), ``G1`` (an intermediate version was read, or a
write/read cycle), and ``G2`` (a cycle through an anti-dependency) are anomalies.

Usage (repository root; Python 3.10 or later, like ``bench.realbench``)::

    python -B -m bench.robust --quick                # two jobs, printed
    python -B -m bench.robust [--only PHASE ...] [--workers N]
                                                     # -> results/robust_<phase>_raw.csv
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import math
import os
import pathlib
import random
import shutil
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import ExitStack
from typing import Dict, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from rtxn.coordinator import CommitOutcome, Coordinator, SimulatedCrash
from rtxn.deps import DependencyTracker
from rtxn.env import Labels, bootstrap
from rtxn.gateway import Session
from rtxn.gitstore import MAIN_REF
from rtxn.validator import ValidationReport

from .common import RESULTS, write_csv
from .realbench import (FIELDS, GROUP_SIZES, GROUPS_PER_TASK, METHODS, ROUND_LIMIT,
                        RTXN_MODES, SEEDS, Job, classify, disk_tree, group_jobs, job_key,
                        load_journal, pair_jobs)
from .realbench_agents import (COORD, IDLE, PLANNED, REPAIR, WASTED, Agent, IsolatedAgent,
                               OracleValidator, RtxnAgent, StormAgent, World, storm_manager,
                               world_paths)
from .realbench_data import REPAIR_DIR, Oracle, Task, Tree, claim_plane, merge3, task

PHASES = ("normal", "ablation", "crash", "death", "large")
NORMAL = ("reactive", "storm", "mq", "claim", "naive")
FAULTS = ("none", "nogate", "notrack", "crash", "crash-nointent", "restart", "restart-cache",
          "death")
LARGE_SIZES = (10, 12)
# Claim Plane's 900 s lease in rounds: a round is about one tool call per agent, and the
# pilot's LLM agents made 0.309 calls/s (bench.scale.llm_pace on results/pilot_runs.csv).
LEASE_ROUNDS = 278
CRASH_POINTS = {"crash": ("after_intent", "after_ref"),
                "crash-nointent": ("after_ref", "after_ref")}
RESTARTS = ("restart", "restart-cache")
ORDER_FAULTS = frozenset({"none", "nogate", "notrack", "crash"})
EXTRA = ("fault", "stuck", "order", "crashes", "owed", "signaled", "late", "delay",
         "stale_writes", "phantom", "victim", "death_round", "residue")
ROBUST_FIELDS = FIELDS[:-1] + EXTRA + FIELDS[-1:]
Item = Tuple[str, Job]   # phase, job


# --------------------------------------------------------------------- order check
Chains = Dict[str, List[Tuple[int, bool]]]  # file -> versions 1.. in order: (writer, final)
Read = Tuple[int, str, int]                 # reader, file, version (0 initial, -1 unknown)


def _cyclic(edges: Set[Tuple[int, int]]) -> bool:
    nodes = {x for edge in edges for x in edge}
    indegree = dict.fromkeys(nodes, 0)
    out: Dict[int, List[int]] = defaultdict(list)
    for a, b in edges:
        out[a].append(b)
        indegree[b] += 1
    ready = [x for x in nodes if indegree[x] == 0]
    seen = 0
    while ready:
        x = ready.pop()
        seen += 1
        for y in out[x]:
            indegree[y] -= 1
            if indegree[y] == 0:
                ready.append(y)
    return seen < len(nodes)


def anomaly(chains: Chains, reads: Sequence[Read]) -> str:
    """The strongest anomaly of a history: G0 > G1 > G2 > none, or ``unmapped``.

    A version is final if its writer did not overwrite it later. Edges: ww between
    consecutive final versions of a file, wr from the writer of the version an agent read,
    rw from a reader to the writer of the next final version after the one it read."""
    if any(index < 0 for _, _, index in reads):
        return "unmapped"
    ww: Set[Tuple[int, int]] = set()
    wr: Set[Tuple[int, int]] = set()
    rw: Set[Tuple[int, int]] = set()
    intermediate = False
    for chain in chains.values():
        finals = [writer for writer, final in chain if final]
        ww.update((a, b) for a, b in zip(finals, finals[1:]) if a != b)
    for reader, path, index in reads:
        chain = chains.get(path, [])
        if index > 0:
            writer, final = chain[index - 1]
            if writer != reader:
                wr.add((writer, reader))
                intermediate = intermediate or not final
        later = next((writer for writer, final in chain[index:] if final), reader)
        if later != reader:
            rw.add((reader, later))
    if _cyclic(ww):
        return "G0"
    if intermediate or _cyclic(ww | wr):
        return "G1"
    if _cyclic(ww | wr | rw):
        return "G2"
    return "none"


def locate(versions: Sequence[object], value: object, initial: object) -> int:
    """1-based index of the latest version equal to ``value``, 0 for the initial version,
    -1 if neither."""
    for index in range(len(versions), 0, -1):
        if versions[index - 1] == value:
            return index
    return 0 if value == initial else -1


def code_files(world: World) -> frozenset:
    """The files whose versions the order check follows (not the repair markers)."""
    return frozenset(p for p in world.paths if not p.startswith(REPAIR_DIR + "/"))


# ------------------------------------------------------------------------ schedule
class Hook:
    """Watches a run between agent turns and may perturb it."""

    def start(self, runs: Dict[int, Iterator[str]]) -> None:
        self.runs = runs

    def tick(self, round: int) -> None:
        pass

    def after(self, agent: Agent) -> None:
        pass


def schedule(world: World, agents: Sequence[Agent], key: str, hooks: Sequence[Hook],
             serial: bool) -> Tuple[int, str]:
    """``realbench.schedule`` (the same draws) with hooks. Returns the makespan and, for a
    run that cannot finish, why (``stuck``)."""
    speed = {a.n: 0.5 + 0.5 * random.Random(f"{key}:{a.n}").random() for a in agents}
    turns = {a.n: random.Random(f"{key}:{a.n}:turns") for a in agents}
    shuffle = random.Random(f"{key}:order")
    queue = list(agents)
    random.Random(f"{key}:serial").shuffle(queue)
    runs = {a.n: a.run() for a in agents}
    for hook in hooks:
        hook.start(runs)
    try:
        while not all(a.finished for a in agents):
            world.round += 1
            if world.round > ROUND_LIMIT:
                return ROUND_LIMIT, f"over {ROUND_LIMIT} rounds"
            for hook in hooks:
                hook.tick(world.round)
            draw = {a.n: turns[a.n].random() for a in agents}
            order = list(agents)
            shuffle.shuffle(order)
            if serial:
                order = [next(a for a in queue if not a.finished)]
            for agent in order:
                if not agent.finished and draw[agent.n] < speed[agent.n]:
                    next(runs[agent.n])
                    if agent.finished:
                        agent.finish_round = world.round
                    for hook in hooks:
                        hook.after(agent)
    except RuntimeError as exc:
        if type(exc) is not RuntimeError:   # GitError, SimulatedCrash, ...: a harness bug
            raise
        return world.round, str(exc)[:120]
    return world.round, ""


# ---------------------------------------------------------------------------- rtxn
class PassValidator(OracleValidator):
    """Ablation: no commit gate; every candidate passes."""

    def validate(self, repo, commit: str, tasks) -> ValidationReport:
        self.runs += 1
        return ValidationReport(True, len(tasks), 0, "gate off")


class BlindTracker(DependencyTracker):
    """Ablation: no dependency tracking; nothing is ever stale or affected."""

    def stale(self, conn, txn, commit):
        return []

    def affected(self, conn, old, new):
        return []


class FaultCoordinator(Coordinator):
    """Crashes inside the publications its rig picks (``RtxnRig.crash_now``)."""

    def __init__(self, env, mode: str, rig: "RtxnRig") -> None:
        super().__init__(env, mode)
        self.rig = rig
        self.inflight: Optional[Tuple[str, str, str]] = None

    def _publish(self, txn, main, candidate, tests, step):
        self.inflight = (txn, main, candidate)
        return super()._publish(txn, main, candidate, tests, step)

    def _maybe_crash(self, point: str) -> None:
        if self.rig.crash_now(self.inflight, point):
            raise SimulatedCrash(point)


class NoIntentCoordinator(FaultCoordinator):
    """Ablation: no intent record. The ref moves first and the metadata follows. The guard
    hook admits only ref updates that match an intent, so this variant bypasses it."""

    def _publish(self, txn, main, candidate, tests, step):
        self.inflight = (txn, main, candidate)
        env = self.env
        moved = env.repo.run(["-c", "core.hooksPath=/dev/null", "update-ref", MAIN_REF,
                              candidate, main], check=False)
        if moved.returncode != 0:
            if env.repo.resolve(MAIN_REF) != main:
                return None
            return CommitOutcome("REJECTED", detail=f"ref update refused: {moved.stderr}")
        self._maybe_crash("after_ref")
        with env.store.tx() as c:
            pub = c.execute(
                "INSERT INTO publication(txn, ref, old_oid, new_oid, state) "
                "VALUES (?,?,?,?, 'VALIDATED') RETURNING id",
                (txn, MAIN_REF, main, candidate)).fetchall()[0][0]
        notified = self.finalize(pub)
        return CommitOutcome("PUBLISHED", candidate,
                             f"{env.labels.name(candidate)} ({tests})", notified)


class CrashSession(Session):
    """A session whose commit survives a crash of the trusted process: the rig restarts
    the process, and the commit returns what recovery made of the publication."""

    rig: "RtxnRig"

    def commit(self) -> CommitOutcome:
        self.rig.current = self
        try:
            return super().commit()
        except SimulatedCrash:
            self.rig.current = None
            return self.rig.crashed(self)
        finally:
            self.rig.current = None


class RtxnRig(Hook):
    """rtxn's gateway and coordinator, with fault ``none``, ``nogate``, ``notrack``,
    ``crash``, ``crash-nointent``, or ``death`` (the agent dies; see ``Death``)."""

    def __init__(self, world: World, method: str, fault: str, base: Tree, tmp: str,
                 stack: ExitStack) -> None:
        self.world, self.fault, self.stack = world, fault, stack
        self.mode = RTXN_MODES[method]
        root, acceptance = os.path.join(tmp, "env"), os.path.join(tmp, "acceptance")
        os.makedirs(root)
        os.makedirs(acceptance)
        env = bootstrap(root, {p: text for p, text in base.items() if text is not None},
                        acceptance)
        stack.callback(env.store.close)
        gate = PassValidator if fault == "nogate" else OracleValidator
        env = dataclasses.replace(env, validator=gate(world.oracle, world.paths))
        if fault == "notrack":
            env = dataclasses.replace(env, tracker=BlindTracker(env.repo))
        self.env = env
        self.s0 = env.repo.resolve(MAIN_REF)
        self.coordinator = self.make_coordinator(env)
        self.sessions: List[Session] = []
        for n in world.members:
            session = (CrashSession if fault in CRASH_POINTS else Session)(
                env, self.coordinator, f"a{n}")
            session.rig = self
            self.sessions.append(session)
        self.agents: List[Agent] = [RtxnAgent(world, n, s)
                                    for n, s in zip(world.members, self.sessions)]
        self.current: Optional[Session] = None
        self.crashes: List[Tuple[Session, Tuple[str, str, str], str, int]] = []
        self.owed = self.signaled = self.late = 0
        self.delays: List[int] = []
        self.outstanding: Dict[Tuple[str, str, str], Tuple[int, int]] = {}

    def make_coordinator(self, env) -> Coordinator:
        if self.fault == "crash":
            return FaultCoordinator(env, self.mode, self)
        if self.fault == "crash-nointent":
            return NoIntentCoordinator(env, self.mode, self)
        return Coordinator(env, self.mode)

    def final(self) -> Tree:
        repo = self.env.repo
        blobs = repo.tree_map(repo.resolve(MAIN_REF))
        return {p: repo.get_blob(blobs[p]) if p in blobs else None for p in self.world.paths}

    # ------------------------------------------------------------------- crashes
    def crash_now(self, inflight: Optional[Tuple[str, str, str]], point: str) -> bool:
        """Crash the first two publications that change main, by two different agents."""
        if self.current is None or inflight is None or len(self.crashes) >= 2:
            return False
        if point != CRASH_POINTS[self.fault][len(self.crashes)]:
            return False
        if any(session is self.current for session, _, _, _ in self.crashes):
            return False
        if not self.env.repo.changed(inflight[1], inflight[2]):
            return False
        self.crashes.append((self.current, inflight, point, self.world.round))
        return True

    @staticmethod
    def _signaled(conn, key: Tuple[str, str, str], since: int) -> bool:
        return conn.execute("SELECT 1 FROM notification WHERE txn=? AND kind=? AND target=? "
                            "AND id>?", key + (since,)).fetchone() is not None

    def crashed(self, session: Session) -> CommitOutcome:
        """Restart the trusted process, run recovery, and account for the notifications
        the crashed publication owed to the other running transactions."""
        _, (txn, main, candidate), point, crash_round = self.crashes[-1]
        env, conn = self.env, self.env.store.conn
        since = conn.execute("SELECT COALESCE(MAX(id), 0) FROM notification").fetchone()[0]
        changed = env.repo.changed(main, candidate)
        owed: Set[Tuple[str, str, str]] = set()
        for other in env.tracker.affected(conn, main, candidate):
            if other == txn:
                continue
            for dep in env.tracker.stale(conn, other, candidate):
                if dep.target in changed and conn.execute(
                        "SELECT 1 FROM notification WHERE txn=? AND kind=? AND target=? "
                        "AND new_value=?", (other, dep.kind, dep.target, dep.new_value)
                ).fetchone() is None:
                    owed.add((other, dep.kind, dep.target))
        self.restart()
        self.coordinator.recover()
        conn = self.env.store.conn
        signaled = {key for key in owed if self._signaled(conn, key, since)}
        self.owed += len(owed)
        self.signaled += len(signaled)
        for key in owed - signaled:
            self.outstanding[key] = (crash_round, since)
        state, oid = conn.execute("SELECT state, commit_oid FROM txn WHERE id=?",
                                  (txn,)).fetchone()
        if state == "COMMITTED":
            session.txn = None
            return CommitOutcome("PUBLISHED", oid, "published by recovery")
        return CommitOutcome("RETRY_LATER", detail=f"crash {point}: publication not recorded")

    def restart(self) -> None:
        """A fresh trusted process: new store connection, tracker, labels, coordinator."""
        labels = Labels()
        env = dataclasses.replace(self.env.restart(),
                                  tracker=type(self.env.tracker)(self.env.repo), labels=labels)
        labels.sync(env.repo)
        self.stack.callback(env.store.close)
        self.env = env
        self.coordinator = self.make_coordinator(env)
        for session in self.sessions:
            session.env, session.coordinator = env, self.coordinator

    def after(self, agent: Agent) -> None:
        if not self.outstanding:
            return
        conn = self.env.store.conn
        for key, (crash_round, since) in list(self.outstanding.items()):
            if self._signaled(conn, key, since):
                del self.outstanding[key]
                self.late += 1
                self.delays.append(self.world.round - crash_round)

    def report(self) -> Dict[str, object]:
        if self.fault not in CRASH_POINTS:
            return {}
        return {"crashes": len(self.crashes), "owed": self.owed, "signaled": self.signaled,
                "late": self.late,
                "delay": sum(self.delays) / len(self.delays) if self.delays else math.nan}

    # --------------------------------------------------------------------- order
    def order(self) -> str:
        """Versions from main's first-parent history; reads from each committed
        transaction's read set (and the base of files it wrote without reading)."""
        repo, conn, files = self.env.repo, self.env.store.conn, code_files(self.world)
        writers: Dict[str, List[int]] = defaultdict(list)
        blobs: Dict[str, List[str]] = defaultdict(list)
        reads: List[Read] = []
        log = repo.run(["log", "--first-parent", "--reverse", "--format=%H %s",
                        MAIN_REF]).stdout.splitlines()
        parent = self.s0
        for line in log:
            oid, subject = line.split(" ", 1)
            if oid == self.s0:
                continue
            txn = subject.split(":", 1)[0]
            n = int(conn.execute("SELECT agent FROM txn WHERE id=?", (txn,)).fetchone()[0][1:])
            mine = files & set(self.world.task.features[n].files)
            for path, blob in DependencyTracker._records(conn, txn):
                if path in mine:
                    reads.append((n, path, locate(blobs[path], blob,
                                                  repo.blob_at(self.s0, path))))
            for path, (_, new) in repo.changed(parent, oid).items():
                if path in files:
                    writers[path].append(n)
                    blobs[path].append(new)
            parent = oid
        return anomaly({p: [(w, True) for w in ws] for p, ws in writers.items()}, reads)


# --------------------------------------------------------------------------- STORM
class Entry(NamedTuple):
    kind: str                 # read | write | reject
    epoch: int                # Manager restarts before this call
    agent: str
    path: str
    version: Optional[int]    # version read or written; current version on a rejection
    named: Tuple[str, ...]    # files a rejection reports as changed


class StormLog:
    """STORM's Manager behind a recording proxy; ``restart`` replaces it by a fresh one,
    as a restarted agent server would build it (every file v1)."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.epoch = 0
        self.entries: List[Entry] = []
        self.stale_writes = 0   # accepted writes that dropped changes made since their base

    def __getattr__(self, name: str):
        if name == "_inner" or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    def _text(self, path: str) -> Optional[str]:
        full = pathlib.Path(self._inner.workspace) / path
        return full.read_text() if full.exists() else None   # as STORM reads files

    async def read_file(self, agent_id: str, path: str):
        response = await self._inner.read_file(agent_id, path)
        self.entries.append(Entry("read", self.epoch, agent_id, path, response.version, ()))
        return response

    async def write_file(self, agent_id: str, path: str, content: str, expected_version: int,
                         snapshot=None, base_content: Optional[str] = None):
        before = self._text(path)
        response = await self._inner.write_file(
            agent_id, path, content, expected_version=expected_version, snapshot=snapshot,
            base_content=base_content)
        if response.success:
            base = base_content or ""
            if (before is not None and before != base and content != before
                    and merge3(base, content, before)[0] != content):
                self.stale_writes += 1
            self.entries.append(Entry("write", self.epoch, agent_id, path,
                                      response.new_version, ()))
        else:
            named = tuple(s.path for s in response.stale_files or ())
            if response.current_version is not None and response.current_version != expected_version:
                named += (path,)
            self.entries.append(Entry("reject", self.epoch, agent_id, path,
                                      response.current_version, named))
        return response

    def restart(self) -> None:
        self._inner = type(self._inner)(str(self._inner.workspace))
        self.epoch += 1


class StormRig(Hook):
    """STORM's Manager and editor agents, with fault ``none``, ``restart`` (the Manager
    restarts after each of the first two agents finishes; agents clear their caches, as
    a reconnecting client would), ``restart-cache`` (agents keep their caches), or
    ``death``."""

    def __init__(self, world: World, fault: str, base: Tree, tmp: str,
                 stack: ExitStack) -> None:
        self.world, self.fault, self.base = world, fault, base
        self.workspace = os.path.join(tmp, "workspace")
        for path, text in base.items():
            if text is None:
                continue
            full = os.path.join(self.workspace, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
        self.log = StormLog(storm_manager()(self.workspace))
        loop = asyncio.new_event_loop()
        stack.callback(loop.close)
        self.agents: List[StormAgent] = [StormAgent(world, n, self.log, loop)
                                         for n in world.members]
        self.finished: Set[int] = set()
        self.owed_at: List[Tuple[int, str, str]] = []   # epoch, agent, file it holds stale
        self.fresh_at: List[Tuple[int, str, str]] = []  # epoch, agent, file it holds current

    def final(self) -> Tree:
        return disk_tree(self.workspace, self.world.paths)

    def after(self, agent: Agent) -> None:
        if self.fault not in RESTARTS or not agent.finished or agent.n in self.finished:
            return
        self.finished.add(agent.n)
        live = [a for a in self.agents if not a.finished]
        if len(self.finished) > 2 or not live:
            return
        files = self.log._inner.files
        for a in live:   # what STORM would and would not reject each live agent's next write for
            for path, version in a.versions.items():
                state = files.get(path)
                if state is not None:
                    marks = self.owed_at if state.version != version else self.fresh_at
                    marks.append((self.log.epoch + 1, a.name, path))
        self.log.restart()
        if self.fault == "restart":
            for a in live:
                a.versions.clear()
                a.content.clear()

    def _told(self, marks: Sequence[Tuple[int, str, str]]) -> Tuple[int, int]:
        """Of the marked (agent, file) pairs whose agent wrote again after the restart, how
        many had that write rejected for the file."""
        due = told = 0
        for epoch, name, path in marks:
            first = next((e for e in self.log.entries if e.agent == name
                          and e.epoch >= epoch and e.kind != "read"), None)
            if first is None:
                continue
            due += 1
            told += first.kind == "reject" and path in first.named
        return due, told

    def report(self) -> Dict[str, object]:
        out: Dict[str, object] = {"stale_writes": self.log.stale_writes}
        if self.fault in RESTARTS:
            owed, signaled = self._told(self.owed_at)
            out.update(crashes=self.log.epoch, owed=owed, signaled=signaled,
                       phantom=self._told(self.fresh_at)[1])
        return out

    def order(self) -> str:
        """Versions from the Manager's accepted writes; an agent's read of a file is the
        version its last write there replaced, skipping back over its own versions."""
        files = code_files(self.world)
        writers: Dict[str, List[int]] = defaultdict(list)
        for e in self.log.entries:
            if e.kind != "write" or e.path not in files:
                continue
            chain = writers[e.path]
            if e.epoch or e.version != len(chain) + 1 + (self.base.get(e.path) is not None):
                return "unmapped"
            chain.append(int(e.agent[1:]))
        chains: Chains = {}
        reads: List[Read] = []
        for path, chain in writers.items():
            last = {w: i for i, w in enumerate(chain)}
            chains[path] = [(w, last[w] == i) for i, w in enumerate(chain)]
            for w, i in last.items():
                j = i
                while j > 0 and chain[j - 1] == w:
                    j -= 1
                reads.append((w, path, j))
        return anomaly(chains, reads)


# --------------------------------------------------------- Git, merge queue, Claim
class IsolatedRig(Hook):
    """Plain Git, the merge queue, or Claim Plane (``realbench`` setup), recording each
    integration: who changed which files, and the main its merge started from."""

    def __init__(self, world: World, method: str, base: Tree) -> None:
        world.main = dict(base)
        self.world, self.base = world, base
        self.agents: List[Agent] = [IsolatedAgent(world, n, ci=method != "naive",
                                                  claim=method == "claim")
                                    for n in world.members]
        self.seen = world.main
        self.installs: List[Tuple[int, Dict[str, Optional[str]], Dict[str, Optional[str]]]] = []

    def final(self) -> Tree:
        return dict(self.world.main)

    def after(self, agent: Agent) -> None:
        main = self.world.main
        if main is self.seen:
            return
        before, self.seen = self.seen, main
        changed = {p: main.get(p) for p in set(main) | set(before) if main.get(p) != before.get(p)}
        start = self.runs[agent.n].gi_frame.f_locals["start"]   # the merge base it used
        self.installs.append((agent.n, changed, dict(start)))

    def report(self) -> Dict[str, object]:
        return {}

    def order(self) -> str:
        files = code_files(self.world)
        writers: Dict[str, List[int]] = defaultdict(list)
        texts: Dict[str, List[Optional[str]]] = defaultdict(list)
        reads: List[Read] = []
        for n, changed, start in self.installs:
            for path in files & set(self.world.task.features[n].files):
                reads.append((n, path, locate(texts[path], start.get(path), self.base.get(path))))
            for path, text in changed.items():
                if path in files:
                    writers[path].append(n)
                    texts[path].append(text)
        return anomaly({p: [(w, True) for w in ws] for p, ws in writers.items()}, reads)


# --------------------------------------------------------------------------- death
class Death(Hook):
    """One seeded agent dies after half of its edits: its turns stop for good. A Claim
    Plane claim it holds expires after the lease (``LEASE_ROUNDS``)."""

    def __init__(self, world: World, agents: Sequence[Agent], key: str, claim: bool) -> None:
        self.world, self.claim = world, claim
        self.victim = random.Random(f"{key}:victim").choice(sorted(world.members))
        self.agent = next(a for a in agents if a.n == self.victim)
        feature = self.agent.feature
        self.threshold = 1 + len(feature.reads) + max(1, len(feature.steps) // 2)
        self.round: Optional[int] = None

    def tick(self, round: int) -> None:
        if self.claim and self.round is not None and round >= self.round + LEASE_ROUNDS:
            self.world.claims.pop(self.victim, None)

    def after(self, agent: Agent) -> None:
        if agent is not self.agent or self.round is not None or agent.finished:
            return
        if agent.calls[PLANNED] >= self.threshold:
            self.runs[agent.n].close()
            agent.finished = True
            agent.finish_round = self.round = self.world.round
            self.world.editing.discard(agent.n)


def residue(world: World, victim: int, tree: Tree) -> float:
    """Share of the dead agent's own feature lines left in the final tree."""
    features = world.task.features
    others = frozenset().union(*(features[n].distinctive for n in world.members if n != victim))
    own = features[victim].distinctive - others
    if not own:
        return math.nan
    lines = {line.strip() for p in features[victim].files
             for line in (tree.get(p) or "").splitlines()}
    return len(own & lines) / len(own)


# ----------------------------------------------------------------------------- runs
def make_rig(world: World, method: str, fault: str, base: Tree, tmp: str, stack: ExitStack):
    if method in RTXN_MODES:
        return RtxnRig(world, method, fault, base, tmp, stack)
    if method == "storm":
        return StormRig(world, fault, base, tmp, stack)
    return IsolatedRig(world, method, base)


def run(t: Task, members: Tuple[int, ...], method: str, seed: int, kind: str,
        fault: str) -> Dict[str, object]:
    started = time.perf_counter()
    world = World(t, members, Oracle(t, frozenset(members)), world_paths(t, members))
    base = {p: t.base.get(p) for p in world.paths}
    key = f"{seed}:{t.key}:{'+'.join(map(str, members))}"
    extra: Dict[str, object] = {
        "fault": fault, "stuck": "", "order": "", "crashes": 0, "owed": 0, "signaled": 0,
        "late": 0, "delay": math.nan, "stale_writes": 0, "phantom": 0, "victim": "",
        "death_round": "", "residue": math.nan}
    death: Optional[Death] = None
    tmp = tempfile.mkdtemp(prefix="rtxn-rob-")
    try:
        with ExitStack() as stack:
            rig = make_rig(world, method, fault, base, tmp, stack)
            hooks: List[Hook] = [rig]
            if fault == "death":
                death = Death(world, rig.agents, key, claim=method == "claim")
                hooks.append(death)
            makespan, stuck = schedule(world, rig.agents, key, hooks, method == "serial")
            tree = rig.final()
            extra.update(rig.report())
            extra["stuck"] = stuck
            if fault in ORDER_FAULTS and not stuck:
                extra["order"] = rig.order()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    survivors = tuple(n for n in members if death is None or n != death.victim)
    if death is not None:
        extra.update(victim=death.victim, death_round=death.round or "",
                     residue=residue(world, death.victim, tree))
    agents = rig.agents
    calls: Counter = Counter()
    for agent in agents:
        calls.update(agent.calls)
    broken = world.oracle.broken(tree, survivors)
    detect, progress = classify(world, method, kind, bool(broken))
    events = Counter(e.kind for e in world.events)
    repo, number = t.key.split("/")
    work = calls[PLANNED] + calls[COORD] + calls[REPAIR] + calls[WASTED]
    row: Dict[str, object] = {
        "repo": repo, "task": number, "members": "+".join(map(str, members)),
        "k": len(members), "kind": kind, "method": method, "seed": seed,
        "plan": sum(a.plan for a in agents), "planned": calls[PLANNED],
        "coord": calls[COORD], "repair": calls[REPAIR], "wasted": calls[WASTED],
        "calls": work, "idle": calls[IDLE], "makespan": makespan, "detect": detect,
        "progress": progress, "broken": len(broken),
        "lost": sum(not t.features[n].present(tree) for n in survivors),
        "dirty_tests": world.dirty_tests, "rejections": events["reject"],
        "notifications": events["notify"], "aborts": events["abort"],
        "events": len(world.events)}
    row.update(extra)
    row["seconds"] = time.perf_counter() - started
    return row


def combos(phase: str, t: Task, members: Tuple[int, ...]) -> List[Tuple[str, str]]:
    """The (method, fault) runs of one job in ``phase``."""
    if phase == "normal":
        return [(m, "none") for m in NORMAL]
    if phase == "ablation":
        semantic = any(x in members and y in members for x, y in t.semantic)
        return ([("reactive", "nogate")] if semantic else []) + [("reactive", "notrack")]
    if phase == "crash":
        return [("reactive", "crash"), ("reactive", "crash-nointent"),
                ("storm", "restart"), ("storm", "restart-cache")]
    if phase == "death":
        return [(m, "death") for m in NORMAL]
    if phase == "large":
        return [(m, "none") for m in METHODS]
    raise ValueError(f"unknown phase {phase!r}")


def phase_jobs(phase: str) -> List[Job]:
    if phase == "large":
        return group_jobs(LARGE_SIZES, GROUPS_PER_TASK, SEEDS)
    return pair_jobs((1,)) + group_jobs(GROUP_SIZES, GROUPS_PER_TASK, (1,))


def work(item: Item) -> List[Dict[str, object]]:
    logging.disable(logging.INFO)  # STORM's imports install a root handler; keep runs quiet
    phase, (repo, number, members, kind, seed) = item
    t = task(repo, number)
    return [run(t, members, method, seed, kind, fault)
            for method, fault in combos(phase, t, members)]


def _journal(phase: str) -> str:
    return os.path.join(RESULTS, f".robust_{phase}.jsonl")


def execute(phases: Sequence[str], workers: int) -> None:
    """Run every phase in one process pool, largest groups first; journal each job's rows
    per phase (a rerun resumes) and write ``results/robust_<phase>_raw.csv``."""
    jobs = {phase: phase_jobs(phase) for phase in phases}
    finished = {phase: load_journal(_journal(phase)) for phase in phases}
    todo = [(phase, spec) for phase in phases for spec in jobs[phase]
            if job_key(spec) not in finished[phase]]
    todo.sort(key=lambda item: -len(item[1][2]))
    total = sum(len(j) for j in jobs.values())
    print(f"robust: {total - len(todo)} of {total} jobs journaled, {len(todo)} to run",
          flush=True)
    started = time.perf_counter()
    with ExitStack() as stack:
        logs = {phase: stack.enter_context(open(_journal(phase), "a", encoding="utf-8"))
                for phase in phases}
        pool = stack.enter_context(ProcessPoolExecutor(max_workers=workers))
        futures = {pool.submit(work, item): item for item in todo}
        for done, future in enumerate(as_completed(futures), 1):
            phase, spec = futures[future]
            rows = future.result()
            finished[phase][job_key(spec)] = rows
            logs[phase].write(json.dumps({"key": job_key(spec), "rows": rows}) + "\n")
            logs[phase].flush()
            if done % 50 == 0 or done == len(todo):
                print(f"robust: {done}/{len(todo)} jobs, "
                      f"{time.perf_counter() - started:.0f} s", flush=True)
    method_order = {m: i for i, m in enumerate(METHODS)}
    fault_order = {f: i for i, f in enumerate(FAULTS)}
    for phase in phases:
        rows = [r for spec in jobs[phase] for r in finished[phase][job_key(spec)]]
        rows.sort(key=lambda r: (r["repo"], r["task"], r["k"], r["members"], r["seed"],
                                 method_order[r["method"]], fault_order[r["fault"]]))
        print(write_csv(f"robust_{phase}_raw.csv", rows, ROBUST_FIELDS))
        os.remove(_journal(phase))


def quick() -> int:
    specs = [("dspy_task", "8563", (1, 2), "semantic", 1),
             group_jobs((3,), 1, (1,))[0]]
    show = ("method", "fault", "planned", "coord", "repair", "wasted", "idle", "makespan",
            "detect", "broken", "lost", "rejections", "notifications", "stuck", "order",
            "crashes", "owed", "signaled", "late", "delay", "stale_writes", "phantom", "victim",
            "death_round", "residue", "seconds")
    for spec in specs:
        print(f"== {spec[0]}/{spec[1]} {spec[2]} ({spec[3]})")
        for phase in PHASES[:-1]:
            for row in work((phase, spec)):
                print(f"  {phase:8} " + " ".join(
                    f"{k}={row[k]:.3g}" if isinstance(row[k], float) else f"{k}={row[k]}"
                    for k in show))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--quick", action="store_true", help="two jobs, printed")
    parser.add_argument("--only", nargs="+", choices=PHASES, metavar="PHASE")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 2))
    args = parser.parse_args(argv)
    storm_manager(), claim_plane()  # fail now, not in a worker, if a baseline is missing
    if args.quick:
        return quick()
    os.makedirs(RESULTS, exist_ok=True)
    execute([p for p in PHASES if args.only is None or p in args.only], args.workers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
