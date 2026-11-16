"""STORM's shared-workspace Manager under N concurrent agents: metadata consistency, lost
edits, and progress.

    uv run --no-project --python 3.12 python -B -m bench.storm_scale [--quick] [--seconds S]

N agents run as asyncio tasks in one process on one instance of STORM's real Manager
(multiagent_sync at the checkout eval/setup.sh pins, loaded by
bench.realbench_agents.storm_manager). The agent server is built the same way: it starts one
Manager on its event loop and every agent's tools call into it (api.py:155-164,
mgr_tools.py:153-155). Each run starts a fresh Manager on a fresh workspace of 200 small text
files, which it scans at version 1, last_modified_by "system" (manager.py:124-143). An agent
picks one of 40 hot files with probability 0.8 and otherwise one of the other 160, so 20% of
the files get 80% of the accesses. N in {2, 4, 8, 16, 32, 64}, 3 seeds, 10 s per run, STORM's
shipped 30 s reservation timeout (manager.py:27). Think time is an asyncio.sleep, uniform
0-20 ms, before every write and command.

Workloads (each agent loops over steps until the run ends):
  W1  Editor only. View a file with Manager.read_file and cache its version and content, as
      the product's editor bridge does (mgr_tools.py:287-290); think; write the cached
      content plus a unique line `# tok a<k> <i>` with write_file(expected_version=cached
      version, snapshot=every cached version, base_content=cached content), as its
      str_replace does (mgr_tools.py:375-377, 426-438). On rejection, update the cache as the
      bridge's _conflict_observation does (mgr_tools.py:533-543: drop the stale files, adopt
      the returned content and version), think, and write the same line again. After 10
      rejections in a row the agent gives up on that edit and moves on.
  W2  W1, and 20% of steps run a command through Manager.execute_command
      (manager.py:428-532): 3 in 4 are test runs (`sleep 0.05-0.2; cat` three files), 1 in 4
      append a unique line (`echo '# sh a<k> <i>' >> f`). Afterwards the agent drops from its
      cache the files that this command and the commands it missed affected, as STORM's
      library Agent does (agent.py:103-110).
  W3  W1 and the same commands, run in the workspace with asyncio.create_subprocess_shell
      instead of through the Manager, as the product's terminal tool does: it calls the
      workspace's execute_command, and shell writes are invisible to the Manager
      (mgr_tools.py:772-779, 826).

Real: STORM's Manager (its locks, reservations, version and snapshot checks, command phases),
the file I/O, and the shell processes, under real asyncio and OS concurrency. Modeled: the
agents (which file, the edit, think time in place of LLM turns, the give-up after 10
rejections, the command mix). The harness changes files only through Manager.write_file and
shell commands, so every anomaly below comes from STORM's code paths. STORM's per-operation
INFO log (manager.py:21-23) is silenced, as bench/realbench.py:184 does.

Per run (STORM records FileState(path, version, content_hash, last_modified_by) per file,
models.py:6-12):
  acked_edits, goodput     successful write_file calls (manager.py:403-413); per second.
  rejections               failed write_file calls: rej_target (the target's version moved,
                           manager.py:341), rej_stale (only other cached files moved: the
                           snapshot check, 246-264 and 344), rej_preempted (another agent
                           holds the reservation, 296-306). rejections_per_acked.
  spurious_rejections      rejections with no change in content: the returned target content
                           equals the cached copy, and every stale file's recorded
                           content_hash equals the md5 of the cached copy.
  retries_exhausted        give-ups. dangling_reservations: give-ups that left the agent
                           holding the file's reservation, which a rejection grants (370-376)
                           and which only that agent's next successful write of the file
                           (408-409) or a waiter's timeout (285-290) releases; the bridge
                           never calls release_reservation (419-422).
  reservation_waits        write_file calls that began while another agent held the file's
                           reservation; wait_p95_ms and wait_max_ms are their durations
                           (waits still open at the end count with their elapsed time).
  lost_edits               acknowledged editor lines missing from the files at the end;
                           lost_shell_edits: lines of completed (exit 0) shell appends.
  version_overcount        sum over files of max(0, (version - 1) - writes), where writes
                           counts acknowledged editor writes and completed shell appends;
                           version_undercount: max(0, writes - (version - 1)).
  misattributed            version bumps by execute_command's phase 3, which credits its own
                           agent with every file whose (mtime, size) changed while the
                           command ran (manager.py:467-491), on files the command did not
                           write: affected files other than its append target, summed over
                           the command log.
  invisible_shell_edits    completed appends not among their own command's affected_files
                           (W2), or run outside the Manager (W3: all of them).
  divergent_files          files with hash_divergent (content_hash != md5 of the file),
                           version_divergent (version - 1 != writes), or owner_divergent
                           (last_modified_by != the author of the file's last line, or
                           "system" if no line was added).
  torn_lines               lines that are neither base content nor a whole added line.
  stalled_agents           agents that completed no step (acknowledged edit, give-up, or
                           command) for more than 2 s; max_gap_s is the longest such gap.
  blocked_at_end           agents in a write_file reservation wait for more than 2 s at the
                           end of the run.
  errors                   exceptions raised in agents, and commands that failed.
  loop_lag_p95_ms          how late a 10 ms timer fires on the shared event loop; and max.
results/storm_scale.csv has one row per run (row=run) and one mean per (workload, N) (row=mean).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import math
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from .common import ROOT, machine, write_csv
from .realbench_agents import STORM_SYNC, storm_manager

W1, W2, W3 = "W1", "W2", "W3"
WORKLOADS = (W1, W2, W3)
AGENTS = (2, 4, 8, 16, 32, 64)
SEEDS, SECONDS = 3, 10.0
QUICK_AGENTS, QUICK_SECONDS = (2, 8), 1.0
FILES, HOT_FILES, HOT_SHARE = 200, 40, 0.8
THINK_S = 0.020                         # think time: uniform 0-20 ms
CMD_SHARE, EDIT_CMD_SHARE = 0.2, 0.25   # W2, W3: steps that run a command; commands that append
TEST_SLEEP_S, TEST_READS = (0.05, 0.2), 3
MAX_ATTEMPTS = 10                       # write attempts before an agent gives up on an edit
RESERVATION_TIMEOUT_S = 30.0            # STORM's shipped value (manager.py:27)
STALL_S = 2.0
LAG_TICK_S = 0.010
CMD_TIMEOUT_S = 30.0                    # as execute_command's subprocess timeout (manager.py:452)
DRAIN_S = 45.0                          # bound on waiting for commands still running at the end
NAMES = tuple(f"f{i:03d}.txt" for i in range(FILES))
ADDED = re.compile(r"# (?:tok|sh) (a\d+) \d+\Z")
APPEND = re.compile(r">> (\S+)\Z")
THINK, WRITE, CMD, DONE = "think", "write", "cmd", "done"
Row = Dict[str, object]

KEYS = ("row", "workload", "agents", "seed")
METRICS = ("seconds", "steps", "acked_edits", "goodput", "rejections", "rej_target",
           "rej_stale", "rej_preempted", "spurious_rejections", "rejections_per_acked",
           "retries_exhausted", "dangling_reservations", "reservation_waits", "wait_p95_ms",
           "wait_max_ms", "commands", "cmd_p95_ms", "shell_edits", "lost_edits",
           "lost_shell_edits", "invisible_shell_edits", "version_overcount",
           "version_undercount", "misattributed", "hash_divergent", "version_divergent",
           "owner_divergent", "divergent_files", "torn_lines", "stalled_agents", "max_gap_s",
           "blocked_at_end", "errors", "loop_lag_p95_ms", "loop_lag_max_ms", "final_kb",
           "load1")
SETTINGS = ("error_kinds", "max_attempts", "reservation_timeout_s", "storm")
FIELDS = KEYS + METRICS + SETTINGS


@dataclass(frozen=True)
class Config:
    workload: str
    agents: int
    seed: int
    seconds: float = SECONDS
    max_attempts: int = MAX_ATTEMPTS
    stall_s: float = STALL_S


# ---------------------------------------------------------------------------- setup
@contextmanager
def storm(reservation_timeout: float = RESERVATION_TIMEOUT_S) -> Iterator[Any]:
    """STORM's Manager class, with its module's RESERVATION_TIMEOUT set and its INFO log
    (one stderr line per operation, manager.py:21-23) silenced for the duration.

    storm_manager() shortens the timeout to 1 ms for bench.realbench's replay, which counts
    turns instead; this benchmark uses the shipped 30 s by default. Raises ImportError where
    STORM cannot load (no checkout, or Python older than 3.10)."""
    manager_class = storm_manager()
    module = sys.modules[manager_class.__module__]
    timeout, level = module.RESERVATION_TIMEOUT, module.logger.level
    module.RESERVATION_TIMEOUT = reservation_timeout
    module.logger.setLevel(logging.WARNING)
    try:
        yield manager_class
    finally:
        module.RESERVATION_TIMEOUT = timeout
        module.logger.setLevel(level)


@lru_cache(maxsize=1)
def storm_commit() -> str:
    try:
        out = subprocess.run(["git", "-C", STORM_SYNC, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, check=False)
    except OSError:
        return ""
    return out.stdout.strip()


def base_text(name: str) -> str:
    return f"# base {name}\nvalue = 0\n"


def build_workspace(path: str) -> None:
    """A fresh workspace of FILES small text files."""
    os.makedirs(path)
    for name in NAMES:
        with open(os.path.join(path, name), "w", encoding="utf-8") as handle:
            handle.write(base_text(name))


def pick(rng: random.Random) -> str:
    """A file, skewed: one of the first HOT_FILES with probability HOT_SHARE."""
    if rng.random() < HOT_SHARE:
        return NAMES[rng.randrange(HOT_FILES)]
    return NAMES[rng.randrange(HOT_FILES, FILES)]


def md5(text: str) -> str:
    """The content hash STORM records (manager.py:150-151)."""
    return hashlib.md5(text.encode()).hexdigest()


# ---------------------------------------------------------------------------- one run
class Run:
    """One run's shared state: the Manager, every agent's progress, the ground truth of
    acknowledged edits, and the counters."""

    def __init__(self, config: Config, manager: Any, workspace: str) -> None:
        self.config = config
        self.manager = manager
        self.workspace = workspace
        self.stop = False
        self.started = time.perf_counter()
        self.seconds = 0.0
        self.load1 = os.getloadavg()[0]
        self.state: Dict[str, str] = {}
        self.since: Dict[str, float] = {}
        self.last_progress: Dict[str, float] = {}
        self.max_gap: Dict[str, float] = {}
        self.acked: List[Tuple[str, str]] = []    # (file, line) of each acknowledged write
        self.shell: List[Tuple[str, str]] = []    # (file, line) of each completed shell append
        self.invisible = 0
        self.steps = 0
        self.rejected: Counter[str] = Counter()
        self.spurious = 0
        self.exhausted = 0
        self.dangling = 0
        self.waits: List[float] = []
        self.cmd_seconds: List[float] = []
        self.cmd_failures = 0
        self.lags: List[float] = []
        self.errors: List[str] = []
        self.blocked_at_end = 0

    def join(self, agent: str) -> None:
        self.state[agent], self.since[agent] = THINK, self.started
        self.last_progress[agent], self.max_gap[agent] = self.started, 0.0

    def enter(self, agent: str, state: str) -> None:
        self.state[agent], self.since[agent] = state, time.perf_counter()

    def progress(self, agent: str) -> None:
        """The agent completed a step: an acknowledged edit, a give-up, or a command."""
        now = time.perf_counter()
        self.max_gap[agent] = max(self.max_gap[agent], now - self.last_progress[agent])
        self.last_progress[agent] = now
        if not self.stop:
            self.steps += 1

    def reject(self, resp: Any, base: str, cache: Dict[str, str]) -> None:
        """Classify a failed write_file (manager.py:296-306, 346-400) before the agent
        updates its cache."""
        if resp.current_content is None:
            self.rejected["preempted"] += 1
            return
        target = resp.diff is not None       # set exactly when the target's version moved
        self.rejected["target" if target else "stale"] += 1
        files = self.manager.files
        if (not target or resp.current_content == base) and all(
                files[s.path].content_hash == md5(cache[s.path]) for s in resp.stale_files):
            self.spurious += 1

    def close(self) -> None:
        """Stop the run: close the open progress gaps, and count the agents stuck in a
        reservation wait (an agent suspended inside write_file can only be there)."""
        now = time.perf_counter()
        self.seconds = now - self.started
        for agent, last in self.last_progress.items():
            self.max_gap[agent] = max(self.max_gap[agent], now - last)
            if self.state[agent] == WRITE:
                waited = now - self.since[agent]
                self.waits.append(waited)
                if waited > self.config.stall_s:
                    self.blocked_at_end += 1
        self.stop = True


async def agent(run: Run, me: str, rng: random.Random) -> None:
    """One agent's steps until the run stops. Exceptions end the agent and are counted."""
    versions: Dict[str, int] = {}     # the bridge's _read_versions (mgr_tools.py:146)
    contents: Dict[str, str] = {}     # and _read_content (mgr_tools.py:147)
    serial = 0
    try:
        while not run.stop:
            serial += 1
            if run.config.workload != W1 and rng.random() < CMD_SHARE:
                await command_step(run, me, serial, rng, versions, contents)
            else:
                await edit_step(run, me, serial, rng, versions, contents)
    except Exception as exc:  # noqa: BLE001 -- reported in the row's errors and error_kinds
        run.errors.append(type(exc).__name__)
    finally:
        run.state[me] = DONE


