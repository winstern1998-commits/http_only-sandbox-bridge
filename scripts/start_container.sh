#!/usr/bin/env bash
# Thin compatibility wrapper around the standalone bridge/worker.py entrypoint.
# Preferred zero-git usage inside containers:
#   curl -fsSL <RELAY_URL>/bootstrap/worker.py -o /tmp/sandbox_worker.py
#   python3 /tmp/sandbox_worker.py --relay <RELAY_URL> --worker-token <TOKEN> --scrub-env --daemon
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKER_PY="$ROOT_DIR/bridge/worker.py"
PID_FILE="${WORKER_PID_FILE:-$ROOT_DIR/.worker.pid}"
LOG_FILE="${WORKER_LOG_FILE:-$ROOT_DIR/worker.log}"

if [[ "${1:-}" == "stop" ]]; then
  exec python3 "$WORKER_PY" --stop --pid-file "$PID_FILE"
elif [[ "${1:-}" == "status" ]]; then
  exec python3 "$WORKER_PY" --status --pid-file "$PID_FILE" --log-file "$LOG_FILE"
else
  exec python3 "$WORKER_PY" --pid-file "$PID_FILE" --log-file "$LOG_FILE" "$@"
fi
