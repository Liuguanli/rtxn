# Formal Correctness Validation (`TLA+` / `TLC`)

This directory contains a self-contained `TLA+` specification ([`AgentConcurrency.tla`](AgentConcurrency.tla))
and `TLC` model-checking suite ([`check.py`](check.py)) answering one bounded question:

> **Does `rtxn`'s concurrency-control protocol prevent concurrent agents from committing modifications derived from inconsistent or outdated file views?**

## 1. Unified models

The original 20 configurations model the default file-version protocol, not
`CheckedOutput` or transitive note inspection. `coagent` and `coagent_wt`
are historical streaming and launch-order abstractions. They are not the
[CoAgent v2 ROCC and MTPO comparison](../bench/README.md#paired-consistency-benchmark).

| Mode | Config(s) | Concurrency Control Mechanism |
|---|---|---|
| `git` | [`BaselineGitCommit.cfg`](BaselineGitCommit.cfg), [`BaselineGitConflict.cfg`](BaselineGitConflict.cfg) | Git worktrees + three-way merge checking only modified file bases (`writeBase`) |
| `mq` | [`BaselineMqCommit.cfg`](BaselineMqCommit.cfg), [`BaselineMqTestedSafety.cfg`](BaselineMqTestedSafety.cfg) | Merge queue: serialized rebase + task merge (tested vs. untested cross-file dependency) |
| `storm` | [`BaselineStormSnapshot.cfg`](BaselineStormSnapshot.cfg), [`BaselineStormCommit.cfg`](BaselineStormCommit.cfg) | Shared single workspace + editor write-time version check, no commit gate |
| `claim` | [`BaselineClaimCommit.cfg`](BaselineClaimCommit.cfg) | Upfront exclusive file-write claims, missing undeclared cross-file reads |
| `coagent` | [`BaselineCoAgentSnapshot.cfg`](BaselineCoAgentSnapshot.cfg) | Shared streaming state with immediate uncommitted writes |
| `coagent_wt` | [`BaselineCoAgentOrder.cfg`](BaselineCoAgentOrder.cfg) | Worktree isolation + predetermined launch serialization order (`rank(A1) < rank(A2)`) |
| `occ` | [`BaselineOccSafety.cfg`](BaselineOccSafety.cfg), [`BaselineOccNotify.cfg`](BaselineOccNotify.cfg) | MVCC snapshots + backward `readSet` validation + abort/restart (no live notices) |
| `ctr` | [`BaselineCtrSafety.cfg`](BaselineCtrSafety.cfg), [`BaselineCtrNotify.cfg`](BaselineCtrNotify.cfg) | MVCC snapshots + backward `readSet` validation + commit-time repair (no live notices) |
| `rtxn_nointent` | [`AblationRtxnNoIntent.cfg`](AblationRtxnNoIntent.cfg) | `rtxn` ablation without durable pre-CAS `publication` intent row under mid-2PC crashes |
| **`rtxn`** | [`ProposedRtxnC1Unconditional.cfg`](ProposedRtxnC1Unconditional.cfg), [`ProposedRtxn3AgentsC1.cfg`](ProposedRtxn3AgentsC1.cfg), [`ProposedRtxnC2Tested.cfg`](ProposedRtxnC2Tested.cfg), [`ProposedRtxn.cfg`](ProposedRtxn.cfg), [`ProposedRtxn3Agents.cfg`](ProposedRtxn3Agents.cfg), [`ScopeBoundaryC2IgnoreDiff.cfg`](ScopeBoundaryC2IgnoreDiff.cfg) | **Proposed MVCC + OCC + live `Notification` + 3-way rebase `Repair` + Split-State 2PC `RefCAS` & recovery** |

## 2. Verified Safety & Liveness-Boundary Invariants

1. **`SnapshotConsistency`**: Every file read within an agent's active view comes from a single committed logical snapshot on `main` (`S_k`), preventing dirty reads and torn multi-file views.
2. **`CommitConsistency`**: No agent can commit modifications when any read dependency (`trueDeps`) or write base (`writeBase`) of its staged edits disagrees with `main` at the commit point.
3. **`ConflictDetection`**: Whenever a settled commit on `main` invalidates a file in another active agent's read dependencies, the protocol recognizes the stale dependency and blocks publication.
4. **`InFlightNotification`**: A settled commit queues a notice for affected active readers on record at intent preparation (at commit in single-step models). This excludes reads first recorded between intent preparation and ref CAS.
5. **`NotificationIntegrity`**: Across two-phase intent preparation, `RefCAS`, and mid-publish coordinator crashes (`CoordinatorCrash` / `CoordinatorRecover`), zero owed invalidation notifications are lost.

## 3. Interleavings Explored Exhaustively by `TLC`

- Two and three concurrent agents executing in parallel (`{A1, A2}` and `{A1, A2, A3}`).
- Cross-file read/write dependencies (`A1` reads `FA@v1` and writes `FB`; `A2` writes and commits `FA@v2`).
- Arbitrarily delayed notifications (`DeliverNotification` decoupled from `FinalizePublish`).
- Concurrent commits racing between lock-free validation (`ValidateLockFree`) and the commit gate (`PrepareIntent` / `RejectStaleAtGate`).
- Repeated conflicts arising mid-repair (`MaxCommits = 3`, advancing `v1 -> v2 -> v3` while an agent refreshes and repairs).
- Mid-publication coordinator crashes before and after `ExecuteRefCAS`, recovered by `CoordinatorRecover` (`AgentConcurrency.tla` conservatively abstracts pre-CAS `PREPARED` crash recovery as clearing `intent` and returning the agent to `ACTIVE` for full re-validation, subsuming the optimistic CAS retry fallback in `rtxn/coordinator.py` when `main` advances).

## 4. Explicit Scope Boundary

This `TLA+` specification models **file-version lineage and read-dependency consistency**—not LLM reasoning or the semantic correctness of agent-generated prose/code:

- When an agent refreshes to a new snapshot, re-reads every invalidated file, and rewrites its staged edit (`RepairWrite`), `AgentConcurrency.tla` treats the updated dependency stamp as consistent.
- `ScopeBoundaryC2IgnoreDiff.cfg` produces a counterexample: the recorded version advances, but the edit still depends on the previous version. The covering-test configuration makes a separate assumption about the application check. Neither result proves that refreshing metadata revises an agent's reasoning.

## 5. Reproducing the `TLC` Results

```bash
# Fast reference BFS + 18-config 2-agent TLC suite (~12 s)
python3 -B -m formal.check --tlc --quick

# Full 20-config exhaustive TLC suite -> results/formal_verification.csv + formal/traces/*.log (~2.5 min)
make verify
```

Sanitized `TLC` stdout and counterexample state traces for all 20 configurations are committed in [`formal/traces/`](traces/).

### Additional matched checks (Vision paper, Table 4)

[`TwoFiles.tla`](TwoFiles.tla) restricts each of two agents to writing one
file and reading the other, with at most two commits. `files` exposes writes
immediately and treats task completion as commit. Both agents cooperate with
repair. No covering test or crash is enabled. The 21 `Pair*.cfg` files vary
only the method and the invariant. They run **separately** from `make verify`.
With Java 17 and the same v1.7.4 jar, for example:

```bash
cd formal
java -XX:+UseParallelGC -cp ../build/tla/tla2tools-v1.7.4.jar tlc2.TLC \
  -fp 1 -seed 1 -checkpoint 0 -workers 1 -config PairFilesSnapshot.cfg TwoFiles.tla
```

Substitute each `Pair*.cfg`. Compare the verdict, invariant, state count and
depth with [`two_files.csv`](../results/section4/two_files.csv). A counterexample
requires a named invariant violation, not just a nonzero exit. A pass means
no counterexample within those bounds.

### Matched refresh checks

In both the [CTR](../logs/section4/checks/refresh-traces/RefreshCtrIgnored.cfg.log#L251-L370)
and [`rtxn`](../logs/section4/checks/refresh-traces/ScopeBoundaryC2IgnoreDiff.cfg.log#L251-L370)
traces, two agents edit the same file. The gate rejects A1 after A2 publishes
`FA@v2` (state 11). A clean rebase advances `readSet` and `writeBase` to v2
but leaves `trueDeps` at v1 (state 12). Without `RepairWrite`, validation,
intent preparation and CAS publish the edit as v3 (states 13–15).
`trueDeps` describes the basis of the edit in the model. It is not a database
field that can reveal what an agent actually used.

The [lower panel of Table 4](../results/section4/refresh.csv) uses
[`AgentConcurrency.tla`](AgentConcurrency.tla), not the disjoint-write restriction
above. Each pair differs only in `Mode`. Both models allow in-place repair.
OCC discards the attempt on a conflict and has no corresponding refresh path.
C1 covers commits before any refresh or diff delivery. C1+C2 covers all commits.
There are two files and at most two commits. The three-agent checks enable
crashes and symmetry reduction. The two-agent checks enable neither.

| Agents | Commit scope | C2 repair | Test | CTR states | `rtxn` states |
|---:|---|---|---|---:|---:|
| 3 | C1 only | Optional | None | 5,353,591 pass | 6,663,469 pass |
| 3 | C1+C2 | Optional | Covering | 4,797,367 pass | 6,032,551 pass |
| 2 | C1+C2 | Optional | None | 29,987 counterexample | 31,750 counterexample |
| 2 | C1+C2 | Optional | Covering | 48,193 pass | 52,333 pass |
| 2 | C1+C2 | Required | None | 43,783 pass | 46,339 pass |

Numbers count distinct states at search completion or the first violation.
They do not count failures or rank methods. `ScopeBoundaryC2IgnoreDiff.cfg`
repeats the original boundary case, not an independent trial.

The last two rows each change **one** assumption from the failing row.
`TestCoversStaleDep = TRUE` assumes a test rejects every stale dependency.
`AllowUncooperativeC2 = FALSE` requires a real repair before revalidation
or discarding the attempt. Acknowledging a diff is not a repair. Neither
assumption proves that a language model revises its reasoning. The separate
[implementation replay](../results/section4/lifecycle_v1.csv) blocks 0/32
stale ratios after ignored diffs by default and 32/32 with a trusted
[single-output rule](../rtxn/README.md#checking-one-deterministic-output).

From the repository root, `make audit-paper` checks the archived settings,
verdicts, distinct states and both witnesses offline. To run all ten checks
again with Java 17, use the existing runner below. It verifies the pinned
v1.7.4 jar (downloads it if missing), runs TLC in temporary directories and
compares its observed verdict, named invariant and state count with each row.
It never overwrites the [archived logs](../logs/section4/checks/refresh-traces/).

```bash
python3 -B - <<'PY'
import csv
from formal import check

java = check.find_java()
if not java:
    raise SystemExit("Java 17 required")
jar = check.ensure_tla2tools_jar(download=True)
with open("results/section4/refresh.csv", encoding="utf-8") as stream:
    for r in csv.DictReader(stream):
        name = r["config"]
        violation = "none" if r["verdict"] == "PASS" else r["invariant"]
        cfg = check.ModelConfig(
            name, name, r["mode"], int(r["agents"]), int(r["files"]),
            int(r["max_commits"]), int(r["crash_enabled"]), r["verdict"],
            violation, r["workers"],
        )
        run = check.run_tlc_config(java, jar, cfg)
        print(name, run.actual_verdict, run.violated_invariant, run.distinct_states)
        if run.distinct_states != int(r["distinct_states"]):
            raise SystemExit(f"State count mismatch: {name}")
PY
```

### Original 20 configurations

| Config | Mode | Agents / Files / MaxCommits | Crash Injection | Distinct States (`TLC`) | Search Depth | Result |
|---|---|:---:|:---:|---:|---:|---|
| `baseline-git-commit` | `git` | `2 / 2 / 2` | No | `1,313` | `8` | **Counterexample** (`CommitConsistency`: `A2` reads `FA@v1`, writes `FB`, merges after `A1` commits `FA@v2`) |
| `baseline-git-conflict` | `git` | `2 / 2 / 2` | No | `171` | `6` | **Counterexample** (`ConflictDetection`: stale `FA@v1` read goes undetected) |
| `baseline-mq-commit` | `mq` | `2 / 2 / 2` | No | `1,313` | `8` | **Counterexample** (`CommitConsistency`: serialized rebase misses untested cross-file stale read) |
| `baseline-mq-tested-safety` | `mq` | `2 / 2 / 2` (`TestCoversStaleDep`) | No | `15,685` | `13` | **PASS** (combined test gate blocks test-covered conflicts; no strawman) |
| `baseline-storm-snapshot` | `storm` | `2 / 2 / 2` | No | `26` | `4` | **Counterexample** (`SnapshotConsistency`: shared workspace exposes uncommitted dirty writes) |
| `baseline-storm-commit` | `storm` | `2 / 2 / 2` | No | `432` | `6` | **Counterexample** (`CommitConsistency`: write-only check lacks commit gate after final edit) |
| `baseline-claim-commit` | `claim` | `2 / 2 / 2` | No | `1,097` | `8` | **Counterexample** (`CommitConsistency`: disjoint file claims miss undeclared cross-file read) |
| `baseline-coagent-snapshot` | `coagent` | `2 / 2 / 2` | No | `26` | `4` | **Counterexample** (`SnapshotConsistency`: streaming shared-state writes expose dirty reads) |
| `baseline-coagent-order` | `coagent_wt` | `2 / 2 / 2` | No | `2,078` | `8` | **Counterexample** (`CommitConsistency`: fixed launch order `A1 < A2` admits stale consumer commit) |
| `baseline-occ-safety` | `occ` | `2 / 2 / 3` | No | `32,533` | `19` | **PASS** (`SnapshotConsistency`, `CommitConsistency`, `ConflictDetection` hold at commit gate) |
| `baseline-occ-notify` | `occ` | `2 / 2 / 2` | No | `1,957` | `9` | **Counterexample** (`InFlightNotification`: no live notification while active; aborts at commit) |
| `baseline-ctr-safety` | `ctr` | `2 / 2 / 3` | No | `43,783` | `22` | **PASS** (`SnapshotConsistency`, `CommitConsistency`, `ConflictDetection` hold at commit gate) |
| `baseline-ctr-notify` | `ctr` | `2 / 2 / 2` | No | `1,957` | `9` | **Counterexample** (`InFlightNotification`: detects staleness only at commit gate) |
| `ablation-rtxn-nointent` | `rtxn_nointent` | `2 / 2 / 2` | Yes | `4,363` | `10` | **Counterexample** (`InFlightNotification`: post-CAS crash drops owed notifications without durable intent) |
| **`proposed-rtxn-c1-unconditional`** | **`rtxn`** | **`2 / 2 / 3` (`AllowUncooperativeC2`)** | **Yes** | **`75,931`** | **`22`** | **PASS** (`C1CommitConsistency` holds unconditionally against diff-ignoring `R5b` C2 agents without tests, including `Q1b` diff-delivery downgrade) |
| `scope-boundary-c2-untested` | `rtxn` | `2 / 2 / 2` (`AllowUncooperativeC2`) | No | `31,750` | `15` | **Counterexample** (`CommitConsistency`: reproduces `forge.py` `R5b` when C2 agent ignores `refresh()` diff without covering tests) |
| **`proposed-rtxn-c2-tested`** | **`rtxn`** | **`2 / 2 / 3` (`AllowUncooperativeC2 + Test`)** | **Yes** | **`72,961`** | **`22`** | **PASS** (covering gate tests + `write_set.conflict=0` block `R5b` diff-ignoring C2 commits) |
| **`proposed-rtxn-2a-crash`** | **`rtxn`** | **`2 / 2 / 3`** | **Yes** | **`64,267`** | **`22`** | **PASS** (all invariants hold with 3-way write rebase, `Q1b` downgrade, and exact `Coordinator._attempt` gate) |
| **`proposed-rtxn-3a-c1-unconditional`** | **`rtxn`** | **`3 / 2 / 2` (`AllowUncooperativeC2`, symmetry)** | **Yes** | **`6,663,469`** | **`31`** | **PASS** (**unconditional `C1CommitConsistency`** across `6.66M` 3-agent states without covering tests) |
| **`proposed-rtxn-3a-crash`** | **`rtxn`** | **`3 / 2 / 2` (`AllowUncooperativeC2 + Test`, symmetry)** | **Yes** | **`6,032,551`** | **`31`** | **PASS** (all 6 invariants hold across `6.03M` 3-agent states, `0` deadlocks) |
