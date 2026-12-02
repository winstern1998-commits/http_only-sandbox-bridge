#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PID_FILE="$ROOT_DIR/.worker.pid"
LOG_FILE="$ROOT_DIR/worker.log"

if [[ "${1:-}" == "stop" ]]; then
  if [[ -f "$PID_FILE" ]]; then
    PID="$(cat "$PID_FILE")"
    if kill -0 "$PID" 2>/dev/null; then
      kill "$PID" 2>/dev/null || true
      sleep 0.5
      kill -9 "$PID" 2>/dev/null || true
      echo "[OK] Stopped Container Worker (PID $PID)."
    else
      echo "[INFO] Stale PID file found (PID $PID not running)."
    fi
    rm -f "$PID_FILE"
  else
    echo "[INFO] No running Container Worker PID file ($PID_FILE)."
  fi
  exit 0
fi

RELAY_URL="${RELAY_URL:-}"
WORKER_TOKEN="${WORKER_TOKEN:-}"
NODE_ID="${NODE_ID:-$(hostname)}"
WORKDIR="${BRIDGE_WORKDIR:-}"
DAEMON=0
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --relay) RELAY_URL="$2"; shift 2 ;;
    --worker-token) WORKER_TOKEN="$2"; shift 2 ;;
    --node-id) NODE_ID="$2"; shift 2 ;;
    --workdir) WORKDIR="$2"; shift 2 ;;
    --strict-workdir) EXTRA_ARGS+=("--strict-workdir"); shift ;;
    --scrub-env) EXTRA_ARGS+=("--scrub-env"); shift ;;
    --max-log-mb) EXTRA_ARGS+=("--max-log-mb" "$2"); shift 2 ;;
    --insecure-tls) EXTRA_ARGS+=("--insecure-tls"); shift ;;
    --audit-log) EXTRA_ARGS+=("--audit-log" "$2"); shift 2 ;;
    --daemon) DAEMON=1; shift ;;
    -h|--help)
      cat <<EOF
Usage: ./scripts/start_container.sh --relay <URL> --worker-token <TOKEN> [options | stop]
  stop                   Stop background daemon started with --daemon
  --relay <url>          VPS Relay URL (e.g. https://bridge.example.com:2087)
  --worker-token <tok>   WORKER_TOKEN printed by start_vps.sh
  --node-id <id>         Node identifier (default: container hostname)
  --workdir <dir>        Fallback cwd when request omits cwd (default: $HOME or /)
  --strict-workdir       Optional: restrict cwd and /file strictly inside --workdir
  --scrub-env            Strip common secret env vars from child processes
  --max-log-mb <mb>      Max log size per async job in MB (default: 50)
  --insecure-tls         Skip TLS verification for self-signed certs
  --audit-log <path>     Local JSONL audit log path
  --daemon               Run in background (PID in .worker.pid, logs in worker.log)
EOF
      exit 0
      ;;
    *) echo "[ERROR] Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$RELAY_URL" || -z "$WORKER_TOKEN" ]]; then
  echo "[ERROR] Both --relay and --worker-token are required. Run with --help for usage." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 is required (Python 3.8+)." >&2
  exit 1
fi
python3 -c 'import sys; assert sys.version_info >= (3, 8), "Python 3.8+ required"'

echo "[INFO] Checking connectivity to ${RELAY_URL}/health ..."
if ! python3 - "$RELAY_URL" << 'PYEOF'
import ssl, sys, urllib.request
url = sys.argv[1].rstrip("/") + "/health"
ctx = ssl._create_unverified_context()
try:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"},
    )
    with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
        assert resp.status == 200
except Exception as exc:
    print(f"[ERROR] Cannot reach VPS Relay at {url}: {exc}", file=sys.stderr)
    print("[HINT] Check: (1) VPS start_vps.sh is running, (2) VPS firewall & cloud security group allow the port, (3) container has outbound HTTP/HTTPS access.", file=sys.stderr)
    sys.exit(1)
PYEOF
then
  exit 1
fi

CMD=(
  python3 -m bridge.worker
  --relay "$RELAY_URL"
  --worker-token "$WORKER_TOKEN"
  --node-id "$NODE_ID"
)
if [[ -n "$WORKDIR" ]]; then
  CMD+=("--workdir" "$WORKDIR")
fi
if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
  CMD+=("${EXTRA_ARGS[@]}")
fi

if [[ "$DAEMON" -eq 1 ]]; then
  : > "$LOG_FILE"
  if command -v setsid >/dev/null 2>&1; then
    setsid "${CMD[@]}" < /dev/null >> "$LOG_FILE" 2>&1 &
  else
    nohup "${CMD[@]}" < /dev/null >> "$LOG_FILE" 2>&1 &
  fi
  WORKER_PID=$!
  echo "$WORKER_PID" > "$PID_FILE"

  CONNECTED=0
  for _ in $(seq 1 24); do
    if grep -q "\[OK\] Connected to Relay" "$LOG_FILE" 2>/dev/null; then
      CONNECTED=1
      break
    fi
    if ! kill -0 "$WORKER_PID" 2>/dev/null; then
      break
    fi
    sleep 0.25
  done

  if [[ "$CONNECTED" -eq 1 ]]; then
    CONN_LINE="$(grep "\[OK\] Connected to Relay" "$LOG_FILE" | head -n 1)"
    BANNER=$(cat <<EOF

========================================================================
[OK] Container Worker is running and connected to Relay!
========================================================================
${CONN_LINE}

Node ID:   ${NODE_ID}
Relay URL: ${RELAY_URL}
Mode:      DAEMON (PID ${WORKER_PID}, log: ${LOG_FILE})
Stop:      ./scripts/start_container.sh stop

Tip for Cloud AI Sandbox (specify node_id when multiple nodes are online):
  Bridge URL: ${RELAY_URL}
  Target Node (node_id): ${NODE_ID}
========================================================================
EOF
)
    printf '%s
' "$BANNER"
    printf '%s
' "$BANNER" >> "$LOG_FILE"
    exit 0
  else
    echo "[ERROR] Worker failed to connect within 6s. Recent log:" >&2
    tail -n 20 "$LOG_FILE" >&2 || true
    kill "$WORKER_PID" 2>/dev/null || true
    rm -f "$PID_FILE"
    exit 1
  fi
fi

echo "[INFO] Starting container worker (node_id=${NODE_ID})..."
exec "${CMD[@]}"