async def edit_step(run: Run, me: str, serial: int, rng: random.Random,
                    versions: Dict[str, int], contents: Dict[str, str]) -> None:
    """View a file, then write it plus one unique line, retrying on rejection."""
    manager = run.manager
    path = pick(rng)
    view = await manager.read_file(me, path)
    versions[path], contents[path] = view.version, view.content
    line = f"# tok {me} {serial}"
    for _ in range(run.config.max_attempts):
        run.enter(me, THINK)
        await asyncio.sleep(rng.uniform(0.0, THINK_S))
        if run.stop:
            return
        base, expected = contents[path], versions[path]
        guard = manager._guards.get(path)
        blocked = guard is not None and guard.reservation_holder not in (None, me)
        run.enter(me, WRITE)
        resp = await manager.write_file(me, path, f"{base}{line}\n", expected,
                                        snapshot=dict(versions), base_content=base)
        if blocked:
            run.waits.append(time.perf_counter() - run.since[me])
        if resp.success:
            versions[path], contents[path] = resp.new_version, f"{base}{line}\n"
            run.acked.append((path, line))
            run.progress(me)
            return
        run.reject(resp, base, contents)
        for stale in resp.stale_files:
            versions.pop(stale.path, None)
            contents.pop(stale.path, None)
        if resp.current_content is not None:
            contents[path] = resp.current_content
            if resp.current_version is not None:
                versions[path] = resp.current_version
    run.exhausted += 1
    guard = manager._guards.get(path)
    if guard is not None and guard.reservation_holder == me:
        run.dangling += 1
    run.progress(me)


