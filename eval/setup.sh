#!/usr/bin/env bash
# Prepare, but do not run, the larger LLM-agent study that Section 5.4 of the
# paper names under Limitations.
#
# Clones AsynCodeBench and CooperBench at pinned commits, installs their
# Python environments, pulls a small image subset, and checks that the
# benchmarks' test oracles work. It makes no LLM call and needs no API key.
# Step `baselines` (also part of `all`) only clones STORM and Claim Plane at
# pinned commits: the CooperBench replay of paper §5.3 (bench.realbench) runs
# their code. It needs only git.
#
# Usage: bash eval/setup.sh [all|asyncodebench|cooperbench|baselines|verify]  (default: all)
# EVAL_ROOT selects the install directory (default: ~/Projects/metamirror-eval).
# Keep it outside Dropbox/Overleaf: it holds virtualenvs, datasets, and logs.
set -euo pipefail

EVAL_ROOT="${EVAL_ROOT:-$HOME/Projects/metamirror-eval}"
LOG_DIR="$EVAL_ROOT/logs"

ACB_URL="https://github.com/KaituoZhang/AsynCodeBench.git"
ACB_SHA="2a639b049f249e79eb2031876bc06a110be9ac3a" # v0.4.2
ACB_DIR="$EVAL_ROOT/AsynCodeBench"
ACB_RUNNER="$ACB_DIR/reproductions/async-swe-agents"
# The three smallest task images; never pull the apache-tvm-* tasks casually.
ACB_TASKS=(cachetools deprecated portalocker)

CB_URL="https://github.com/cooperbench/CooperBench.git"
CB_SHA="63b9d44d9f39a02fccf5bf0052db48a917a011fd"
CB_DIR="$EVAL_ROOT/CooperBench"
CB_TASK="go_chi_task/task27"
# Three of the ten core-subset images plus Redis (agent messaging). CooperBench
# refers to images by tag, so we pull tags and compare against the digests
# that were current when the environment was prepared.
CB_IMAGES=(
  "akhatua/cooperbench-go-chi:task27 sha256:ad15fb7672d97d19b9998af32ef2753b33339548c2686958767ec0547f4211c0"
  "akhatua/cooperbench-pallets-click:task2800 sha256:a80b15460f97844a8ac36cadeed51b21fcb68a726e3992374cc9d997fe397260"
  "akhatua/cooperbench-pallets-jinja:task1559 sha256:0dd982105dc8afbbee465f50796540002546c0764ca1166ff82ee015af8e58e2"
  "redis:7-alpine sha256:8da19c7399dca900c6822a1cf30f9d2285585e2c4b457ff4095b0f4500054d3f"
)

# Baselines of the CooperBench replay; bench.realbench imports their code from here.
BASE_DIR="$EVAL_ROOT/baselines"
STORM_URL="https://github.com/RISE-X-Lab/STORM.git"
STORM_SHA="6acf0b5662c5451b26edebeb4063f68d329c86ae"
CLAIM_URL="https://github.com/SkeinRank/claim-plane.git"
CLAIM_SHA="82676e587d77731aa784b447a8ce4392a5b84304"

log() { printf '[eval-setup] %s\n' "$*"; }
die() {
  printf '[eval-setup] error: %s\n' "$*" >&2
  exit 1
}

preflight() {
  local cmd
  for cmd in git uv docker; do
    command -v "$cmd" >/dev/null 2>&1 || die "missing command: $cmd"
  done
  docker info >/dev/null 2>&1 || die "Docker is not running"
  mkdir -p "$LOG_DIR"
}

# Clone URL into DIR at SHA; never move an existing checkout to another commit.
checkout_pinned() {
  local url="$1" dir="$2" sha="$3" head
  if [[ ! -d "$dir/.git" ]]; then
    log "cloning $url"
    git clone --quiet "$url" "$dir"
    git -C "$dir" checkout --quiet --detach "$sha"
  fi
  head="$(git -C "$dir" rev-parse HEAD)"
  [[ "$head" == "$sha" ]] || die "$dir is at $head, expected $sha"
}

