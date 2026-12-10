# Formal Correctness Validation (`TLA+` / `TLC`)

This directory contains a self-contained `TLA+` specification ([`AgentConcurrency.tla`](AgentConcurrency.tla))
and `TLC` model-checking suite ([`check.py`](check.py)) answering one bounded question:

> **Does `rtxn`'s concurrency-control protocol prevent concurrent agents from committing modifications derived from inconsistent or outdated file views?**

## 1. Two Models

| Model | Config(s) | Concurrency Control Mechanism |
|---|---|---|
| **Baseline (`Mode = "git"`)** | [`BaselineGitCommit.cfg`](BaselineGitCommit.cfg), [`BaselineGitConflict.cfg`](BaselineGitConflict.cfg) | Isolated Git worktrees + three-way merge checking only modified file bases (`writeBase`) |
| **Proposed (`Mode = "rtxn"`)** | [`ProposedRtxn.cfg`](ProposedRtxn.cfg), [`ProposedRtxn3Agents.cfg`](ProposedRtxn3Agents.cfg) | MVCC snapshots + OCC `readSet` validation + asynchronous `Notification` + in-session `Repair` + Split-State 2PC `RefCAS` & crash recovery |

## 2. Verified Safety Invariants

1. **`SnapshotConsistency`**: Every file read within an agent's active view comes from a single committed logical snapshot on `main` (`S_k`), preventing dirty reads and torn multi-file views.
2. **`CommitConsistency`**: No agent can commit modifications when any read dependency (`trueDeps`) or write base (`writeBase`) of its staged edits disagrees with `main` at the commit point.
3. **`ConflictDetection`**: Whenever a settled commit on `main` invalidates a file in another active agent's read dependencies, the protocol recognizes the stale dependency and blocks publication.
4. **`NotificationIntegrity`**: Across two-phase intent preparation, `RefCAS`, and mid-publish coordinator crashes (`CoordinatorCrash` / `CoordinatorRecover`), zero owed invalidation notifications are lost.

## 3. Interleavings Explored Exhaustively by `TLC`

- Two and three concurrent agents executing in parallel (`{A1, A2}` and `{A1, A2, A3}`).
- Cross-file read/write dependencies (`A1` reads `FA@v1` and writes `FB`; `A2` writes and commits `FA@v2`).
- Arbitrarily delayed notifications (`DeliverNotification` decoupled from `FinalizePublish`).
- Concurrent commits racing between lock-free validation (`ValidateLockFree`) and the commit gate (`PrepareIntent` / `RejectStaleAtGate`).
- Repeated conflicts arising mid-repair (`MaxCommits = 3`, advancing `v1 -> v2 -> v3` while an agent refreshes and repairs).
- Mid-publication coordinator crashes before and after `ExecuteRefCAS`, recovered by `CoordinatorRecover`.

## 4. Explicit Scope Boundary

This `TLA+` specification models **file-version lineage and read-dependency consistency**—not LLM reasoning or the semantic correctness of agent-generated prose/code:

- When an agent refreshes to a new snapshot, re-reads every invalidated file, and rewrites its staged edit (`RepairWrite`), `AgentConcurrency.tla` treats the updated dependency stamp as consistent.
- If an agent refreshes its file view (`C2`) yet emits text still influenced by un-erased model context without re-reading or without a failing gate test, version metadata alone cannot inspect natural-language semantics (evaluated empirically via live LLM benchmarks in [`EXPERIMENTS.md`](../EXPERIMENTS.md) and formalized as prefix recertification `RQ1` in the paper).

## 5. Reproducing the `TLC` Results

```bash
# Fast reference BFS + quick 2-agent TLC check (~2 s)
python3 -B -m formal.check --tlc --quick

# Full exhaustive TLC suite including 3-agent symmetry + crash space (~17 s) -> results/formal_verification.csv
make verify
```

| Config | Mode | Agents / Files / MaxCommits | Crash Injection | Distinct States (`TLC`) | Search Depth | Result |
|---|---|:---:|:---:|---:|---:|---|
| `baseline-git-commit` | `git` | `2 / 2 / 2` | No | `1,258` | `8` | **Counterexample** (`CommitConsistency` violated: `A2` reads `FA@v1`, writes `FB`, and merges after `A1` commits `FA@v2`) |
| `baseline-git-conflict` | `git` | `2 / 2 / 2` | No | `171` | `6` | **Counterexample** (`ConflictDetection` violated: stale `FA@v1` read goes undetected) |
| `proposed-rtxn-2a-crash` | `rtxn` | `2 / 2 / 3` | Yes | `49,255` | `19` | **PASS** (`0` violations, `0` deadlocks across `115,205` transitions) |
| `proposed-rtxn-3a-crash` | `rtxn` | `3 / 2 / 2` (symmetry) | Yes | `1,615,159` | `28` | **PASS** (`0` violations, `0` deadlocks across `5,415,106` transitions) |
