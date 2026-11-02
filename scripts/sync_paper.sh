#!/usr/bin/env bash
# Copy the CSV files that the paper's plots read (demo/results/*.csv) into the
# paper folder, or with --check only list the files that differ.
#
#   scripts/sync_paper.sh [--check] PAPER_DIR      (or: make sync-paper / make check-paper)
set -euo pipefail

check=0
if [[ "${1:-}" == "--check" ]]; then
  check=1
  shift
fi
paper_dir="${1:?usage: scripts/sync_paper.sh [--check] PAPER_DIR}"
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
src="$repo_root/demo/results"
dst="$paper_dir/demo/results"

if [[ ! -f "$paper_dir/VLDB.tex" ]]; then
  echo "error: $paper_dir does not contain VLDB.tex" >&2
  exit 2
fi

differs=0
for file in "$src"/*.csv; do
  name="$(basename "$file")"
  [[ "$name" == *_quick.csv ]] && continue
  cmp -s "$file" "$dst/$name" && continue
  differs=1
  if (( check )); then
    echo "differs: $name"
  else
    mkdir -p "$dst"
    cp "$file" "$dst/$name"
    echo "updated: $dst/$name"
  fi
done

if (( ! differs )); then
  echo "paper CSV files are up to date ($dst)"
elif (( ! check )); then
  echo "rebuild the paper to refresh its plots"
fi
if (( check )); then
  exit "$differs"
fi
