"""Formal verification runner: reference BFS checker and official TLA+ TLC harness.

    python3 -B -m formal.check --tlc --out results/formal_verification.csv

Checks two concurrency-control models over shared repository files:
  1. Baseline ("git"): Git worktrees + three-way merge
  2. Proposed ("rtxn"): MVCC + OCC + asynchronous Notification + Repair + Split-State 2PC

Verifies three core properties plus 2PC notification recovery:
  - SnapshotConsistency
  - CommitConsistency
  - ConflictDetection
  - NotificationIntegrity

Scope boundary: verifies file-version and read-dependency consistency, not the
semantic correctness of agent-generated content.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from collections import deque
from dataclasses import dataclass, replace
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

logger = logging.getLogger("formal.check")

FORMAL_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(FORMAL_DIR)
SPEC_FILE = os.path.join(FORMAL_DIR, "AgentConcurrency.tla")
DEFAULT_OUT = os.path.join(REPO_ROOT, "results", "formal_verification.csv")

TLA2TOOLS_VERSION = "v1.8.0"
TLA2TOOLS_URL = (
    f"https://github.com/tlaplus/tlaplus/releases/download/{TLA2TOOLS_VERSION}/tla2tools.jar"
)
TLA2TOOLS_SHA256 = "28db9aefb82351b746c3d87cfab58a9c82ae704ebcc9ee7544b79e68462d6f1b"
DEFAULT_JAR = os.path.join(REPO_ROOT, "build", "tla", f"tla2tools-{TLA2TOOLS_VERSION}.jar")

CSV_FIELDS: Tuple[str, ...] = (
    "config",
    "mode",
    "agents",
    "files",
    "max_commits",
    "crash_enabled",
    "expected_verdict",
    "actual_verdict",
    "violated_invariant",
    "distinct_states",
    "search_depth",
    "wall_ms",
)


@dataclass(frozen=True)
class ModelConfig:
    name: str
    cfg_file: str
    mode: str
    agents: int
    files: int
    max_commits: int
    crash_enabled: int
    expected_verdict: str
    expected_violation: str
    workers: str


MODELS: Tuple[ModelConfig, ...] = (
    ModelConfig(
        name="baseline-git-commit",
        cfg_file="BaselineGitCommit.cfg",
        mode="git",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="CommitConsistency",
        workers="1",
    ),
    ModelConfig(
        name="baseline-git-conflict",
        cfg_file="BaselineGitConflict.cfg",
        mode="git",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="ConflictDetection",
        workers="1",
    ),
    ModelConfig(
        name="proposed-rtxn-2a-crash",
        cfg_file="ProposedRtxn.cfg",
        mode="rtxn",
        agents=2,
        files=2,
        max_commits=3,
        crash_enabled=1,
        expected_verdict="PASS",
        expected_violation="none",
        workers="auto",
    ),
    ModelConfig(
        name="proposed-rtxn-3a-crash",
        cfg_file="ProposedRtxn3Agents.cfg",
        mode="rtxn",
        agents=3,
        files=2,
        max_commits=2,
        crash_enabled=1,
        expected_verdict="PASS",
        expected_violation="none",
        workers="auto",
    ),
)


@dataclass(frozen=True)
class TlcOutcome:
    config: str
    actual_verdict: str
    violated_invariant: str
    distinct_states: int
    search_depth: int
    wall_ms: float
    trace_actions: Tuple[str, ...]


# ---------------------------------------------------------------------------
# Immutable pure-Python reference state machine mirroring AgentConcurrency.tla
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentView:
    state: str = "IDLE"
    ws_snap: Tuple[int, ...] = (1, 1)
    view_reads: Tuple[int, ...] = (0, 0)
    read_set: Tuple[int, ...] = (0, 0)
    write_base: Tuple[int, ...] = (0, 0)
    true_deps: Tuple[int, ...] = (0, 0)
    stale_edit: bool = False
    refreshed: bool = False


@dataclass(frozen=True)
class ProtocolState:
    main_snap: Tuple[int, ...]
    commit_seq: int
    snap_history: Tuple[Tuple[int, ...], ...]
    agents: Tuple[AgentView, ...]
    notif_pending: FrozenSet[Tuple[int, int]] = frozenset()
    notif_owed: FrozenSet[Tuple[int, int]] = frozenset()
    notified_since_refresh: FrozenSet[Tuple[int, int]] = frozenset()
    intent_phase: str = "NONE"
    intent_agent: int = -1
    intent_snap: Tuple[int, ...] = (1, 1)
    crashed: bool = False
    stale_commit: bool = False


@dataclass(frozen=True)
class BfsResult:
    distinct_states: int
    violated_invariant: Optional[str]
    trace: Tuple[str, ...]


def initial_state(num_agents: int = 2, num_files: int = 2) -> ProtocolState:
    init_snap = tuple(1 for _ in range(num_files))
    zeros = tuple(0 for _ in range(num_files))
    ag = AgentView(
        ws_snap=init_snap,
        view_reads=zeros,
        read_set=zeros,
        write_base=zeros,
        true_deps=zeros,
    )
    return ProtocolState(
        main_snap=init_snap,
        commit_seq=0,
        snap_history=(init_snap,),
        agents=tuple(ag for _ in range(num_agents)),
        intent_snap=init_snap,
    )


def _set_tuple(items: Tuple[int, ...], idx: int, val: int) -> Tuple[int, ...]:
    return tuple(val if i == idx else x for i, x in enumerate(items))


def _set_agent(
    agents: Tuple[AgentView, ...], idx: int, updated: AgentView
) -> Tuple[AgentView, ...]:
    return tuple(updated if i == idx else x for i, x in enumerate(agents))


def _has_writes(ag: AgentView) -> bool:
    return any(v != 0 for v in ag.write_base)


def _write_bases_match(ag: AgentView, main_snap: Tuple[int, ...]) -> bool:
    return all(b == 0 or b == m for b, m in zip(ag.write_base, main_snap))


def _read_set_matches(ag: AgentView, main_snap: Tuple[int, ...]) -> bool:
    return all(r == 0 or r == m for r, m in zip(ag.read_set, main_snap))


def _gate_admits(st: ProtocolState, idx: int, mode: str) -> bool:
    ag = st.agents[idx]
    if mode == "git":
        return _write_bases_match(ag, st.main_snap)
    has_undelivered = any(a == idx for a, _ in st.notif_pending)
    return (
        st.intent_phase == "NONE"
        and not st.crashed
        and not ag.stale_edit
        and not has_undelivered
        and _read_set_matches(ag, st.main_snap)
        and _write_bases_match(ag, st.main_snap)
    )


def _has_ground_truth_stale(ag: AgentView, main_snap: Tuple[int, ...]) -> bool:
    for dep, wb, cur in zip(ag.true_deps, ag.write_base, main_snap):
        if (dep != 0 and dep != cur) or (wb != 0 and wb != cur):
            return True
    return False


def _validate_mode(mode: str) -> None:
    if mode not in ("git", "rtxn"):
        raise ValueError(f"Unsupported mode: {mode!r}")


def _is_terminated(st: ProtocolState, max_commits: int) -> bool:
    return (
        st.intent_phase == "NONE"
        and not st.crashed
        and (
            st.commit_seq == max_commits
            or all(ag.state in ("COMMITTED", "ABORTED") for ag in st.agents)
        )
    )


def check_invariants(
    st: ProtocolState, mode: str, check_conflict: bool = True
) -> Optional[str]:
    _validate_mode(mode)
    for ag in st.agents:
        if ag.state in ("ACTIVE", "VALIDATED", "REPAIR"):
            if ag.ws_snap not in st.snap_history:
                return "SnapshotConsistency"
            for vr, ws in zip(ag.view_reads, ag.ws_snap):
                if vr != 0 and vr != ws:
                    return "SnapshotConsistency"
    if st.stale_commit:
        return "CommitConsistency"
    if check_conflict and st.intent_phase == "NONE" and not st.crashed:
        for idx, ag in enumerate(st.agents):
            if ag.state not in ("ACTIVE", "VALIDATED", "REPAIR"):
                continue
            for f_idx, cur in enumerate(st.main_snap):
                vr = ag.view_reads[f_idx]
                td = ag.true_deps[f_idx]
                if (vr != 0 and vr != cur) or (td != 0 and td != cur):
                    if mode == "git":
                        wb = ag.write_base[f_idx]
                        detected = wb != 0 and wb != cur
                    else:
                        rs = ag.read_set[f_idx]
                        wb = ag.write_base[f_idx]
                        detected = (
                            ((rs != 0 and rs != cur) or (wb != 0 and wb != cur) or ag.stale_edit)
                            and not _gate_admits(st, idx, mode)
                        )
                    if not detected:
                        return "ConflictDetection"
    if mode == "rtxn" and st.intent_phase == "NONE" and not st.crashed:
        if st.notif_owed:
            return "NotificationIntegrity"
        for a_idx, f_idx in st.notified_since_refresh:
            if (
                st.agents[a_idx].state in ("ACTIVE", "VALIDATED")
                and (a_idx, f_idx) not in st.notif_pending
            ):
                return "NotificationIntegrity"
    return None


def _agent_transitions(
    st: ProtocolState,
    idx: int,
    mode: str,
    max_commits: int,
    allow_unreread_semantic_drift: bool,
) -> List[Tuple[str, ProtocolState]]:
    out: List[Tuple[str, ProtocolState]] = []
    ag = st.agents[idx]
    num_files = len(st.main_snap)
    zeros = tuple(0 for _ in range(num_files))

    if (
        ag.state == "IDLE"
        and st.commit_seq < max_commits
        and st.intent_phase == "NONE"
        and not st.crashed
    ):
        upd = AgentView(
            state="ACTIVE",
            ws_snap=st.main_snap,
            view_reads=zeros,
            read_set=zeros,
            write_base=zeros,
            true_deps=zeros,
        )
        out.append((f"Begin(A{idx + 1})", replace(st, agents=_set_agent(st.agents, idx, upd))))

    if ag.state in ("ACTIVE", "REPAIR"):
        for f_idx in range(num_files):
            if ag.view_reads[f_idx] == 0:
                ver = ag.ws_snap[f_idx]
                vr = _set_tuple(ag.view_reads, f_idx, ver)
                rs = _set_tuple(ag.read_set, f_idx, ver) if mode == "rtxn" else ag.read_set
                upd = replace(ag, view_reads=vr, read_set=rs)
                out.append(
                    (
                        f"ReadFile(A{idx + 1},F{f_idx + 1})",
                        replace(st, agents=_set_agent(st.agents, idx, upd)),
                    )
                )

    if ag.state == "ACTIVE":
        for f_idx in range(num_files):
            if ag.write_base[f_idx] == 0:
                wb = _set_tuple(ag.write_base, f_idx, ag.ws_snap[f_idx])
                td = tuple(
                    vr if vr != 0 else old for vr, old in zip(ag.view_reads, ag.true_deps)
                )
                upd = replace(ag, write_base=wb, true_deps=td)
                out.append(
                    (
                        f"WriteFile(A{idx + 1},F{f_idx + 1})",
                        replace(st, agents=_set_agent(st.agents, idx, upd)),
                    )
                )

    if ag.state == "ACTIVE" and _has_writes(ag):
        can_val = (
            _write_bases_match(ag, st.main_snap)
            if mode == "git"
            else (
                not ag.stale_edit
                and _read_set_matches(ag, st.main_snap)
                and _write_bases_match(ag, st.main_snap)
            )
        )
        if can_val:
            upd = replace(ag, state="VALIDATED")
            out.append(
                (
                    f"ValidateLockFree(A{idx + 1})",
                    replace(st, agents=_set_agent(st.agents, idx, upd)),
                )
            )

    if mode == "rtxn":
        out.extend(
            _rtxn_repair_transitions(st, idx, allow_unreread_semantic_drift)
        )
    else:
        out.extend(_git_commit_transitions(st, idx, max_commits))
    return out


def _git_commit_transitions(
    st: ProtocolState, idx: int, max_commits: int
) -> List[Tuple[str, ProtocolState]]:
    out: List[Tuple[str, ProtocolState]] = []
    ag = st.agents[idx]
    if ag.state not in ("ACTIVE", "VALIDATED") or not _has_writes(ag):
        return out
    if _write_bases_match(ag, st.main_snap) and st.commit_seq < max_commits:
        new_ver = st.commit_seq + 2
        next_snap = tuple(
            new_ver if wb != 0 else cur for wb, cur in zip(ag.write_base, st.main_snap)
        )
        bad = _has_ground_truth_stale(ag, st.main_snap)
        upd = replace(ag, state="COMMITTED")
        out.append(
            (
                f"GitMergeCommit(A{idx + 1})",
                replace(
                    st,
                    main_snap=next_snap,
                    commit_seq=st.commit_seq + 1,
                    snap_history=(*st.snap_history, next_snap),
                    agents=_set_agent(st.agents, idx, upd),
                    stale_commit=st.stale_commit or bad,
                ),
            )
        )
    elif not _write_bases_match(ag, st.main_snap):
        upd = replace(ag, state="ABORTED")
        out.append(
            (
                f"GitMergeConflictAbort(A{idx + 1})",
                replace(st, agents=_set_agent(st.agents, idx, upd)),
            )
        )
    return out


def _rtxn_repair_transitions(
    st: ProtocolState, idx: int, allow_unreread_semantic_drift: bool
) -> List[Tuple[str, ProtocolState]]:
    out: List[Tuple[str, ProtocolState]] = []
    ag = st.agents[idx]
    num_files = len(st.main_snap)
    zeros = tuple(0 for _ in range(num_files))

    for f_idx in range(num_files):
        if (idx, f_idx) in st.notif_pending and ag.state in ("ACTIVE", "VALIDATED", "REPAIR"):
            upd = replace(ag, state="REPAIR", refreshed=False)
            out.append(
                (
                    f"DeliverNotification(A{idx + 1},F{f_idx + 1})",
                    replace(
                        st,
                        agents=_set_agent(st.agents, idx, upd),
                        notif_pending=st.notif_pending - {(idx, f_idx)},
                    ),
                )
            )

    if (
        st.intent_phase == "NONE"
        and not st.crashed
        and ag.state in ("ACTIVE", "VALIDATED")
        and _has_writes(ag)
        and not _gate_admits(st, idx, "rtxn")
    ):
        upd = replace(ag, state="REPAIR", refreshed=False)
        cleared = frozenset(item for item in st.notif_pending if item[0] != idx)
        out.append(
            (
                f"RejectStaleAtGate(A{idx + 1})",
                replace(st, agents=_set_agent(st.agents, idx, upd), notif_pending=cleared),
            )
        )

    if (
        st.intent_phase == "NONE"
        and not st.crashed
        and ag.state == "REPAIR"
        and ag.ws_snap != st.main_snap
        and _write_bases_match(ag, st.main_snap)
    ):
        dep_changed = any(
            td != 0 and td != cur for td, cur in zip(ag.true_deps, st.main_snap)
        )
        kept = tuple(
            cur if (vr != 0 and vr == cur) else 0
            for vr, cur in zip(ag.view_reads, st.main_snap)
        )
        upd = replace(
            ag,
            ws_snap=st.main_snap,
            view_reads=kept,
            read_set=kept,
            stale_edit=ag.stale_edit or dep_changed,
            refreshed=True,
        )
        np_clean = frozenset(item for item in st.notif_pending if item[0] != idx)
        ns_clean = frozenset(item for item in st.notified_since_refresh if item[0] != idx)
        out.append(
            (
                f"RefreshSnapshot(A{idx + 1})",
                replace(
                    st,
                    agents=_set_agent(st.agents, idx, upd),
                    notif_pending=np_clean,
                    notified_since_refresh=ns_clean,
                ),
            )
        )

    if ag.state == "REPAIR" and ag.refreshed and _has_writes(ag):
        reread_ok = all(
            td == 0 or vr == ws
            for td, vr, ws in zip(ag.true_deps, ag.view_reads, ag.ws_snap)
        )
        wb_ok = all(wb == 0 or wb == ws for wb, ws in zip(ag.write_base, ag.ws_snap))
        if (reread_ok or allow_unreread_semantic_drift) and wb_ok:
            keep_stale = allow_unreread_semantic_drift and not reread_ok
            new_deps = ag.true_deps if keep_stale else ag.view_reads
            upd = replace(
                ag,
                true_deps=new_deps,
                stale_edit=False,
                refreshed=False,
                state="ACTIVE",
            )
            out.append(
                (f"RepairWrite(A{idx + 1})", replace(st, agents=_set_agent(st.agents, idx, upd)))
            )

    if st.intent_phase == "NONE" and not st.crashed and ag.state == "REPAIR":
        upd = AgentView(
            state="ACTIVE",
            ws_snap=st.main_snap,
            view_reads=zeros,
            read_set=zeros,
            write_base=zeros,
            true_deps=zeros,
        )
        np_clean = frozenset(item for item in st.notif_pending if item[0] != idx)
        ns_clean = frozenset(item for item in st.notified_since_refresh if item[0] != idx)
        out.append(
            (
                f"AbortRestart(A{idx + 1})",
                replace(
                    st,
                    agents=_set_agent(st.agents, idx, upd),
                    notif_pending=np_clean,
                    notified_since_refresh=ns_clean,
                ),
            )
        )
    return out


def _coordinator_transitions(
    st: ProtocolState, max_commits: int, enable_crash: bool
) -> List[Tuple[str, ProtocolState]]:
    out: List[Tuple[str, ProtocolState]] = []
    for idx, ag in enumerate(st.agents):
        if (
            st.commit_seq < max_commits
            and ag.state == "VALIDATED"
            and _gate_admits(st, idx, "rtxn")
        ):
            new_ver = st.commit_seq + 2
            next_snap = tuple(
                new_ver if wb != 0 else cur for wb, cur in zip(ag.write_base, st.main_snap)
            )
            owed = frozenset(
                (b_idx, f_idx)
                for b_idx, b_ag in enumerate(st.agents)
                if b_idx != idx and b_ag.state in ("ACTIVE", "VALIDATED", "REPAIR")
                for f_idx, nxt in enumerate(next_snap)
                if b_ag.read_set[f_idx] != 0 and b_ag.read_set[f_idx] != nxt
            )
            out.append(
                (
                    f"PrepareIntent(A{idx + 1})",
                    replace(
                        st,
                        intent_phase="PREPARED",
                        intent_agent=idx,
                        intent_snap=next_snap,
                        notif_owed=owed,
                    ),
                )
            )

    if not st.crashed and st.intent_phase == "PREPARED":
        ag = st.agents[st.intent_agent]
        bad = _has_ground_truth_stale(ag, st.main_snap)
        out.append(
            (
                "ExecuteRefCAS",
                replace(
                    st,
                    main_snap=st.intent_snap,
                    commit_seq=st.commit_seq + 1,
                    snap_history=(*st.snap_history, st.intent_snap),
                    intent_phase="CAS_DONE",
                    stale_commit=st.stale_commit or bad,
                ),
            )
        )

    if not st.crashed and st.intent_phase == "CAS_DONE":
        a_idx = st.intent_agent
        upd = replace(st.agents[a_idx], state="COMMITTED")
        np_next = (
            frozenset(item for item in st.notif_pending if item[0] != a_idx) | st.notif_owed
        )
        ns_next = (
            frozenset(item for item in st.notified_since_refresh if item[0] != a_idx)
            | st.notif_owed
        )
        init_snap = tuple(1 for _ in st.main_snap)
        out.append(
            (
                "FinalizePublish",
                replace(
                    st,
                    agents=_set_agent(st.agents, a_idx, upd),
                    notif_pending=np_next,
                    notified_since_refresh=ns_next,
                    notif_owed=frozenset(),
                    intent_phase="NONE",
                    intent_agent=-1,
                    intent_snap=init_snap,
                ),
            )
        )

    if enable_crash and not st.crashed and st.intent_phase in ("PREPARED", "CAS_DONE"):
        out.append(("CoordinatorCrash", replace(st, crashed=True)))

    if st.crashed:
        a_idx = st.intent_agent
        init_snap = tuple(1 for _ in st.main_snap)
        if st.intent_phase == "PREPARED":
            upd = replace(st.agents[a_idx], state="ACTIVE")
            out.append(
                (
                    "CoordinatorRecover",
                    replace(
                        st,
                        agents=_set_agent(st.agents, a_idx, upd),
                        intent_phase="NONE",
                        intent_agent=-1,
                        intent_snap=init_snap,
                        notif_owed=frozenset(),
                        crashed=False,
                    ),
                )
            )
        else:
            upd = replace(st.agents[a_idx], state="COMMITTED")
            np_next = (
                frozenset(item for item in st.notif_pending if item[0] != a_idx)
                | st.notif_owed
            )
            ns_next = (
                frozenset(item for item in st.notified_since_refresh if item[0] != a_idx)
                | st.notif_owed
            )
            out.append(
                (
                    "CoordinatorRecover",
                    replace(
                        st,
                        agents=_set_agent(st.agents, a_idx, upd),
                        notif_pending=np_next,
                        notified_since_refresh=ns_next,
                        notif_owed=frozenset(),
                        intent_phase="NONE",
                        intent_agent=-1,
                        intent_snap=init_snap,
                        crashed=False,
                    ),
                )
            )
    return out


def next_states(
    st: ProtocolState,
    mode: str,
    max_commits: int,
    enable_crash: bool = False,
    allow_unreread_semantic_drift: bool = False,
) -> List[Tuple[str, ProtocolState]]:
    _validate_mode(mode)
    steps: List[Tuple[str, ProtocolState]] = []
    for idx in range(len(st.agents)):
        steps.extend(
            _agent_transitions(st, idx, mode, max_commits, allow_unreread_semantic_drift)
        )
    if mode == "rtxn":
        steps.extend(_coordinator_transitions(st, max_commits, enable_crash))
    return steps


def explore_reference_model(
    mode: str,
    num_agents: int = 2,
    num_files: int = 2,
    max_commits: int = 2,
    enable_crash: bool = False,
    check_conflict: bool = True,
    allow_unreread_semantic_drift: bool = False,
) -> BfsResult:
    _validate_mode(mode)
    start = initial_state(num_agents=num_agents, num_files=num_files)
    first_err = check_invariants(start, mode, check_conflict=check_conflict)
    if first_err is not None:
        return BfsResult(distinct_states=1, violated_invariant=first_err, trace=())

    visited: Set[ProtocolState] = {start}
    parent: Dict[ProtocolState, Tuple[Optional[ProtocolState], str]] = {start: (None, "")}
    queue: deque[ProtocolState] = deque([start])

    def _reconstruct(target: ProtocolState) -> Tuple[str, ...]:
        path: List[str] = []
        node: Optional[ProtocolState] = target
        while node is not None:
            prev, act = parent[node]
            if act:
                path.append(act)
            node = prev
        path.reverse()
        return tuple(path)

    while queue:
        cur = queue.popleft()
        outgoing = next_states(
            cur,
            mode=mode,
            max_commits=max_commits,
            enable_crash=enable_crash,
            allow_unreread_semantic_drift=allow_unreread_semantic_drift,
        )
        if not outgoing and not _is_terminated(cur, max_commits):
            return BfsResult(
                distinct_states=len(visited),
                violated_invariant="Deadlock",
                trace=_reconstruct(cur),
            )
        for action, nxt in outgoing:
            if nxt in visited:
                continue
            visited.add(nxt)
            parent[nxt] = (cur, action)
            err = check_invariants(nxt, mode, check_conflict=check_conflict)
            if err is not None:
                return BfsResult(
                    distinct_states=len(visited),
                    violated_invariant=err,
                    trace=_reconstruct(nxt),
                )
            queue.append(nxt)

    return BfsResult(distinct_states=len(visited), violated_invariant=None, trace=())


# ---------------------------------------------------------------------------
# Official TLA+ TLC (v1.8.0) discovery, SHA-256 verification, and execution
# ---------------------------------------------------------------------------


def find_java() -> Optional[str]:
    candidates: List[str] = []
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        candidates.append(os.path.join(java_home, "bin", "java"))
    candidates.extend(
        [
            "/opt/homebrew/opt/openjdk@17/bin/java",
            "/opt/homebrew/opt/openjdk/bin/java",
            "/usr/local/opt/openjdk@17/bin/java",
            "/usr/local/opt/openjdk/bin/java",
        ]
    )
    which_java = shutil.which("java")
    if which_java:
        candidates.append(which_java)

    for exe in candidates:
        if not exe or not os.path.exists(exe):
            continue
        proc = subprocess.run(
            [exe, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode == 0:
            return exe
    return None


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _verify_jar_sha256(path: str) -> None:
    actual = _sha256_file(path)
    if actual != TLA2TOOLS_SHA256:
        raise ValueError(
            f"SHA-256 mismatch for {path}: expected {TLA2TOOLS_SHA256}, got {actual}"
        )


def ensure_tla2tools_jar(
    jar_path: Optional[str] = None, download: bool = False
) -> Optional[str]:
    raw = jar_path if jar_path is not None else (os.environ.get("TLA2TOOLS_JAR") or DEFAULT_JAR)
    target = os.path.abspath(raw)
    if os.path.exists(target):
        _verify_jar_sha256(target)
        return target
    if not download:
        return None
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp_path = f"{target}.tmp.{os.getpid()}"
    logger.info("Downloading official TLA+ tools %s -> %s", TLA2TOOLS_URL, target)
    try:
        with urllib.request.urlopen(TLA2TOOLS_URL, timeout=60) as resp, open(
            tmp_path, "wb"
        ) as out_h:
            shutil.copyfileobj(resp, out_h)
        _verify_jar_sha256(tmp_path)
        os.replace(tmp_path, target)
        return target
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


_INV_ERR_RE = re.compile(r"Error:\s+Invariant\s+(\w+)\s+is\s+violated\.")
_STATES_RE = re.compile(r"(\d+)\s+states generated,\s+(\d+)\s+distinct states found")
_DEPTH_RE = re.compile(r"The depth of the complete state graph search is\s+(\d+)\.")
_TRACE_ACT_RE = re.compile(r"^State\s+\d+:\s+<([^\s>]+)")


def run_tlc_config(java_exe: str, jar_path: str, cfg: ModelConfig) -> TlcOutcome:
    abs_jar = os.path.abspath(jar_path)
    _verify_jar_sha256(abs_jar)
    meta_dir = tempfile.mkdtemp(prefix=f"rtxn-tlc-{cfg.name}-")
    try:
        argv = [
            java_exe,
            "-XX:+UseParallelGC",
            "-cp",
            abs_jar,
            "tlc2.TLC",
            "-noGenerateSpecTE",
            "-workers",
            cfg.workers,
            "-metadir",
            meta_dir,
            "-config",
            cfg.cfg_file,
            "AgentConcurrency.tla",
        ]
        t0 = time.perf_counter()
        proc = subprocess.run(
            argv,
            cwd=FORMAL_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        output = proc.stdout

        inv_match = _INV_ERR_RE.search(output)
        states_matches = _STATES_RE.findall(output)
        depth_match = _DEPTH_RE.search(output)
        trace_acts = tuple(
            m.group(1)
            for line in output.splitlines()
            for m in [_TRACE_ACT_RE.match(line.strip())]
            if m and m.group(1) != "Initial"
        )

        distinct = int(states_matches[-1][1]) if states_matches else 0
        depth = int(depth_match.group(1)) if depth_match else 0

        if "Model checking completed. No error has been found." in output and proc.returncode == 0:
            verdict = "PASS"
            violated = "none"
        elif inv_match is not None:
            verdict = "COUNTEREXAMPLE"
            violated = inv_match.group(1)
        else:
            tail = output[-1200:]
            raise RuntimeError(
                f"Unexpected TLC failure on {cfg.cfg_file} (exit={proc.returncode}):\n{tail}"
            )

        if verdict != cfg.expected_verdict or violated != cfg.expected_violation:
            raise AssertionError(
                f"{cfg.name}: expected ({cfg.expected_verdict}, {cfg.expected_violation}), "
                f"got ({verdict}, {violated})"
            )

        logger.info(
            "TLC %s: verdict=%s violated=%s distinct_states=%d depth=%d (%.1f ms)",
            cfg.name,
            verdict,
            violated,
            distinct,
            depth,
            wall_ms,
        )
        return TlcOutcome(
            config=cfg.name,
            actual_verdict=verdict,
            violated_invariant=violated,
            distinct_states=distinct,
            search_depth=depth,
            wall_ms=wall_ms,
            trace_actions=trace_acts,
        )
    finally:
        shutil.rmtree(meta_dir, ignore_errors=True)


def run_tlc_suite(
    quick: bool = False,
    download_jar: bool = True,
    out_csv: Optional[str] = None,
) -> List[TlcOutcome]:
    java_exe = find_java()
    if java_exe is None:
        raise RuntimeError("No Java runtime found for TLA+ TLC execution")
    jar_path = ensure_tla2tools_jar(download=download_jar)
    if jar_path is None:
        raise RuntimeError(f"Missing {DEFAULT_JAR}; pass download_jar=True or set TLA2TOOLS_JAR")

    selected = MODELS[:3] if quick else MODELS
    outcomes = [run_tlc_config(java_exe, jar_path, cfg) for cfg in selected]

    if out_csv:
        os.makedirs(os.path.dirname(os.path.abspath(out_csv)), exist_ok=True)
        rows: List[Mapping[str, object]] = []
        for cfg, res in zip(selected, outcomes):
            rows.append(
                {
                    "config": cfg.name,
                    "mode": cfg.mode,
                    "agents": cfg.agents,
                    "files": cfg.files,
                    "max_commits": cfg.max_commits,
                    "crash_enabled": cfg.crash_enabled,
                    "expected_verdict": cfg.expected_verdict,
                    "actual_verdict": res.actual_verdict,
                    "violated_invariant": res.violated_invariant,
                    "distinct_states": res.distinct_states,
                    "search_depth": res.search_depth,
                    "wall_ms": res.wall_ms,
                }
            )
        with open(out_csv, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return outcomes


def run_reference_suite() -> None:
    git_commit = explore_reference_model(
        mode="git", num_agents=2, num_files=2, max_commits=2, check_conflict=False
    )
    if git_commit.violated_invariant != "CommitConsistency":
        raise AssertionError(f"Expected CommitConsistency violation in git, got {git_commit}")

    git_conflict = explore_reference_model(
        mode="git", num_agents=2, num_files=2, max_commits=2, check_conflict=True
    )
    if git_conflict.violated_invariant != "ConflictDetection":
        raise AssertionError(f"Expected ConflictDetection violation in git, got {git_conflict}")

    rtxn_ok = explore_reference_model(
        mode="rtxn", num_agents=2, num_files=2, max_commits=3, enable_crash=True
    )
    if rtxn_ok.violated_invariant is not None:
        raise AssertionError(f"Unexpected violation in rtxn reference BFS: {rtxn_ok}")

    logger.info(
        "Reference BFS verified: git CommitConsistency=%s (%d states), "
        "git ConflictDetection=%s (%d states), rtxn PASS (%d distinct states, 0 violations)",
        git_commit.violated_invariant,
        git_commit.distinct_states,
        git_conflict.violated_invariant,
        git_conflict.distinct_states,
        rtxn_ok.distinct_states,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tlc",
        action="store_true",
        help="Run official TLA+ TLC model checker across Baseline and Proposed configs",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Skip the 3-agent 1.6M-state symmetry configuration for fast CI smoke runs",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Do not download tla2tools.jar if absent from build/tla/",
    )
    parser.add_argument("--out", default=None, help="Optional output CSV path for TLC results")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_reference_suite()
    if args.tlc:
        out_path = args.out if args.out is not None else (None if args.quick else DEFAULT_OUT)
        run_tlc_suite(
            quick=args.quick,
            download_jar=not args.no_download,
            out_csv=out_path,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
