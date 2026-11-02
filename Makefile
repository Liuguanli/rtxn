# Reproducible experiments for rtxn. `make help` lists the targets.
PYTHON ?= python3
UV     ?= $(shell command -v uv 2>/dev/null || echo $(HOME)/.local/bin/uv)
JOBS   ?= 4
SEEDS  ?= 3
REPRO  ?= build/repro
# Machine-local settings such as PAPER_DIR (git-ignored).
-include local.mk

RECORD  := $(PYTHON) scripts/record.py
RESULTS := 'demo/results/*.csv'
NEED_PAPER_DIR = @test -n "$(PAPER_DIR)" || { echo "set PAPER_DIR, e.g. in local.mk" >&2; exit 2; }

.PHONY: help check test demo smoke bench-overhead bench-workload bench figures \
	check-readme repro sync-paper check-paper clean

help: ## List the targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-15s %s\n", $$1, $$2}'

check: test smoke check-readme ## What CI runs: tests, smoke benchmarks, README check, demo
	cd demo && $(PYTHON) -B run_demo.py all

test: ## Unit tests (standard-library unittest)
	$(PYTHON) -B -m unittest discover -s demo -p 'test_demo*.py'

demo: ## Running example, 6 modes and 27 checks (paper Table 2); recorded in logs/
	$(RECORD) --name demo --cwd demo -- $(PYTHON) -B run_demo.py all

smoke: ## Small benchmark configurations; writes only git-ignored *_quick.csv files
	cd demo && $(PYTHON) -B -m bench.overhead --quick && $(PYTHON) -B -m bench.workload --quick

bench-overhead: ## Benchmarks A and B -> demo/results/overhead_*.csv (paper Fig. 5); recorded
	$(RECORD) --name bench-overhead --cwd demo --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.overhead

bench-workload: ## Benchmark C -> demo/results/workload_*.csv (paper Fig. 6); recorded
	$(RECORD) --name bench-workload --cwd demo --outputs $(RESULTS) -- \
		$(PYTHON) -B -m bench.workload --seeds $(SEEDS) --jobs $(JOBS)

bench: bench-overhead bench-workload ## Both benchmarks (overwrites the committed results)

figures: ## figures/*.png and the README results block, from demo/results
	$(UV) run --script scripts/make_figures.py
	$(PYTHON) scripts/update_readme.py

check-readme: ## Fail if the README results block is stale; re-checks all Benchmark C runs
	$(PYTHON) scripts/update_readme.py --check

repro: ## Re-run the demo and both benchmarks in $(REPRO) and compare with demo/results
	rm -rf $(REPRO) && mkdir -p $(REPRO)
	rsync -a --exclude __pycache__ --exclude 'results/*' demo/ $(REPRO)/demo/
	$(RECORD) --name repro-demo --cwd $(REPRO)/demo -- $(PYTHON) -B run_demo.py all
	$(RECORD) --name repro-overhead --cwd $(REPRO)/demo --outputs '$(REPRO)/demo/results/*.csv' -- \
		$(PYTHON) -B -m bench.overhead
	$(RECORD) --name repro-workload --cwd $(REPRO)/demo --outputs '$(REPRO)/demo/results/*.csv' -- \
		$(PYTHON) -B -m bench.workload --seeds $(SEEDS) --jobs $(JOBS)
	$(RECORD) --name repro-compare -- $(PYTHON) scripts/compare_results.py \
		demo/results $(REPRO)/demo/results --out $(REPRO)/report.md

sync-paper: ## Copy demo/results/*.csv into $(PAPER_DIR)/demo/results
	$(NEED_PAPER_DIR)
	scripts/sync_paper.sh "$(PAPER_DIR)"

check-paper: ## Fail if the paper's CSV files differ from demo/results
	$(NEED_PAPER_DIR)
	scripts/sync_paper.sh --check "$(PAPER_DIR)"

clean: ## Remove scratch output: build/, *_quick.csv, __pycache__
	rm -rf build demo/results/*_quick.csv
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
