# Artifact guide

This repository holds the code, results, and logs behind Section 5 of *Beyond Abort
and Retry: Reactive Transactions for Concurrent AI Agents*. The version that the
paper reports is the tag `v0.2.4`; [`LOG.md`](LOG.md) records its commit and the
SHA-256 of its source archive. To the tag `v0.2.3`, it adds the CooperBench replay of Section 5.2 and the robustness, forgery,
many-agent, and metadata-store benchmarks of Sections 5.3 and 5.5: eleven scripts in
`bench/` (`cooperbench_base.py`, `realbench*.py`, `robust*.py`, `forge.py`,
`storm_scale.py`, `rtxn_scale.py`, and `store_ablation.py`), their tests, the
CooperBench files that the replay reads (`logs/realbench_base/`), 28 CSV files in
`results/` (`realbench_*`, `robust_*`, `forge_matrix`, `storm_scale`, `rtxn_scale`,
and `store_ablation*`), the targets `bench-cooperbench`, `bench-robust`,
`bench-forge`, `bench-agents`, and `bench-store` and their steps in `make repro`, and
`bash eval/setup.sh baselines`, which clones STORM and Claim Plane at pinned
commits. The documentation follows the paper's current numbering of sections,
figures, and tables. The paper no longer reports the synthetic workload (formerly
Benchmark C), which stays in `bench/` and in `make repro`. In the prototype
(`rtxn/`), commit `ea7d03e` adds `rtxn/gc.py`, which deletes the metadata of
finished transactions (no experiment runs it), and makes the gateway deny calls in a
finished transaction. The code in `example/`, `agent/`, and `pilot/`, and every CSV
file and figure of `v0.2.3` are unchanged; of these directories, only the READMEs of
`example/` and `pilot/` change, to the new numbering. `v0.2.3` named `example/` the
paper's *code example*; `v0.2.2` added the model-free passes over CooperBench and
AsynCodeBench. [`LOG.md`](LOG.md) records each tag's commit id and the SHA-256 of its
source archive; a file cannot contain its own hash.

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
TAG=v0.2.4     # the version that the paper reports; v0.2.3 predates the replay and the robustness benchmarks
git checkout "$TAG"
git archive --format=tar --prefix="rtxn-$TAG/" "$TAG" | shasum -a 256   # or sha256sum; compare with LOG.md
make check     # about 2 minutes: 71 tests (some skip without the baselines, Python >= 3.10, or PostgreSQL), smoke benchmarks, README check, example, stress cases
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
* [`logs/pilot/<run>/`](logs/pilot/): the raw evidence of each pilot run (CLI event
  log, MCP messages, gateway log, transcript, token and credit usage, transaction
  tables, history of `main`, and the final re-validation). See
  [`pilot/README.md`](pilot/README.md#outputs).
* [`LOG.md`](LOG.md): what was run and why, newest first.

## New LLM sessions (optional)

`make pilot PILOT=all` repeats the pilot with the Copilot CLI (about 14 minutes and
82 AI credits). It skips runs already in `logs/pilot/`, so use a separate clone
without that directory. LLM sessions are not deterministic: expect correct code and
`problems` of `none`, not the recorded counts.

## Limitations

* The code example, the stress cases, the benchmarks, and the CooperBench replay use
  scripted agents; their call counts are those of the scripts.
* The CooperBench replay plays finished plans, the gold patches, and charges a fixed
  cost for a repair, so it measures when conflicts are found and how much work is
  redone, not how well a model explores or repairs. Claim Plane receives each
  feature's exact set of files as its intent, its best case. Test outcomes come from
  CooperBench's recorded runs on pairs, which would miss a conflict that needs three
  features. STORM and Claim Plane run under our scheduler and tool calls, not their
  own harnesses.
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
* The pilot covers one model, one harness, one task, and a forced schedule, with
  three runs per cell. It shows feasibility, not cost differences.
* The passes over CooperBench and AsynCodeBench use no model. They describe the
  benchmarks and run CooperBench's tests on its gold patches. No LLM agent has run
  on these benchmarks: [`eval/`](eval/) prepares such runs but has not run them, and
  LLM agents on CooperBench, and a comparison with CoAgent, are future work.
* All processes run as one operating-system user. The profile above restricts what
  the agent can call; a deployment would also run the gateway and the coordinator
  under a separate account.
* Passing the trusted tests approximates correctness; it does not guarantee it.

## License

[MIT](LICENSE).
