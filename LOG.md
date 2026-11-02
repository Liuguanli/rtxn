# Research log

Newest entries first. Times are AEDT (UTC+11). Each recorded run has a full console
log in `logs/runs/` and a JSON line in `logs/runs.jsonl` (see `scripts/record.py`).
Template for new entries:

```
## YYYY-MM-DD HH:MM  Title
What:     what was run or changed (command, commit)
Why:      the question or the reason
Result:   numbers and verdict; links to logs/runs/... and the report
Next:     follow-up or open question
```

## 2026-11-02 21:38  Artifact repository created

What: Created this repository at `~/Projects/rtxn` from the paper folder's `demo/` and
`eval/`, copied byte for byte (checked with `diff -r`). Commit `4de8b3b`.

Why: The experiments should be reproducible by others and kept under version
control in a private GitHub repository. The paper stays in its Overleaf/Dropbox
folder. The repository lives outside Dropbox so that `.git` and run artifacts are not
synced into the Overleaf project.

Decisions:

* **Results flow one way.** The source of truth is `demo/results/*.csv` here.
  `make sync-paper` copies the files into the paper folder, whose Figures 5 and 6 read
  them through pgfplots; `make check-paper` verifies that both sets agree. The README
  figures and tables are generated from the same files, and `figures/manifest.json`
  records their checksums, so the paper, the figures, and the README cannot silently
  disagree.
* **Figures are pinned.** `scripts/make_figures.py` declares its dependencies inline
  (PEP 723) and is locked with `uv lock --script` (matplotlib 3.9.4, `exclude-newer`
  2026-11-01), so it renders the same bytes on every run.
* **Every experiment run is recorded** by `scripts/record.py` (command, time, exit code,
  Git commit, machine, SHA-256 of the outputs).
* **Commits happen at milestones** (an experiment run or a decision), each with a LOG
  entry; there is no automatic commit job.
* **Fix:** `python3 -m bench.overhead --quick` (a smoke test) used to overwrite
  `results/machine.csv`, the record of the machine behind the paper's numbers. It now
  writes `machine_quick.csv`, which is git-ignored like the other `*_quick.csv` files.

Status of the LLM-agent study (paper Section 5.4): the environment is prepared in
`eval/` (AsynCodeBench `2a639b0`, CooperBench `63b9d44`; installed under
`~/Projects/metamirror-eval`), but no agent has been run. It still needs adapters
from the benchmarks to the rtxn gateway, an API key, and a decision on model and
budget.

## Before this repository (reconstructed)

Reconstructed from file modification times and the working notes of the session
that built the prototype; there are no console logs for these runs.

| When | What |
|---|---|
| 2026-11-01 17:06-17:40 | Built the proof of concept (gateway, coordinator, validator, SQLite metadata, Git worktrees). The running example passes in all modes (`run_demo.py`, `test_demo.py`). |
| 2026-11-02 00:49-01:00 | Delta dependency check (`deps.py`, path indexes in `store.py`) with the full check kept as a reference; `test_demo_deps.py` checks that both agree on random histories. |
| 2026-11-02 01:05-01:21 | MCP server (`mcp_server.py`), its tests (`test_demo_mcp.py`), the agent skill, and the per-agent configuration generator (`agent_config.py`). |
| 2026-11-02 01:38 | **Benchmarks A and B run**: the committed `overhead_*.csv` and `machine.csv` (Apple M4, macOS 26.5.2, Python 3.9.6, Git 2.54.0, SQLite 3.51.0). |
| 2026-11-02 01:55 | Added a voluntary `abort()` to the gateway and the MCP server, needed by the "notify without repair" strategy of Benchmark C. Benchmarks A and B do not call it, so the overhead results were not re-run; `make repro` re-runs them on the current code. |
| 2026-11-02 02:16 | **Benchmark C run**: the committed `workload_*.csv` (16 configurations x 3 seeds x 5 strategies = 240 runs, 0 checker violations). |
| 2026-11-02 05:41-05:45 | Prepared the LLM-agent study environment (`eval/setup.sh`, `eval/README.md`) without running any agent. |
