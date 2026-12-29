# Reproducible experiments for rtxn. `make help` lists the targets.
PYTHON ?= python3
UV     ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)
JOBS   ?= 4
SEEDS  ?= 3
PILOT  ?= core
REPRO  ?= build/repro
# PostgreSQL store (bench-scale, check-pg): URL of a running server and a Python with psycopg 3.
PG_URL ?= $(shell scripts/pg_local.sh url)
PG_PY  := $(UV) run --no-project --python $(shell command -v $(PYTHON)) --with 'psycopg[binary]==3.2.13' python
# Benchmark checkouts (CooperBench, AsynCodeBench) and the baselines of the CooperBench
# replay (STORM, Claim Plane) that eval/setup.sh installs.
EVAL_ROOT ?= $(HOME)/Projects/metamirror-eval
export EVAL_ROOT
# The CooperBench replay imports STORM and Claim Plane, which need Python 3.10 or later.
REPLAY_PY ?= $(UV) run --no-project --python 3.12 python
# bench-store: the same Python, with psycopg for its PostgreSQL store.
STORE_PY ?= $(UV) run --no-project --python 3.12 --with 'psycopg[binary]==3.2.13' python
# Machine-local settings such as PAPER_DIR (git-ignored).
-include local.mk

RECORD  := $(PYTHON) scripts/record.py
RESULTS := 'results/*.csv'
# Code that `make repro` copies into its scratch directory.
CODE    := rtxn bench example agent pilot formal
NEED_PAPER_DIR = @test -n "$(PAPER_DIR)" || { echo "set PAPER_DIR, e.g. in local.mk" >&2; exit 2; }
NEED_PG_URL = @test -n "$(PG_URL)" || { echo "no PostgreSQL server: run make pg-start, or set PG_URL" >&2; exit 2; }
NEED_EVAL = @test -d "$(EVAL_ROOT)/CooperBench/dataset" && test -d "$(EVAL_ROOT)/AsynCodeBench/manifests" || \
	{ echo "no CooperBench or AsynCodeBench checkout in $(EVAL_ROOT): run bash eval/setup.sh" >&2; exit 2; }
NEED_BASELINES = @test -d "$(EVAL_ROOT)/baselines/STORM" && test -d "$(EVAL_ROOT)/baselines/claim-plane" || \
	{ echo "no STORM or Claim Plane checkout in $(EVAL_ROOT)/baselines: run bash eval/setup.sh baselines" >&2; exit 2; }

.PHONY: help check test verify example stress smoke bench-overhead bench-workload bench-scale \
	bench-cooperbench bench-xfile bench-consistency bench-lifecycle bench-paper bench-retention bench-handoff bench-projection bench-scan bench-robust bench-forge bench-agents bench-store bench figures \
	check-readme audit-paper frontier-summary repro sync-paper check-paper clean pilot pilot-summary pg-start pg-stop \
	check-pg

help: ## List the targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

check: test smoke check-readme ## What CI runs: tests, smoke benchmarks, results check (EXPERIMENTS.md, figures), example, stress cases
	$(PYTHON) -B -m example all
	$(PYTHON) -B -m example.stress all

bench-consistency: ## Paired consistency checks: pinned MemTX and DUNE, CoAgent v2 models, no LLM calls
	$(REPLAY_PY) -B -m bench.consistency --fetch

bench-lifecycle: ## Fixed assignments, repeated source changes, view checks and recovery, no LLM calls
	$(REPLAY_PY) -B -m bench.lifecycle --fetch

bench-paper: ## Same 200 AsynCodeBench schedules across file, memory and protocol interfaces
	$(REPLAY_PY) -B -m bench.paper_replay --fetch --workers $(JOBS)

bench-retention: ## Isolate push and output retention on the 200 paper schedules
	$(REPLAY_PY) -B -m bench.retention --fetch --workers $(JOBS)

bench-handoff: ## Inspect the original pin, pull result and notice across registration and recovery
	@$(PYTHON) -B -m bench.handoff --declared

test: ## Unit and end-to-end tests (standard-library unittest)
	$(PYTHON) -B -m unittest discover -s tests -t .

verify: ## Exhaustive TLA+ / TLC model checking of Baseline Git vs. Proposed rtxn -> results/formal_verification.csv, formal/traces/*.log; recorded
	$(RECORD) --name verify --outputs results/formal_verification.csv -- \
		$(PYTHON) -B -m formal.check --tlc --out results/formal_verification.csv --traces-dir formal/traces

example: ## Code example, 6 modes and 27 checks (paper §5.1); recorded in logs/
	$(RECORD) --name example -- $(PYTHON) -B -m example all

