# Larger LLM-agent study: prepared environment (not run)

This folder prepares the larger study that Section 5.4 of the paper names under
Limitations. **No agent has been run on these benchmarks, and there are no results
here.** The scripted-agent experiments of Section 5 are in
[`../example`](../example/) and [`../bench`](../bench/) (see
[`bench/README.md`](../bench/README.md)), including the CooperBench replay of
Section 5.3, which runs the code of two baselines that `setup.sh` also pins; the
small LLM pilot of Section 5.4 (Table 2) is in [`../pilot`](../pilot/), with its
sessions in [`../logs/pilot`](../logs/pilot/).

`setup.sh` installs both benchmarks into `EVAL_ROOT` (default
`~/Projects/metamirror-eval`). That directory is outside Dropbox/Overleaf because
it holds virtualenvs, datasets, and logs. The script also clones the replay's
baselines, STORM and Claim Plane, into `EVAL_ROOT/baselines`. The Docker images
take about 6.6 GB. The script makes no LLM call and needs no API key. Every step
can be rerun, and it never moves an existing checkout to another commit.

```bash
bash eval/setup.sh            # clone, install, pull images, then verify (about 1.5 min once installed)
bash eval/setup.sh verify     # only re-check an existing installation
bash eval/setup.sh baselines  # only clone STORM and Claim Plane (needs only git), for make bench-cooperbench
```

You need git, uv, and a running Docker. AsynCodeBench needs exactly Python
3.12, which the script installs through uv. AsynCodeBench images are
amd64-only and run under emulation on Apple silicon; CooperBench images are
arm64-native.

## Pinned versions

| Component | Source | Version |
|---|---|---|
| AsynCodeBench | <https://github.com/KaituoZhang/AsynCodeBench> | `2a639b0` (v0.4.2, 2026-10-04; task release v0.3) |
| OpenHands software-agent-sdk | fetched by AsynCodeBench's `scripts/setup_evaluation.sh` | `9442843` |
| CooperBench | <https://github.com/cooperbench/CooperBench> | `63b9d44` (2026-09-14) |
| STORM (replay baseline; its `multiagent_sync` package) | <https://github.com/RISE-X-Lab/STORM> | `6acf0b5` (2026-10-15) |
| Claim Plane (replay baseline; its `src/`) | <https://github.com/SkeinRank/claim-plane> | `82676e5` (v0.56.3, 2026-09-17) |

| Image | Digest | Used by |
|---|---|---|
| `wentingzhao/cachetools` | `sha256:704f2e90…` | AsynCodeBench |
| `wentingzhao/deprecated` | `sha256:4f2b7547…` | AsynCodeBench |
| `wentingzhao/portalocker` | `sha256:e6a2994b…` | AsynCodeBench |
| `akhatua/cooperbench-go-chi:task27` | `sha256:ad15fb76…` | CooperBench |
| `akhatua/cooperbench-pallets-click:task2800` | `sha256:a80b1546…` | CooperBench |
| `akhatua/cooperbench-pallets-jinja:task1559` | `sha256:0dd98210…` | CooperBench |
| `redis:7-alpine` | `sha256:8da19c73…` | CooperBench agent messaging |

Full digests are in `setup.sh`. AsynCodeBench pulls by digest. CooperBench
refers to images by tag, so `setup.sh` pulls each tag and warns if it no
longer resolves to the recorded digest. Avoid pulling the `apache-tvm-*`
AsynCodeBench tasks (9 GB or more each) or the whole CooperBench core subset
(about 10 GB) unless you need them.

## Workloads

- **AsynCodeBench**: 19 tasks with 2 to 4 agents and 52 labeled
  producer–consumer dependency points in total. Prepared: `cachetools`
  (5 dependency points), `deprecated` (3), and `portalocker` (3), each with
  two agents.
- **CooperBench**: 652 tasks. Each task is a pair of features from one of 30
  base tasks in 12 repositories. Evaluation merges the two agents' patches
  with a plain `git merge`. With no conflict, both features' tests run on the
  merged tree. With a conflict, only the lead agent's patch is scored. We
  start with the 10-pair core subset (`dataset/subsets/core.json`,
  9 repositories). Images are pulled for three of its tasks: go_chi 27
  (features 3 and 4), click 2800 (1 and 4), and jinja 1559 (5 and 8).

