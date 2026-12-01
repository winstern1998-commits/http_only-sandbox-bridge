# http_only-sandbox-bridge

> **仅靠一台带公网 IP 的 VPS，让任何“只开放出站 HTTP/HTTPS 的云端 AI 沙盒”或支持远程 MCP 的客户端，安全、稳定、拿来即用地在你的内网 K8s 容器 / GPU / NPU 算力节点里执行命令与读写文件。**

[English README](./README_EN.md)

---

## 1. 背景：为什么需要这个工程？

越来越多强大的云端 AI Agent（如网页版任务模式沙盒）自带代码执行环境，但出于安全隔离，它们的网络出口通常**被严格限制为仅允许出站 HTTP/HTTPS 请求**：

- ❌ 无法直接发起 SSH 连接进入你的内网服务器或 Kubernetes 集群
- ❌ 无法访问位于内网 / NAT 之后、没有公网 IP 的 GPU / 昇腾 NPU 算力容器
- ❌ 许多沙盒无法挂载自定义远程 MCP（而另一些 IDE/Agent 又只支持标准 MCP）

与此同时，你的真实开发环境（K8s Pod、训练集群、公司内网容器）往往藏在集群 NAT 后面，外部无法主动直连，但容器内部**可以主动访问外网的 HTTP/HTTPS 端口**。

**`http_only-sandbox-bridge`** 正是为弥合这道鸿沟而生：只要中间放一台有公网 IP 的普通 VPS，两端分别 `git clone` 后**各运行一个脚本**，只要两边都打印 `[OK]`，任意仅支持 HTTP/HTTPS 出站的云端 AI 沙盒（以及任何支持 **Streamable HTTP MCP** 的客户端）立刻就能在你的目标容器里跑命令、启动后台长任务、拉取实时日志和修改代码。

---

## 2. 网络架构与原理

本工程采用 **纯 Python 3 零依赖的 `VPS Relay + 容器 Worker` 长轮询（Long-Polling）架构**：

```text
┌────────────────────────────┐      REST API 或 POST /mcp (JSON-RPC 2.0)
│  云端 AI 沙盒 / MCP 客户端   │ ──────────────────────────────────────────┐
│  (仅支持出站 HTTP/HTTPS)    │        Authorization: Bearer CLIENT_TOKEN ▼
└────────────────────────────┘                          ┌─────────────────────────────┐
                                                        │     VPS 公网中转 (Relay)     │
                                                        │   ./scripts/start_vps.sh    │
                                                        │  127.0.0.1:8765 + Caddy HTTPS│
                                                        └─────────────────────────────┘
                                                                          ▲
                                                         由内向外 HTTP/HTTPS 长轮询
                                                            (X-Worker-Token 鉴权)
                                                                          │
┌────────────────────────────┐      subprocess / file I/O  ┌──────────────────────────┐
│  目标容器内 Shell & 算力卡  │ ◀────────────────────────── │  目标容器 Worker Agent    │
│  (GPU / Ascend NPU / FS)   │                             │ ./scripts/start_container│
└────────────────────────────┘                             └──────────────────────────┘
```

### 为什么不直接用 `SSH -R + socat`？
- **旧方案痛点**：需要在 VPS 上 `apt update && apt install socat`、在容器里装 `openssh-client`、配置 SSH 免密公钥、维护 3 个容易断连的进程。
- **本方案优势**：全部使用 **Python 3 标准库（零第三方依赖）**。容器主动向 VPS 发起 HTTP/HTTPS 长轮询，断线自动指数退避重连，**不需要 `apt`、不需要 `socat`、不需要 `ssh`、不需要 `pip`**，天然穿透任何仅允许 HTTP/HTTPS 的企业代理或 Cloudflare 橙云。
- 如果你仍偏好原生 SSH 隧道方案，详见 [deploy/ssh-tunnel-legacy.md](./deploy/ssh-tunnel-legacy.md)。

---

## 3. 前提条件与隐含假设（避坑清单）

| 角色 | 显式 / 隐含前提 | 检查方式 / 备注 |
| :--- | :--- | :--- |
| **VPS** | 拥有公网 IP（强烈建议配域名 + Caddy 自动 HTTPS） | 见 [deploy/Caddyfile.example](./deploy/Caddyfile.example) |
| **VPS** | **系统防火墙**放行入口端口 | Ubuntu: `sudo ufw allow <PORT>/tcp`；若走 Caddy 仅需暴露 HTTPS 端口，关掉 `8765` |
| **VPS** | **云厂商控制台安全组 / 防火墙**放行对应 TCP 入站端口 | 最常见超时原因，务必在云后台确认 Inbound 规则 |
| **VPS & 容器** | 已安装 **Python 3.8+** | `python3 --version`；无需 `pip`、无需 `apt update` |
| **目标容器** | 具备**出站访问** VPS 入口端口的能力（HTTP/HTTPS） | `curl -m 5 https://<你的域名>/health` 应返回 `{"status":"ok", ...}`；容器无需公网 IP |
| **Cloudflare 橙云代理（可选）** | 若通过 Cloudflare 橙云反代，需使用 CF 支持的 HTTPS 端口（`443`/`2053`/`2083`/`2087`/`2096`/`8443`） | 本项目已内置常规浏览器 `User-Agent`，避免被 Cloudflare WAF 拦截 `Python-urllib` 默认 UA 导致 `403` |
| **云端 AI 沙盒** | 能出站访问 VPS 入口端口 | 少数沙盒仅放行 `80/443`，此时请将 VPS 入口挂在 `443` |

