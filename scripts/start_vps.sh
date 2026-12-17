#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PID_FILE="$ROOT_DIR/.relay.pid"
ENV_FILE="$ROOT_DIR/.bridge.env"
LOG_FILE="$ROOT_DIR/relay.log"
CERT_DIR="$ROOT_DIR/.tls"

print_prompt_card() {
  local lang="${1:-zh}"
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "[ERROR] No $ENV_FILE found. Start the VPS Relay first." >&2
    exit 1
  fi
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  local url="${PUBLIC_URL:-http://127.0.0.1:${RELAY_PORT:-8765}}"
  local tok="${CLIENT_TOKEN:-}"
  local pin="${TLS_PIN:-}"

  if [[ "$lang" == "en" ]]; then
    cat <<EOF
================ Copy-Paste Prompt for Cloud AI Sandbox (EN) ================
I connected my remote container/machine via an HTTP execution bridge. Please use it to run commands and edit files:
- Bridge URL: ${url}
- Authorization: Bearer ${tok}
- Target Node (node_id): <optional when only 1 node is online; check GET /nodes>
- Target Directory: <your project directory>

Call GET ${url}/help first for the exact API schema (POST /exec for short commands, POST /jobs + GET /jobs/<id> for long jobs, GET/PUT /file for file I/O; MCP endpoint: POST ${url}/mcp).
EOF
    [[ -n "$pin" ]] && echo "(Note: self-signed TLS SHA-256 pin: ${pin})"
    echo "============================================================================="
  else
    cat <<EOF
================ 复制给云端 AI 沙盒的接入提示词 (中文) ================
我已通过自建 HTTP 执行桥把目标容器/机器接入了公网，请直接通过该接口在目标环境里执行命令和读写文件：
- Bridge URL: ${url}
- Authorization: Bearer ${tok}
- 目标节点 (node_id): <单节点在线可省略；多节点请先调 GET /nodes 查看>
- 目标项目目录: <填你的实际项目目录>

请先请求 GET ${url}/help 查看接口格式（POST /exec 跑短命令、POST /jobs + GET /jobs/<id> 跑耗时任务、GET/PUT /file 读写文件；支持远程 MCP 的客户端可直接连 POST ${url}/mcp）。
EOF
    [[ -n "$pin" ]] && echo "（注：当前为纯 IP 自签名 HTTPS，证书 SHA-256 指纹：${pin}）"
    echo "======================================================================"
  fi
}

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

if [[ "${1:-}" == "status" ]]; then
  LANG_ARG="zh"
  if [[ "${2:-}" == "--lang" && -n "${3:-}" ]]; then
    LANG_ARG="$3"
  elif [[ "${2:-}" == "en" || "${2:-}" == "zh" ]]; then
    LANG_ARG="$2"
  fi

  if [[ -f "$PID_FILE" ]]; then
    PID="$(cat "$PID_FILE")"
    if kill -0 "$PID" 2>/dev/null; then
      echo "========================================================================"
      echo "[RUNNING] VPS Relay PID $PID (log: $LOG_FILE)"
      if [[ -f "$ENV_FILE" ]]; then
        # shellcheck disable=SC1090
        source "$ENV_FILE"
        URL="${PUBLIC_URL:-http://127.0.0.1:${RELAY_PORT:-8765}}"
        echo "  Public URL:  ${URL}"
        echo "  MCP (OAuth): ${URL}/mcp  (Gemini Custom Connector: Client ID optional / sandbox-bridge)"
        echo "  Local Bind:  ${RELAY_HOST:-127.0.0.1}:${RELAY_PORT:-8765}"
        python3 - "${RELAY_PORT:-8765}" "${CLIENT_TOKEN:-}" "${RELAY_TLS_CERT:-}" "${STARTED_AT:-0}" "${CLIENT_TOKEN_TTL:-0}" "$LANG_ARG" << 'PYST' || true
import json, ssl, sys, time, urllib.request
port, tok, tls, started_s, ttl_s, lang = sys.argv[1:7]
started, ttl = int(started_s or 0), int(ttl_s or 0)
if ttl <= 0:
    ttl_str = "Never expires" if lang == "en" else "永不过期"
elif started > 0:
    exp = started + ttl
    rem = int(exp - time.time())
    exp_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp))
    if rem <= 0:
        ttl_str = f"EXPIRED at {exp_str}" if lang == "en" else f"已过期（{exp_str}）"
    else:
        d, r = divmod(rem, 86400)
        h, r = divmod(r, 3600)
        m = r // 60
        ttl_str = f"{exp_str} ({d}d {h}h {m}m remaining)" if lang == "en" else f"{exp_str}（剩余 {d}天 {h}小时 {m}分钟）"
else:
    ttl_str = f"{ttl}s"
