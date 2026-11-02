# The `rtxn` package

Reactive agent transactions over Git + SQLite. The package uses only the Python
standard library and the `git` command-line tool (Git >= 2.28).

## Components

* `gateway.py` – the trusted tool gateway (begin/read/search/write/edit/notifications/refresh/commit/abort/status); records read, predicate and write sets; agents write only to private worktrees.
* `mcp_server.py` – the MCP (stdio) front end of the gateway, one server process per agent; it answers both the legacy `initialize` handshake and 2026-07-28 requests with per-request `_meta`.
* `store.py` – SQLite schema for transactions, read/predicate/write sets, notifications, publication intents, and an event log.
* `deps.py` – value-based validation of observed blob ids and search results. The default `delta` strategy inspects only `diff(snapshot, commit)` and finds affected transactions through path indexes; `full` re-reads the whole tree and is kept as a reference (`tests/test_deps.py` checks that both agree on random histories).
* `coordinator.py` – the only publisher: OCC validation, independent validation, a VALIDATED intent, then a Git ref compare-and-swap (`git update-ref ref new old`), notification of dependents, and crash recovery.
* `validator.py` – runs the visible tests plus hidden per-task acceptance tests (for the running example, [`example/acceptance/`](../example/acceptance/)) on the exact candidate commit.
* `env.py` – bootstraps the protected bare repository with a `reference-transaction` hook that rejects any branch update without a matching VALIDATED intent.
* `gitstore.py` – a thin, deterministic wrapper around Git plumbing commands.
* `agent_config.py` – writes the per-agent MCP configuration, permission/sandbox settings, and skill (below).

## Connecting a coding agent (MCP + skill + settings)

An existing coding agent needs no code change: it reaches the gateway as an MCP
server with ten tools (`begin`, `read`, `search`, `write`, `edit`,
`notifications`, `refresh`, `commit`, `abort`, `status`). The operator fixes the agent's
identity and task on the server's command line, so the agent cannot act as
another agent.

```bash
python3 -B -m rtxn.agent_config --root ENV --agent B --task b   # run from the repository root
# writes ENV/agents/B/{mcp.json, settings.json, .claude/skills/rtxn-shared-repo/SKILL.md}
cd ENV/agents/B && claude -p "<task>" --mcp-config mcp.json --strict-mcp-config --settings settings.json
```

* `mcp.json` starts `python3 -B -m rtxn.mcp_server --root ENV --agent B --task b`.
* [`agent/SKILL.md`](../agent/SKILL.md) (copied into the agent's project skills)
  tells the agent to inspect only through `read`/`search` (recorded), to react to the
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
hook also checks. `tests/test_mcp.py` drives the reactive scenario through two
real server processes, checks the boundary over MCP, and starts a server from a
generated `mcp.json`. No LLM agent is run in this repository; the planned
LLM-agent study (paper, Section 5.4) is prepared, but not run, in
[`eval/`](../eval/).

## Scope and limitations

The agents are scripted stand-ins for LLM agents, so the call and line counts in
the summary of `python3 -m example` are illustrative, not measurements. There the
agents run in-process; with the MCP front end each agent talks to its own server
process. Operating-system isolation is still emulated: the servers run as the
invoking user, so a deployment would run the gateway and coordinator under a
separate account (or behind an HTTP transport) that alone can write the protected
repository and the metadata database; the ref guard is defense in depth.
Dependency tracking covers observations made through `read` and `search`; code
the agent runs in its workspace can observe files without a record, and such
dependencies are caught only by commit-time validation. Dependencies are tracked
at file and search granularity. Passing the trusted tests approximates
correctness; it does not guarantee it.
