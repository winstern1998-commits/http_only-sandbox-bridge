#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

RELAY_URL="${RELAY_URL:-}"
WORKER_TOKEN="${WORKER_TOKEN:-}"
NODE_ID="${NODE_ID:-$(hostname)}"
WORKDIR="${BRIDGE_WORKDIR:-$PWD}"
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --relay) RELAY_URL="$2"; shift 2 ;;
    --worker-token) WORKER_TOKEN="$2"; shift 2 ;;
    --node-id) NODE_ID="$2"; shift 2 ;;
    --workdir) WORKDIR="$2"; shift 2 ;;
    --no-strict-workdir) EXTRA_ARGS+=("--no-strict-workdir"); shift ;;
    --insecure-tls) EXTRA_ARGS+=("--insecure-tls"); shift ;;
    --audit-log) EXTRA_ARGS+=("--audit-log" "$2"); shift 2 ;;
    -h|--help)
      cat <<EOF
Usage: ./scripts/start_container.sh --relay <URL> --worker-token <TOKEN> [options]
  --relay <url>          VPS Relay URL (e.g. https://bridge.example.com or http://1.2.3.4:8765)
  --worker-token <tok>   WORKER_TOKEN printed by start_vps.sh
  --node-id <id>         Node identifier (default: container hostname)
  --workdir <dir>        Working directory for tasks (default: current directory)
  --no-strict-workdir    Allow paths outside --workdir (NOT recommended)
  --insecure-tls         Skip TLS verification for self-signed certs
  --audit-log <path>     Local JSONL audit log path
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

# Quick connectivity pre-check against Relay /health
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

echo "[INFO] Starting container worker (node_id=${NODE_ID}, workdir=${WORKDIR})..."
exec python3 -m bridge.worker \
  --relay "$RELAY_URL" \
  --worker-token "$WORKER_TOKEN" \
  --node-id "$NODE_ID" \
  --workdir "$WORKDIR" \
  "${EXTRA_ARGS[@]}"
