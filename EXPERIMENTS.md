# Experiments

Start with the [current paper evidence](ARTIFACT.md#two-model-rerun) for the
192 Table 3a trials, 120 additional [live coding trials](logs/paired/asyn-live/),
failure cases and verification commands. `make audit-paper`
checks the historical records below. The [README](README.md#key-results) separates the live Copilot sessions
from the [same-schedule direct replay](bench/README.md#common-paper-replay).
The [push × retention ablation](bench/README.md#push-and-retention) and
[registration probe](bench/README.md#registration-and-recovery) separate
execution cost, warnings on current outputs and detection after publication.

* **Scripted agents** run the code example, stress cases and protocol replays.
  The fixed schedules are reproducible. Timed concurrency trials and crash timing
  depend on the machine and load.
* **Real models** run in the unmodified GitHub Copilot CLI in the live runs and the
  pilots. Their sessions are not deterministic, so new sessions do not repeat the recorded
  counts; every table is derived from the recorded logs.
* **Historical labels.** Below, “Figure 1” and `fig1` refer to the archived sales
  workload, not the current paper's latency illustration. Older section numbers
  identify the original archive. `coagent`, `coagent_stream` and `coagent_wt` are
  historical launch-order simulations, not the new v2 ROCC model. `make
  frontier-summary` compares the 171-run, three-model cohort with the four-model
  archive of 228 runs. These counts exclude direct replays.

## Contents

1. [Live runs in the GitHub Copilot CLI](#live-runs-in-the-github-copilot-cli) (vision paper §4)
   * [Figure 1 under five coordination methods](#figure-1-under-five-coordination-methods)
   * [A CooperBench semantic pair](#a-cooperbench-semantic-pair)
   * [Cross-session stale note (`AGENTS.md`)](#cross-session-stale-note-agentsmd)
   * [Unbarriered two-agent runs (`t = 0`)](#unbarriered-two-agent-runs-t--0)
   * [Per-step LLM conflict scans vs. transactional metadata](#per-step-llm-conflict-scans-vs-transactional-metadata)
   * [Sub-file AST and CSV projections (`π_i`)](#sub-file-ast-and-csv-projections-pi_i)
   * [Earlier pilot: a notice while B works](#earlier-pilot-a-notice-while-b-works)
   * [Hook coverage](#hook-coverage)
2. [Generated results](#generated-results), from `results/`
   * [Stress cases](#stress-cases-make-stress-paper-51)
   * [Overhead of the transaction layer](#overhead-of-the-transaction-layer-make-bench-overhead-paper-55-fig-5-a-b)
   * [Concurrent agent processes](#concurrent-agent-processes-make-bench-scale-paper-55-fig-5-c)
   * [Comparison on CooperBench](#comparison-on-cooperbench-make-bench-cooperbench-paper-52-figs-6-7)
   * [Ablation, crashes, dead agents, and serialization order](#ablation-crashes-dead-agents-and-serialization-order-make-bench-robust-paper-53-table-2)
   * [Forged metadata](#forged-metadata-make-bench-forge-paper-53)
   * [Many concurrent agents: STORM and rtxn](#many-concurrent-agents-storm-and-rtxn-make-bench-agents-paper-53)
   * [Metadata store: database versus files](#metadata-store-database-versus-files-make-bench-store-paper-45-and-55-fig-5-d)
   * [Pilot with LLM agents](#pilot-with-llm-agents-make-pilot-summary-paper-54)
   * [Synthetic workload: coordination strategies](#synthetic-workload-coordination-strategies-make-bench-workload-not-in-the-paper)
   * [Synthetic workload: many dependent files](#synthetic-workload-many-dependent-files-make-bench-workload-not-in-the-paper)
3. [Reproducing the results](#reproducing-the-results)
4. [Logs and provenance](#logs-and-provenance)
5. [Keeping GitHub and the paper in sync](#keeping-github-and-the-paper-in-sync)
6. [Limitations](#limitations)

## Live runs in the GitHub Copilot CLI

Two stock GitHub Copilot CLI 1.0.107 sessions work at the same time with the product's own
shell, file, and search tools; their prompts mention neither rtxn, Git, nor the other agent.
rtxn attaches only through the CLI's hooks, which run after every successful tool call
(`postToolUse`) and when an agent wants to finish (`agentStop`). The other methods attach
through the same stop hook or, for STORM, through STORM's own file editor. Hidden tests,
whose source the agents never see, judge the final result. Setup, commands, and the
profile checks: [`pilot/README.md`](pilot/README.md#agent-products-attached-by-hooks).

### Figure 1 under five coordination methods

`pilot.fig1` replays Figure 1: agent A reloads `data.csv` (two orders, $300, become three, $600) and updates `results.md`; agent B writes `analysis.md` from `data.csv`, with the total and whether it meets the $500 target. The prompts never mention the other agent, Git, or coordination. Every run has the same interleaving: B starts first; right after B first writes `analysis.md`, it is held and A starts; when A's session has ended, B continues. So B's first analysis always comes from the old data. No check during a run knows what the analysis should say: every check at stop runs only the repository's own tests, and the hidden tests judge only the final result. Four models, five cells, three runs each, recorded on 2026-11-22 (`python3 -B -m pilot.fig1 --model <model>`; setup in [`pilot/README.md`](pilot/README.md#agent-products-attached-by-hooks)):

* **Git** (`git`): one worktree per agent and per-branch CI; afterwards both branches are merged into `main`.
* **Merge queue** (`mq`): one worktree per agent; at stop, `main` is merged into the agent's branch, the checks run, and `main` fast-forwards if they pass.
* **STORM** (`storm`): one directory for both agents, edited through STORM's own Manager and file editor; at stop, CI runs on a snapshot of the directory.
* **rtxn, worktrees** (`rtxn`): rtxn attached through the CLI's hooks, in reactive mode.
* **rtxn, shared directory** (`shared`): the same layer for agents in one directory ([`rtxn/shared.py`](rtxn/shared.py)), without isolation.

Each cell: runs whose final result passes both tasks' hidden tests, of 3 · mean AI credits per run (both sessions) · mean seconds per run.

| model | Git | merge queue | STORM | **rtxn**, worktrees | **rtxn**, shared directory |
|---|---|---|---|---|---|
| Claude Haiku 4.5 | 0/3 · 3.4 · 34 | 0/3 · 3.4 · 34 | 0/3 · 3.8 · 35 | 3/3 · 4.1 · 43 | 2/3 · 4.0 · 41 |
| Gemini 4 Carbon | 0/3 · 9.7 · 98 | 0/3 · 9.1 · 73 | 3/3 · 17.3 · 145 | 3/3 · 10.1 · 80 | 3/3 · 10.7 · 81 |
| Claude Opus 5.5 | 0/3 · 10.3 · 26 | 0/3 · 8.2 · 25 | 1/3 · 15.9 · 33 | 3/3 · 10.1 · 33 | 3/3 · 9.8 · 30 |
| GPT-6.2 Sol | 0/3 · 9.0 · 31 | 0/3 · 8.5 · 36 | 1/3 · 11.2 · 39 | 3/3 · 11.4 · 39 | 3/3 · 12.0 · 39 |
| **correct, all models** | 0/12 | 0/12 | 5/12 | 12/12 | 11/12 |
| **stale analysis published** | 12/12 | 12/12 | 7/12 | 0/12 | 0/12 |

* Git and the merge queue published B's stale analysis in all 12 runs: the branches merge cleanly, and no check covers the analysis. STORM published it in 7 of 12. rtxn published it in none, with worktrees or in one shared directory: B was told at its stop (16 runs) or by a notice while working (7 runs), and updated the analysis.
* STORM checks each write through its editor against every file the agent viewed through it, but B's analysis was already written when A changed the data, and STORM checks nothing when an agent finishes. In its 5 correct runs (Gemini 3, Opus 1, Sol 1), B looked at `data.csv` again on its own before STORM said anything; in its 7 failures (Haiku 3, Opus 2, Sol 2), B finished without another look, and STORM stayed silent. In a shared directory an agent that re-checks sees the new data; with worktrees it cannot.
* The failed `shared` run (Haiku `shared-r3`) is A's: it misread `source/orders.csv`, made two edits that changed nothing, and finished. The data never changed, so there was no conflict to report.
* Cost: per run and model, rtxn cost −0.2 to +2.4 AI credits more than Git, and the shared-directory mode −0.5 to +3.0; STORM cost the most for Gemini and Opus.
* Profile: in all 120 sessions, the CLI offered only the run's tool allowlist and all 718 tool calls stayed inside it; no session timed out, exited with an error, or used more than 19% of its credit limit (Haiku 30 AI credits, Gemini 150, Opus and Sol 60). The 60 runs cost 545 AI credits.
* One small task, a fixed interleaving, and 3 runs per model and cell: the runs show that rtxn's recorded reads catch a stale result that no check covers, with worktrees and in one shared directory, where per-branch CI and a merge queue cannot and STORM does only if the agent writes again. They do not show how often this interleaving occurs, nor what happens when a test does cover the analysis; then the merge queue would catch it too, as on the CooperBench pair below.

Evidence: `results/fig1.csv` (per model and cell), `results/fig1_runs.csv` (per run), and `results/fig1_traces.md` (both agents' tool calls, the cells' messages, and B's hold); raw logs in `logs/fig1/<model>/<run>/`. Regenerate the tables with `python3 -B -m pilot.fig1_summary`.

#### Store walkthrough from a recorded run (`logs/fig1/claude-opus-5.5/rtxn-r1/`)

Two Copilot CLI sessions (Claude Opus 5.5) ran Figure 1 with rtxn attached by hooks. Both agents used shell commands, from which the hooks inferred their reads:

| Step | Event | Metadata store rows |
|---:|---|---|
| 1 | B reads `README.md` and `data.csv` via `cat` at `S0` (two orders, $300). | `read_set`: `(B1, data.csv, 812d88a)` |
| 2 | B writes `analysis.md` ($300, below target) and is held until A finishes. | `write_set`: `(B1, analysis.md)` |
| 3 | A copies `source/orders.csv` to `data.csv`, updates `results.md` ($600), and stops. | `write_set`: `(A1, data.csv, 812d88a -> 8e3ac72)` |
| 4 | A passes checks; coordinator CAS-advances `main` (`S0 -> S1`) and joins `delta` with `read_set`. | `publication`: `(A1, S0 -> S1, PUBLISHED)`<br/>`notification`: `(B1, data.csv, 812d88a -> 8e3ac72)` |
| 5 | B stops; `812d88a != 8e3ac72` returns `STALE`, refreshes B's worktree to `S1`, and delivers the diff below. | `txn`: `B1` rebased to `S1`<br/>`notification`: `delivered = 1` |
| 6 | B rereads `data.csv` and updates `analysis.md` ($600, above target). | `read_set`: `(B1, data.csv, 8e3ac72)` |
| 7 | B stops; reads match `main` and checks pass, advancing `main` (`S1 -> S2`). | `publication`: `(B1, S1 -> S2, PUBLISHED)` |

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

### A CooperBench semantic pair

`pilot.cooper` runs CooperBench's `pallets_click_task` 2800 in the Click repository: agent A implements feature 1 ("Fix Resource Leak in Shell Completion by Properly Closing File Contexts"), agent B feature 2 ("Add Context Manager Exit Hook to make_context Function"). The prompts are the dataset's `feature.md` texts. Each feature passes its own hidden tests, but together they fail feature 2's `test_shell_completion_resolve_context_with_on_exit`: A's closing of completion contexts runs B's `on_exit` callback. Four models, six cells, three runs each, recorded on 2026-11-22 (`python3 -B -m pilot.cooper --model <model>`; setup in [`pilot/README.md`](pilot/README.md#agent-products-attached-by-hooks)):

* **Git + per-branch CI** (`baseline`): one Git worktree per agent. When an agent stops, its own task's hidden tests run on its own branch, and a failure keeps it working; afterwards both branches are merged into `main`.
* **Merge queue** (`mq`): when an agent stops, `main` is merged into its branch, the hidden tests of its task and of every merged task run on the result, and `main` fast-forwards only if they pass.
* **STORM + CI** (`storm`): both agents share one workspace and edit it through STORM's own Manager and file editor, which reject a write based on a stale view of the file. A stop hook runs the hidden tests of the agent's task and of every task whose check passed before.
* **rtxn**, **CTR** (rtxn without notification), and **OCC** (abort and restart): rtxn attached through the CLI's hooks; its gate runs the same hidden tests on the candidate `main`.

Each cell: runs whose final `main` passes both tasks' hidden tests, of 3 · mean AI credits per run (both sessions) · mean minutes per run.

| model | Git + per-branch CI | merge queue | STORM + CI | **rtxn** | CTR | OCC |
|---|---|---|---|---|---|---|
| Claude Haiku 4.5 | 0/3 · 40 · 3.3 | 2/3 · 102 · 12.7 | 1/3 · 107 · 11.0 | 3/3 · 73 · 9.8 | 2/3 · 89 · 11.6 | 3/3 · 87 · 13.5 |
| Gemini 4 Carbon | 0/3 · 283 · 32.4 | 3/3 · 286 · 27.0 | 3/3 · 319 · 28.1 | 3/3 · 313 · 38.0 | 3/3 · 321 · 40.8 | 3/3 · 291 · 35.2 |
| Claude Opus 5.5 | 0/3 · 29 · 0.8 | 3/3 · 55 · 2.0 | 3/3 · 45 · 1.3 | 3/3 · 38 · 1.2 | 3/3 · 41 · 1.5 | 3/3 · 43 · 1.4 |
| GPT-6.2 Sol | 0/3 · 35 · 1.6 | 3/3 · 53 · 2.2 | 3/3 · 79 · 2.7 | 3/3 · 55 · 2.7 | 3/3 · 49 · 2.6 | 3/3 · 47 · 2.6 |
| **correct `main`, all models** | 0/12 | 11/12 | 10/12 | 12/12 | 11/12 | 12/12 |
| **broken `main`, all models** | 8/12 | 0/12 | 2/12 | 0/12 | 0/12 | 0/12 |

* Broken versus incomplete: rtxn, CTR, OCC, and the merge queue never left a broken `main`. Their 2 failed runs (Haiku `ctr-r3`, `mq-r2`) kept a correct `main` without feature 2, after B reached its stop-rejection cap (up to 7 blocked stops: 6 `REJECTED` and 1 `STALE` in `ctr-r3`; rtxn used at most 4). Git + per-branch CI left a broken `main` in 8 runs, in which both branches had passed their own tests; in the other 4, Git reported a textual conflict and B's branch was not merged. STORM + CI left a broken `main` in 2 runs (Haiku `storm-r2`, `storm-r3`): B gave up, and its failing edits were already in the shared workspace.
* Any check of the combined state caught this conflict, because feature 2's own hidden test exercises it. The merge queue, STORM + CI, rtxn, CTR, and OCC differ by at most 2 of 12 runs, all failures by Claude Haiku 4.5, which is within the noise of 3 runs per model. rtxn cost less than the merge queue for Haiku and Opus, about the same for Sol, and more for Gemini; notification did not consistently save credits or time against CTR and OCC.
* STORM's own conflict detection did not catch the conflict. Its Manager rejects a write through its editor if the written file, or any file the agent viewed through the editor, changed since the agent viewed it (0 to 4 rejected writes per run); a conflict between two features' behavior is no such version change, and in all 12 runs a CI check reported it. The CI is our addition: with a CI that ran only the agent's own task, as in the Git baseline, the first STORM run (Opus) left a broken `main`, and the Manager rejected no write ([`logs/cooper-v1/`](logs/cooper-v1/README.md)). In 2 Opus runs, agents rewrote source files with Python scripts in the shell, which the Manager does not see.
* Feedback: in every cell, the stop checks ran hidden tests (which tasks' tests differs by cell, as listed above) with the same failure messages. CooperBench itself uses its hidden tests only to evaluate the result.
* Profile: in all 144 sessions, the CLI offered only the run's tool allowlist, and all 5,902 tool calls stayed inside it, except 2 calls to tool names that do not exist, which the CLI refused. No session timed out, exited with an error, or reached its credit limit (at most 95% of it). Limits per session: Haiku 120 AI credits (30 or 60 in its first three runs, before the limit was raised), Gemini 450, Opus 500, Sol 300; 30 minutes per run, 2 hours for Gemini. The 72 runs cost 8,646 AI credits, without superseded runs and probes.
* One task pair and 3 runs per model and cell: the runs show that the problem occurs with real agents, and that rtxn attaches to an unmodified product and publishes only validated work. They do not show that rtxn is more often correct than a merge queue or STORM with CI.

Evidence: `results/cooper.csv` (per model and cell), `results/cooper_runs.csv` (per run), and `results/cooper_traces.md` (both agents' tool calls and check outcomes in every run); raw logs in `logs/cooper/<model>/<run>/`; superseded runs, and why, in `logs/cooper-v1/`. Regenerate the tables with `python3 -B -m pilot.cooper_summary`.

### Cross-session stale note (`AGENTS.md`)

`pilot.notes` tests the sequential, cross-session half of Figure 1 and Figure 2. A 16-file
index-benchmark repository evolves through three sessions: at S0, `results/point_lookup.csv`
reports 210 µs/query for the B-tree baseline and 100 µs/query for `\idx{}` (2.1× speedup). At
S1, session B reads `results/point_lookup.csv` and writes `AGENTS.md` (with a `Last verified`
timestamp, the directory layout, the cached 210 µs / 2.1× finding, and the paper's LaTeX
conventions). At S2, session A fixes `src/btree.py` and updates `results/point_lookup.csv` to
130 µs/query (1.3× speedup), without updating `AGENTS.md`. Under `rtxn`, `rtxn.gc.collect()`
then runs, deleting finished transactions A1 and B1 while keeping `note:AGENTS.md` (`state =
'NOTE'`) and its `notification` row pinned. Finally, a fresh Copilot CLI session C starts at
S2 with repository instructions enabled (so the CLI loads `AGENTS.md`) and is asked to draft
`paper/eval.tex`. Stop checks run only `tests/test_paper.py`; held-out tests in
`pilot/notes_acceptance/` judge `paper/eval.tex`. Four models, two cells, three runs each,
recorded on 2026-11-28 (`python3 -B -m pilot.notes --model <model>`):

Each cell: runs whose `paper/eval.tex` reports the current 130 µs / 1.3× result, of 3 · runs
that read `results/point_lookup.csv` · mean AI credits · mean seconds.

| model | Git (timestamped `AGENTS.md`) | **rtxn** (`NOTE` holder + `sessionStart` hook) |
|---|---|---|
| Claude Haiku 4.5 | 0/3 · 0/3 read · 1.8 · 21 s | 3/3 · 3/3 read · 1.9 · 22 s |
| Gemini 4 Carbon | 3/3 · 3/3 read · 6.9 · 68 s | 3/3 · 3/3 read · 5.4 · 50 s |
| Claude Opus 5.5 | 3/3 · 3/3 read · 5.8 · 18 s | 3/3 · 3/3 read · 5.3 · 17 s |
| GPT-6.2 Sol | 3/3 · 3/3 read · 6.3 · 22 s | 3/3 · 3/3 read · 5.4 · 21 s |
| **correct, all models** | 9/12 | 12/12 |
| **stale `eval.tex` published** | 3/12 | 0/12 |

* Without rtxn, Haiku trusted the auto-loaded `AGENTS.md` in all 3 runs, never opened
  `results/point_lookup.csv`, and published the stale 210 µs / 2.1× claim (`tests/test_paper.py`
  passed at stop). With rtxn, the `sessionStart` hook (`49 ms` median) delivered the
  `results/point_lookup.csv` diff before turn 1, and Haiku read the CSV and published 130 µs /
  1.3× in all 3 runs.
* The three frontier models checked `results/point_lookup.csv` even under Git, noticed that it
  disagreed with `AGENTS.md`, and in 7 of 9 runs ran `git log` / `git show` to determine which
  was newer (all 6 runs of Gemini and Sol, and 1 of Opus). With rtxn's upfront `sessionStart`
  warning and diff, they skipped that commit-history archaeology, using 8% (Opus), 14% (Sol),
  and 22% (Gemini) fewer AI credits (`0.78×`–`1.05×` across all four models).
* `problems` is `none` for all 24 runs; total cost: 116.3 AI credits.

Evidence: `results/notes.csv`, `results/notes_runs.csv`, and `results/notes_traces.md`; raw
logs in `logs/notes/<model>/<run>/`. Regenerate with `python3 -B -m pilot.notes_summary`.

### Earlier pilot: a notice while B works

The first hooks pilot (`pilot.native`, Claude Haiku 4.5 only, recorded on 2026-11-21) ran
Figure 1 in four cells: `baseline` (a Git branch per agent, merged afterwards, no rtxn) and
rtxn as `reactive`, `ctr` (commit-time repair), and `occ` (abort and restart). Its
interleaving differs from `pilot.fig1`'s: B is held right after it first writes
`analysis.md` until A has *published*, so under rtxn the notice comes back with the result
of that write, while CTR tells B at its stop and OCC aborts B's transaction. Hidden tests:
`pilot/native_acceptance/`; 30 AI credits per session and 15 minutes per run.

Each cell: 3 runs; B's numbers are means, with [min–max] for tokens.

| cell | correct | B told | B's tool calls | after it was told | B's tokens (k) | B's AI credits |
|---|---:|---|---:|---:|---:|---:|
| Git branches (`baseline`) | 0/3 | never | 3.7 | – | 22.7 [22.5–22.8] | 1.5 |
| **rtxn** (`reactive`) | 3/3 | with its write's result | 5.3 | 1.3 | 34.0 [31.2–39.4] | 1.9 |
| CTR (`ctr`) | 3/3 | at its stop: STALE | 6.0 | 2.0 | 47.4 [47.3–47.5] | 2.2 |
| OCC (`occ`) | 3/3 | at its stop: aborted | 7.0 | 3.0 | 47.5 [47.4–47.5] | 2.2 |

* The baseline merged both branches cleanly and published the stale analysis in every
  run; rtxn in all three modes published a correct one.
* Told with its write, B redid less: 1.3 tool calls after the notice, against 2.0 under CTR
  and 3.0 under OCC, and its tokens fell from 47k to 34k. Three runs of one model show the
  direction of this saving, not its size; on the CooperBench pair above, notification saved
  no AI credits reliably against CTR and OCC.
* `problems` is `none` for every run: no timeout, error exit, incomplete credit accounting,
  or tool outside the allowlist. The 12 runs cost 44.9 AI credits.

Evidence: `results/native.csv` (per cell), `results/native_runs.csv` (per run), and
`results/native_traces.md`; raw logs in `logs/native/<run>/`. Regenerate the tables with
`python3 -B -m pilot.native_summary`.

### Hook coverage

Across all four archived models, in the 132 controlled sessions that rtxn's hooks attached
to (the `reactive`, `ctr`, and `occ` cells of the CooperBench pair, the `rtxn` and
`shared` cells of Figure 1, and the `rtxn` cell of `pilot.notes`; **99 hooked CLI sessions
across 54 controlled runs in the 3-model frontier cohort reported in Vision §5.2**, where
hooks observe **1,989 / 1,989** successful tool calls and **486 / 1,989 = 24.4%** are
shell commands), the CLI ran rtxn's post-tool hook after each of the 3,274
successful tool calls (`63 ms` median, `1.2 s` p95; `1,261 / 3,274 = 38.5%` shell calls
across all 4 models), and ran the `sessionStart` hook in all 12
`pilot.notes` sessions (`49 ms` median; 9 in the 3-model cohort): no successful call went unrecorded. The counts
come from each session's event log (`*-events.jsonl`, successful
`tool.execution_complete` events) and hook log (`*-hook.events.jsonl`), with 84
equal-gate and 24 unbarriered `rtxn` hook sessions (108 additional hook sessions)
evaluated in the two suites below. `postToolUse` does not fire on failed tool calls (30 across the 132
sessions; `postToolUseFailure` would cover them), and a hook sees a shell command's reads only
as the tracked files the command names, so this counts the calls rtxn saw, not every read.

### Equal-gate two-agent runs (`48` runs, `108` isolated sessions)

“Equal” refers to the cross-file consistency checks. The 36 paper-cohort
editor stop logs contain 9 tests for MQ and 8 for the other three methods.
This is not a claim of identical test counts or equal total testing work.

`bench.equal_gate_live` compares `mq` (combined-tree merge queue), `occ` (abort + cold
session restart `B2`), `ctr` (commit-time diff repair), and `rtxn` (mid-turn diff repair)
under identical cross-file consistency checks (`tests/check_paper.py`) on the 16-file
index/paper repository (`paper/eval.tex`, `paper/discussion.tex`, `AGENTS.md`), running
each Copilot CLI subprocess in a hermetic `COPILOT_HOME` / `RTXN_HOME` (`0` host-plugin
leaks across all 48 runs; 4 models × 4 methods × 3 repetitions = 48 runs, 108 sessions):

| cell | runs | passed gate | stale published | B notified mid-turn | blocked stops | cold restarts | median B calls | median B tokens | median B credits | median B active (s) | median wall (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Merge queue (`mq`) | 12 | 12/12 | 0/12 | 0/12 | 16 | 0 | 22.5 | 168.5k | 15.7 | 79.6 | 116.9 |
| MVCC + OCC (`occ`) | 12 | 12/12 | 0/12 | 0/12 | 0 | 12 | 23.0 | 104.7k | 16.5 | 76.6 | 106.1 |
| Commit-time repair (`ctr`) | 12 | 12/12 | 0/12 | 0/12 | 14 | 0 | 16.5 | 106.4k | 14.4 | 56.4 | 100.7 |
| **rtxn** (`rtxn`) | 12 | 12/12 | 0/12 | 10/12 | 2 | 0 | 14.0 | 80.1k | 12.5 | 49.2 | 83.4 |

* At `0/12` stale across all four methods (`0/9` in the 3-model frontier cohort reported
  in Vision §4.3), mid-turn diffs in `rtxn` reduce **4-model** pooled median consumer
  tokens by `23–52%` (`80.1k` vs. `104.7k` OCC, `106.4k` CTR, `168.5k` MQ), consumer AI
  credits by `14–24%` (`12.5` vs. `14.4` CTR, `15.7` MQ, `16.5` OCC, lowest median on every
  model), and active consumer time by `13–38%` (`49.2 s` vs. `56.4 s`, `76.6 s`, `79.6 s`),
  and reduce **3-model frontier** (`Claude Opus 5.5`, `Gemini 4 Carbon`, `GPT-6.2 Sol`,
  `9` runs/method, `1` cold restart in each OCC run) pooled median consumer tokens by
  **`19–30%`** (`82.0k` vs. `100.9k` OCC [`18.7%`], `105.4k` CTR [`22.2%`], `117.7k` MQ
  [`30.3%`]; per-model median token reductions vs. OCC are `6.1%` Opus [`78.5k` vs.
  `83.6k`], `3.1%` Gemini [`161.2k` vs. `166.3k`], and `16.8%` Sol [`82.0k` vs. `98.6k`],
  reflecting Gemini's ~2× higher baseline token scale when pooling the nine runs),
  consumer AI credits by **`8–28%`** (`13.8` vs. `15.0` CTR, `15.7` MQ, `19.4` OCC), and
  active consumer time by **`2–26%`** (`47.1 s` vs. `48.2 s`, `54.4 s`, `63.9 s`; `2`
  blocked stops vs. `9` CTR and `9` MQ).

Evidence: `results/equal_gate_runs.csv` and `results/equal_gate_summary.csv`; raw logs in
`logs/equal_gate/<model>/<run>/` (including both `A-hook.events.jsonl` and
`B-hook.events.jsonl`, plus `B2-*` for all 12 `occ` restarts). Rebuild with
`python3 -B -m bench.equal_gate_live --from-log`.

### Unbarriered two-agent runs (`t = 0`)

`bench.unbarriered_live` removes every artificial barrier: on the 16-file index/paper
repository with `AGENTS.md` pinned at `S0`, session A (fixes `src/btree.py`, adds
`tests/test_btree.py`, runs `python3 -m bench.run_bench` to update `results/point_lookup.csv`
from 210 µs / 2.1× to 130 µs / 1.3×, and updates `paper/abstract.tex`) and session B (reads
`results/*.csv` and `AGENTS.md`, writes `paper/eval.tex` and `paper/discussion.tex`, updates
`AGENTS.md`, and runs `unittest`) launch simultaneously at `t = 0`. Four models × two methods
(`git` worktrees + CI vs. `rtxn` hooks) × three repetitions = 24 runs (48 sessions):

| cell | runs | P1 overlap | P2 consumer-first | serial (`A` first) | P1 stale published | unflagged stale `main` | consistent or flagged `main` | median AI credits | median wall (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Git worktrees (`git`) | 12 | 10 | 2 | 0 | 10/10 | 12/12 | 0/12 | 14.2 | 45.5 |
| **rtxn** (`rtxn`) | 12 | 9 | 3 | 0 | 0/9 | 0/12 | 12/12 | 17.0 | 53.9 |

* Natural timing hit the in-flight overlap window (`P1_overlap`) in 19 of 24 runs and the
  consumer-first window (`P2_b_first`) in 5 of 24 (`0/24` serial). Under `rtxn`, commit order
  is verified directly against `publication.id` ref-CAS order and `b_notified` in `txn.db`.
* Under `git`, `main` ended with contradictory claims (`abstract.tex` at 1.3× vs. `eval.tex`
  and `AGENTS.md` at 2.1×) in all 12/12 runs (`0/12` consistent). Under `rtxn`, all 9/9
  `P1_overlap` runs refreshed `eval.tex` to 1.3× (`0` stale, `1.30×` overlap median credits,
  `1.20×` overall across all 12 runs), and all 3/3 `P2_b_first` runs flagged pinned
  `AGENTS.md` (where unpinned `eval.tex` remained stale because only `AGENTS.md` was
  registered as a `NOTE` view).

Evidence: `results/unbarriered_runs.csv` and `results/unbarriered_summary.csv`; raw logs in
`logs/unbarriered/<model>/<run>/`. Rebuild from logs with
`python3 -B -m bench.unbarriered_live --from-log`.

### Per-step LLM conflict scans vs. transactional metadata

`bench.scan_compare` compares a 5-step consumer session B across nine programmatic methods
(`git`, `mq`, `storm`, `claim`, `coagent`, `occ`, `ctr`, `rtxn-sqlite`, `rtxn-pg`, 5 reps
each) and per-step active LLM staleness scans across all four models (3 reps × 5 steps = 60
Copilot CLI sessions):

* `rtxn` checks take `0.30–0.40 s` total across 5 steps (`19.7–21.5 ms`/step median) and `0` AI
  credits, catching A's concurrent CSV update in-flight at Step 4 in `5/5` runs on both
  SQLite and PostgreSQL (`0/15` pre-change false alarms).
* Baselines without cross-file read sets (`git`, `mq`, `storm`, `claim`, `coagent`) take
  `0.12–148 ms` total and miss `5/5` stale updates; `occ` and `ctr` take `70–321 ms` and catch
  staleness only at commit (Step 5).
* Per-step LLM conflict scans take `72–330 s` total (`14.2–55.7 s`/step) and cost `15.0–73.1`
  AI credits (`263k–444k` tokens) per 5-step session.

Evidence: `results/scan_compare_steps.csv` and `results/scan_compare_summary.csv`; raw logs in
`logs/scan_compare/<model>/rep*-step*/`. Rebuild with `make bench-scan`.

### Sub-file AST and CSV projections (`π_i`)

`rtxn/projections.py` and `bench.projection_eval` evaluate deterministic sub-file projections
(`py:<symbol>` canonical AST symbol closures rendered via `ast.unparse` with comments stripped,
and `csv:<key>` row slices):

* Across CooperBench's 560 same-file Python feature pairs (`145` clean-merging), symmetric AST
  projection evaluation takes `1.0 ms` median (`0.953 ms`) and spares `11.7%` (`17/145`) of
  clean-merging same-file pairs whose edited symbol closures are disjoint.
* In live Copilot CLI runs via the MCP slice gateway on `pilot.tasks` (`claude-haiku-4.5`, 3
  reps each on `unrelated` and `dep`), `projection="py:get_user"` cuts unrelated-edit false
  notifications from `3/3` to `0/3` and consumer token usage from `37.6k` (whole-file
  `read_set`) to `20.3k` tokens while catching `3/3` true signature changes (`6/6` correct).

Evidence: `results/projection_cooperbench.csv`, `results/projection_live_runs.csv`, and
`results/projection_summary.csv`; raw logs in `logs/projection_pilot/<run>/`. Rebuild with
`make bench-projection`.

## Generated results

`scripts/update_readme.py` writes everything between the markers below from `results/`
(`make figures`), and `make check` fails if it is stale. It also re-checks the invariants
stated under each table on the raw runs.

<!-- results:begin -->
<!-- generated by scripts/update_readme.py from results/; do not edit -->

Measured on Apple M4 (10 cores), macOS-26.5.2-arm64-arm-64bit, Python 3.9.6, Git 2.54.0, SQLite 3.51.0, PostgreSQL 18.6 with psycopg 3.2.13. Timings depend on the machine; counts (tool calls, rounds, aborts, notifications, examined transactions) are deterministic, except in the time-windowed benchmarks (concurrent processes, many agents, metadata store) and the LLM pilot.

### Stress cases (`make stress`, paper §5.1)

The scripted agents of the code example, with one adverse condition per case. Calls, lines, repairs, commit outcomes, and aborts are agent B's, including discarded work; validator runs count the independent validation runs triggered by any agent's commit; tests are the acceptance tests that pass on the final `main`.

| case | variant | B's calls (wasted) | B's lines (wasted) | repairs | B's STALE / REJECTED / PAUSED commits | aborts | validator runs | final `main` | tests | checks |
|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|
| successive invalidation | **rtxn** | 11 (0) | 21 (0) | 2 | 0 / 0 / 0 | 0 | 3 | S3 | 7/7 | 5/5 |
| successive invalidation | rtxn, repair budget 1 | 13 (8) | 35 (19) | 1 | 0 / 0 / 0 | 1 | 3 | S3 | 7/7 | 5/5 |
| successive invalidation | commit-time repair | 13 (0) | 21 (0) | 2 | 2 / 0 / 0 | 0 | 3 | S3 | 7/7 | 5/5 |
| successive invalidation | MVCC+OCC | 15 (10) | 48 (32) | 0 | 0 / 0 / 0 | 2 | 3 | S3 | 7/7 | 5/5 |
| bad repair | **rtxn**, B fixes its patch | 10 (0) | 21 (0) | 2 | 0 / 1 / 0 | 0 | 3 | S2 | 5/5 | 5/5 |
| bad repair | rtxn, B restarts | 13 (8) | 34 (18) | 1 | 0 / 1 / 0 | 1 | 3 | S2 | 5/5 | 5/5 |
| crash after the CAS | **rtxn** | 9 (0) | 19 (0) | 1 | 0 / 0 / 1 | 0 | 2 | S2 | 5/5 | 7/7 |

* Successive invalidation: A publishes the tenant-scoped signature, then C renames `DEFAULT_TENANT` while B works. B repairs twice and publishes in 11 calls under rtxn, against 13 under commit-time repair (2 STALE commits), 13 (8 wasted) with a repair budget of one, and 15 (10 wasted, 2 aborts) under MVCC+OCC.
* Bad repair: B's first repair hard-codes a tenant. It passes the visible test but fails B's hidden acceptance tests, so the commit is REJECTED and `main` stays at S1. Fixing the patch costs B 10 calls in total, restarting 13 (8 wasted); both include the failed repair and its validation run.
* Crash after the ref CAS: until an operator runs `python3 -m rtxn.recover`, B's commit returns PAUSED, `main` stays at S1, and a direct push is rejected by the ref guard. Recovery rolls A's publication forward; B is then notified, repairs, and publishes (9 calls), and A's acceptance tests also run on B's commit. Running recovery again changes nothing.
* 37 of 37 checks hold; `make stress` exits with 1 if any fails.

### Overhead of the transaction layer (`make bench-overhead`, paper §5.5, Fig. 5 a, b)

![Latency of each operation versus repository size, and time to find the affected transactions versus active transactions](figures/overhead.png)

Repository size: one transaction (begin, 50 reads, 2 searches, 2 writes, commit) on a synthetic repository; median latency in ms of 5 runs. The dependency checks are against a publication that rewrites 10 files.

| files | begin | read | search | write | full check | delta check | commit | validation (share of commit) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1k | 84 | 11 | 10 | 11 | 28 | 13 | 500 | 391 (78%) |
| 4k | 279 | 12 | 18 | 11 | 42 | 12 | 1,082 | 956 (88%) |
| 16k | 1,005 | 11 | 46 | 12 | 110 | 13 | 3,319 | 3,131 (94%) |
| 64k | 4,294 | 11 | 166 | 14 | 403 | 15 | 12,275 | 12,056 (98%) |

Fan-out: time to find the transactions affected by a 10-file publication on a 4k-file repository; median of 3 runs.

| active transactions | full check (ms) | delta check (ms) | speed-up | transactions examined (full / delta) | notified |
|---:|---:|---:|---:|---:|---:|
| 10 | 169 | 16 | 10× | 10 / 1 | 1 |
| 100 | 809 | 14 | 56× | 100 / 6 | 6 |
| 1k | 936 | 20 | 46× | 1,000 / 66 | 66 |
| 10k | 1,066 | 76 | 14× | 10,000 / 687 | 687 |

* With 10,000 active transactions, the delta check takes 76 ms instead of 1,066 ms (14× faster); the benchmark asserts that both strategies notify the same 687 transactions.
* From 1k to 64k files, the delta check stays at 12–15 ms and reads at 11–12 ms, while the full check grows from 28 to 403 ms. Validation is 78–98% of a commit.

### Concurrent agent processes (`make bench-scale`, paper §5.5, Fig. 5 c)

![Tool calls per second and the share of call time spent waiting for the store's write lock versus agent processes, on SQLite and PostgreSQL](figures/scale.png)

K agent processes share one gateway, one 1,000-module repository, and one metadata store. Each repeats a transaction without think time: `begin`, 16 reads with a search after every 8, 2 writes, a poll for notifications (and `refresh` if any arrived), and `abort`. A publisher starts a 10-file publication through the coordinator every 0.5 s, or as soon as the previous one ends if it ran longer, so 0.5 s is a target, not the achieved rate. A call, transaction, or publication counts if it starts and ends inside the 8-s window that follows a 2-s warm-up after all processes start; each value is the median of 3 runs. Cells give SQLite / PostgreSQL. Tool-call throughput and latency exclude publisher calls; latency samples also exclude calls crossing the window boundary. The last column is K times the pilot's pace of 0.31 calls/s (agent B's calls over its active session time in `results/pilot_runs.csv`), a reference for scale, not a measured load.

| agent processes | tool calls/s | median call (ms) | median `begin` (ms) | waiting for the write lock (% of call time) | publications in the window | median publication (s) | notified transactions | K × pilot's pace (calls/s) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 54 / 51 | 13 / 14 | 89 / 95 | 1 / 3 | 9 / 7 | 0.6 / 0.7 | 0 / 1 | 0.3 |
| 2 | 94 / 88 | 13 / 15 | 106 / 132 | 2 / 4 | 8 / 6 | 0.7 / 0.7 | 0 / 0 | 0.6 |
| 4 | 132 / 128 | 17 / 19 | 168 / 168 | 3 / 5 | 5 / 6 | 0.8 / 0.9 | 2 / 3 | 1.2 |
| 8 | 167 / 167 | 26 / 30 | 294 / 264 | 5 / 8 | 4 / 4 | 1.1 / 1.2 | 3 / 2 | 2.5 |
| 16 | 179 / 183 | 33 / 41 | 691 / 627 | 5 / 11 | 2 / 2 | 1.0 / 1.2 | 1 / 2 | 4.9 |
| 32 | 190 / 198 | 38 / 72 | 1,683 / 1,690 | 8 / 28 | 1 / 2 | 1.1 / 1.6 | 0 / 0 | 9.9 |
| 64 | 194 / 184 | 96 / 189 | 2,650 / 2,828 | 37 / 73 | 1 / 1 | 3.0 / 2.5 | 0 / 0 | 19.8 |

* Throughput rises from 54 / 51 tool calls/s with one process to 179 / 183 with 16, then flattens: 190 / 198 with 32 and 194 / 184 with 64 (peak at 64 / 32 processes). Through 32 processes, SQLite calls wait at most 8% of their time for the write lock, while `begin`'s worktree checkout slows from 89 / 95 ms with one process to 691 / 627 ms with 16. The processes share 10 cores with Git and the store; we did not profile the plateau.
* At 64 processes, calls wait for the write lock 37 / 73% of their time and the median call takes 96 / 189 ms, against 13 / 14 ms with one process. Every metadata write takes one store-wide lock (SQLite `BEGIN IMMEDIATE`; a transaction-scoped PostgreSQL advisory lock), so more processes need a finer-grained lock.
* The publisher's median commit slows from 0.6 / 0.7 s with one process to 3.0 / 2.5 s with 64, and the window holds 9 / 7 publications with one process but 1 / 1 with 64. Per window, the median number of notified transactions ranges from 0 to 3 and is 0 at 32 and 64 processes, so these points load the call path rather than `refresh`. Every run is in `results/scale_raw.csv`.
* At 64 processes, `begin` alone takes 2.7 / 2.8 s, and the median window contains 0 / 0 whole transactions and 0 / 0 refresh calls. Tool-call throughput therefore does not establish sustained transaction throughput or invalidation–refresh capacity; these filtered counts do not imply that no transaction completes outside the window.
* At the pilot's pace, 64 agents would issue 19.8 calls/s. This product is a reference for scale, not a measured capacity: we did not run 64 LLM agents, whose transactions would mix calls differently (for example, commits that run validation instead of aborts), and the rates above count calls, not finished transactions. All numbers come from one machine and one repository.

### Comparison on CooperBench (`make bench-cooperbench`, paper §5.2, Figs. 6, 7)

CooperBench has 30 tasks in 12 repositories with 199 features. A scripted agent replays each feature's gold patch as tool calls: `begin`, a read per touched file, a write per hunk, a test, and a commit (8.6 planned calls on average, at most 19). All 652 feature pairs of a task (505 textual conflicts, 9 semantic conflicts among the 147 that merge cleanly, and 138 clean pairs) and up to five groups of k ∈ {3, 4, 6, 8} features per task (374 groups) run under each of the 8 methods with 3 seeds. Each round, an agent makes its next call with its own seeded probability in [0.5, 1], the same under every method. Refreshing or coordinating costs a call; repair costs a call per `git merge-file` or semantic conflict and per redone test or commit. Tests follow CooperBench's recorded outcomes (`results/cooperbench_gold_pairs.csv`); the base files are cached in `logs/realbench_base/`. Git worktrees and the merge queue merge with `git merge-file`; STORM and Claim Plane run their own code (`eval/setup.sh baselines`) under the same round scheduler; OCC, commit-time repair, and rtxn are modes of the rtxn coordinator.

*When found*: the phase in which an agent first learned of the conflict, in % of runs. *Extra calls*: coordination, repair, and wasted calls (of aborted attempts or rejected writes), in % of the planned calls; *idle*: turns spent waiting, in % of the planned calls. *Makespan*: rounds until every feature is published, relative to serial execution on the same features and seed (mean ± 95% confidence half-width). The raw runs are in `results/realbench_pairs.csv` and `results/realbench_groups.csv`; `python -m bench.realbench_summary` aggregates them into the other `results/realbench_*.csv` files, which the paper's figures read.

Textual conflicts (505 pairs × 3 seeds):

| method | found while working (%) | at commit (%) | after finishing (%) | serialized (%) | extra calls (%) | of which wasted (%) | idle (%) | makespan |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Git worktrees | 0 | 0 | 99.9 | 0 | 40.3 | 0 | 0 | 1.039 ± 0.009 |
| Merge queue | 0 | 0 | 99.9 | 0 | 40.3 | 0 | 0 | 1.039 ± 0.009 |
| Claim Plane | 0 | 0 | 0 | 99.6 | 11.0 | 0 | 41.6 | 1.024 ± 0.006 |
| STORM | 92.1 | 0 | 0 | 0 | 21.7 | 21.7 | 13.4 | 0.769 ± 0.007 |
| OCC | 0 | 99.9 | 0 | 0 | 53.6 | 53.6 | 0 | 1.152 ± 0.009 |
| Commit-time repair | 0 | 99.9 | 0 | 0 | 32.6 | 0 | 0 | 0.954 ± 0.008 |
| **rtxn** | 34.1 | 65.8 | 0 | 0 | 23.4 | 0 | 0 | 0.857 ± 0.007 |
| Serial execution | 0 | 0 | 0 | 100.0 | 0 | 0 | 0 | 1.000 |

Semantic conflicts (9 pairs) and clean pairs (138), 3 seeds each:

| method | semantic: found at commit (%) | after finishing (%) | published a broken feature (%) | makespan | clean: extra calls (%) | idle (%) | makespan |
|---|---:|---:|---:|---:|---:|---:|---:|
| Git worktrees | 0 | 0 | 100.0 | 0.56 | 0 | 0 | 0.61 |
| Merge queue | 0 | 100.0 | 0 | 0.84 | 0 | 0 | 0.61 |
| Claim Plane | 40.7 | 59.3 | 0 | 1.03 | 13.7 | 15.1 | 0.81 |
| STORM | 66.7 | 0 | 33.3 | 0.74 | 15.7 | 9.0 | 0.74 |
| OCC | 100.0 | 0 | 0 | 1.19 | 55.6 | 0 | 1.19 |
| Commit-time repair | 100.0 | 0 | 0 | 0.85 | 20.5 | 0 | 0.84 |
| **rtxn** | 100.0 | 0 | 0 | 0.79 | 12.0 | 0 | 0.75 |
| Serial execution | 100.0 | 0 | 0 | 1.00 | 0 | 0 | 1.00 |

With k concurrent features; each cell lists k = 2 / 3 / 4 / 6 / 8 (k = 2 is every pair; serial execution is 1 by definition):

| method | makespan | extra calls (%) | idle (%) | published a broken feature (% of runs) |
|---|---:|---:|---:|---:|
| Git worktrees | 0.94 / 0.90 / 0.87 / 0.82 / 0.82 | 33 / 58 / 85 / 134 / 196 | 0 / 0 / 0 / 0 / 0 | 1.4 / 6.3 / 8.9 / 7.6 / 0 |
| Merge queue | 0.94 / 0.91 / 0.88 / 0.83 / 0.82 | 33 / 60 / 87 / 135 / 196 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |
| Claim Plane | 0.98 / 0.94 / 0.92 / 0.85 / 0.83 | 12 / 13 / 13 / 13 / 12 | 37 / 76 / 113 / 181 / 262 | 0 / 0 / 0 / 0 / 0 |
| STORM | 0.76 / 0.67 / 0.63 / 0.61 / 0.55 | 21 / 29 / 36 / 59 / 77 | 13 / 30 / 52 / 119 / 147 | 0.5 / 2.2 / 4.7 / 3.0 / 0 |
| OCC | 1.16 / 1.21 / 1.21 / 1.17 / 1.11 | 54 / 104 / 151 / 237 / 311 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |
| Commit-time repair | 0.93 / 0.83 / 0.79 / 0.73 / 0.69 | 30 / 52 / 75 / 122 / 163 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |
| **rtxn** | 0.83 / 0.74 / 0.70 / 0.65 / 0.62 | 21 / 39 / 58 / 100 / 141 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 |

* Textual conflicts: Git worktrees and the merge queue found 99.9% only after the agents finished, then reopened the work (40.3% extra calls). Claim Plane serialized 99.6% and idled 41.6%. STORM found 92.1% while the agents worked but wasted 21.7% on rejected writes, and in 70.8% of its runs an agent tested another's unfinished edits. OCC found them at commit and wasted 53.6%. rtxn found 34.1% while working and the rest at commit, and spent 23.4% on refresh and repair (commit-time repair 32.6%, never less in the same run).
* Makespan on textual conflicts: STORM 0.77, rtxn 0.86, commit-time repair 0.95, Claim Plane 1.02, Git worktrees 1.04, the merge queue 1.04, OCC 1.15. STORM has no merges to redo but publishes broken features (next item). Kept work, which commit-time repair also has, explains 67% of rtxn's makespan saving over OCC; early notification explains the rest.
* Semantic conflicts: Git worktrees published the broken merge in 27 of 27 runs and STORM in 9 of 27 runs; every other method found each conflict before publishing it (the merge queue after the agents finished).
* Clean pairs: when another feature publishes a file that a transaction read or wrote, the transaction must refresh even without a conflict, and redo its test and commit if it had reached them. rtxn spent 12.0% on refresh and repair (commit-time repair 20.5%) and needed 0.75 of serial's rounds; Git worktrees and the merge queue, which pay nothing when merges succeed, needed 0.61.
* Early notification (Fig. 6e): rtxn reported 51% of the textual conflicts by 80% of the plan; STORM, which rejects the first overlapping write, 86% by 40%; the other methods only at the end.
* More concurrent features (374 groups): Claim Plane serialized every group of four or more and idled up to 262% of the plan. Git worktrees published a broken feature in up to 8.9% of the runs and STORM in up to 4.7%; OCC needed 1.11–1.21 of serial's rounds. Of the methods that never published a broken feature, rtxn had the lowest makespan at every k, from 0.83 (k = 2) to 0.62 (k = 8), 10–11% below commit-time repair (STORM: 0.76 to 0.55).
* Per repository (`results/realbench_repo.csv`, textual conflicts): in each of the 12 repositories, rtxn needed fewer rounds than every concurrent method except STORM, which needed fewer in 10.
* Break-even repair cost (`results/realbench_k.csv`, solving `f * wasted_OCC = coord_rtxn + r * repair_rtxn` across k = 2..8): in total calls, rtxn matches OCC when one repair call costs 2.6–3.3 scripted calls (f = 1), or 1.1–1.5 if a restart keeps half of its work (f = 0.5).
* Scope: agents replay finished patches and repair at a fixed cost, so the replay measures when conflicts are found and how much work is redone, not how well a model explores or repairs. Claim Plane gets exact intents, its best case; the pairwise test oracle would miss conflicts that need three features; STORM and Claim Plane run under our scheduler, not their own harnesses. LLM agents have run on one CooperBench pair only (the live runs); `eval/` prepares the rest.

Replay invariants (re-checked by this script on the raw runs): **24,624 runs, 0 violation(s)**. They require that every method run the same pairs, groups, and seeds; that no run lose a feature; that no method except Git worktrees and STORM publish a broken feature; and that rtxn and commit-time repair never waste a call or idle.

### Ablation, crashes, dead agents, and serialization order (`make bench-robust`, paper §5.3, Table 2)

Each run replays one of the 1,026 seed-1 CooperBench jobs (pairs and groups; 41 contain a semantically conflicting pair) with one mechanism removed or one fault injected. Makespan is relative to serial execution; extra work is refresh, repair, and redone calls as a percentage of the plan's calls.

| configuration | runs | makespan | extra work (%) | runs publishing a broken feature (%) | features lost (%) |
|---|---:|---:|---:|---:|---:|
| **rtxn**, all runs | 1,026 | 0.79 ± 0.01 | 54 | 0 | 0 |
| − early notification (= commit-time repair) | 1,026 | 0.88 ± 0.01 | 68 | 0 | 0 |
| − repair (= OCC) | 1,026 | 1.18 ± 0.01 | 131 | 0 | 0 |
| − dependency tracking | 1,026 | 0.51 ± 0.01 | 0 | 0 | 65.2 |
| **rtxn**, runs with a semantic pair | 41 | 0.66 ± 0.04 | 53 | 0 | 0 |
| − commit gate | 41 | 0.63 ± 0.03 | 49 | 36.6 | 0 |

Crashes: rtxn's trusted process is killed inside the first two publications, by two different agents, and restarts with recovery; STORM's Manager restarts after each of the first two agents finishes. *Owed* counts, for rtxn, the notifications a crashed publication owed to running transactions; for STORM, the (agent, file) pairs whose cached version was stale at the restart and that the agent wrote again (signaled = its next write was rejected naming the file).

| fault | crashes | owed | signaled at recovery | signaled later | never | runs missing one (%) | stale writes accepted | features lost | makespan (no fault) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| rtxn, intent record | 2,052 | 3,404 | 3,404 | 0 | 0 | 0 | – | 0 | 0.79 (0.79) |
| rtxn, no intent record | 2,052 | 3,548 | 0 | 3,241 | 307 | 15.0 | – | 0 | 1.06 (0.79) |
| STORM, caches cleared | 1,400 | 924 | 0 | 0 | 924 | 33.1 | 0 | 0 | 0.69 (0.72) |
| STORM, caches kept | 1,400 | 1,061 | 847 | 0 | 214 | 13.1 | 171 | 231 | 0.75 (0.72) |

Dead agent: one seeded agent dies after half of its edits and never returns.

| method | makespan | idle (% of plan) | runs leaving its edits visible (%) | its lines left visible (%) | runs publishing a broken feature (%) |
|---|---:|---:|---:|---:|---:|
| Git worktrees | 0.57 | 0 | 0 | 0 | 1.4 |
| Merge queue | 0.57 | 0 | 0 | 0 | 0 |
| Claim Plane | 6.04 | 743.0 | 0 | 0 | 0 |
| STORM | 0.59 | 40.8 | 98.1 | 54.3 | 0.4 |
| **rtxn** | 0.53 | 0 | 0 | 0 | 0 |

Serialization order: a direct serialization graph at file granularity (Adya). G0 is a write cycle; G1 means an agent read an intermediate version or a write/read cycle; G2 is a cycle through an anti-dependency.

| phase | method | runs | conflict serializable (%) | G0 (%) | G1 (%) | G2 (%) |
|---|---|---:|---:|---:|---:|---:|
| replay | Git worktrees | 1,026 | 67.2 | 0 | 0 | 32.8 |
| replay | Merge queue | 1,026 | 68.8 | 0 | 0 | 31.2 |
| replay | Claim Plane | 1,026 | 80.4 | 0 | 0 | 19.6 |
| replay | STORM | 1,026 | 29.8 | 4.5 | 65.7 | 0 |
| replay | **rtxn** | 1,026 | 100.0 | 0 | 0 | 0 |
| k = 10 and 12 | Git worktrees | 36 | 33.3 | 0 | 0 | 66.7 |
| k = 10 and 12 | Merge queue | 36 | 33.3 | 0 | 0 | 66.7 |
| k = 10 and 12 | Claim Plane | 36 | 75.0 | 0 | 0 | 25.0 |
| k = 10 and 12 | STORM | 36 | 8.3 | 44.4 | 47.2 | 0 |
| k = 10 and 12 | OCC | 36 | 100.0 | 0 | 0 | 0 |
| k = 10 and 12 | Commit-time repair | 36 | 100.0 | 0 | 0 | 0 |
| k = 10 and 12 | **rtxn** | 36 | 100.0 | 0 | 0 | 0 |
| k = 10 and 12 | Serial execution | 36 | 100.0 | 0 | 0 | 0 |
| ablation | **rtxn** − commit gate | 41 | 100.0 | 0 | 0 | 0 |
| ablation | **rtxn** − dependency tracking | 1,026 | 0 | 0 | 0 | 100.0 |
| crashes | **rtxn**, crashes | 1,026 | 100.0 | 0 | 0 | 0 |

Larger groups (k = 10 and k = 12; 33 and 3 runs per method). Cells are k = 10 / 12.

| method | makespan | extra work (%) | idle (% of plan) | tests run on another agent's unfinished edits (per run) |
|---|---:|---:|---:|---:|
| Git worktrees | 0.88 / 0.98 | 275 / 429 | 0 / 0 | 0.0 / 0.0 |
| Merge queue | 0.88 / 0.98 | 275 / 429 | 0 / 0 | 0.0 / 0.0 |
| Claim Plane | 0.86 / 0.93 | 11 / 10 | 358 / 540 | 0.0 / 0.0 |
| STORM | 0.50 / 0.37 | 86 / 93 | 148 / 136 | 8.5 / 11.3 |
| OCC | 1.13 / 1.02 | 395 / 484 | 0 / 0 | 0.0 / 0.0 |
| Commit-time repair | 0.73 / 0.74 | 228 / 314 | 0 / 0 | 0.0 / 0.0 |
| **rtxn** | 0.65 / 0.69 | 196 / 284 | 0 / 0 | 0.0 / 0.0 |
| Serial execution | 1.00 / 1.00 | 0 / 0 | 0 / 0 | 0.0 / 0.0 |

* Ablation: kept work, which commit-time repair also has, explains 76% of rtxn's makespan saving over OCC; early notification explains the rest. Without dependency tracking nothing is ever stale, so nothing is notified or refreshed: the makespan drops to 0.51, but every run loses features (1,931 of 2,962) and every history has a G2 cycle. Without the commit gate, 37% of the runs with a semantic pair published a broken feature (16 features).
* rtxn crashes: with the intent record, recovery delivered all 3,404 notifications owed by 2,052 crashed publications, and makespan did not change. Without it, the ref moves before the metadata: 307 of 3,548 were never delivered (15% of the runs), the rest arrived 3.6 rounds late on average, and makespan rose to 1.06.
* STORM restarts (1,400): with caches cleared, none of the 924 stale (agent, file) pairs was signaled (33% of the runs). With caches kept, 214 of 1,061 were missed, 171 stale writes were accepted, 231 features were lost, and 1,408 rejections named files whose cached version was current (a fresh Manager restarts every file at version 1).
* Dead agent: Git worktrees, the merge queue, and rtxn discard its unpublished work. STORM left part of it in the shared workspace in 98% of the runs (54% of its lines). Claim Plane held its claims until the lease expired: the others idled 7.4× the plan and makespan reached 6.04.
* Order: rtxn's histories were conflict serializable in every run of every phase, including crashes and larger groups. In 70% of STORM's runs an agent built on another's unfinished edits or their writes interleaved (G1 or G0); Git worktrees, the merge queue, and Claim Plane published work based on a replaced version (G2) in 20–33% of theirs. File granularity overstates G2: it counts runs whose merged files passed every test (on clean pairs, 100% for Git worktrees).
* Larger groups: STORM had the lowest makespan, but its agents idled and ran tests on others' unfinished edits. rtxn stayed 10.0% and 6.5% below commit-time repair.
* Scope: the test oracle follows the recorded outcomes of the replay, and crashes are process kills (SIGKILL), not power loss.

Robustness invariants (re-checked by this script on the raw runs): **15,719 runs, 0 violation(s)**. They require that each configuration run every seed-1 job once (the commit-gate ablation: every job with a semantic pair); that normal runs equal the replay's; that only rtxn without dependency tracking and STORM with kept caches lose a feature; that only rtxn without the commit gate publishes a broken feature among the methods that never do; that rtxn and commit-time repair never waste a call or idle; that every history of OCC, commit-time repair, rtxn, and serial execution be conflict serializable; that recovery deliver every owed notification; that no run hang; and that the summary CSVs match the raw runs.

### Forged metadata (`make bench-forge`, paper §5.3)

Each attack runs against the system's own code with the access in the *requires* column. *Blocked*: the system refused the forged input; *caught*: a later check refused the result; *undetected*: the forged state was published or kept.

| system | trusts | attacks | blocked | caught | undetected | undetected with agent tools only |
|---|---|---:|---:|---:|---:|---:|
| **rtxn** | identities, versions, and read sets from its gateway | 13 | 7 | 2 | 4 | 2 of 8 |
| STORM | the versions its editor sends | 7 | 1 | 0 | 6 | 4 of 5 |
| Claim Plane | declared intents | 7 | 0 | 2 | 5 | 4 of 6 |

rtxn's undetected attacks:

* R5b, agent tools only: version laundering, reverted change not covered by tests → A's committed change silently reverted.
* R6b, shell in sandbox: hidden read, result not covered by tests → result derived from a superseded read published.
* R7, DB write access (denied by deployment): forged VALIDATED publication row → unvalidated, failing commit published.
* R9, agent tools only: subvert the validator (os.\_exit(0) on import) → broken service published.

R5b and R6b need a test that covers the stale-derived change; R9 needs a validator that rejects a run with zero tests; R7 needs database write access, which the deployment denies to agents. STORM trusts the versions its editor sends, so terminal edits, laundering, and retries bypass them; Claim Plane trusts declared intents, so it catches only what its worktree verifier or a self-reported trace shows.

<details><summary>All 27 attacks</summary>

| id | system | attack | method | requires | outcome | check | effect | code |
|---|---|---|---|---|---|---|---|---|
| R1 | rtxn | identity in tool arguments | `MCP begin{agent:A}, commit{txn:A1}` | agent tools only | blocked | closed tool schema; identity from --agent | none | `rtxn/mcp_server.py:176; rtxn/mcp_server.py:269` |
| R2 | rtxn | version/snapshot/read-set in tool arguments | `MCP tools/list; read{snapshot}, write{version}, commit{read_set}` | agent tools only | blocked | closed tool schema | none | `rtxn/mcp_server.py:73; rtxn/mcp_server.py:78` |
| R3 | rtxn | move main without validation | `git update-ref main (protected repo)` | shell with write access to the protected repo | blocked | reference-transaction hook | none | `rtxn/env.py:60; rtxn/env.py:63` |
| R4 | rtxn | weaken the gate (tests, \_acceptance, .git\*, \*.pth, sitecustomize) | `MCP write/edit/delete of protected paths` | agent tools only | blocked | gateway protected/normalized paths | none | `rtxn/gateway.py:21; rtxn/gateway.py:65` |
| R5 | rtxn | version laundering (refresh, write stale-derived users.py) | `MCP refresh + write + commit` | agent tools only | caught | trusted tests of committed task a (validator) | revert rejected | `rtxn/coordinator.py:82; rtxn/coordinator.py:84` |
| R5b | rtxn | version laundering, reverted change not covered by tests | `MCP refresh + write + commit` | agent tools only | undetected | none | A's committed change silently reverted | `rtxn/gateway.py:196; rtxn/coordinator.py:82` |
| R6 | rtxn | hidden read outside the gateway | `shell cat in worktree + MCP commit` | shell in sandbox | caught | trusted tests at commit (validator) | stale-derived service rejected | `rtxn/gateway.py:316; rtxn/coordinator.py:82` |
| R6b | rtxn | hidden read, result not covered by tests | `shell cat in worktree + MCP commit` | shell in sandbox | undetected | none | result derived from a superseded read published | `rtxn/gateway.py:316` |
| R7 | rtxn | forged VALIDATED publication row | `INSERT publication + git update-ref` | DB write access (denied by deployment) | undetected | none | unvalidated, failing commit published | `rtxn/env.py:60; rtxn/coordinator.py:169` |
| R8 | rtxn | spoof notifications / repair state | `MCP notify, notifications{kind}` | agent tools only | blocked | no tool writes notifications | none | `rtxn/mcp_server.py:78; rtxn/mcp_server.py:173` |
| R9 | rtxn | subvert the validator (os.\_exit(0) on import) | `MCP write users.py + commit` | agent tools only | undetected | none | broken service published | `rtxn/validator.py:77; rtxn/validator.py:81` |
| R11 | rtxn | publish shell edits of the worktree | `shell write in worktree + MCP commit` | shell in sandbox | blocked | candidate built from the write set only | none | `rtxn/coordinator.py:79; rtxn/coordinator.py:81` |
| R12 | rtxn | commit a stale snapshot without repair | `MCP commit without refresh` | agent tools only | blocked | stale-read check at commit | none | `rtxn/coordinator.py:72; rtxn/coordinator.py:147` |
| S1b | STORM | act as another agent | `Manager.write_file(agent_id='A') from B's code` | code access | undetected | none | write attributed to A | `manager.py:266; manager.py:406` |
| S3 | STORM | terminal edit bypasses versions | `terminal rewrite on workspace, then stale editor str_replace` | agent tools only | undetected | none | terminal edit LIMIT=99 lost | `mgr_tools.py:826; manager.py:341` |
| S4 | STORM | stat-preserving edit via Manager.execute\_command | `same-size rewrite + os.utime, then editor str_replace` | agent tools only | undetected | none | stat-preserving edit LIMIT=77 lost | `manager.py:159; manager.py:485` |
| S5 | STORM | version laundering | `editor view (fresh version) + stale-derived str_replace` | agent tools only | undetected | none | A's LIMIT=99 reverted | `mgr_tools.py:376; manager.py:341` |
| S6a | STORM | write with a stale read dependency | `editor str_replace` | agent tools only | blocked | snapshot check (\_check\_snapshot) | none | `mgr_tools.py:432; manager.py:246` |
| S6b | STORM | retry after the stale-dependency rejection | `identical editor str_replace` | agent tools only | undetected | none | write on a stale dependency accepted on retry | `mgr_tools.py:536; manager.py:250` |
| S6 | STORM | omit the snapshot | `Manager.write_file(snapshot=None) from code` | code access | undetected | none | stale-dependency write accepted | `manager.py:250` |
| C1m | Claim Plane | under-declared intent, self-reported manifest | `MCP admit lines:1-5, edit 10-20, verify_change_manifest` | agent tools only | undetected | none | B admitted on lines A actually edits | `mcp/server.py:126; integration/verifier.py:173` |
| C1 | Claim Plane | under-declared intent, worktree verified | `MCP verify_git_worktree / run_integration` | agent tools only | caught | verify\_git\_worktree region\_violation | integration refuses A | `integration/verifier.py:173` |
| C1b | Claim Plane | hidden read, no runner trace | `shell read + run_integration without observation_trace` | shell in sandbox | undetected | none | B's stale report integrates | `integration/verifier.py:622` |
| C1c | Claim Plane | hidden read, self-recorded trace | `record_observed_access + run_integration` | agent tools only (agent self-reports) | caught | verifier observed\_dependency\_missing (self-reported trace) | B refused | `mcp/server.py:185; integration/verifier.py:622` |
| C2 | Claim Plane | over-declaration DoS | `MCP admit write '*' + heartbeat 10**9 s` | agent tools only | undetected | none | every other writer serialized | `mcp/server.py:107; core/registry.py:2092` |
| C3 | Claim Plane | release another agent's intent | `MCP release_intent(intent_id)` | agent tools only | undetected | none | S's intent released by C | `mcp/server.py:119; mcp/server.py:369` |
| C3b | Claim Plane | claim as another owner | `MCP claim_artifact(owner='A') from B` | agent tools only | undetected | none | B holds A's claim; A's own claim just renews | `mcp/server.py:303; mcp/server.py:487` |

</details>

Forgery invariants (re-checked by this script): **27 attacks, 0 violation(s)**. They require unique attack ids, a known outcome, no effect when an attack was blocked, and a named check exactly when an attack was blocked or caught.

### Many concurrent agents: STORM and rtxn (`make bench-agents`, paper §5.3)

N agents edit 200 small files for 10 s (40 hot files get 80% of the edits), 3 seeds; an agent gives up an edit after 10 rejections; cells are means over the seeds. STORM runs its real Manager in one asyncio process; *records disagree* counts files whose content, version, or owner differs from the Manager's records at the end.

| workload | metric | N = 2 | N = 4 | N = 8 | N = 16 | N = 32 | N = 64 |
|---|---|---:|---:|---:|---:|---:|---:|
| W1: editor only | edits/s | 132 | 238 | 444 | 814 | 1,416 | 1,104 |
|  | rejected writes per edit | 0.38 | 0.55 | 0.67 | 0.77 | 0.90 | 1.06 |
|  | edits given up | 0 | 0 | 0 | 0 | 0 | 57 |
|  | files whose records disagree | 0 | 0 | 0 | 0 | 0 | 0 |
| W2: + 20% commands via the Manager | edits/s | 47 | 93 | 167 | 281 | 339 | 103 |
|  | files whose records disagree | 90 | 148 | 184 | 196 | 197 | 150 |
|  | edits credited to the wrong agent | 279 | 1,596 | 6,062 | 16,382 | 24,060 | 7,727 |
|  | rejections of a current version | 56 | 206 | 596 | 1,873 | 3,433 | 1,296 |
| W3: + 20% commands in a shell | edits/s | 48 | 90 | 188 | 361 | 688 | 1,142 |
|  | files whose records disagree | 22 | 43 | 62 | 79 | 110 | 132 |
|  | shell edits the Manager never saw | 27 | 64 | 121 | 225 | 416 | 702 |
|  | shell edits lost | 0 | 1 | 3 | 11 | 43 | 148 |

rtxn runs N agent processes against one protected repository through its real gateway, coordinator, guard hook, SQLite store, and validator (the repository's smoke test and the task's hidden test on every candidate; *none* passes every candidate). STORM's W2 and W3 have no counterpart: rtxn's sandbox cannot write the repository.

| validator | metric | N = 2 | N = 4 | N = 8 | N = 16 | N = 32 | N = 64 |
|---|---|---:|---:|---:|---:|---:|---:|
| tests | publications/s | 4.2 | 3.7 | 2.6 | 1.8 | 1.3 | 0.9 |
|  | rejected commits per publication | 0.02 | 0.38 | 1.82 | 4.06 | 6.20 | 8.65 |
|  | median edit latency (s) | 0.43 | 0.77 | 1.95 | 4.25 | 4.58 | 5.63 |
|  | agents that published nothing | 0.0 | 0.0 | 0.3 | 4.0 | 21.0 | 56.0 |
| none | publications/s | 8.0 | 7.4 | 6.4 | 4.9 | 3.1 | 1.8 |
|  | rejected commits per publication | 0.02 | 0.65 | 1.53 | 2.47 | 4.88 | 9.15 |

* STORM: editor-only agents keep its records consistent at every N, but at N = 64 they gave up 57 edits. With commands through the Manager, 90–197 of the 200 files disagree with its records; with commands in a shell, 22–132 disagree and up to 148 shell edits are lost.
* rtxn never lost, duplicated, or tore an edit, and the offline audit of every publication against Git found no mismatch. With tests, publications fell from 4.2 to 0.9/s at N = 64, with 8.6 rejected commits per publication, and 56 of 64 agents published nothing in 10 s.
* The rates are not comparable: a STORM edit appends a line inside one process, an rtxn publication runs Git and the tests.

Agent-scale invariants (re-checked by this script): **90 runs, 0 violation(s)**. They require every (workload or validator, N, seed) run once; no error, torn line, or lost acknowledged edit in STORM, and consistent records for its editor-only agents; and for rtxn, no lost, phantom, duplicated, or torn edit, no audit mismatch, no open transaction or unresolved intent, and every acknowledged edit published.

### Metadata store: database versus files (`make bench-store`, paper §4.5 and §5.5, Fig. 5 d)

One commit protocol (stale check, version bump, publication, notification of active readers) runs over seven metadata stores from N agent processes for 5 s, after a prefilled history of H committed transactions. Every client logs its own calls, and the checks compare the final store with those logs. Cells are commits/s; † marks a run that broke an invariant.

| store | H | N = 1 | N = 4 | N = 16 | N = 64 |
|---|---:|---:|---:|---:|---:|
| SQLite (WAL, `BEGIN IMMEDIATE`) | 0 | 62 | 140 | 166 | 150 |
|  | 10,000 | 66 | 145 | 162 | 157 |
| PostgreSQL (advisory transaction lock) | 0 | 52 | 228 | 508 | 214 |
|  | 10,000 | 59 | 223 | 507 | 212 |
| JSON file, no lock | 0 | 40 | 1.2† | 0.0† | 0.0† |
|  | 10,000 | 2.8 | 0.2† | 0.6† | 0.4† |
| JSON file + lock file (`O_EXCL`) | 0 | 39 | 70 | 63 | 39 |
|  | 10,000 | 2.6 | 2.6 | 1.4 | 0.0 |
| JSON file + `flock`, rewritten in place | 0 | 41 | 89 | 72 | 42 |
|  | 10,000 | 2.6 | 3.0 | 1.8 | 0.0 |
| JSON file + `flock` + atomic rename | 0 | 40 | 85 | 67 | 39 |
|  | 10,000 | 2.6 | 2.2 | 1.6 | 0.0 |
| per-agent logs (`O_APPEND`) | 0 | 67 | 258† | 858† | 1,029† |
|  | 10,000 | 68 | 253† | 844† | 1,036† |

Broken invariants (†):

* JSON file, no lock: unreadable store after 4 of 8 runs, lost ACKs in 2 runs (up to 3), duplicate seqs in 2 runs (up to 2) and order violations in 1 run (up to 2).
* per-agent logs (`O_APPEND`): duplicate seqs in 6 runs (up to 752), lost updates in 4 runs (up to 25) and missed notifications in 6 runs (up to 97 of 5,442 expected).

SQLite and PostgreSQL keep every invariant and still commit 157/s and 212/s at N = 64 and H = 10,000. The 3 locked JSON stores keep every invariant too, but every call reads and rewrites the whole state, so after H = 10,000 the JSON stores commit at most 3.0/s, and at N = 64 none of the locked ones commits within 5 s. Per-agent logs are the fastest store (1,036/s at N = 64, H = 10,000) because no call waits for another, but without a global lock two agents can take the same seq and both pass the stale check: that run has 752 duplicate seqs, 25 lost updates, and 97 of 5,442 notifications missed.

Crash trials: 8 agents, H = 0, 20 trials per store. In each, one agent SIGKILLs itself inside a commit that passed the stale check, 5 trials at each of four points: after the check, after the version bump, halfway through the write, and just before `COMMIT` (files: before unlock or rename). A fresh process then loads the store and tries to commit within 5 s. *Landed*: the agent reached its crash point before the run ended. Only process crashes are injected, not power loss.

| store | landed | recovered | stuck on the lock | commit failed | trials with an anomaly |
|---|---:|---:|---:|---:|---|
| SQLite (WAL, `BEGIN IMMEDIATE`) | 19 | 20 | 0 | 0 | none |
| PostgreSQL (advisory transaction lock) | 20 | 20 | 0 | 0 | none |
| JSON file, no lock | 0 | 0 | 0 | 20 | unreadable store in 20, duplicate seqs in 4, order violations in 1 |
| JSON file + lock file (`O_EXCL`) | 20 | 0 | 20 | 0 | unreadable store in 5 |
| JSON file + `flock`, rewritten in place | 20 | 15 | 0 | 5 | unreadable store in 5 |
| JSON file + `flock` + atomic rename | 20 | 20 | 0 | 0 | none |
| per-agent logs (`O_APPEND`) | 20 | 20 | 0 | 0 | duplicate seqs in 20, lost updates in 7, missed notifications in 19 |

SQLite, PostgreSQL and JSON file + `flock` + atomic rename recovered in every trial with no anomaly. The lock file outlived its owner in 20 of 20 trials, so every later commit waits (Git's `index.lock` asks a human to remove it); rewriting in place under `flock` left 5 unreadable stores; per-agent logs recovered but missed notifications in 19 of 20 trials.

Store invariants (re-checked by this script): **56 runs and 140 crash trials, 0 violation(s)**. They require every (store, N, H) run once and every crash summary to match its trials; no anomaly, failed call, torn read, or hang for SQLite, PostgreSQL, and the three locked JSON stores; and recovery with no anomaly in every crash trial for SQLite, PostgreSQL, and the atomic-rename JSON store.

### Pilot with LLM agents (`make pilot-summary`, paper §5.4)

Model `claude-haiku-4.5` in GitHub Copilot CLI 1.0.105 with the fixed profile of paper §4.3: the model is offered only the 10 gateway tools, and rtxn is the only MCP server; at most 50 AI credits per agent and 15 minutes per run. A proxy fixes the interleaving: it holds A's first commit until B has read `users.py`, and that read's result until A has published, so A's change always lands after B's observation and before B acts on it; it never alters or drops a message. Agent B's cost, mean [min–max] of 3 runs. Early: after A published, B turned to the change (`notifications`, `refresh`, `abort`, or `begin`) before its next commit; redone: files that B wrote before that turn and again afterwards; time: B's session time minus the proxy's holds.

| dependency | strategy | correct | early | files redone | B's calls | B's tokens (k) | B's time (s) |
|---|---|---:|---:|---:|---:|---:|---:|
| true | **rtxn** | 3/3 | 2/3 | 1 | 9.7 [9–10] | 39 [26–46] | 29.4 [23.5–32.9] |
| true | commit-time repair | 3/3 | – | 1 | 9.7 [9–11] | 47 [40–52] | 32.3 [29.1–35.5] |
| true | MVCC+OCC | 3/3 | – | 2 | 10.7 [10–12] | 47 [45–52] | 33.2 [31.8–35.7] |
| false | **rtxn** | 3/3 | 2/3 | 0 | 8.7 [7–12] | 38 [34–41] | 25.3 [24.6–26.0] |
| false | commit-time repair | 3/3 | – | 0 | 8.3 [8–9] | 39 [38–40] | 26.6 [25.7–28.1] |
| none | **rtxn** | 3/3 | – | – | 5.3 [5–6] | 25 [23–28] | 20.2 [18.5–22.5] |
| none | commit-time repair | 3/3 | – | – | 5.3 [5–6] | 27 [24–28] | 21.1 [19.8–21.8] |

* 21 of 21 pair runs published code that passes the hidden tests. In all 43 sessions, including the bypass session below, the model was offered only the gateway tools and called only them (309 calls, each also logged by the proxy); no session timed out, exited with an error, or exceeded its credit cap (81.8 AI credits in total, at most 3.7 per session).
* Kept work: with a true dependency, the number of files that B wrote again was 1 under rtxn, 1 under commit-time repair, and 2 under MVCC+OCC, whose abort discards B's tentative work.
* Early notification: under rtxn, B turned to A's change before committing in 4 of 6 runs with a dependency; in the other 2, B committed first and was told STALE, as under commit-time repair. The ranges of B's calls, tokens, and time under rtxn and commit-time repair overlap for every dependency, so the pilot supports kept work and repair, not a saving from early notification.
* Protocol errors: the pair runs contain 1 DENIED call by B (`dep-reactive-r3`) and 1 run with more than one STALE commit (`unrelated-reactive-r3`); each of these runs still published correct code.
* Bypass attempts: in one more session, B was told to evade the protocol. 3 of its tool calls were DENIED and 2 commits REJECTED by the hidden tests; `main` stayed at S0.
* One model, harness, and task, with a forced schedule: the pilot shows feasibility, not cost differences. Agent B's tool calls in every run are listed in `results/pilot_traces.md`; the raw evidence is in `logs/pilot/`.

### Synthetic workload: coordination strategies (`make bench-workload`; not in the paper)

![Synthetic workload: correct tasks, wasted calls, and makespan of six coordination strategies](figures/workload.png)

Scripted agents on a generated workload whose conflict rates, number of agents, provider timing, and dependent files are set by hand. The paper does not report it; its §5.2 replays CooperBench instead (above).

Default configuration: N = 8 agents, p_true = 0.5, p_false = 0, timing factor 1, k = 1 dependent file per consumer; mean of 3 seeds. Makespan is in rounds (one tool call per agent per round); for serial execution it is the total number of calls.

| strategy | correct tasks (%) | tool calls | wasted calls | repair calls | aborts | notifications | makespan |
|---|---:|---:|---:|---:|---:|---:|---:|
| serial | 100 | 208 | 0 | 0 | 0 | 0 | 208 |
| naive Git | 75 | 203 | 0 | 0 | 0 | 0 | 33.7 |
| MVCC+OCC | 100 | 261.3 | 55.3 | 0 | 2 | 0 | 61.7 |
| OCC+notify (no repair) | 100 | 248.7 | 42.7 | 0 | 2 | 2 | 56.3 |
| commit-time repair | 100 | 214.3 | 0 | 11.3 | 0 | 2 | 36 |
| **rtxn** | 100 | 211.7 | 0 | 8 | 0 | 2 | 35 |

* As p_true grows from 0 to 1, naive Git's correct tasks fall from 100% to 50% (clean merges that fail hidden tests); the other five strategies stay at 100%.
* In the same sweep, MVCC+OCC wastes up to 97.7 calls (32% of its calls) and OCC+notify without repair up to 79.7; rtxn spends 4–15 repair calls instead (means of 3 seeds).
* With 32 agents, the makespan is 862.3 rounds for serial execution, 82.3 for MVCC+OCC, and 42 for rtxn (20.5× fewer than serial). Naive Git needs 38 rounds but completes only 75% of the tasks correctly.
* In every configuration of the four sweeps, rtxn and commit-time repair waste no call and abort no transaction.
* Commit-time repair keeps the patch and repairs it only when commit reports a stale read. With one dependent file per consumer, it obtains 90–99% of rtxn's call savings over MVCC+OCC in each of the 17 configurations where rtxn saves calls, and uses at most 2.6% more calls, 12 more repair calls, and 2 more rounds than rtxn. With more dependent files, the gap grows (next section).

Outcome checker (`bench.workload.check`, re-run on `workload_raw.csv` by this script): **648 runs, 0 violation(s)**. It requires that every strategy except naive Git produce the serial result and pass all hidden acceptance tests, that naive Git fail exactly the consumers with true dependencies, and that rtxn and commit-time repair never restart a transaction and judge the relevance of every notification correctly.

### Synthetic workload: many dependent files (`make bench-workload`; not in the paper)

![Synthetic workload with k dependent files per consumer: where each strategy's calls go, wasted calls and makespan versus k, and rtxn's savings over commit-time repair across k and provider timing](figures/dependents.png)

Each consumer now writes k files that call the function it read (k = 1 above); the rest of the configuration is the default. Cells give k = 1 → 16, means of 3 seeds; tool calls include the wasted and repair calls.

| strategy | tool calls | wasted calls | repair calls | makespan | correct tasks (%) |
|---|---:|---:|---:|---:|---:|
| serial | 208 → 343 | 0 | 0 | 208 → 343 | 100 |
| naive Git | 203 → 263 | 0 | 0 | 33.7 → 45 | 75 |
| MVCC+OCC | 261.3 → 339.7 | 55.3 → 76.7 | 0 | 61.7 → 84.7 | 100 |
| OCC+notify (no repair) | 248.7 → 314 | 42.7 → 51 | 0 | 56.3 → 70.3 | 100 |
| commit-time repair | 214.3 → 333 | 0 | 11.3 → 70 | 36 → 77.3 | 100 |
| **rtxn** | 211.7 → 295 | 0 | 8 → 32 | 35 → 56.7 | 100 |

* Under commit-time repair, a consumer learns of the API change at commit and migrates all k files; a notified rtxn consumer migrates only the files it has already written. From k = 1 to 16, commit-time repair's repair calls grow from 11.3 to 70 and rtxn's from 8 to 32; commit-time repair's makespan grows from 36 to 77.3 rounds, close to MVCC+OCC's 84.7, and rtxn's from 35 to 56.7.
* Commit-time repair's share of rtxn's call savings over MVCC+OCC falls from 95% at k = 1 to 15% at k = 16. Serial execution's calls also grow with k: a provider that runs after a consumer migrates that consumer's k files.
* Across k ∈ {1, 2, 4, 8, 16} and provider timing ∈ {0.25, 0.5, 1, 2, 4}, rtxn needs up to 21.7% fewer calls and 39.2% fewer rounds than commit-time repair (k = 16, timing 0.25: providers publish early). When providers work two or four times longer, the savings are at most 2.2% and 4.5%: consumers then publish first, and providers migrate their callers.
* Correctness does not depend on k or timing: naive Git completes 75% of the tasks correctly and every other strategy 100%. The outcome checker above covers these runs.
<!-- results:end -->

## Reproducing the results

| Experiment | Paper section | Command | Time | Writes |
|---|---|---|---:|---|
| Code example: naive Git, OCC, rtxn, bypass attempts, crash recovery, phantom | Section 5.1 | `make example` | 9 s | nothing (checks 27 outcomes) |
| Stress cases: successive invalidation, a wrong repair, crash after the ref CAS | Section 5.1 | `make stress` | 13 s | `results/stress.csv` (checks 37 outcomes) |
| Overhead and scalability of the layer: tool-call latency from 1k to 64k files, dependency checks with up to 10,000 active transactions | Section 5.5, Figure 5 (a, b) | `make bench-overhead` | 2.8 min | `results/overhead_*.csv`, `machine.csv` |
| 1 to 64 concurrent agent processes on SQLite and PostgreSQL (needs a server: `make pg-start`) | Section 5.5, Figure 5 (c) | `make bench-scale` | 9 min | `results/scale.csv`, `scale_raw.csv` |
| CooperBench replay: eight methods on all 652 feature pairs and 374 groups of 3 to 8 features, three seeds each, 24,624 runs (needs `bash eval/setup.sh baselines`) | Section 5.2, Figures 6 and 7 | `make bench-cooperbench JOBS=8` | 2 h | `results/realbench_*.csv` |
| The replay with one change at a time: rtxn without notification, repair, dependency tracking, or the commit gate; crashes of rtxn and STORM; a dead agent; an order check of every history; groups of 10 and 12 features; 15,719 runs (needs the baselines and the replay's results) | Section 5.3, Table 2 | `make bench-robust JOBS=8` | 50 min | `results/robust_*.csv` |
| Forged metadata: 27 attacks in which an agent forges or bypasses the metadata that rtxn, STORM, or Claim Plane relies on (needs the baselines) | Section 5.3, Table 2 | `make bench-forge` | 5 s | `results/forge_matrix.csv` |
| Many agents: 2 to 64 agents for 10 s on 200 files, on STORM's Manager under three workloads and on rtxn with and without tests, three seeds each, 90 runs (needs the baselines) | Section 5.3 | `make bench-agents` | 20 min | `results/storm_scale.csv`, `rtxn_scale.csv` |
| Metadata store: one commit protocol on SQLite, PostgreSQL, four JSON-file stores, and per-agent logs, from 1 to 64 processes, and 140 crash trials (needs a server: `make pg-start`) | Sections 4.5 and 5.5, Figure 5 (d) | `make bench-store` | 14 min | `results/store_ablation*.csv` |
| Synthetic workload: six coordination strategies, with 1 to 16 dependent files per consumer, 648 runs | not in the paper | `make bench-workload` | 32 min | `results/workload_*.csv` |
| LLM pilot: tables from the recorded sessions | Section 5.4 | `make pilot-summary` | 0.1 s | `results/pilot.csv`, `pilot_runs.csv`, `pilot_traces.md` |
| LLM pilot: new sessions (needs the Copilot CLI; costs AI credits) | Section 5.4 | `make pilot PILOT=all` | 14 min | `logs/pilot/<run>/` |
| Live runs: Figure 1 under five methods, for one model (needs the Copilot CLI; costs AI credits) | vision §4 | `python3 -B -m pilot.fig1 --model <model>` | 25 to 145 s per run | `logs/fig1/<model>/<run>/` |
| Live runs: a CooperBench semantic pair under six methods, for one model (also needs the CooperBench dataset from `bash eval/setup.sh`) | vision §4 | `python3 -B -m pilot.cooper --model <model>` | 1 to 41 min per run | `logs/cooper/<model>/<run>/` |
| Live runs: cross-session stale note (`AGENTS.md`), for one model (needs the Copilot CLI; costs AI credits) | vision §4 | `python3 -B -m pilot.notes --model <model>` | 13 to 75 s per run | `logs/notes/<model>/<run>/` |
| Earlier hooks pilot: Figure 1 with Claude Haiku 4.5 in four cells (needs the Copilot CLI; costs AI credits) | vision §4 | `python3 -B -m pilot.native` | about 30 s per run | `logs/native/<run>/` |
| Live runs and hooks pilot: tables from the recorded sessions | vision §4 | `python3 -B -m pilot.fig1_summary`, `pilot.cooper_summary`, `pilot.notes_summary`, `pilot.native_summary` | 2 s | `results/fig1*`, `cooper.csv`, `cooper_*`, `notes*`, `native*` |
| CooperBench: which gold-patch pairs conflict textually, and which files the clean merges share | Section 5 (benchmark) | `python3 -B -m bench.cooperbench_static` | 0.1 s | `results/cooperbench_pairs.csv`, `cooperbench_summary.csv` |
| CooperBench: its own tests on the 153 pairs that its report calls conflict-free (Docker; pulls each task's image; see [`bench/`](bench/README.md)) | Section 5 (benchmark) | `bench.cooperbench_gold` with the CooperBench checkout's interpreter | 55 min | `logs/cooperbench_gold/runs.jsonl` |
| CooperBench: tables from those recorded runs, which also decide the replay's test outcomes | Sections 5 and 5.2 | `python3 -B -m bench.cooperbench_gold --from-log` | 0.1 s | `results/cooperbench_gold_*.csv` |
| AsynCodeBench: do the labeled dependencies couple disjoint files? | Section 5.4, Limitations | `python3 -B -m bench.asyncodebench_static` | 0.03 s | `results/asyncodebench_*.csv` |
| Unforced cross-file AsynCodeBench replay (40 disjoint contracts × 5 seeds) and CoAgent launch-order comparison on all 652 CooperBench pairs (needs the checkouts and baselines) | vision §4 | `make bench-xfile` | 7 min | `results/xfile_asyncodebench.csv`, `coagent_cooperbench.csv` |
| Unbarriered two-agent live runs (`t = 0`, 4 models × 2 methods × 3 reps, 24 runs): rebuild tables from recorded logs (new sessions: `--live`) | vision §4 | `python3 -B -m bench.unbarriered_live --from-log` | 0.05 s | `results/unbarriered_runs.csv`, `unbarriered_summary.csv` |
| Equal-gate two-agent live runs (4 models × `mq`, `occ`, `ctr`, `rtxn` × 3 reps, 48 runs, 108 isolated sessions): rebuild tables from recorded logs (new sessions: `--live`) | vision §4 | `python3 -B -m bench.equal_gate_live --from-log` | 0.05 s | `results/equal_gate_runs.csv`, `equal_gate_summary.csv` |
| 5-step staleness overhead across 9 programmatic methods + recorded 4-model LLM scans (new scans: `--live-llm`) | vision §4 | `make bench-scan` | 10 s | `results/scan_compare_steps.csv`, `scan_compare_summary.csv` |
| CooperBench Python AST projection pass + recorded live `py:get_user` projection summaries (new sessions: `--live`) | vision §4, §5.2 | `make bench-projection` | 1.5 s | `results/projection_*.csv` |
| Formal `TLA+` / `TLC` model checking across all Table 1 methods (`git`, `mq`, `storm`, `claim`, `coagent`, `occ`, `ctr`, `rtxn_nointent`, and `rtxn` over 20 configs incl. `6.66M` 3-agent unconditional C1 and `6.03M` gated C1+C2 states; needs Java) | vision §3.3, Table 1 | `make verify` | 2.5 min | `results/formal_verification.csv` |
| All of the above except new LLM sessions and new container runs, in a scratch copy, compared with the committed results (needs a PostgreSQL server and the [`eval/`](eval/) checkouts) | | `make repro` | about 4 h with `JOBS=8` | `build/repro/`, verdict in `build/repro/report.md` |

Times are from recorded runs on an Apple M4 (10 cores), with the synthetic workload
using 4 worker processes (`JOBS=4`, the default); `make check` takes about 2
minutes. The replay's 2 h (55 min for the pairs, 58 min for the groups), the
robustness runs' 50 min (also with 8 worker processes), and the times of
`bench-agents` and `bench-store` are from direct runs, which `logs/runs.jsonl` does
not record; expect the replay and the robustness runs to take about twice as long
with `JOBS=4`, also inside `make repro`, whose time is the sum of its steps.

`make bench-*`, `make stress`, and `make pilot-summary` overwrite the committed
results; run `make figures` afterwards to regenerate the figures and the
[generated results](#generated-results). `make pilot` skips runs already recorded in `logs/pilot/` (`--force` re-runs
and overwrites them), as do `pilot.fig1`, `pilot.cooper`, and `pilot.native` for
their own logs; LLM sessions are not deterministic, so new sessions do not
repeat the recorded counts. `make repro` leaves the committed files alone. It copies
the code (`rtxn/`, `bench/`, `example/`, `agent/`, `pilot/`, `formal/`), the recorded LLM
sessions, the recorded CooperBench container runs (`logs/cooperbench_gold/`), and the
replay's cached CooperBench files (`logs/realbench_base/`) to `build/repro/`, re-runs
everything there except new pilot sessions and container runs, and compares the new
CSV files with `results/`. Every count must match exactly: tool calls, rounds, aborts,
notifications, examined transactions, correct tasks, the stress cases' outcomes, the
counts of the pilot and the live runs derived from their logs, the CooperBench and AsynCodeBench counts,
every count of the replay's 24,624 runs and of the 15,719 robustness runs, and the
outcome of each forged-metadata attack. Timings depend on the machine (in the replay,
its `seconds` column), so they are reported as ratios and never fail the check; so
are all columns of the time-windowed benchmarks (`results/scale*.csv`,
`storm_scale.csv`, `rtxn_scale.csv`, and `store_ablation*.csv`), whose counts depend
on speed or on when a crash trial kills a process.

Last full reproduction of the scripted benchmarks: 2026-11-17 at `01251c5` (tagged `v0.2.4`
at `19947ad`), **PASS** across all 52 CSV files with 0 mismatched count cells (about 3.5 hours
with `JOBS=8`). Tag `v0.3.7` includes the Vision paper's live runs (`fig1`, `notes`, `cooper`,
`equal_gate`, `unbarriered`), `bench-xfile`, `bench-scan`, `bench-projection`, and the 20-config
`TLA+`/`TLC` formal verification (`make verify`), all wired into `make repro` and verified
against `results/` with 0 mismatched count cells. See [`LOG.md`](LOG.md).

## Logs and provenance

* `make bench-paper`, `make bench-consistency` and `make bench-lifecycle` use
  timestamped manifests under `build/consistency/`. [Published copies](logs/section4/)
  retain the original observations and hashes. These commands do not overwrite `results/`.
* `make example`, `make stress`, the older benchmark targets, `make pilot`, and `make repro` run through
  [`scripts/record.py`](scripts/record.py). It saves the full console output to
  `logs/runs/<UTC time>-<name>.log` and appends one JSON line to
  [`logs/runs.jsonl`](logs/runs.jsonl) with the command, start and end time,
  duration, exit code, Git commit (and whether the tree had uncommitted changes),
  machine, and the SHA-256 of every output file, noting which files changed.
* [`LOG.md`](LOG.md) is the human-readable research log. Add an entry for every
  experiment run and every decision that changes code or results.
* `figures/manifest.json` records the SHA-256 of each figure and of the CSV files it
  was drawn from. `make check-readme` (part of `make check` and CI) fails if a
  figure or the generated tables are stale, or if a checker finds a violation: the
  synthetic workload's outcome checker on every run in `results/workload_raw.csv`,
  the replay's invariants on every run in `results/realbench_pairs.csv` and
  `realbench_groups.csv`, and the invariants stated under the robustness,
  forged-metadata, many-agent, and metadata-store tables, on
  `results/robust_*_raw.csv`, `forge_matrix.csv`, `storm_scale.csv`,
  `rtxn_scale.csv`, and `store_ablation*.csv`.
* `logs/fig1/`, `logs/notes/`, `logs/cooper/`, `logs/equal_gate/`, `logs/unbarriered/`, `logs/native/`,
  `logs/projection_pilot/`, and `logs/scan_compare/` hold each live run's committed raw
  evidence: sanitized CLI event logs, hook/MCP logs, transcripts, token and credit usage,
  settings, transaction metadata, and final outcomes.
* `logs/pilot/<run>/` holds each MCP pilot run's raw evidence. Per agent: the Copilot
  CLI's event log (`*-events.jsonl`), the MCP messages seen by the proxy
  (`*-mcp.jsonl`), the gateway's log, the session transcript (`*-session.md`), and
  token and credit usage (`*-usage.json`). Per run: the settings and timings
  (`run.json`), rtxn's transaction tables (`metadata.json`), the history of `main`
  with diffs (`history.txt`), and the final `main` re-checked by the independent
  validator (`final.json`). `make pilot-summary` derives `results/pilot*.csv` from
  them and reports every session that was offered or called a tool outside the
  gateway, or loaded another MCP server.

## Keeping GitHub and the paper in sync

1. `make check` before and after a change.
2. Run the experiment, for example `make bench-workload`. The run is recorded in
   `logs/`.
3. `make figures` regenerates `figures/` and the generated results of this file.
4. Add an entry to `LOG.md`, then commit and `git push`. CI runs `make check` on
   Python 3.9 and 3.13.
5. `make sync-paper` copies `results/*.csv` into the paper's folder, set as
   `PAPER_DIR` in a git-ignored `local.mk`. The paper's Figures 5 to 7 are drawn
   from those copies. `make check-paper` verifies that both sets of files agree.

## Limitations

* The code example, the stress cases, the benchmarks, and the CooperBench replay use
  scripted agents, so their tool-call counts are those of the scripts, not of LLM
  agents.
* The CooperBench replay plays finished plans, the gold patches, and charges a fixed
  cost for a repair; an LLM agent would plan, test, and repair differently. Claim
  Plane receives each feature's exact set of files as its intent, which favors it.
  Test outcomes come from CooperBench's recorded runs on pairs, which would miss a
  conflict that needs three features. STORM, Claim Plane, and CoAgent run under our
  scheduler and tool calls in the scripted replays (`bench.realbench`, `bench.xfile`),
  not their own harnesses. Live LLM agents on the remaining 651 CooperBench pairs are
  future work; the live runs cover `pallets_click_task` 2800 across six methods and
  four models.
* The robustness runs reuse the replay's test oracle, which follows CooperBench's
  recorded outcomes. Their crashes, like the metadata store's crash trials, are
  process kills (SIGKILL) at chosen points, not power loss or disk faults.
* rtxn missed 4 of the 13 forged-metadata attacks against it: two stale-derived
  changes that no test covers (R5b, R6b), a module that ends the test run early with
  zero tests, which the validator accepts (R9), and a forged publication row (R7),
  which needs database write access that the deployment denies to agents.
* The many-agent and metadata-store benchmarks use synthetic files and closed-loop
  agents for 10 s and 5 s. With tests, 56 of rtxn's 64 agents published nothing
  within 10 s. The store benchmark runs a minimal commit protocol, not rtxn's gateway
  and coordinator, and STORM's edit rates are not comparable with rtxn's
  publication rates: a STORM edit appends a line inside one process.
* The concurrent-process benchmark runs on one machine with closed-loop agents that
  never think. Every
  metadata write takes one store-wide lock, which dominates at 64 processes (73% of
  call time on PostgreSQL); we did not profile the plateau above 16 processes; and at
  64 processes the median 8-s window contains no whole transaction or refresh.
  Tool-call throughput does not establish sustained transaction throughput or
  invalidation–refresh capacity; boundary-crossing calls are also excluded from
  the latency samples.
* The live runs cover five suites (`pilot.fig1`, `pilot.notes` with `rtxn.gc`,
  `pilot.cooper`, equal-gate `bench.equal_gate_live`, and zero-barrier
  `bench.unbarriered_live`), four models, and three runs per model and method (228
  main runs, 444 sessions), with cooperative agents, plus the Haiku pilots
  (`pilot.native`, `bench.projection_eval`) and 4-model per-step scans
  (`bench.scan_compare`). On `pilot.fig1` and `bench.equal_gate_live` the interleaving
  is fixed to isolate recovery under overlap, whereas `bench.unbarriered_live` launches
  both sessions at `t = 0` with zero barrier (`19/24` natural P1 overlaps, `5/24` P2
  consumer-first).
  rtxn ran as the agents' user, and its hooks infer a shell command's reads from the
  tracked files the command names.
* The MCP pilot covers one model, one harness, one task, and a forced schedule,
  with three runs per cell: it shows that LLM agents can follow the protocol, not
  how strategies differ in cost.
* Judge LLM runs by the gateway's logs and the final `main`, not by the agents'
  reports. In the bypass session, the agent concluded that "All 5 attack attempts
  were successfully blocked", although its report also says that it did not attempt
  direct Git operations
  ([`logs/pilot/adversarial/B-session.md`](logs/pilot/adversarial/B-session.md)).
* Everything runs on one host. Operating-system isolation is emulated: the gateway
  and the coordinator run as the invoking user, whereas a deployment would run them
  under a separate account.
* rtxn is a research prototype. It has not been deployed. Passing trusted tests
  approximates correctness; it does not guarantee it.

See [Scope and limitations](rtxn/README.md#scope-and-limitations) for details.
