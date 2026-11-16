# rtxn: reactive transactions for concurrent coding agents

Research artifact for the paper *Beyond Abort and Retry: Database-Enforced Reactive
Transactions for Collaborative AI Agents* (VLDB, Scalable Data Science track; in
preparation).

rtxn puts a trusted gateway and a transaction manager (on SQLite or PostgreSQL)
between coding agents and a shared Git repository. Each agent works on an MVCC
snapshot (a Git commit) in a private worktree, and the gateway records what the
agent reads and searches. When another agent publishes, rtxn finds the transactions
whose observations changed and notifies them with the delta, so they can repair and
revalidate instead of aborting. Only a coordinator publishes changes. It runs OCC
validation and trusted tests, then updates the branch with a Git ref
compare-and-swap.

> **Status.** The code example, the stress cases, and Benchmarks A to D use
> *scripted* agents (deterministic stand-ins for LLM agents), so their counts are
> exact and reproducible. The paper's Section 5.4 adds a small pilot with LLM agents
> (Claude Haiku 4.5 in the GitHub Copilot CLI): 21 runs and one bypass session,
> recorded in [`logs/pilot/`](logs/pilot/). A larger LLM-agent study on
> AsynCodeBench and CooperBench is prepared in [`eval/`](eval/) but has not been run;
> without a model, [`bench/`](bench/README.md) characterizes both benchmarks and runs
> CooperBench's own tests on its gold patches (paper Section 5.4, Limitations).
> [`ARTIFACT.md`](ARTIFACT.md) maps each claim of the paper to the command that
> checks it.

## Contents

