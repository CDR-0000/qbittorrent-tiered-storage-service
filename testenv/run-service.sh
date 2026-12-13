#!/usr/bin/env bash
# Run the service against the throwaway test qBit, using testenv/.env for the login.
# Usage (inside WSL, from the repo root): testenv/run-service.sh [--once]
set -euo pipefail
cd "$(dirname "$0")/.."
set -a
. testenv/.env
set +a
export TIERED_QBIT_URL="${QBT_URL}"
export TIERED_QBIT_PASSWORD="${QBT_PASSWORD}"
# qBit sees /data inside its container; on the WSL side that is QBT_TEST_ROOT/data.
export TIERED_QBIT_PATH_MAP="${TIERED_QBIT_PATH_MAP:-{\"/data\": \"${QBT_TEST_ROOT}/data\"}}"
export TIERED_STATE_DB_PATH="${TIERED_STATE_DB_PATH:-${QBT_TEST_ROOT}/tiered_qbit.sqlite3}"
mkdir -p testenv/logs
# Logs (INFO, timestamped) also go to testenv/logs/live.log; watch with tail -f.
"${VENV:-$HOME/.venvs/tiered-qbit}/bin/tiered-qbit" -c config.example.yaml "$@" 2>&1 | tee -a testenv/logs/live.log
exit "${PIPESTATUS[0]}"
