# http_only-sandbox-bridge

> **VPS 单点部署，容器零 `git` 一键接入，原生支持 Gemini 网页端 OAuth 2.1 自定义 MCP。**  
> 仅需一台 VPS（甚至无需自备域名），让任何“只开放出站 HTTP/HTTPS 的云端 AI 沙盒”或支持远程 MCP 的客户端（如 Gemini Web Connectors），安全、稳定、拿来即用地在你的内网 K8s 容器 / GPU / NPU / WSL / 原生 Windows (PowerShell) 环境里执行命令与读写文件。

[English README](./README_EN.md)

---

## 1. 背景：为什么需要这个工程？

许多云端 AI Agent 沙盒出于隔离策略，网络出口**仅允许出站 HTTP/HTTPS**：
- ❌ 无法直连 SSH，也无法访问位于 NAT / 内网后的 K8s Pod、GPU/昇腾 NPU 训练集群、本地 WSL 或 Windows 电脑；
- ❌ 部分云端沙盒不支持挂载自定义远程 MCP，而另一部分 IDE/Web Agent（如 Gemini 网页端自定义 Connector）又要求标准 Streamable HTTP MCP + OAuth 2.1 + 公共 CA 信任的 HTTPS 证书。

**`http_only-sandbox-bridge`** 用 **纯 Python 3 标准库（零第三方依赖）** 提供统一解法：
- **只有 VPS 需要完整仓库**，受控机/容器不需要 `git`、不需要能连 GitHub、不需要污染业务目录；
- **跨平台单文件 Worker**：一套 `/bootstrap/worker.py` 同时支持 Linux、K8s、macOS、WSL2 与原生 Windows（PowerShell UTF-8、`pythonw.exe` 无黑框后台常驻）；
- **REST API 与 Streamable HTTP MCP（`/mcp` + OAuth 2.1）双兼容**，一台 VPS 同时纳管任意多台节点。

---

## 架构总览（一目了然）

```mermaid
flowchart LR
    U["👤 用户<br/>自然语言下达任务"] <-->|"对话 / 审批交互"| G["✨ Gemini 网页端<br/>Task 模式 / Chat 模式<br/>配置原生自定义 MCP Connector"]

    subgraph VPS["☁️ 公网 VPS（仅此一处部署完整仓库）"]
        P["🔒 HTTPS 入口<br/>Caddy / Cloudflare / Quick Tunnel"] --> R["⚡ Bridge Relay & MCP Server<br/>127.0.0.1:8765<br/>OAuth 2.1 + Streamable HTTP /mcp"]
    end

    G <-->|"HTTPS + OAuth 2.1<br/>POST /mcp（或 REST API）"| P

    subgraph NODES["🖥️ 内网 / NAT 后的受控机（零 git · 免 SSH · 免公网 IP）"]
        W1["🐳 K8s Pod<br/>GPU / 昇腾 NPU"]
        W2["🐧 WSL2 / Linux / NAS"]
        W3["🪟 原生 Windows<br/>PowerShell UTF-8"]
    end

    W1 <-->|"主动出站 HTTPS 长轮询<br/>单文件 worker.py"| R
    W2 <-->|"主动出站 HTTPS 长轮询<br/>单文件 worker.py"| R
    W3 <-->|"主动出站 HTTPS 长轮询<br/>单文件 worker.py"| R
```

> **核心链路**：你只需在 **Gemini 网页端（Task / Chat 模式）** 通过原生 MCP 与 AI 对话交互；**MCP Server（Relay）** 跑在公网 VPS 上；各个内网受控机仅需运行单文件 `worker.py` **主动出站与 VPS 保持长轮询连接**，即可实时接收并执行命令、读写与编辑文件。

---

## 2. 前置条件与 30 秒选型决策树

### 硬性必要条件

| 角色 | 必要条件 | 说明 |
| :--- | :--- | :--- |
| **VPS 网络** | 常规模式需公网 IP + 至少 1 个入站端口；**若走 Cloudflare Quick Tunnel，连入站端口都不必开放** | 常规模式需防火墙（`ufw`/`firewalld`）与云安全组放行；CF 临时隧道仅需出站 |
| **VPS 环境** | Python 3.8+ 且本仓库已放到 VPS 上 | 零第三方库，无需 `pip` / `apt` / `socat` |
| **受控机网络** | 能**主动出站**访问 VPS（或隧道）的 HTTP/HTTPS 端口 | 无需公网 IP、无需 SSH、无需 root、无需能连 GitHub |
| **受控机环境** | Python 3.8+ | Linux/WSL/macOS/Windows 均无需装 `git` |

### 场景分流路径

