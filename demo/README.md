# Reactive agent transactions over Git + SQLite (proof of concept)

A minimal, deterministic demo of the paper's running example: two coding agents
start from Git snapshot S0; agent A changes `get_user(id)` to
`get_user(id, tenant_id)` and publishes S1, while agent B builds `service.py` on the
old signature.

Requirements: Python >= 3.9 (standard library only, `sqlite3` included) and
Git >= 2.28 (for the `reference-transaction` hook). Nothing is installed.

```bash
python3 -B demo/run_demo.py all            # all six modes; exit code 1 if any check fails
python3 -B demo/run_demo.py reactive       # a single mode
python3 -B demo/run_demo.py all --workdir /tmp/rtxn   # keep repos and txn.db for inspection
python3 -B -m unittest discover -s demo -p 'test_demo*.py'
```

| Mode | What it shows | Expected outcome |
|---|---|---|
| `naive` | Git worktrees + late three-way merge | Both branches pass their own tests and merge cleanly, but integration fails 2/5 (`TypeError: get_user() missing ... 'tenant_id'`) |
| `occ` | MVCC snapshots + OCC validation | B's commit is `ABORTED` (stale read of `users.py`); B restarts at S1 and publishes S2 (5/5) |
| `reactive` | Ours: OCC + notification + repair | A's commit notifies B; B receives the S0->S1 delta, keeps `formatting.py`, edits two lines of `service.py`, revalidates, publishes S2 (5/5) |
| `bypass` | Enforcement boundary | Force-push and raw `update-ref` rejected by the ref guard; writing `tests/` denied; commit ignoring the notification refused (`STALE`); unrepaired commit rejected by validation; main unchanged until the repaired commit |
| `recovery` | Crashes around the atomic publication point | Crash before the ref CAS: recovery redoes it. Crash after the CAS: metadata rolled forward. Recovery is idempotent |
| `phantom` | Predicate (search) dependency | B publishes a new caller first; A's earlier `search("get_user(")` result is stale; A migrates the new caller and publishes |

## Benchmarks (paper, Section 5)

Run inside `demo/`. Each command regenerates the CSV files in `results/` that the
paper's plots read directly (`results/machine.csv` records the machine).

| Command | Paper | Writes |
|---|---|---|
| `python3 -B run_demo.py all` | Table 2 (Section 5.1) | nothing; checks 27 expected outcomes |
| `python3 -B -m bench.overhead` | Figure 5 (Benchmarks A and B) | `overhead_repo_size.csv`, `overhead_fanout.csv`, their `_raw` files, `machine.csv` |
| `python3 -B -m bench.workload --seeds 3 --jobs 4` | Figure 6 (Benchmark C) | `workload_{conflict,agents,timing,false}.csv`, `workload_raw.csv` |

* Benchmark A: one transaction on synthetic repositories of 1k to 64k files
  (latency of every tool; full vs. delta dependency check). Benchmark B: 10 to
  10,000 active transactions on 4k files, one 10-file publication. Medians of
  five (A) or three (B) repetitions; both strategies must find the same stale
  dependencies.
* Benchmark C: N scripted agents under five strategies (`serial`, `naive`,
  `occ`, `notify`, `reactive`), sweeping the share of true and false
  dependencies, the number of agents, and update timing: 16 configurations x 3
  seeds x 5 strategies = 240 runs. A checker verifies every run (the code on
  `main` equals the serial result, hidden acceptance tests pass, `naive` fails
  exactly the true dependencies, `reactive` never restarts) and the command
  exits with 1 on any violation.
* `--quick` is a smoke test: `bench.overhead --quick` writes separate
  `*_quick.csv` files, and `bench.workload --quick` runs one small
  configuration and writes nothing.

Timings depend on the machine; tool-call counts and rounds do not.

## Components (`rtxn/`)