print(f"  Token TTL:   {ttl_str}")

scheme = "https" if tls else "http"
ctx = ssl._create_unverified_context() if tls else None
req = urllib.request.Request(f"{scheme}://127.0.0.1:{port}/nodes", headers={"Authorization": f"Bearer {tok}"})
try:
    with urllib.request.urlopen(req, timeout=3, context=ctx) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        nodes = data.get("nodes", [])
        online = [n["node_id"] for n in nodes if n.get("online")]
        print(f"  Online Nodes ({len(online)}): {', '.join(online) if online else 'none'}")
        hb_note = (
            "  (Note: stopped workers take up to ~75s heartbeat timeout to disappear from this list)"
            if lang == "en"
            else "  （注：节点停止后最长约 75s 心跳超时才会从在线列表移除）"
        )
        print(hb_note)
except Exception as exc:
    print(f"  [WARN] Could not query local /nodes: {exc}")
PYST

        CURL_TLS_FLAG=""
        [[ -n "${TLS_PIN:-}" ]] && CURL_TLS_FLAG="-k "
        echo ""
        if [[ "$LANG_ARG" == "en" ]]; then
          echo "--- Connect a New Node: Linux / WSL / macOS (Zero-Git One-Liner) ---"
        else
          echo "--- 新增节点接入命令：Linux / WSL / macOS（无需 git，直接复制执行）---"
        fi
        cat <<EOF
curl ${CURL_TLS_FLAG}-fsSL "${URL}/bootstrap/worker.py" -o /tmp/sandbox_worker.py && \
python3 /tmp/sandbox_worker.py \
  --relay "${URL}" \
  --worker-token "${WORKER_TOKEN:-}"${TLS_PIN:+ \
  --tls-pin "${TLS_PIN}"} \
  --scrub-env \
  --daemon
EOF
        echo ""
        if [[ "$LANG_ARG" == "en" ]]; then
          echo "--- Connect a New Node: Windows PowerShell (Zero-Git One-Liner) ---"
        else
          echo "--- 新增节点接入命令：Windows PowerShell（无需 git，直接复制执行）---"
        fi
        cat <<EOF
curl.exe ${CURL_TLS_FLAG}-fsSL "${URL}/bootstrap/worker.py" -o "\$env:TEMP\sandbox_worker.py"; if (\$?) { python "\$env:TEMP\sandbox_worker.py" --relay "${URL}" --worker-token "${WORKER_TOKEN:-}"${TLS_PIN:+ --tls-pin "${TLS_PIN}"} --scrub-env --daemon }
EOF
        echo ""
        if [[ "$LANG_ARG" == "en" ]]; then
          cat <<EOF
--- Target Node Management Commands ---
  [Linux/WSL] Status: python3 /tmp/sandbox_worker.py --status
  [Linux/WSL] Stop:   python3 /tmp/sandbox_worker.py --stop
  [Linux/WSL] Log:    tail -n 50 /tmp/sandbox_worker.log
  [Windows]   Status: python "\$env:TEMP\sandbox_worker.py" --status
  [Windows]   Stop:   python "\$env:TEMP\sandbox_worker.py" --stop
  [Windows]   Log:    Get-Content "\$env:TEMP\sandbox_worker.log" -Tail 50
EOF
        else
          cat <<EOF
--- 目标节点常用管理命令（在目标机/容器内执行）---
  [Linux/WSL] 查看状态: python3 /tmp/sandbox_worker.py --status
  [Linux/WSL] 停止运行: python3 /tmp/sandbox_worker.py --stop
  [Linux/WSL] 查看日志: tail -n 50 /tmp/sandbox_worker.log
  [Windows]   查看状态: python "\$env:TEMP\sandbox_worker.py" --status
  [Windows]   停止运行: python "\$env:TEMP\sandbox_worker.py" --stop
  [Windows]   查看日志: Get-Content "\$env:TEMP\sandbox_worker.log" -Tail 50
EOF
        fi
        echo ""
        print_prompt_card "$LANG_ARG"
      fi
      exit 0
    fi
  fi
  echo "[STOPPED] VPS Relay is not running."
  exit 1
fi

if [[ "${1:-}" == "prompt" ]]; then
  LANG_ARG="zh"
  if [[ "${2:-}" == "--lang" && -n "${3:-}" ]]; then
    LANG_ARG="$3"
  elif [[ "${2:-}" == "en" || "${2:-}" == "zh" ]]; then
    LANG_ARG="$2"
  fi
  print_prompt_card "$LANG_ARG"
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
REUSE_TOKENS=0
SELF_SIGNED_TLS=0
TLS_CERT="${RELAY_TLS_CERT:-}"
TLS_KEY="${RELAY_TLS_KEY:-}"
TLS_PIN=""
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
    --reuse-tokens) REUSE_TOKENS=1; shift ;;
    --self-signed-tls) SELF_SIGNED_TLS=1; shift ;;
    --tls-cert) TLS_CERT="$2"; shift 2 ;;
    --tls-key) TLS_KEY="$2"; shift 2 ;;
    --daemon) DAEMON=1; shift ;;
    -h|--help)
      cat <<EOF
