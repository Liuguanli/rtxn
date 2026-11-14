# Artifact guide

This repository holds the code, results, and logs behind Section 5 of *Beyond Abort
and Retry: Database-Enforced Reactive Transactions for Collaborative AI Agents*. The
version that the paper reports is the tag `v0.2.3`. It differs from `v0.2.2` only in
documentation and comments, which now call `example/` the paper's *code example*
(Section 5.1, Table 2), as the paper does; the paper's running example (Figure 1) is
a data example. `v0.2.2` added to `v0.2.1` the model-free passes over CooperBench and
AsynCodeBench (§5.4, Limitations): three scripts in `bench/`, their tests, the
recorded container runs in `logs/cooperbench_gold/`, seven CSV files in `results/`,
and their steps in `make repro`. It also corrected how the README reports Benchmark
D's time window. The prototype, Benchmarks A to D, and the CSV files that `v0.2.1`
already had are identical.
[`LOG.md`](LOG.md) records the tag's commit id and the SHA-256 of its source
archive; a file cannot contain its own hash.

## Requirements

* macOS or Linux with Python >= 3.9, Git >= 2.28, `make`, and `rsync` (for
  `make repro`). The prototype uses only the Python standard library, except
  psycopg 3 for its PostgreSQL store.
* For Benchmark D, `make check-pg`, and `make repro`: PostgreSQL and
  [uv](https://docs.astral.sh/uv/), which installs the pinned psycopg 3.2.13.
  `make pg-start` starts a throwaway server in `/tmp/rtxn-pg` from the binaries in
  `pg_config --bindir` (or in `PG_BIN`); to use another server, set `PG_URL`.
* For `make repro` and the passes over CooperBench and AsynCodeBench (§5.4,
  Limitations): both benchmarks' checkouts at pinned commits, which
  `bash eval/setup.sh` installs in `EVAL_ROOT` (default `~/Projects/metamirror-eval`;
  it needs uv, Docker, and a network connection). New container runs of
  CooperBench's tests also need Docker and pull one image per task; `make repro`
  rebuilds their tables from the recorded runs instead.
* Optional: uv for `make figures` (it installs the pinned matplotlib), and the
  GitHub Copilot CLI with AI credits for new pilot sessions (`make pilot`). Apart
  from uv's first download of a pinned package and `eval/setup.sh`, no check needs
  a network connection or a model.

The recorded runs used an Apple M4 (10 cores), macOS 26.5.2, Python 3.9.6, Git
2.54.0, SQLite 3.51.0, PostgreSQL 18.6, and psycopg 3.2.13. CI runs `make check`
(SQLite only) on Ubuntu 24.04 with Python 3.9 and 3.13.

```bash
git clone https://github.com/Liuguanli/rtxn && cd rtxn && git checkout v0.2.3
git archive --format=tar --prefix=rtxn-v0.2.3/ v0.2.3 | shasum -a 256   # or sha256sum; compare with LOG.md
make check     # about 2 minutes: 29 tests, smoke benchmarks, README check, example, stress cases
make pg-start  # a throwaway PostgreSQL server (make pg-stop removes it)
make check-pg  # about 1.5 minutes: the tests, example, and stress cases on PostgreSQL
bash eval/setup.sh  # once, for make repro: the CooperBench and AsynCodeBench checkouts (needs Docker)
make repro     # about 45 minutes: everything below except new LLM sessions and container runs, compared with results/
```

`make repro` re-runs the experiments in `build/repro/`, leaves the committed files
alone, and writes `build/repro/report.md`, which ends with
`**PASS: every count matches.**` if every count matches the committed results.
Timings depend on the machine; the report lists them as ratios and never fails on
them.

## Claims and how to check them

Counts are deterministic except in Benchmark D's time window, in new LLM sessions, and
in new container runs of CooperBench's tests. Times are from the recorded runs.

| Paper | Claim | Command | Expected output | Time |
|---|---|---|---|---:|
| §5.1, Table 2 (top) | Naive Git merges B's stale code cleanly and passes 3 of 5 integration tests; OCC restarts B (10 calls, 32 lines); rtxn repairs it (9 calls, 19 lines) and passes 5 of 5 | `make example` | 27 `[ok]` lines and the mode table; exit code 0 | 9 s |
| §3.1, §4.3, Table 2 (bypass, recovery, phantom) | A force-push or raw `update-ref` of `main` is rejected by the ref guard; writes to tests are denied; a stale or failing commit is refused; a crash before or after the ref CAS is recovered, and recovery is idempotent; a new caller that matches another agent's earlier search (a phantom) triggers a repair | `make example` | the same run: modes `bypass` 8/8, `recovery` 5/5, `phantom` 4/4 | |
| §5.1, Table 2 (bottom) | Successive invalidation, a known-bad repair, and a crash after the ref CAS: bad patches are rejected and `main` does not move; commits return `PAUSED` until `python3 -m rtxn.recover` runs; recovery is idempotent | `make stress` | 37 `[ok]` lines; `results/stress.csv` unchanged (`git diff --exit-code results/stress.csv`) | 13 s |
| §4.3 | A commit validates with the hidden tests of a publication that has moved `main` but is not yet finalized | `python3 -B -m unittest tests.test_coordinator -v` | `OK`; the test prints no trace unless it fails | 1 s |
| §4.2 | The fixed profile: the operator fixes identity and task; the ten tools; protected paths denied; a failing commit leaves `main` | `python3 -B -m unittest tests.test_mcp -v` | `Ran 3 tests ... OK` | 3 s |
| §4.4 | The delta check notifies exactly the transactions that the full check does | `python3 -B -m unittest tests.test_deps -v` | `OK` (random histories) | 4 s |
| §4.4 | SQLite and PostgreSQL share one schema: on PostgreSQL the tests and the code example pass, and the stress cases give SQLite's results | `make check-pg` | `check-pg: stress results identical to results/stress.csv (SQLite)` | 1.4 min |
| §5.2, Figure 4 (a, b) | The delta check stays at 12 to 15 ms from 1k to 64k files and takes 76 ms with 10,000 active transactions; both checks notify the same 1, 6, 66, and 687 transactions | `make repro` (or `make bench-overhead`) | counts match exactly; times vary by machine | 2.8 min |
| §5.2, Figure 4 (c, d) | 1 to 64 agent processes on each store: throughput rises from about 50 to about 190 tool calls/s and flattens above 16 processes; at 64, calls wait for the write lock 37% (SQLite) and 73% (PostgreSQL) of their time | `make repro` (or `make bench-scale`) | `results/scale.csv`; the report lists every column as a ratio, since speed sets the counts in the 8-s window | 9 min |
| §5.3, Figure 5 (a–e) | 648 runs of six strategies: every strategy except naive Git produces the serial result; naive Git fails exactly the true dependencies; rtxn and commit-time repair never restart | `make repro` (or `make bench-workload`) | `648 runs, 0 violation(s)`; the `workload_*.csv` counts match exactly | 32 min |
| §5.3, Figure 5 (f–j) | From 1 to 16 dependent files per consumer, CTR's repair calls grow from 11 to 70 and rtxn's from 8 to 32, and CTR's share of rtxn's saving over OCC falls from 95% to 15%; rtxn needs up to 22% fewer calls and 39% fewer rounds than CTR when providers publish early | the same run | `workload_deps.csv`, `workload_grid.csv`, `workload_breakdown.csv` match exactly | |
| §5.4, Table 3 | 21 of 21 pair runs published correct code; all 309 tool calls in the 43 sessions were gateway calls; the bypass session left `main` at S0 | `make pilot-summary` | `results/pilot*.csv` and `results/pilot_traces.md` unchanged; `problems` is `none` in every row of `results/pilot_runs.csv` | 0.1 s |
| §5.4, Limitations | Of CooperBench's 652 gold-patch pairs, 499 conflict textually and 6 were never merged by CooperBench's checker (they conflict too; next row); the 147 that merge cleanly all edit a common file (130 a code file) | `python3 -B -m bench.cooperbench_static` | `results/cooperbench_pairs.csv` and `results/cooperbench_summary.csv` unchanged: `pairs_textual` 499, `pairs_unverified` 6, `pairs_samefile` 147, `clean_sharing_code_file` 130 | 0.1 s |
| §5.4, Limitations | Of the 153 pairs that CooperBench's report calls conflict-free, 6 conflict textually (react_hook_form task 85) and 147 merge cleanly; in 9 of the 147, a feature's tests that pass with its gold patch alone fail on the merge, also when rerun; in the other 138 both features' tests pass. All 98 features' tests fail on the base commit and pass with their gold patch | `python3 -B -m bench.cooperbench_gold --from-log` (new runs: the same without `--from-log`; needs Docker) | `results/cooperbench_gold_*.csv` unchanged: `pairs_merged_cleanly` 147, `pairs_merge_conflict` 6, `pairs_semantic_conflict` 9, `pairs_compatible` 138, `pairs_flaky` 0, `features_ok` 98 | 0.1 s (new runs: 55 min) |
| §5.4, Limitations | 40 of the 44 dependency points annotated in AsynCodeBench's 15 pilot tasks join a producer and a consumer that edit disjoint files | `python3 -B -m bench.asyncodebench_static` | `results/asyncodebench_*.csv` unchanged: `dependencies` 44, `dependencies_disjoint_files` 40 | 0.03 s |

`make bench-overhead`, `make bench-workload`, `make bench-scale`, `make stress`, and
`make pilot-summary` overwrite files in `results/`. Prefer `make repro`; otherwise
use `git diff` to compare and `git checkout results/` to restore.
[`README.md`](README.md#results) shows the tables generated from `results/`.

## The fixed agent profile

The pilot's agents ran with one identity and permission profile (paper §4.2),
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

* The code example, the stress cases, and Benchmarks A to D use scripted agents;
  their call counts are those of the scripts.
* Benchmark D runs on one machine, with agents that never pause to think. Every
  metadata write takes one store-wide lock, which dominates at 64 processes, and
  we did not profile the plateau above 16 processes. Its rates count tool calls:
  at 64 processes the median window holds no whole transaction, so they are not a
  measured capacity for transactions or for LLM agents.
* The pilot covers one model, one harness, one task, and a forced schedule, with
  three runs per cell. It shows feasibility, not cost differences.
* The passes over CooperBench and AsynCodeBench use no model. They describe the
  benchmarks and run CooperBench's tests on its gold patches; they do not measure
  rtxn or any other strategy with LLM agents on these benchmarks, which
  [`eval/`](eval/) prepares but has not run.
* All processes run as one operating-system user. The profile above restricts what
  the agent can call; a deployment would also run the gateway and the coordinator
  under a separate account.
* Passing the trusted tests approximates correctness; it does not guarantee it.

## License

[MIT](LICENSE).
