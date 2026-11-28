# rtxn: reactive transactions for concurrent AI coding agents

AI coding agents that work in parallel on one repository can each do the right thing and
still publish a contradiction. Git merges their edits cleanly because it compares what the
agents *wrote*, never what they *read*. rtxn records what every agent read. When a version
an agent relied on is replaced, rtxn tells that agent, so it can repair its work instead of
restarting, and it publishes only work whose reads are current and whose checks pass. It
attaches to unmodified agent products, such as the GitHub Copilot CLI, through their hooks.

This is the artifact of the VLDB vision paper *Databases for Agentic AI: Agent Inconsistency
Is a Transaction Problem* (in preparation). It needs Python ≥ 3.9 and Git ≥ 2.28, uses only
the standard library, and is MIT-licensed.

**[Motivation](#motivation-a-clean-merge-a-stale-report) ·
[Design](#design) ·
[Copilot CLI](#attaching-to-the-github-copilot-cli) ·
[Key results](#key-results) ·
[Quick start](#quick-start) ·
[All experiments](EXPERIMENTS.md)**

## Motivation: a clean merge, a stale report

Two agents share a small sales project, as in the paper's Figure 1. The project's README
sets a sales target of $500.

| | Agent A: "reload the orders, update the report" | Agent B: "analyze this quarter's sales" |
|---|---|---|
| **reads** | `source/orders.csv`: three orders, $600 | `data.csv` at commit S0: two orders, $300 |
| **writes** | `data.csv` (three orders) and `results.md`: "Total sales: $600" | `analysis.md`: "Total sales: $300", "below target" |
| **publishes** | commit S1 | commit S2, which Git merges cleanly |

At S2, `results.md` says $600 and `analysis.md` says $300. No line conflicts, and no test
covers the analysis, so per-branch CI and a merge queue publish it too. In database terms,
B made a **stale read**: its analysis was derived from a version that A replaced before B
published. Databases catch stale reads by validating what each transaction read, but agent
tools record only what agents write. The paper's Table 2 compares the methods:

| Method | Isolates unfinished work | Detects stale reads | Tells a working agent | Keeps unaffected work | Gates publication |
|---|:-:|:-:|:-:|:-:|:-:|
| Git worktrees | ✓ | ✗ | ✗ | ✗ | ✗ |
| Merge queue | ✓ | ✗ | ✗ | ✗ | ✓ |
| MVCC + OCC (abort at commit) | ✓ | ✓ | ✗ | ✗ | ✓ |
| STORM (one shared workspace) | ✗ | ½ | ½ | ✓ | ✗ |
| Claim Plane (declared intents) | ✓ | ½ | ½ | ✓ | ✓ |
| **rtxn** | ✓ | ✓ | ✓ | ✓ | ✓ |

½: STORM rejects a stale write once and tells only its writer; Claim Plane notifies only the
dependents that agents declare in advance. rtxn's repair is advisory: only the checks verify it.

## Design

rtxn is a database that holds no project data. It holds only which version of each file
every agent relied on. Agents keep working in Git, and four operations keep their work
consistent:

| Operation | What rtxn does | Tables |
|---|---|---|
| **Record** | Each read, search, and write becomes a row. Nothing is checked, so no agent waits. | `read_set`, `predicate_read`, `write_set` |
| **Notify** | When a publication replaces versions, one join of the changed paths with the recorded reads finds every agent that relied on an old version. That agent gets the diff in its next tool result. | `notification` |
| **Admit** | Work is published only if everything it read is still current on `main` and the trusted checks pass on the merged result. Then `main` moves by compare-and-swap. | `publication`, `txn` |
| **Collect** | A finished transaction's rows and worktree are deleted once no interrupted publication awaits recovery. | all but `txn` |

```mermaid
flowchart LR
  A["Unmodified agents<br/>(Copilot CLI, Claude Code)"] -- "every tool call<br/>(hooks or MCP)" --> G["Gateway<br/>(one per agent)"]
  G -. "notices with diffs" .-> A
  G -- "reads, tentative writes" --> WT["Private worktrees"]
  G -- "record" --> DB[("Metadata store<br/>SQLite or PostgreSQL")]
  G -- "commit" --> C["Coordinator<br/>(only publisher)"]
  C -- "stale check, intent,<br/>notifications" --> DB
  C -- "test the candidate" --> V["Validator<br/>(trusted checks)"]
  C -- "CAS on main" --> R[("Protected Git repository")]
  R -. "ref guard: validated intent?" .-> DB
```

Only the coordinator moves `main`, and a Git hook refuses any ref update that the store has
not validated. `rtxn.recover` finishes publications interrupted by a crash, and `rtxn.gc`
collects finished transactions.

### Figure 1 under rtxn, from a recorded run

Two Copilot CLI sessions (Claude Opus 5.5) ran Figure 1 with rtxn attached by hooks. Both
agents used shell commands, from which the hooks inferred their reads. This table shows the
store's actual rows ([`logs/fig1/claude-opus-5.5/rtxn-r1/`](logs/fig1/claude-opus-5.5/rtxn-r1/)):

| Step | What happens | Rows in the store |
|---:|---|---|
| 1 | B reads `README.md` and `data.csv` with `cat` at S0 and sees two orders. | `read_set`: (B1, `data.csv`, blob `812d88a`) |
| 2 | B writes `analysis.md`: "Total sales: $300, Status: below target". The run's fixed interleaving holds B here until A's session ends. | `write_set`: (B1, `analysis.md`) |
| 3 | A copies `source/orders.csv` to `data.csv`, updates `results.md` to $600, and stops. | `write_set`: (A1, `data.csv`, `812d88a` → `8e3ac72`) |
| 4 | A's checks pass, and the coordinator moves `main` from S0 to S1. Joining the changed path `data.csv` with `read_set` finds B1. | `publication`: (A1, S0 → S1, PUBLISHED)<br/>`notification`: (B1, `data.csv`, `812d88a` → `8e3ac72`) |
| 5 | B stops. B1 read `data.csv` at `812d88a`, but `main` has `8e3ac72`, so the commit is **STALE**. The hook refreshes B's worktree to S1, keeps B's edits, and keeps B working with the message below. | `txn`: B1 now at S1<br/>`notification`: delivered |
| 6 | B rereads `data.csv` and rewrites `analysis.md`: "Total sales: $600, Status: above target". | `read_set`: (B1, `data.csv`, `8e3ac72`) |
| 7 | B stops. Its reads are current and the checks pass, so `main` moves from S1 to S2. | `publication`: (B1, S1 → S2, PUBLISHED) |

This is what B saw at step 5:

```text
[rtxn] Your changes were not published: another agent published a new version (S1) of files
you read. Your working directory now shows that version, with your own edits kept. Update
anything that depends on these changes, then finish.

data.csv changed in S1: 1 changed line(s)
--- a/data.csv
+++ b/data.csv
@@ -1,3 +1,4 @@
 order,amount
 1,100
 2,200
+3,300
```

The checks in this task are the repository's own tests, which do not cover the analysis.
Only the stale read stopped B. In the same model's runs under Git and under the merge queue
(`git-r2`, `mq-r2`), B's stop passed and the stale analysis was merged.

**What rtxn guarantees.** The guarantees cover the reads rtxn records. Worktrees are
private, and only the coordinator publishes.

* Work published without a refresh read only current versions. Those histories are
  therefore serializable in publication order, as under OCC.
* A notified agent must refresh first, which shows it every replaced version. After that,
  the checks are the only gate. A wrong repair passes unless a check fails.
* rtxn does not record a read that bypasses the gateway. With hooks, rtxn infers a shell
  command's reads from the tracked files it names. This is best effort.

[One transaction, step by step](rtxn/README.md#one-transaction-step-by-step) shows the
loop that every agent task runs and the store operation of each step.

### Attaching to the GitHub Copilot CLI

rtxn needs no change to the agent product. It can attach in three ways:

| Attachment | What rtxn sees | Workspace | Entry point |
|---|---|---|---|
| **Hooks**, a worktree per agent | every successful tool call (`postToolUse`) and every attempt to finish (`agentStop`) | a private Git worktree; only the coordinator moves `main` | `python3 -m rtxn.hooks post\|stop` |
| **Hooks**, one shared directory | the same calls; rtxn finds writes by scanning the directory | one directory for all agents, as in STORM; no isolation | `python3 -m rtxn.shared post\|stop` |
| **MCP server** and a skill | the agent calls rtxn's ten tools (`read`, `write`, `commit`, …) | a private Git worktree | `python3 -m rtxn.agent_config` |

With hooks, the agent keeps the product's own shell, file, and search tools, and its prompt
need not mention rtxn.

* **Post hook.** After each tool call, the post hook records the files the call read and
  adopts the worktree's edits as tentative writes. It also returns any pending
  notification, with its diff, as extra context on that tool result.
* **Stop hook.** The stop hook commits. If the commit is not published, the hook keeps the
  agent working and tells it what to repair.

Hooks only observe, and a failing hook fails open. The coordinator validates every
publication, and only the coordinator can move `main`.

The pilots write the following file into each agent's worktree as
`.github/hooks/rtxn.json`. `ENV` is the environment from `rtxn.env.bootstrap()` and
`CHECKS` is the directory of trusted checks. See `prepare_rtxn()` in
[`pilot/native.py`](pilot/native.py).

```json
{
  "version": 1,
  "hooks": {
    "postToolUse": [{
      "type": "command", "exec": "/path/to/python3", "cwd": "/path/to/rtxn",
      "args": ["-B", "-m", "rtxn.hooks", "post", "--root", "ENV",
               "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]
    }],
    "agentStop": [{
      "type": "command", "exec": "/path/to/python3", "cwd": "/path/to/rtxn", "timeoutSec": 300,
      "args": ["-B", "-m", "rtxn.hooks", "stop", "--root", "ENV",
               "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]
    }]
  }
}
```

`--mode ctr` and `--mode occ` run the same hooks as the commit-time-repair and
abort-and-restart baselines, and adding `sessionStart` (`rtxn.hooks start`) delivers
stale-note diffs before turn 1. In the 132 live sessions attached this way, the CLI ran the
post hook after each of the 3,274 successful tool calls. See
[Connecting a coding agent](rtxn/README.md#connecting-a-coding-agent-mcp--skill--settings)
for the MCP setup and
[`pilot/README.md`](pilot/README.md#agent-products-attached-by-hooks) for the live runs'
setup.

## Key results

### 1. Real agents in the unmodified GitHub Copilot CLI

Copilot CLI 1.0.107 sessions worked with the product's own tools and prompts mentioning
neither rtxn nor other agents. Four models (Claude Haiku 4.5, Claude Opus 5.5, Gemini 4
Carbon, and GPT-6.2 Sol) ran each method three times across three tasks, judged by held-out
tests.

* **Report (Figure 1).** B is held after its first analysis until A's session has ended, so
  the analysis is always stale while B still works. The repository's own tests, run at
  each stop, do not cover it.
* **Semantic pair.** Two features of CooperBench's Click task 2800 merge cleanly but break
  each other. Every check runs the held-out tests.

Each cell counts runs out of 12 (four models × three runs):

| Method | Report: stale analysis published ↓ | Report: correct ↑ | Pair: broken `main` ↓ | Pair: correct ↑ |
|---|:-:|:-:|:-:|:-:|
| Git worktrees, CI per branch | 12 | 0 | 8 | 0 |
| Merge queue | 12 | 0 | 0 | 11 |
| STORM, with CI | 7 | 5 | 2 | 10 |
| CTR (rtxn without notification) | – | – | 0 | 11 |
| OCC (abort and restart) | – | – | 0 | 12 |
| **rtxn**, a worktree per agent | **0** | **12** | **0** | **12** |
| **rtxn**, one shared directory | **0** | 11 | – | – |

* **Of the methods run on the report, only rtxn caught the stale analysis.**
  * Git and the merge queue cannot catch it: the branches merge cleanly, and no test
    covers the analysis.
  * STORM checks the versions an agent viewed only when that agent writes again through
    STORM's editor. B had already written its analysis before A's change, so STORM
    published the stale analysis in 7 runs. In STORM's 5 correct runs, B reread
    `data.csv` on its own.
  * rtxn told B when it stopped (16 runs) or while it worked (7 runs), and B fixed the
    analysis every time. The one failed shared-directory run is A's failure: A misread its
    source and changed nothing.
  * In an earlier pilot with Claude Haiku 4.5, CTR and OCC also caught the stale analysis,
    because they validate reads at commit.
* **On the semantic pair, any check of the combined result catches the conflict.** rtxn,
  OCC, CTR, the merge queue, and STORM with CI all caught it. Their few failures all came
  from Haiku's agent B giving up after six blocked stops, and after that only STORM left
  B's failing edits in place. Per-branch CI let the conflict through, and Git published the
  broken merge in 8 runs.
* **Cross-session note (`AGENTS.md`).** Scripted setup transactions write `AGENTS.md` from
  `point_lookup.csv` (210 µs, 2.1×), fix the B-tree to update `point_lookup.csv` (130 µs,
  1.3×), and run `rtxn.gc` (which collects finished transactions while keeping
  `note:AGENTS.md` pinned) before a live session C drafts `paper/eval.tex`. Under Git, Haiku
  trusted the stale `AGENTS.md` in 3 of 3 runs (`3/12` stale overall), while Opus, Gemini,
  and Sol checked the CSV (and in 7 of 9 runs inspected `git log`/`show`) to resolve the
  contradiction. With rtxn's `sessionStart` warning, `0/12` published a stale claim and the
  frontier models used 8 to 22% fewer AI credits.
* **Cost.** Within each model, rtxn used 0.7 to 1.1 times the merge queue's AI credits on
  the pair, 0.9 to 1.3 times Git's on the report (1.0 to 1.3 with worktrees), and 0.78 to
  1.05 times Git's on the note task.
* **Scope.** Three tasks and three runs per model show that rtxn catches stale outputs and
  stale 1-hop notes that no test covers. They do not show how often such outputs arise.
  [Setup, per-model tables, and traces →](EXPERIMENTS.md#live-runs-in-the-github-copilot-cli)

### 2. Scripted replay of 199 real CooperBench features

Scripted agents replayed each feature's gold patch as tool calls under one scheduler:

* all 652 feature pairs and 374 groups of 3 to 8 features from CooperBench's 30 tasks;
* three seeds and eight methods, 24,624 runs in total.

The replay measures the protocol, not the models. Makespan is the number of scheduler
rounds until every feature is published, relative to running the features one at a time.

| Method | Makespan ↓, 2 features | Makespan ↓, 8 features | Published a broken feature | Extra calls, pairs (% of plan) | Idle, pairs (% of plan) |
|---|:-:|:-:|---|:-:|:-:|
| Git worktrees | 0.94 | 0.82 | in all 27 semantic-pair runs | 33 | 0 |
| Merge queue | 0.94 | 0.82 | never | 33 | 0 |
| Claim Plane | 0.98 | 0.83 | never | 12 | 37 |
| STORM | 0.76 | 0.55 | in 9 of 27 semantic-pair runs | 21 | 13 |
| OCC | 1.16 | 1.11 | never | 54 | 0 |
| Commit-time repair (CTR) | 0.93 | 0.69 | never | 30 | 0 |
| **rtxn** | **0.83** | **0.62** | **never** | 21 | **0** |

* Of the methods that never published a broken feature, rtxn had the lowest makespan at
  every group size, 10 to 11% lower than CTR. It never discarded work or idled.
* STORM had a lower makespan but published broken features. In 70% of its runs, an agent
  built on another agent's unfinished edits, or the agents' writes interleaved. Streaming
  CoAgent (`0.79` on pairs) exposed uncommitted intermediate writes (`G1b`) in 91% of runs,
  while isolating CoAgent on worktrees with a gate eliminated `G1b` at `0.88` rounds (`2.2`
  idle turns waiting on slower launch-order predecessors vs. `0.83` and `0` idle for rtxn).
* Across all 40 disjoint-file producer–consumer contracts of AsynCodeBench (5 seeds = 200
  unforced runs per method, per-module checks only), the producer published while the
  consumer was in flight in 103 runs: Git and the merge queue published stale outputs in all
  103 (`100%`) and STORM in `3.6%`, while OCC (`0.89` rounds), CTR (`0.78`), and rtxn
  (`0.70`) published `0`. In the 97 runs where the consumer published first, registering
  consumer files as `NOTE` views flagged all 97 (`0%` unflagged stale vs. `48.5%` under
  transaction-only methods).
* The agents replay finished patches, and each repair has a fixed cost. So the replay
  shows when each method finds conflicts and how much work it redoes, not how well a model
  repairs. [Full tables →](EXPERIMENTS.md#comparison-on-cooperbench-make-bench-cooperbench-paper-52-figs-6-7)

### 3. Robustness and cost

These results also come from scripted runs.

| Question | Answer | More |
|---|---|---|
| Which mechanisms matter? | Without dependency tracking, 65% of features were lost. Without the gate, 37% of runs with a semantic pair published a broken feature. Makespan rose from 0.79 to 0.88 without notification (that is, CTR) and to 1.18 without repair (OCC). | [ablation](EXPERIMENTS.md#ablation-crashes-dead-agents-and-serialization-order-make-bench-robust-paper-53-table-2) |
| Does a crash lose notifications? | rtxn's coordinator was killed inside 2,052 publications, and none of the 3,404 notifications owed was lost. Recording the intent after publishing instead lost 307 of 3,548. Restarting STORM's manager with its caches kept accepted 171 stale writes and lost 231 features. | [crashes](EXPERIMENTS.md#ablation-crashes-dead-agents-and-serialization-order-make-bench-robust-paper-53-table-2) |
| Can an agent forge its way past? | rtxn blocked or caught 9 of the 13 attacks on its metadata. STORM stopped 1 of 7, and Claim Plane 2 of 7. | [forged metadata](EXPERIMENTS.md#forged-metadata-make-bench-forge-paper-53) |
| Why a database? | SQLite and PostgreSQL kept every invariant with 64 processes and recovered from every killed process. An unlocked JSON file was corrupted from 4 processes on, and per-agent logs lost updates. | [metadata store](EXPERIMENTS.md#metadata-store-database-versus-files-make-bench-store-paper-45-and-55-fig-5-d) |
| What does it cost? | Recording a read or write takes 11 to 14 ms. Finding the transactions that a publication affects among 10,000 active ones takes 76 ms. Validation is 78 to 98% of a commit. | [overhead](EXPERIMENTS.md#overhead-of-the-transaction-layer-make-bench-overhead-paper-55-fig-5-a-b) |

[EXPERIMENTS.md](EXPERIMENTS.md) has every experiment: setup, full tables, invariants,
commands, and limitations.

## Quick start

You need Python ≥ 3.9, Git ≥ 2.28, and `make`.

```bash
make test      # unit and end-to-end tests
make example   # the code example in six modes: 27 checked outcomes
make stress    # three stress cases: 37 checks
make check     # what CI runs, about 2 minutes
make help      # every target
```

You can rebuild the live runs' tables from the recorded sessions without calling any model:

```bash
python3 -B -m pilot.fig1_summary     # Figure 1 under five methods: results/fig1*
python3 -B -m pilot.cooper_summary   # the CooperBench pair: results/cooper.csv, cooper_*
python3 -B -m pilot.notes_summary    # cross-session stale note: results/notes*
```

New sessions need the Copilot CLI and cost AI credits. The benchmarks need
[uv](https://docs.astral.sh/uv/), PostgreSQL, STORM and Claim Plane at pinned commits, or
the CooperBench checkouts. See
[Reproducing the results](EXPERIMENTS.md#reproducing-the-results).

## Repository map

| Path | What it is |
|---|---|
| [`rtxn/`](rtxn/) | The prototype. It has a gateway (an MCP server or the product's hooks), a metadata store on SQLite or PostgreSQL (7 tables), dependency checks, persistent `NOTE` holders (`notes.py`), a coordinator, a validator, a Git ref guard, recovery, and GC. See [components](rtxn/README.md#components). |
| [`pilot/`](pilot/) | LLM runs: the live runs in the Copilot CLI (`fig1.py`, `cooper.py`, `notes.py`, `native.py`) and the MCP pilot, with their tasks, hooks, checks, and summarizers |
| [`bench/`](bench/) | The CooperBench replay under eight methods plus CoAgent and unforced cross-file AsynCodeBench (`xfile.py`); its ablation, crash, order, and forgery runs; many agents; overhead; concurrent processes; and the metadata store |
| [`example/`](example/) | The code example in six modes and three stress cases, with hidden acceptance tests |
| [`results/`](results/) | Every CSV file behind the tables and figures |
| [`logs/`](logs/) | The raw sessions of every LLM run, and a record of every scripted run |
| [`figures/`](figures/) | Figures generated from `results/`, with checksums in `manifest.json` |
| [`tests/`](tests/) | Unit and end-to-end tests (standard-library `unittest`) |
| [`eval/`](eval/) | Setup of the CooperBench and AsynCodeBench checkouts and of the baselines (STORM and Claim Plane) |
| [`scripts/`](scripts/) | Run recording, generation of figures and tables, the reproduction check, and PostgreSQL helpers |
| [`agent/SKILL.md`](agent/SKILL.md) | The skill given to agents that use rtxn's MCP tools |
| [`EXPERIMENTS.md`](EXPERIMENTS.md) | Every experiment: setup, full tables, and commands |
| [`ARTIFACT.md`](ARTIFACT.md) | For reviewers: the claims, the commands that check them, and their expected output |
| [`LOG.md`](LOG.md) | Research log: what was run and decided, when, and why |

## Limitations

* **Agents.** The replay and the benchmarks use scripted agents. Real agents ran three tasks,
  with four models and three runs each.
* **Reads outside the gateway.** rtxn sees only reads that pass through its gateway. With
  hooks, it infers a shell command's reads from the tracked files the command names.
* **Correctness.** The checks only approximate correctness. After a refresh, rtxn shows the
  agent every change, but it cannot prove the agent's repair right.
* **Notes and published outputs.** `rtxn.notes` flags direct 1-hop repository notes (such as
  `AGENTS.md`) at `sessionStart`, keeping their `read_set` pinned across `rtxn.gc`. Keeping
  arbitrary published files and multi-hop derivations valid after commit remains the paper's
  open problem.
* **Deployment.** Everything ran on one host, as the invoking user, with cooperative agents.
  rtxn is a research prototype and has not been deployed.

For details, see [EXPERIMENTS.md](EXPERIMENTS.md#limitations) and
[Scope and limitations](rtxn/README.md#scope-and-limitations).

## License

[MIT](LICENSE).
