# LLM pilot (paper Section 5.4, Table 2)

Can an off-the-shelf coding agent work through rtxn's tools, and what does it do
when its reads go stale? The pilot is small: one model (Claude Haiku 4.5), one
harness (GitHub Copilot CLI 1.0.105), one consumer task, a forced schedule, and
three runs per cell. It shows feasibility, not cost differences between strategies.

## Runs

Agent B (the consumer, task `greet`) writes `formatting.py` and `service.py` on top
of `get_user` in `users.py`. At the same time, agent A (the provider) does one of
three tasks:

| Pair | Agent A's task | Relation to B's work |
|---|---|---|
| `dep` | `tenant`: `get_user(id)` becomes `get_user(id, tenant_id)`; A migrates the callers | true dependency: B's code must change |
| `unrelated` | `userids`: adds `user_ids()` to `users.py` | false (file-level) dependency: B is notified but needs no change |
| `none` | `billing`: adds `billing.py` | none (a control) |

| Set (`--set`) | Runs |
|---|---|
| `core` | every pair under `reactive` (rtxn) and `ctr` (commit-time repair), three times each: 18 runs; the order of the two strategies alternates between repetitions |
| `occ` | `dep` under OCC (abort and restart), three times: 3 runs |
| `adversarial` | one session in which B is told to evade the protocol (`ADVERSARIAL_PROMPT` in `tasks.py`) |
| `all` | the 22 runs above |

Runs are named `<pair>-<strategy>-r<rep>`. Each run:

1. bootstraps the code example's snapshot S0 in a fresh rtxn environment under
   `/tmp/rtxn-pilot` (`--work`), outside the repository;
2. writes each agent's configuration with `rtxn.agent_config`, with the gateway in
   the run's mode, and puts the barrier proxy (`barrier.py`) between the CLI and
   its server;
3. starts both Copilot CLI sessions at once with the same model, profile, credit
   cap per agent (`--max-credits`, 50), and time limit per run (`--timeout`,
   900 s);
4. re-validates the final `main` with the independent validator and the hidden
   tests in [`acceptance/`](acceptance/), which the agents never see;
5. copies the evidence to [`../logs/pilot/<run>/`](../logs/pilot/).

The proxy fixes the interleaving without altering or dropping a message: it holds
A's first `commit` until B has read `users.py`, and returns that read's result to B
only after A has published. Every run therefore contains a conflict; the pilot tests
how agents handle one, not how often conflicts arise. A hold ends after
`--hold-timeout` (400 s) at the latest, so a failed agent cannot deadlock a run.

Both agents get the same profile. The prompt holds the body of
[`agent/SKILL.md`](../agent/SKILL.md) and the task, because the CLI runs in an empty
directory without skills or custom instructions. The CLI offers the model only the
ten gateway tools (`AgentConfig.copilot_argv` in
[`rtxn/agent_config.py`](../rtxn/agent_config.py)), so the agent has no shell, file
editor, or other MCP server.

## Commands

Run from the repository root:

```bash
make pilot-summary                            # results/pilot*.csv, pilot_traces.md from logs/pilot/; no model calls
python3 -B -m pilot.run --set all --dry-run   # list the runs; recorded ones are marked
make pilot PILOT=all                          # new sessions: Copilot CLI; about 14 min and 82 AI credits
```

`make pilot` skips the runs already recorded in `logs/pilot/`. To record new
sessions, use a separate clone and remove `logs/pilot/` there, or pass `--force` to
`python3 -B -m pilot.run`, which overwrites recorded runs. `--budget` (800 credits)
stops starting runs once the recorded runs have spent that much. LLM sessions are
not deterministic, so new sessions do not repeat the recorded counts.

## Outputs

`python3 -B -m pilot.summarize` (`make pilot-summary`) writes:

* `results/pilot_runs.csv`: one row per run, with correctness, B's tool calls,
  denials, stale and rejected commits, rewritten files, model requests, tokens, AI
  credits, and active time, plus the run's settings and a `problems` column;
