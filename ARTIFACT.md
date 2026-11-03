# Artifact guide

This repository holds the code, results, and logs behind Section 5 of *Beyond Abort
and Retry: Database-Enforced Reactive Transactions for Collaborative AI Agents*. The
version that the paper reports is the tag `v0.1.0`. [`LOG.md`](LOG.md) records the
tag's commit id and the SHA-256 of its source archive; a file cannot contain its own
hash.

## Requirements

* macOS or Linux with Python >= 3.9, Git >= 2.28, `make`, and `rsync` (for
  `make repro`). The prototype uses only the Python standard library.
* Optional: [uv](https://docs.astral.sh/uv/) for `make figures` (it installs the
  pinned matplotlib), and the GitHub Copilot CLI with AI credits for new pilot
  sessions (`make pilot`). No other check needs a network connection or a model.

The recorded runs used an Apple M4 (10 cores), macOS 26.5.2, Python 3.9.6, Git
2.54.0, and SQLite 3.51.0. CI runs `make check` on Ubuntu 24.04 with Python 3.9 and
3.13.

```bash
git clone https://github.com/Liuguanli/rtxn && cd rtxn && git checkout v0.1.0
git archive --format=tar --prefix=rtxn-v0.1.0/ v0.1.0 | shasum -a 256   # or sha256sum; compare with LOG.md
make check    # about 1.5 minutes: 17 tests, smoke benchmarks, README check, example, stress cases
make repro    # 15 to 17 minutes: everything below except new LLM sessions, compared with results/
```

`make repro` re-runs the experiments in `build/repro/`, leaves the committed files
alone, and writes `build/repro/report.md`, which ends with
`**PASS: every count matches.**` if every count matches the committed results.
Timings depend on the machine; the report lists them as ratios and never fails on
them.

## Claims and how to check them

Counts are deterministic except in new LLM sessions. Times are from the recorded runs.

| Paper | Claim | Command | Expected output | Time |
|---|---|---|---|---:|
| §5.1, Table 2 (top) | Naive Git merges B's stale code cleanly and passes 3 of 5 integration tests; OCC restarts B (10 calls, 32 lines); rtxn repairs it (9 calls, 19 lines) and passes 5 of 5 | `make example` | 27 `[ok]` lines and the mode table; exit code 0 | 9 s |
| §3.1, §4.3, Table 2 (bypass, recovery, phantom) | A force-push or raw `update-ref` of `main` is rejected by the ref guard; writes to tests are denied; a stale or failing commit is refused; a crash before or after the ref CAS is recovered, and recovery is idempotent; a new caller that matches another agent's earlier search (a phantom) triggers a repair | `make example` | the same run: modes `bypass` 8/8, `recovery` 5/5, `phantom` 4/4 | |
| §5.1, Table 2 (bottom) | Successive invalidation, a known-bad repair, and a crash after the ref CAS: bad patches are rejected and `main` does not move; commits return `PAUSED` until `python3 -m rtxn.recover` runs; recovery is idempotent | `make stress` | 37 `[ok]` lines; `results/stress.csv` unchanged (`git diff --exit-code results/stress.csv`) | 13 s |
| §4.3 | A commit validates with the hidden tests of a publication that has moved `main` but is not yet finalized | `python3 -B -m unittest tests.test_coordinator -v` | `OK`; the test prints no trace unless it fails | 1 s |
| §4.2 | The fixed profile: the operator fixes identity and task; the ten tools; protected paths denied; a failing commit leaves `main` | `python3 -B -m unittest tests.test_mcp -v` | `Ran 3 tests ... OK` | 3 s |
| §4.4 | The delta check notifies exactly the transactions that the full check does | `python3 -B -m unittest tests.test_deps -v` | `OK` (random histories) | 4 s |
| §5.2, Figure 4 | The delta check stays under 15 ms from 1k to 64k files and takes 75 ms with 10,000 active transactions; both checks notify the same 1, 6, 66, and 687 transactions | `make repro` (or `make bench-overhead`) | counts match exactly; times vary by machine | 2.7 min |
| §5.3, Figure 5 | 288 runs of six strategies: every strategy except naive Git produces the serial result; naive Git fails exactly the true dependencies; rtxn and commit-time repair never restart | `make repro` (or `make bench-workload`) | `288 runs, 0 violation(s)` | 14 min |
| §5.4, Table 3 | 21 of 21 pair runs published correct code; all 309 tool calls in the 43 sessions were gateway calls; the bypass session left `main` at S0 | `make pilot-summary` | `results/pilot*.csv` and `results/pilot_traces.md` unchanged; `problems` is `none` in every row of `results/pilot_runs.csv` | 0.1 s |

`make bench-overhead`, `make bench-workload`, `make stress`, and `make pilot-summary`
overwrite files in `results/`. Prefer `make repro`; otherwise use `git diff` to
compare and `git checkout results/` to restore. [`README.md`](README.md#results)
shows the tables generated from `results/`.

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

* The running example, the stress cases, and Benchmarks A to C use scripted agents;
  their call counts are those of the scripts.
* The pilot covers one model, one harness, one task, and a forced schedule, with
  three runs per cell. It shows feasibility, not cost differences.
* All processes run as one operating-system user. The profile above restricts what
  the agent can call; a deployment would also run the gateway and the coordinator
  under a separate account.
* Passing the trusted tests approximates correctness; it does not guarantee it.

## License

[MIT](LICENSE).
