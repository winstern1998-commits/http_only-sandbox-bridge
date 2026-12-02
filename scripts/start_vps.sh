#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PID_FILE="$ROOT_DIR/.relay.pid"
LOG_FILE="$ROOT_DIR/relay.log"

if [[ "${1:-}" == "stop" ]]; then
  if [[ -f "$PID_FILE" ]]; then
    PID="$(cat "$PID_FILE")"
    if kill -0 "$PID" 2>/dev/null; then
      kill "$PID" 2>/dev/null || true
      sleep 0.5
      kill -9 "$PID" 2>/dev/null || true
      echo "[OK] Stopped VPS Relay (PID $PID)."
    else
      echo "[INFO] Stale PID file found (PID $PID not running)."
    fi
    rm -f "$PID_FILE"
  else
    echo "[INFO] No running VPS Relay PID file ($PID_FILE)."
  fi
  exit 0
fi

HOST="${RELAY_HOST:-0.0.0.0}"
PORT="${RELAY_PORT:-8765}"
PUBLIC_URL="${PUBLIC_URL:-}"
CLIENT_TOKEN="${CLIENT_TOKEN:-}"
WORKER_TOKEN="${WORKER_TOKEN:-}"
CLIENT_TOKEN_TTL="${CLIENT_TOKEN_TTL:-604800}" # Default: 7 days
AUDIT_LOG="${RELAY_AUDIT_LOG:-$ROOT_DIR/relay_audit.jsonl}"
DAEMON=0
TRUST_PROXY=0
RATE_LIMIT="${RELAY_RATE_LIMIT_FAILURES:-15}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --public-url) PUBLIC_URL="$2"; shift 2 ;;
    --client-token) CLIENT_TOKEN="$2"; shift 2 ;;
    --worker-token) WORKER_TOKEN="$2"; shift 2 ;;
    --ttl) CLIENT_TOKEN_TTL="$2"; shift 2 ;;
    --audit-log) AUDIT_LOG="$2"; shift 2 ;;
    --rate-limit) RATE_LIMIT="$2"; shift 2 ;;
    --trust-proxy) TRUST_PROXY=1; shift ;;
    --daemon) DAEMON=1; shift ;;
    -h|--help)
      cat <<EOF
Usage: ./scripts/start_vps.sh [options | stop]
  stop                   Stop background daemon started with --daemon
  --host <ip>            Bind address (default: 0.0.0.0; use 127.0.0.1 behind Caddy/Nginx)
  --port <port>          Listen port (default: 8765)
  --public-url <url>     Public URL shown in instructions (e.g. https://bridge.example.com:2087)
  --client-token <tok>   Fixed CLIENT_TOKEN for cloud sandboxes (auto-generated if omitted)
  --worker-token <tok>   Fixed WORKER_TOKEN for container workers (auto-generated if omitted)
  --ttl <seconds>        CLIENT_TOKEN expiration in seconds (default: 604800 = 7d, 0 = never)
  --rate-limit <n>       Max 401 failures/IP/min before temporary 429 ban (default: 15, 0 = off)
  --trust-proxy          Trust CF-Connecting-IP / X-Forwarded-For (auto-enabled when --host 127.0.0.1)
  --daemon               Run in background (PID in .relay.pid, logs in relay.log)
  --audit-log <path>     Audit log JSONL path (default: ./relay_audit.jsonl)
EOF
      exit 0
      ;;
    *) echo "[ERROR] Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ "$HOST" == "127.0.0.1" ]]; then
  TRUST_PROXY=1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[ERROR] python3 is required (Python 3.8+)." >&2
  exit 1
fi
python3 -c 'import sys; assert sys.version_info >= (3, 8), "Python 3.8+ required"'

if [[ -z "$CLIENT_TOKEN" ]]; then
  CLIENT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
fi
if [[ -z "$WORKER_TOKEN" ]]; then
  WORKER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
fi

if [[ -z "$PUBLIC_URL" ]]; then
  DETECTED_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  if [[ -n "$DETECTED_IP" ]]; then
    PUBLIC_URL="http://${DETECTED_IP}:${PORT}"
  else
    PUBLIC_URL="http://<YOUR_VPS_PUBLIC_IP>:${PORT}"
  fi