---

## 4. 快速开始（两步拿来即用）

### 第一步：在 VPS 上运行
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge

# 推荐：仅监听本机 127.0.0.1，前面套 Caddy/Cloudflare HTTPS（加 --daemon 可后台运行）
./scripts/start_vps.sh \
  --host 127.0.0.1 \
  --port 8765 \
  --public-url https://bridge.example.com:2087 \
  --daemon

# 一键停止后台进程：
./scripts/start_vps.sh stop
```
看到 `[OK] VPS Relay is running and passed local /health check!` 后，终端会自动打印容器启动命令和给云端 AI 沙盒的接入信息。

### 第二步：在目标 K8s 容器里运行
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge

./scripts/start_container.sh \
  --relay "https://bridge.example.com:2087" \
  --worker-token "<VPS打印的WORKER_TOKEN>" \
  --scrub-env \
  --daemon

# 一键停止后台进程：
./scripts/start_container.sh stop
```
脚本会自动预检 VPS 连通性，连接注册后输出 `[OK] Connected to Relay ...`。

### 第三步：验证连通性
```bash
python3 scripts/verify_bridge.py \
  --url https://bridge.example.com:2087 \
  --client-token <VPS打印的CLIENT_TOKEN>
```

---

## 5. 接入方式：纯 HTTP 沙盒 & 远程 MCP 双兼容

### 方式 A：纯 HTTP/HTTPS 云端 AI 沙盒
把 `Bridge URL` 和 `Client Token` 发给 AI 沙盒即可。沙盒先请求 `GET /help` 即可获取全部接口和调用示例：

| 方法与路径 | 用途 | 请求示例 / 参数 |
| :--- | :--- | :--- |
| `GET /health` | 公开健康检查（仅返回在线节点数，不暴露节点名） | 无需鉴权 |
| `GET /help` | 自描述 API 文档与调用示例 | 无需鉴权 |
| `GET /nodes` | 查看已连接容器节点列表与元信息 | — |
| `POST /exec` | 同步执行短命令（默认 30s，上限 120s） | `{"cmd": "npu-smi info", "cwd": ".", "timeout": 30}` |
| `POST /jobs` | 异步启动耗时后台任务（元数据落盘持久化 + 50MB 日志上限） | `{"cmd": "python3 train.py", "cwd": "."}` |
| `GET /jobs` | 列出当前容器所有后台任务 | 可选 `?node_id=...` |
| `GET /jobs/<id>` | 轮询任务状态并增量拉取日志 | `?offset=0&limit=65536` |
| `POST /jobs/<id>/kill` | 终止后台任务进程组 | `{"force": false}` |
| `GET /file` / `PUT /file` | 原子读写文件（支持 `utf-8` / `base64`） | `?path=src/main.py` |

### 方式 B：标准 Streamable HTTP MCP 客户端（`POST /mcp`）
所有支持远程 Streamable HTTP MCP 的客户端（如 Cursor、Claude 等）可直接接入：
- **URL**：`https://bridge.example.com:2087/mcp`
- **Header**：`Authorization: Bearer <CLIENT_TOKEN>`
- **暴露的 MCP Tools**：`list_nodes`、`exec_command`、`start_job`、`poll_job`、`kill_job`、`read_file`、`write_file`

---

## 6. 安全设计（Security Model）

1. **双 Token 分离 + TTL 自动过期**：`WORKER_TOKEN` 与 `CLIENT_TOKEN` 独立校验（`hmac.compare_digest`），`CLIENT_TOKEN` 默认 7 天自动过期（`--ttl 604800`）。
2. **401 限频防扫描**：同一 IP 1 分钟内认证失败达 15 次（可配 `--rate-limit`）自动临时返回 `429` 并静音日志；监听 `127.0.0.1` 时自动启用 `--trust-proxy` 读取 `CF-Connecting-IP` / `X-Forwarded-For`。
3. **最小信息暴露**：未鉴权的 `/health` 仅返回在线节点数量，不泄露真实 Pod 名称。
4. **容器侧防护**：默认不做路径限制（以 `$HOME` 或 `/` 兜底，方便 Agent 访问目标项目任意目录；如需锁定单目录可显式传 `--workdir <dir> --strict-workdir`）；支持 `--scrub-env` 剔除子进程中无关敏感环境变量（`*_TOKEN`、`*_SECRET`、`AWS_*`、`GITHUB_*`、`HF_*`、`KUBERNETES_*` 等）；异步任务日志默认上限 50MB 防爆盘。
5. **全量审计日志 + 用完即停**：VPS 端记录 JSONL 审计日志（`relay_audit.jsonl`，不含 Token 明文）；执行 `./scripts/start_vps.sh stop` 即可瞬间切断通道。

---

## 7. 运行自动化测试

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
