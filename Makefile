# Reproducible experiments for rtxn. `make help` lists the targets.
PYTHON ?= python3
UV     ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)
JOBS   ?= 4
SEEDS  ?= 3
PILOT  ?= core
REPRO  ?= build/repro
# PostgreSQL store (Benchmark D, check-pg): URL of a running server and a Python with psycopg 3.
PG_URL ?= $(shell scripts/pg_local.sh url)
PG_PY  := $(UV) run --no-project --python $(shell command -v $(PYTHON)) --with 'psycopg[binary]==3.2.13' python
# Benchmark checkouts (CooperBench, AsynCodeBench) that eval/setup.sh installs.
EVAL_ROOT ?= $(HOME)/Projects/metamirror-eval
export EVAL_ROOT
# Machine-local settings such as PAPER_DIR (git-ignored).
-include local.mk

RECORD  := $(PYTHON) scripts/record.py
RESULTS := 'results/*.csv'
# Code that `make repro` copies into its scratch directory.
CODE    := rtxn bench example agent pilot
NEED_PAPER_DIR = @test -n "$(PAPER_DIR)" || { echo "set PAPER_DIR, e.g. in local.mk" >&2; exit 2; }
NEED_PG_URL = @test -n "$(PG_URL)" || { echo "no PostgreSQL server: run make pg-start, or set PG_URL" >&2; exit 2; }
NEED_EVAL = @test -d "$(EVAL_ROOT)/CooperBench/dataset" && test -d "$(EVAL_ROOT)/AsynCodeBench/manifests" || \
	{ echo "no CooperBench or AsynCodeBench checkout in $(EVAL_ROOT): run bash eval/setup.sh" >&2; exit 2; }

.PHONY: help check test example stress smoke bench-overhead bench-workload bench-scale bench \
	figures check-readme repro sync-paper check-paper clean pilot pilot-summary \
	pg-start pg-stop check-pg

help: ## List the targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

check: test smoke check-readme ## What CI runs: tests, smoke benchmarks, README check, example, stress cases
	$(PYTHON) -B -m example all
	$(PYTHON) -B -m example.stress all

test: ## Unit and end-to-end tests (standard-library unittest)
	$(PYTHON) -B -m unittest discover -s tests -t .

example: ## Running example, 6 modes and 27 checks (paper Table 2); recorded in logs/
	$(RECORD) --name example -- $(PYTHON) -B -m example all

stress: ## Stress cases, 37 checks (paper Table 2, bottom) -> results/stress.csv; recorded
	$(RECORD) --name stress --outputs results/stress.csv -- \
		$(PYTHON) -B -m example.stress all --out results/stress.csv

smoke: ## Small benchmark configurations (SQLite only); writes only git-ignored *_quick.csv files
	$(PYTHON) -B -m bench.overhead --quick && $(PYTHON) -B -m bench.workload --quick
	$(PYTHON) -B -m bench.scale --quick

bench-overhead: ## Benchmarks A and B -> results/overhead_*.csv (paper Fig. 4); recorded
	$(RECORD) --name bench-overhead --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.overhead

bench-workload: ## Benchmark C -> results/workload_*.csv (paper Fig. 5); recorded
	$(RECORD) --name bench-workload --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.workload --seeds $(SEEDS) --jobs $(JOBS)

bench-scale: ## Benchmark D, concurrent agents on SQLite and PostgreSQL -> results/scale*.csv; recorded
	$(NEED_PG_URL)
	$(RECORD) --name bench-scale --outputs $(RESULTS) -- \
		$(PG_PY) -B -m bench.scale --pg '$(PG_URL)'

bench: bench-overhead bench-workload bench-scale ## All benchmarks (overwrites the committed results)

pg-start: ## Start a throwaway local PostgreSQL server (scripts/pg_local.sh); prints PG_URL
	scripts/pg_local.sh start

pg-stop: ## Stop that server and delete its data directory
	scripts/pg_local.sh stop

check-pg: ## Tests, example, and stress cases on PostgreSQL; stress must equal SQLite's; recorded
	$(NEED_PG_URL)
	$(RECORD) --name check-pg -- scripts/check_pg.sh '$(PG_URL)' $(PG_PY)

pilot: ## LLM pilot, PILOT=core|occ|adversarial|all (Copilot CLI; costs AI credits; not in check)
	$(RECORD) --name pilot-$(PILOT) -- $(PYTHON) -B -m pilot.run --set $(PILOT)

pilot-summary: ## results/pilot*.csv, pilot_traces.md (paper Table 3), from logs/pilot/
	$(PYTHON) -B -m pilot.summarize

figures: ## figures/*.png and the README results block, from results/
	$(UV) run --script scripts/make_figures.py
	$(PYTHON) scripts/update_readme.py

check-readme: ## Fail if the README results block is stale; re-checks all Benchmark C runs
	$(PYTHON) scripts/update_readme.py --check

repro: ## Re-run all but new pilot sessions and container test runs in $(REPRO); compare with results/ (needs PostgreSQL, eval/setup.sh)
	$(NEED_PG_URL)
	$(NEED_EVAL)
	rm -rf $(REPRO) && mkdir -p $(REPRO)/results $(REPRO)/logs
	rsync -a --exclude __pycache__ $(CODE) $(REPRO)/
	rsync -a logs/pilot logs/cooperbench_gold $(REPRO)/logs/
	$(RECORD) --name repro-cooperbench-static --cwd $(REPRO) --outputs '$(REPRO)/results/cooperbench_*.csv' -- \
		$(PYTHON) -B -m bench.cooperbench_static
	$(RECORD) --name repro-cooperbench-gold --cwd $(REPRO) --outputs '$(REPRO)/results/cooperbench_gold_*.csv' -- \
		$(PYTHON) -B -m bench.cooperbench_gold --from-log
	$(RECORD) --name repro-asyncodebench-static --cwd $(REPRO) --outputs '$(REPRO)/results/asyncodebench_*.csv' -- \
		$(PYTHON) -B -m bench.asyncodebench_static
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