async def command_step(run: Run, me: str, serial: int, rng: random.Random,
                       versions: Dict[str, int], contents: Dict[str, str]) -> None:
    """Think, then run a test or an append: through the Manager (W2) or not (W3)."""
    run.enter(me, THINK)
    await asyncio.sleep(rng.uniform(0.0, THINK_S))
    if run.stop:
        return
    path, line = "", ""
    if rng.random() < EDIT_CMD_SHARE:
        path, line = pick(rng), f"# sh {me} {serial}"
        command = f"echo '{line}' >> {path}"
    else:
        reads = " ".join(pick(rng) for _ in range(TEST_READS))
        command = f"sleep {rng.uniform(*TEST_SLEEP_S):.3f}; cat {reads} > /dev/null"
    run.enter(me, CMD)
    if run.config.workload == W2:
        resp = await run.manager.execute_command(me, command)
        code, visible = resp.exit_code, path in resp.affected_files
        dropped = set(resp.affected_files)
        for record in resp.missed_commands:
            dropped.update(record.affected_files)
        for name in dropped:
            versions.pop(name, None)
            contents.pop(name, None)
    else:
        code, visible = await shell(run.workspace, command), False
    run.cmd_seconds.append(time.perf_counter() - run.since[me])
    if code != 0:
        run.cmd_failures += 1
    elif line:
        run.shell.append((path, line))
        if not visible:
            run.invisible += 1
    run.progress(me)


