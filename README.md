<div align="center">

# rtxn

**Bolt-On Reactive Transactions, Split-State Commit Recovery, and Prose-View Lineage for AI Agents**

[![CI](https://github.com/Liuguanli/rtxn/actions/workflows/ci.yml/badge.svg)](https://github.com/Liuguanli/rtxn/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![Git 2.28+](https://img.shields.io/badge/Git-2.28%2B-F05032?logo=git&logoColor=white)
![Stdlib Core](https://img.shields.io/badge/Runtime-Python%20Stdlib%20Only-0E7F64)<br>
![Control Plane](https://img.shields.io/badge/Control%20Plane-SQLite%20%7C%20PostgreSQL%2018-165A8E?logo=postgresql&logoColor=white)
![Agent Surfaces](https://img.shields.io/badge/Agents-Copilot%20CLI%20%7C%20Claude%20Code%20%7C%20MCP-4599D1)
![OS](https://img.shields.io/badge/OS-macOS%20%7C%20Linux-4B5563)
[![Agent Skill](https://img.shields.io/badge/AI%20Skill%20Ready-agent%2FSKILL.md-7C3AED)](agent/SKILL.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-D97706)](LICENSE)

[**Highlights**](#at-a-glance) · [**Overview**](#overview) · [**Key Framework**](#key-framework) · [**How to Use**](#how-to-use) · [**Key Results**](#key-results) · [**Summary**](#summary) · [**Outlook**](#outlook) · [**Docs**](#documentation-hub--repository-layout)

</div>

---

<a id="at-a-glance"></a>

<table>
  <tr>
    <td width="33%" valign="top">
      <b>⚡ Zero-Abort Live Diff Repair</b><br>
      <sub>Records external Git reads lock-free in <b>11–14 ms</b> and joins changed paths in <b>76 ms across 10,000 active txns</b> (sparing <b>93%</b> of broadcasts)—achieving the lowest safe makespan (<b>0.83 → 0.62×</b> serial) across 199 CooperBench features with <b>0 wasted or idle turns</b>.</sub>
    </td>
    <td width="33%" valign="top">
      <b>🛡️ Split-State 2PC & C1/C2 Gate</b><br>
      <sub>Pairs value-based backward validation with <code>VALIDATED</code> DB intents and <code>reference-transaction</code>-guarded Git ref CAS—delivering <b>0 / 3,404 lost notifications</b> across 2,052 mid-publish kills and preserving all invariants up to <b>64 processes</b>.</sub>
    </td>
    <td width="34%" valign="top">
      <b>📌 Unmodified CLI & Pinned Notes</b><br>
      <sub>Attaches to stock <b>GitHub Copilot CLI</b> via lifecycle hooks with zero prompt edits: <b>0 / 12 stale reports</b> (vs. <b>12 / 12</b> Git/MQ, <b>7 / 12</b> STORM) and <b>0 / 12 stale <code>AGENTS.md</code> claims</b> across 4 models (cutting frontier AI credits by <b>8–22%</b>).</sub>
    </td>
  </tr>
</table>

## Overview

Parallel AI sessions and persistent repository notes (`AGENTS.md`, `CLAUDE.md`) routinely act on context derived from files that change meanwhile: two disjoint edits merge cleanly in Git yet contradict each other, and an earlier note steers future sessions with an outdated benchmark claim. Rather than forcing external repositories into a DBMS or trusting ad-hoc harness files, **`rtxn` bolts a decoupled transactional and view control plane onto uncooperative Git files and stateful agents** (*Agent Inconsistency Is a Transaction Problem [Vision]*):

| Method | Shared State | Isolates Writes | Catches Stale Reads | Pushes Live Diffs | Keeps Unaffected Work | Gates Publication |
|---|---|:---:|:---:|:---:|:---:|:---:|
| Git worktrees | Files | ✓ | ✗ | ✗ | ✗ | ✗ |
| Merge queue | Files | ✓ | ✗ | ✗ | ✗ | ✓ |
| MVCC + OCC | Any | ✓ | ✓ | ✗ | ✗ | ✓ |
| STORM | Files | ✗ | ½ | ½ | ✓ | ✗ |
| Claim Plane | Files | ✓ | ½ | ½ | ✓ | ✓ |
| CoAgent | State | ✗ | ✓ | ✓ | ✓ | ✗ |
| **`rtxn`** | **Files + Notes** | **✓** | **✓** | **✓** | **✓** | **✓** |

<sub>½: STORM checks viewed versions only if the agent writes again via its editor; Claim Plane notifies only pre-declared dependents.</sub>

## Key Framework

`rtxn` keeps project data in Git and stores **only version lineage** (`txn`, `read_set`, `predicate_read`, `write_set`, `notification`, `publication`, `event_log`) in SQLite or PostgreSQL:

```mermaid
flowchart LR
  subgraph Agents["Unmodified Agent Harnesses"]
    A["Copilot CLI · Claude Code<br/>(Native Tools or MCP)"]
  end
  subgraph Control["Bolt-On Transactional & View Control Plane"]
    G["Gateway / Hook Adapter<br/>start · post · stop"]
    DB[("Metadata DB<br/>SQLite or PostgreSQL")]
    C["Coordinator<br/>FOCC Diff + BOCC Gate"]
  end
  subgraph Storage["External Repository & Checks"]
    WT["Private Git Worktrees"]
    V["Trusted Validator"]
    R[("Protected main Ref<br/>+ Hook CAS Guard")]
  end
  A -- "Tool calls" --> G
  G -. "Diffs & note warnings" .-> A
  G -- "Reads / edits" --> WT
  G -- "Lock-free rows" --> DB
  G -- "Commit" --> C
  C <--> DB
  C --> V
  C -- "2PC intent + CAS" --> R
  R -. "Verify VALIDATED" .-> DB
```

| Stage | Protocol Mechanism | Guarantee |
|---|---|---|
| **1. Record** | Gateway or `postToolUse` hooks log read blobs, search matches, and write bases without locks. | Non-blocking (`11–14 ms`); gateway file/search reads cannot be under-reported. |
| **2. Notify** | Publishing `S0 → S1` joins `delta(S0, S1)` against indexed `read_set` and live `txn` rows. | Pushes exact diffs to affected active sessions; flags `NOTE` holders without clearing unreread sources. |
| **3. Admit** | Value-based backward check (`blob` match on `main`, admitting `r0 → r1 → r0` restores) + trusted checks + split-state 2PC (`VALIDATED` intent → Git ref CAS → `recover`). | Zero lost notifications across crashes; atomic single-publisher ref advancement. |
| **4. Pin & GC** | `rtxn.gc` reclaims finished (`COMMITTED` / `ABORTED`) rows and worktrees while pinning `NOTE` lineage. | `sessionStart` hooks (`49 ms` median) deliver source diffs before Turn 1 when a note goes stale. |

> [!IMPORTANT]
> **C1 / C2 Consistency Contract:** Over recorded accesses, **C1 (unrefreshed first-publisher commits)** blocks every stale read, literal scan, and write base—guaranteeing fresh reads (P1) and value-equivalent commit-order serializability. **C2 (refreshed repairs)** rebases onto `main` with diffs and relies on gate checks until context prefix recertification (`RQ1`).

## How to Use

| If you want to... | Go to | Quick Command / Entrypoint |
|---|---|---|
| **Run the full local test & verification suite** | [`Makefile`](Makefile) | `make check` (~2 min, stdlib only, zero API keys) |
| **Inspect a live SQLite metadata store & worktrees** | [`example/`](example/README.md) | `python3 -B -m example reactive --workdir /tmp/rtxn-demo` |
| **Attach `rtxn` to unmodified GitHub Copilot CLI** | [`rtxn/hooks.py`](rtxn/README.md#attaching-via-product-hooks-github-copilot-cli) | `.github/hooks/rtxn.json` → `python3 -m rtxn.hooks start\|post\|stop` |
| **Connect Claude Code / Copilot via MCP tools** | [`rtxn/agent_config.py`](rtxn/README.md#connecting-a-coding-agent-mcp--skill--settings) | `python3 -B -m rtxn.agent_config --root ENV --agent B --task b` |
| **Rebuild paper tables or run full benchmarks** | [`EXPERIMENTS.md`](EXPERIMENTS.md#reproducing-the-results) | `make repro` or `python3 -B -m pilot.{fig1,notes,cooper}_summary` |

```bash
git clone https://github.com/Liuguanli/rtxn && cd rtxn
make test      # 98 unit and end-to-end tests (SQLite, Git plumbing, recovery, notes, cross-file)
make example   # Two-agent scenario across 6 modes (naive, occ, reactive, bypass, recovery, phantom; 27 checks)
make stress    # Successive invalidation, bad repair, and mid-CAS crash recovery (37 checks)
```

<details>
<summary><b>Copilot CLI hook configuration (<code>.github/hooks/rtxn.json</code>) & PostgreSQL checks</b></summary>

```json
{
  "version": 1,
  "hooks": {
    "sessionStart": [{"type": "command", "exec": "python3", "args": ["-B", "-m", "rtxn.hooks", "start", "--root", "ENV"]}],
    "postToolUse":  [{"type": "command", "exec": "python3", "args": ["-B", "-m", "rtxn.hooks", "post", "--root", "ENV", "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]}],
    "agentStop":    [{"type": "command", "exec": "python3", "timeoutSec": 300, "args": ["-B", "-m", "rtxn.hooks", "stop", "--root", "ENV", "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]}]
  }
}
```

- **Shared-directory mode (no worktrees):** replace `rtxn.hooks` with `rtxn.shared` (`post` / `stop`).
- **PostgreSQL backend:** `make pg-start && make check-pg && make pg-stop` (tests identical SQL semantics on PostgreSQL 18).
</details>

## Key Results

### 1. Live Agents in Unmodified GitHub Copilot CLI (`156` main runs / `288` sessions)

Four models (`Claude Haiku 4.5`, `Claude Opus 5.5`, `Gemini 4 Carbon`, `GPT-6.2 Sol` × 3 runs/cell) using stock CLI tools and prompts mentioning neither `rtxn` nor other agents:

| Method | Sales Report: Stale ↓ | Sales Report: Correct ↑ | `AGENTS.md` Note: Stale ↓ | Semantic Pair: Broken `main` ↓ | Semantic Pair: Correct ↑ |
|---|:---:|:---:|:---:|:---:|:---:|
| Git worktrees (+ per-branch CI) | 12 / 12 | 0 / 12 | 3 / 12 | 8 / 12 | 0 / 12 |
| Merge queue | 12 / 12 | 0 / 12 | — | 0 / 12 | 11 / 12 |
| STORM (+ workspace CI) | 7 / 12 | 5 / 12 | — | 2 / 12 | 10 / 12 |
| Commit-time repair (CTR) / OCC | — | — | — | 0 / 12 | 11–12 / 12 |
| **`rtxn` (worktrees)** | **0 / 12** | **12 / 12** | **0 / 12** | **0 / 12** | **12 / 12** |
| **`rtxn` (shared directory)** | **0 / 12** | **11 / 12** | — | — | — |

### 2. Scripted Protocol Replays & Systems Benchmarks

| Suite | Scale | Headline Finding |
|---|---|---|
| **CooperBench Replay** | `199` features (`652` pairs + `374` groups, `24,624` + `3,912` runs) | Lowest safe makespan (**`0.83 → 0.62×`** serial vs. `0.93 → 0.69×` CTR, `1.16 → 1.11×` OCC, `0.88×` worktree CoAgent with `2.2` idle turns); beats cold OCC until **`2.6–3.3`** repair calls/conflict. |
| **AsynCodeBench Cross-File** | `40` disjoint contracts × `5` seeds (`200` runs/method) | **`0 / 103`** in-flight stale outputs (vs. `103 / 103` Git/MQ, `51 / 157` CoAgent, `5 / 137` STORM); `NOTE` view pinning flags **`97 / 97`** post-commit stale runs. |
| **Crash & Forgery Tests** | `2,052` mid-publish kills + `27` metadata attacks | **`0 / 3,404`** lost notifications with pre-CAS intents (`307 / 3,548` lost without); blocks **`9 / 13`** forgery attacks (vs. `1 / 7` STORM, `2 / 7` Claim Plane). |
| **Relational Substrate** | `1–64` processes, `0` & `10k` stored txns | **SQLite** and **PostgreSQL** preserve every invariant up to `64` processes (`≥22×` faster than locked JSON at `10k` txns; unlocked JSON / per-agent logs corrupt or drop state). |

Per-model breakdowns, recorded SQLite row walkthrough, plots, and commands: **[`EXPERIMENTS.md`](EXPERIMENTS.md)**.

## Summary

- **Non-textbook transaction & view problem:** External Git state, opaque tool reads, costly nondeterministic retries, and notes outliving writers break three-way merges, static build DAGs, and abort-only OCC.
- **Bolt-on protocol over a relational substrate:** `rtxn` combines indexed forward diff callbacks, value-based backward gating (`C1`/`C2`), split-state 2PC ref commits, and monotonic `NOTE` pinning—attaching non-invasively via CLI hooks or MCP.

## Outlook

Beyond `C1` transaction currency and single-hop `NOTE` flags, our paper formalizes persistent agent outputs as **prose views** $V = (d, D, \Sigma, \tau)$—document $d$, fine-grained provenance $D = \{(o_i, v_i, \pi_i)\}$, consistency contract $\Sigma(d, D)$, and maintenance policy $\tau$:

| Research Question | Open Data-Systems Challenge |
|---|---|
| **RQ1 · Prefix Recertification** | Rewind context to the causal prefix $h_{t^\star - 1}$ before the first stale read $(o_i, v_i)$ and replay on $v_i'$, lifting `C2` repairs to `C1` currency without relying on unit tests. |
| **RQ2 · Provenance Composition** | Compose lineage $D_1 \circ D_2$ across multi-hop derived notes, code, and prose with versioned invalidation. |
| **RQ3 · Maintenance vs. GC** | Balance eager commit-time, lazy read-time, and offline background refresh against MVCC GC watermarks (`refs/rtxn/*`). |
| **RQ4 · Update Independence** | Exploit decidable instance invariance $\pi_i(v_i) = \pi_i(v_i')$ on SQL/CSV/AST projections (`0` false negatives or alarms) vs. bounded-error entailment on free text. |
| **RQ5 & Systems Boundary** | Express declarative cross-file invariants $\Sigma$ beyond tests, trace shell/OS file reads via syscall interposition, and parallelize high-$k$ gate checks. |

## Documentation Hub & Repository Layout

<a id="documentation-hub--repository-layout"></a>

| Guide | Topics Covered |
|---|---|
| [`rtxn/README.md`](rtxn/README.md) | Package architecture, 7-table schema, transaction state machine, CLI hook & MCP setup, scope |
| [`EXPERIMENTS.md`](EXPERIMENTS.md) | Live Copilot CLI tables, recorded store walkthrough, generated benchmark plots, reproduction matrix |
| [`pilot/README.md`](pilot/README.md) | Live hook runners (`fig1`, `notes`, `cooper`, `native`), MCP pilot, barriers, and profile checks |
| [`ARTIFACT.md`](ARTIFACT.md) · [`LOG.md`](LOG.md) | Reviewer claim-to-command verification guide, environment pins, and chronological run provenance |

```text
rtxn/
├── rtxn/          Core control plane: gateway, hooks, shared, notes, coordinator, store/pgstore, recover, gc
├── pilot/         Live GitHub Copilot CLI harnesses (fig1, notes, cooper, native) & MCP pilot
├── bench/         CooperBench, AsynCodeBench (xfile), CoAgent, crash/forgery/scale, and store benchmarks
├── example/       Self-contained 6-mode multi-agent demo and 37-assertion stress suite
├── agent/         Agent MCP skill (SKILL.md) for explicit transactional tool profiles
├── results/       Committed CSVs backing all paper figures and tables (synced via `make sync-paper`)
├── figures/       Generated benchmark plots with SHA-256 manifest verification
├── logs/          Recorded live Copilot CLI session logs and deterministic benchmark provenance
└── tests/         98 standard-library unit and end-to-end tests
```


