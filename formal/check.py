"""Formal verification runner: reference BFS checker and official TLA+ TLC harness.

    python3 -B -m formal.check --tlc --out results/formal_verification.csv

Compares every concurrency-control method in Table 1 inside one unified TLA+ model
(``formal/AgentConcurrency.tla``):
  - ``git``:           Git worktrees + three-way merge
  - ``mq``:            Merge queue (serialized rebase + merge)
  - ``storm``:         Shared workspace + editor write-time check, no commit gate
  - ``claim``:         Upfront file-write claims, blind ref update
  - ``coagent``:       Shared streaming state + launch-order repair
  - ``coagent_wt``:    Worktrees + predetermined launch serialization order
  - ``occ``:           MVCC + OCC backward validation + abort/restart
  - ``ctr``:           MVCC + OCC + commit-time repair (no live notifications)
  - ``rtxn_nointent``: rtxn ablation without durable pre-CAS 2PC intent row
  - ``rtxn``:          Proposed MVCC + OCC + Notification + Repair + Split-State 2PC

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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

logger = logging.getLogger("formal.check")

FORMAL_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(FORMAL_DIR)
SPEC_FILE = os.path.join(FORMAL_DIR, "AgentConcurrency.tla")
DEFAULT_OUT = os.path.join(REPO_ROOT, "results", "formal_verification.csv")
DEFAULT_TRACES_DIR = os.path.join(FORMAL_DIR, "traces")

TLA2TOOLS_VERSION = "v1.7.4"
TLA2TOOLS_URL = f"https://github.com/tlaplus/tlaplus/releases/download/{TLA2TOOLS_VERSION}/tla2tools.jar"
TLA2TOOLS_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
DEFAULT_JAR = os.path.join(
    REPO_ROOT, "build", "tla", f"tla2tools-{TLA2TOOLS_VERSION}.jar"
)

CSV_FIELDS: tuple[str, ...] = (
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


ALL_MODES: frozenset[str] = frozenset(
    {
        "git",
        "mq",
        "storm",
        "claim",
        "coagent",
        "coagent_wt",
        "occ",
        "ctr",
        "rtxn_nointent",
        "rtxn",
    }
)
SHARED_MODES: frozenset[str] = frozenset({"storm", "coagent"})
READ_TRACKED_MODES: frozenset[str] = frozenset(
    {"storm", "coagent", "coagent_wt", "occ", "ctr", "rtxn_nointent", "rtxn"}
)
TWOPC_MODES: frozenset[str] = frozenset({"occ", "ctr", "rtxn_nointent", "rtxn"})
LIVE_NOTIFY_MODES: frozenset[str] = frozenset({"rtxn_nointent", "rtxn"})
REPAIR_MODES: frozenset[str] = frozenset({"coagent_wt", "ctr", "rtxn_nointent", "rtxn"})


MODELS: tuple[ModelConfig, ...] = (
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
        name="baseline-mq-commit",
        cfg_file="BaselineMqCommit.cfg",
        mode="mq",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="CommitConsistency",
        workers="1",
    ),
    ModelConfig(
        name="baseline-mq-tested-safety",
        cfg_file="BaselineMqTestedSafety.cfg",
        mode="mq",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="PASS",
        expected_violation="none",
        workers="auto",
    ),
    ModelConfig(
        name="baseline-storm-snapshot",
        cfg_file="BaselineStormSnapshot.cfg",
        mode="storm",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="SnapshotConsistency",
        workers="1",
    ),
    ModelConfig(
        name="baseline-storm-commit",
        cfg_file="BaselineStormCommit.cfg",
        mode="storm",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="CommitConsistency",
        workers="1",
    ),
    ModelConfig(
        name="baseline-claim-commit",
        cfg_file="BaselineClaimCommit.cfg",
        mode="claim",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="CommitConsistency",
        workers="1",
    ),
    ModelConfig(
        name="baseline-coagent-snapshot",
        cfg_file="BaselineCoAgentSnapshot.cfg",
        mode="coagent",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="SnapshotConsistency",
        workers="1",
    ),
    ModelConfig(
        name="baseline-coagent-order",
        cfg_file="BaselineCoAgentOrder.cfg",
        mode="coagent_wt",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="CommitConsistency",
        workers="1",
    ),
    ModelConfig(
        name="baseline-occ-safety",
        cfg_file="BaselineOccSafety.cfg",
        mode="occ",
        agents=2,
        files=2,
        max_commits=3,
        crash_enabled=0,
        expected_verdict="PASS",
        expected_violation="none",
        workers="auto",
    ),
    ModelConfig(
        name="baseline-occ-notify",
        cfg_file="BaselineOccNotify.cfg",
        mode="occ",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="InFlightNotification",
        workers="1",
    ),
    ModelConfig(
        name="baseline-ctr-safety",
        cfg_file="BaselineCtrSafety.cfg",
        mode="ctr",
        agents=2,
        files=2,
        max_commits=3,
        crash_enabled=0,
        expected_verdict="PASS",
        expected_violation="none",
        workers="auto",
    ),
    ModelConfig(
        name="baseline-ctr-notify",
        cfg_file="BaselineCtrNotify.cfg",
        mode="ctr",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="InFlightNotification",
        workers="1",
    ),
    ModelConfig(
        name="ablation-rtxn-nointent",
        cfg_file="AblationRtxnNoIntent.cfg",
        mode="rtxn_nointent",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=1,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="InFlightNotification",
        workers="1",
    ),
    ModelConfig(
        name="proposed-rtxn-c1-unconditional",
        cfg_file="ProposedRtxnC1Unconditional.cfg",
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
        name="scope-boundary-c2-untested",
        cfg_file="ScopeBoundaryC2IgnoreDiff.cfg",
        mode="rtxn",
        agents=2,
        files=2,
        max_commits=2,
        crash_enabled=0,
        expected_verdict="COUNTEREXAMPLE",
        expected_violation="CommitConsistency",
        workers="1",
    ),
    ModelConfig(
        name="proposed-rtxn-c2-tested",
        cfg_file="ProposedRtxnC2Tested.cfg",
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
        name="proposed-rtxn-3a-c1-unconditional",
        cfg_file="ProposedRtxn3AgentsC1.cfg",
        mode="rtxn",
        agents=3,
        files=2,
        max_commits=2,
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
    trace_actions: tuple[str, ...]
    trace_log: str = ""


# ---------------------------------------------------------------------------
# Immutable pure-Python reference state machine mirroring AgentConcurrency.tla
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentView:
    state: str = "IDLE"
    ws_snap: tuple[int, ...] = (1, 1)
    view_reads: tuple[int, ...] = (0, 0)
    read_set: tuple[int, ...] = (0, 0)
    write_base: tuple[int, ...] = (0, 0)
    write_conflict: tuple[bool, ...] = (False, False)
    true_deps: tuple[int, ...] = (0, 0)
    refreshed: bool = False
    has_refreshed: bool = False
    launch_rank: int = 0


@dataclass(frozen=True)
class ProtocolState:
    main_snap: tuple[int, ...]
    shared_snap: tuple[int, ...]
    commit_seq: int
    snap_history: tuple[tuple[int, ...], ...]
    agents: tuple[AgentView, ...]
    writer_rank: tuple[int, ...] = (0, 0)
    notif_pending: frozenset[tuple[int, int]] = frozenset()
    notif_owed: frozenset[tuple[int, int]] = frozenset()
    notified_since_refresh: frozenset[tuple[int, int]] = frozenset()
    intent_phase: str = "NONE"
    intent_agent: int = -1
    intent_snap: tuple[int, ...] = (1, 1)
    crashed: bool = False
    stale_commit: bool = False
    c1_stale_commit: bool = False


@dataclass(frozen=True)
class BfsResult:
    distinct_states: int
    violated_invariant: str | None
    trace: tuple[str, ...]


def initial_state(num_agents: int = 2, num_files: int = 2) -> ProtocolState:
    init_snap = tuple(1 for _ in range(num_files))
    zeros = tuple(0 for _ in range(num_files))
    falses = tuple(False for _ in range(num_files))
    ag = AgentView(
        ws_snap=init_snap,
        view_reads=zeros,
        read_set=zeros,
        write_base=zeros,
        write_conflict=falses,
        true_deps=zeros,
    )
    return ProtocolState(
        main_snap=init_snap,
        shared_snap=init_snap,
        commit_seq=0,
        snap_history=(init_snap,),
        agents=tuple(ag for _ in range(num_agents)),
        writer_rank=zeros,
        intent_snap=init_snap,
    )


def _set_tuple(items: tuple[int, ...], idx: int, val: int) -> tuple[int, ...]:
    return tuple(val if i == idx else x for i, x in enumerate(items))


def _set_bool_tuple(items: tuple[bool, ...], idx: int, val: bool) -> tuple[bool, ...]:
    return tuple(val if i == idx else x for i, x in enumerate(items))


def _set_agent(
    agents: tuple[AgentView, ...], idx: int, updated: AgentView
) -> tuple[AgentView, ...]:
    return tuple(updated if i == idx else x for i, x in enumerate(agents))


def _has_writes(ag: AgentView) -> bool:
    return any(v != 0 for v in ag.write_base)


def _has_write_conflict(ag: AgentView) -> bool:
    return any(ag.write_conflict)


def _write_bases_match(ag: AgentView, main_snap: tuple[int, ...]) -> bool:
    return all(b == 0 or b == m for b, m in zip(ag.write_base, main_snap))


def _read_set_matches(ag: AgentView, main_snap: tuple[int, ...]) -> bool:
    return all(r == 0 or r == m for r, m in zip(ag.read_set, main_snap))


def _coagent_reads_match_order(st: ProtocolState, ag: AgentView) -> bool:
    return all(
        r == 0 or r == cur or wr > ag.launch_rank
        for r, cur, wr in zip(ag.read_set, st.main_snap, st.writer_rank)
    )


TEST_GATED_MODES: frozenset[str] = frozenset(
    {"mq", "occ", "ctr", "rtxn_nointent", "rtxn"}
)


def _passes_test_gate(
    st: ProtocolState, idx: int, mode: str, test_covers_stale_dep: bool
) -> bool:
    if mode in TEST_GATED_MODES and test_covers_stale_dep:
        return not _has_ground_truth_stale(st.agents[idx], st.main_snap)
    return True


def _gate_admits(
    st: ProtocolState, idx: int, mode: str, test_covers_stale_dep: bool = False
) -> bool:
    if not _passes_test_gate(st, idx, mode, test_covers_stale_dep):
        return False
    ag = st.agents[idx]
    if mode in ("git", "mq", "claim"):
        return _write_bases_match(ag, st.main_snap)
    if mode in SHARED_MODES:
        return True
    if mode == "coagent_wt":
        return (
            _coagent_reads_match_order(st, ag)
            and _write_bases_match(ag, st.main_snap)
            and not _has_write_conflict(ag)
        )
    return (
        st.intent_phase == "NONE"
        and not st.crashed
        and _read_set_matches(ag, st.main_snap)
        and _write_bases_match(ag, st.main_snap)
        and not _has_write_conflict(ag)
    )


def _has_ground_truth_stale(ag: AgentView, main_snap: tuple[int, ...]) -> bool:
    for dep, wb, wc, cur in zip(
        ag.true_deps, ag.write_base, ag.write_conflict, main_snap
    ):
        if (dep != 0 and dep != cur) or (wb != 0 and wb != cur) or wc:
            return True
    return False


def _invalidated_readers(
    st: ProtocolState, writer_idx: int, next_snap: tuple[int, ...]
) -> frozenset[tuple[int, int]]:
    return frozenset(
        (b_idx, f_idx)
        for b_idx, b_ag in enumerate(st.agents)
        if b_idx != writer_idx and b_ag.state in ("ACTIVE", "VALIDATED", "REPAIR")
        for f_idx, nxt in enumerate(next_snap)
        if b_ag.view_reads[f_idx] != 0 and b_ag.view_reads[f_idx] != nxt
    )


def _validate_mode(mode: str) -> None:
    if mode not in ALL_MODES:
        raise ValueError(f"Unsupported mode: {mode!r}")


def _is_terminated(st: ProtocolState, mode: str, max_commits: int) -> bool:
    if st.intent_phase != "NONE" or st.crashed:
        return False
    if st.commit_seq == max_commits:
        return True
    if all(ag.state in ("COMMITTED", "ABORTED") for ag in st.agents):
        return True
    if mode == "claim":
        num_files = len(st.main_snap)
        return all(
            ag.state in ("COMMITTED", "ABORTED")
            or (
                not _has_writes(ag)
                and all(
                    any(
                        b_idx != a_idx
                        and b_ag.state in ("ACTIVE", "VALIDATED", "REPAIR")
                        and b_ag.write_base[f_idx] != 0
                        for b_idx, b_ag in enumerate(st.agents)
                    )
                    for f_idx in range(num_files)
                )
            )
            for a_idx, ag in enumerate(st.agents)
        )
    return False


def _protocol_detects_conflict(
    st: ProtocolState,
    idx: int,
    f_idx: int,
    mode: str,
    test_covers_stale_dep: bool = False,
    allow_unreread_semantic_drift: bool = False,
) -> bool:
    ag = st.agents[idx]
    cur = st.main_snap[f_idx]
    wb = ag.write_base[f_idx]
    rs = ag.read_set[f_idx]
    if mode in ("git", "mq", "claim"):
        return (wb != 0 and wb != cur) or (
            mode == "mq"
            and test_covers_stale_dep
            and not _passes_test_gate(st, idx, mode, test_covers_stale_dep)
        )
    if mode in SHARED_MODES:
        return False
    if mode == "coagent_wt":
        ord_stale = rs != 0 and rs != cur and st.writer_rank[f_idx] <= ag.launch_rank
        return (
            ord_stale or (wb != 0 and wb != cur) or _has_write_conflict(ag)
        ) and not _gate_admits(st, idx, mode, test_covers_stale_dep)
    if not allow_unreread_semantic_drift and ag.refreshed:
        return True
    test_caught = test_covers_stale_dep and not _passes_test_gate(
        st, idx, mode, test_covers_stale_dep
    )
    return (
        (rs != 0 and rs != cur)
        or (wb != 0 and wb != cur)
        or _has_write_conflict(ag)
        or test_caught
    ) and (not _gate_admits(st, idx, mode, test_covers_stale_dep))


def check_invariants(
    st: ProtocolState,
    mode: str,
    check_snapshot: bool = True,
    check_commit: bool = True,
    check_c1_only: bool = False,
    check_conflict: bool = True,
    check_inflight_notify: bool = False,
    test_covers_stale_dep: bool = False,
    allow_unreread_semantic_drift: bool = False,
) -> str | None:
    _validate_mode(mode)
    if check_snapshot:
        for ag in st.agents:
            if ag.state in ("ACTIVE", "VALIDATED", "REPAIR"):
                if ag.ws_snap not in st.snap_history:
                    return "SnapshotConsistency"
                for vr, ws in zip(ag.view_reads, ag.ws_snap):
                    if vr != 0 and vr != ws:
                        return "SnapshotConsistency"
    if check_c1_only:
        if st.c1_stale_commit:
            return "C1CommitConsistency"
    elif check_commit and st.stale_commit:
        return "CommitConsistency"
    if check_conflict and st.intent_phase == "NONE" and not st.crashed:
        for idx, ag in enumerate(st.agents):
            if ag.state not in ("ACTIVE", "VALIDATED", "REPAIR"):
                continue
            for f_idx, cur in enumerate(st.main_snap):
                vr = ag.view_reads[f_idx]
                td = ag.true_deps[f_idx]
                if ((vr != 0 and vr != cur) or (td != 0 and td != cur)) and (
                    not _protocol_detects_conflict(
                        st,
                        idx,
                        f_idx,
                        mode,
                        test_covers_stale_dep,
                        allow_unreread_semantic_drift,
                    )
                ):
                    return "ConflictDetection"
    if st.intent_phase == "NONE" and not st.crashed:
        if mode in LIVE_NOTIFY_MODES and st.notif_owed:
            return "NotificationIntegrity"
        if check_inflight_notify or mode in LIVE_NOTIFY_MODES:
            inv_name = (
                "InFlightNotification"
                if check_inflight_notify
                else "NotificationIntegrity"
            )
            for a_idx, f_idx in st.notified_since_refresh:
                if (
                    st.agents[a_idx].state in ("ACTIVE", "VALIDATED")
                    and (a_idx, f_idx) not in st.notif_pending
                ):
                    return inv_name
    return None


def _subsets(indices: list[int]) -> list[frozenset[int]]:
    res: list[frozenset[int]] = [frozenset()]
    for item in indices:
        res.extend(s | {item} for s in list(res))
    return res


def _agent_transitions(
    st: ProtocolState,
    idx: int,
    mode: str,
    max_commits: int,
    allow_unreread_semantic_drift: bool,
    test_covers_stale_dep: bool,
) -> list[tuple[str, ProtocolState]]:
    out: list[tuple[str, ProtocolState]] = []
    ag = st.agents[idx]
    num_files = len(st.main_snap)
    zeros = tuple(0 for _ in range(num_files))
    falses = tuple(False for _ in range(num_files))
    dirty_ver = max_commits + 2

    if (
        ag.state == "IDLE"
        and st.commit_seq < max_commits
        and st.intent_phase == "NONE"
        and not st.crashed
    ):
        rank = (
            1 + sum(1 for other in st.agents if other.launch_rank != 0)
            if mode == "coagent_wt"
            else 0
        )
        upd = AgentView(
            state="ACTIVE",
            ws_snap=st.main_snap,
            view_reads=zeros,
            read_set=zeros,
            write_base=zeros,
            write_conflict=falses,
            true_deps=zeros,
            launch_rank=rank,
        )
        out.append(
            (f"Begin(A{idx + 1})", replace(st, agents=_set_agent(st.agents, idx, upd)))
        )

    if ag.state in ("ACTIVE", "REPAIR"):
        for f_idx in range(num_files):
            if ag.view_reads[f_idx] == 0:
                ver = (
                    st.shared_snap[f_idx] if mode in SHARED_MODES else ag.ws_snap[f_idx]
                )
                vr = _set_tuple(ag.view_reads, f_idx, ver)
                rs = (
                    _set_tuple(ag.read_set, f_idx, ver)
                    if mode in READ_TRACKED_MODES
                    else ag.read_set
                )
                upd = replace(ag, view_reads=vr, read_set=rs)
                out.append(
                    (
                        f"ReadFile(A{idx + 1},F{f_idx + 1})",
                        replace(st, agents=_set_agent(st.agents, idx, upd)),
                    )
                )

    if (
        mode == "storm"
        and ag.state == "ACTIVE"
        and any(r != 0 and r != cur for r, cur in zip(ag.read_set, st.shared_snap))
    ):
        upd = replace(ag, state="ABORTED")
        out.append(
            (
                f"StormRejectWrite(A{idx + 1})",
                replace(st, agents=_set_agent(st.agents, idx, upd)),
            )
        )

    if ag.state == "ACTIVE":
        storm_ok = mode != "storm" or all(
            r == 0 or r == cur for r, cur in zip(ag.read_set, st.shared_snap)
        )
        if storm_ok:
            for f_idx in range(num_files):
                if ag.write_base[f_idx] != 0:
                    continue
                if mode == "claim" and any(
                    b_idx != idx
                    and b_ag.state in ("ACTIVE", "VALIDATED", "REPAIR")
                    and b_ag.write_base[f_idx] != 0
                    for b_idx, b_ag in enumerate(st.agents)
                ):
                    continue
                base_ver = (
                    st.main_snap[f_idx] if mode in SHARED_MODES else ag.ws_snap[f_idx]
                )
                wb = _set_tuple(ag.write_base, f_idx, base_ver)
                wc = _set_bool_tuple(ag.write_conflict, f_idx, False)
                td = tuple(
                    vr if vr != 0 else old
                    for vr, old in zip(ag.view_reads, ag.true_deps)
                )
                sh_next = (
                    _set_tuple(st.shared_snap, f_idx, dirty_ver)
                    if mode in SHARED_MODES
                    else st.shared_snap
                )
                upd = replace(ag, write_base=wb, write_conflict=wc, true_deps=td)
                out.append(
                    (
                        f"WriteFile(A{idx + 1},F{f_idx + 1})",
                        replace(
                            st,
                            shared_snap=sh_next,
                            agents=_set_agent(st.agents, idx, upd),
                        ),
                    )
                )

    coop_ok = allow_unreread_semantic_drift or not ag.refreshed
    if ag.state == "ACTIVE" and coop_ok and _has_writes(ag):
        test_ok = _passes_test_gate(st, idx, mode, test_covers_stale_dep)
        if mode in ("git", "mq", "claim"):
            can_val = test_ok and _write_bases_match(ag, st.main_snap)
        elif mode in SHARED_MODES:
            can_val = test_ok
        elif mode == "coagent_wt":
            can_val = (
                test_ok
                and _coagent_reads_match_order(st, ag)
                and _write_bases_match(ag, st.main_snap)
                and not _has_write_conflict(ag)
            )
        else:
            can_val = (
                test_ok
                and _read_set_matches(ag, st.main_snap)
                and _write_bases_match(ag, st.main_snap)
                and not _has_write_conflict(ag)
            )
        if can_val:
            upd = replace(ag, state="VALIDATED")
            out.append(
                (
                    f"ValidateLockFree(A{idx + 1})",
                    replace(st, agents=_set_agent(st.agents, idx, upd)),
                )
            )

    if mode in (TWOPC_MODES | {"coagent_wt", "mq"}):
        out.extend(
            _repair_transitions(
                st, idx, mode, allow_unreread_semantic_drift, test_covers_stale_dep
            )
        )
    if mode not in TWOPC_MODES:
        out.extend(
            _baseline_commit_transitions(
                st, idx, mode, max_commits, test_covers_stale_dep
            )
        )
    return out


def _baseline_commit_transitions(
    st: ProtocolState,
    idx: int,
    mode: str,
    max_commits: int,
    test_covers_stale_dep: bool,
) -> list[tuple[str, ProtocolState]]:
    out: list[tuple[str, ProtocolState]] = []
    ag = st.agents[idx]
    if ag.state not in ("ACTIVE", "VALIDATED") or not _has_writes(ag):
        return out
    if (
        _gate_admits(st, idx, mode, test_covers_stale_dep)
        and st.commit_seq < max_commits
    ):
        new_ver = st.commit_seq + 2
        next_snap = tuple(
            new_ver if wb != 0 else cur for wb, cur in zip(ag.write_base, st.main_snap)
        )
        sh_next = (
            tuple(
                new_ver if wb != 0 else cur
                for wb, cur in zip(ag.write_base, st.shared_snap)
            )
            if mode in SHARED_MODES
            else st.shared_snap
        )
        wr_next = (
            tuple(
                ag.launch_rank if wb != 0 else wr
                for wb, wr in zip(ag.write_base, st.writer_rank)
            )
            if mode == "coagent_wt"
            else st.writer_rank
        )
        owed = _invalidated_readers(st, idx, next_snap)
        ns_next = (
            frozenset(item for item in st.notified_since_refresh if item[0] != idx)
            | owed
        )
        bad = _has_ground_truth_stale(ag, st.main_snap)
        c1_bad = (not ag.has_refreshed) and bad
        upd = replace(ag, state="COMMITTED")
        out.append(
            (
                f"BaselineCommit(A{idx + 1})",
                replace(
                    st,
                    main_snap=next_snap,
                    shared_snap=sh_next,
                    writer_rank=wr_next,
                    commit_seq=st.commit_seq + 1,
                    snap_history=(*st.snap_history, next_snap),
                    agents=_set_agent(st.agents, idx, upd),
                    notified_since_refresh=ns_next,
                    stale_commit=st.stale_commit or bad,
                    c1_stale_commit=st.c1_stale_commit or c1_bad,
                ),
            )
        )
    if mode in ("git", "mq", "claim") and not _write_bases_match(ag, st.main_snap):
        upd = replace(ag, state="ABORTED")
        out.append(
            (
                f"BaselineConflictAbort(A{idx + 1})",
                replace(st, agents=_set_agent(st.agents, idx, upd)),
            )
        )
    return out


def _repair_transitions(
    st: ProtocolState,
    idx: int,
    mode: str,
    allow_unreread_semantic_drift: bool,
    test_covers_stale_dep: bool,
) -> list[tuple[str, ProtocolState]]:
    out: list[tuple[str, ProtocolState]] = []
    ag = st.agents[idx]
    num_files = len(st.main_snap)
    zeros = tuple(0 for _ in range(num_files))

    if mode in LIVE_NOTIFY_MODES:
        for f_idx in range(num_files):
            if (idx, f_idx) in st.notif_pending and ag.state in (
                "ACTIVE",
                "VALIDATED",
                "REPAIR",
            ):
                upd = replace(ag, state="REPAIR", refreshed=False, has_refreshed=True)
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
        and not _gate_admits(st, idx, mode, test_covers_stale_dep)
    ):
        next_st = "ABORTED" if mode == "mq" else "REPAIR"
        upd = replace(ag, state=next_st, refreshed=False)
        cleared = frozenset(item for item in st.notif_pending if item[0] != idx)
        out.append(
            (
                f"RejectStaleAtGate(A{idx + 1})",
                replace(
                    st, agents=_set_agent(st.agents, idx, upd), notif_pending=cleared
                ),
            )
        )

    if (
        mode in REPAIR_MODES
        and st.intent_phase == "NONE"
        and not st.crashed
        and ag.state == "REPAIR"
        and ag.ws_snap != st.main_snap
    ):
        stale_writes = [
            f_i
            for f_i, (wb, cur) in enumerate(zip(ag.write_base, st.main_snap))
            if wb != 0 and wb != cur
        ]
        rebased_reads = tuple(
            cur if vr != 0 else 0 for vr, cur in zip(ag.view_reads, st.main_snap)
        )
        rebased_bases = tuple(
            cur if wb != 0 else 0 for wb, cur in zip(ag.write_base, st.main_snap)
        )
        np_clean = frozenset(item for item in st.notif_pending if item[0] != idx)
        ns_clean = frozenset(
            item for item in st.notified_since_refresh if item[0] != idx
        )
        for c_set in _subsets(stale_writes):
            wc_next = tuple(
                old_c or (f_i in c_set) for f_i, old_c in enumerate(ag.write_conflict)
            )
            upd = replace(
                ag,
                state="ACTIVE",
                ws_snap=st.main_snap,
                view_reads=rebased_reads,
                read_set=rebased_reads,
                write_base=rebased_bases,
                write_conflict=wc_next,
                refreshed=True,
                has_refreshed=True,
            )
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

    if (
        mode in REPAIR_MODES
        and ag.state == "ACTIVE"
        and ag.refreshed
        and _has_writes(ag)
    ):
        reread_ok = all(
            td == 0 or vr == ws
            for td, vr, ws in zip(ag.true_deps, ag.view_reads, ag.ws_snap)
        )
        wb_ok = all(wb == 0 or wb == ws for wb, ws in zip(ag.write_base, ag.ws_snap))
        if reread_ok and wb_ok:
            td_next = tuple(
                vr if vr != 0 else (ws if td != 0 else 0)
                for vr, td, ws in zip(ag.view_reads, ag.true_deps, ag.ws_snap)
            )
            falses = tuple(False for _ in range(num_files))
            upd = replace(
                ag,
                true_deps=td_next,
                write_conflict=falses,
                refreshed=False,
            )
            out.append(
                (
                    f"RepairWrite(A{idx + 1})",
                    replace(st, agents=_set_agent(st.agents, idx, upd)),
                )
            )

    if (
        mode in (TWOPC_MODES | {"coagent_wt"})
        and st.intent_phase == "NONE"
        and not st.crashed
        and (
            ag.state == "REPAIR"
            or (ag.state == "ACTIVE" and (ag.refreshed or _has_write_conflict(ag)))
        )
    ):
        falses = tuple(False for _ in range(num_files))
        upd = AgentView(
            state="ACTIVE",
            ws_snap=st.main_snap,
            view_reads=zeros,
            read_set=zeros,
            write_base=zeros,
            write_conflict=falses,
            true_deps=zeros,
            has_refreshed=False,
            launch_rank=ag.launch_rank,
        )
        np_clean = frozenset(item for item in st.notif_pending if item[0] != idx)
        ns_clean = frozenset(
            item for item in st.notified_since_refresh if item[0] != idx
        )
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
    st: ProtocolState,
    mode: str,
    max_commits: int,
    enable_crash: bool,
    test_covers_stale_dep: bool,
) -> list[tuple[str, ProtocolState]]:
    out: list[tuple[str, ProtocolState]] = []
    for idx, ag in enumerate(st.agents):
        if (
            st.commit_seq < max_commits
            and ag.state == "VALIDATED"
            and _gate_admits(st, idx, mode, test_covers_stale_dep)
        ):
            new_ver = st.commit_seq + 2
            next_snap = tuple(
                new_ver if wb != 0 else cur
                for wb, cur in zip(ag.write_base, st.main_snap)
            )
            owed = _invalidated_readers(st, idx, next_snap)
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
        c1_bad = (not ag.has_refreshed) and bad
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
                    c1_stale_commit=st.c1_stale_commit or c1_bad,
                ),
            )
        )

    if not st.crashed and st.intent_phase == "CAS_DONE":
        a_idx = st.intent_agent
        upd = replace(st.agents[a_idx], state="COMMITTED")
        np_base = frozenset(item for item in st.notif_pending if item[0] != a_idx)
        np_next = (np_base | st.notif_owed) if mode in LIVE_NOTIFY_MODES else np_base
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
            np_base = frozenset(item for item in st.notif_pending if item[0] != a_idx)
            np_next = (np_base | st.notif_owed) if mode == "rtxn" else np_base
            ns_next = (
                frozenset(
                    item for item in st.notified_since_refresh if item[0] != a_idx
                )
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
    test_covers_stale_dep: bool = False,
) -> list[tuple[str, ProtocolState]]:
    _validate_mode(mode)
    steps: list[tuple[str, ProtocolState]] = []
    for idx in range(len(st.agents)):
        steps.extend(
            _agent_transitions(
                st,
                idx,
                mode,
                max_commits,
                allow_unreread_semantic_drift,
                test_covers_stale_dep,
            )
        )
    if mode in TWOPC_MODES:
        steps.extend(
            _coordinator_transitions(
                st, mode, max_commits, enable_crash, test_covers_stale_dep
            )
        )
    return steps


def explore_reference_model(
    mode: str,
    num_agents: int = 2,
    num_files: int = 2,
    max_commits: int = 2,
    enable_crash: bool = False,
    check_snapshot: bool = True,
    check_c1_only: bool = False,
    check_conflict: bool = True,
    check_inflight_notify: bool = False,
    allow_unreread_semantic_drift: bool = False,
    test_covers_stale_dep: bool = False,
) -> BfsResult:
    _validate_mode(mode)
    start = initial_state(num_agents=num_agents, num_files=num_files)
    first_err = check_invariants(
        start,
        mode,
        check_snapshot=check_snapshot,
        check_c1_only=check_c1_only,
        check_conflict=check_conflict,
        check_inflight_notify=check_inflight_notify,
        test_covers_stale_dep=test_covers_stale_dep,
        allow_unreread_semantic_drift=allow_unreread_semantic_drift,
    )
    if first_err is not None:
        return BfsResult(distinct_states=1, violated_invariant=first_err, trace=())

    visited: set[ProtocolState] = {start}
    parent: dict[ProtocolState, tuple[ProtocolState | None, str]] = {start: (None, "")}
    queue: deque[ProtocolState] = deque([start])

    def _reconstruct(target: ProtocolState) -> tuple[str, ...]:
        path: list[str] = []
        node: ProtocolState | None = target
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
            test_covers_stale_dep=test_covers_stale_dep,
        )
        if not outgoing and not _is_terminated(cur, mode, max_commits):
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
            err = check_invariants(
                nxt,
                mode,
                check_snapshot=check_snapshot,
                check_c1_only=check_c1_only,
                check_conflict=check_conflict,
                check_inflight_notify=check_inflight_notify,
                test_covers_stale_dep=test_covers_stale_dep,
                allow_unreread_semantic_drift=allow_unreread_semantic_drift,
            )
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


def find_java() -> str | None:
    candidates: list[str] = []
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
            capture_output=True,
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
    jar_path: str | None = None, download: bool = False
) -> str | None:
    raw = (
        jar_path
        if jar_path is not None
        else (os.environ.get("TLA2TOOLS_JAR") or DEFAULT_JAR)
    )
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
        with (
            urllib.request.urlopen(TLA2TOOLS_URL, timeout=60) as resp,
            open(tmp_path, "wb") as out_h,
        ):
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
_INIT_TS_RE = re.compile(
    r"^(Finished computing initial states:\s+\d+\s+distinct states? generated)\s+at\s+.*$"
)
_STATES_SUMMARY_RE = re.compile(
    r"^\d+\s+states generated,\s+(\d+)\s+distinct states found,.*$"
)
_VOLATILE_PREFIXES: tuple[str, ...] = (
    "Running breadth-first search Model-Checking",
    "Parsing file ",
    "Starting... (",
    "Progress(",
    "Finished in ",
    "The probability that the completeness of the search",
    "based on the actual fingerprints",
    "The average outdegree of the complete state graph",
)


def sanitize_tlc_output(raw_output: str, workers: str = "1") -> str:
    """Normalize TLC stdout into a deterministic, machine-independent trace log."""
    cleaned: list[str] = []
    for raw_line in raw_output.splitlines():
        line = raw_line.rstrip()
        if any(line.startswith(prefix) for prefix in _VOLATILE_PREFIXES):
            continue
        if workers != "1" and line.startswith(
            "The depth of the complete state graph search is "
        ):
            continue
        line = _INIT_TS_RE.sub(r"\1.", line)
        if workers != "1":
            line = _STATES_SUMMARY_RE.sub(r"\1 distinct states found.", line)
        cleaned.append(line)
    body = "\n".join(cleaned).strip()
    return f"{body}\n" if body else ""


def run_tlc_config(java_exe: str, jar_path: str, cfg: ModelConfig) -> TlcOutcome:
    abs_jar = os.path.abspath(jar_path)
    _verify_jar_sha256(abs_jar)
    meta_dir = tempfile.mkdtemp(prefix=f"rtxn-tlc-{cfg.name}-")
    try:
        shutil.copy2(SPEC_FILE, os.path.join(meta_dir, "AgentConcurrency.tla"))
        shutil.copy2(
            os.path.join(FORMAL_DIR, cfg.cfg_file), os.path.join(meta_dir, cfg.cfg_file)
        )
        argv = [
            java_exe,
            f"-Djava.io.tmpdir={meta_dir}",
            "-XX:+UseParallelGC",
            "-cp",
            abs_jar,
            "tlc2.TLC",
            "-fp",
            "1",
            "-seed",
            "1",
            "-checkpoint",
            "0",
            "-workers",
            cfg.workers,
            "-metadir",
            os.path.join(meta_dir, "states"),
            "-config",
            cfg.cfg_file,
            "AgentConcurrency.tla",
        ]
        t0 = time.perf_counter()
        proc = subprocess.run(
            argv,
            cwd=meta_dir,
            capture_output=True,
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

        if (
            "Model checking completed. No error has been found." in output
            and proc.returncode == 0
        ):
            verdict = "PASS"
            violated = "none"
        elif inv_match is not None:
            verdict = "COUNTEREXAMPLE"
            violated = inv_match.group(1)
        else:
            combined = f"{output}\n{proc.stderr}".strip()
            tail = combined[-1200:]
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
            trace_log=sanitize_tlc_output(output, workers=cfg.workers),
        )
    finally:
        shutil.rmtree(meta_dir, ignore_errors=True)


def run_tlc_suite(
    quick: bool = False,
    download_jar: bool = True,
    out_csv: str | None = None,
    traces_dir: str | None = None,
) -> list[TlcOutcome]:
    java_exe = find_java()
    if java_exe is None:
        raise RuntimeError("No Java runtime found for TLA+ TLC execution")
    jar_path = ensure_tla2tools_jar(download=download_jar)
    if jar_path is None:
        raise RuntimeError(
            f"Missing {DEFAULT_JAR}; pass download_jar=True or set TLA2TOOLS_JAR"
        )

    selected = [m for m in MODELS if m.agents < 3] if quick else list(MODELS)
    outcomes = [run_tlc_config(java_exe, jar_path, cfg) for cfg in selected]

    if traces_dir:
        os.makedirs(traces_dir, exist_ok=True)
        for res in outcomes:
            trace_path = os.path.join(traces_dir, f"{res.config}.log")
            with open(trace_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(res.trace_log)

    if out_csv:
        os.makedirs(os.path.dirname(os.path.abspath(out_csv)), exist_ok=True)
        rows: list[Mapping[str, object]] = []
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
    expected_checks = (
        ("git", False, True, False, False, "CommitConsistency"),
        ("git", False, True, True, False, "ConflictDetection"),
        ("mq", False, True, False, False, "CommitConsistency"),
        ("storm", False, True, False, False, "SnapshotConsistency"),
        ("storm", False, False, False, False, "CommitConsistency"),
        ("claim", False, True, False, False, "CommitConsistency"),
        ("coagent", False, True, False, False, "SnapshotConsistency"),
        ("coagent_wt", False, True, False, False, "CommitConsistency"),
        ("occ", False, True, True, False, None),
        ("occ", False, True, True, True, "InFlightNotification"),
        ("ctr", False, True, True, False, None),
        ("ctr", False, True, True, True, "InFlightNotification"),
        ("rtxn_nointent", True, True, True, True, "InFlightNotification"),
        ("rtxn", True, True, True, True, None),
    )
    rtxn_states = 0
    for mode, crash, snap_chk, conf_chk, inf_chk, expected in expected_checks:
        commits = 3 if (expected is None and mode in ("occ", "ctr", "rtxn")) else 2
        res = explore_reference_model(
            mode=mode,
            num_agents=2,
            num_files=2,
            max_commits=commits,
            enable_crash=crash,
            check_snapshot=snap_chk,
            check_conflict=conf_chk,
            check_inflight_notify=inf_chk,
        )
        if res.violated_invariant != expected:
            raise AssertionError(
                f"Mode {mode!r}: expected {expected!r}, got {res.violated_invariant!r} ({res})"
            )
        if mode == "rtxn":
            rtxn_states = res.distinct_states

    logger.info(
        "Reference BFS verified across all 10 modes (14 checks): "
        "every baseline/ablation fails its unguarded invariant, "
        "rtxn PASS (%d distinct states, 0 violations)",
        rtxn_states,
    )


def main(argv: Sequence[str] | None = None) -> int:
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
    parser.add_argument(
        "--out", default=None, help="Optional output CSV path for TLC results"
    )
    parser.add_argument(
        "--traces-dir",
        default=None,
        help="Optional directory to write sanitized per-config TLC trace logs",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    run_reference_suite()
    if args.tlc:
        out_path = (
            args.out if args.out is not None else (None if args.quick else DEFAULT_OUT)
        )
        traces_dir = (
            args.traces_dir
            if args.traces_dir is not None
            else (DEFAULT_TRACES_DIR if (args.out is None and not args.quick) else None)
        )
        run_tlc_suite(
            quick=args.quick,
            download_jar=not args.no_download,
            out_csv=out_path,
            traces_dir=traces_dir,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
