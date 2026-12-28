#!/usr/bin/env bash
set -euo pipefail
EVENT="${1:?usage: rtxn-hook.sh <start|prompt|pre|post|stop|end>}"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHONPATH="${SELF_DIR}${PYTHONPATH:+:$PYTHONPATH}" exec python3 -B -m rtxn hook "$EVENT"