| 你的环境情况 | 推荐执行路径 |
| :--- | :--- |
| **有域名 + VPS 80/443 空闲**（长期使用最推荐） | 跑 `python3 scripts/setup_vps.py` → 自动给出 3 行 Caddyfile，Caddy 自动签发正规 HTTPS，Relay 仅监听 `127.0.0.1:8765` |
| **有域名 + 80/443 已被占用**（已有 Caddy/Nginx/derper） | 跑 `python3 scripts/setup_vps.py` → 自动检测冲突，给出不碰 `80/443` 的独立端口追加配置（如配合 Cloudflare 橙云 `2087`/`8443`） |
| **无域名，想接入 Gemini 原生 MCP**（零成本最快） | 直接跑 `./scripts/tunnel_cf.sh start` → 自动下载 `cloudflared` 并用 `setsid` 拉起 Cloudflare Quick Tunnel，获得公共 CA 信任的 `https://*.trycloudflare.com/mcp` |
| **无域名，仅给云端 HTTP 沙盒用**（不连原生 MCP） | `./scripts/start_vps.sh --self-signed-tls --daemon` → 自动用 `openssl` 生成 IP 自签证书并输出 **SHA-256 指纹**，容器端 `--tls-pin` 强校验防中间人 |
| **想长期常驻 vs 临时用完即毁** | 临时用直接 `--daemon`（`setsid` 脱离终端，`stop` 秒断）；长期用直接套用 `deploy/sandbox-bridge-relay.service`（`systemd`）+ `.bridge.env` |

---

## 3. 快速开始

### 方式 A：无域名快速接入 MCP（Cloudflare Quick Tunnel，无需域名、无需开防火墙端口）

> 适用场景：只有裸公网 IP（甚至内网/NAT 机器）、没有域名，但希望直接接入 **Gemini 网页端自定义 MCP Connector**（要求 `https://` + 公共 CA 证书，不支持自签名 IP 证书）。

```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge

# 一键自动下载 cloudflared、以 setsid 脱离终端常驻拉起临时 HTTPS 隧道，并自动启动/同步本地 Relay
./scripts/tunnel_cf.sh start

# 查看完整接入信息（MCP URL、CLIENT_TOKEN、受控机一键接入命令）
./scripts/start_vps.sh status
```

日常管理：
```bash
./scripts/tunnel_cf.sh status    # 查看当前隧道进程与 https://*.trycloudflare.com/mcp 地址
./scripts/tunnel_cf.sh restart   # 隧道掉线时重启并自动同步新域名到 Relay（复用原 Token）
./scripts/tunnel_cf.sh stop      # 停止隧道
```

> **提示**：
> - 如果还要控制这台 VPS 自己，直接让本机 Worker 连 `http://127.0.0.1:8765`（隧道重启也不掉线）：
>   ```bash
>   source .bridge.env
>   python3 bridge/worker.py --relay http://127.0.0.1:8765 --worker-token "$WORKER_TOKEN" --scrub-env --daemon
>   ```
> - Quick Tunnel 的 `*.trycloudflare.com` 域名在 `cloudflared` 重启后会随机变化，届时需在 Gemini Connectors 更新 MCP URL；如需永久固定域名，可换用自有域名 + Caddy，或免费二级域名（如 DuckDNS / `<公网IP>.sslip.io` + Caddy）。

---

### 方式 B：自有域名部署（长期稳定，推荐）

```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge

# 交互式体检 + 自动选分支 + 公网可达性验证 + 生成受控机命令与 AI 提示词卡片
python3 scripts/setup_vps.py
```

老手日常启停也可以直接用 `./scripts/start_vps.sh`：
```bash
# 配合已有 Caddy/Cloudflare HTTPS（--reuse-tokens 可复用上次 Token，容器免重启）
./scripts/start_vps.sh --host 127.0.0.1 --port 8765 --public-url https://bridge.example.com:2087 --reuse-tokens --daemon

# 常用管理命令
./scripts/start_vps.sh status            # 查看存活状态、Token 剩余有效期、在线节点与一键接入命令
./scripts/start_vps.sh prompt --lang zh  # 重新打印给云端 AI 粘贴的提示词卡片（支持 zh / en）
./scripts/start_vps.sh stop              # 立即停止并切断全部外部访问
```

---

### 第二步：在目标机器 / 容器里复制一行启动（无需 `git`，不污染项目目录）

直接复制 `./scripts/start_vps.sh status` 输出的命令运行即可：

- **Linux / K8s / macOS / WSL2**：
  ```bash
  curl -fsSL "https://bridge.example.com:2087/bootstrap/worker.py" -o /tmp/sandbox_worker.py && \
  python3 /tmp/sandbox_worker.py \
    --relay "https://bridge.example.com:2087" \
    --worker-token "<VPS打印的WORKER_TOKEN>" \
    --scrub-env \
    --daemon
  ```
- **原生 Windows（PowerShell 5.1 / 7）**：
  ```powershell
  curl.exe -fsSL "https://bridge.example.com:2087/bootstrap/worker.py" -o "$env:TEMP\sandbox_worker.py"; if ($?) { python "$env:TEMP\sandbox_worker.py" --relay "https://bridge.example.com:2087" --worker-token "<WORKER_TOKEN>" --scrub-env --daemon }
  ```
