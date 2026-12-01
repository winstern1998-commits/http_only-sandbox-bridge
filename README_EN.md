# http_only-sandbox-bridge

> **Turn any VPS with a public IP into a zero-dependency HTTP/HTTPS execution bridge so HTTP-only cloud AI sandboxes can safely run commands, long-lived jobs, and file operations inside your private Kubernetes / GPU / NPU containers.**

[中文文档](./README.md)

## Why This Project Exists

Many cloud AI agent sandboxes restrict outbound networking strictly to **HTTP/HTTPS**:
- No custom remote MCP server support
- No direct SSH access to private clusters
- No inbound reachability to NAT-ed Kubernetes pods or GPU/NPU containers

`http_only-sandbox-bridge` bridges that gap using **pure Python 3 standard library** (zero `pip`, zero `apt`, zero `socat`, zero SSH keys). The target container initiates outbound HTTP/HTTPS long-polling to your VPS Relay, while the cloud sandbox sends authenticated JSON requests to the VPS Relay.

## Prerequisites & Hidden Assumptions

- **VPS**: Public IP (or domain for Caddy HTTPS), Python 3.8+, **both OS firewall (`ufw`/`firewalld`) and cloud security group** allowing inbound traffic on the Relay port (default `8765`, or `80`/`443` if the cloud sandbox blocks non-standard ports).
- **Target Container**: Python 3.8+, outbound HTTP/HTTPS access to the VPS Relay port. No public IP, no SSH client, and no root privileges required.
- **Cloud Sandbox**: Outbound HTTP/HTTPS access to the VPS Relay URL.

## Quick Start

### 1. Start the Relay on your VPS
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
./scripts/start_vps.sh --public-url http://<YOUR_VPS_IP>:8765
```

### 2. Start the Worker inside your target container
Copy the exact command printed by `start_vps.sh`:
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
./scripts/start_container.sh \
  --relay "http://<YOUR_VPS_IP>:8765" \
  --worker-token "<WORKER_TOKEN>" \
  --workdir "$PWD"
```

### 3. Verify & hand off to any HTTP-only Cloud AI Sandbox
Once both scripts print `[OK]`, give your cloud AI agent the **Bridge URL** and **Client Token**. The agent can call `GET /help` to self-discover all endpoints (`/exec`, `/jobs`, `/jobs/<id>`, `/file`).

## Security Highlights

- **Split Tokens**: Separate `WORKER_TOKEN` and `CLIENT_TOKEN` verified via constant-time comparison (`hmac.compare_digest`).
- **Auto-Expiring Client Token**: Defaults to 4-hour TTL (`--ttl 14400`).
- **Strict Workdir Sandbox**: Enabled by default (`403` on path traversal outside `--workdir`).
- **Audit Logging**: JSONL audit trail on the VPS (`relay_audit.jsonl`).
- **HTTPS Ready**: Includes [`deploy/Caddyfile.example`](./deploy/Caddyfile.example) and native `--tls-cert`/`--tls-key` flags.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT
