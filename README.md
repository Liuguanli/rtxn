# rtxn: reactive transactions for concurrent coding agents

Research artifact for the paper *Beyond Abort and Retry: Database-Enforced Reactive
Transactions for Collaborative AI Agents* (VLDB, Scalable Data Science track; in
preparation).

rtxn puts a trusted gateway and a SQLite transaction manager between coding agents
and a shared Git repository. Each agent works on an MVCC snapshot (a Git commit) in a
private worktree, and the gateway records what the agent reads and searches. When
another agent publishes, rtxn finds the transactions whose observations changed and
notifies them with the delta, so they can repair and revalidate instead of aborting.
Only a coordinator publishes changes. It runs OCC validation and trusted tests, then
updates the branch with a Git ref compare-and-swap.

> **Status.** The running example, the stress cases, and Benchmarks A to C use
> *scripted* agents (deterministic stand-ins for LLM agents), so their counts are
> exact and reproducible. The paper's Section 5.4 adds a small pilot with LLM agents
> (Claude Haiku 4.5 in the GitHub Copilot CLI): 21 runs and one bypass session,
> recorded in [`logs/pilot/`](logs/pilot/). A larger LLM-agent study on
> AsynCodeBench and CooperBench is prepared in [`eval/`](eval/) but has not been run.
> [`ARTIFACT.md`](ARTIFACT.md) maps each claim of the paper to the command that
> checks it.

## Contents

