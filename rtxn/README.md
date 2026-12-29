# The `rtxn` package

Reactive agent transactions over Git and SQLite or PostgreSQL. The package uses
only the Python standard library and the `git` command-line tool (Git >= 2.28);
the PostgreSQL store also needs psycopg 3.

## Components

* `cli.py` – unified `rtxn` command-line entrypoint (`status`, `gc`, `pause`, `resume`, `finish`, `install`, and passive Copilot/Codex lifecycle `hook` events), including `PAUSED` session preservation across `sessionEnd` / `sessionStart(source='resume')`.
* `substrate.py` – pluggable `WorkspaceSubstrate` data-plane abstraction (`scan()`, `get_text()`, `gc_blobs()`): auto-selects `GitSubstrate` inside Git repositories/worktrees, falls back zero-pollution to `FilesystemSubstrate` (`~/.rtxn/workspaces/` with compressed content-addressed text snapshots and stat caching) on plain non-Git folders, and supports custom backends via `register_substrate_driver()`.
* `projections.py` – deterministic sub-file projections (`py:<symbol>` AST slices and `csv:<key>` row slices) evaluating $\pi_i(v_i) = \pi_i(v_i')$ with conservative fallback to whole-file comparison.
* `gateway.py` – the trusted tool gateway (begin/read/search/write/edit/notifications/refresh/commit/abort/status); records read, predicate and write sets; agents write only to private worktrees.
* `mcp_server.py` – the MCP (stdio) front end of the gateway, one server process per agent; it answers both the legacy `initialize` handshake and 2026-07-28 requests with per-request `_meta`.
* `hooks.py` – attaches a native agent to a private worktree. `start` and `prompt` check open tasks and pinned notes. `post` records reads and edits before refreshing the worktree. `stop` commits and blocks the stop unless the commit is published.
* `notes.py` – persistent note holders (`state='NOTE'` in `txn`, e.g. `AGENTS.md` or `CLAUDE.md`). Direct inputs stay pinned across `rtxn.gc`. A change queues a direct notice. Inspection follows the registered links to downstream notes, including on session start and the next prompt.
* `shared.py` – the same for agents that share one directory instead of private worktrees: writes are found by a directory scan and attributed to the agent whose hook sees them first, a change to a file another agent saw is notified to it at once, and an agent may stop only after it has been shown every such change and the checks pass on a snapshot of the directory. There is no isolation: unfinished work is visible to the others, and nothing is published atomically.
* `store.py` – SQLite schema for transactions, read/predicate/write sets, notifications, publication intents, and an event log. Write transactions run one at a time (`BEGIN IMMEDIATE`, WAL mode).
* `pgstore.py` – the same schema and statements on PostgreSQL, used when `RTXN_STORE` holds a `postgresql://` URL: each new environment gets its own schema, and a transaction-scoped advisory lock keyed by that schema serializes write transactions as `BEGIN IMMEDIATE` does. `make check-pg` runs the tests, the code example, and the stress cases on it.
* `deps.py` – value-based validation of observed blob ids and search results. The default `delta` strategy inspects only `diff(snapshot, commit)` and finds affected transactions through path indexes; `full` re-reads the whole tree and is kept as a reference (`tests/test_deps.py` checks that both agree on random histories).
* `coordinator.py` – the only publisher: OCC validation, independent validation, a VALIDATED intent, then a Git ref compare-and-swap (`git update-ref ref new old`), notification of dependents, and crash recovery. Its mode sets what a stale dependency does: `reactive` (ours) notifies the agent as soon as a commit makes its reads stale; `ctr` (commit-time repair, a baseline) lets the agent keep its patch and tells it only when its commit returns `STALE`; `occ` (a baseline) aborts the transaction. A file lock serializes intent, CAS, and finalize across server processes. A commit also reads `main` and the committed tasks under this lock, validates its candidate with the hidden tests of its own task and of every committed task, and validates again if either has changed by the time it publishes, so it cannot miss the tests of a publication that has moved `main` but is not yet finalized (`tests/test_coordinator.py` forces this interleaving). After a crash, commits return `PAUSED` until recovery has reconciled every VALIDATED intent with the ref.
* `recover.py` – operator recovery after a crash (`python3 -m rtxn.recover --root ENV`): rolls each unresolved intent forward if the ref already moved, redoes the CAS if it did not, and otherwise sends the transaction back to repair. Every MCP server also runs it at start-up.
* `validator.py` – runs the visible tests plus hidden per-task acceptance tests (for the code example, [`example/acceptance/`](../example/acceptance/)) on the exact candidate commit.
* `env.py` – bootstraps the protected bare repository with a `reference-transaction` hook that rejects any branch update without a matching VALIDATED intent.
* `gitstore.py` – a thin, deterministic wrapper around Git plumbing commands.
* `agent_config.py` – writes the per-agent MCP configuration, permission/sandbox settings, and skill (below).

## One transaction, step by step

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
`event_log` (see [`gc.py`](gc.py)).

## Following a change through registered views

In a protected `env`, declare ordinary output paths **before** the task starts.
The application names the outputs, not which inputs they depend on:

```python
from rtxn.coordinator import REACTIVE, Coordinator
from rtxn.gateway import Session

editor = Session(env, Coordinator(env, REACTIVE), "C")
editor.begin("report", views=("conclusion.tex",))
btree, index = map(int, editor.read("results.csv").strip().split(","))
editor.write("conclusion.tex", f"Speedup: {btree / index:.1f}x")
outcome = editor.commit()
```

This example expects a single data row such as `273,210` and a trusted
`report` acceptance test. A declaration in `txn.view_paths` survives reopening
the session. Writing or capturing a declared output takes the same observation
snapshot as a standard note. Only staged outputs become holders, not abandoned
drafts. An OCC retry of the same task inherits the declaration, including after
reconnection. Supply `views=()` to start without it. Changing the draft during
validation rejects the candidate. The intent then freezes the gateway records
until publication or recovery. As part of finalization, one database transaction records publication,
assigns the pins and queues notices. No later protected publication can slip
between those steps. Git itself can expose the new ref earlier. If the
coordinator stops after intent creation or CAS, recovery finishes the same
handoff before another publication proceeds. This is **not** atomic visibility
to an independent Git reader. `CheckedOutput` is a separate, incompatible mode.

For existing documents the trusted application can also register direct
inputs explicitly. For example, if all three artifacts are verified at `base`:

```python
from rtxn import notes

notes.record_note(env, "conclusion.tex", ["results.csv"], snapshot=base)
notes.record_note(env, "abstract.tex", ["conclusion.tex"], snapshot=base)
notes.record_note(env, "slides.md", ["abstract.tex"], snapshot=base)
```

Use the full Git commit ID at which the caller verifies this revision of the
artifact, not a moving branch name. With no `snapshot`, a late registration
uses the last first-parent change to the output (a seed or a managed C1
publication), not the current head. An existing holder also records a staged
rewrite that leaves the bytes unchanged. The system cannot infer provenance after a refresh,
a checked publication or an unknown writer. A file that does not exist yet
can still be pre-registered. Historical registration compares the pins with
the current head and queues outstanding differences in the same database
transaction. It does not reconstruct every intermediate update. Resolve pending
intents first. Re-registering against a newer `snapshot` is an explicit
attestation, not a way to infer an agent's reasoning.

After a change to `results.csv`, `notes.stale_notes(env)` reports the conclusion
with a diff and the other two files with `via` pointing to a stale parent.
Inspection reads a consistent metadata snapshot, visits each affected view once
even in a cycle, and stores no extra transitive pins. A source reversion clears
warnings that have no other cause. Re-register a view only after checking it.
Rewriting it can still invalidate downstream readers of its old contents.
Writing two files together pins their versions but does not itself establish
a derivation. A warning neither rewrites text nor certifies its meaning.

## Checking one deterministic output

The default gateway returns `STALE` when a recorded input changes. A trusted
application can instead define a complete, deterministic output **before**
`Session.begin`. For instance, a file containing only a ratio can remain valid
when both input latencies double:

```python
from fractions import Fraction
from rtxn.coordinator import REACTIVE, CheckedOutput, Coordinator
from rtxn.gateway import Session

def ratio(text: str) -> str:
    a, b = map(int, text.split(","))
    return str(Fraction(a, b))

rule = CheckedOutput("speedup.txt", ("latencies.csv",), ratio, "ratio-v1")
coordinator = Coordinator(env, REACTIVE, checks={"report": rule})
editor = Session(env, coordinator, "editor")
editor.begin("report")  # env has the usual trusted acceptance test for report
editor.write("speedup.txt", ratio(editor.read("latencies.csv")))
outcome = editor.commit()
```

For `273,130` and `546,260`, the exact result is `21/10`. A change to `273,78`
requires `7/2`, even if the editor calls `refresh()` and ignores the diff.
For a literal supplied independently by the caller, use
`CheckedOutput.assignment("owner.txt", "alice")`. Never construct a rule from
an agent draft, a model assertion of independence, or the fact that two paths differ.

This Python API is opt-in, not a relaxation of the default hooks or MCP server.
It checks the entire UTF-8 output against one `main` head, not the freshness
of every incidental read. The rule must be pure and complete. Change its ID
whenever its semantics change. `txn.output_rule` binds the version, inputs and
target at begin; a missing or different rule prevents a resumed commit.
`rtxn status --json` labels these sessions `CHECKED`, not C1 or C2.
The intent transaction logs the checked head and candidate without replacing
the original observations. Recovery can finish an already validated intent.
Multiple outputs, registered notes, changed write bases, stale predicates,
unresolved conflicts and failing acceptance tests cannot use this shortcut.
The final head check and CAS still apply. This is a commit-time check, not
ongoing maintenance of an unregistered output.

## Attaching via Product Hooks (GitHub Copilot CLI)

The ordinary `rtxn install` adapter runs `rtxn hook prompt` before a new turn.
If another agent edits `results.csv` after your last turn, the next prompt
can include a diff and a warning about a dependent `AGENTS.md`, even when
the same session stays open. The hook checks recorded versions against the
workspace; it does not parse the prompt, rewrite files, or mark a note repaired.
An unchanged stale-note warning is not repeated on every prompt.

Copilot uses `userPromptSubmitted`; Claude Code and Codex use `UserPromptSubmit`.
Cursor's `beforeSubmitPrompt` can check but cannot inject context. It leaves
changes queued for the next tool result. After upgrading an existing installation,
rerun `rtxn install` with the original target and scope and `--force` to add
the new event. For example: `rtxn install --target copilot --user --force`.

`rtxn` attaches to unmodified agent CLIs in three modes:

| Mode | Observation & Gating | Workspace | Entry point |
|---|---|---|---|
| **Hooks + private worktrees** | `sessionStart`, `userPromptSubmitted`, `postToolUse`, `agentStop` | One Git worktree per agent; coordinator owns `main` | `python3 -m rtxn.hooks start\|prompt\|post\|stop` |
| **Hooks + shared directory** | Same hooks; changes discovered at turn start count as external | Shared directory (no isolation, as in STORM) | `python3 -m rtxn.shared start\|prompt\|post\|stop` |
| **MCP server + skill** | Explicit calls to 10 `rtxn` gateway tools | One Git worktree per agent | `python3 -m rtxn.agent_config` |

With CLI hooks, each agent keeps native shell, file, and search tools, and its prompt mentions neither `rtxn` nor other agents. Writing `.github/hooks/rtxn.json` into an agent worktree (`ENV` from `rtxn.env.bootstrap()`, `CHECKS` directory of trusted checks; see `prepare_rtxn()` in [`../pilot/native.py`](../pilot/native.py)) enables full lifecycle tracking:

```json
{
  "version": 1,
  "hooks": {
    "sessionStart": [{
      "type": "command", "exec": "/path/to/python3", "cwd": "/path/to/rtxn",
      "args": ["-B", "-m", "rtxn.hooks", "start", "--root", "ENV",
               "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]
    }],
    "userPromptSubmitted": [{
      "type": "command", "exec": "/path/to/python3", "cwd": "/path/to/rtxn",
      "args": ["-B", "-m", "rtxn.hooks", "prompt", "--root", "ENV",
               "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]
    }],
    "postToolUse": [{
      "type": "command", "exec": "/path/to/python3", "cwd": "/path/to/rtxn",
      "args": ["-B", "-m", "rtxn.hooks", "post", "--root", "ENV",
               "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]
    }],
    "agentStop": [{
      "type": "command", "exec": "/path/to/python3", "cwd": "/path/to/rtxn", "timeoutSec": 300,
      "args": ["-B", "-m", "rtxn.hooks", "stop", "--root", "ENV",
               "--agent", "B", "--task", "analysis", "--acceptance", "CHECKS"]
    }]
  }
}
```

Passing `--mode ctr` or `--mode occ` switches the same hooks to commit-time repair or abort-and-restart baselines.

## Connecting a coding agent (MCP + skill + settings)

An existing coding agent needs no code change: it reaches the gateway as an MCP
server with ten tools (`begin`, `read`, `search`, `write`, `edit`,
`notifications`, `refresh`, `commit`, `abort`, `status`). The operator fixes the agent's
identity and task on the server's command line, so the agent cannot act as
another agent.

```bash
python3 -B -m rtxn.agent_config --root ENV --agent B --task b   # run from the repository root
# writes ENV/agents/B/{mcp.json, settings.json, copilot-mcp.json,
#                      .claude/skills/rtxn-shared-repo/SKILL.md}
cd ENV/agents/B && claude -p "<task>" --mcp-config mcp.json --strict-mcp-config --settings settings.json
```

`ENV` must already be an rtxn environment, created in Python with
`rtxn.env.bootstrap` (a new repository from seed files) or `rtxn.env.adopt` (an
existing repository); the code example and the pilot create their own.
`--mode ctr` or `--mode occ` starts the server as one of the two baselines.

* `mcp.json` starts `python3 -B -m rtxn.mcp_server --root ENV --agent B --task b`.
* `copilot-mcp.json` starts the same server for the GitHub Copilot CLI.
  `AgentConfig.copilot_argv` gives the fixed profile that the pilot uses:
  `copilot -p "<task>" --model M --additional-mcp-config @copilot-mcp.json
  --available-tools <the ten rtxn tools> --allow-all-tools --disable-builtin-mcps
  --no-custom-instructions --no-ask-user --no-auto-update`. The model is offered
  only the gateway's tools, so it has no shell, file editor, or other MCP server.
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
generated `mcp.json`. The LLM pilot ([`pilot/`](../pilot/), paper Section 5.4)
runs Claude Haiku 4.5 in the Copilot CLI with this profile; the body of
`agent/SKILL.md` is part of each prompt because the CLI runs in an empty directory
without skills. `python3 -B -m pilot.summarize` checks every recorded session
against the profile: the tools offered, the MCP servers loaded, and that every tool
call went through the gateway. A larger LLM-agent study is prepared, but not run,
in [`eval/`](../eval/).

## Scope and limitations

The agents of `example/` and `bench/` are scripted stand-ins for LLM agents, so
the call and line counts in the summary of `python3 -m example` are illustrative,
not measurements. There the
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
