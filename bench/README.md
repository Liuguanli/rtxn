# Benchmarks

For the Vision paper, start with the [two-model rerun](#two-model-rerun)
and [common replay](#common-paper-replay).
The [paired checks](#paired-consistency-benchmark) and
[lifecycle supplement](#lifecycle-supplement) test narrower properties. The table below retains
the section numbers of the original experiment archive. Run from the
repository root. The archived commands regenerate CSV files in
[`results/`](../results/), which the plots read through copies;
`results/machine.csv` records the machine. The `make` targets in the top-level
README run the same commands and record each run in `logs/`.

| Command | `make` target | Paper | Writes to `results/` |
|---|---|---|---|
| `python3 -B -m example all` | `make example` | Section 5.1 | nothing; checks 27 expected outcomes |
| `python3 -B -m example.stress all --out results/stress.csv` | `make stress` | Section 5.1 (stress cases) | `stress.csv`; checks 37 expected outcomes |
| `python3 -B -m bench.overhead` | `make bench-overhead` | Section 5.5, Figure 5 (a, b) | `overhead_repo_size.csv`, `overhead_fanout.csv`, their `_raw` files, `machine.csv` |
| `python3 -B -m bench.scale --pg URL` (needs psycopg) | `make bench-scale` | Section 5.5, Figure 5 (c) | `scale.csv`, `scale_raw.csv` |
| `python -B -m bench.store_ablation --pg URL` (Python >= 3.10, psycopg) | `make bench-store` | Section 5.5, Figure 5 (d) (metadata store) | `store_ablation.csv`, `store_ablation_crash.csv`, `store_ablation_crash_trials.csv` |
| `python3 -B -m bench.workload --seeds 3 --jobs 4` | `make bench-workload` | not in the paper (synthetic workload) | `workload_{conflict,agents,false,timing,deps,grid,breakdown}.csv`, `workload_raw.csv` |
| `python3 -B -m bench.cooperbench_base` (needs the dataset and a network connection) | — | Section 5.2 (the replay's input) | nothing; caches files in `logs/realbench_base/` (committed) |
| `python -B -m bench.realbench --workers 8` (Python >= 3.10; `bash eval/setup.sh baselines`) | `make bench-cooperbench` | Section 5.2, Figures 6 and 7 (CooperBench replay) | `realbench_pairs.csv`, `realbench_groups.csv` |
| `python3 -B -m bench.realbench_summary` | `make bench-cooperbench` | Section 5.2, Figures 6 and 7 | `realbench_{methods,m_all,m_textual,m_semantic,m_clean,k,cdf,repo,bench}.csv` |
| `python -B -m bench.robust --workers 8` (Python >= 3.10; baselines) | `make bench-robust` | Section 5.3, Table 2 (ablation, crashes, a dead agent, order); Section 5.2 (k = 10, 12) | `robust_{normal,ablation,crash,death,large}_raw.csv` |
| `python3 -B -m bench.robust_summary` (after the replay) | `make bench-robust` | Section 5.3, Table 2; Section 5.2 (k = 10, 12) | `robust_{variants,crash,death,order,k}.csv`, `realbench_k_all.csv` |
| `python -B -m bench.forge` (Python >= 3.10; baselines) | `make bench-forge` | Section 5.3, Table 2 (forged metadata) | `forge_matrix.csv` |
| `python -B -m bench.storm_scale` and `python -B -m bench.rtxn_scale` (Python >= 3.10; baselines) | `make bench-agents` | Section 5.3 (many agents) | `storm_scale.csv`, `rtxn_scale.csv` |
| `python3 -B -m bench.cooperbench_static` | — | Section 5 (benchmark; static pass over CooperBench) | `cooperbench_pairs.csv`, `cooperbench_summary.csv` |
| `python3 -B -m bench.cooperbench_gold --from-log` (new runs: see below; Docker) | — | Sections 5 and 5.2 (CooperBench's tests on its clean merges; the replay's test outcomes) | `cooperbench_gold_{features,pairs,summary}.csv` |
| `python3 -B -m bench.asyncodebench_static` | — | Section 5.4, Limitations (AsynCodeBench's dependencies) | `asyncodebench_dependencies.csv`, `asyncodebench_summary.csv` |

* Overhead (`overhead.py`): one transaction on synthetic repositories of 1k to 64k
  files (latency of every tool; full vs. delta dependency check), and 10 to 10,000
  active transactions on 4k files with one 10-file publication. Medians of five
  (latency) or three (dependency checks) repetitions; both checks must find the
  same stale dependencies.
* Concurrent agent processes (`scale.py`): 1 to 64 agent processes share one
  gateway, a 1k-file repository, and one metadata store (SQLite, or PostgreSQL with
  `--pg URL`), running transactions back to back while a publisher commits a 10-file
  change every 0.5 s. It counts tool calls per second, latency, and the share of
  call time spent on the store's write lock in an 8-s window; these counts depend on
  the machine's speed.
* Synthetic workload (`workload.py`, not in the paper): N scripted agents under six
  strategies (`serial`, `naive`, `occ`, `notify`, `ctr`, `reactive`; see the
  docstring of `workload.py`), sweeping the share of true and false dependencies,
  the number of agents, update timing, and the number of dependent files, plus a
  grid of dependent files by update timing: 36 configurations x 3 seeds x 6
  strategies = 648 runs. A checker verifies every run (the code on `main` equals the
  serial result, hidden acceptance tests pass, `naive` fails exactly the true
  dependencies, `ctr` and `reactive` never restart) and the command exits with 1 on
  any violation.
* CooperBench replay (`realbench*.py`; Python >= 3.10, which STORM and Claim Plane
  need, and `bash eval/setup.sh baselines`, which clones both at pinned commits
  under `$EVAL_ROOT/baselines/`).
  `cooperbench_base.py` caches, once, for each task, the files that its gold patches
  touch at the task's pinned commit and each feature's version of them
  (`logs/realbench_base/`, committed). `realbench.py` replays every pair of features of a task
  (652) and up to five seeded groups of 3, 4, 6, and 8 features per task (374), with
  three seeds each, under eight methods on each system's own code: `serial`; Git
  worktrees (`naive`); a merge queue that also tests each merge (`mq`); Claim
  Plane's admission engine in front of that queue (`claim`); STORM's `Manager` (its
  `multiagent_sync` package) on one shared workspace (`storm`); and rtxn's coordinator as OCC (`occ`), as
  commit-time repair (`ctr`), and as rtxn (`reactive`). That makes 24,624 runs. Each
  agent replays its feature's gold patch as tool calls (begin, a read per touched
  file, a write per hunk, a test, a commit), and CooperBench's recorded test outcomes
  (`results/cooperbench_gold_pairs.csv`, below) decide which trees break a feature.
  A run journal (`results/.realbench_<pairs|groups>.jsonl`, removed at the end) lets
  an interrupted run resume. `realbench_summary.py` writes the tables and the plot
  data, and `scripts/update_readme.py` re-checks the replay's invariants on every
  run. With 8 workers on an Apple M4 and Python 3.12.13, the pairs took 55 min and
  the groups 58 min.
* Robustness (`robust.py`; Python >= 3.10 and the baselines): seed 1 of the replay's
  1,026 jobs (652 pairs, 374 groups), changing one thing per phase. `normal` reruns
  rtxn, STORM, the merge queue, Claim Plane, and Git worktrees (identical to the
  replay's rows but for `seconds`) and adds an order check; `ablation` removes rtxn's
  dependency tracking (every job) or its commit gate (the 41 jobs with a semantic
  pair); `crash` crashes rtxn inside each run's first two publications (after the
  intent, then after the ref update) and restarts it with recovery, or does the same
  without the intent record, and restarts STORM's Manager after each of the first two
  agents finishes, with the agents' caches cleared or kept; `death` stops one seeded
  agent after half of its edits; `large` replays groups of 10 and 12 features under
  every method with three seeds. The order check builds each run's direct
  serialization graph at file granularity and reports Adya's G0, G1, and G2. That
  makes 15,719 runs, about 50 min with 8 workers. `robust_summary.py` writes Table 2's
  data (its CTR and OCC rows come from the replay's seed-1 runs) and
  `realbench_k_all.csv` (the replay's k = 3 to 8, then k = 10 and 12).
* Forged metadata (`forge.py`; Python >= 3.10 and the baselines; about 5 s): 27
  attacks in which an agent forges or bypasses coordination metadata, 13 on rtxn, 7
  on STORM, and 7 on Claim Plane, each through the interface that system gives its
  agents and against its real code (rtxn's MCP server, gateway, hook, and validator;
  STORM's Manager; Claim Plane's MCP server). Each row of `forge_matrix.csv` records
  the outcome (`blocked`, `caught`, or `undetected`), what the attack requires, and
  the lines of code that decide it; the module's docstring lists the attacks.
* Many agents (`storm_scale.py`, `rtxn_scale.py`; Python >= 3.10 and the baselines;
  about 10 and 8 min): 2 to 64 agents, three seeds, 10 s per run, on 200 small text
  files, 40 of which get 80% of the edits. `storm_scale.py` drives one instance of
  STORM's real Manager through its editor only (W1), with 20% of the steps running
  commands through the Manager (W2), or with those commands run in the shell (W3),
  and compares its records (versions, `last_modified_by`) with the files.
  `rtxn_scale.py` runs W1 on rtxn's real gateway, coordinator, guard hook, and
  validator, one OS process per agent, and audits every publication against Git
  offline. Both count lost, duplicated, and torn edits and give-ups after 10 rejected
  writes or commits. The agents are scripted, so these counts depend on the machine's
  speed.
* Metadata store (`store_ablation.py`; Python >= 3.10, and psycopg for `--pg`; about
  14 min): one commit protocol (record reads; then check, publish, and notify in one
  step) from 1 to 64 agent processes over SQLite, PostgreSQL, a JSON file (unlocked,
  with a lock file, with `flock`, or also with an atomic rename), and per-agent logs,
  with no or 10k prefilled transactions. Each client logs its calls to its own file,
  and the checker compares every store with these logs (lost acknowledged commits,
  duplicate sequence numbers, lost updates, missed notifications, corruption). A crash
  test kills one of 8 processes inside a commit, 20 times per store, and checks
  recovery. Commit rates depend on the machine.
* Static pass over CooperBench (no test or model runs): for each of the 652
  pairs of gold feature patches in CooperBench's dataset (30 tasks, 199
  features), it takes the dataset's own `gold_conflict_report.json` verdict on
  whether the two patches conflict under `git merge`, and adds what rtxn's
  file-level dependency model would see: whether the patches edit a common file
  (if the two transactions overlap, rtxn then notifies the agent that publishes
  second; Git is silent when the hunks do not overlap) and whether code
  one patch adds refers to a symbol the other defines or changes in a file the
  first does not touch (a cross-file dependency as in the paper's Figure 1).
  Result on the pinned dataset (`eval/setup.sh`): 499 pairs conflict textually.
  For 6 more (react_hook_form task 85) the report says that they do not, but its
  checker could not apply one of the two patches, so it merged nothing; these pairs
  are `unverified`, and the container runs below find that they conflict. All 147
  clean merges still edit a common file (130 a code file, 17 only `__init__.py`); the
  symbol search finds no reference across files, but it misses one (dspy task 8587,
  below); a feature edits one file in the median, at most four. Whether a clean merge passes both
  features' tests needs the task's container (next item).
* CooperBench's tests on its clean merges (`cooperbench_gold.py`; Docker, no
  model): for each of the 153 pairs that the report calls conflict-free, it runs
  the benchmark's own evaluator, `cooperbench.eval.sandbox`: each feature's tests
  on the base commit and with its gold patch alone, then both features' tests on
  the `git merge` of the two gold patches. A pair whose merged tree fails a
  feature's tests that pass with its patch alone runs a second time, to rule out
  a flaky test. Run it with the CooperBench checkout's interpreter; it pulls each
  task's image when missing and removes it afterwards, and skips runs already in
  `logs/cooperbench_gold/runs.jsonl`:

  ```bash
  $EVAL_ROOT/CooperBench/.venv/bin/python -B -m bench.cooperbench_gold --jobs 4
  $EVAL_ROOT/CooperBench/.venv/bin/python -B -m bench.cooperbench_gold \
      --tasks react_hook_form_task/85 --no-git-hooks
  ```

  In react_hook_form task 85 the repository's pre-commit hook type-checks the
  tree, which already fails on the base commit, so the evaluator cannot commit a
  gold patch on its branch and reports `missing_input` for every pair;
  `--no-git-hooks` turns the repository's hooks off for that task, without
  changing a file. `--from-log` rebuilds the CSV files from the log without
  Docker; `make repro` does this.

  Result (Docker 29.5.3 on an Apple M4, `--jobs 4`: 260 container runs in about
  55 min, image pulls included): all 98 features have tests that fail on the base
  commit and pass with the feature's gold patch. The 6 pairs of react_hook_form
  task 85 conflict, so 505 of the 652 pairs conflict textually and 147 merge
  cleanly. In 138 of the 147 both features' tests pass. In 9, a feature's tests
  fail on the merge, and again on the rerun (no pair was flaky):

  - dspy 8563 f1+f2, f1+f6, f2+f6: each feature adds its own
    `ToolCalls.validate_input` to `dspy/adapters/types/tool.py`; Python keeps the
    later one, so the other feature's input parsing is lost.
  - dspy 8563 f1+f5: f1 makes `ToolCalls.format()` return a dict; f5's test
    expects a list.
  - dspy 8587 f1+f4: f1 adds a required field, `is_last_chunk`, to `StreamResponse`
    in `dspy/streaming/messages.py`, a file f4 does not edit; f4's new code in
    `streaming_listener.py` constructs a `StreamResponse` without it (`TypeError`).
    The symbol search misses this reference across files for two reasons: it reads
    only definition lines, and f1 adds a field, not a class; and it skips code in a
    file that both patches edit.
  - dspy 8635 f1+f5: f1's new `_cache_salt` calls `self.rng.getrandbits(64)`; f5's
    test passes a mock RNG that lacks it (`AttributeError`).
  - click 2800 f1+f2: f1 resolves the completion context in
    `with cli.make_context(...)`, which closes the context and so calls f2's new
    `on_exit` callback; f2's test expects no call.
  - go-chi 56 f2+f4: f4 writes "Method not allowed" into the 405 response; f2's
    test expects an empty body. The evaluator's log names no failing test (the
    task's script stops under `set -e`); the cause comes from running the merge by
    hand.
  - llama_index 18813 f2+f3: both features fail. In `resolve_image`,
    `resolve_audio`, and `resolve_document`, f2 assigns the result of
    `resolve_binary(...)` and appends a size check and the `return`; Git inserts
    f3's new `*_with_size` methods between the two, so the check and the `return`
    end up, unreachable, in f3's methods, and the three methods return `None`.

  Only the two features' own tests run, not the repository's whole suite, so 9 is
  a lower bound on the clean merges that break a test.
* AsynCodeBench's annotated dependencies (`asyncodebench_static.py`; no
  container or model): of the 44 producer-consumer dependency points in the 15
  task manifests of the pinned pilot release (v0.3), 40 name disjoint producer
  and consumer files, the case of the paper's Figure 1, and 4 share a file.
* `--quick` is a smoke test: `bench.overhead --quick` and `bench.scale --quick`
  write separate `*_quick.csv` files, `bench.workload --quick` runs one small
  configuration and writes nothing, and `bench.realbench --quick` replays three
  pairs under every method and prints the result. `bench.robust --quick` (two
  jobs under every phase but `large`), `bench.storm_scale --quick` and
  `bench.rtxn_scale --quick` (2 and 8 agents, 1-s runs), and
  `bench.store_ablation --quick` (under 60 s) print and write nothing.

Timings depend on the machine; tool-call counts and rounds do not.

## Metadata store supplement

[Video](https://raw.githubusercontent.com/Liuguanli/rtxn/v0.3.8/figures/store-review/comparison.mp4) ·
[Charts (PDF)](../figures/store-review/comparison.pdf) ·
[Medians and ranges](../figures/store-review/summary.csv) ·
[Windows](../logs/store-review-v1/windows.csv) · [Crash trials](../logs/store-review-v1/crashes.csv) ·
[Manifest](../logs/store-review-v1/manifest.json) · [Events and snapshots](../logs/store-review-v1/observations.zip)

[![Median commits per second and min–max ranges for three stores at both history sizes](../figures/store-review/poster.png)](https://raw.githubusercontent.com/Liuguanli/rtxn/v0.3.8/figures/store-review/comparison.mp4)

This is a new experiment, **not a replacement for [Figure 3](../figures/paper/figure-3.pdf)**.
The video also shows one [archived](../results/store_ablation.csv) five-second
window per file or SQL store at 64 processes with 10,000 prior transactions.
Those seven measurements never enter the three-database medians.

**PostgreSQL leads at 4 and 16 processes, SQLite at 1 and 64**, at both
history sizes. The table shows median acknowledged commits/s over three
five-second windows per cell. All 72 windows pass the integrity checks.

| Prior transactions | Processes | PostgreSQL | SQLite | Neo4j |
|---:|---:|---:|---:|---:|
| 0 | 1 | 74.2 | 82.6 | 14.2 |
| 0 | 4 | 262.6 | 203.4 | 16.8 |
| 0 | 16 | 459.8 | 253.8 | 13.6 |
| 0 | 64 | 177.6 | 239.8 | 6.2 |
| 10,000 | 1 | 77.2 | 83.0 | 13.2 |
| 10,000 | 4 | 269.8 | 205.6 | 17.8 |
| 10,000 | 16 | 442.2 | 250.2 | 14.0 |
| 10,000 | 64 | 187.2 | 227.4 | 9.2 |

With 10,000 prior transactions and 16 processes, PostgreSQL reaches **1.77×**
the SQLite rate and **31.59×** the Neo4j rate. At 64 processes PostgreSQL
has a lower median commit-attempt p95 than SQLite (31.07 vs 62.64 ms),
but a higher median abort rate (54.8% vs 35.5%) and fewer commits/s.
This throughput ranking at 64 processes **reverses the single-window paper
result**. The runs do not isolate the cause. All three stores recover cleanly
from 20/20 actual client kills each. Neither test ranks databases for graph
traversals or general workloads.

**Workload.** [One closed-loop protocol](store_ablation.py) runs on one host.
Each process begins a transaction, reads eight distinct paths one call at a
time, then tries to publish two writes and notify active readers. Of 1,000
paths, 20 form a hot set: each draw samples that set with probability 0.2,
otherwise the full set. Clients wait 0–2 ms before each read and commit.
SQLite uses WAL and `BEGIN IMMEDIATE`. PostgreSQL uses a transaction-scoped
advisory lock over a Unix socket. [Neo4j](neo4j_store.py) uses Bolt over
loopback and a write lock on the run head. The graph stores `OBSERVED`,
`PUBLISHED`, `WROTE` and `NOTIFIED` relationships, not serialized documents.
It implements this benchmark, **not** the production `RTXN_STORE` interface.

**Measurement.** A [two-second warmup](../logs/store-review-v1/warmup.csv) per
database is excluded. Each 1/4/16/64-process and 0/10,000-history pair runs
three times with seeds 0, 1 and 2. The database order rotates; each takes
each position once. Agents get matched random streams, not fixed interleavings
or identical operation counts. Throughput counts ACKs per second, while p95
includes both committed and rejected attempts. Only calls starting and ending
inside the five-second window count for timing. The verifier uses all events,
including late ACKs. Ranges are minima and maxima, not confidence intervals.

**Recovery.** In 20 separate two-second trials per store, eight clients start
from empty history. Each of four pre-COMMIT points gets five scheduled kills.
`hit` requires the scheduled victim, point, time threshold and exit status.
`clean_hit` also requires its transaction to remain active without a publication,
no other lost workers, no errors or integrity failures, and a fresh client ACK
within five seconds of starting the probe transaction. `outcome=recovered`
alone only reports the probe, even if the victim never reaches its injection
point. This tests client death, not server failure or power loss.

**Recheck offline** from a full Git clone (Python 3.12, no drivers or servers).
The audit checks the recorded source revision and file hashes, then regenerates
all three CSVs in memory from the zipped JSON events, process exits, final
database snapshots and probe timestamps. Error events omit driver messages.

```bash
python3.12 -B -m bench.store_review --audit logs/store-review-v1
uv run --script scripts/render_store_review.py  # optional: rebuild the charts and video
```

**Repeat on a clean checkout** with dedicated disposable servers. Use
PostgreSQL 18.6 with at least 64 free connections and Neo4j Community 5.26.35
(`neo4j` database, JDK 17). Configure `db.lock.acquisition.timeout=5s`,
`server.memory.heap.initial_size=512m`, `server.memory.heap.max_size=1g`
and `server.memory.pagecache.size=256m`. Use local authenticated Bolt,
with `RTXN_NEO4J_URI`, `RTXN_NEO4J_PASSWORD` and optionally `RTXN_NEO4J_USER`
set privately. Set `PG_URL` to the PostgreSQL URL. The Neo4j user needs schema
and settings access. Runs remove only their own data, leaving the shared
`Rx*` constraints and index in the scratch graph.

```bash
uv run --no-project --python 3.12 --with 'psycopg[binary]==3.2.13' --with neo4j==6.4.1 \
  python -B -m bench.store_review --out build/store-review
python3.12 -B -m bench.store_review --audit build/store-review
```

Choose a new output directory for every run. The benchmark never overwrites the
original seven-store CSVs. To smoke-test only the graph adapter, use the same
environment with `python -B -m bench.store_ablation --quick --backends neo4j`.

## Two-model rerun

The [paired evidence](../logs/paired/) is separate from the original
three-model results. `python3.12 -B -m bench.paired_summary --new-models`
checks Claude Opus 5.6 and GPT-6.3 Astra. Omitting `--new-models` checks
the archived Opus 5.5 and Sol cohort instead. Both commands check the
population, terminal decisions, retry receipts, usage, publication order,
TLC status and source fingerprints. It checks that final reports cover all
required tasks and that elapsed time covers the recorded hooks and holds.
Those timestamps give a lower bound, not a reconstruction of CLI startup
and shutdown time. It regenerates the result tables in
memory, including means and 95% intervals from all 24,624 **model-free**
CooperBench records. No credentials, database, benchmark download or
inference are needed for that command.

**Table 3a.** Two models × three repetitions × 32 configurations. The 13
additional configurations are Sales/OCC and CTR, shared Sales/Git, Note/MQ,
OCC, CTR and STORM, cross-file Paper/Git and STORM, and unbarriered Paper/MQ,
OCC, CTR and STORM. A plain shared Git checkout has no merge step. The queue,
OCC and CTR use private candidates; the STORM manager operates on a shared
directory. These four incompatible Sales cells are not failures.

The [runner](paired_live.py) uses the original prompts, event barriers and
acceptance checks. Each private checkout has a local Git index. A failed hook
or disconnected STORM service is an infrastructure error, not a trial verdict.
An editor can choose shell tools even with STORM connected. `editor_ops`
records actual use. A successful post-completion signal requires publication
by B first and a note notification on the later source update. Output and
alert counts are separate. The Click validator applies the original two
patches, with 68 and 76 tests, to isolated copies of the candidate.

**Paper and Click costs (not the five-repository comparison).** Select
`suite=checks` or `suite=click` and `method` in `mq`, `occ`, `ctr`, `rtxn`
from [these trials](../logs/paired/live-new/trials.jsonl). Group by method
and model for the [medians](../logs/paired/live-new/cells.csv).
The four private gates share cross-file assertions on Paper, not identical
test counts. Git tests isolated branches and STORM tests a shared checkout.
`writer_tokens` sums input and output
tokens of B and any B2 restart (C on Note). `session_wall_s` measures the
agent sessions including holds, stop hooks and retries, not the independent
final scorer. Plain Git integrates **after** those sessions, so its times
are not compared to the gates. [Savings](../logs/paired/live-new/savings.csv)
in the text are `100 × (1 − median(rtxn) /
median(baseline))`; negative values mean higher cost. The pooled median uses
six observations, not two model medians.

**Provenance.** Copilot CLI 1.0.124 runs 366 agent sessions for 192 trials,
including 18 B2 restarts, plus 30 read-only calls for six five-step scans.
The [revision index](../logs/paired/live-new/revisions.csv) maps each trial to
its driver. The 24 existing Opus 5.6 and Astra pilot runs on checked Paper
use `115aaff`. The remaining 168 runs and 30 scan calls use `6f319fd`.
Each driver uses the new model ID with the corresponding CLI tool profile
(Opus 5.5 for Opus 5.6, Sol for Astra), not a substitute model. A direct
rerun of every cell on the current branch is a new cohort.
The retained records include model usage, tools, stop decisions, barrier
events and final checks. They exclude private prompts and local usernames.
All 39 failures remain in this cohort. The [setup diagnostics](../logs/paired/preflight.csv)
and [old revision index](../logs/paired/revisions.csv) belong to the
previous Opus 5.5 and Sol run only.

**Table 3b–c.** [Original comparison](#common-paper-replay) and
[ablation](#push-and-retention) rules still apply. The additional
[litmus driver](paired_litmus.py) tests the two commit decisions and visible
state in each order. The local ROCC model tracks returned paths and reopens
a pending attempt; it has neither predicate registration nor retired
mailboxes. A missing post-commit notification is now observed across the
97 reader-first schedules. The native MemTX manager sees file contents
as slots and cross-file inputs as derivation edges. In 18 skew cases,
revocation aborts the second write but also retracts a prior value. A block
that changes the visible state fails the same oracle. The DUNE solver
provides invalidation, not a transactional commit interface.

**Table 4.** [42 checks](../logs/paired/formal/checks.csv) use the unchanged
TLA+ specifications. Each log starts with its configuration. `disjoint`
tests each property separately. `repair` requires repair only on a refresh;
`covered` tests every gated method with a covering check. `ignored` removes
both protections and records both counterexamples. The three-agent checks
also enable crashes. Distinct states count search work, not errors. The
[measured driver](https://github.com/Liuguanli/rtxn/blob/2b57f3f71225bb5082001b9dd35bf23cef28b0ac/formal/paired.py)
predates the stricter exit check. The offline audit verifies its original
fingerprint and requires exit 12 and the named invariant for every
counterexample. A passing run requires exit 0 and the TLC completion marker.

**Rerun.** Use a clean, standalone clone, Python 3.12, Git, Java 17 and
the pinned [benchmark checkouts](../eval/setup.sh). `BASELINES` contains
`memtx/` and `dune/` at the revisions in `bench/consistency.py`.
`ASYNC` points to the AsynCodeBench checkout. The live runners use the
STORM and Click prerequisites in [pilot](../pilot/README.md). The model
refresh reuses the recorded model-free SQLite and PostgreSQL checks.

```bash
python3.12 -B -m formal.paired --out build/paired/formal
python3.12 -B -m bench.interleavings > build/paired/interleavings.csv
python3.12 -B -m bench.paper_replay --baselines "$BASELINES" --asyncodebench "$ASYNC" --workers 3
python3.12 -B -m bench.retention --asyncodebench "$ASYNC" --workers 3
python3.12 -B -m bench.lifecycle --baselines "$BASELINES"
python3.12 -B -m bench.paired_litmus --baselines "$BASELINES" --asyncodebench "$ASYNC" --out build/paired/peer-litmus.json
python3.12 -B -m bench.paired_live --new-models  # list IDs without spending credits
```

The following commands **spend Copilot credits**. Completed trials, including
failed outcomes, are not repeated. Use a new build directory for a new cohort.
The final command packs the new live measurements alongside the *archived*
model-free inputs; it does not overwrite the public logs.

```bash
export STORM_PY=python3.12
python3.12 -B -m bench.paired_live --new-models --live --workers 4
python3.12 -B - <<'PY'
from bench import paired_live, scan_compare as scan
from pathlib import Path
import json, os, tempfile

base = Path("build/paired-new").resolve()
scan.LOGS_DIR = str(base / "scan")
scan.MODELS = (("gpt-6.3-astra", "GPT-6.3 Astra (scan)", 60.0),
               ("claude-opus-5.6", "Claude Opus 5.6 (scan)", 60.0))
with tempfile.TemporaryDirectory() as home:
    os.environ["COPILOT_HOME"] = home
    scan.run_live_llm_scans(workers=2)
rows = paired_live.records(Path("logs/paired/live/program.jsonl"))
with (base / "program-scans.json").open("x") as stream:
    json.dump(rows, stream)
PY
python3.12 -B -m bench.paired_summary --new-models --pack build/paired-new --out build/paired-new/report
```

## Five-repository live comparison

The Copilot adaptation takes **all five** two-worker `async_private`
assignments among the 15 v0.3 Commit0 tasks at
[`2a639b0`](https://github.com/KaituoZhang/AsynCodeBench/tree/2a639b049f249e79eb2031876bc06a110be9ac3a).
The unit is a repository task, not a dependency point. The other ten
tasks assign three or four workers. This is not the official Linux/Docker
protocol or an official aggregate. The [driver](asyn_live.py) runs on
macOS with Git, `sandbox-exec`, Python 3.12, `uv` and Copilot CLI 1.0.124.
The [offline audit](asyn_summary.py) needs no model or task downloads.

Both workers start together from the same source in private Git checkouts.
Each gets the public statement, role, writable paths and primary test
targets. Source and test files come from the task SHA, with the pinned
bootstrap patches for TinyDB and Portalocker. The text-only workspace
omits binary documentation and the wcwidth README symlink. No reference
implementation is present. All gates check Python syntax before publication,
not whether the other worker has already finished. OCC restarts a stale
transaction within the same session, as on Click. The independent evaluator
restores the original tests and applies the assigned source files from
the final `main`. Success requires both publications, no out-of-scope
edits and a passing upstream suite. A missing stop or an incomplete usage
receipt is not evidence of an ordinary task failure. A documented worker
cutoff counts as failure, not a free retry.

Each model and gate has 15 trials (five repositories, three repetitions).
The two agents share a 900-second deadline and each has a 60-credit CLI
guard. Four trials can run at once. A soft credit guard can overshoot.
`--budget` is cumulative for one output directory, including the first
eight cachetools trials. It reserves 125% of the guards for each batch.
Do not share a budget across independently launched output directories.
An interrupted measurement leaves a `.diagnostic` marker for review.

To prepare a clean workspace, run these commands from the repository root.
The task environments use the Python and package versions in each upstream
quality record. The driver checks the initial pass, failure, error and skip
counts before launching any workers.

```bash
mkdir -p build/asyn-data/repos
git clone -q https://github.com/KaituoZhang/AsynCodeBench.git build/asyn-data/AsynCodeBench
git -C build/asyn-data/AsynCodeBench switch --detach 2a639b049f249e79eb2031876bc06a110be9ac3a
python3.12 -B - <<'PY'
from pathlib import Path
from subprocess import check_call
import json
from bench.asyn_live import TASKS, MANIFESTS

data = Path("build/asyn-data")
base = data / "AsynCodeBench" / MANIFESTS
for name in TASKS:
    repo = data / "repos" / name
    sha = json.loads((base / "tasks" / f"commit0_{name}.json").read_bytes())["upstream_version"]
    check_call(["git", "init", "-q", repo])
    check_call(["git", "-C", repo, "fetch", "-q", "--depth=1", "--no-tags",
                f"https://github.com/commit-0/{name}.git", sha])
    env = data / "py3104" / name
    record = json.loads((base / "quality" / f"commit0_{name}.json").read_bytes())
    snapshot = record["evaluation_snapshots"][-2]
    check_call(["uv", "venv", "--python", snapshot["python_version"], env])
    packages = [f"{k}=={v}" for k, v in snapshot["dependency_versions"].items()]
    check_call(["uv", "pip", "install", "--python", env / "bin/python", *packages])
PY
python3.12 -B -m bench.asyn_live --data build/asyn-data --out build/asyn-runs
```

Only the commands with `--live` below spend credits. Set `ASYN_CREDITS`
to the authorized budget for these five repositories. Keep the same
output directory to avoid repeating the first eight runs.

```bash
python3.12 -B -m bench.asyn_live --data build/asyn-data --out build/asyn-runs --task cachetools --rep 1 --live --budget "$ASYN_CREDITS"
python3.12 -B -m bench.asyn_live --data build/asyn-data --out build/asyn-runs --live --budget "$ASYN_CREDITS"
python3.12 -B -m bench.asyn_summary --pack build/asyn-runs --out build/asyn-report
python3.12 -B -m bench.asyn_summary --out build/asyn-report
```

## Common paper replay

`make bench-paper` (or `python3.12 -B -m bench.paper_replay --fetch`) runs
`paper-replay-v1` without models or Docker. For offline use replace `--fetch`
with `--baselines DIR --asyncodebench PATH`. Use the two clean checkouts
listed below and [AsynCodeBench at 2a639b0](https://github.com/KaituoZhang/AsynCodeBench/tree/2a639b049f249e79eb2031876bc06a110be9ac3a/manifests/pilot/v0.3/metrics).
Missing manifests, mismatched contracts, incomplete peers and changes to
publication order are errors. The small synthetic fallback used by unit
tests in `xfile.py` is **not** allowed for a measured run.

The 15 manifests contain 44 dependency points. We take all 40 whose input
and output file sets are disjoint. This is a replay of version dependencies,
not a run of the underlying coding tasks. Each producer replaces all input
versions together. Each consumer derives all outputs from those inputs.
`xfile._schedule_pair` schedules both tasks with seeds 1–5, including both
edit hunks per file and a module-test step. A trace in `detail.order` lists
planned producer (`P`) and consumer (`C`) tool positions, not extra repair
calls. The task, dependency and seed identify the same trace across methods.

| Window fixed before running a method | Required observation | Compared methods |
|---|---|---|
| Producer finishes first (103) | All consumer outputs commit with the current version. A rejection alone is not success. | Git, MQ, OCC, CTR, rtxn, ROCC, MemTX with and without revocation |
| Consumer finishes first (97) | A later replacement signals at least one obsolete dependent. Score once per schedule (contract and seed), not per file. | Git, MQ, OCC, CTR, rtxn, DUNE, MemTX with and without revocation |

* The five file arms reuse `xfile.py`. Git and MQ have identical dictionary
  models here: disjoint edits, no covering test. OCC, CTR and rtxn use Git
  worktrees and SQLite. Only rtxn registers the outputs for later notification.
* The **ROCC model** projects each trace onto one atomic input update, the
  first input read, the draft and both finish operations. No update can split
  the input reads in this projection. The model consumes a pending notice
  at finish and assumes cooperative repair. It does not implement persistence.
  MTPO can reorder completion, so it stays in the separate 20-order check.
* **MemTX** runs the released manager at high isolation, one slot per path,
  with version IDs from `retrieve` and direct `derived_from` edges on summaries.
  The last hunk stages each write. `MemTX` uses same-source supersession.
  `MemTX+revoke` calls `abort_memory` on the old sources before the update.
  These are different operations. A full consumer abort allows a fresh read
  and one retry; a partial commit is not a repair. Retraction is measured
  by disappearance from `current_belief_view`, not by a rewritten file.
* **DUNE** receives the same explicit input-to-output links in consumer-first
  histories. Its released solver computes validity before and after supersession,
  with confidence 1, dependency weight 12, warm start and a disconnected
  control. A native invalid state is a signal, not a commit gate or a QA score.

There is one producer update, and repairs are scripted. A warning, an invalid
graph node and a hidden belief are comparable only as **signals**. Unmeasured
windows have no trial rows, not zero successes. No model tokens, throughput
or end-to-end Copilot quality are inferred from these schedules. Output goes to
`build/consistency/paper-replay-v1/<UTC>/` in the same format as the checks below.

## Push and retention

`make bench-retention` runs `python3.12 -B -m bench.retention --fetch`.
For an offline run use `--asyncodebench PATH` instead of `--fetch`, with
the pinned checkout above. The [clean run at 478d1fe](../logs/section4/retention-v1/20261229T072201.697275Z/)
uses six workers. Compare with [the normalized CSV](../results/section4/retention.csv).
No live sessions or external peer implementations run in this ablation.

Cross three policies (OCC restart, CTR repair at commit, prompt repair on
push) with registration off/on. `Push` keeps the commit gate but no pins.
`rtxn` is push with pins. Each retained arm names the same output paths
at `begin`. The gateway observes the reads; the benchmark never constructs
the read set from the answer key. The consumer reads all source files and
the initial outputs. Each output in this script depends on every source.

* **Pairing.** `detail.order` is the ex ante schedule. `steps` records the
  actual actor and step category, including retries. `trace` records gateway
  calls and results without the appended publication notification list.
  The runner compares actual traces and costs across retention arms and
  checks all 600 historical OCC, CTR and `rtxn` observations against Table 3b.
* **Producer first.** Inspect all 170 output markers and the source versions
  at consumer publication. All are current. Divide the combined calls of
  both agents by 103 schedules: OCC 2,772/103, CTR 2,370/103 and push
  2,110/103. Calls include the module-test step, repairs and wasted work.
  Push versus CTR with pins: 84 fewer, 19 ties, 0 more. No token or elapsed
  time claim follows from this script.
* **Negative control.** Score alerts independently of marker correctness.
  CTR with pins and `rtxn` each warn on **131/170 current outputs** in
  **64/103 schedules**. Of 194 direct notices per policy, 112 concern a
  source the editor does not reread after refresh and 82 concern another
  output of the same task. The script can copy the shared marker from one
  input, but the gateway cannot infer that the other observations no longer
  matter. OCC rereads on restart and raises no such alert.
* **Consumer first.** In 97 schedules over 32 contracts, compare the exact
  `flagged` set, `direct` pull edges, stored `pins` and `queued` notices.
  A notice records source, output, old and new blob IDs and whether the
  cause is the final producer commit. Check against `versions` from Git.
  All three retained arms cover 125/125 outputs and 358/358 edges with
  no extra notices **in this window**. No unregistered arm signals an
  output. Repeated outputs and edges are not independent trials.

## Registration and recovery

The [probe](handoff.py) publishes `conclusion.tex` at 1.3× from `273,210`,
then changes `results.csv` to `273,130` (2.1×). The two late arms run after
GC of transaction details. Each cell below gives **original input pinned /
pull warning / matching queued notice**. A recovery must publish the original
conclusion and leave no intent for a second recovery.

| Registration | [Before](../logs/section4/checks/handoff-before.csv) | [After](../logs/section4/checks/handoff-after.csv) |
|---|---|---|
| Explicit, before the update | 1 / 1 / 1 | 1 / 1 / 1 |
| Late, no snapshot supplied | 0 / 0 / 0 | 1 / 1 / 1 |
| Late, original publication supplied | 1 / 1 / 0 | 1 / 1 / 1 |
| Declare at begin: uninterrupted, stop after intent, stop after CAS | Not available | 1 / 1 / 1 in each case |

Run the same driver against both versions from the repository root:

```bash
make bench-handoff PYTHON=python3.12 | diff -u logs/section4/checks/handoff-after.csv -
old=$(mktemp -d)
git archive 4b7d89cf6239355dfbbf47c19a571eff79f397bc rtxn bench scripts | tar -x -C "$old"
PYTHONPATH="$old" python3.12 -B bench/handoff.py | diff -u logs/section4/checks/handoff-before.csv -
```

The second command sequence needs local Git history. The driver is from
`478d1fe`, but the script path and `PYTHONPATH` select the old packages.
The old `rtxn` tree is identical to `f5516ac`. These are specific
interleavings, not a failure probability or a semantic repair guarantee.

## Paired consistency benchmark

Run `make bench-consistency` from the repository root with Git, Python 3.12 and
`uv`, or `python3.12 -B -m bench.consistency --fetch` without `uv`. The runner
fetches **only** the reviewed commits in `bench/consistency.py`. For an offline
run, use `--baselines DIR` instead of `--fetch`, with clean `DIR/dune` and
`DIR/memtx` Git checkouts at those commits. Unset `RTXN_STORE`. No API key,
Docker service or model calls are needed.

Each run creates `build/consistency/consistency-v1/<UTC timestamp>/` with
`observations.csv`, `summary.txt` and `manifest.json` (revisions, local changes,
source and output hashes). A run from an uncommitted tree also saves the
measured Python sources in `source.zip`. Extract it over the recorded
revision to reproduce the run. A source change during execution aborts the
run instead of publishing results with mismatched hashes. Nothing in
`results/` is overwritten. The
[workflow](../.github/workflows/consistency.yml) runs manually or Mondays at
04:17 UTC on the default branch and archives a separate result per run.
An upstream revision change is reported, not executed. Review new code and
update `PINS` explicitly. Bump `VERSION` when inputs, schedules, or scoring change.

Read each suite separately. **There is no combined score.**

* **Commit freshness.** All 20 interleavings of a producer (begin / write /
  finish) and a reader (read / draft / finish). Each writes a different object.
  Check the draft against the source at the reader's actual commit, allowing
  cooperative repair. The rtxn implementation uses Git and SQLite. ROCC and
  MTPO are local models of [CoAgent v2, Algorithms 1 and 2 and §5.3](https://arxiv.org/abs/2606.15376v2),
  not the authors' code or the old launch-order replay. One producer writes
  once, with no abort or compensation. MTPO can defer the reader's finish;
  ROCC checks a mailbox at finish. `flagged` is a separate diagnostic for
  the pinned `AGENTS.md` after both commits. Unmeasured flags are null.
* **Late writes.** All 15 S2 cases from [MemTX](https://github.com/lxy1134/MEMTX_/tree/4e1124ccd5fd384857463020e3497aa73ec93be6).
  Run the published scripted runner and map each `(entity, attribute)` to a
  file for rtxn. Replay the actual memory IDs returned by the read, the same
  candidate values and the same two commit attempts. No retry or oracle test
  at commit. The common check requires all expected slots and no conflicting
  values for them. Report the ten stale updates separately from the five
  legitimate controls. This tests the final slot values, not tool actions,
  authority, access control or all 90 MemTX scenarios.
* **Lineage.** Supply exactly the three direct links in `root -> view1 ->
  view2 -> view3`, replace the root, then repeat from scratch with an unrelated
  update. Each row is a node, not an independent trial. Observe whether rtxn
  flags the note, [DUNE](https://github.com/makexine/DUNE/tree/ddc0a424ca7f9f033dbc471b5a1cba5f0eb96b18)
  marks the node invalid, or MemTX removes the summary from the active view.
  Use DUNE's released `run_hlmrf_inference` on explicit edges (confidence 1,
  snapshot CLI dependency weight 12, warm start, native `state_valid`).
  `MemTX+revoke` explicitly retracts the original record before replacement;
  plain `MemTX` uses supersession alone. These distinct signals are **not**
  rewritten answers, DRM-Bench QA scores or end-to-end performance.

## Lifecycle supplement

`make bench-lifecycle` runs `python3.12 -B -m bench.lifecycle --fetch`.
For an offline run, replace `--fetch` with `--baselines DIR` using the same
clean `DIR/memtx` as above. Use `--steps 128` (default) or another positive
multiple of four. Each run writes a separate `build/consistency/lifecycle-v1/<UTC>/`
directory. Both suites run in the same scheduled/manual workflow. Neither
changes the inputs, adapters or scores of `consistency-v1`.

* **S2, additional information.** The original file mapping and native MemTX
  runner are controls. `rtxn+assignment` also reads the first task in the
  released `llm_config.turns` for the late writer. Five instructions give an
  explicit `(entity, attribute, value)` literal. The adapter binds that exact
  request before the read. The other ten use placeholders referring to the
  read result and retain ordinary validation. The staged value comes from
  `event_schedule`, never from the rule. Neither the variant nor expected
  beliefs select a rule. This is a convention of the pinned benchmark inputs,
  **not** a general parser for agent intent. Score final slots as in the
  original comparison and report the default result alongside this one.
* **Repeated changes.** Each policy uses one persistent Git/SQLite repository.
  An editor stages an exact speedup in a new report, then a producer updates
  the two latencies before the editor commits. In each four-step cycle the
  ratio stays at 2.1, changes to 3.5, stays at 3.5, then returns to 2.1.
  Raw values vary by cycle. Only on the last step does the editor refresh
  and deliberately ignore the diff. The default and `rtxn+recompute` policies
  see the same sequence and no covering application test. The optional rule
  uses rational arithmetic; the scorer cross-multiplies the staged fraction
  against the current inputs and checks the actual Git tree. A block is not
  a completed repair. No token usage or live model speedup is inferred.
* **Views and recovery.** Check the exact stale set for a three-link chain and
  one unrelated view after every update, including returns to the original
  bytes. Every seventh producer stops after Git CAS and before metadata
  finalization. Reopen the store, recover once, require a second recovery to
  do nothing, collect finished work and compare the recorded commit and
  file with Git. These are injected coordinator exceptions, not power failures.
  Steps are correlated observations within a run, not independent trials.

For the two additional scripted rows of the Vision paper, run
`python3.12 -B -m bench.interleavings > build/interleavings.csv` after
`mkdir -p build`, then compare with [the 200 schedules](../results/section4/interleavings.csv).
Each of five methods runs all 20 orders for each anomaly. In the skew case,
a citation must resolve. In the phantom case, replacements must cover all
matches at commit. Each row checks both commit decisions against the trees.

### Reproducing the Section 4 snapshot

The [supplement](../results/section4/) is separate from the legacy `make repro`
and `sync-paper` inputs. Run the paired and lifecycle commands at `091c1f0`
with default settings. Their `observations.csv` files correspond to
`consistency_v1.csv` and `lifecycle_v1.csv` respectively (LF line endings in
Git). Rows are identified by suite, case and method. The 114 and 593 rows
include multiple measurements on the same cases, not independent samples.
The [disjoint TLC checks](../formal/README.md#additional-matched-checks-vision-paper-table-4)
produce `two_files.csv`. The [five paired refresh checks](../formal/README.md#matched-refresh-checks)
in `refresh.csv` allow overlapping writes and include a rerun of the original
`rtxn` ignored-diff case.

For the nine process windows run `python3.12 -B -m bench.rtxn_scale --agents 2,4,8
--seeds 3 --seconds 10 --validators tests` in a **scratch checkout**. It writes
`results/rtxn_scale.csv`; keep that output separate from the archived
six-setting sweep. Count only `row=run` when summing edits and `retry_later`.
All eight writers encounter gaps over two seconds in each eight-process run,
although none gives up after ten rejections. With all eight CSVs in one fresh
directory, `python3 -B scripts/compare_results.py results/section4 DIR`
compares the deterministic rows by key and treats process timing and counts
as machine-dependent.

## Files

* `overhead.py` – the overhead benchmark (Figure 5 a, b).
* `scale.py` – concurrent agent processes on SQLite and PostgreSQL (Figure 5 c).
* `store_ablation.py` – one commit protocol over database, JSON-file, and per-agent-log metadata stores (Figure 5 d).
* `workload.py` – the synthetic workload (not in the paper), its six strategies, and the outcome checker.
* `cooperbench_base.py` – caches the files that CooperBench's gold patches touch, at each task's pinned commit (the replay's input).
* `realbench_data.py` – CooperBench features as replayable agent plans, and the recorded test outcomes.
* `realbench_agents.py` – the scripted agents under each of the eight methods.
* `realbench.py` – the CooperBench replay of pairs and groups of features (Section 5.2).
* `realbench_summary.py` – the replay's tables and the plot data of Figures 6 and 7.
* `robust.py` – the replay with one change: ablation, crashes and restarts, a dead agent, groups of 10 and 12, and the order check (Section 5.3).
* `robust_summary.py` – Table 2's data and `realbench_k_all.csv`.
* `forge.py` – the forged-metadata attacks on rtxn, STORM, and Claim Plane (Section 5.3).
* `storm_scale.py`, `rtxn_scale.py` – 2 to 64 agents on STORM's Manager and on rtxn (Section 5.3).
* `cooperbench_static.py` – static pass over CooperBench's gold-patch pairs.
* `cooperbench_gold.py` – CooperBench's own tests on the clean gold-patch merges (Docker).
* `asyncodebench_static.py` – static pass over AsynCodeBench's dependency annotations.
* `synth.py` – synthetic repositories for the overhead and concurrent-process benchmarks.
* `common.py` – timing, CSV output, and the machine description.