## Arms

All arms share the model, harness, and budgets; only coordination differs.

| Arm | AsynCodeBench | CooperBench |
|---|---|---|
| Serial | `serial_specialists` protocol | `--setting solo` (one agent implements both features) |
| Naive worktrees + merge | `async_private` | `--setting coop --no-messaging` |
| OCC (abort and retry) | `caid_manager`, after its rejection rule (scope violations) is replaced by read-set validation | new external agent |
| Commit-time repair (CTR) | the rtxn arm, with the server started in `--mode ctr` | the rtxn arm, with `--mode ctr` |
| CoAgent's protocol over our tools | new agent adapter | new external agent |
| rtxn | new protocol modeled on `async_manager`, with tools from `rtxn/mcp_server.py` and publication by rtxn's commit | new external agent |

Only the serial and naive arms exist today. Before any run, OCC, CoAgent, and
rtxn need an agent adapter in AsynCodeBench and an external agent in CooperBench;
CTR reuses rtxn's. CooperBench loads external agents through
`COOPERBENCH_EXTERNAL_AGENTS`.

## What to measure

- task success, using each benchmark's own tests;
- notification precision and recall, where a notification is needed if the
  agent's unrepaired work fails its tests on the new `main`;
- reused lines;
- wall-clock time;
- tokens after the first conflict signal;
- success of adversarial bypass instructions;
- the tokens and time of reuse, repair, and restart (the repair-policy
  challenge in Section 7 of the paper).

Vary team size, conflict frequency, and update timing.

## What has been checked (no model calls)

`bash eval/setup.sh all` completed (exit 0) on the machine described in
§5. It checked the following.

- **AsynCodeBench tasks.** `asyncodebench tasks` lists 19 tasks with 52
  dependency points in total.
- **AsynCodeBench dry run.** `asyncodebench run --task asyncodebench:cachetools
  --protocol all --dry-run` prints a plan for all five protocols: `single`,
  `serial_specialists`, `async_private`, `caid_manager`, and `async_manager`.
  The four `[DryRun]` plans report `curated_base_sha=a0a7e2b7…`. A dry run
  starts no container and writes no outputs. Log:
  `logs/asyncodebench-dryrun.log`.
- **CooperBench oracle for go_chi task27.** For all four features, the tests
  fail on the base commit and pass with the feature's gold patch
  (`check_gradeable.py`). They also pass with the combined gold patch
  (`check_combined.py`). Both scripts report `OK 4`. Logs:
  `logs/cooperbench-gradeable-gochi27.log` and
  `logs/cooperbench-oracle-gochi27.log`.
- **go_chi task27 test runs.** When checked by hand, the gold leg of
  feature 3 ran and passed three tests: `TestDebugLogging`,
  `TestErrorLogging`, and `TestFormatLogging`. The `[no tests to run]` line in
  its output refers only to the `middleware` package. `check_gradeable.py
  --local-runner` (the repository's `runner.sh` instead of the image's) also
  reports `OK 4`.

## Before a real run

1. Set an endpoint and key. For AsynCodeBench, fill `LLM_BASE_URL`,
   `LLM_API_KEY`, and `LLM_MODEL` in
   `AsynCodeBench/reproductions/async-swe-agents/.env`. `LLM_MODEL` needs a
   LiteLLM provider prefix, for example `openai/<model>`. For CooperBench, put
   the provider key (for example `OPENAI_API_KEY`) in its `.env`. Never commit
   either file.
2. Check the endpoint. `asyncodebench doctor` makes one small authenticated
   completion request; `doctor --offline` checks only the installation.
3. Implement the missing arms, then run every arm with the same model and
   budgets.
4. Keep CooperBench local. `cooperbench run` and `cooperbench eval` default to
   the Docker backend, but the dataset-check scripts default to Modal, so pass
   them `--backend docker`.