* `gateway.py` – the trusted tool gateway (begin/read/search/write/edit/notifications/refresh/commit/abort/status); records read, predicate and write sets; agents write only to private worktrees.
* `mcp_server.py` – the MCP (stdio) front end of the gateway, one server process per agent; it answers both the legacy `initialize` handshake and 2026-07-28 requests with per-request `_meta`.
* `store.py` – SQLite schema for transactions, read/predicate/write sets, notifications, publication intents, and an event log.
* `deps.py` – value-based validation of observed blob ids and search results. The default `delta` strategy inspects only `diff(snapshot, commit)` and finds affected transactions through path indexes; `full` re-reads the whole tree and is kept as a reference (`test_demo_deps.py` checks that both agree on random histories).
* `coordinator.py` – the only publisher: OCC validation, independent validation, a VALIDATED intent, then a Git ref compare-and-swap (`git update-ref ref new old`), notification of dependents, and crash recovery.
* `validator.py` – runs the visible tests plus hidden per-task acceptance tests (`acceptance/`) on the exact candidate commit.
* `env.py` – bootstraps the protected bare repository with a `reference-transaction` hook that rejects any branch update without a matching VALIDATED intent.
* `agent_config.py` – writes the per-agent MCP configuration, permission/sandbox settings, and skill (below).

## Connecting a coding agent (MCP + skill + settings)

An existing coding agent needs no code change: it reaches the gateway as an MCP
server with ten tools (`begin`, `read`, `search`, `write`, `edit`,
`notifications`, `refresh`, `commit`, `abort`, `status`). The operator fixes the agent's
identity and task on the server's command line, so the agent cannot act as
another agent.

```bash
python3 -B -m rtxn.agent_config --root ENV --agent B --task b   # run inside demo/
# writes ENV/agents/B/{mcp.json, settings.json, .claude/skills/rtxn-shared-repo/SKILL.md}
cd ENV/agents/B && claude -p "<task>" --mcp-config mcp.json --strict-mcp-config --settings settings.json
```

* `mcp.json` starts `python3 -B -m rtxn.mcp_server --root ENV --agent B --task b`.
* `agent/SKILL.md` (copied into the agent's project skills) tells the agent to
  inspect only through `read`/`search` (recorded), to react to the
  `[rtxn] N pending notification(s)` footer or a `STALE` commit with
  `notifications` → `refresh` → repair → `commit`, and to fix code rather than
  tests after `REJECTED`. Its `allowed-tools: mcp__rtxn__*` pre-approves the tools.
* `settings.json` removes the built-in editors (`Edit`, `Write`,
  `NotebookEdit`), denies built-in reads of the environment and of the hidden
  acceptance tests, and enables the sandbox for shell commands with no writes to
  the environment or the trusted code, no reads of the acceptance tests,
  `allowUnsandboxedCommands: false`, and `failIfUnavailable: true`.

These files are the cooperation layer: they steer the agent to the transaction
tools and close the obvious side doors. Integrity of `main` does not depend on
them. Only writes recorded by the gateway, from a transaction whose recorded
reads are current, validated by trusted tests on the exact candidate commit, are
published, and only by the coordinator through a ref compare-and-swap that the
hook also checks. `test_demo_mcp.py` drives the reactive scenario through two
real server processes, checks the boundary over MCP, and starts a server from a
generated `mcp.json`. No LLM agent is run in this repository; the planned
LLM-agent study (paper, Section 5.4) is prepared, but not run, in `../eval`.

## Scope and limitations

The agents are scripted stand-ins for LLM agents, so the call and line counts in
the summary are illustrative, not measurements. In `run_demo.py` the agents run
in-process; with the MCP front end each agent talks to its own server process.
Operating-system isolation is still emulated: the servers run as the invoking
user, so a deployment would run the gateway and coordinator under a separate
account (or behind an HTTP transport) that alone can write the protected
repository and the metadata database; the ref guard is defense in depth.
Dependency tracking covers observations made through `read` and `search`; code
the agent runs in its workspace can observe files without a record, and such
dependencies are caught only by commit-time validation. Dependencies are tracked
at file and search granularity. Passing the trusted tests approximates
correctness; it does not guarantee it.
