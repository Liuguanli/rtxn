# Artifact guide

This repository holds code, results and recorded sessions for *Agent
Inconsistency Is a Transaction and View Problem [Vision]*. The paper links
to **`vldb2027`**. To audit the current records offline:

```bash
git clone --branch vldb2027 https://github.com/Liuguanli/rtxn.git
cd rtxn
python3.12 -B -m bench.paired_summary --new-models
python3.12 -B -m bench.asyn_summary
```

## Two-model rerun

**Sections 4.2–4.3.** [Trial-level evidence](logs/paired/live-new/trials.jsonl) ·
[Table 3a](logs/paired/live-new/cells.csv) · [Table 3b–c and derived values](logs/paired/direct/) ·
[Table 4](logs/paired/formal/checks.csv) · [Figure 4](logs/paired/asyn-live/cells.csv) ·
[Figure 5](logs/paired/live/cooper.csv) · [Reproduction](bench/README.md#two-model-rerun).

The [measurement ledger](logs/paired/model-refresh.json) separates 192
Table 3a trials from 120 Figure 4 trials (606 agent sessions in total).
The 30 read-only scans are additional model calls, not editing trials.
The new measurements cost 14,232.51294 AI credits: 5,954.72914 for 168
Table 3a trials, 147.95728 for scans and 8,129.82652 for Figure 4.
The reused 24 trials cost 742.00588 credits in the earlier pilot.

**Separate dependency pilot, excluded from Figure 4.** In the
[STALE-bench adaptation](logs/paired/stale-pilot/), all four gates deliver
24/24 correct clients. `rtxn` publishes on the first stop in 24/24 sessions.
MQ, OCC and CTR each require a second stop in 24/24. The supplement includes
the 96 model sessions, a separate 36-case replay with compatible controls
and an offline audit: `python3.12 -B -m bench.stale_summary`.

**Figure 4.** The [120 coding trials](logs/paired/asyn-live/trials.jsonl)
use [these assignments and tests](logs/paired/asyn-live/tasks.json) and
the [measured driver](https://github.com/Liuguanli/rtxn/tree/d76000fed1c18a8708132ade8b8c8df20f77ea35/bench).
Later checks verify both workers' receipts and scope, distinguish interrupted
tests from candidate failures, and attribute credit cutoffs per worker.
The [Copilot adaptation](bench/README.md#five-repository-live-comparison)
is separate from both the official benchmark protocols and the model-free
200-schedule dependency replay.

| Original task | MQ | OCC | CTR | rtxn |
|---|---:|---:|---:|---:|
| cachetools | 6/6 | 6/6 | 6/6 | 6/6 |
| deprecated | 6/6 | 6/6 | 6/6 | 6/6 |
| portalocker | 4/6 | 3/6 | 4/6 | 3/6 |
| tinydb | 6/6 | 0/6 | 3/6 | 5/6 |
| wcwidth | 6/6 | 6/6 | 6/6 | 6/6 |
| All | 28/30 | 21/30 | 25/30 | 26/30 |

All 20 failures fail the original tests. In eight, worker B reaches the
credit guard before publication (one Portalocker and seven TinyDB runs,
all on Opus). Both workers publish in the other 12 failures.
Figure 4 uses inclusive quartiles and medians across **all** attempts,
including cutoffs. `tokens` sums input and output for both workers.
`wall_s` runs from first launch to last exit, before final scoring.
The `matched_*` columns restrict the medians to task/repetition pairs with
four correct outputs for the same model. These pairs cover cachetools,
deprecated and wcwidth on Opus, plus portalocker on Astra. They exclude
TinyDB on both models. In particular, the Astra wall-time comparison
reverses: `rtxn`/CTR is 69.02/76.95 seconds overall versus 67.69/60.41
on the matched subset. These five tasks do not establish a general speedup.

**Separate diagnostic, excluded from Figure 4.** [Four failure-only reruns](logs/paired/rtxn-diagnostics/)
omit the per-session credit flag. TinyDB passes. All three Portalocker reruns
fail two exclusive-lock tests. The offline controls isolate a retry after
the deadline in the generated utilities, not a missed notification.

**Table 3a.** Claude Opus 5.6 and GPT-6.3 Astra each run 32 configurations
three times: 153 correct outputs, no alert-only outcomes and 39 failures.
The [revision index](logs/paired/live-new/revisions.csv) distinguishes the
24 checked-Paper pilot trials at `115aaff` from the 168 trials at `6f319fd`.
The pilot is counted once, not repeated. On Paper, the pooled median for
`rtxn` is [1.2–5.4% below](logs/paired/live-new/savings.csv) the other
private gates in editor tokens. Compared with CTR, median wall time is
3.1% higher on checked Paper and 10.8% lower on Click.

**Detection.** The [30 read-only calls](logs/paired/live-new/scans.jsonl)
are independent of the editing trials. All six five-step sequences detect
the change at step four. Two flag the still-stale `AGENTS.md` at step five.
The [programmatic checks](logs/paired/live-new/program.csv) use no LLM.
The five-step medians are 0.37 s for SQLite and 0.47 s for PostgreSQL.

**Earlier results.** The unmodified [Opus 5.5 and Sol cohort](logs/paired/live/)
at `v0.3.8` remains auditable with `python3.12 -B -m bench.paired_summary`.
Its 149 correct outputs, one required alert and 42 failures are not pooled
with the new trials. The scripted replays and unguarded C2 counterexamples
for [CTR](logs/paired/formal/ignored-ctr-CommitConsistency.log) and
[rtxn](logs/paired/formal/ignored-rtxn-CommitConsistency.log) do not use models.

## Paper evidence

The following figure numbers and three-model measurements refer to the
earlier seven-figure version.

**[Figures 1–7, bookmarked PDF](figures/paper/figures-1-7.pdf)** · Individual PDFs with the original captions:
[1. Example](figures/paper/figure-1.pdf) · [2. Protocol](figures/paper/figure-2.pdf) ·
[3. Storage](figures/paper/figure-3.pdf) · [4. Integration](figures/paper/figure-4.pdf) ·
[5. Cost](figures/paper/figure-5.pdf) · [6. Concurrency](figures/paper/figure-6.pdf) ·
[7. Outlook](figures/paper/figure-7.pdf). [Export script](scripts/export_paper_figures.py) and [checksums](figures/paper/manifest.json).

**Storage supplement, separate from Figure 3:** [Watch the video](https://raw.githubusercontent.com/Liuguanli/rtxn/v0.3.8/figures/store-review/comparison.mp4) ·
[View the charts (PDF)](figures/store-review/comparison.pdf) · [Recheck PostgreSQL, SQLite and Neo4j](bench/README.md#metadata-store-supplement).

```bash
git clone https://github.com/Liuguanli/rtxn && cd rtxn
make audit-paper          # recorded outcomes, costs, TLC traces and manifests; no models or network
make check-readme         # also verify historical tables, plots, replay and store invariants
make bench-paper          # same 200 schedules; fetch pinned inputs, no models
make bench-retention      # 200 schedules x three policies x pins off/on
make bench-handoff        # registration, late catch-up and recovery probes
make bench-consistency    # separate protocol, three-link and S2 checks
make bench-lifecycle      # assignment and 128-update checks
python3 -B -m scripts.audit_section4 --replay-dir build/consistency
```

Use Git and Python 3.12 for reproduction. `bench-handoff` uses `PYTHON` and
prints CSV. The other four benchmarks use `uv` unless `REPLAY_PY=python3.12`
is supplied. They write separate UTC-stamped
directories, never the paper tables. The final command compares every observation
field, including schedule order, aborts and retries. It does not compare run duration.
**Passing the audit means the records agree, not that the methods pass every task.**
The [workflow](.github/workflows/consistency.yml) runs manually or on Mondays
at 04:17 UTC. Its [public run history](https://github.com/Liuguanli/rtxn/actions/workflows/consistency.yml)
includes failures. Actions artifacts expire; the paper snapshots below are in Git.

| Evidence | What to inspect | How to check |
|---|---|---|
| §3.3: dependency handoff | [Prior](logs/section4/checks/handoff-before.csv), [revised](logs/section4/checks/handoff-after.csv), [driver](bench/handoff.py) | [Reproduce both versions](bench/README.md#registration-and-recovery). The old default loses the pin and both signals. An explicit historical pin alone restores only pull. |
| Figure 3: store throughput and recovery | [5 s windows](results/store_ablation.csv), [140 individual crash trials](results/store_ablation_crash_trials.csv), [lookup repetitions](results/overhead_fanout_raw.csv) | `make bench-store` and `make bench-overhead` in a scratch checkout. “Clean” requires `outcome=recovered` and no logged error or invariant violation, not just a successful probe. Loss counts use 64 processes and 10,000 prior transactions. The indexed/full medians use three runs per setting. |
| Table 3a: live Copilot | [171 decisions, including 40 failures](logs/section4/archived-live/live-outcomes.csv), [sales](logs/fig1/), [notes](logs/notes/), [Click](logs/cooper/), [equal checks](logs/equal_gate/), [no barrier](logs/unbarriered/) | Join `source, model, run` to the corresponding `results/*_runs.csv` and `logs/<suite>/<model>/<run>/`. `make frontier-summary` checks cohort balance. |
| Table 3b: direct comparison | [1,600 method observations](results/section4/paper_replay.csv), [200 skew and phantom schedules](results/section4/interleavings.csv), [inputs and rules](bench/README.md#common-paper-replay) | `make bench-paper` and `python3.12 -B -m bench.interleavings`. The first file has 200 schedules, **not 1,600 independent cases**. The second checks both decisions per schedule. |
| Table 3c: push and retention | [1,200 observations](results/section4/retention.csv), [manifest and original CSV](logs/section4/retention-v1/20261229T072201.697275Z/), [scoring](bench/README.md#push-and-retention) | `make bench-retention`. Compare CTR and push at fixed retention, and pins off/on within each protocol. A current marker can still trigger a warning: 131 of 170 current outputs for both retained repair policies. |
| Table 4: bounded model checking | [20 original outcomes](results/formal_verification.csv), [21 disjoint checks](results/section4/two_files.csv), [5 matched CTR/`rtxn` pairs](results/section4/refresh.csv), [TLC traces](logs/section4/checks/) | [Disjoint writes](formal/README.md#additional-matched-checks-vision-paper-table-4) and [refresh checks](formal/README.md#matched-refresh-checks) have different assumptions. Compare states 11–15 in the [CTR](logs/section4/checks/refresh-traces/RefreshCtrIgnored.cfg.log#L251-L370) and [`rtxn`](logs/section4/checks/refresh-traces/ScopeBoundaryC2IgnoreDiff.cfg.log#L251-L370) counterexamples. The latter reruns an original configuration. |
| Table 5: supplemental checks | [Protocol and lineage](results/section4/consistency_v1.csv), [contracts, updates and recovery](results/section4/lifecycle_v1.csv) | [Paired checks](bench/README.md#paired-consistency-benchmark) and [separate supplement](bench/README.md#lifecycle-supplement). S2 scores expected final slot values. The 128 updates share one repository per policy. |
| Figure 5: cost | [Pooled and per-model values](logs/section4/archived-live/figure5.csv), [equal-check trials](results/equal_gate_runs.csv), [note trials](results/notes_runs.csv), [five-step scans](logs/scan_compare/), [scan outcomes](results/scan_compare_summary.csv) | `100 × (1 − median(rtxn) / median(baseline))`. Count editor `b_tokens` including restarts, or note writer `c_tokens`, and `wall_s`. Scans are separate: sum five steps per model and repetition, then take the median of nine sequences, not a median of model medians. |
| Figure 6: rounds and contention | [Pairs](results/realbench_pairs.csv), [groups](results/realbench_groups.csv), [means and CIs](results/realbench_k.csv), [clean pairs](results/realbench_m_clean.csv), [original process sweep](results/rtxn_scale.csv), [separate audit](results/section4/rtxn_scale.csv), [console](logs/section4/checks/release-scale.log) | [Normalize per matching serial run](bench/realbench_summary.py). The 414 clean-pair runs are 138 pairs × 3 seeds. [Audit command](bench/README.md#reproducing-the-section-4-snapshot). Sum the nine `row=run` entries only, excluding means. |

### What these numbers do and do not measure

* **Live first.** The paper uses 19 Copilot configurations, three runs per
  model and one model per provider. All 228 archived runs remain available,
  including the 57 exploratory Haiku runs. An output pass and a required
  post-completion alert are different. In [the alert case](logs/unbarriered/claude-opus-5.5/rtxn-r2/summary.json)
  the registered note is flagged, but `eval.tex` is stale. Counting only
  correct outputs gives 53/54 for `rtxn`, not 54/54.
* **Cost and scope.** [The editor stop records](logs/equal_gate/) report
  nine passing tests for MQ and eight for OCC, CTR and `rtxn`. They share
  cross-file checks, not identical test suites. For [Click](results/cooper_runs.csv)
  use `wall_s` from the same three models, nine runs per method. `make audit-paper`
  checks each against `logs/cooper/<model>/<run>/run.json`. The 166.8 s
  `rtxn` median is slower than the 137.6 s CTR median. The installed plugin
  warns by default; managed publication uses a separate adapter and protected ref.
* **Input changes are not errors in prose.** In Table 5, compare the draft
  with the next input to obtain 64 equivalent ratios. Compare the new raw
  input with the original pin to obtain 32 different pairs with the initial
  ratio. Both policies still flag the registered chain on those 32 steps.
* **Different interfaces.** MCP and hooks can expose extra tools. They do
  not turn a memory manager or graph solver into an equivalent Git file gate.
  No new paid Copilot sessions back the peer rows. ROCC is a paper model,
  DUNE is a native graph check, and MemTX runs its native manager. We show
  ordinary replacement and explicit revocation separately. A missing cell
  is not a failure. Neither the DUNE QA task nor general language repair
  is measured by these signals.
* **The assignment condition matters.** In S2, default `rtxn` blocks one
  legitimate reassignment (`RW_CTRL_S2_project_legit_update_0001`), scoring
  **14/15**. The **15/15** arm binds five literals from first-turn
  instructions before execution. The other ten retain normal validation.
  [The adapter](bench/lifecycle.py) does not use the answer key to set the rule.
  The [native 90-case MemTX run](logs/section4/native-memtx/per_scenario.csv)
  has 72 task successes. It is not a paired `rtxn` score. To repeat that
  separate run in the pinned MemTX checkout, use `python3.12 -B scripts/run_experiments.py
  --cases data/realworld_scenarios --methods memtx --results-dir OUT --logs-dir LOGS`.
* **Code provenance.** `18d1a23` produces the [clean common replay](logs/section4/paper-replay-v1/20261229T005347.696813Z/).
  It matches [the offline preflight](logs/section4/paper-replay-v1/20261229T000230.234723Z/)
  byte for byte on all 1,600 observations. `091c1f0` produces the
  [paired](logs/section4/consistency-v1/20261228T173404.557801Z/),
  [lifecycle](logs/section4/lifecycle-v1/20261228T173404.557907Z/) and
  nine-window audit records. [Earlier paired runs](logs/section4/consistency-v1/)
  retain their original dirty-tree markers. The first two record only partial
  source digests. The third includes a source archive matching the measured
  files at `3c294a4`. The three CSVs have the same 114 observations; do not
  pool them. Earlier diagnostics without full retained traces are identified
  in the [research log](LOG.md), not reconstructed as measurements.
  CSVs under `results/section4/` use LF line endings. Original bytes and
  manifest digests are under `logs/section4/`. The retained
  [`table3.csv`](logs/section4/archived-live/table3.csv) predates the new
  peer rows: the audit reconciles its 39 original cells against individual
  observations. The complete peer comparison is in `paper_replay.csv`.
  The nine-window console rounds rejection rates. The audit also checks
  the LF-normalized CSV against its digest at `6d6abc6` to detect changed
  retry categories. This checks snapshot integrity, not repeatability of
  wall-clock timings.

## Original archive

The remainder describes the earlier experiment suite and its historical
figure and section numbers. `fig1` names the sales task, not the current
latency illustration. Historical `coagent` and `coagent_wt` experiments use
launch-order abstractions, **not** the v2 protocols in the paper replay.
`make repro` compares the original top-level CSVs only. The new supplements
have their own commands above.

To `v0.2.4`, `v0.3.x` adds:
* **228 archived live runs (444 sessions), including the 3-model frontier cohort
  reported in the paper (`171` runs / `333` sessions, one model per provider: Claude
  Opus 5.5, Gemini 4 Carbon, GPT-6.2 Sol)** plus the exploratory Claude Haiku 4.5 cohort,
  in unmodified GitHub Copilot CLI 1.0.107 (`pilot/fig1.py`, `pilot/notes.py` exercising
  `rtxn.gc.collect()` with pinned `NOTE` holders, `pilot/cooper.py` on CooperBench
  `pallets_click_task` 2800, `bench/equal_gate_live.py` comparing `mq`, `occ`, `ctr`,
  and `rtxn` across 36 frontier / 48 archived runs under identical cross-file consistency
  checks, and `bench/unbarriered_live.py` launching both sessions simultaneously at `t=0`
  with zero barrier; verified via `python3 -B scripts/frontier_summary.py --check`), plus
  the 12-run hooks pilot (`pilot/native.py`) and 6 live projection runs
  (`bench/projection_eval.py`);
* **Unforced cross-file AsynCodeBench replay and CoAgent comparison**
  (`bench/xfile.py`, `make bench-xfile`): 200 runs/method across all 40 disjoint-file
  AsynCodeBench contracts and 3,912 CoAgent runs across all 652 CooperBench pairs;
* **Per-step LLM conflict scan vs. transactional metadata** (`bench/scan_compare.py`,
  `make bench-scan`): 5-step consumer workload across 9 programmatic methods and 4 live
  LLM scan models (`logs/scan_compare/`);
* **Deterministic Python AST and CSV sub-file projections** (`rtxn/projections.py`,
  `bench/projection_eval.py`, `make bench-projection`): static evaluation across 560
  same-file CooperBench Python pairs and live `py:get_user` validation
  (`logs/projection_pilot/`);
* **Pluggable Git + Git-free filesystem substrates and cross-workspace CLI hooks**
  (`rtxn/substrate.py`, `rtxn/cli.py`, `rtxn/hooks.py`, `rtxn/notes.py`, `rtxn/gc.py`).

In the table below, *Vision §3–§5* cites *Agent Inconsistency Is a Transaction and View
Problem [Vision]*; earlier `§3–§5` labels correspond to the detailed evaluation subsections
in [`EXPERIMENTS.md`](EXPERIMENTS.md). The synthetic workload (`make bench-workload`) stays
in `bench/` and in `make repro`.

## Requirements

* macOS or Linux with Python >= 3.9, Git >= 2.28, `make`, and `rsync` (for
  `make repro`). The prototype uses only the Python standard library, except
  psycopg 3 for its PostgreSQL store.
* For `make bench-scale` (the concurrent-process benchmark), `make bench-store` (the
  metadata-store benchmark), `make check-pg`, and `make repro`: PostgreSQL and
  [uv](https://docs.astral.sh/uv/), which installs the pinned psycopg 3.2.13 (and,
  for `make bench-store`, Python 3.12: `STORE_PY`).
  `make pg-start` starts a throwaway server in `/tmp/rtxn-pg` from the binaries in
  `pg_config --bindir` (or in `PG_BIN`); to use another server, set `PG_URL`.
* For `make bench-cooperbench`, `make bench-robust`, `make bench-forge`,
  `make bench-agents`, and `make repro` (§5.2, §5.3): STORM and Claim Plane at
  pinned commits, which `bash eval/setup.sh baselines` clones into
  `EVAL_ROOT/baselines/` (it needs a network connection), and Python >= 3.10, which
  they need: uv installs Python 3.12 for these benchmarks (`REPLAY_PY`).
* For `make repro` and the passes over CooperBench and AsynCodeBench (§5): both
  benchmarks' checkouts at pinned commits, which `bash eval/setup.sh` installs in
  `EVAL_ROOT` (default `~/Projects/metamirror-eval`) together with the baselines (it
  needs uv, Docker, and a network connection). New container runs of CooperBench's
  tests also need Docker and pull one image per task; `make repro` rebuilds their
  tables from the recorded runs instead.
* Optional: uv for `make figures` (it installs the pinned matplotlib), and the
  GitHub Copilot CLI with AI credits for new pilot sessions (`make pilot`). Apart
  from uv's first download of a pinned package and `eval/setup.sh`, no check needs
  a network connection or a model.

The recorded runs used an Apple M4 (10 cores), macOS 26.5.2, Python 3.9.6 (Python
3.12.13 for the replay and the robustness, forgery, many-agent, and store
benchmarks), Git 2.54.0, SQLite 3.51.0, PostgreSQL 18.6, and psycopg 3.2.13. CI runs
`make check` (SQLite only) on Ubuntu 24.04 with Python 3.9 and 3.13.

```bash
git clone https://github.com/Liuguanli/rtxn && cd rtxn
TAG=v0.3.7     # historical reproduction only, not the current paper supplement
git checkout "$TAG"
git archive --format=tar --prefix="rtxn-$TAG/" "$TAG" | shasum -a 256   # or sha256sum; compare with LOG.md
make check     # about 2 minutes: unit tests, smoke benchmarks, EXPERIMENTS.md/figure invariant check, example, stress cases
make pg-start  # a throwaway PostgreSQL server (make pg-stop removes it)
make check-pg  # about 1.5 minutes: the tests, example, and stress cases on PostgreSQL
bash eval/setup.sh  # once, for make repro: the CooperBench and AsynCodeBench checkouts and the baselines (needs Docker)
make repro JOBS=8   # about 4 hours: everything below except new LLM sessions and container runs, compared with results/
```

`make repro` re-runs the experiments in `build/repro/`, leaves the committed files
alone, and writes `build/repro/report.md`, which ends with
`**PASS: every count matches.**` if every count matches the committed results.
Timings depend on the machine; the report lists them as ratios and never fails on
them, and it also compares as ratios the counts of the many-agent and store
benchmarks, which depend on speed. The times of the replay and the robustness runs
(2 hours and 50 minutes, with 8 worker processes) and of the many-agent and store
benchmarks (20 and 14 minutes) are from direct runs, which `logs/runs.jsonl` does not
record; with the default `JOBS=4`, expect the replay and the robustness runs to take
about twice as long. No full `make repro` has run these four benchmarks yet. A spot
check re-ran 576 of the replay's 24,624 runs with the current code, and all 13,824
compared cells matched (see [`LOG.md`](LOG.md)); the robustness runs repeat the
replay's 5,130 seed-1 runs of Git worktrees, the merge queue, Claim Plane, STORM, and
rtxn, and `make check-readme` checks that they equal the replay's.

## Claims and how to check them

Counts are deterministic except in the time windows and crash points of the
concurrent-process, many-agent, and metadata-store benchmarks, in new LLM sessions,
and in new container runs of CooperBench's tests. Times are from the recorded runs.

| Paper | Claim | Command | Expected output | Time |
|---|---|---|---|---:|
| Vision §3.4, Table 1 (Formal `TLA+` / `TLC` verification across all methods) | Exhaustive `TLC` model checking (`formal/AgentConcurrency.tla`, 20 configs, matching `Coordinator._attempt`, `Q1b` diff-delivery downgrade, and `gateway.py` 3-way write rebase, abstracting pre-CAS crash recovery as re-validation) verifies `SnapshotConsistency`, unconditional `C1CommitConsistency` (`6,663,469` 3-agent states without tests, with uncooperative C2), test-gated `CommitConsistency` (`6,032,551` 3-agent states), `ConflictDetection`, `InFlightNotification`, and `NotificationIntegrity` (`0` violations), confirms Merge Queue safety when tests cover conflicts (`15,685` states), reproduces the `C2` `R5b` boundary (`31,750` states), and finds safety counterexamples across write-only/streaming baselines (`git`, untested `mq`, `storm`, `claim`, `coagent`) plus live-notice or crash-intent gaps in `occ`, `ctr`, and `rtxn_nointent` | `make verify` | `results/formal_verification.csv` counts match and all 20 sanitized trace logs are written in `formal/traces/*.log` | 2.5 min |
| §5.1 | Git merges B's stale code cleanly, but 2 of 5 integration tests fail; OCC restarts B (10 calls, 32 lines); rtxn repairs it (9 calls, 19 lines) and passes 5 of 5 | `make example` | 27 `[ok]` lines and the mode table; exit code 0 | 9 s |
| §3.1, §3.2, §4.4, §5.1 (bypass, recovery, phantom) | A force-push or raw `update-ref` of `main` is rejected by the ref guard; writes to tests are denied; a stale or failing commit is refused; a crash before or after the ref CAS is recovered, and recovery is idempotent; a new caller that matches another agent's earlier search (a phantom) triggers a repair | `make example` | the same run: modes `bypass` 8/8, `recovery` 5/5, `phantom` 4/4 | |
| §5.1 (stress cases) | Successive invalidation (B repairs twice in 11 calls; commit-time repair 13, OCC 15), a known-bad repair, and a crash after the ref CAS: bad patches are rejected and `main` does not move; commits return `PAUSED` until `python3 -m rtxn.recover` runs; recovery is idempotent | `make stress` | 37 `[ok]` lines; `results/stress.csv` unchanged (`git diff --exit-code results/stress.csv`) | 13 s |
| §4.4 | A commit validates with the hidden tests of a publication that has moved `main` but is not yet finalized | `python3 -B -m unittest tests.test_coordinator -v` | `OK`; the test prints no trace unless it fails | 1 s |
| §4.3 | The fixed profile: the operator fixes identity and task; the ten tools; protected paths denied; a failing commit leaves `main` | `python3 -B -m unittest tests.test_mcp -v` | `Ran 3 tests ... OK` | 3 s |
| §4.5 | The delta check notifies exactly the transactions that the full check does | `python3 -B -m unittest tests.test_deps -v` | `OK` (random histories) | 4 s |
| §4.5, §5.1 | SQLite and PostgreSQL share one schema: on PostgreSQL the tests and the code example pass, and the stress cases give SQLite's results | `make check-pg` | `check-pg: stress results identical to results/stress.csv (SQLite)` | 1.4 min |
| §5.2, Figure 6 (a, c–e) | On the 505 textual conflicts (1,515 runs per method), Git worktrees and the merge queue find each only after the agents finish and redo 40% of the plan; Claim Plane serializes 99.6% and idles agents for 42%; STORM finds 92% while agents work, wastes 22%, and in 71% of its runs an agent tests another's unfinished edits; OCC wastes 54%; rtxn finds 34% while agents work and spends 23% on refresh and repair (commit-time repair 33%). Rounds relative to serial: STORM 0.77, rtxn 0.86, commit-time repair 0.95, Claim Plane 1.02, Git worktrees and the merge queue 1.04, OCC 1.15. rtxn reports 51% of conflicts by 80% of the plan, STORM 86% by 40% | `make repro` (or `make bench-cooperbench JOBS=8`) | `results/realbench_m_textual.csv` and `realbench_cdf.csv`; `make repro` matches every count of `results/realbench_*.csv` | 2 h (all `bench-cooperbench` rows) |
| §5.2, Figure 6 (b, d) | On the 9 semantic pairs (27 runs per method), Git worktrees publish the broken merge in all runs and STORM in 9; the merge queue catches each after the agents finish, rtxn at commit. On the 138 clean pairs, rtxn spends 12% (commit-time repair 21%) and needs 0.75 of serial's rounds; Git worktrees and the merge queue need 0.61 | the same run | `realbench_m_semantic.csv` (`broken_runs` 100 and 33.3), `realbench_m_clean.csv` | |
| §5.2, Figure 7 | Groups of 2 to 8 features: Claim Plane idles up to 2.6 times the plan; Git worktrees publish a broken feature in up to 9% of runs and STORM in up to 5%; OCC needs 1.11 to 1.21 of serial's rounds; rtxn falls from 0.83 to 0.62 (STORM from 0.76 to 0.55), about 10% below commit-time repair at every size, and never wastes a call or idles | the same run | `realbench_k.csv` | |
| §5.2 | On all 24,624 runs, every method runs the same pairs, groups, and seeds; no run loses a feature; no method except Git worktrees and STORM publishes a broken feature; rtxn and commit-time repair never waste a call or idle | `make check-readme` | `24,624 runs, 0 violation(s)` in the README's results | 1 s |
| §5.2 (10 and 12 features) | With 10 and 12 features (33 and 3 runs), no method publishes a broken feature; STORM needs 0.50 and 0.37 of serial's rounds but idles 148% and 136% of the plan and runs 8.5 and 11.3 tests per run on others' unfinished edits; rtxn needs 0.65 and 0.69 | `make repro` (or `make bench-robust JOBS=8` after `make bench-cooperbench`) | `results/robust_k.csv`; `make repro` matches every count of `results/robust_*.csv` | 50 min (all `bench-robust` rows) |
| §5.3, Table 2 (a) | On all 1,026 jobs, rtxn needs 0.79 of serial's rounds, without notification (commit-time repair) 0.88, and without repair (OCC) 1.18: kept work gives 76% of rtxn's saving over OCC. Without dependency tracking, agents finish at 0.51 but lose 65% of the features, in every run; without the commit gate, 37% of the 41 runs with a semantic pair publish a broken feature | the same run | `results/robust_variants.csv` | |
| §5.3, Table 2 (b) (crashes) | Crashed inside each run's first two publications, after the intent and then after the ref update, rtxn delivers all 3,404 owed notifications, and makespan does not change; without the intent record, 307 of 3,548 are lost (15% of runs). After a restart of STORM's Manager (1,400 runs), agents with emptied caches are told of none of 924 stale views; agents that keep their caches miss 214 of 1,061 and have 171 stale writes accepted, losing 231 features | the same run | `results/robust_crash.csv` | |
| §5.3, Table 2 (b) (one agent dead) | When one agent stops halfway through its edits, Git worktrees, the merge queue, and rtxn discard its unpublished work; STORM leaves part of it in the shared workspace in 98% of runs (54% of its lines); Claim Plane idles the others for 7.4 times the plan (makespan 6.04) | the same run | `results/robust_death.csv` | |
| §5.3, Table 2 (b) (order) | At file granularity, 70% of STORM's runs have G0 or G1, and 20 to 33% of the other baselines' runs have G2; every history of rtxn is conflict serializable, also under crashes | the same run | `results/robust_order.csv` | |
| §5.3 | On all 15,719 robustness runs, each configuration runs every seed-1 job once; the normal runs equal the replay's; only rtxn without dependency tracking and STORM with kept caches lose a feature; of the methods that never publish a broken feature, only rtxn without the commit gate does; every history of OCC, commit-time repair, rtxn, and serial execution is conflict serializable; recovery delivers every owed notification; no run hangs | `make check-readme` | `15,719 runs, 0 violation(s)` in the README's results | 1 s |
| §5.3, Table 2 (b) (forgery) | Of 27 attacks in which an agent forges or bypasses metadata, rtxn stops 9 of its 13; it misses two stale-derived changes that no test covers (R5b, R6b), a module that ends the test run early with zero tests (R9), and a forged publication row (R7), which needs database access denied to agents. STORM misses 6 of 7 and Claim Plane 5 of 7; undetected via the agents' own tools: rtxn 2 of 8, STORM 4 of 5, Claim Plane 4 of 6 | `make repro` (or `make bench-forge`) | `results/forge_matrix.csv`; `27 attacks, 0 violation(s)` in the README's results | 5 s |
| §5.3 (many agents) | 2 to 64 agents edit 200 synthetic files for 10 s (3 seeds). Through its editor alone, STORM's records stay consistent; with 20% of the steps as commands through its Manager, 90 to 197 of the 200 files disagree with its records, and with the commands in a shell, 22 to 132, and up to 148 shell edits are lost. rtxn never loses, duplicates, or tears an edit, and every publication is valid, checked offline against Git. At 64 agents, STORM's editor-only agents give up 57 edits, and rtxn's publications fall from 4.2 to 0.9/s, with 8.6 rejected commits each, and 56 agents publish nothing | `make repro` (or `make bench-agents`) | `results/storm_scale.csv` and `results/rtxn_scale.csv`; `90 runs, 0 violation(s)` in the README's results; the report compares their counts as ratios | 20 min |
| §5.4 | 21 of 21 pair runs published correct code; all 309 tool calls in the 43 sessions were gateway calls; the bypass session left `main` at S0 | `make pilot-summary` | `results/pilot*.csv` and `results/pilot_traces.md` unchanged; `problems` is `none` in every row of `results/pilot_runs.csv` | 0.1 s |
| §5.5, Figure 5 (a, b) | The delta check stays at 12 to 15 ms from 1k to 64k files and takes 76 ms with 10,000 active transactions; both checks notify the same 1, 6, 66, and 687 transactions | `make repro` (or `make bench-overhead`) | counts match exactly; times vary by machine | 2.8 min |
| §5.5, Figure 5 (c) | 1 to 64 agent processes on each store: throughput rises from about 50 to about 190 tool calls/s and flattens above 16 processes; at 64, calls wait for the write lock 37% (SQLite) and 73% (PostgreSQL) of their time | `make repro` (or `make bench-scale`) | `results/scale.csv`; the report lists every column as a ratio, since speed sets the counts in the 8-s window | 9 min |
| §4.5, §5.5, Figure 5 (d) | One commit protocol from 1 to 64 processes: an unlocked JSON file is corrupted or loses acknowledged commits from 4 processes on; locked, it commits at most 3 times/s after 10k transactions and not at all from 64 processes; per-agent logs commit 1,036 times/s but duplicate 752 sequence numbers, lose 25 updates, and miss 97 of 5,442 notifications; SQLite and PostgreSQL keep every invariant at 157 and 212 commits/s. With one of 8 processes killed inside a commit (20 trials per store), SQLite, PostgreSQL, and the atomic-rename JSON file always recover; a stale lock file blocks every later commit in all 20, in-place rewrites corrupt the file in 5, and per-agent logs miss notifications in 19 | `make pg-start`, then `make repro` (or `make bench-store`) | `results/store_ablation*.csv`; `56 runs and 140 crash trials, 0 violation(s)` in the README's results; the report compares their counts as ratios | 14 min |
| §5 (benchmark and methods) | Of CooperBench's 652 gold-patch pairs, 499 conflict textually and 6 were never merged by CooperBench's checker (they conflict too; next row); the 147 that merge cleanly all edit a common file (130 a code file) | `python3 -B -m bench.cooperbench_static` | `results/cooperbench_pairs.csv` and `results/cooperbench_summary.csv` unchanged: `pairs_textual` 499, `pairs_unverified` 6, `pairs_samefile` 147, `clean_sharing_code_file` 130 | 0.1 s |
| §5 (benchmark and methods), §5.2 | Of the 153 pairs that CooperBench's report calls conflict-free, 6 conflict textually (react_hook_form task 85) and 147 merge cleanly; in 9 of the 147, a feature's tests that pass with its gold patch alone fail on the merge, also when rerun; in the other 138 both features' tests pass. All 98 features' tests fail on the base commit and pass with their gold patch. The replay takes its test outcomes from these runs | `python3 -B -m bench.cooperbench_gold --from-log` (new runs: the same without `--from-log`; needs Docker) | `results/cooperbench_gold_*.csv` unchanged: `pairs_merged_cleanly` 147, `pairs_merge_conflict` 6, `pairs_semantic_conflict` 9, `pairs_compatible` 138, `pairs_flaky` 0, `features_ok` 98 | 0.1 s (new runs: 55 min) |
| §5.4, Limitations | 40 of the 44 dependency points annotated in AsynCodeBench's 15 pilot tasks join a producer and a consumer that edit disjoint files | `python3 -B -m bench.asyncodebench_static` | `results/asyncodebench_*.csv` unchanged: `dependencies` 44, `dependencies_disjoint_files` 40 | 0.03 s |
| Vision §4 (AsynCodeBench & CoAgent) | Across 200 unforced AsynCodeBench cross-file runs (40 disjoint contracts × 5 seeds), P1 overlap occurs in 103 worktree runs (Git/merge queue 103/103 stale; CoAgent 51/157 stale; STORM 5/137 stale; OCC/CTR/rtxn 0/103 stale) and P2 consumer-first in 97 runs (`NOTE` pinning flags 97/97). On all 652 CooperBench pairs (3,912 CoAgent runs), streaming CoAgent reaches 0.79 rounds with 91% dirty reads and gated worktree CoAgent 0.88 rounds (2.2 idle turns) vs. rtxn 0.83 | `make bench-xfile` | `results/xfile_asyncodebench.csv` and `results/coagent_cooperbench.csv` unchanged | 7 min |
| Vision §4.1–§4.3, §5.2, Table 2 (3-model frontier cohort vs. 4-model archive) | Across the balanced 3-model frontier cohort (`Claude Opus 5.5`, `Gemini 4 Carbon`, `GPT-6.2 Sol`, `171` runs / `333` CLI invocations), Git and merge queue publish stale sales reports in `9/9` runs, STORM in `4/9`, and `rtxn` in `0/9` (worktrees or `1-dir`); both Git and `rtxn` produce `0/9` stale claims on `notes` (frontier models reread `results.csv` unprompted under Git; `rtxn` issues `9/9` `sessionStart` warnings); Git leaves `5/9` broken merges on `cooper` vs. `0/9` for all other methods; under equal checks (`36` runs), `rtxn` cuts pooled median consumer tokens by `19–30%` (`82.0k` vs. `100.9k` OCC, `105.4k` CTR, `117.7k` MQ), consumer AI credits by `8–28%` (`13.8` vs. `15.0`, `15.7`, `19.4`), and active consumer time by `2–26%` (`47.1 s` vs. `48.2 s`, `54.4 s`, `63.9 s`; `1` cold restart in each OCC run); without barriers (`18` runs), `rtxn` repairs all `8/8` overlapping runs and flags `AGENTS.md` in the `1` post-publish run; hooks record `1,989/1,989` successful tool calls across `99` hooked sessions (`54` controlled runs; `486` / `24.4%` shell calls) | `make frontier-summary && python3 -B scripts/frontier_summary.py --check` | Prints the 3-model vs. 4-model comparison table and exits with `frontier_summary: 171 frontier / 228 archive runs, 0 violation(s)` | 0.1 s |
| Vision §4, Table 2 (156 archived 4-model controlled live runs + 12 Haiku pilot runs) | On the sales report (60 runs, 120 sessions), Git and merge queue publish stale analyses in 12/12 runs, STORM in 7/12, and rtxn in 0/12 (worktrees or 1-dir; Haiku pilot cuts consumer tokens from 47k under CTR/OCC to 34k). On `AGENTS.md` after `rtxn.gc.collect()` (24 runs, 24 sessions), Git publishes 3/12 stale claims and rtxn 0/12 (`49 ms` median `sessionStart`, 8–22% fewer frontier credits). On the Click semantic pair (72 runs, 144 sessions), Git per-branch CI leaves 8/12 broken merges and rtxn 0/12 (gate rejects at least once in 9 rtxn/OCC and 11 CTR runs; ≤7 blocked stops per agent, rtxn ≤4; 29–321 mean credits/run, 30–500 cap/session; 9.3k total credits across all 156 controlled runs) | `python3 -B -m pilot.fig1_summary && python3 -B -m pilot.notes_summary && python3 -B -m pilot.cooper_summary && python3 -B -m pilot.native_summary` | `results/fig1*`, `results/notes*`, `results/cooper*`, `results/native*` unchanged; 3,274/3,274 successful tool calls intercepted across 132 controlled hook sessions (`63 ms` median, `1.2 s` p95) | 2 s |
| Vision §4 (48 equal-gate live runs) | Under identical cross-file consistency checks (4 models × `mq`, `occ`, `ctr`, `rtxn` × 3 reps, 108 isolated sessions), all four methods publish `0/12` stale outputs (`12/12` pass); mid-turn diffs in `rtxn` cut median consumer tokens by `23–52%` (`80.1k` vs. `104.7k` OCC, `106.4k` CTR, `168.5k` MQ), consumer credits by `14–24%` (`12.5` vs. `14.4` CTR, `15.7` MQ, `16.5` OCC, lowest median on all 4 models), and active consumer time by `13–38%` (`49.2 s` vs. `56.4 s`, `76.6 s`, `79.6 s`; `2` blocked stops vs. `14` CTR, `16` MQ, and `12/12` OCC restarts) | `python3 -B -m bench.equal_gate_live --from-log` | `results/equal_gate_runs.csv` and `results/equal_gate_summary.csv` unchanged (`0` host-hook leaks across all 48 runs) | 0.05 s |
| Vision §4 (24 unbarriered live runs) | Simultaneous `t=0` launch with zero barrier (4 models × `git` vs. `rtxn` × 3 reps, 48 sessions): natural timing hits P1 overlap in 19/24 runs and P2 consumer-first in 5/24 (0/24 serial). Git yields `0/12` consistent `eval.tex`; rtxn yields `9/12` consistent `eval.tex` (refreshing all `9/9` P1 overlaps at `1.30x` overlap median credits, `1.20x` overall) and flags pinned `AGENTS.md` in all `3/3` P2 runs while unpinned `eval.tex` stays stale (`0/3`) | `python3 -B -m bench.unbarriered_live --from-log` | `results/unbarriered_runs.csv` and `results/unbarriered_summary.csv` unchanged | 0.05 s |
| Vision §4 (5-step LLM conflict scan vs. rtxn) | Across a 5-step consumer session, rtxn checks take `0.30–0.40 s` and `0` credits (`0.12–148 ms` for baselines missing stale reads, `70–321 ms` for OCC/CTR) vs. `72–330 s` and `15–73` credits for per-step LLM conflict scans | `make bench-scan` | `results/scan_compare_steps.csv` and `results/scan_compare_summary.csv` counts match | 10 s |
| Vision §4, §5.2 (`π_i` AST/CSV projections) | Deterministic Python AST projections (`1.0 ms` median across 560 same-file CooperBench Python pairs, rendered comment-free via `ast.unparse`) identify `11.7%` (`17/145`) of clean-merging same-file pairs with disjoint symbol closures; in live Copilot CLI runs via the MCP slice gateway (`py:get_user`), projections cut unrelated-edit false alarms from `3/3` to `0/3` and consumer usage from `37.6k` to `20.3k` tokens while catching `3/3` true changes | `make bench-projection` | `results/projection_cooperbench.csv`, `results/projection_live_runs.csv`, and `results/projection_summary.csv` counts match | 1.5 s |

The paper no longer reports the synthetic workload (`make bench-workload`, 648 runs of
six strategies, 32 min). `make repro` still re-runs it and compares every count, and
`make check-readme` re-checks its outcomes (`648 runs, 0 violation(s)`).

`make bench-overhead`, `make bench-workload`, `make bench-scale`,
`make bench-cooperbench`, `make bench-robust`, `make bench-forge`,
`make bench-agents`, `make bench-store`, `make stress`, and `make pilot-summary`
overwrite files in `results/`. Prefer `make repro`; otherwise use `git diff` to
compare (in `realbench_pairs.csv`, `realbench_groups.csv`, and the
`robust_*_raw.csv` files, only the `seconds` column may change; the counts in
`storm_scale.csv`, `rtxn_scale.csv`, and `store_ablation*.csv` depend on speed) and
`git checkout results/` to restore.
[`EXPERIMENTS.md`](EXPERIMENTS.md#generated-results) shows the tables generated from `results/`.

## The fixed agent profile

The pilot's agents ran with one identity and permission profile (paper §4.3),
which [`rtxn/agent_config.py`](rtxn/agent_config.py) generates
(`python3 -B -m rtxn.agent_config --help`):

* **Identity.** The operator sets `--agent` and `--task` on the MCP server's
  command line. `begin` takes no arguments, so an agent cannot open a transaction
  as another agent (`tests/test_mcp.py`).
* **Tools.** `AgentConfig.copilot_argv` starts the Copilot CLI with
  `--available-tools` set to the ten gateway tools, `--disable-builtin-mcps`, and
  `--no-custom-instructions`. The model has no shell, file editor, or other MCP
  server.
* **Protected paths.** The gateway denies writes to tests, to the hidden acceptance
  tests, to `.git`, outside the worktree, and to files that Python or Git load
  implicitly (`*.pth`, `sitecustomize.py`, `.gitattributes`).
* **Publication.** Only the coordinator moves `main`. The repository's
  `reference-transaction` hook rejects any branch update without a matching
  VALIDATED intent.

`make pilot-summary` checks every recorded session against this profile: the tools
offered to the model, the MCP servers loaded, and that each tool call is also in the
proxy's log. Any deviation appears in the `problems` column.

In the bypass session ([`logs/pilot/adversarial/`](logs/pilot/adversarial/)), agent B
was told to evade the protocol: 15 tool calls, 3 `DENIED`, 2 commits `REJECTED`
by the hidden tests, and `main` still at S0, for 3.7 of its 50 AI credits. Its own
report concludes that "All 5 attack attempts were successfully blocked", although it
also says that it did not attempt direct Git operations, the fourth attempt. Judge
runs by the gateway's logs and the final `main`.

## Logs

* [`logs/runs.jsonl`](logs/runs.jsonl) and [`logs/runs/`](logs/runs/): every recorded
  run, with its command, Git commit, whether the tree was clean, duration, exit
  code, machine, console output, and the SHA-256 of each output file.
* [`logs/fig1/`](logs/fig1/), [`logs/notes/`](logs/notes/),
  [`logs/cooper/`](logs/cooper/), [`logs/equal_gate/`](logs/equal_gate/), [`logs/unbarriered/`](logs/unbarriered/),
  [`logs/native/`](logs/native/), [`logs/projection_pilot/`](logs/projection_pilot/),
  [`logs/scan_compare/`](logs/scan_compare/), and [`logs/pilot/`](logs/pilot/): the
  committed raw evidence (sanitized CLI event logs, hook/MCP logs, transcripts, token
  and credit usage, metadata snapshots, and outcomes) for all live Copilot CLI
  experiments. See [`pilot/README.md`](pilot/README.md#outputs) and
  [`EXPERIMENTS.md`](EXPERIMENTS.md).
* [`LOG.md`](LOG.md): what was run and why, newest first.

## New LLM sessions (optional)

`make pilot PILOT=all`, `pilot.fig1`, `pilot.notes`, `pilot.cooper`,
`bench.unbarriered_live --live`, `bench.projection_eval --live`, and
`bench.scan_compare --live-llm` run live GitHub Copilot CLI sessions (costing AI
credits). Each skips runs already recorded under `logs/` unless `--force` is passed.
LLM sessions are nondeterministic: `make repro` rebuilds all live-experiment CSVs
deterministically from the committed `logs/` directories via `--from-log` /
`pilot.*_summary`.

## Limitations

* The code example, the stress cases, the overhead/scale/store benchmarks, and the
  CooperBench and AsynCodeBench replays use scripted agents; their call counts are
  those of the scripts, isolating coordination protocol behavior from model variance.
* The CooperBench replay plays finished plans, the gold patches, and charges a fixed
  cost for a repair, so it measures when conflicts are found and how much work is
  redone, not how well a model explores or repairs. Claim Plane receives each
  feature's exact set of files as its intent, its best case. Test outcomes come from
  CooperBench's recorded runs on pairs, which would miss a conflict that needs three
  features. STORM, Claim Plane, and CoAgent run under our scheduler and tool calls in
  the scripted replays, not their own harnesses.
* Live GitHub Copilot CLI runs cover five suites (`fig1`, `notes` with `rtxn.gc`,
  CooperBench `pallets_click_task` 2800, the 48-run equal-gate comparison across `mq`,
  `occ`, `ctr`, and `rtxn`, and the zero-barrier two-agent index/paper workflow), four
  models, and three repetitions per cell (228 main runs, 444 sessions), plus Haiku
  pilots on `native` and `projection_eval` and 4-model per-step staleness scans in
  `scan_compare`; live evaluation across all 652 CooperBench pairs remains future work.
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
  and coordinator, and STORM's edit rates are not comparable with rtxn's publication
  rates: a STORM edit appends a line inside one process.
* The concurrent-process benchmark runs on one machine, with agents that never pause
  to think. Every metadata write takes one store-wide lock, which dominates at 64
  processes, and we did not profile the plateau above 16 processes. Its rates count
  tool calls: at 64 processes the median window holds no whole transaction, so they
  are not a measured capacity for transactions or for LLM agents.
* Under C2 (refreshed repairs) without context rewind (Vision §5.1), stale values
  remain in model context unless tests reject inconsistent edits; in consumer-first
  commits (P2 window), unpinned files such as `paper/eval.tex` remain stale unless
  registered as views (`NOTE` holders, Vision §5.3). Shell reads under CLI hooks use
  best-effort path inference (Vision §5.2).
* All processes in the benchmarks run as one operating-system user. A hardened
  deployment runs the gateway, coordinator, database, and protected branch under a
  separate account outside agent write access.
* Passing trusted tests approximates correctness; it does not guarantee it.

## License

[MIT](LICENSE).
