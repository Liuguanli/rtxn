<div align="center">

<img src="docs/assets/rtxn-logo.svg" width="80" height="80" alt="rtxn">

# rtxn

**Track which file versions AI agents use, even after their tasks end.**

[Quick start](#quick-start) · [Integration](#how-to-use) · [Results](#key-results) · [Paper artifact](ARTIFACT.md#two-model-rerun) · [MIT](LICENSE)

</div>

Git can merge an abstract and a conclusion cleanly even when they report different
speedups. When `results.csv` changes, `rtxn` can alert the agent drafting the abstract
and flag the registered conclusion for review. It does **not** rewrite the claim.

![Agent A updates the speedup from 1.3× to 2.1× to 3.5×. C exits after publishing 1.3×, leaving a flagged conclusion. B revises the abstract to 3.5× before committing.](docs/assets/rtxn-protocol-walkthrough.png)

## Quick start

Run locally with Python 3.9+ and Git 2.28+. No model or API key is needed.

```bash
git clone https://github.com/Liuguanli/rtxn.git
cd rtxn
python3 -B -m bench.handoff --declared   # The 1.3× conclusion and the first update
python3 -B -m example reactive           # Two agents repair a changed function call
```

In the [handoff replay](bench/README.md#registration-and-recovery), `original_pin`,
`pull` and `notice` should all be `1`: the original input survives, a lookup
detects the change, and the database holds a notice. This also holds after
an interruption on either side of the Git ref update.

## How to use

**Alerts only.** Install the Copilot CLI plugin to track reads and receive
warnings. It does not block Git commits.

```bash
copilot plugin marketplace add Liuguanli/rtxn
copilot plugin install rtxn@rtxn-marketplace
```

For Copilot, Claude Code, Codex or Cursor, you can instead [install lifecycle hooks](rtxn/README.md#attaching-via-product-hooks-github-copilot-cli)
with `pipx install git+https://github.com/Liuguanli/rtxn.git` and `rtxn install --target all --user`.

**Managed publication.** Use [worktree hooks](rtxn/README.md#attaching-via-product-hooks-github-copilot-cli)
or the [MCP gateway](rtxn/README.md#connecting-a-coding-agent-mcp--skill--settings)
with a coordinator that controls `main`. Files stay in Git. SQLite or
PostgreSQL stores the version links.

![The default plugin warns on changes. In managed worktrees the coordinator validates inputs and tests, records intent, advances the guarded Git ref, then finalizes pins and notices.](docs/assets/rtxn-copilot-integration.png)

Declare persistent outputs at task start, for example
`editor.begin("report", views=("conclusion.tex",))`. [Publication transfers the recorded dependencies](rtxn/README.md#following-a-change-through-registered-views)
to the output before the next managed writer can publish. If the task also
rewrites an input, the link can point to the published version rather than
the one first read.

**Limits:** hooks can miss shell reads. A refresh updates recorded versions,
not earlier reasoning. Use a [trusted output check](rtxn/README.md#checking-one-deterministic-output)
when the complete result is reproducible. [C1/C2 counterexamples](formal/README.md#matched-refresh-checks)

## Key results

[*Agent Inconsistency Is a Transaction and View Problem* (Vision)](ARTIFACT.md)
separates live Copilot runs from scripted protocol comparisons.
The paper branch is `vldb2027`. The `v0.3.8` tag preserves the previous measurements.

**Live Copilot CLI, Figure 4** · [120 trials](logs/paired/asyn-live/trials.jsonl)
on the five two-worker AsynCodeBench v0.3 repositories. Each gate runs
each task three times with Claude Opus 5.6 and GPT-6.3 Astra. This is a
[Copilot adaptation](bench/README.md#five-repository-live-comparison), not an official score.

| Gate | Passes / 30 | Credit cutoffs | Opus tokens / seconds | Astra tokens / seconds |
|---|---:|---:|---:|---:|
| MQ | 28 | 0 | 315,578 / 89.1 | 225,805 / 56.6 |
| OCC | 21 | 3 | 445,345 / 120.0 | 339,543 / 87.8 |
| CTR | 25 | 4 | 391,092 / 101.2 | 315,800 / 77.0 |
| rtxn | 26 | 1 | 332,539 / 92.6 | 265,067 / 69.0 |

[Medians and quartiles](logs/paired/asyn-live/cells.csv) cover all 15 attempts
per model and gate, including failures. Tokens include both workers. MQ has
the most passes and lowest medians. `rtxn` refreshes mid-task in 27/30 runs.
Compared with CTR, its median tokens are 15.0% lower on Opus and 16.1%
lower on Astra. Timing depends on the comparison set: among the same
task/repetition pairs **all four** gates pass, `rtxn` takes 0.8% less time
on Opus (9 pairs) but 12.0% more on Astra (12 pairs).
Run `python3.12 -B -m bench.asyn_summary` to verify these records offline.

**Scripted replay** · [200 AsynCodeBench schedules](bench/README.md#push-and-retention), no model calls.

- **Reader commits first (97).** With persistent tracking, OCC, CTR and `rtxn` each flag 125/125 stale outputs and queue 358/358 notices. Without tracking, none do.
- **Producer commits first (103).** With tracking held fixed, `rtxn` uses fewer simulated calls than CTR on 84 schedules and ties on 19. Both warn on 131 of 170 outputs with current version markers.

**Live Copilot CLI, Table 3a** · [192 trials](logs/paired/live-new/trials.jsonl) across
[32 configurations](bench/README.md#two-model-rerun), three runs each with
Claude Opus 5.6 and GPT-6.3 Astra. Across all methods, 153 trials produce
correct outputs and 39 fail. CTR and `rtxn` both produce 30/30 correct
outputs on the five settings they share. In shared Sales, which has no CTR
configuration, `rtxn` produces another 6/6.

| [Pooled medians](logs/paired/live-new/cells.csv) (6 trials per cell) | Merge queue | OCC | Commit-time repair (CTR) | rtxn |
|---|---:|---:|---:|---:|
| Paper with cross-file checks, editor tokens | 99,321.5 | 103,451.5 | 98,986.5 | **97,823.5** |
| Paper with cross-file checks, wall time (s) | 74.11 | 86.17 | **73.14** | 75.43 |
| Click, editor tokens | 478,848.5 | 440,879 | 468,877 | **361,363.5** |
| Click, wall time (s) | 135.12 | 146.19 | 146.38 | **130.61** |

Bold marks the lowest observed median, not statistical significance.
The `rtxn` median editor token count is **1.2–5.4% lower** on checked Paper
and **18.0–24.5% lower** on Click than with the other three private gates.
[On checked Paper](logs/paired/live-new/savings.csv), Astra takes 9.2% longer
with `rtxn` than with CTR despite refreshing before the stop hook in all three runs.
Tokens cover agent B and its retries, not both agents. Wall time includes
hooks, retries and waits, but not post-session merges or final scoring.

A barrier pauses the editor after its first draft while the producer runs
in 84 trials (48 Sales and 36 Paper with cross-file checks). In the latter
setting, Git tests the editor branch before merging. The [check](bench/equal_gate_live.py)
requires the speedup from the branch CSV (210/100 = 2.1×) but rejects 2.1×
as stale. The [editor task](bench/unbarriered_live.py) rules out changing
the CSV. No permitted edit can pass that check. The 0/6 after merging is
specific to this setup.

Run `python3.12 -B -m bench.paired_summary --new-models` offline. [Raw evidence](logs/paired/) · [CoAgent, MemTX and DUNE](bench/README.md#common-paper-replay) · [All experiments](EXPERIMENTS.md) · [CI](https://github.com/Liuguanli/rtxn/actions/workflows/ci.yml) · [Scheduled replays](https://github.com/Liuguanli/rtxn/actions/workflows/consistency.yml)

[PostgreSQL vs SQLite vs Neo4j (video)](https://raw.githubusercontent.com/Liuguanli/rtxn/v0.3.8/figures/store-review/comparison.mp4) · [Storage data and replay](bench/README.md#metadata-store-supplement)

**Historical versions, not pooled above:** [Opus 5.5 and Sol](logs/paired/live/) · [171 trials across three models](logs/section4/archived-live/live-outcomes.csv) · [Earlier Figures 1–7 (PDF)](figures/paper/figures-1-7.pdf)

<details>
<summary><b>Research outlook: keeping remote tasks, documents and memory current</b></summary>

The prototype tracks registered dependencies on one host. The proposed
service below extends those checks across machines and agent memory.

![Proposed cloud service: verify a remote read before commit, retain the conclusion's input after C exits, and recheck a remembered claim before reuse.](docs/assets/rtxn-distributed-outlook.png)

</details>
