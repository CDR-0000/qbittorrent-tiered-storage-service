#!/usr/bin/env bash
# Run pytest (-s -v) and append its output, timestamped, to testenv/logs/live.log.
# Service and harness logs are appended to the same file by tests/integration/conftest.py.
# Usage (inside WSL, from anywhere): testenv/run-tests.sh [pytest args...]
#   e.g. testenv/run-tests.sh tests/integration/test_tiering.py -k fifo
# Watch with: tail -f testenv/logs/live.log
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p testenv/logs
LOG=testenv/logs/live.log
echo "$(date '+%F %T') ===== pytest $* =====" >> "$LOG"
"${VENV:-$HOME/.venvs/tiered-qbit}/bin/pytest" -p no:cacheprovider -s -v "$@" 2>&1 \
  | while IFS= read -r line; do printf '%s %s\n' "$(date '+%F %T')" "$line"; done \
  | tee -a "$LOG"
exit "${PIPESTATUS[0]}"
