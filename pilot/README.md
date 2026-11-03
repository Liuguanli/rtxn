# LLM pilot (paper Section 5.4, Table 3)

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

1. bootstraps the running example's snapshot S0 in a fresh rtxn environment under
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
* `results/pilot.csv`: mean and range per pair and strategy (paper Table 3);
* `results/pilot_traces.md`: agent B's tool calls in every run.

Every number comes from the recorded logs: the proxy's JSON-RPC log
(`*-mcp.jsonl`), the CLI's usage file (`*-usage.json`), and the re-validation of
the final `main` (`final.json`). The summarizer also checks each session against the
profile: the tools offered, the MCP servers loaded, and that every tool call was a
gateway call that the proxy logged. Any deviation, timeout, non-zero exit, or
incomplete credit accounting is listed under `problems`, which reads `none` for all
22 recorded runs. Judge runs by these logs and the final `main`, not by the agents'
own reports (see the bypass session in the [top-level README](../README.md#limitations)).

## Files

* `tasks.py` – the consumer task, the three provider tasks, the bypass prompt, and
  the prompt template.
* `barrier.py` – the scheduling proxy.
* `run.py` – the runner.
* `summarize.py` – the summarizer and the profile check.
* `acceptance/` – hidden acceptance tests, one file per task.

`tests/test_pilot.py` checks the proxy's schedule and timeout, the count of
rewritten files, and the profile check on synthetic sessions, without model calls.
