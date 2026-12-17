# http_only-sandbox-bridge

> **Deploy once on your VPS. Connect any container or desktop in one line—no `git`, no GitHub access, no SSH, zero pip dependencies.**  
> Turn any VPS (even without a domain) into a secure HTTP/HTTPS + OAuth 2.1 Streamable HTTP MCP bridge for Gemini Web Custom Connectors and HTTP-only cloud AI sandboxes across Linux, K8s, WSL2, macOS, and native Windows (PowerShell).

[中文文档](./README.md)

## Architecture Overview

```mermaid
flowchart LR
    U["👤 User<br/>Natural-Language Prompts"] <-->|"Interactive Chat / Approval"| G["✨ Gemini Web<br/>Task / Chat Mode<br/>Native Custom MCP Connector"]

    subgraph VPS["☁️ Public VPS (Only Machine Holding the Repo)"]
        P["🔒 HTTPS Entry<br/>Caddy / Cloudflare / Quick Tunnel"] --> R["⚡ Bridge Relay & MCP Server<br/>127.0.0.1:8765<br/>OAuth 2.1 + Streamable HTTP /mcp"]
    end

    G <-->|"HTTPS + OAuth 2.1<br/>POST /mcp (or REST API)"| P

    subgraph NODES["🖥️ Managed Machines Behind NAT (Zero git · No SSH · No Public IP)"]
        W1["🐳 K8s Pod<br/>GPU / Ascend NPU"]
        W2["🐧 WSL2 / Linux / NAS"]
        W3["🪟 Native Windows<br/>PowerShell UTF-8"]
    end

    W1 <-->|"Outbound HTTPS Long-Polling<br/>standalone worker.py"| R
    W2 <-->|"Outbound HTTPS Long-Polling<br/>standalone worker.py"| R
    W3 <-->|"Outbound HTTPS Long-Polling<br/>standalone worker.py"| R
```

> **How it works**: You interact with **Gemini Web (Task / Chat mode)** via its native Custom MCP Connector; the **MCP Server (Relay)** runs on your VPS; each target machine runs the standalone `worker.py` over an **outbound HTTPS long-polling connection** to execute commands and read/write/edit files without exposing any inbound ports.

## Prerequisites & Decision Tree

### Minimum Requirements
- **VPS**: Python 3.8+ and this repo. Standard mode requires a public IP + 1 open inbound TCP port; **Cloudflare Quick Tunnel mode requires zero open inbound ports and no domain**.
- **Target Machine / Container**: Python 3.8+ and outbound HTTP/HTTPS access. No public IP, no SSH, no `git`, no GitHub access required.

### Choose Your Path
- **Have a domain (free 80/443)** → Run `python3 scripts/setup_vps.py --lang en` for 3-line Caddy auto-HTTPS.
- **Have a domain (80/443 already in use)** → `setup_vps.py` detects existing proxies and prints a non-conflicting reverse-proxy snippet (e.g., Cloudflare Proxied port `2087`/`8443`).
- **No domain, want Gemini Web Native MCP (Fastest, Zero Cost)** → Run `./scripts/tunnel_cf.sh start` to launch a `setsid`-detached Cloudflare Quick Tunnel (`https://*.trycloudflare.com/mcp`) with a public CA-trusted HTTPS certificate and auto-synced Relay.
- **No domain, HTTP-only sandbox only** → `./scripts/start_vps.sh --self-signed-tls --daemon` generates a self-signed cert + SHA-256 fingerprint for `--tls-pin` MITM protection.

## Quick Start

### Option A: No Domain — Cloudflare Quick Tunnel (Zero-Port-Open MCP)
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge

# Auto-downloads cloudflared, starts a setsid-detached HTTPS tunnel, and syncs the local Relay
./scripts/tunnel_cf.sh start

# Show MCP URL, CLIENT_TOKEN, and target worker one-liners
./scripts/start_vps.sh status --lang en
```
Tunnel management:
```bash
./scripts/tunnel_cf.sh status    # Show current https://*.trycloudflare.com/mcp URL
./scripts/tunnel_cf.sh restart   # Restart tunnel and auto-sync new URL to Relay (reuses tokens)
./scripts/tunnel_cf.sh stop      # Stop tunnel
```

### Option B: With Your Own Domain (Recommended for Permanent Use)
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
python3 scripts/setup_vps.py --lang en
```
Daily management:
```bash
./scripts/start_vps.sh status --lang en  # All-in-one: status, online nodes, token TTL, worker one-liners & AI prompt
./scripts/start_vps.sh stop              # Stop relay & revoke access immediately
```

### 2. Connect Any Target Machine / Container (No `git` Needed)
Copy the one-liner printed by `./scripts/start_vps.sh status --lang en`:

- **Linux / K8s / macOS / WSL2**:
  ```bash
  curl -fsSL "https://bridge.example.com:2087/bootstrap/worker.py" -o /tmp/sandbox_worker.py && \
  python3 /tmp/sandbox_worker.py \
    --relay "https://bridge.example.com:2087" \
    --worker-token "<WORKER_TOKEN>" \
    --scrub-env \
    --daemon
  ```
- **Native Windows (PowerShell 5.1 / 7)**:
  ```powershell
  curl.exe -fsSL "https://bridge.example.com:2087/bootstrap/worker.py" -o "$env:TEMP\sandbox_worker.py"; if ($?) { python "$env:TEMP\sandbox_worker.py" --relay "https://bridge.example.com:2087" --worker-token "<WORKER_TOKEN>" --scrub-env --daemon }
  ```

### 3. Connect Gemini Web Native MCP or Cloud AI Sandbox
- **Gemini Web Custom MCP Connector (OAuth 2.1)**: Go to **Connectors → `+ Custom`**, enter `https://<your-domain-or-trycloudflare>/mcp` (leave Client ID/Secret blank for dynamic registration, or use `sandbox-bridge`), click **Next**, and paste `CLIENT_TOKEN` on the authorization page. Exposes 8 tools: `list_nodes`, `exec_command`, `start_job`, `poll_job`, `kill_job`, `read_file`, `write_file`, `edit_file`.
- **HTTP-only Cloud Sandbox**: Paste the output of `./scripts/start_vps.sh prompt --lang en`.

## Tests & Diagnostics

```bash
python3 scripts/setup_vps.py --doctor
python3 -m unittest discover -s tests -v
```

## License

MIT
