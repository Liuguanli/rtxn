#!/usr/bin/env bash
# A throwaway local PostgreSQL server for `make bench-scale` and `make check-pg`.
#
#   scripts/pg_local.sh start   # initdb (first time) and start; prints the URL
#   scripts/pg_local.sh url     # the URL if the server runs, else nothing
#   scripts/pg_local.sh stop    # stop the server and delete its data directory
#
# PG_BIN: PostgreSQL's bin directory (default: `pg_config --bindir`).
# PG_DIR: data and socket directory (default /tmp/rtxn-pg). PG_PORT: default 54329.
# The server listens only on a Unix socket in PG_DIR and trusts local users.
set -euo pipefail
PG_DIR="${PG_DIR:-/tmp/rtxn-pg}"
PG_PORT="${PG_PORT:-54329}"
if [ -z "${PG_BIN:-}" ]; then
  PG_BIN="$(pg_config --bindir 2>/dev/null || true)"
  [ -n "$PG_BIN" ] || PG_BIN=/opt/homebrew/opt/postgresql@18/bin
fi

url() { echo "postgresql:///rtxn?host=${PG_DIR}&port=${PG_PORT}&user=rtxn"; }
running() { [ -d "$PG_DIR/data" ] && "$PG_BIN/pg_ctl" -D "$PG_DIR/data" status >/dev/null 2>&1; }

case "${1:-}" in
  start)
    if [ ! -d "$PG_DIR/data" ]; then
      mkdir -p "$PG_DIR"
      "$PG_BIN/initdb" -D "$PG_DIR/data" -U rtxn -A trust --no-locale -E UTF8 >/dev/null
    fi
    if ! running; then
      "$PG_BIN/pg_ctl" -D "$PG_DIR/data" -w -l "$PG_DIR/server.log" start \
        -o "-k $PG_DIR -p $PG_PORT -c listen_addresses='' -c max_connections=200" >/dev/null
    fi
    "$PG_BIN/psql" -h "$PG_DIR" -p "$PG_PORT" -U rtxn -d postgres -tAc \
      "SELECT 1 FROM pg_database WHERE datname='rtxn'" | grep -q 1 \
      || "$PG_BIN/createdb" -h "$PG_DIR" -p "$PG_PORT" -U rtxn rtxn
    url ;;
  url)
    if running; then url; fi ;;
  stop)
    if running; then "$PG_BIN/pg_ctl" -D "$PG_DIR/data" -w stop >/dev/null; fi
    rm -rf "$PG_DIR" ;;
  *)
    echo "usage: $0 start|url|stop" >&2
    exit 2 ;;
esac