stress: ## Stress cases, 37 checks (paper §5.1) -> results/stress.csv; recorded
	$(RECORD) --name stress --outputs results/stress.csv -- \
		$(PYTHON) -B -m example.stress all --out results/stress.csv

smoke: ## Small benchmark configurations (SQLite only); writes only git-ignored *_quick.csv files
	$(PYTHON) -B -m bench.overhead --quick && $(PYTHON) -B -m bench.workload --quick
	$(PYTHON) -B -m bench.scale --quick

bench-overhead: ## Overhead vs repository size and fan-out -> results/overhead_*.csv (paper Fig. 5a, b); recorded
	$(RECORD) --name bench-overhead --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.overhead

bench-workload: ## Synthetic six-strategy workload -> results/workload_*.csv (not in the paper); recorded
	$(RECORD) --name bench-workload --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.workload --seeds $(SEEDS) --jobs $(JOBS)

bench-scale: ## Concurrent agents on SQLite and PostgreSQL -> results/scale*.csv (paper Fig. 5c); recorded
	$(NEED_PG_URL)
	$(RECORD) --name bench-scale --outputs $(RESULTS) -- \
		$(PG_PY) -B -m bench.scale --pg '$(PG_URL)'

bench-cooperbench: ## CooperBench replay, 8 methods -> results/realbench_*.csv (paper §5.2, Figs. 6, 7; ~2 h with JOBS=8); recorded
	$(NEED_BASELINES)
	$(RECORD) --name bench-cooperbench --outputs $(RESULTS) -- \
		$(REPLAY_PY) -B -m bench.realbench --workers $(JOBS)
	$(RECORD) --name bench-cooperbench-summary --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.realbench_summary

bench-xfile: ## Unforced cross-file AsynCodeBench replay + CoAgent CooperBench comparison -> results/xfile_asyncodebench.csv, coagent_cooperbench.csv; recorded
	$(NEED_EVAL)
	$(NEED_BASELINES)
	$(RECORD) --name bench-xfile --outputs $(RESULTS) -- \
		$(REPLAY_PY) -B -m bench.xfile

bench-projection: ## CooperBench Python AST projection pass + recorded live projection summaries -> results/projection_*.csv; recorded
	$(RECORD) --name bench-projection --outputs $(RESULTS) -- \
		$(REPLAY_PY) -B -m bench.projection_eval --from-log

bench-scan: ## 5-step staleness overhead across 9 programmatic methods + recorded LLM scans -> results/scan_compare_*.csv; recorded
	$(NEED_PG_URL)
	$(NEED_BASELINES)
	$(RECORD) --name bench-scan --outputs $(RESULTS) -- \
		$(STORE_PY) -B -m bench.scan_compare --pg '$(PG_URL)' --from-log

bench-robust: ## Replay with one change: ablation, crashes, a dead agent, order check, k = 10, 12 -> results/robust_*.csv (paper §5.3, Table 2; ~50 min with JOBS=8; after bench-cooperbench); recorded
	$(NEED_BASELINES)
	$(RECORD) --name bench-robust --outputs $(RESULTS) -- \
		$(REPLAY_PY) -B -m bench.robust --workers $(JOBS)
	$(RECORD) --name bench-robust-summary --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.robust_summary

bench-forge: ## 27 forged-metadata attacks on rtxn, STORM, and Claim Plane -> results/forge_matrix.csv (paper §5.3, Table 2; 5 s); recorded
	$(NEED_BASELINES)
	$(RECORD) --name bench-forge --outputs $(RESULTS) -- \
		$(REPLAY_PY) -B -m bench.forge

bench-agents: ## 2 to 64 agents on STORM's Manager and on rtxn -> results/storm_scale.csv, rtxn_scale.csv (paper §5.3; ~20 min); recorded
	$(NEED_BASELINES)
	$(RECORD) --name bench-agents-storm --outputs $(RESULTS) -- \
		$(REPLAY_PY) -B -m bench.storm_scale
	$(RECORD) --name bench-agents-rtxn --outputs $(RESULTS) -- \
		$(REPLAY_PY) -B -m bench.rtxn_scale --validators tests,none

bench-store: ## One commit protocol on SQLite, PostgreSQL, JSON files, and per-agent logs -> results/store_ablation*.csv (paper §5.5, Fig. 5d; 14 min); recorded
	$(NEED_PG_URL)
	$(RECORD) --name bench-store --outputs $(RESULTS) -- \
		$(STORE_PY) -B -m bench.store_ablation --pg '$(PG_URL)'

