#!/usr/bin/env bash
# Zero-domain HTTPS + OAuth 2.1 MCP exposure via Cloudflare Quick Tunnel (setsid daemon).
# Usage: ./scripts/tunnel_cf.sh {start|stop|restart|status} [target_url]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PID_FILE="$ROOT_DIR/.cloudflared.pid"
LOG_FILE="$ROOT_DIR/cloudflared.log"
BIN="${CLOUDFLARED_BIN:-$HOME/.local/bin/cloudflared}"

resolve_or_install_bin() {
  if [[ -x "$BIN" ]]; then
    return 0
  fi
  local found
  found="$(command -v cloudflared || true)"
  if [[ -n "$found" && -x "$found" ]]; then
    BIN="$found"
    return 0
  fi

  local arch url
  case "$(uname -m)" in
    x86_64|amd64) arch="amd64" ;;
    aarch64|arm64) arch="arm64" ;;
    *)
      echo "[ERROR] Unsupported architecture $(uname -m). Install cloudflared manually." >&2
      exit 1
      ;;
  esac

  mkdir -p "$(dirname "$BIN")"
  url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${arch}"
  echo "[INFO] Downloading cloudflared (${arch}) to $BIN ..."
  curl -fsSL --connect-timeout 15 --max-time 90 "$url" -o "$BIN"
  chmod +x "$BIN"
}

extract_url() {
  grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG_FILE" 2>/dev/null | head -n 1 || true
}

stop_tunnel() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(cat "$PID_FILE")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      sleep 0.5
      kill -9 "$pid" 2>/dev/null || true
      echo "[OK] Stopped cloudflared (PID $pid)."
    fi
    rm -f "$PID_FILE"
  else
    echo "[INFO] No running cloudflared PID file."
  fi
}

case "${1:-start}" in
  stop)
    stop_tunnel
    ;;
  status)
    if [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
      url="$(extract_url)"
      echo "[RUNNING] cloudflared PID $(cat "$PID_FILE") (log: $LOG_FILE)"
      echo "  Tunnel URL: ${url:-<pending>}"
      [[ -n "$url" ]] && echo "  MCP URL:    ${url}/mcp"
    else
      echo "[STOPPED] cloudflared is not running."
      exit 1
    fi
    ;;
  start|restart)
    resolve_or_install_bin
    TARGET_URL="${2:-http://127.0.0.1:8765}"
    stop_tunnel >/dev/null 2>&1 || true
    : > "$LOG_FILE"
    setsid "$BIN" tunnel --no-autoupdate --url "$TARGET_URL" </dev/null >>"$LOG_FILE" 2>&1 &
    pid=$!
    echo "$pid" > "$PID_FILE"
    url=""
    for _ in $(seq 1 30); do
      url="$(extract_url)"
      if [[ -n "$url" ]]; then
        break
      fi
      if ! kill -0 "$pid" 2>/dev/null; then
        echo "[ERROR] cloudflared exited unexpectedly. Tail of $LOG_FILE:" >&2
        tail -n 30 "$LOG_FILE" >&2 || true
        exit 1
      fi
      sleep 0.5
    done
    if [[ -z "$url" ]]; then
      echo "[WARN] cloudflared started (PID $pid) but URL not yet visible in $LOG_FILE"
      tail -n 20 "$LOG_FILE" || true
      exit 1
    fi
    echo "[OK] cloudflared started via setsid (PID $pid)"
    echo "  Tunnel URL: $url"
    echo "  MCP URL:    ${url}/mcp"

    # Start or sync local Relay with the assigned HTTPS Tunnel URL (preserving tokens)
    "$ROOT_DIR/scripts/start_vps.sh" stop >/dev/null 2>&1 || true
    if [[ -f "$ROOT_DIR/.bridge.env" ]]; then
      "$ROOT_DIR/scripts/start_vps.sh" \
        --host 127.0.0.1 --port 8765 --trust-proxy \
        --public-url "$url" --reuse-tokens --daemon >/dev/null
    else
      "$ROOT_DIR/scripts/start_vps.sh" \
        --host 127.0.0.1 --port 8765 --trust-proxy \
        --public-url "$url" --daemon >/dev/null
    fi
    echo "[OK] Relay synced with $url (run './scripts/start_vps.sh status' for tokens & worker commands)"
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|status} [target_url]" >&2
    exit 1
    ;;
esac
