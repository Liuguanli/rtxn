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

## 2026-11-02 23:10  Flat layout and MIT license; reproduction passes again

What: Commit `e7341b3` replaced `demo/` with a flat layout and added the MIT
license (`LICENSE`, "The rtxn authors"). Paths moved: `demo/rtxn` to `rtxn/`,
`demo/bench` to `bench/`, `demo/results` to `results/`, `demo/agent` to `agent/`,
`demo/run_demo.py` to `example/__main__.py`, `demo/scenario.py`,
`demo/schedules.py`, and `demo/acceptance/` to `example/`, and `demo/test_*.py` to
`tests/`; `make demo` is now `make example`. Older entries keep the old paths.
Then `make repro` at `e7341b3` (clean tree).

Why: "Demo" read as a toy, but this code is the prototype that the paper measures.
The paper now names this repository in its PVLDB Artifact Availability block, so
the code needs a license before the repository is made public.

Result: **PASS.** All 9 result files match on every count with 0 mismatches,
including all 240 Benchmark C runs; the running example passed 27/27 checks. Timing
ratios (re-run/committed): every value behind Figure 5 within 0.84 to 1.05;
Benchmark C wall-clock medians 0.80 to 0.88, and Figure 6 plots only counts.
Durations: example 8.7 s, overhead 159 s, workload 643 s; 13 min 31 s in total.
Logs are in `logs/runs/20261102T1155*` and `logs/runs/20261102T115754Z-repro-workload.log`;
the report is in `logs/runs/20261102T120837Z-repro-compare.log`. CI passed on
`e7341b3`.

Paper: the availability block pushed two lines of the body onto page 9. Ten small
cuts to the prose, with no number or claim changed, end the body on page 8 again
with about five lines to spare.

Next: make the repository public before submitting (GitHub settings, or
`gh repo edit Liuguanli/rtxn --visibility public --accept-visibility-change-consequences`).

## 2026-11-02 22:10  First full reproduction: every count matches

What: `make repro` at `de2b48d` (clean tree). It re-ran the running example and
Benchmarks A, B, and C (3 seeds, 4 jobs) in a scratch copy, `build/repro/`, and
compared the new CSV files with `demo/results`.

Why: Check that the committed results, and with them the paper's Figures 5 and 6,
follow from the committed code.

Result: **PASS.** All 9 result files match on every count with 0 mismatches,
including all 240 Benchmark C runs (4,080 cells of `workload_raw.csv`); the demo
passed 27/27 checks. Timings, as re-run/committed medians per column:

* Benchmarks A and B: 0.93 to 1.04, with every value behind Figure 5 within 0.88 to
  1.09, so Figure 5 reproduces.
* Benchmark C wall-clock times: 0.75 to 0.86 (this run was faster). The paper and
  the README report only counts for Benchmark C, so nothing reported changes.

The committed overhead files predate `Session.abort()` (see below). The re-run used
the current code and matched every count, so the later code does not change
Benchmarks A and B. Durations on the Apple M4: demo 9.1 s, overhead 161 s, workload
630 s; 13 min 21 s from start to verdict. The README's reproduce table now lists them. Logs are
in `logs/runs/20261102T10*` and `logs/runs/20261102T111002Z-repro-compare.log`; the
compare log contains the full report, since `build/` is not committed.

Next: re-run `make repro` after any change to `demo/rtxn/` or `demo/bench/`.

## 2026-11-02 22:03  Paper folder holds only the plotted CSV files

What: Removed the copy of the code from the paper's Overleaf/Dropbox folder
(`demo/`'s code and `eval/`). Kept `demo/results/*.csv`, which Figures 5 and 6 read,
and replaced `demo/README.md` with a pointer to this repository. Before the removal,
`diff -rq` showed that every removed file was identical to commit `4de8b3b`, so
nothing was lost. The availability-URL TODO in `VLDB.tex` now names this repository.

Why: One source of truth. The copy had already diverged (it lacked `09271be`), and
the Overleaf project does not need the code.

Result: The paper still builds: 10 pages, body ending on page 8, with Figures 5 and 6
drawn from the CSV files. `make check-paper` reports the paper's CSV files up to date.

## 2026-11-02 21:58  Private GitHub repository and CI

What: Created the private repository https://github.com/Liuguanli/rtxn
(`gh repo create --private`) and pushed `main` at `de2b48d`.
`.github/workflows/ci.yml` runs `make check` on every push and pull request.

Result: The first CI run (41432834898) passed on ubuntu-24.04 with Python 3.9.25 and
3.13.17, Git 2.56.0, and SQLite 3.45.1. It ran 7 unit tests, the smoke benchmarks
(5 runs, 0 violations), the README and figure check, and the demo, each job in under
a minute. The artifact therefore also runs on Linux, with a newer Git and an older
SQLite than the measurement machine.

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
