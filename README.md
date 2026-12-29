<div align="center">

<img src="docs/assets/rtxn-logo.svg" width="108" height="108" alt="rtxn logo">

# rtxn

**Bolt-On Reactive Transactions, Split-State Commit Recovery, and Prose-View Lineage for AI Agents**

[![CI](https://github.com/Liuguanli/rtxn/actions/workflows/ci.yml/badge.svg)](https://github.com/Liuguanli/rtxn/actions/workflows/ci.yml)
![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![Substrates](https://img.shields.io/badge/Substrates-Git%20%7C%20Filesystem%20%7C%20Custom-F05032?logo=git&logoColor=white)
![Stdlib Core](https://img.shields.io/badge/Runtime-Python%20Stdlib%20Only-0E7F64)<br>
![Control Plane](https://img.shields.io/badge/Control%20Plane-SQLite%20%7C%20PostgreSQL%2018-165A8E?logo=postgresql&logoColor=white)
![Agent Surfaces](https://img.shields.io/badge/Agents-Copilot%20%7C%20Claude%20Code%20%7C%20Codex%20%7C%20Cursor%20%7C%20MCP-4599D1)
![OS](https://img.shields.io/badge/OS-macOS%20%7C%20Linux%20%7C%20Windows-4B5563)
[![Agent Skill](https://img.shields.io/badge/AI%20Skill%20Ready-agent%2FSKILL.md-7C3AED)](agent/SKILL.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-D97706)](LICENSE)

[**Highlights**](#at-a-glance) · [**Overview**](#overview) · [**Key Framework**](#key-framework) · [**How to Use**](#how-to-use) · [**Key Results**](#key-results) · [**Summary**](#summary) · [**Outlook**](#outlook) · [**Docs**](#documentation-hub--repository-layout)

</div>

---

<a id="at-a-glance"></a>

<table>
  <tr>
    <td width="33%" valign="top">
      <b>⚡ Repair without restarting</b><br>
      <sub>All <b>36 matched Copilot paper revisions</b> pass the same cross-file checks. Median editor token use is <b>18.7–30.3% lower</b> with rtxn than with MQ, OCC or commit-time repair, including restarts. Wall-time results depend on the task.</sub>
    </td>
    <td width="33%" valign="top">
      <b>🛡️ Split-State 2PC & C1/C2 Gate</b><br>
      <sub>Pairs value-based backward validation with <code>VALIDATED</code> DB intents and <code>reference-transaction</code>-guarded Git ref CAS—delivering <b>0 / 3,404 lost notifications</b> across 2,052 injected mid-publication crashes and preserving all invariants up to <b>64 processes</b>.</sub>
    </td>
    <td width="34%" valign="top">
      <b>📌 Unmodified CLI & Pinned Notes</b><br>
      <sub>Attaches to stock <b>GitHub Copilot CLI</b> via lifecycle hooks with zero prompt edits: <b>0 / 9 stale reports</b> across 3 frontier models (<b>0 / 12</b> across all 4 archived models vs. <b>12 / 12</b> Git/MQ) and <b>97 / 97</b> replayed post-publication view flags.</sub>
    </td>
  </tr>
</table>

## Overview

Parallel AI sessions and persistent repository notes (`AGENTS.md`, `CLAUDE.md`) routinely act on context derived from files that change meanwhile: two disjoint edits merge cleanly in Git yet contradict each other, and an earlier note steers future sessions with an outdated benchmark claim. Rather than forcing external repositories into a DBMS or trusting ad-hoc harness files, **`rtxn` bolts a decoupled transactional and view control plane onto uncooperative Git files and stateful agents** (*Agent Inconsistency Is a Transaction and View Problem [Vision]*):

| Method | Shared State | Isolates Writes | Catches Stale Reads | Notifies Active Readers | Keeps Unaffected Work | Gates Publication |
|---|---|:---:|:---:|:---:|:---:|:---:|
| Git worktrees | Files | ✓ | ✗ | ✗ | ✗ | ✗ |
| Merge queue | Files | ✓ | ✗ | ✗ | ✗ | ✓ |
| MVCC + OCC | Any | ✓ | ✓ | ✗ | ✗ | ✓ |
| STORM | Files | ✗ | ½ | ½ | ✓ | ✗ |
| Claim Plane | Files | ✓ | ½ | ½ | ✓ | ✓ |
| [CoAgent v2 (ROCC)](https://arxiv.org/abs/2606.15376v2) | Buffered state | ✓ | ✓ | ✓ | ✓ | ✓ |
| **`rtxn`** | **Files + Notes** | **✓** | **✓** | **✓** | **✓** | **✓** |

<sub>½: STORM checks viewed versions only if the agent writes again via its editor; Claim Plane notifies only pre-declared dependents. ROCC reopens a task with pending notices at finish. That is a gate, distinct from validating recorded input versions against the final head.</sub>

## Key Framework

`rtxn` keeps project data in Git and stores **only version lineage** (`txn`, `read_set`, `predicate_read`, `projection_read`, `write_set`, `notification`, `publication`, `event_log`) in SQLite or PostgreSQL:

<p align="center">
  <img src="docs/assets/rtxn-protocol-walkthrough.png" width="100%" alt="How rtxn Works: Two parallel sessions, private Git worktrees, shared SQLite/PostgreSQL metadata tables, and aligned SQL notification pipeline">
</p>

> [!IMPORTANT]
> **Default contract.** Before refresh (C1), the protected gateway checks recorded file versions, literal searches and write bases at commit. After a refresh or delivery of a diff (C2), current metadata does not prove that an agent revised earlier reasoning. A covering application check matters.
>
> **Optional checked output.** An application can bind one complete deterministic output before the task starts. Recomputing it on the current head can preserve a still-correct draft or reject a stale one after refresh. This checks the output, not every incidental read. [API and limits](rtxn/README.md#checking-one-deterministic-output).
>
> **Atomic dependency handoff.** `editor.begin("report", views=("conclusion.tex",))` declares the output, not its inputs. The protected gateway captures reads. Publication finalization transfers the pins before the next writer can publish, including after recovery. A late registration no longer silently substitutes the latest `main` for an old result. [API and limits](rtxn/README.md#following-a-change-through-registered-views) · [Before and after](bench/README.md#registration-and-recovery).

## How to Use

The default plugin and `rtxn install` observe accesses and issue alerts. They
do not gate Git commits. The [managed worktree adapter](rtxn/README.md#attaching-via-product-hooks-github-copilot-cli)
submits edits to a coordinator with a protected ref.

<p align="center">
  <img src="docs/assets/rtxn-copilot-integration.png" width="100%" alt="Using rtxn in GitHub Copilot & Claude Code: Drop-in lifecycle hooks, MCP gateway, SQL control plane, and verified live/replay results">
</p>

| If you want to... | Go to | Quick Command / Entrypoint |
|---|---|---|
| **Install directly into GitHub Copilot CLI (plugin)** | [`plugin.json`](plugin.json) | `copilot plugin marketplace add Liuguanli/rtxn && copilot plugin install rtxn@rtxn-marketplace` (Bash + PowerShell) |
| **Install hooks for Copilot / Claude / Codex / Cursor** | [`rtxn/cli.py`](rtxn/cli.py) | `pipx install git+https://github.com/Liuguanli/rtxn.git && rtxn install --target all --user` (macOS, Linux & Windows) |
| **Inspect DB size/contents or run GC + `VACUUM`** | [`rtxn/cli.py`](rtxn/cli.py) | `rtxn status` / `rtxn gc` (keeps `PAUSED` & `NOTE` rows + blobs resumable across `copilot --resume`) |
| **Run the full local test & verification suite** | [`Makefile`](Makefile) | `make check` (~2 min, stdlib only, zero API keys) |
| **Inspect a live SQLite metadata store & worktrees** | [`example/`](example/README.md) | `python3 -B -m example reactive --workdir /tmp/rtxn-demo` |
| **Connect Claude Code / Copilot via MCP tools** | [`rtxn/agent_config.py`](rtxn/README.md#connecting-a-coding-agent-mcp--skill--settings) | `python3 -B -m rtxn.agent_config --root ENV --agent B --task b` |
| **Rebuild paper tables or run full benchmarks** | [`EXPERIMENTS.md`](EXPERIMENTS.md#reproducing-the-results) | `make frontier-summary`, `make repro`, or `python3 -B -m pilot.{fig1,notes,cooper}_summary` |
| **Run the rolling comparison** | [Protocol models, MemTX and DUNE](bench/README.md#paired-consistency-benchmark) | `make bench-consistency` (pinned revisions, no model calls) |
| **Check repeated updates and recovery** | [Task contracts and lifecycle](bench/README.md#lifecycle-supplement) | `make bench-lifecycle` (128 steps per policy, no model calls) |
| **Separate push from retention** | [Matched ablation](bench/README.md#push-and-retention) | `make bench-retention` (200 schedules, six policies), `make bench-handoff` (registration and recovery) |

```bash
git clone https://github.com/Liuguanli/rtxn && cd rtxn
make test      # Unit and end-to-end tests (SQLite, Git/FS substrates, recovery, notes, projections, TLA+)
make example   # Two-agent scenario across 6 modes (naive, occ, reactive, bypass, recovery, phantom; 27 checks)
make stress    # Successive invalidation, bad repair, and mid-CAS crash recovery (37 checks)
```

<details>
<summary><b>Copilot CLI hook configuration (<code>.github/hooks/rtxn.json</code>) & PostgreSQL checks</b></summary>

```json
{
  "version": 1,
  "hooks": {
    "sessionStart": [{"type": "command", "exec": "python3", "args": ["-B", "-m", "rtxn.hooks", "start", "--root", "ENV", "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]}],
    "userPromptSubmitted": [{"type": "command", "exec": "python3", "args": ["-B", "-m", "rtxn.hooks", "prompt", "--root", "ENV", "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]}],
    "postToolUse":  [{"type": "command", "exec": "python3", "args": ["-B", "-m", "rtxn.hooks", "post", "--root", "ENV", "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]}],
    "agentStop":    [{"type": "command", "exec": "python3", "timeoutSec": 300, "args": ["-B", "-m", "rtxn.hooks", "stop", "--root", "ENV", "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]}]
  }
}
```

- **Between turns:** `rtxn install` checks tracked files and pinned notes at session start and when a prompt arrives, even without a session restart. [Hook behavior and upgrades](rtxn/README.md#attaching-via-product-hooks-github-copilot-cli).
- **Shared-directory mode (no worktrees):** initialize the directory with `rtxn.shared.init(root, workspace, agents)` using a list of `(agent, task)` pairs. Run `rtxn.shared` with `--workspace DIR` and **omit** the fixed `--agent` and `--task` arguments from the shared hook file. Set `RTXN_AGENT` and `RTXN_TASK` separately for each process, as in [the shared launcher](pilot/fig1.py).
- **PostgreSQL backend:** `make pg-start && make check-pg && make pg-stop` (tests identical SQL semantics on PostgreSQL 18).
</details>

## Key Results

**[Paper evidence and reproduction commands](ARTIFACT.md#paper-evidence)** ·
[Per-run records](logs/section4/) · [Failed and successful cases](results/section4/) ·
[Scheduled reproductions](https://github.com/Liuguanli/rtxn/actions/workflows/consistency.yml).
Run `make audit-paper` for a read-only check without network access, credentials or model calls.

### 1. Live Agents in Unmodified GitHub Copilot CLI (`171` frontier paper runs / `228` archived runs)

These are archived live runs, separate from the scripted comparisons below.
Across the 171 paper runs, 130 outputs pass, one registered-note alert passes
and 40 runs fail. `rtxn` accounts for 53 correct outputs and that one alert in
54 runs. The unregistered `eval.tex` remains stale in the alert case.
In the 36 equal-check runs, median end-to-end time is 70.58 s with `rtxn`,
76.34 s with MQ, 89.92 s with OCC and 77.14 s with CTR. These wall times
include the producer and differ from active editor time. The final editor
hooks report 9 tests for MQ and 8 for the other methods, not identical suites.
On [Click](results/cooper_runs.csv), all nine runs per method pass for CTR
and `rtxn`, but `rtxn` takes **166.8 s** versus **137.6 s** for CTR
(pooled median wall time, the same three models).

*Agent Inconsistency Is a Transaction and View Problem [Vision]* reports the balanced **3-model frontier cohort**—one model per provider (`Claude Opus 5.5`, `Gemini 4 Carbon`, `GPT-6.2 Sol` × 3 runs/cell = **`171` runs / `333` CLI invocations**: `117` controlled, `36` equal-gate, `18` unbarriered; `19–30%` pooled consumer token reduction, `8–28%` consumer AI credit reduction, `2–26%` active consumer time reduction; `python3 -B scripts/frontier_summary.py`)—while retaining the complete **4-model archive** (`+ Claude Haiku 4.5` = **`228` runs / `444` sessions**) in `results/` and `logs/`:
- **`117` frontier controlled runs (`156` across all 4 archived models)** in the table below (`0 / 9` stale sales reports under `rtxn` vs. `9 / 9` Git/MQ and `4 / 9` STORM on the 3 frontier models; `0 / 12` vs. `12 / 12` and `7 / 12` across all 4 models);
- **`36` frontier equal-gate runs (`48` across all 4 models, isolated `COPILOT_HOME` / `RTXN_HOME`)** under identical cross-file consistency checks (`0` stale across `MQ`, `OCC`, `CTR`, and `rtxn`): across the 3 frontier models (`9` runs/method), `rtxn` cuts pooled median consumer tokens by **`19–30%`** (`82.0k` vs. `100.9k` OCC, `105.4k` CTR, `117.7k` MQ), consumer AI credits by **`8–28%`** (`13.8` vs. `15.0` CTR, `15.7` MQ, `19.4` OCC), and active consumer time by **`2–26%`** (`47.1s` vs. `48.2s`, `54.4s`, `63.9s`; `1` cold restart in each OCC run). Across all 4 archived models (`12` runs/method), pooled consumer reductions are **`23–52%`** tokens, **`14–24%`** credits, and **`13–38%`** active time;
- **`18` frontier zero-barrier `t = 0` runs (`24` across all 4 models)** where `rtxn` repairs all `8 / 8` overlapping P1 runs (`9 / 9` across 4 models vs. `0` consistent under Git) and flags the pinned `AGENTS.md` note in the consumer-first P2 run (`1 / 1` frontier, `3 / 3` across 4 models).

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
| **TLA+ / TLC** | [20 original checks](results/formal_verification.csv), [21 disjoint checks](results/section4/two_files.csv), [5 matched CTR/`rtxn` pairs](results/section4/refresh.csv) | **Both protocols can publish a stale draft** if the agent ignores a refresh diff and no test covers it. TLC finds a counterexample after 29,987 distinct states for CTR and 31,750 for `rtxn`. These are search counts, not failure rates. Neither model admits one within the same bounds with mandatory repair or a covering test. [Traces and reproduction](formal/README.md#matched-refresh-checks). |
| **Write skew and phantoms** | [200 scripted schedules](results/section4/interleavings.csv) | Git and MQ each admit 18 dangling references and miss nine new matches. OCC, CTR and `rtxn` reject all 27 unsafe edits and allow all 13 safe schedules. A block is not a completed repair. |
| **CooperBench replay** | `652` pairs + `374` groups, eight methods, three seeds (`24,624` runs) | `rtxn` takes `0.83×` serial rounds at two features and `0.62×` at eight. STORM takes fewer rounds but publishes broken features in 42/3,078 runs vs. zero with `rtxn`. Git is faster on conflict-free pairs (`0.61` vs. `0.75` rounds relative to serial). |
| **AsynCodeBench cross-file** | `40` disjoint contracts × `5` seeds (`200` runs/method) | **`0 / 103`** in-flight stale outputs (vs. `103 / 103` Git/MQ); `NOTE` view pinning flags **`97 / 97`** post-commit stale runs. |
| **Crash & Forgery Tests** | `2,052` injected mid-publication crashes + `27` metadata attacks | **`0 / 3,404`** lost notifications with pre-CAS intents (`307 / 3,548` lost without); stops **`9 / 13`** forgery attacks (`7` blocked, `2` caught by tests; vs. `1 / 7` STORM, `2 / 7` Claim Plane). |
| **Relational Substrate** | `1–64` processes, `0` & `10k` stored txns | **SQLite** and **PostgreSQL** preserve every invariant up to `64` processes (`≥22×` faster than locked JSON at `10k` txns; unlocked JSON / per-agent logs corrupt or drop state). |

Per-model breakdowns, recorded SQLite row walkthrough, plots, and commands: **[`EXPERIMENTS.md`](EXPERIMENTS.md)**. Historical CoAgent streaming and launch-order replays are not measurements of ROCC or MTPO in v2.

### 3. Same AsynCodeBench schedules, different interfaces

The Copilot runs measure agent behavior. Here we measure version handling
directly, without an LLM. The released memory manager and graph solver do not
implement the same Copilot file-commit interface. Adding a Git commit gate to
either would test the adapter as well as the original method. ROCC is a local
protocol model, not an execution of upstream CoAgent code.

We fix **40 disjoint contracts × 5 seeds** before choosing a method. Count a
current completed result when the producer commits first, and a signal when
the source changes after the reader finishes. The two columns partition the
same 200 schedules. A dash means not measured, not a failure.

| Method | Fresh at commit / 103 | Stale view signaled / 97 |
|---|---|---|
| Git and MQ (each, file models) | 0 | 0 |
| OCC and commit-time repair (each) | 103 | 0 |
| CoAgent v2 ROCC (cooperative repair model) | 103 | — |
| MemTX (replacement) | 3 | 0 |
| MemTX (explicit revocation + replacement) | 103 | 97 |
| DUNE (released solver) | — | 97 |
| `rtxn` (registered outputs) | 103 | 97 |

The **same MemTX manager** gives both rows. With ordinary replacement, three
readers first read the new input and 100 commit a draft based on the old one.
Explicit revocation causes 100 aborts followed by 100 successful retries.
After completion we observe a hidden summary, invalid node or warning, not
rewritten text. [All 1,600 method observations](results/section4/paper_replay.csv)
and [mapping, pins and controls](bench/README.md#common-paper-replay).
Reproduce with `make bench-paper`.

#### What changes when only retention changes?

[1,200 observations](results/section4/retention.csv) reuse the 200 schedules.
All six arms commit current outputs on all 103 producer-first schedules.
The first two columns below refer to those schedules. The last two cover
the other 97 schedules (32 contracts). Alerts and flags count output instances.

| Gateway policy | Mean scripted calls, both agents | Alerts on current outputs / 170 | Obsolete outputs flagged / 125 | Correct notices / 358 |
|---|---:|---:|---:|---:|
| OCC | 26.91 | 0 | 0 | 0 |
| OCC + pins | 26.91 | 0 | 125 | 358 |
| CTR | 23.01 | 0 | 0 | 0 |
| CTR + pins | 23.01 | 131 | 125 | 358 |
| Push, no pins | 20.49 | 0 | 0 | 0 |
| `rtxn` (push + pins) | 20.49 | 131 | 125 | 358 |

**Pins account for post-publication detection.** With pins held fixed,
push takes fewer scripted calls than CTR on 84 schedules, ties on 19 and
uses more on none. These are not LLM tokens. **There is a cost:** both
repair policies with pins also warn on 131 current outputs in 64 schedules.
The version markers are correct, but some original observations still differ
from the final inputs. [Exact scoring and negative controls](bench/README.md#push-and-retention).

### 4. Separate protocol and task checks

[Frozen comparison](results/section4/consistency_v1.csv) and [separate supplement](results/section4/lifecycle_v1.csv), measured at `091c1f0`. These checks measure different properties. There is no combined score or live inference comparison against these three systems.

| What is checked | `rtxn` | Comparison and scope |
|---|---|---|
| Fresh result at reader commit | 20/20 | ROCC and MTPO each 20/20. These are local **CoAgent v2 protocol models**, not upstream executions. Two tasks, disjoint writes, cooperative repair. |
| Late writes on MemTX S2 | Blocks 10/10 stale writes. Accepts **4/5** legitimate updates by default. | The **MemTX scripted runner** blocks 10/10 and accepts 5/5. A changed status makes default `rtxn` ask for repair on an independent reassignment. |
| Same S2 schedules, explicit requests | **15/15** final states vs. **14/15** by default. | Five first-turn task instructions supply literal values, independently of the staged output. The ten nonliteral tasks retain ordinary validation. Arbitrary edits do not get this exemption. |
| Stale signals after replacing a root | **3/3** downstream views, up from 1/3 at `3c294a4`. | The **DUNE solver** flags 3/3. MemTX hides 0/3 on replacement alone and 3/3 with explicit revocation. All preserve 3/3 on an unrelated update. These are nodes of one chain, not independent trials or QA scores. |

### 5. Repeated updates and concurrent writers

Two matched, scripted **128-update** runs compare the default gate and a
trusted recomputation of one speedup file. Each policy sees the same input
sequence. A block means a prevented commit, not an automatic repair.

| Outcome | Default | Recompute |
|---|---:|---:|
| Equivalent ratios accepted without repair | 0/64 | 64/64 |
| Obsolete drafts blocked before refresh | 32/32 | 32/32 |
| Obsolete drafts blocked after the editor ignores a refresh diff | 0/32 | 32/32 |
| Exact dependency-based flag set, including reversions and an unrelated control | 128/128 | 128/128 |
| Changed inputs with the initial ratio that still flag all linked views | 32/32 | 32/32 |
| Recovery after an injected stop between Git CAS and metadata finalization | 18/18 | 18/18 |

The 64 equivalent drafts compare adjacent updates. The 32 changes above
preserve the **initial** ratio despite differing from the pinned source.
Recomputation checks a separate unregistered output. It does not certify
the meaning of a registered view or repair prose.

In a [separate process audit](results/section4/rtxn_scale.csv), 2, 4 and 8
writers run for 10 seconds each across three seeds. All **328 acknowledged
edits** appear exactly once with no torn lines. Contention still costs work:
the coordinator returns `RETRY_LATER` **183 times**, and mean in-window
throughput drops from 4.1 to 2.5 edits/s between two and eight writers.
These are finite runs, not an uptime guarantee.

## Summary

- **Non-textbook transaction & view problem:** External Git state, opaque tool reads, costly nondeterministic retries, and notes outliving writers break three-way merges, static build DAGs, and abort-only OCC.
- **Bolt-on protocol over a relational substrate:** `rtxn` combines indexed forward diff callbacks, value-based backward gating (`C1`/`C2`), split-state 2PC ref commits, and monotonic `NOTE` pinning—attaching non-invasively via CLI hooks or MCP.

## Outlook

The prototype follows registered file-level dependencies on one host. Moving from a warning on a file to deciding which claims need repair, who repairs them and how to coordinate across hosts remains open:

<p align="center">
  <img src="docs/assets/rtxn-distributed-outlook.png" width="100%" alt="Future Horizon: Distributed multi-human and agent teams collaborating over cloud PostgreSQL control planes, causal prefix recertification, multi-hop prose views, and parallel merge gates">
</p>

<details>
<summary><b>Open Data-Systems Research Questions (<code>RQ1–RQ5</code>)</b></summary>

| Research Question | Open Challenge |
|---|---|
| **RQ1 · Prefix Recertification** | Rewind context and worktree to $(h_{t^\star - 1}, W_{t^\star - 1})$ before the first stale read $(o_i, v_i)$ and replay on $v_i'$, lifting `C2` repairs to `C1` currency without relying on unit tests. |
| **RQ2 · Provenance Composition** | Compose section-keyed lineage $D_2 \circ D_1$ across multi-hop derived notes, code, and prose without cascading false invalidations. |
| **RQ3 · Maintenance vs. GC** | Balance eager commit-time, lazy read-time, and bounded-staleness leases against MVCC/Git GC watermarks (`refs/rtxn/*`). |
| **RQ4 · Update Independence** | Exploit decidable slice invariance $\pi_i(v_i) = \pi_i(v_i')$ on canonical SQL/CSV/AST slices (`0` false negatives on observed slices) and local claim predicates $\Sigma_j(c_j, D_j)$ on prose. |
| **RQ5 & Systems Boundary** | Enforce reader currency contracts via `txn.refreshed` (`C1` vs. `C2`) and $\Delta D_j$, trace shell/OS file opens via syscall interposition, and parallelize high-$k$ gate checks. |
</details>

## Documentation Hub & Repository Layout

<a id="documentation-hub--repository-layout"></a>

| Guide | Topics Covered |
|---|---|
| [`rtxn/README.md`](rtxn/README.md) | Package architecture, 8-table schema, transaction state machine, CLI hook & MCP setup, scope |
| [`formal/README.md`](formal/README.md) | Unified `TLA+` / `TLC` specification across all Table 1 baselines, C1/C2 boundary, and 2PC recovery |
| [`EXPERIMENTS.md`](EXPERIMENTS.md) | Live Copilot CLI tables, recorded store walkthrough, generated benchmark plots, reproduction matrix |
| [`pilot/README.md`](pilot/README.md) | Live hook runners (`fig1`, `notes`, `cooper`, `native`), MCP pilot, barriers, and profile checks |
| [`ARTIFACT.md`](ARTIFACT.md) · [`LOG.md`](LOG.md) | Reviewer claim-to-command verification guide, environment pins, and chronological run provenance |

```text
rtxn/
├── rtxn/          Core control plane: gateway, hooks, shared, notes, projections, substrate, coordinator, store/pgstore, recover, gc
├── formal/        TLA+ models, 20 original configurations, 21 matched checks and reference/TLC checker
├── pilot/         Live GitHub Copilot CLI harnesses (fig1, notes, cooper, native) & MCP pilot
├── bench/         CooperBench, AsynCodeBench (xfile), CoAgent, equal-gate/unbarriered live, crash/forgery/scale, and store benchmarks
├── example/       Self-contained 6-mode multi-agent demo and 37-assertion stress suite
├── agent/         Agent MCP skill (SKILL.md) for explicit transactional tool profiles
├── docs/assets/   Widescreen README visual banners (generated via scripts/generate_readme_visuals.py)
├── results/       Committed CSVs backing all paper figures and tables (synced via `make sync-paper`)
├── figures/       Generated benchmark plots with SHA-256 manifest verification
├── logs/          Recorded live Copilot CLI session logs and deterministic benchmark provenance
└── tests/         137 standard-library unit and end-to-end tests
```


