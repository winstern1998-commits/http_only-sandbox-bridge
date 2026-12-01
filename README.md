# http_only-sandbox-bridge

> **仅靠一台带公网 IP 的 VPS，让任何“只开放出站 HTTP/HTTPS 的云端 AI 沙盒”，安全、稳定、拿来即用地在你的内网 K8s 容器 / GPU / NPU 算力节点里执行命令与读写文件。**

[English README](./README_EN.md)

---

## 1. 背景：为什么需要这个工程？

越来越多强大的云端 AI Agent（如网页版任务模式沙盒）自带代码执行环境，但出于安全隔离，它们的网络出口通常**被严格限制为仅允许出站 HTTP/HTTPS 请求**：

- ❌ 无法挂载自定义远程 MCP（Model Context Protocol）
- ❌ 无法直接发起 SSH 连接进入你的内网服务器或 Kubernetes 集群
- ❌ 无法访问位于内网 / NAT 之后、没有公网 IP 的 GPU / 昇腾 NPU 算力容器

与此同时，你的真实开发环境（K8s Pod、训练集群、公司内网容器）往往：
- 藏在集群 NAT 后面，外部无法主动直连；
- 但容器内部**可以主动访问外网的 HTTP/HTTPS 端口**。

**`http_only-sandbox-bridge`** 正是为弥合这道鸿沟而生：只要中间放一台有公网 IP 的普通 VPS，两端分别 `git clone` 后**各运行一个脚本**，只要两边都打印 `[OK]`，任意仅支持 HTTP/HTTPS 出站的云端 AI 沙盒立刻就能在你的目标容器里跑命令、启动后台长任务、拉取实时日志和修改代码。

---

## 2. 网络架构与原理

本工程默认采用 **纯 Python 3 零依赖的 `VPS Relay + 容器 Worker` 长轮询（Long-Polling）架构**：

```text
┌────────────────────────────┐         HTTP/HTTPS + Bearer CLIENT_TOKEN
│    云端 AI 沙盒 (Agent)     │ ──────────────────────────────────────────┐
│  (仅支持出站 HTTP/HTTPS)    │                                           ▼
└────────────────────────────┘                          ┌─────────────────────────────┐
                                                        │     VPS 公网中转 (Relay)     │
                                                        │   ./scripts/start_vps.sh    │
                                                        │  公网 IP :8765 (或 Caddy 443) │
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
- **本方案优势**：全部使用 **Python 3 标准库（零第三方依赖）**。容器主动向 VPS 发起 HTTP/HTTPS 长轮询，断线自动指数退避重连，**不需要 `apt`、不需要 `socat`、不需要 `ssh`、不需要 `pip`**，天然穿透任何仅允许 HTTP/HTTPS 的企业代理或防火墙。
- 如果你仍偏好原生 SSH 隧道方案，详见 [deploy/ssh-tunnel-legacy.md](./deploy/ssh-tunnel-legacy.md)。

---

## 3. 前提条件与隐含假设（避坑清单）

部署前请逐项核对，避免在防火墙或网络策略上踩坑：

### 主方案（纯 Python Relay + Worker，默认推荐）

| 角色 | 显式 / 隐含前提 | 检查方式 / 备注 |
| :--- | :--- | :--- |
| **VPS** | 拥有公网 IP（或绑定域名） | 推荐配域名 + Caddy 自动 HTTPS |
| **VPS** | **系统防火墙**放行监听端口（默认 `8765`，HTTPS 为 `443`） | Ubuntu: `sudo ufw allow 8765/tcp`；CentOS: `firewall-cmd --add-port=8765/tcp --permanent` |
| **VPS** | **云厂商控制台安全组 / 防火墙**放行对应 TCP 入站端口 | 最常见超时原因，务必在云后台确认 Inbound 规则 |
| **VPS & 容器** | 已安装 **Python 3.8+** | `python3 --version`；无需 `pip`、无需 `apt update` |
| **目标容器** | 具备**出站访问** VPS 监听端口的能力（HTTP/HTTPS） | `curl -m 5 http://<VPS_IP>:8765/health` 应返回 `{"status":"ok"}`；容器无需公网 IP |
| **云端 AI 沙盒** | 能出站访问 VPS 监听端口 | 少数云端沙盒仅放行 `80/443` 端口；若 `8765` 超时，请将 VPS 监听端口改为 `80` 或用 Caddy 挂 `443` |
| **Cloudflare 橙云代理（可选）** | 若通过 Cloudflare 橙云反代，需使用 CF 支持的 HTTPS 端口（`443`/`2053`/`2083`/`2087`/`2096`/`8443`） | 本项目已内置常规浏览器 `User-Agent`，避免被 Cloudflare WAF 拦截 `Python-urllib` 默认 UA 导致 `403` |
| **拉取代码** | VPS 与容器可访问 GitHub（或通过镜像/拷贝传入代码） | 若容器无法直连 GitHub，可打包上传到容器共享存储 |