Usage: ./scripts/start_vps.sh [options | status | stop | prompt [--lang zh|en]]
  status [--lang zh|en]  All-in-one: running status, online nodes, token TTL, new container command & AI prompt
  stop                   Stop background daemon started with --daemon
  prompt [--lang zh|en]  Print copy-paste prompt card for Cloud AI Sandboxes
  --host <ip>            Bind address (default: 0.0.0.0; use 127.0.0.1 behind Caddy/Nginx)
  --port <port>          Listen port (default: 8765)
  --public-url <url>     Public URL shown in instructions (e.g. https://bridge.example.com:2087)
  --reuse-tokens         Reuse CLIENT_TOKEN & WORKER_TOKEN from .bridge.env (avoids restarting workers)
  --self-signed-tls      Generate self-signed TLS cert for pure-IP HTTPS + print SHA-256 pin
  --client-token <tok>   Fixed CLIENT_TOKEN (auto-generated if omitted)
  --worker-token <tok>   Fixed WORKER_TOKEN (auto-generated if omitted)
  --ttl <seconds>        CLIENT_TOKEN expiration in seconds (default: 604800 = 7d, 0 = never)
  --rate-limit <n>       Max 401 failures/IP/min before temporary 429 ban (default: 15, 0 = off)
  --trust-proxy          Trust CF-Connecting-IP / X-Forwarded-For (auto-enabled when --host 127.0.0.1)
  --daemon               Run detached in background via setsid (PID in .relay.pid, logs in relay.log)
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

if [[ "$REUSE_TOKENS" -eq 1 && -f "$ENV_FILE" ]]; then
  _CLI_PUBLIC_URL="$PUBLIC_URL"
  _CLI_CLIENT_TOKEN="$CLIENT_TOKEN"
  _CLI_WORKER_TOKEN="$WORKER_TOKEN"
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  [[ -n "$_CLI_PUBLIC_URL" ]] && PUBLIC_URL="$_CLI_PUBLIC_URL"
  [[ -n "$_CLI_CLIENT_TOKEN" ]] && CLIENT_TOKEN="$_CLI_CLIENT_TOKEN"
  [[ -n "$_CLI_WORKER_TOKEN" ]] && WORKER_TOKEN="$_CLI_WORKER_TOKEN"
fi

if [[ -z "$CLIENT_TOKEN" ]]; then
  CLIENT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
fi
if [[ -z "$WORKER_TOKEN" ]]; then
  WORKER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
fi

SCHEME="http"
if [[ "$SELF_SIGNED_TLS" -eq 1 || ( -n "$TLS_CERT" && -n "$TLS_KEY" ) ]]; then
  SCHEME="https"
fi

if [[ -z "$PUBLIC_URL" ]]; then
  DETECTED_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  if [[ -n "$DETECTED_IP" ]]; then
    PUBLIC_URL="${SCHEME}://${DETECTED_IP}:${PORT}"
  else
    PUBLIC_URL="${SCHEME}://<YOUR_VPS_PUBLIC_IP>:${PORT}"
  fi
fi

if [[ "$SELF_SIGNED_TLS" -eq 1 ]]; then
  if ! command -v openssl >/dev/null 2>&1; then
    echo "[ERROR] openssl is required for --self-signed-tls." >&2
    exit 1
  fi
  mkdir -p "$CERT_DIR"
  TLS_CERT="$CERT_DIR/selfsigned.crt"
  TLS_KEY="$CERT_DIR/selfsigned.key"
  CERT_HOST="$(python3 -c 'import sys, urllib.parse; u=urllib.parse.urlparse(sys.argv[1]); print(u.hostname or "127.0.0.1")' "$PUBLIC_URL")"
  if [[ ! -f "$TLS_CERT" || ! -f "$TLS_KEY" ]]; then
    SAN_ENTRY="DNS:${CERT_HOST}"
    if [[ "$CERT_HOST" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
      SAN_ENTRY="IP:${CERT_HOST}"
    fi
    openssl req -x509 -newkey rsa:2048 -nodes \
      -keyout "$TLS_KEY" -out "$TLS_CERT" -days 365 \
      -subj "/CN=${CERT_HOST}" \
      -addext "subjectAltName=${SAN_ENTRY},IP:127.0.0.1" >/dev/null 2>&1
    chmod 600 "$TLS_KEY"
  fi
  TLS_PIN="$(openssl x509 -in "$TLS_CERT" -noout -fingerprint -sha256 | cut -d= -f2 | tr -d ':' | tr 'A-F' 'a-f')"
fi

# Save .bridge.env (chmod 600) for status, prompt, --reuse-tokens, and systemd
umask 077
STARTED_AT="$(date +%s)"
cat > "$ENV_FILE" <<EOF
STARTED_AT=${STARTED_AT}
RELAY_HOST=${HOST}
RELAY_PORT=${PORT}
PUBLIC_URL=${PUBLIC_URL}
CLIENT_TOKEN=${CLIENT_TOKEN}
WORKER_TOKEN=${WORKER_TOKEN}
CLIENT_TOKEN_TTL=${CLIENT_TOKEN_TTL}
RELAY_AUDIT_LOG=${AUDIT_LOG}
RELAY_TLS_CERT=${TLS_CERT}
RELAY_TLS_KEY=${TLS_KEY}
TLS_PIN=${TLS_PIN}
EOF
chmod 600 "$ENV_FILE"

CMD=(
  python3 -m bridge.relay
  --host "$HOST"
  --port "$PORT"
  --public-url "$PUBLIC_URL"
  --client-token "$CLIENT_TOKEN"
  --worker-token "$WORKER_TOKEN"
  --client-token-ttl "$CLIENT_TOKEN_TTL"
  --rate-limit-failures "$RATE_LIMIT"
  --audit-log "$AUDIT_LOG"
  --oauth-state-file "$ROOT_DIR/.oauth_state.json"
)
if [[ "$TRUST_PROXY" -eq 1 ]]; then
  CMD+=("--trust-proxy")
fi
if [[ -n "$TLS_CERT" && -n "$TLS_KEY" ]]; then
  CMD+=("--tls-cert" "$TLS_CERT" "--tls-key" "$TLS_KEY")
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
  if python3 - "$SCHEME" "$PORT" << 'PYRDY' 2>/dev/null
import ssl, sys, urllib.request
scheme, port = sys.argv[1], sys.argv[2]
ctx = ssl._create_unverified_context() if scheme == "https" else None
urllib.request.urlopen(f"{scheme}://127.0.0.1:{port}/health", timeout=2, context=ctx).read()
PYRDY
  then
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

CURL_TLS_FLAG=""
WORKER_TLS_FLAG=""
if [[ -n "$TLS_PIN" ]]; then
  CURL_TLS_FLAG="-k "
  WORKER_TLS_FLAG=" \\\\\n     --tls-pin \"${TLS_PIN}\""
fi

if [[ "$DAEMON" -eq 1 ]]; then
  MODE_LINES=$(cat <<EOF
Mode:   DAEMON (PID ${RELAY_PID}, log: ${LOG_FILE})
Status: ./scripts/start_vps.sh status
Prompt: ./scripts/start_vps.sh prompt --lang zh   (or --lang en)
Stop:   ./scripts/start_vps.sh stop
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

1. Run this ONE-LINER on your target machine/container (no git / GitHub needed):

   [Linux / WSL / macOS]
   curl ${CURL_TLS_FLAG}-fsSL "${PUBLIC_URL}/bootstrap/worker.py" -o /tmp/sandbox_worker.py && \\
   python3 /tmp/sandbox_worker.py \\
     --relay "${PUBLIC_URL}" \\
     --worker-token "${WORKER_TOKEN}"${TLS_PIN:+ \\
     --tls-pin "${TLS_PIN}"} \\
     --scrub-env \\
     --daemon

   [Windows PowerShell]
   curl.exe ${CURL_TLS_FLAG}-fsSL "${PUBLIC_URL}/bootstrap/worker.py" -o "\$env:TEMP\sandbox_worker.py"; if (\$?) { python "\$env:TEMP\sandbox_worker.py" --relay "${PUBLIC_URL}" --worker-token "${WORKER_TOKEN}"${TLS_PIN:+ --tls-pin "${TLS_PIN}"} --scrub-env --daemon }

2. Once the container prints [OK], send this to your HTTP-only Cloud AI Sandbox:

   Bridge URL:   ${PUBLIC_URL}
   Client Token: ${CLIENT_TOKEN}
   MCP Endpoint: POST ${PUBLIC_URL}/mcp (Authorization: Bearer <Client Token>)
   (Read GET ${PUBLIC_URL}/help for full REST & MCP API usage)

Audit log: ${AUDIT_LOG}
${MODE_LINES}
EOF
)

printf '%s\n' "$BANNER"
if [[ "$DAEMON" -eq 1 ]]; then
  printf '%s\n' "$BANNER" >> "$LOG_FILE"
  exit 0
else
  wait "$RELAY_PID"
fi