setup_asyncodebench() {
  checkout_pinned "$ACB_URL" "$ACB_DIR" "$ACB_SHA"
  uv python find 3.12 >/dev/null 2>&1 || uv python install 3.12
  log "AsynCodeBench: pinned OpenHands SDK and virtualenvs; creates .env only if missing"
  (cd "$ACB_DIR" && ASYNCODEBENCH_SETUP_SKIP_TESTS=1 bash scripts/setup_evaluation.sh) 2>&1 |
    tee "$LOG_DIR/asyncodebench-setup.log"

  : >"$LOG_DIR/asyncodebench-pull.log"
  local task
  for task in "${ACB_TASKS[@]}"; do
    log "AsynCodeBench: pulling the digest-pinned image for $task"
    (cd "$ACB_RUNNER" && ENV_FILE="$ACB_RUNNER/.env" .venv/bin/asyncodebench images pull --task "$task") 2>&1 |
      tee -a "$LOG_DIR/asyncodebench-pull.log"
  done
}

setup_cooperbench() {
  checkout_pinned "$CB_URL" "$CB_DIR" "$CB_SHA"
  log "CooperBench: virtualenv"
  (cd "$CB_DIR" && uv sync --python 3.12 --extra dev) 2>&1 | tee "$LOG_DIR/cooperbench-install.log"
  if [[ ! -f "$CB_DIR/dataset/subsets/core.json" ]]; then
    log "CooperBench: downloading the dataset from Hugging Face"
    (cd "$CB_DIR" && .venv/bin/cooperbench prepare)
  fi

  : >"$LOG_DIR/cooperbench-pull.log"
  local entry ref digest found
  for entry in "${CB_IMAGES[@]}"; do
    read -r ref digest <<<"$entry"
    log "CooperBench: pulling $ref"
    docker pull "$ref" 2>&1 | tee -a "$LOG_DIR/cooperbench-pull.log"
    found="$(docker image inspect --format '{{join .RepoDigests " "}}' "$ref")"
    [[ " $found " == *"@$digest "* ]] ||
      log "warning: $ref now resolves to [$found], not the recorded $digest"
  done
}

setup_baselines() {
  mkdir -p "$BASE_DIR"
  checkout_pinned "$STORM_URL" "$BASE_DIR/STORM" "$STORM_SHA"
  checkout_pinned "$CLAIM_URL" "$BASE_DIR/claim-plane" "$CLAIM_SHA"
  log "baselines: STORM and Claim Plane pinned in $BASE_DIR"
}

# Runs a CooperBench dataset check on one task; every feature must report OK.
check_oracle() {
  local script="$1" logfile="$2"
  (cd "$CB_DIR" && .venv/bin/python "scripts/$script" --backend docker --workers 2 "$CB_TASK") 2>&1 |
    tee "$logfile"
  grep -qx 'OK 4' "$logfile" || die "$script on $CB_TASK did not report OK 4 (see $logfile)"
}

verify() {
  local dryrun_log="$LOG_DIR/asyncodebench-dryrun.log" plans
  log "AsynCodeBench: dry run of all five protocols (no model call, no container)"
  (
    cd "$ACB_RUNNER"
    export ENV_FILE="$ACB_RUNNER/.env"
    .venv/bin/asyncodebench tasks
    .venv/bin/asyncodebench run --task asyncodebench:cachetools --protocol all \
      --model openai/dry-run-placeholder --dry-run
  ) 2>&1 | tee "$dryrun_log"
  plans="$(grep -cE '^\[DryRun\] protocol=|"protocol": "async_manager"' "$dryrun_log" || true)"
  [[ "$plans" == 5 ]] || die "expected 5 protocol plans in $dryrun_log, found $plans"

  log "CooperBench: $CB_TASK tests must fail alone and pass with each gold feature patch"
  check_oracle check_gradeable.py "$LOG_DIR/cooperbench-gradeable-gochi27.log"
  log "CooperBench: $CB_TASK tests must also pass with the combined gold patch"
  check_oracle check_combined.py "$LOG_DIR/cooperbench-oracle-gochi27.log"
  log "environment ready; no agent was run"
}

main() {
  local step="${1:-all}"
  if [[ "$step" == baselines ]]; then
    command -v git >/dev/null 2>&1 || die "missing command: git"
    setup_baselines
    return
  fi
  preflight
  case "$step" in
  all)
    setup_asyncodebench
    setup_cooperbench
    setup_baselines
    verify
    ;;
  asyncodebench) setup_asyncodebench ;;
  cooperbench) setup_cooperbench ;;
  verify) verify ;;
  *) die "usage: $0 [all|asyncodebench|cooperbench|baselines|verify]" ;;
  esac
}

main "$@"
