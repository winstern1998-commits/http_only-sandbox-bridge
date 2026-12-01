# http_only-sandbox-bridge

> **Turn any VPS with a public IP into a zero-dependency HTTP/HTTPS + Streamable HTTP MCP bridge so HTTP-only cloud AI sandboxes and MCP clients can safely execute commands, long-lived jobs, and file operations inside private Kubernetes / GPU / NPU containers.**

[中文文档](./README.md)

## What's New in v0.2.0

- **Streamable HTTP MCP (`POST /mcp`)**: Standard JSON-RPC 2.0 MCP endpoint (`initialize`, `tools/list`, `tools/call`) exposing `list_nodes`, `exec_command`, `start_job`, `poll_job`, `kill_job`, `read_file`, and `write_file`.
- **Per-IP 401 Rate Limiting**: Automatic temporary `429` ban after repeated failed auth attempts (`--rate-limit`, with `--trust-proxy` for Caddy/Cloudflare).
- **Persistent Async Jobs & Log Cap**: Job metadata persists in `<log_dir>/<job_id>.json` across restarts; per-job logs cap at 50 MB (`--max-log-mb`) to protect disk space.
- **Daemon Mode (`--daemon` / `stop`)**: Both `start_vps.sh` and `start_container.sh` support background execution with PID management.
- **Optional Secret Scrubbing (`--scrub-env`)**: Strips common secret env vars (`*_TOKEN`, `*_SECRET`, `AWS_*`, `GITHUB_*`, `HF_*`, `KUBERNETES_*`) from child processes.

## Quick Start

### 1. Start the Relay on your VPS
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
./scripts/start_vps.sh --host 127.0.0.1 --port 8765 --public-url https://bridge.example.com:2087 --daemon
```

### 2. Start the Worker inside your target container
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
./scripts/start_container.sh \
  --relay "https://bridge.example.com:2087" \
  --worker-token "<WORKER_TOKEN>" \
  --workdir "$PWD" \
  --scrub-env \
  --daemon
```

### 3. Connect
- **HTTP-only Cloud AI Sandbox**: Pass the Bridge URL and `CLIENT_TOKEN` (`GET /help` returns full REST usage & examples).
- **Remote MCP Client**: Point to `POST https://bridge.example.com:2087/mcp` with `Authorization: Bearer <CLIENT_TOKEN>`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT
