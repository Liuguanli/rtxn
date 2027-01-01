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
The paper branch is `vldb2027`. The release tag is `v0.3.8`.

**Scripted replay** · [200 AsynCodeBench schedules](bench/README.md#push-and-retention), no model calls.

- **Reader commits first (97).** With persistent tracking, OCC, CTR and `rtxn` each flag 125/125 stale outputs and queue 358/358 notices. Without tracking, none do.
- **Producer commits first (103).** With tracking held fixed, `rtxn` uses fewer simulated calls than CTR on 84 schedules and ties on 19. Both warn on 131 of 170 outputs with current version markers.

**Live Copilot CLI** · [192 trials](logs/paired/live/trials.jsonl) across
[32 configurations](bench/README.md#two-model-rerun), three runs each with
Claude Opus 5.5 and GPT-6.2 Sol. Across all methods, 149 trials produce
correct outputs, one raises a required alert, and 42 fail. Of 36 `rtxn`
trials, 35 produce correct outputs. The other flags `AGENTS.md` as required
but leaves `eval.tex` stale.

| [Pooled medians](logs/paired/live/cells.csv) (6 trials per cell) | Merge queue | OCC | Commit-time repair (CTR) | rtxn |
|---|---:|---:|---:|---:|
| Paper with cross-file checks, editor tokens | 123,910.5 | 119,863 | 108,797.5 | **103,046.5** |
| Paper with cross-file checks, wall time (s) | 65.26 | 77.73 | **62.65** | 64.49 |
| Click, editor tokens | 431,469.5 | 416,517.5 | **368,333** | 464,426 |
| Click, wall time (s) | **123.43** | 139.25 | 124.83 | 124.21 |

With `rtxn`, the median editor token count is **5.3–16.8% lower** on Paper
and **7.6–26.1% higher** on Click than with the other three private gates.
[Results differ by model](logs/paired/live/savings.csv):
on Paper, Opus uses 4.1% more tokens with `rtxn` than with CTR.
Tokens cover agent B and its retries, not both agents. Wall time includes
hooks, retries and waits, but not post-session merges or final scoring.

A barrier pauses the editor after its first draft while the producer runs
in 84 trials (48 Sales and 36 Paper with cross-file checks). In the latter
setting, Git tests the editor branch before merging. The [check](bench/equal_gate_live.py)
requires the speedup from the branch CSV (210/100 = 2.1×) but rejects 2.1×
as stale. The [editor task](bench/unbarriered_live.py) rules out changing
the CSV. No permitted edit can pass that check. The 0/6 after merging is
specific to this setup.

Run `python3.12 -B -m bench.paired_summary` offline. [Raw evidence](logs/paired/) · [CoAgent, MemTX and DUNE](bench/README.md#common-paper-replay) · [All experiments](EXPERIMENTS.md) · [CI](https://github.com/Liuguanli/rtxn/actions/workflows/ci.yml) · [Scheduled replays](https://github.com/Liuguanli/rtxn/actions/workflows/consistency.yml)

[PostgreSQL vs SQLite vs Neo4j (video)](https://raw.githubusercontent.com/Liuguanli/rtxn/v0.3.8/figures/store-review/comparison.mp4) · [Storage data and replay](bench/README.md#metadata-store-supplement)

**Historical version, not pooled above:** [171 trials across three models](logs/section4/archived-live/live-outcomes.csv) · [Earlier Figures 1–7 (PDF)](figures/paper/figures-1-7.pdf)

<details>
<summary><b>Research outlook: keeping remote tasks, documents and memory current</b></summary>

The prototype tracks registered dependencies on one host. The proposed
service below extends those checks across machines and agent memory.

![Proposed cloud service: verify a remote read before commit, retain the conclusion's input after C exits, and recheck a remembered claim before reuse.](docs/assets/rtxn-distributed-outlook.png)

</details>