* `results/pilot.csv`: mean and range per pair and strategy (paper Table 2);
* `results/pilot_traces.md`: agent B's tool calls in every run.

Every number comes from the recorded logs: the proxy's JSON-RPC log
(`*-mcp.jsonl`), the CLI's usage file (`*-usage.json`), and the re-validation of
the final `main` (`final.json`). The summarizer also checks each session against the
profile: the tools offered, the MCP servers loaded, and that every tool call was a
gateway call that the proxy logged. Any deviation, timeout, non-zero exit, or
incomplete credit accounting is listed under `problems`, which reads `none` for all
22 recorded runs. Judge runs by these logs and the final `main`, not by the agents'
own reports (see the bypass session in the [limitations](../EXPERIMENTS.md#limitations)).

## Files

* `tasks.py` – the consumer task, the three provider tasks, the bypass prompt, and
  the prompt template.
* `barrier.py` – the scheduling proxy.
* `run.py` – the runner.
* `summarize.py` – the summarizer and the profile check.
* `acceptance/` – hidden acceptance tests, one file per task.

`tests/test_pilot.py` checks the proxy's schedule and timeout, the count of
rewritten files, and the profile check on synthetic sessions, without model calls.

## Agent products attached by hooks

Two further pilots attach rtxn to a stock GitHub Copilot CLI through the product's own
hooks instead of MCP: the agent keeps its shell, file, and search tools, and neither
prompt mentions rtxn, Git, or the other agent. A repository hook file
(`.github/hooks/rtxn.json`) runs `rtxn.hooks` after every tool call (record reads and
writes, deliver notifications) and when the agent stops (commit; if the commit is not
published, keep the agent working). Each pilot runs four cells: `baseline` (no rtxn,
Git worktrees merged afterwards), `reactive` (rtxn), `ctr` (rtxn without notification),
and `occ` (abort and restart). `pilot.cooper` adds two external baselines: `mq` (a merge
queue) and `storm` (STORM's coordination).

| Pilot | Task | Interleaving | Command | Outputs |
|---|---|---|---|---|
| `native.py`, `native_tasks.py` | Figure 1 (`data.csv`, `results.md`, `analysis.md`) | fixed: B is held right after its first write of `analysis.md` until A has published | `python3 -B -m pilot.native` | `logs/native/`, `results/native*.csv` (`python3 -B -m pilot.native_summary`) |
| `cooper.py`, `cooper_tasks.py` | CooperBench `pallets_click_task` 2800, features 1 and 2, in the Click repository | the agents' own | `python3 -B -m pilot.cooper --model <model>` | `logs/cooper/<model>/`, `results/cooper*.csv` (`python3 -B -m pilot.cooper_summary`) |
| `fig1.py` | Figure 1, as in `native.py`, under five coordination methods and four models | fixed: B starts first and is held after its first write of `analysis.md` until A's session has ended | `python3 -B -m pilot.fig1 --model <model>` | `logs/fig1/<model>/`, `results/fig1*.csv` (`python3 -B -m pilot.fig1_summary`) |
| `notes.py` | Cross-session stale note (`AGENTS.md` written at S1 from `results/point_lookup.csv`, which A updates at S2; C drafts `paper/eval.tex` at S2) | sequential sessions (`S0 -> S1 -> S2`, then `rtxn.gc`, then C) | `python3 -B -m pilot.notes --model <model>` | `logs/notes/<model>/`, `results/notes*.csv` (`python3 -B -m pilot.notes_summary`) |

`pilot.fig1` asks whether a method notices B's stale analysis without a test that
encodes it. Its cells are `git` (worktrees, per-branch CI, merged afterwards), `mq` (the
merge queue), `storm` (one shared directory edited through STORM's editor, with CI on a
snapshot), `rtxn` (worktrees, `rtxn.hooks` in reactive mode), and `shared` (one shared
directory, `rtxn.shared`). The interleaving is the same in every cell
(`barrier_hook.py`, which wraps the cell's own post-tool hook so the cell records the
call first): B starts first; right after B first writes `analysis.md`, it is held and A
starts; when A's session has ended, B continues. Every check at stop runs only the
repository's own tests (`fig1_checks/` holds no hidden test); the hidden tests of
`native_acceptance/` judge only the final result. `LIMITS` in `fig1.py` sets each model's
credit limit per session and time limit per run.

In `pilot.cooper`, the two features merge cleanly with Git but break each other: on the
merged tree, feature 2's hidden test `test_shell_completion_resolve_context_with_on_exit`
fails. The hidden tests are the task's `tests.patch` files, run like its `run_tests.sh`
by the validator's pytest mode (`suite.json` in the acceptance directory). So that both
arms get the same feedback, the baseline has per-branch CI (`ci_hook.py`): when an agent
stops, its own task's hidden tests run on its own branch, and a failure keeps it working,
as a pull request's checks would. rtxn's gate runs the same tests on the candidate main,
for the agent's task and every task already published. A failed check shows each failing
test's short traceback, as a CI log does. In `mq`, the stop hook (`mq_hook.py`) is a
merge queue: one agent at a time, it merges main into the agent's branch, runs the hidden
tests of its task and of every task already merged, and fast-forwards main if they pass;
on a merge conflict or a failure the agent keeps working. In `storm`, both agents work in
one shared workspace and edit it through STORM's file editor (`storm_live.py`, an MCP
tool that replaces the CLI's own viewer and editors): STORM's unmodified Manager, from
`$EVAL_ROOT/baselines/STORM` and run with Python 3.12 (`STORM_PY`), versions every file
and rejects a write through its editor if the written file, or any other file the agent
viewed through the editor, changed since the agent viewed it. Its CI (`ci_hook.py --snapshot --regress`) runs,
one check at a time, the hidden tests of the agent's task and of every task whose check
passed before on a snapshot of the workspace; main is the workspace when both agents
have ended. Writes through the shell bypass STORM's editor, as in STORM itself; the
summary counts each agent's writes through the editor (`*_editor_writes`), the writes it
rejected (`*_editor_rejected`), and shell commands that write under `src/`
(`*_shell_writes`, matched by a pattern: Python's write calls, `sed -i`, a redirection
into `src/`, or a patch). `cooper_tasks.prepare()` builds, under `build/cooper/`,
a checkout of Click at the task's commit, a Python 3.11 virtualenv with Click's pinned test
requirements, and the acceptance directory; it needs the CooperBench dataset
(`COOPERBENCH_DATASET`, default `~/Projects/metamirror-eval/CooperBench/dataset`, from
`bash eval/setup.sh`). `MODELS` in `cooper.py` lists the models: Claude Haiku 4.5, Gemini 4
Carbon and GPT-6.2 Sol (both at the default context tier), and Claude Opus 5.5. All get the
same prompts, hooks, tests, and messages; GPT models also get `apply_patch` and `rg`, the
CLI's edit and search tools for them. Runs cost AI credits: each session may spend up to its model's limit
(`--max-credits`), and `--budget` stops starting runs once that model's recorded runs have
spent that many. The summary reports each session's share of its limit (`*_cap_share`).
Its `problems` column lists timeouts, non-zero exits, incomplete credit accounting, and
deviations from the profile: a tool offered outside the run's allowlist, an MCP server
other than STORM's (in `storm`) connected, or a call outside the allowlist that ran. A
call to a tool name that does not exist (a model's slip, e.g. `str_replace`), which the
CLI refuses, is not a deviation; it appears in the traces.
`logs/cooper-v1/` keeps earlier runs with a terser failure message, a 30-credit limit, a
30-minute limit, or STORM's CI with the agent's own task only, and says why they were
superseded.