fi

CMD=(
  python3 -m bridge.relay
  --host "$HOST"
  --port "$PORT"
  --client-token "$CLIENT_TOKEN"
  --worker-token "$WORKER_TOKEN"
  --client-token-ttl "$CLIENT_TOKEN_TTL"
  --rate-limit-failures "$RATE_LIMIT"
  --audit-log "$AUDIT_LOG"
)
if [[ "$TRUST_PROXY" -eq 1 ]]; then
  CMD+=("--trust-proxy")
fi

# Pre-check: fail fast if the target port is already occupied
if python3 - "$HOST" "$PORT" << 'PYCHK'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
probe_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(1.0)
try:
    in_use = (s.connect_ex((probe_host, port)) == 0)
finally:
    s.close()
sys.exit(0 if in_use else 1)
PYCHK
then
  echo "[ERROR] Port ${PORT} is already in use on ${HOST}." >&2
  echo "[HINT] Stop the previous relay first (./scripts/start_vps.sh stop) or check: ss -ltnp | grep :${PORT}" >&2
  exit 1
fi

if [[ "$DAEMON" -eq 1 ]]; then
  : > "$LOG_FILE"
  if command -v setsid >/dev/null 2>&1; then
    setsid "${CMD[@]}" < /dev/null >> "$LOG_FILE" 2>&1 &
  else
    nohup "${CMD[@]}" < /dev/null >> "$LOG_FILE" 2>&1 &
  fi
  RELAY_PID=$!
  echo "$RELAY_PID" > "$PID_FILE"
else
  "${CMD[@]}" &
  RELAY_PID=$!
  cleanup() {
    if kill -0 "$RELAY_PID" 2>/dev/null; then
      kill "$RELAY_PID" 2>/dev/null || true
      wait "$RELAY_PID" 2>/dev/null || true
    fi
  }
  trap cleanup INT TERM EXIT
fi

READY=0
for _ in $(seq 1 20); do
  if ! kill -0 "$RELAY_PID" 2>/dev/null; then
    break
  fi
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/health', timeout=2).read()" >/dev/null 2>&1; then
    if kill -0 "$RELAY_PID" 2>/dev/null; then
      READY=1
      break
    fi
  fi
  sleep 0.25
done

if [[ "$READY" -ne 1 ]]; then
  echo "[ERROR] Relay failed to start on ${HOST}:${PORT}." >&2
  if [[ "$DAEMON" -eq 1 && -f "$LOG_FILE" ]]; then
    echo "--- relay.log ---" >&2
    tail -n 20 "$LOG_FILE" >&2 || true
    rm -f "$PID_FILE"
  fi
  exit 1
fi

if [[ "$DAEMON" -eq 1 ]]; then
  MODE_LINES=$(cat <<EOF
Mode: DAEMON (PID ${RELAY_PID}, log: ${LOG_FILE})
Stop: ./scripts/start_vps.sh stop
========================================================================
EOF
)
else
  MODE_LINES=$(cat <<EOF
Press Ctrl+C to stop the relay and revoke access immediately.
========================================================================
EOF
)
fi

BANNER=$(cat <<EOF

========================================================================
[OK] VPS Relay is running and passed local /health check!
========================================================================

1. Run this command inside your target container:

   ./scripts/start_container.sh \\
     --relay "${PUBLIC_URL}" \\
     --worker-token "${WORKER_TOKEN}" \\
     --scrub-env \\
     --daemon

2. Once the container prints [OK], send this to your HTTP-only Cloud AI Sandbox:

   Bridge URL: ${PUBLIC_URL}
   Client Token: ${CLIENT_TOKEN}
   MCP Endpoint: POST ${PUBLIC_URL}/mcp (Authorization: Bearer <Client Token>)
   (Read GET ${PUBLIC_URL}/help for full REST & MCP API usage)

Audit log: ${AUDIT_LOG}
${MODE_LINES}
EOF
)

printf '%s
' "$BANNER"
if [[ "$DAEMON" -eq 1 ]]; then
  printf '%s
' "$BANNER" >> "$LOG_FILE"
  exit 0
else
  wait "$RELAY_PID"
fi