- **给多台节点起短别名（推荐）**：加 `--node-id npu16` / `--node-id wsl`（Windows 默认会自动追加 `-win` 后缀避免与同机 WSL 撞名）。
- **节点自管**：Linux/WSL 查状态 `python3 /tmp/sandbox_worker.py --status`、停止 `python3 /tmp/sandbox_worker.py --stop`（停止后 Relay 最长 75 秒心跳超时后将其标为离线）。
- **连 `curl` 都没有的极简容器**：
  `python3 -c 'import urllib.request; urllib.request.urlretrieve("https://bridge.example.com:2087/bootstrap/worker.py", "/tmp/sandbox_worker.py")'`

---

### 第三步：接入 Gemini 原生 MCP 或云端 HTTP 沙盒

- **Gemini 网页端原生 MCP（推荐，免手写 HTTP 脚本且不受沙盒 bash 策略误拦截）**：
  1. 打开 Gemini → **Connectors** → **`+ Custom`**；
  2. **MCP server URL** 填：`https://<你的域名或trycloudflare地址>/mcp`（Client ID / Secret 留空即可，支持 OAuth 2.1 动态注册，也兼容静态 ID `sandbox-bridge`）；
  3. 点击 **Next**，在跳转的 OAuth 授权页粘贴 `CLIENT_TOKEN` 完成授权。
- **仅出站 HTTP 的云端 AI 沙盒**：直接粘贴 `./scripts/start_vps.sh prompt --lang zh` 输出的提示词卡片即可。

---

## 4. HTTP REST & MCP API 速查

除 `/health`、`/help`、`/bootstrap/worker.py` 及 OAuth 发现/授权端点外，均需携带 `Authorization: Bearer <CLIENT_TOKEN>`（或 OAuth 2.1 Access Token）。

| 接口 | 用途 |
| :--- | :--- |
| `GET /health` | 公开健康检查（仅返回在线节点数 `online_node_count`，不暴露节点名） |
| `GET /help` | 自描述 API 文档与 `curl` 示例（供 AI 沙盒自动发现） |
| `GET /bootstrap/worker.py` | 下发单文件零依赖跨平台 Worker 脚本（免 `git` 启动） |
| `GET /nodes` | 列出所有已连接节点、环境类型（K8s/WSL/Windows/Linux）及自动探测到的 GPU/NPU 算力卡 |
| `POST /exec` | 同步执行短命令（`{cmd, cwd?, timeout?, env?, node_id?}`） |
| `POST /jobs` / `GET /jobs/<id>` / `POST /jobs/<id>/kill` | 异步耗时任务、元数据持久化、增量日志轮询（单日志上限 50 MB）与进程树终止 |
| `GET /file` / `PUT /file` / `POST /file/edit` | 原子读写文件与精准文本替换（`edit_file`） |
| `POST /mcp` | 标准 Streamable HTTP MCP（OAuth 2.1 + PKCE；提供 8 个工具：`list_nodes`、`exec_command`、`start_job`、`poll_job`、`kill_job`、`read_file`、`write_file`、`edit_file`） |

---

## 5. 安全设计（Security Model）

1. **双 Token 分离 + OAuth 2.1 PKCE + 7 天自动过期**：`WORKER_TOKEN` 与 `CLIENT_TOKEN` 独立校验（`hmac.compare_digest`）；OAuth 2.1 支持 RFC 9728/8414/7591、PKCE S256 与 Refresh Token，状态以 `chmod 600` 持久化在 `.oauth_state.json`。
2. **401 限频防公网扫描**：单 IP 每分钟认证失败 15 次自动临时 `429` 封禁并静音日志；绑定 `127.0.0.1` 时自动开启 `--trust-proxy` 识别真实来源 IP。
3. **无域名防中间人**：纯 IP 场景使用 `--self-signed-tls` + 容器端 `--tls-pin <SHA256>` 证书指纹强校验。
4. **受控机按需防护**：默认不做路径限制（`$HOME` 或 `/` 兜底，如需锁单目录可显式传 `--workdir <dir> --strict-workdir`）；支持 `--scrub-env` 剔除子进程敏感环境变量；单任务日志默认上限 50 MB 防爆盘。
5. **全量审计 + 一键熔断**：VPS 记录 JSONL 审计日志（`relay_audit.jsonl`，不记录 Token 明文）；随时 `./scripts/start_vps.sh stop` 立即切断访问。

---

## 6. 单元测试与环境诊断

```bash
python3 scripts/setup_vps.py --doctor          # 非交互环境体检
python3 -m unittest discover -s tests -v       # 运行全套端到端自动化测试
```

> 备选方案：若偏好原生 SSH 反向隧道 + `socat`，见 [deploy/ssh-tunnel-legacy.md](./deploy/ssh-tunnel-legacy.md)。

## License

[MIT](./LICENSE)
