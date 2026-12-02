# http_only-sandbox-bridge

> **Deploy once on your VPS. Connect any container in one line—no `git`, no GitHub access, no SSH, zero pip dependencies.**  
> Turn any VPS with a public IP into a secure HTTP/HTTPS + Streamable HTTP MCP bridge for HTTP-only cloud AI sandboxes and remote MCP clients.

[中文文档](./README.md)

## Prerequisites & Decision Tree

### Hard Prerequisites (Minimum Required)
- **VPS**: Public IP + at least 1 open inbound TCP port (both OS firewall and cloud security group), Python 3.8+, and this repo on the VPS.
- **Target Container**: Python 3.8+ and outbound HTTP/HTTPS access to the VPS port. No public IP, no SSH, no `git`, no GitHub access required.

### Choose Your Path
- **Have a domain (free 80/443)** → Run `python3 scripts/setup_vps.py --lang en` for 3-line Caddy auto-HTTPS.
- **Have a domain (80/443 already in use)** → `setup_vps.py` detects existing proxies and prints a non-conflicting reverse-proxy snippet (e.g., Cloudflare Proxied port `2087`/`8443`).
- **No domain (pure IP)** → `./scripts/start_vps.sh --self-signed-tls --daemon` generates a self-signed cert + SHA-256 fingerprint for `--tls-pin` MITM protection.

## Quick Start

### 1. Setup on VPS
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
python3 scripts/setup_vps.py --lang en
```
Daily management:
```bash
./scripts/start_vps.sh status            # Check daemon & online nodes
./scripts/start_vps.sh prompt --lang en  # Print copy-paste AI prompt card (zh or en)
./scripts/start_vps.sh stop              # Stop relay & revoke access immediately
```

### 2. Connect Any Target Container (No `git` Needed)
Copy the one-liner printed by your VPS:
```bash
curl -fsSL "https://bridge.example.com:2087/bootstrap/worker.py" -o /tmp/sandbox_worker.py && \
python3 /tmp/sandbox_worker.py \
  --relay "https://bridge.example.com:2087" \
  --worker-token "<WORKER_TOKEN>" \
  --scrub-env \
  --daemon
```
Container self-management:
```bash
python3 /tmp/sandbox_worker.py --status
python3 /tmp/sandbox_worker.py --stop
```

### 3. Paste the Prompt Card into Any Cloud AI Sandbox (or Connect MCP)
- **HTTP-only Cloud Sandbox**: Paste the output of `./scripts/start_vps.sh prompt --lang en`.
- **Remote MCP Client**: Connect to `POST <Bridge URL>/mcp` with `Authorization: Bearer <CLIENT_TOKEN>`.

## Tests & Diagnostics

```bash
python3 scripts/setup_vps.py --doctor
python3 -m unittest discover -s tests -v
```

## License

MIT