async def shell(workspace: str, command: str) -> int:
    """Run ``command`` in the workspace without the Manager, as the product terminal does."""
    proc = await asyncio.create_subprocess_shell(
        command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=workspace)
    try:
        await asyncio.wait_for(proc.communicate(), timeout=CMD_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise
    return -1 if proc.returncode is None else proc.returncode


async def monitor(run: Run) -> None:
    """Measure how late a short timer fires: the shared event loop's lag."""
    while not run.stop:
        start = time.perf_counter()
        await asyncio.sleep(LAG_TICK_S)
        run.lags.append(time.perf_counter() - start - LAG_TICK_S)


async def run_agents(config: Config, manager_class: Any, workspace: str) -> Run:
    run = Run(config, manager_class(workspace), workspace)
    tasks: Dict[asyncio.Task[None], str] = {}
    for k in range(config.agents):
        me = f"a{k:02d}"
        run.join(me)
        rng = random.Random(f"{config.seed}-{config.workload}-{config.agents}-{me}")
        tasks[asyncio.create_task(agent(run, me, rng))] = me
    ticker = asyncio.create_task(monitor(run))
    await asyncio.sleep(config.seconds)
    run.close()
    for task, me in tasks.items():
        if run.state[me] == WRITE:    # in write_file's reservation wait: no partial write
            task.cancel()
    _, pending = await asyncio.wait([*tasks, ticker], timeout=DRAIN_S)
    for task in pending:
        task.cancel()
        run.errors.append("hung")
    return run


def run_point(config: Config, manager_class: Any) -> Row:
    """Build a fresh workspace and Manager, run the agents once, and measure."""
    workspace = os.path.join(ROOT, "build", f"storm_scale_{os.getpid()}_{config.workload}_"
                             f"{config.agents}_{config.seed}")
    shutil.rmtree(workspace, ignore_errors=True)
    build_workspace(workspace)
    try:
        run = asyncio.run(run_agents(config, manager_class, workspace))
        return measure(run)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


# ---------------------------------------------------------------------------- metrics
def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def last_author(text: str) -> str:
    """Who wrote ``text`` last: every write ends the file with its own line."""
    for line in reversed(text.splitlines()):
        match = ADDED.match(line)
        if match:
            return match.group(1)
    return "system"


def own_target(command: str) -> Set[str]:
    match = APPEND.search(command)
    return {match.group(1)} if match else set()


def consistency(run: Run) -> Row:
    """Compare the Manager's per-file records and the ground truth with the files on disk."""
    texts = {name: read_text(os.path.join(run.workspace, name)) for name in NAMES}
    present = {name: set(text.splitlines()) for name, text in texts.items()}
    writes = Counter(name for name, _ in run.acked + run.shell)
    over = under = hashes = versions = owners = divergent = torn = 0
    for name, text in texts.items():
        state = run.manager.files[name]
        bumps = state.version - 1
        over += max(0, bumps - writes[name])
        under += max(0, writes[name] - bumps)
        bad_hash = state.content_hash != md5(text)
        bad_version = bumps != writes[name]
        bad_owner = state.last_modified_by != last_author(text)
        hashes, versions, owners = hashes + bad_hash, versions + bad_version, owners + bad_owner
        divergent += int(bad_hash or bad_version or bad_owner)
        base = set(base_text(name).splitlines())
        torn += sum(1 for line in text.splitlines() if line not in base and not ADDED.match(line))
    return {"lost_edits": sum(1 for name, line in run.acked if line not in present[name]),
            "lost_shell_edits": sum(1 for name, line in run.shell if line not in present[name]),
            "version_overcount": over, "version_undercount": under,
            "misattributed": sum(len(set(r.affected_files) - own_target(r.command))
                                 for r in run.manager.command_log),
            "hash_divergent": hashes, "version_divergent": versions, "owner_divergent": owners,
            "divergent_files": divergent, "torn_lines": torn,
            "final_kb": sum(len(text) for text in texts.values()) / 1024}


def measure(run: Run) -> Row:
    config = run.config
    acked, rejections = len(run.acked), sum(run.rejected.values())
    gaps = list(run.max_gap.values())
    kinds = set(run.errors) | ({"exit!=0"} if run.cmd_failures else set())
    module = sys.modules[type(run.manager).__module__]
    row: Row = {
        "row": "run", "workload": config.workload, "agents": config.agents, "seed": config.seed,
        "seconds": run.seconds, "steps": run.steps, "acked_edits": acked,
        "goodput": acked / run.seconds, "rejections": rejections,
        "rej_target": run.rejected["target"], "rej_stale": run.rejected["stale"],
        "rej_preempted": run.rejected["preempted"], "spurious_rejections": run.spurious,
        "rejections_per_acked": rejections / acked if acked else float("nan"),
        "retries_exhausted": run.exhausted, "dangling_reservations": run.dangling,
        "reservation_waits": len(run.waits),
        "wait_p95_ms": 1e3 * percentile(run.waits, 0.95),
        "wait_max_ms": 1e3 * max(run.waits) if run.waits else float("nan"),
        "commands": len(run.cmd_seconds),
        "cmd_p95_ms": 1e3 * percentile(run.cmd_seconds, 0.95),
        "shell_edits": len(run.shell), "invisible_shell_edits": run.invisible,
        "stalled_agents": sum(1 for gap in gaps if gap > config.stall_s),
        "max_gap_s": max(gaps), "blocked_at_end": run.blocked_at_end,
        "errors": len(run.errors) + run.cmd_failures,
        "loop_lag_p95_ms": 1e3 * percentile(run.lags, 0.95),
        "loop_lag_max_ms": 1e3 * max(run.lags) if run.lags else float("nan"),
        "load1": run.load1, "error_kinds": ";".join(sorted(kinds)),
        "max_attempts": config.max_attempts,
        "reservation_timeout_s": float(module.RESERVATION_TIMEOUT), "storm": storm_commit()}
    row.update(consistency(run))
    return row


def means(rows: Sequence[Row]) -> List[Row]:
    """One row per (workload, N): the mean of each metric over the seeds."""
    out: List[Row] = []
    for workload in WORKLOADS:
        for agents in sorted({int(r["agents"]) for r in rows if r["workload"] == workload}):
            group = [r for r in rows if r["workload"] == workload and r["agents"] == agents]
            mean: Row = {"row": "mean", "workload": workload, "agents": agents, "seed": "all"}
            for name in METRICS:
                finite = [float(r[name]) for r in group if not math.isnan(float(r[name]))]
                mean[name] = statistics.fmean(finite) if finite else float("nan")
            mean["error_kinds"] = ";".join(sorted(
                {k for r in group for k in str(r["error_kinds"]).split(";") if k}))
            for name in SETTINGS[1:]:
                mean[name] = group[0][name]
            out.append(mean)
    return out


Column = Tuple[str, str, str]
KEY_COLUMNS: Tuple[Column, ...] = (("W", "workload", "{}"), ("N", "agents", "{}"),
                                   ("acked", "acked_edits", "{:.0f}"))
PROGRESS: Tuple[Column, ...] = KEY_COLUMNS + (
    ("ed/s", "goodput", "{:.0f}"), ("rej/ack", "rejections_per_acked", "{:.2f}"),
    ("target", "rej_target", "{:.0f}"), ("stale", "rej_stale", "{:.0f}"),
    ("preempt", "rej_preempted", "{:.0f}"), ("spur", "spurious_rejections", "{:.0f}"),
    ("gaveup", "retries_exhausted", "{:.1f}"), ("dangl", "dangling_reservations", "{:.1f}"),
    ("waits", "reservation_waits", "{:.0f}"), ("w95ms", "wait_p95_ms", "{:.0f}"),
    ("wmax_ms", "wait_max_ms", "{:.0f}"), ("cmds", "commands", "{:.0f}"),
    ("c95ms", "cmd_p95_ms", "{:.0f}"), ("stall", "stalled_agents", "{:.1f}"),
    ("gap_s", "max_gap_s", "{:.1f}"), ("blk", "blocked_at_end", "{:.1f}"),
    ("err", "errors", "{:.0f}"), ("lag95", "loop_lag_p95_ms", "{:.0f}"),
    ("lagmax", "loop_lag_max_ms", "{:.0f}"))
CONSISTENCY: Tuple[Column, ...] = KEY_COLUMNS + (
    ("lost", "lost_edits", "{:.1f}"), ("shell", "shell_edits", "{:.0f}"),
    ("lostsh", "lost_shell_edits", "{:.1f}"), ("invis", "invisible_shell_edits", "{:.0f}"),
    ("over", "version_overcount", "{:.0f}"), ("under", "version_undercount", "{:.0f}"),
    ("misat", "misattributed", "{:.0f}"), ("hashdiv", "hash_divergent", "{:.1f}"),
    ("verdiv", "version_divergent", "{:.1f}"), ("owndiv", "owner_divergent", "{:.1f}"),
    ("div", "divergent_files", "{:.1f}"), ("torn", "torn_lines", "{:.0f}"),
    ("kb", "final_kb", "{:.0f}"))


def table(rows: Sequence[Row], columns: Sequence[Column]) -> str:
    cells = [[head for head, _, _ in columns]]
    cells += [[fmt.format(row[key]) for _, key, fmt in columns] for row in rows]
    widths = [max(len(line[i]) for line in cells) for i in range(len(columns))]
    return "\n".join(" ".join(c.rjust(w) for c, w in zip(line, widths)) for line in cells)


# ---------------------------------------------------------------------------- CLI
def _ints(text: str) -> List[int]:
    return [int(part) for part in text.split(",") if part.strip()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="STORM's Manager under N concurrent agents")
    parser.add_argument("--quick", action="store_true",
                        help="N in (2, 8), one seed, 1 s runs; prints, writes no file")
    parser.add_argument("--seconds", type=float, default=0.0,
                        help=f"seconds per run (default {SECONDS:g})")
    parser.add_argument("--agents", default="", help="comma-separated N (default 2,4,...,64)")
    parser.add_argument("--seeds", type=int, default=0, help=f"seeds (default {SEEDS})")
    parser.add_argument("--workloads", default=",".join(WORKLOADS), help="subset of W1,W2,W3")
    parser.add_argument("--max-attempts", type=int, default=MAX_ATTEMPTS,
                        help="write attempts before an agent gives up on an edit")
    parser.add_argument("--reservation-timeout", type=float, default=RESERVATION_TIMEOUT_S,
                        help="STORM's RESERVATION_TIMEOUT in seconds (shipped: 30)")
    parser.add_argument("--stall", type=float, default=STALL_S,
                        help="seconds without a completed step that count as a stall")
    args = parser.parse_args(argv)
    workloads = [w.strip() for w in args.workloads.split(",") if w.strip()]
    if not workloads or set(workloads) - set(WORKLOADS):
        parser.error(f"--workloads must be a subset of {','.join(WORKLOADS)}")
    agents = _ints(args.agents) or list(QUICK_AGENTS if args.quick else AGENTS)
    if min(agents) < 1 or args.max_attempts < 1:
        parser.error("--agents and --max-attempts must be positive")
    seeds = args.seeds or (1 if args.quick else SEEDS)
    seconds = args.seconds or (QUICK_SECONDS if args.quick else SECONDS)
    print(f"{machine()}; STORM {storm_commit()}; load {os.getloadavg()}",
          file=sys.stderr, flush=True)
    rows: List[Row] = []
    started = time.perf_counter()
    try:
        with storm(args.reservation_timeout) as manager_class:
            for seed in range(seeds):
                for workload in workloads:
                    for n in agents:
                        row = run_point(Config(workload, n, seed, seconds, args.max_attempts,
                                               args.stall), manager_class)
                        rows.append(row)
                        print(f"{workload} N={n:<2} seed={seed}: {row['acked_edits']} acked "
                              f"({row['goodput']:.0f}/s), {row['rejections_per_acked']:.2f} "
                              f"rej/ack, lost {row['lost_edits']}+{row['lost_shell_edits']} "
                              f"shell, over {row['version_overcount']}, under "
                              f"{row['version_undercount']}, {row['divergent_files']} divergent,"
                              f" {row['stalled_agents']} stalled, {row['errors']} errors",
                              file=sys.stderr, flush=True)
    except ImportError as exc:
        print(f"cannot load STORM: {exc}", file=sys.stderr)
        return 1
    summary = means(rows)
    print(table(summary, PROGRESS))
    print()
    print(table(summary, CONSISTENCY))
    if not args.quick:
        path = write_csv("storm_scale.csv", rows + summary, FIELDS)
        print(f"wrote {os.path.relpath(path, ROOT)} ({len(rows)} runs, {len(summary)} means)")
    print(f"{time.perf_counter() - started:.0f} s; load {os.getloadavg()}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
