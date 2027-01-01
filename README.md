<div align="center">

<img src="docs/assets/rtxn-logo.svg" width="80" height="80" alt="rtxn">

# rtxn

**Track which file versions AI agents use, even after their tasks end.**

[Quick start](#quick-start) · [Integration](#how-to-use) · [Results](#key-results) · [Paper artifact](ARTIFACT.md#paper-evidence) · [MIT](LICENSE)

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
to the output before the next managed writer can publish.

**Limits:** hooks can miss shell reads. A refresh updates recorded versions,
not earlier reasoning. Use a [trusted output check](rtxn/README.md#checking-one-deterministic-output)
when the complete result is reproducible. [C1/C2 counterexamples](formal/README.md#matched-refresh-checks)

## Key results

[*Agent Inconsistency Is a Transaction and View Problem* (Vision)](ARTIFACT.md#paper-evidence)
separates live Copilot runs from scripted protocol comparisons.

[Figures 1–7 (PDF)](figures/paper/figures-1-7.pdf) · [PostgreSQL vs SQLite vs Neo4j (video)](https://raw.githubusercontent.com/Liuguanli/rtxn/main/figures/store-review/comparison.mp4) · [Storage data and replay](bench/README.md#metadata-store-supplement)

**Live Copilot CLI** · [171 runs across three models](logs/section4/archived-live/live-outcomes.csv).
Of 54 `rtxn` runs, 53 produce correct outputs. One raises the required note
alert but leaves an unregistered file stale.

| Median per method (9 runs each) | Merge queue | OCC | Commit-time repair (CTR) | rtxn |
|---|---:|---:|---:|---:|
| [Paper revision](results/equal_gate_runs.csv), editor tokens | 117,704 | 100,881 | 105,423 | **82,016** |
| Paper revision, wall time (s) | 76.34 | 89.92 | 77.14 | **70.58** |
| [Click](results/cooper_runs.csv), wall time (s) | 154.3 | 143.3 | **137.6** | 166.8 |

The 36 paper revisions share cross-file checks. Including restarts, `rtxn`
uses **18.7–30.3% fewer editor tokens**. On Click, CTR finishes faster.

**Scripted replay** · [200 AsynCodeBench schedules](bench/README.md#push-and-retention), no model calls.

- **Producer commits first (103).** With tracking held fixed, `rtxn` uses fewer simulated calls than CTR on 84 schedules and ties on 19. Both warn on 131 of 170 outputs with current version markers.
- **Reader commits first (97).** With persistent tracking, OCC, CTR and `rtxn` each flag 125/125 stale outputs and queue 358/358 notices. Without tracking, none do.

Run `make audit-paper` offline. [Raw evidence](logs/section4/) · [CoAgent, MemTX and DUNE](bench/README.md#common-paper-replay) · [All experiments](EXPERIMENTS.md) · [CI](https://github.com/Liuguanli/rtxn/actions/workflows/ci.yml) · [Scheduled replays](https://github.com/Liuguanli/rtxn/actions/workflows/consistency.yml)

<details>
<summary><b>Research outlook: keeping remote tasks, documents and memory current</b></summary>

The prototype tracks registered dependencies on one host. The proposed
service below extends those checks across machines and agent memory.

![Proposed cloud service: verify a remote read before commit, retain the conclusion's input after C exits, and recheck a remembered claim before reuse.](docs/assets/rtxn-distributed-outlook.png)

</details>