bench: bench-overhead bench-workload bench-scale bench-cooperbench bench-robust bench-forge bench-agents bench-store ## All benchmarks, in this order (overwrites the committed results)

pg-start: ## Start a throwaway local PostgreSQL server (scripts/pg_local.sh); prints PG_URL
	scripts/pg_local.sh start

pg-stop: ## Stop that server and delete its data directory
	scripts/pg_local.sh stop

check-pg: ## Tests, example, and stress cases on PostgreSQL; stress must equal SQLite's; recorded
	$(NEED_PG_URL)
	$(RECORD) --name check-pg -- scripts/check_pg.sh '$(PG_URL)' $(PG_PY)

pilot: ## LLM pilot, PILOT=core|occ|adversarial|all (Copilot CLI; costs AI credits; not in check)
	$(RECORD) --name pilot-$(PILOT) -- $(PYTHON) -B -m pilot.run --set $(PILOT)

pilot-summary: ## results/pilot*.csv, pilot_traces.md (paper §5.4), from logs/pilot/
	$(PYTHON) -B -m pilot.summarize

figures: ## figures/*.png and the generated results in EXPERIMENTS.md, from results/
	$(UV) run --script scripts/make_figures.py
	$(PYTHON) scripts/update_readme.py

audit-paper: ## Verify archived trials, savings, TLC traces and benchmark manifests without network or models
	$(PYTHON) -B -m scripts.audit_section4

check-readme: audit-paper ## Fail if the generated results in EXPERIMENTS.md are stale; re-checks the synthetic-workload runs, 3-model frontier vs. 4-model archive summaries, and the invariants of the replay, robustness, forgery, many-agent, and store benchmarks
	$(PYTHON) scripts/update_readme.py --check
	$(PYTHON) -B scripts/frontier_summary.py --check

frontier-summary: ## Print 3-model frontier paper cohort vs. 4-model archive summary from results/ and logs/
	$(PYTHON) -B scripts/frontier_summary.py

repro: ## Re-run all but new LLM sessions and container test runs in $(REPRO); compare with results/ (needs PostgreSQL, eval/setup.sh incl. baselines)
	$(NEED_PG_URL)
	$(NEED_EVAL)
	$(NEED_BASELINES)
	rm -rf $(REPRO) && mkdir -p $(REPRO)/results $(REPRO)/logs
	rsync -a --exclude __pycache__ $(CODE) $(REPRO)/
	rsync -a logs/pilot logs/native logs/cooper logs/fig1 logs/notes logs/unbarriered logs/equal_gate logs/projection_pilot logs/scan_compare logs/cooperbench_gold logs/realbench_base $(REPRO)/logs/
	$(RECORD) --name repro-cooperbench-static --cwd $(REPRO) --outputs '$(REPRO)/results/cooperbench_*.csv' -- \
		$(PYTHON) -B -m bench.cooperbench_static
	$(RECORD) --name repro-cooperbench-gold --cwd $(REPRO) --outputs '$(REPRO)/results/cooperbench_gold_*.csv' -- \
		$(PYTHON) -B -m bench.cooperbench_gold --from-log
	$(RECORD) --name repro-cooperbench-replay --cwd $(REPRO) --outputs '$(REPRO)/results/realbench_*.csv' -- \
		$(REPLAY_PY) -B -m bench.realbench --workers $(JOBS)
	$(RECORD) --name repro-cooperbench-summary --cwd $(REPRO) --outputs '$(REPRO)/results/realbench_*.csv' -- \
		$(PYTHON) -B -m bench.realbench_summary
	$(RECORD) --name repro-robust --cwd $(REPRO) --outputs '$(REPRO)/results/robust_*.csv' -- \
		$(REPLAY_PY) -B -m bench.robust --workers $(JOBS)
	$(RECORD) --name repro-robust-summary --cwd $(REPRO) --outputs '$(REPRO)/results/*.csv' -- \
		$(PYTHON) -B -m bench.robust_summary
	$(RECORD) --name repro-forge --cwd $(REPRO) --outputs '$(REPRO)/results/forge_matrix.csv' -- \
		$(REPLAY_PY) -B -m bench.forge
	$(RECORD) --name repro-agents-storm --cwd $(REPRO) --outputs '$(REPRO)/results/storm_scale.csv' -- \
		$(REPLAY_PY) -B -m bench.storm_scale
	$(RECORD) --name repro-agents-rtxn --cwd $(REPRO) --outputs '$(REPRO)/results/rtxn_scale.csv' -- \
		$(REPLAY_PY) -B -m bench.rtxn_scale --validators tests,none
	$(RECORD) --name repro-store --cwd $(REPRO) --outputs '$(REPRO)/results/store_ablation*.csv' -- \
		$(STORE_PY) -B -m bench.store_ablation --pg '$(PG_URL)'
	$(RECORD) --name repro-asyncodebench-static --cwd $(REPRO) --outputs '$(REPRO)/results/asyncodebench_*.csv' -- \
		$(PYTHON) -B -m bench.asyncodebench_static
	$(RECORD) --name repro-xfile --cwd $(REPRO) --outputs '$(REPRO)/results/xfile_asyncodebench.csv' \
		--outputs '$(REPRO)/results/coagent_cooperbench.csv' -- \
		$(REPLAY_PY) -B -m bench.xfile
	$(RECORD) --name repro-example --cwd $(REPRO) -- $(PYTHON) -B -m example all
	$(RECORD) --name repro-stress --cwd $(REPRO) --outputs '$(REPRO)/results/*.csv' -- \
		$(PYTHON) -B -m example.stress all --out results/stress.csv
	$(RECORD) --name repro-overhead --cwd $(REPRO) --outputs '$(REPRO)/results/*.csv' -- \
		$(PYTHON) -B -m bench.overhead
	$(RECORD) --name repro-workload --cwd $(REPRO) --outputs '$(REPRO)/results/*.csv' -- \
		$(PYTHON) -B -m bench.workload --seeds $(SEEDS) --jobs $(JOBS)
	$(RECORD) --name repro-scale --cwd $(REPRO) --outputs '$(REPRO)/results/*.csv' -- \
		$(PG_PY) -B -m bench.scale --pg '$(PG_URL)'
	$(RECORD) --name repro-pilot-summary --cwd $(REPRO) --outputs '$(REPRO)/results/pilot*.csv' -- \
		$(PYTHON) -B -m pilot.summarize --logs logs/pilot --out results
	$(RECORD) --name repro-native-summary --cwd $(REPRO) --outputs '$(REPRO)/results/native*' -- \
		$(PYTHON) -B -m pilot.native_summary --logs logs/native --out results
	$(RECORD) --name repro-cooper-summary --cwd $(REPRO) --outputs '$(REPRO)/results/cooper.csv' \
		--outputs '$(REPRO)/results/cooper_*' -- \
		$(PYTHON) -B -m pilot.cooper_summary --logs logs/cooper --out results
	$(RECORD) --name repro-fig1-summary --cwd $(REPRO) --outputs '$(REPRO)/results/fig1*' -- \
		$(PYTHON) -B -m pilot.fig1_summary --logs logs/fig1 --out results
	$(RECORD) --name repro-notes-summary --cwd $(REPRO) --outputs '$(REPRO)/results/notes*' -- \
		$(PYTHON) -B -m pilot.notes_summary --logs logs/notes --out results
	$(RECORD) --name repro-unbarriered-summary --cwd $(REPRO) --outputs '$(REPRO)/results/unbarriered_*.csv' -- \
		$(PYTHON) -B -m bench.unbarriered_live --from-log --logs logs/unbarriered
	$(RECORD) --name repro-equal-gate-summary --cwd $(REPRO) --outputs '$(REPRO)/results/equal_gate_*.csv' -- \
		$(PYTHON) -B -m bench.equal_gate_live --from-log --logs logs/equal_gate
	$(RECORD) --name repro-projection --cwd $(REPRO) --outputs '$(REPRO)/results/projection_*.csv' -- \
		$(REPLAY_PY) -B -m bench.projection_eval --from-log --logs logs/projection_pilot
	$(RECORD) --name repro-scan-compare --cwd $(REPRO) --outputs '$(REPRO)/results/scan_compare_*.csv' -- \
		$(STORE_PY) -B -m bench.scan_compare --pg '$(PG_URL)' --from-log --logs logs/scan_compare
	$(RECORD) --name repro-formal --cwd $(REPRO) --outputs '$(REPRO)/results/formal_verification.csv' -- \
		$(PYTHON) -B -m formal.check --tlc --out results/formal_verification.csv
	$(RECORD) --name repro-compare -- $(PYTHON) scripts/compare_results.py \
		results $(REPRO)/results --out $(REPRO)/report.md

sync-paper: ## Copy results/*.csv into $(PAPER_DIR)/results
	$(NEED_PAPER_DIR)
	scripts/sync_paper.sh "$(PAPER_DIR)"

check-paper: ## Fail if the paper's CSV files differ from results/
	$(NEED_PAPER_DIR)
	scripts/sync_paper.sh --check "$(PAPER_DIR)"

clean: ## Remove scratch output: build/, *_quick.csv, __pycache__
	rm -rf build results/*_quick.csv
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