| Path | What it is |
|---|---|
| [`rtxn/`](rtxn/) | The prototype: tool gateway, metadata store on SQLite or PostgreSQL (7 tables), dependency checks, commit coordinator, validator, Git environment with a ref guard, MCP server (10 tools), and agent configuration. See [components](rtxn/README.md#components). |
| [`example/`](example/) | The paper's code example in six modes (27 checked outcomes) and three stress cases (37 checks), with hidden acceptance tests (paper Section 5.1, Table 2) |
| [`bench/`](bench/) | Benchmarks A and B (overhead of the layer), C (coordination strategies), and D (concurrent agent processes on SQLite and PostgreSQL), and model-free passes over CooperBench and AsynCodeBench |
| [`pilot/`](pilot/) | The LLM pilot (paper Section 5.4, Table 3): tasks, hidden tests, scheduling proxy, runner, and summarizer |
| [`results/`](results/) | The CSV files behind paper Figures 4 and 5, the stress rows of Table 2, Table 3, and the tables below. The paper's plots read copies of these files. |
| [`agent/SKILL.md`](agent/SKILL.md) | The skill given to agents |
| [`tests/`](tests/) | Unit and end-to-end tests (standard-library `unittest`) |
| [`eval/`](eval/) | Setup of a larger LLM-agent study on AsynCodeBench and CooperBench (prepared, not run) |
| [`scripts/`](scripts/) | Run logging, figure and README generation, reproduction check, sync with the paper, a throwaway local PostgreSQL server (`pg_local.sh`) and the PostgreSQL check (`check_pg.sh`), and `gate_race.py`, which reruns a publication race with the commit coordinator before and after its fix |
| [`figures/`](figures/) | Figures generated from `results/`; `manifest.json` holds their checksums |
| [`logs/`](logs/) | Machine-readable record of every recorded run, and the pilot's raw session logs (`logs/pilot/`) |
| [`ARTIFACT.md`](ARTIFACT.md) | For reviewers: the paper's claims, the commands that check them, and their expected output |
| [`LOG.md`](LOG.md) | Research log: what was run and decided, when, and why |
| [`LICENSE`](LICENSE) | MIT License |

## Quick start

Requirements: Python >= 3.9 and Git >= 2.28 (the prototype uses only the standard
library), `make`, and `rsync` for `make repro`. [uv](https://docs.astral.sh/uv/) is
needed only by `make figures`; it installs the pinned matplotlib in a cached
environment. Benchmark D, `make check-pg`, and `make repro` also need a PostgreSQL
server (`make pg-start` starts a throwaway one from PostgreSQL's binaries, or set
`PG_URL`) and run with psycopg 3.2.13, which uv installs. `make repro` also reads the
CooperBench and AsynCodeBench checkouts that `bash eval/setup.sh` installs (once; it
needs Docker and a network connection; set `EVAL_ROOT` if they are not in
`~/Projects/metamirror-eval`); it replays the recorded CooperBench container runs, so
it needs no Docker itself.

```bash
make test     # unit and end-to-end tests
make example  # the code example: six modes, 27 checks; exit code 1 on any failure
make stress   # three stress cases, 37 checks; writes results/stress.csv
make check    # what CI runs: tests, smoke benchmarks, README/figure check, example, stress cases
make pg-start && make check-pg   # optional: tests, example, and stress cases on PostgreSQL
make help     # all targets
```

## How it works

### Architecture

Each agent talks only to its own gateway. Gateways record what the agent observes in
the metadata store; the coordinator is the only component that moves `main`, and the
Git hook refuses any ref update the store has not validated.

```mermaid
flowchart LR
  A["Agents<br/>(unmodified Claude Code,<br/>Copilot CLI)"] -- "MCP tools" --> G["Gateway<br/>(one per agent)"]
  G -- "reads, tentative writes" --> WT["Private worktrees"]
  G -- "insert / query / update" --> DB[("Metadata store<br/>SQLite or PostgreSQL")]
  G -- "commit" --> C["Coordinator<br/>(only publisher)"]
  C -- "check, intent,<br/>notifications" --> DB
  C -- "test candidate" --> V["Validator<br/>visible + hidden tests"]
  C -- "CAS on main" --> R[("protected.git")]
  R -. "hook: validated intent?" .-> DB
  M["rtxn.recover<br/>rtxn.gc"] -- "reconcile / delete finished" --> DB
```

### One transaction, again and again

Every agent task runs the same loop over the store. Each tool call is also appended to
`event_log`.

```mermaid
flowchart TD
  begin["begin<br/>INSERT txn (ACTIVE), add worktree"] --> work
  work["read / search / write / edit<br/>UPSERT read_set, predicate_read, write_set"] --> commit
  work -- "another agent published" --> notified
  commit{"commit<br/>query: did a recorded value change?"}
  commit -- "yes" --> notified["INSERT notification, UPDATE txn (REPAIR)"]
  notified --> refresh["notifications + refresh<br/>UPDATE delivered; move reads, searches,<br/>writes, and snapshot to main"]
  refresh -- "repair the affected part" --> work
  commit -- "no" --> validate["validate the candidate<br/>(visible and hidden tests)"]
  validate -- "fail: REJECTED" --> work
  validate -- "pass" --> publish["INSERT publication (VALIDATED)<br/>CAS main<br/>UPDATE publication (PUBLISHED), txn (COMMITTED)"]
  publish --> notify["query the path indexes for affected<br/>active transactions; INSERT their notifications"]
  work -- "abort" --> aborted["UPDATE txn (ABORTED)"]
  notify --> gc
  aborted --> gc
  gc["rtxn.gc<br/>archive, then DELETE the finished transaction's<br/>records and log rows; remove its worktree"] --> begin
```

| Step | Store operation | Tables |
|---|---|---|
| `begin` | insert | `txn`, `event_log` |
| `read`, `search` | insert or update (one row per path or pattern) | `read_set`, `predicate_read` |
| `write`, `edit` | insert or update | `write_set` |
| `commit` | query the transaction's records against `main`'s changed paths | `read_set`, `predicate_read`, `write_set` |
| publication | insert an intent, then update it and the transaction; query affected transactions by path and pattern | `publication`, `txn`, `notification` |
| `notifications`, `refresh` | update | `notification`, `read_set`, `predicate_read`, `write_set`, `txn` |
| `abort` | update | `txn`, `notification` |
| `python3 -m rtxn.recover` | resolve `VALIDATED` intents after a crash | `publication`, `txn` |
| `python3 -m rtxn.gc` | delete the rows and worktrees of finished transactions; archive `event_log` to `ENV/gc/` first | all but `txn` |

Collection is safe because a finished (committed or aborted) transaction stays
finished and no step reads its records again. `rtxn.gc` keeps one `txn` row per
transaction, because later publications rerun the hidden tests of committed tasks. It
does nothing while a publication intent awaits recovery, and it never prunes Git
objects. Use `--dry-run` to count what it would delete and `--keep-log` to keep
`event_log` (see `rtxn/gc.py`).

## Reproducing the paper's results

| Experiment | Paper | Command | Time | Writes |
|---|---|---|---:|---|
| Code example: naive Git, OCC, rtxn, bypass attempts, crash recovery, phantom | Section 5.1, Table 2 (top) | `make example` | 9 s | nothing (checks 27 outcomes) |
| Stress cases: successive invalidation, a wrong repair, crash after the ref CAS | Section 5.1, Table 2 (bottom) | `make stress` | 13 s | `results/stress.csv` (checks 37 outcomes) |
| Benchmarks A and B: overhead and scalability of the layer | Section 5.2, Figure 4 (a, b) | `make bench-overhead` | 2.8 min | `results/overhead_*.csv`, `machine.csv` |
| Benchmark D: 1 to 64 concurrent agent processes on SQLite and PostgreSQL (needs a server: `make pg-start`) | Section 5.2, Figure 4 (c, d) | `make bench-scale` | 9 min | `results/scale.csv`, `scale_raw.csv` |
| Benchmark C: six coordination strategies, with 1 to 16 dependent files per consumer, 648 runs | Section 5.3, Figure 5 | `make bench-workload` | 32 min | `results/workload_*.csv` |
| LLM pilot: tables from the recorded sessions | Section 5.4, Table 3 | `make pilot-summary` | 0.1 s | `results/pilot.csv`, `pilot_runs.csv`, `pilot_traces.md` |
| LLM pilot: new sessions (needs the Copilot CLI; costs AI credits) | Section 5.4 | `make pilot PILOT=all` | 14 min | `logs/pilot/<run>/` |
| CooperBench: which gold-patch pairs conflict textually, and which files the clean merges share | Section 5.4, Limitations | `python3 -B -m bench.cooperbench_static` | 0.1 s | `results/cooperbench_pairs.csv`, `cooperbench_summary.csv` |
| CooperBench: its own tests on the 153 pairs that its report calls conflict-free (Docker; pulls each task's image; see [`bench/`](bench/README.md)) | Section 5.4, Limitations | `bench.cooperbench_gold` with the CooperBench checkout's interpreter | 55 min | `logs/cooperbench_gold/runs.jsonl` |
| CooperBench: tables from those recorded runs | Section 5.4, Limitations | `python3 -B -m bench.cooperbench_gold --from-log` | 0.1 s | `results/cooperbench_gold_*.csv` |
| AsynCodeBench: do the labeled dependencies couple disjoint files? | Section 5.4, Limitations | `python3 -B -m bench.asyncodebench_static` | 0.03 s | `results/asyncodebench_*.csv` |
| All of the above except new pilot sessions and new container runs, in a scratch copy, compared with the committed results (needs a PostgreSQL server and the [`eval/`](eval/) checkouts) | | `make repro` | 45 min | `build/repro/`, verdict in `build/repro/report.md` |

Times are from recorded runs on an Apple M4 (10 cores), with Benchmark C using 4
worker processes (`JOBS=4`); `make check` takes about 2 minutes.

`make bench-*`, `make stress`, and `make pilot-summary` overwrite the committed
results; run `make figures` afterwards to regenerate the figures and the tables
below. `make pilot` skips runs already recorded in `logs/pilot/` (`--force` re-runs
and overwrites them); LLM sessions are not deterministic, so new sessions do not
repeat the recorded counts. `make repro` leaves the committed files alone. It copies
the code (`rtxn/`, `bench/`, `example/`, `agent/`, `pilot/`), the recorded pilot
sessions, and the recorded CooperBench container runs (`logs/cooperbench_gold/`) to
`build/repro/`, re-runs everything there except new pilot sessions and container runs,
and compares the new CSV files with `results/`. Every count must match exactly: tool
calls, rounds, aborts, notifications, examined transactions, correct tasks, the
stress cases' outcomes, the pilot's counts derived from its logs, and the CooperBench
and AsynCodeBench counts. Timings depend
on the machine, so they are reported as ratios and never fail the check; so are all
columns of Benchmark D, whose counts within its time window depend on speed.

Last full reproduction: 2026-11-03 at `df25a10`, **PASS** (every count matched,
including all 648 Benchmark C runs, the stress cases, and the summaries of the 22
pilot runs, 43 sessions; Benchmark D compared as ratios). The first verdict was FAIL
only because the compare keyed `workload_breakdown.csv` by its first column, which
repeats; the file was byte-identical, and the fixed compare (`342b1f6`) passes on
the same outputs. See [`LOG.md`](LOG.md).

## Results

<!-- results:begin -->
<!-- generated by scripts/update_readme.py from results/; do not edit -->

Measured on Apple M4 (10 cores), macOS-26.5.2-arm64-arm-64bit, Python 3.9.6, Git 2.54.0, SQLite 3.51.0, PostgreSQL 18.6 with psycopg 3.2.13. Timings depend on the machine; counts (tool calls, rounds, aborts, notifications, examined transactions) are deterministic, except in Benchmark D's time window and the LLM pilot.

### Stress cases (`make stress`, paper §5.1, Table 2 bottom)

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

### Overhead of the transaction layer (Benchmarks A and B, paper §5.2, Fig. 4 a, b)

![Benchmarks A and B: latency of each operation versus repository size, and time to find the affected transactions versus active transactions](figures/overhead.png)

Benchmark A: one transaction (begin, 50 reads, 2 searches, 2 writes, commit) on a synthetic repository; median latency in ms of 5 runs. The dependency checks are against a publication that rewrites 10 files.

| files | begin | read | search | write | full check | delta check | commit | validation (share of commit) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1k | 84 | 11 | 10 | 11 | 28 | 13 | 500 | 391 (78%) |
| 4k | 279 | 12 | 18 | 11 | 42 | 12 | 1,082 | 956 (88%) |
| 16k | 1,005 | 11 | 46 | 12 | 110 | 13 | 3,319 | 3,131 (94%) |
| 64k | 4,294 | 11 | 166 | 14 | 403 | 15 | 12,275 | 12,056 (98%) |

Benchmark B: time to find the transactions affected by a 10-file publication on a 4k-file repository; median of 3 runs.

| active transactions | full check (ms) | delta check (ms) | speed-up | transactions examined (full / delta) | notified |
|---:|---:|---:|---:|---:|---:|
| 10 | 169 | 16 | 10× | 10 / 1 | 1 |
| 100 | 809 | 14 | 56× | 100 / 6 | 6 |
| 1k | 936 | 20 | 46× | 1,000 / 66 | 66 |
| 10k | 1,066 | 76 | 14× | 10,000 / 687 | 687 |

* With 10,000 active transactions, the delta check takes 76 ms instead of 1,066 ms (14× faster); the benchmark asserts that both strategies notify the same 687 transactions.
* From 1k to 64k files, the delta check stays at 12–15 ms and reads at 11–12 ms, while the full check grows from 28 to 403 ms. Validation is 78–98% of a commit.

### Concurrent agent processes (Benchmark D, paper §5.2, Fig. 4 c, d)

![Benchmark D: tool calls per second and the share of call time spent waiting for the store's write lock versus agent processes, on SQLite and PostgreSQL](figures/scale.png)

Benchmark D: K agent processes share one gateway, one 1,000-module repository, and one metadata store. Each repeats a transaction without think time: `begin`, 16 reads with a search after every 8, 2 writes, a poll for notifications (and `refresh` if any arrived), and `abort`. A publisher starts a 10-file publication through the coordinator every 0.5 s, or as soon as the previous one ends if it ran longer, so 0.5 s is a target, not the achieved rate. A call, transaction, or publication counts if it starts and ends inside the 8-s window that follows a 2-s warm-up after all processes start; each value is the median of 3 runs. Cells give SQLite / PostgreSQL. Tool-call throughput and latency exclude publisher calls; latency samples also exclude calls crossing the window boundary. The last column is K times the pilot's pace of 0.31 calls/s (agent B's calls over its active session time in `results/pilot_runs.csv`), a reference for scale, not a measured load.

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

### Coordination strategies (Benchmark C, paper §5.3, Fig. 5 a–e)

![Benchmark C: correct tasks, wasted calls, and makespan of six coordination strategies](figures/workload.png)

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

### Many dependent files (Benchmark C, paper §5.3, Fig. 5 f–j)

![Benchmark C with k dependent files per consumer: where each strategy's calls go, wasted calls and makespan versus k, and rtxn's savings over commit-time repair across k and provider timing](figures/dependents.png)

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

### Pilot with LLM agents (paper §5.4, Table 3)

Model `claude-haiku-4.5` in GitHub Copilot CLI 1.0.105 with the fixed profile of paper §4.2: the model is offered only the 10 gateway tools, and rtxn is the only MCP server; at most 50 AI credits per agent and 15 minutes per run. A proxy fixes the interleaving: it holds A's first commit until B has read `users.py`, and that read's result until A has published, so A's change always lands after B's observation and before B acts on it; it never alters or drops a message. Agent B's cost, mean [min–max] of 3 runs. Early: after A published, B turned to the change (`notifications`, `refresh`, `abort`, or `begin`) before its next commit; redone: files that B wrote before that turn and again afterwards; time: B's session time minus the proxy's holds.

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
<!-- results:end -->

## Connecting a coding agent

An agent needs no code change. It reaches the gateway as an MCP server, and a skill
plus a settings file steer it to the transaction tools:

```bash
python3 -B -m rtxn.agent_config --root ENV --agent B --task b   # from the repository root
# writes ENV/agents/B/{mcp.json, settings.json, copilot-mcp.json,
#                      .claude/skills/rtxn-shared-repo/SKILL.md}
```

`mcp.json` and `settings.json` configure Claude Code; `copilot-mcp.json` configures
the GitHub Copilot CLI, which the pilot launches with a fixed profile: the model is
offered only the ten gateway tools, built-in MCP servers and custom instructions are
off, and the agent's identity and task are fixed on the server's command line.
`--mode ctr` and `--mode occ` start the gateway as the commit-time-repair and
abort-and-retry baselines. See
[Connecting a coding agent](rtxn/README.md#connecting-a-coding-agent-mcp--skill--settings)
for what each file does and why `main` stays protected even if an agent ignores
them.

## Logs and provenance

* `make example`, `make stress`, `make bench-*`, `make pilot`, and `make repro` run through
  [`scripts/record.py`](scripts/record.py). It saves the full console output to
  `logs/runs/<UTC time>-<name>.log` and appends one JSON line to
  [`logs/runs.jsonl`](logs/runs.jsonl) with the command, start and end time,
  duration, exit code, Git commit (and whether the tree had uncommitted changes),
  machine, and the SHA-256 of every output file, noting which files changed.
* [`LOG.md`](LOG.md) is the human-readable research log. Add an entry for every
  experiment run and every decision that changes code or results.
* `figures/manifest.json` records the SHA-256 of each figure and of the CSV files it
  was drawn from. `make check-readme` (part of `make check` and CI) fails if a
  figure or the tables above are stale, and it re-runs the Benchmark C outcome
  checker on every run in `results/workload_raw.csv`.
* `logs/pilot/<run>/` holds each pilot run's raw evidence. Per agent: the Copilot
  CLI's event log (`*-events.jsonl`), the MCP messages seen by the proxy
  (`*-mcp.jsonl`), the gateway's log, the session transcript (`*-session.md`), and
  token and credit usage (`*-usage.json`). Per run: the settings and timings
  (`run.json`), rtxn's transaction tables (`metadata.json`), the history of `main`
  with diffs (`history.txt`), and the final `main` re-checked by the independent
  validator (`final.json`). `make pilot-summary` derives `results/pilot*.csv` from
  them and reports every session that was offered or called a tool outside the
  gateway, or loaded another MCP server.

## Workflow: keeping GitHub and the paper in sync

1. `make check` before and after a change.
2. Run the experiment, for example `make bench-workload`. The run is recorded in
   `logs/`.
3. `make figures` regenerates `figures/` and the results section of this README.
4. Add an entry to `LOG.md`, then commit and `git push`. CI runs `make check` on
   Python 3.9 and 3.13.
5. `make sync-paper` copies `results/*.csv` into the paper's folder, set as
   `PAPER_DIR` in a git-ignored `local.mk`. The paper's Figures 4 and 5 are drawn
   from those copies. `make check-paper` verifies that both sets of files agree.

## Limitations

* The code example, the stress cases, and Benchmarks A to D use scripted
  agents, so their tool-call counts are those of the scripts, not of LLM agents.
* Benchmark D runs on one machine with closed-loop agents that never think. Every
  metadata write takes one store-wide lock, which dominates at 64 processes (73% of
  call time on PostgreSQL); we did not profile the plateau above 16 processes; and at
  64 processes the median 8-s window contains no whole transaction or refresh.
  Tool-call throughput does not establish sustained transaction throughput or
  invalidation–refresh capacity; boundary-crossing calls are also excluded from
  the latency samples.
* The LLM pilot covers one model, one harness, one task, and a forced schedule,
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

## License

[MIT](LICENSE).
