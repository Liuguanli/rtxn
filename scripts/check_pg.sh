#!/usr/bin/env bash
# The tests, the running example, and the stress cases with the PostgreSQL store.
#
#   scripts/check_pg.sh URL PYTHON-COMMAND...
#
# PYTHON-COMMAND must import psycopg 3 (see PG_PY in the Makefile). The stress
# results must equal the committed SQLite results, results/stress.csv, byte for byte.
set -euo pipefail
if [ $# -lt 2 ] || [ -z "$1" ]; then
  echo "usage: $0 URL PYTHON-COMMAND... (start a server with: make pg-start)" >&2
  exit 2
fi
export RTXN_STORE="$1"
shift
PY=("$@")
# Every environment creates a schema; drop those this run creates, even on failure.
mkdir -p build
"${PY[@]}" -B -c "from rtxn.pgstore import list_schemas as l; import os; print(*l(os.environ['RTXN_STORE']))" \
  > build/pg-schemas-before.txt
cleanup() {
  "${PY[@]}" -B -c "from rtxn.pgstore import drop_new_schemas as d; import os
print('check-pg: dropped', d(os.environ['RTXN_STORE'], open('build/pg-schemas-before.txt').read().split()), 'schema(s)')"
}
trap cleanup EXIT
"$@" -B -c "from rtxn.pgstore import server_version as v; import os; print(v(os.environ['RTXN_STORE']))"
"$@" -B -m unittest discover -s tests -t .
"$@" -B -m example all
"$@" -B -m example.stress all --out build/stress-pg.csv
cmp build/stress-pg.csv results/stress.csv
echo "check-pg: stress results identical to results/stress.csv (SQLite)"