### 备选方案（SSH 反向隧道 + socat）额外前提
若使用 [deploy/ssh-tunnel-legacy.md](./deploy/ssh-tunnel-legacy.md)，除上述防火墙条件外，还**额外要求**：
- VPS 能够联网执行 `apt update && apt install -y socat`（或已安装 Nginx/Caddy）；
- 容器内装有 `openssh-client`，且已将容器公钥写入 VPS 的 `~/.ssh/authorized_keys`；
- VPS 的 `sshd_config` 允许 `AllowTcpForwarding yes`。

---

## 4. 快速开始（两步拿来即用）

### 第一步：在 VPS 上运行
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
./scripts/start_vps.sh --public-url http://<你的VPS公网IP>:8765
```
看到 `[OK] VPS Relay is running and passed local /health check!` 后，终端会自动打印：
1. 给目标容器直接复制执行的 `start_container.sh` 命令（已填好 `--relay` 和 `WORKER_TOKEN`）；
2. 给云端 AI 沙盒直接复制粘贴的接入信息（`Bridge URL` + `CLIENT_TOKEN`）。

> 💡 如果 VPS 端口 `8765` 被云端沙盒限制，可改用 `--port 80`，或按 [deploy/Caddyfile.example](./deploy/Caddyfile.example) 用 Caddy 反代到 `443`（HTTPS）。

### 第二步：在目标 K8s 容器里运行
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge
./scripts/start_container.sh \
  --relay "http://<你的VPS公网IP>:8765" \
  --worker-token "<VPS打印的WORKER_TOKEN>" \
  --workdir "$PWD"
```
脚本会自动先预检 VPS `/health` 连通性，随后连接注册并打印：
```text
[OK] Connected to Relay (...) as node '...' [workdir=..., strict=True]
```

### 第三步：验证并交给云端 AI 沙盒
在任意机器（或直接在云端沙盒里）跑一下自测脚本，或直接把 VPS 打印的 **Bridge URL + Client Token** 发给 AI Agent：
```bash
python3 scripts/verify_bridge.py \
  --url http://<你的VPS公网IP>:8765 \
  --client-token <VPS打印的CLIENT_TOKEN>
```
云端 AI 沙盒只需先请求 `GET <Bridge URL>/help`，就能自动获知全部接口格式并开始在你的容器里执行任务。

---

## 5. 安全设计（Security Model）

向云端沙盒开放远程执行通道必须严守最小权限原则，本工程内置了 5 层防护：

1. **双 Token 职责分离**：`WORKER_TOKEN`（仅用于容器注册与拉取任务）与 `CLIENT_TOKEN`（仅用于给 AI 沙盒调用）相互独立，均采用常数时间比对（`hmac.compare_digest`）。
2. **Client Token 自动过期（TTL）**：`start_vps.sh` 默认设置 `--ttl 14400`（4 小时自动失效），防止遗忘关闭导致长期暴露。
3. **严格工作目录隔离（默认开启）**：容器端默认开启 `strict_workdir=True`，任何 `cwd` 或文件读写尝试逃逸出 `--workdir`（如 `../../etc/passwd`）都会直接返回 `403 Forbidden`。
4. **全量 JSONL 审计日志**：VPS 端默认把每次请求的来源 IP、目标节点、执行命令与文件路径写入 `relay_audit.jsonl`（不记录 Token 明文），方便事后追溯。
5. **用完即毁 + HTTPS 推荐**：
   - 任务结束后在 VPS 或容器任意一端按 `Ctrl+C`，通道立即物理切断；
   - **生产/长期使用请务必开启 HTTPS**（使用 `deploy/Caddyfile.example` 自动签发证书，或给 `bridge.relay` 传入 `--tls-cert`/`--tls-key`），避免明文 HTTP 传输 Token 和命令输出。

---

## 6. HTTP API 速查

除 `/health` 和 `/help` 外，所有外部接口均需携带请求头：`Authorization: Bearer <CLIENT_TOKEN>`。单节点在线时可省略 `node_id`。

| 方法与路径 | 用途 | 请求示例 / 参数 |
| :--- | :--- | :--- |
| `GET /health` | 健康检查与在线节点列表 | 无需鉴权 |
| `GET /help` | 自描述 API 文档（供 AI 沙盒读取） | 无需鉴权 |
| `GET /nodes` | 查看所有已连接容器节点的元信息 | — |
| `POST /exec` | 同步执行短命令（默认超时 30s，上限 120s） | `{"cmd": "npu-smi info", "cwd": ".", "timeout": 30}` |
| `POST /jobs` | 异步启动耗时后台任务（训练、推理、编译） | `{"cmd": "python3 train.py", "cwd": "."}` |
| `GET /jobs` | 列出当前容器所有后台任务 | 可选 `?node_id=...` |
| `GET /jobs/<id>` | 轮询任务状态并增量拉取日志（防代理超时） | `?offset=0&limit=65536` |
| `POST /jobs/<id>/kill` | 终止后台任务进程组 | `{"force": false}` |
| `GET /file` | 读取文件（支持分段与 base64） | `?path=src/main.py&encoding=utf-8` |
| `PUT /file` | 原子写入文件（避免 shell 转义错误） | `{"path": "a.py", "content": "...", "mkdir": true}` |

---

## 7. 本地运行单元测试

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
