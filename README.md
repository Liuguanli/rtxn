# rtxn: Bolt-On Reactive Transactions for AI Agents

> Artifact for ***Agent Inconsistency Is a Transaction Problem [Vision]*** (PVLDB Vision submission).  
> Python ≥ 3.9 · Git ≥ 2.28 · Zero external runtime dependencies (SQLite built-in; optional PostgreSQL via `psycopg 3`) · [MIT License](LICENSE)

**[Overview](#overview) · [Key Framework](#key-framework) · [Usage](#how-to-use) · [Key Results](#key-results) · [Summary](#summary) · [Outlook](#outlook) · [Full Experiments →](EXPERIMENTS.md)**

---

## Overview

Parallel AI coding sessions and persistent cross-session notes (`AGENTS.md`, `CLAUDE.md`) routinely act on context derived from files that change meanwhile:

* **Concurrent staleness:** Session A updates `data.csv` ($300 → $600) and `results.md`, while Session B reads the old `data.csv` and writes `analysis.md` claiming $300. Because their write sets are disjoint, Git worktrees and merge queues merge both cleanly into a self-contradictory repository.
* **Cross-session staleness:** Session B records a benchmark speedup (`2.1×`) in `AGENTS.md`. Later, Session A fixes the baseline (`1.3×`), yet future sessions auto-load the stale note.

Rather than forcing external repositories into a DBMS or trusting ad-hoc harness files, **`rtxn` bolts a decoupled transactional and view control plane onto uncooperative Git files and stateful agents**, backed by a relational substrate (single-file SQLite locally or cloud PostgreSQL):

| Method | Data | Isolates writes | Catches stale reads | Pushes live diffs | Keeps unaffected work | Gates publication |
|---|---|:---:|:---:|:---:|:---:|:---:|
| Git worktrees | Files | ✓ | ✗ | ✗ | ✗ | ✗ |
| Merge queue | Files | ✓ | ✗ | ✗ | ✗ | ✓ |
| MVCC + OCC | Any | ✓ | ✓ | ✗ | ✗ | ✓ |
| STORM | Files | ✗ | ½ | ½ | ✓ | ✗ |
| Claim Plane | Files | ✓ | ½ | ½ | ✓ | ✓ |
| CoAgent | State | ✗ | ✓ | ✓ | ✓ | ✗ |
| **`rtxn`** | **Files + Notes** | **✓** | **✓** | **✓** | **✓** | **✓** |

<sub>½: STORM checks viewed versions only when the agent writes again via its editor; Claim Plane notifies only pre-declared dependents.</sub>

---

## Key Framework

`rtxn` stores **no project files** in the database—only version lineage (`txn`, `read_set`, `predicate_read`, `write_set`, `notification`, `publication`, `event_log`). Project state remains in Git and repository notes.

```mermaid
flowchart LR
  A["Unmodified Agents<br/>(Copilot CLI, Claude Code)"] -- "Hooks or MCP" --> G["Gateway / Hook Adapter"]
  G -. "Live diffs & sessionStart warnings" .-> A
  G -- "Reads & tentative writes" --> WT["Private Git Worktrees"]
  G -- "Lock-free inserts" --> DB[("Relational Control Plane<br/>SQLite or PostgreSQL")]
  G -- "Commit" --> C["Coordinator"]
  C -- "Delta join & 2PC intent" --> DB
  C -- "Candidate check" --> V["Trusted Validator"]
  C -- "Atomic ref CAS" --> R[("Protected main Branch")]
  R -. "reference-transaction guard" .-> DB
```

| Stage | Protocol Mechanism | Guarantee |
|---|---|---|
| **1. Record** | Gateway or CLI hooks (`postToolUse`) log read blobs, search matches, and write bases without locks (`11–14 ms`). | Non-blocking execution; file/search tool reads cannot be under-reported. |
| **2. Notify** | Publishing `S0 → S1` joins `delta(S0, S1)` against indexed `read_set` and live `txn` rows (`76 ms` over `10k` active txns, sparing `93%` of broadcasts). | Affected in-flight agents receive exact diffs for local repair; `NOTE` holders are flagged. |
| **3. Admit** | Backward value check (`blob` equality on `main`, tolerating `r0 → r1 → r0` restores) + task checks + split-state 2PC (`VALIDATED` DB intent → hook-guarded `git update-ref` CAS → idempotent recovery). | **C1 (unrefreshed commits):** strict fresh reads (P1) and value-equivalent commit-order serializability.<br/>**C2 (refreshed repairs):** rebases onto `main` with diffs; admission relies on gate checks. |
| **4. Pin & Collect** | `rtxn.gc` reclaims finished (`COMMITTED` / `ABORTED`) rows and worktrees while keeping `NOTE` dependencies pinned across partial edits. | `sessionStart` hooks warn future sessions whenever a pinned note's source changes. |

Architecture internals, 7-table SQL schema, and transaction state machine: **[`rtxn/README.md`](rtxn/README.md)**.

---

## How to Use

### 1. Run local verification (no API keys or external packages)

```bash
make test      # 98 unit and end-to-end tests (SQLite, Git plumbing, recovery, notes, cross-file)
make example   # End-to-end multi-agent code example across 6 modes (27 checked assertions)
make stress    # Successive invalidation, bad repair, and mid-CAS crash recovery (37 checks)
make check     # Full CI suite (~2 min)
```

### 2. Attach to an unmodified coding CLI

Drop `.github/hooks/rtxn.json` into an agent worktree (full config in [`rtxn/README.md`](rtxn/README.md#attaching-via-product-hooks-github-copilot-cli)), or generate an MCP profile:

| Integration | Agent Experience | Command / Entry Point |
|---|---|---|
| **CLI Hooks + Worktrees** *(recommended)* | Stock Copilot CLI tools; zero prompt changes; full isolation + `sessionStart` note diffs | `python3 -m rtxn.hooks start\|post\|stop` |
| **CLI Hooks + Shared Directory** | Stock tools in one shared folder (no worktrees; write-scan + stop gate) | `python3 -m rtxn.shared post\|stop` |
| **MCP Gateway + Skill** | Agent calls 10 transactional MCP tools (`begin`, `read`, `write`, `refresh`, `commit`, …) | `python3 -m rtxn.agent_config --root ENV` |

Rebuild all paper summary tables from recorded logs without model calls:

```bash
python3 -B -m pilot.fig1_summary && python3 -B -m pilot.notes_summary && python3 -B -m pilot.cooper_summary
```

---

## Key Results

### 1. Live Agents in Unmodified GitHub Copilot CLI (`156` main runs / `288` sessions)

Four frontier/fast models (`Claude Haiku 4.5`, `Claude Opus 5.5`, `Gemini 4 Carbon`, `GPT-6.2 Sol` × 3 runs/cell) working with native CLI tools and zero `rtxn` prompt instructions:

| Method | Sales Report: Stale Published ↓ | Sales Report: Correct ↑ | Cross-Session Note: Stale ↓ | Semantic Pair: Broken `main` ↓ | Semantic Pair: Correct ↑ |
|---|:---:|:---:|:---:|:---:|:---:|
| Git worktrees (+ per-branch CI) | 12 / 12 | 0 / 12 | 3 / 12 | 8 / 12 | 0 / 12 |
| Merge queue | 12 / 12 | 0 / 12 | — | 0 / 12 | 11 / 12 |
| STORM (+ workspace CI) | 7 / 12 | 5 / 12 | — | 2 / 12 | 10 / 12 |
| Commit-time repair (CTR) / OCC | — | — | — | 0 / 12 | 11–12 / 12 |
| **`rtxn` (worktrees)** | **0 / 12** | **12 / 12** | **0 / 12** | **0 / 12** | **12 / 12** |
| **`rtxn` (one shared directory)** | **0 / 12** | **11 / 12** | — | — | — |

* **Uncovered cross-file staleness:** Only `rtxn` prevents stale analyses when no unit test covers prose claims, notifying Session B mid-turn or at stop (including shell-only `cat` reads).
* **Cross-session `AGENTS.md` notes:** `sessionStart` warnings (`49 ms` median) eliminate stale claims (`0/12` vs. `3/12`) and cut frontier-model AI credits by **`8–22%`** by sparing `git log`/`show` archaeology.

### 2. Scripted Protocol Replays & Systems Benchmarks

| Benchmark | Workload | Key Finding |
|---|---|---|
| **CooperBench Replay** | `199` features, `652` pairs + `374` groups ($k \le 8$), `24,624` core + `3,912` CoAgent runs | Lowest makespan among safe methods (**`0.83 → 0.62`** of serial vs. `0.93 → 0.69` CTR, `1.16 → 1.11` OCC, `0.88` worktree CoAgent with `2.2` idle turns); beats cold OCC until **`2.6–3.3`** repair calls/conflict. |
| **AsynCodeBench Cross-File** | `40` disjoint-file contracts × `5` seeds (`200` unforced runs/method) | **`0/103`** in-flight stale publications (vs. `103/103` Git/MQ, `51/157` CoAgent, `5/137` STORM); pinning outputs as `NOTE` views flags **`97/97`** post-commit stale runs. |
| **Split-State Crash Recovery** | `2,052` coordinator kills mid-publication | **`0 / 3,404`** lost notifications with pre-CAS `VALIDATED` intents (vs. `307 / 3,548` lost without intent; STORM loses `231` features across restarts). |
| **Relational Substrate** | `1–64` concurrent processes, `0` & `10k` stored txns | **SQLite** and **PostgreSQL** preserve all invariants up to `64` processes (`≥22×` faster than locked JSON at `10k` txns; unlocked JSON/per-agent logs corrupt state or drop updates). |

Full per-model tables, plots, store walkthrough, and reproduction commands: **[`EXPERIMENTS.md`](EXPERIMENTS.md)**.

---

## Summary

* **Agent inconsistency is a non-textbook transaction and view problem:** external files, opaque tool reads, costly nondeterministic retries, and outputs that outlive writers break Git merges, static build DAGs, and plain OCC.
* **Bolt-on protocol over a relational substrate:** `rtxn` pairs indexed forward diff callbacks with value-based backward gating (`C1`/`C2`), split-state 2PC ref commits, and monotonic `NOTE` pinning—attaching via standard CLI hooks without modifying agents.
* **Navigate the artifact:**

| Document / Directory | Contents |
|---|---|
| [`rtxn/`](rtxn/) · [`rtxn/README.md`](rtxn/README.md) | Core prototype (`gateway`, `hooks`, `shared`, `notes`, `coordinator`, `store`/`pgstore`, `recover`, `gc`) & hook/MCP configs |
| [`EXPERIMENTS.md`](EXPERIMENTS.md) | All live Copilot CLI tables, recorded store walkthrough, generated benchmark plots, and reproduction commands |
| [`pilot/`](pilot/) · [`bench/`](bench/) · [`example/`](example/) | Live Copilot CLI runners (`fig1`, `notes`, `cooper`, `native`), CooperBench/AsynCodeBench/scale harnesses, and stress cases |
| [`ARTIFACT.md`](ARTIFACT.md) · [`LOG.md`](LOG.md) | Claim-to-command verification guide, environment pins, and chronological experiment provenance |

---

## Outlook

`rtxn` solves `C1` currency over recorded reads and single-hop `NOTE` flagging, while opening a broader data-systems agenda formalized around **prose views** $V = (d, D, \Sigma, \tau)$—document $d$, fine-grained provenance $D = \{(o_i, v_i, \pi_i)\}$, consistency contract $\Sigma(d, D)$, and maintenance policy $\tau$:

| Direction | Open Database & Systems Challenge |
|---|---|
| **RQ1 · Prefix Recertification** | Rewind agent context to the causal cut $h_{t^\star - 1}$ before the first invalidated read $(o_i, v_i)$ and replay on $v_i'$, lifting `C2` repairs to `C1` currency without relying on unit tests. |
| **RQ2 · Provenance Composition** | Compose lineage $D_1 \circ D_2$ across multi-hop derived notes, code, and prose artifacts with versioned invalidation. |
| **RQ3 · Maintenance vs. GC** | Balance eager commit-time refresh, lazy read-time refresh, and background maintenance agents against MVCC garbage-collection watermarks (`refs/rtxn/*`). |
| **RQ4 · Update Independence** | Exploit decidable instance invariance $\pi_i(v_i) = \pi_i(v_i')$ on structured SQL/CSV/AST projections to eliminate whole-file false alarms, while bounding semantic-entailment errors on free text. |
| **RQ5 & Systems Boundary** | Express declarative cross-file invariants $\Sigma$ beyond tests, trace runtime shell/OS file reads via build-style syscall interposition, and parallelize gate validation at high concurrency. |