| Path | What it is |
|---|---|
| [`rtxn/`](rtxn/) | The prototype: tool gateway, SQLite store (7 tables), dependency checks, commit coordinator, validator, Git environment with a ref guard, MCP server (10 tools), and agent configuration. See [components](rtxn/README.md#components). |
| [`example/`](example/) | The paper's running example in six modes (27 checked outcomes) and three stress cases (37 checks), with hidden acceptance tests (paper Table 2) |
| [`bench/`](bench/) | Benchmarks A and B (overhead of the layer) and C (coordination strategies) |
| [`pilot/`](pilot/) | The LLM pilot (paper Section 5.4, Table 3): tasks, hidden tests, scheduling proxy, runner, and summarizer |
| [`results/`](results/) | The CSV files behind paper Figures 4 and 5, the stress rows of Table 2, Table 3, and the tables below. The paper's plots read copies of these files. |
| [`agent/SKILL.md`](agent/SKILL.md) | The skill given to agents |
| [`tests/`](tests/) | Unit and end-to-end tests (standard-library `unittest`) |
| [`eval/`](eval/) | Setup of a larger LLM-agent study on AsynCodeBench and CooperBench (prepared, not run) |
| [`scripts/`](scripts/) | Run logging, figure and README generation, reproduction check, sync with the paper, and `gate_race.py`, which reruns a publication race with the commit coordinator before and after its fix |
| [`figures/`](figures/) | Figures generated from `results/`; `manifest.json` holds their checksums |
| [`logs/`](logs/) | Machine-readable record of every recorded run, and the pilot's raw session logs (`logs/pilot/`) |
| [`ARTIFACT.md`](ARTIFACT.md) | For reviewers: the paper's claims, the commands that check them, and their expected output |
| [`LOG.md`](LOG.md) | Research log: what was run and decided, when, and why |
| [`LICENSE`](LICENSE) | MIT License |

## Quick start

Requirements: Python >= 3.9 and Git >= 2.28 (the prototype uses only the standard
library), `make`, and `rsync` for `make repro`. [uv](https://docs.astral.sh/uv/) is
needed only by `make figures`; it installs the pinned matplotlib in a cached
environment.

```bash
make test     # unit and end-to-end tests
make example  # the running example: six modes, 27 checks; exit code 1 on any failure
make stress   # three stress cases, 37 checks; writes results/stress.csv
make check    # what CI runs: tests, smoke benchmarks, README/figure check, example, stress cases
make help     # all targets
```

## Reproducing the paper's results

| Experiment | Paper | Command | Time | Writes |
|---|---|---|---:|---|
| Running example: naive Git, OCC, rtxn, bypass attempts, crash recovery, phantom | Section 5.1, Table 2 (top) | `make example` | 9 s | nothing (checks 27 outcomes) |
| Stress cases: successive invalidation, a wrong repair, crash after the ref CAS | Section 5.1, Table 2 (bottom) | `make stress` | 13 s | `results/stress.csv` (checks 37 outcomes) |
| Benchmarks A and B: overhead and scalability of the layer | Section 5.2, Figure 4 | `make bench-overhead` | 2.7 min | `results/overhead_*.csv`, `machine.csv` |
| Benchmark C: six coordination strategies, 288 runs | Section 5.3, Figure 5 | `make bench-workload` | 13.9 min | `results/workload_*.csv` |
| LLM pilot: tables from the recorded sessions | Section 5.4, Table 3 | `make pilot-summary` | 0.1 s | `results/pilot.csv`, `pilot_runs.csv`, `pilot_traces.md` |
| LLM pilot: new sessions (needs the Copilot CLI; costs AI credits) | Section 5.4 | `make pilot PILOT=all` | 14 min | `logs/pilot/<run>/` |
| All of the above except new pilot sessions, in a scratch copy, compared with the committed results | | `make repro` | 15–17 min | `build/repro/`, verdict in `build/repro/report.md` |

Times are from recorded runs on an Apple M4 (10 cores), with Benchmark C using 4
worker processes (`JOBS=4`); `make check` takes about 1.5 minutes.

`make bench-*`, `make stress`, and `make pilot-summary` overwrite the committed
results; run `make figures` afterwards to regenerate the figures and the tables
below. `make pilot` skips runs already recorded in `logs/pilot/` (`--force` re-runs
and overwrites them); LLM sessions are not deterministic, so new sessions do not
repeat the recorded counts. `make repro` leaves the committed files alone. It copies
the code (`rtxn/`, `bench/`, `example/`, `agent/`, `pilot/`) and the recorded pilot
sessions to `build/repro/`, re-runs everything there except new pilot sessions, and
compares the new CSV files with `results/`. Every count must match exactly: tool
calls, rounds, aborts, notifications, examined transactions, correct tasks, the
stress cases' outcomes, and the pilot's counts derived from its logs. Timings depend
on the machine, so they are reported as ratios and never fail the check.

Last full reproduction: 2026-11-03 at `e2317ba`, **PASS** (every count matched,
including all 288 Benchmark C runs, the stress cases, and the summaries of the 22
pilot sessions; see [`LOG.md`](LOG.md)).

## Results

<!-- results:begin -->
<!-- generated by scripts/update_readme.py from results/; do not edit -->

Measured on Apple M4 (10 cores), macOS-26.5.2-arm64-arm-64bit, Python 3.9.6, Git 2.54.0, SQLite 3.51.0. Timings depend on the machine; counts (tool calls, rounds, aborts, notifications, examined transactions) are deterministic, except in the LLM pilot.

### Stress cases (`make stress`, paper §5.1, Table 2 bottom)

The scripted agents of the running example, with one adverse condition per case. Calls, lines, repairs, commit outcomes, and aborts are agent B's, including discarded work; validator runs count the independent validation runs triggered by any agent's commit; tests are the acceptance tests that pass on the final `main`.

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

### Overhead of the transaction layer (Benchmarks A and B, paper §5.2, Fig. 4)

![Benchmarks A and B: latency of each operation versus repository size, and time to find the affected transactions versus active transactions](figures/overhead.png)

Benchmark A: one transaction (begin, 50 reads, 2 searches, 2 writes, commit) on a synthetic repository; median latency in ms of 5 runs. The dependency checks are against a publication that rewrites 10 files.

| files | begin | read | search | write | full check | delta check | commit | validation (share of commit) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1k | 78 | 9.9 | 8.9 | 10 | 25 | 11 | 490 | 373 (76%) |
| 4k | 238 | 11 | 17 | 11 | 42 | 11 | 991 | 869 (88%) |
| 16k | 959 | 10 | 47 | 12 | 104 | 12 | 3,093 | 2,951 (95%) |
| 64k | 4,050 | 10 | 167 | 12 | 428 | 14 | 11,702 | 11,509 (98%) |

Benchmark B: time to find the transactions affected by a 10-file publication on a 4k-file repository; median of 3 runs.

| active transactions | full check (ms) | delta check (ms) | speed-up | transactions examined (full / delta) | notified |
|---:|---:|---:|---:|---:|---:|
| 10 | 167 | 13 | 13× | 10 / 1 | 1 |
| 100 | 873 | 15 | 57× | 100 / 6 | 6 |
| 1k | 909 | 20 | 44× | 1,000 / 66 | 66 |
| 10k | 1,102 | 75 | 15× | 10,000 / 687 | 687 |

* With 10,000 active transactions, the delta check takes 75 ms instead of 1,102 ms (15× faster); the benchmark asserts that both strategies notify the same 687 transactions.
* From 1k to 64k files, the delta check stays at 11–14 ms and reads at 9.9–11 ms, while the full check grows from 25 to 428 ms. Validation is 76–98% of a commit.

### Coordination strategies (Benchmark C, paper §5.3, Fig. 5)

![Benchmark C: correct tasks, wasted calls, and makespan of six coordination strategies](figures/workload.png)

Default configuration: N = 8 agents, p_true = 0.5, p_false = 0, timing factor 1; mean of 3 seeds. Makespan is in rounds (one tool call per agent per round); for serial execution it is the total number of calls.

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
* Commit-time repair keeps the patch and repairs it only when commit reports a stale read. It already obtains at least 90% of rtxn's call savings over MVCC+OCC in every configuration; rtxn's early notification saves at most 2.6% of the calls, 12 repair calls, and 2 rounds of makespan on top of it.

Outcome checker (`bench.workload.check`, re-run on `workload_raw.csv` by this script): **288 runs, 0 violation(s)**. It requires that every strategy except naive Git produce the serial result and pass all hidden acceptance tests, that naive Git fail exactly the consumers with true dependencies, and that rtxn and commit-time repair never restart a transaction and judge the relevance of every notification correctly.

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
  checker on all 288 runs.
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

* The running example, the stress cases, and Benchmarks A to C use scripted
  agents, so their tool-call counts are those of the scripts, not of LLM agents.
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
