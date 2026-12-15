# http_only-sandbox-bridge

> **VPS 单点部署，容器零 `git` 一键接入。**  
> 仅需一台带公网 IP 的 VPS，让任何“只开放出站 HTTP/HTTPS 的云端 AI 沙盒”或支持远程 MCP 的客户端，安全、稳定、拿来即用地在你的内网 K8s 容器 / GPU / NPU / WSL / 原生 Windows (PowerShell) 环境里执行命令与读写文件。

[English README](./README_EN.md)

---

## 1. 背景：为什么需要这个工程？

许多云端 AI Agent 沙盒出于隔离策略，网络出口**仅允许出站 HTTP/HTTPS**：
- ❌ 无法直连 SSH，也无法访问位于 NAT / 内网后的 K8s Pod、GPU/昇腾 NPU 训练集群或本地 WSL；
- ❌ 部分云端沙盒不支持挂载自定义远程 MCP，而另一部分 IDE/Agent 又只认标准 MCP。

**`http_only-sandbox-bridge`** 用 **纯 Python 3 标准库（零第三方依赖）** 提供统一解法：
- **只有 VPS 需要完整仓库**，容器端不需要 `git`、不需要能连 GitHub、不需要污染业务目录；
- **全套只有两个核心入口**：VPS 端（`setup_vps.py` / `start_vps.sh`）+ 容器端单文件（`/bootstrap/worker.py`）；
- **REST API 与 Streamable HTTP MCP（`POST /mcp`）双兼容**，一台 VPS 同时纳管任意多台容器。

---

## 2. 前置条件与 30 秒选型决策树

### 硬性必要条件（仅 4 条，缺一不可）

| 角色 | 必要条件 | 说明 |
| :--- | :--- | :--- |
| **VPS 网络** | 有公网 IP，且**至少 1 个入站 TCP 端口**对公网开放 | 系统防火墙（`ufw`/`firewalld`）与云厂商安全组需同时放行 |
| **VPS 环境** | Python 3.8+ 且本仓库已放到 VPS 上 | 零第三方库，无需 `pip` / `apt` / `socat` |
| **容器网络** | 容器能**主动出站**访问 VPS 的 HTTP/HTTPS 端口 | 容器无需公网 IP、无需 SSH、无需 root、无需能连 GitHub |
| **容器环境** | Python 3.8+ | 连 `git` 都不必装 |

### 可选前置条件 → 自动分流路径

| 你的环境情况 | 推荐执行路径 |
| :--- | :--- |
| **有域名 + VPS 80/443 空闲**（最推荐） | 跑 `python3 scripts/setup_vps.py` → 自动给出 3 行 Caddyfile，Caddy 自动签发正规 HTTPS，Relay 仅监听 `127.0.0.1:8765` |
| **有域名 + 80/443 已被占用**（已有 Caddy/Nginx/derper） | 跑 `python3 scripts/setup_vps.py` → 自动检测冲突，给出不碰 `80/443` 的独立端口追加配置（如配合 Cloudflare 橙云 `2087`/`8443`） |
| **无域名，只有裸 VPS IP** | `./scripts/start_vps.sh --self-signed-tls --daemon` → 自动用 `openssl` 生成 IP 证书并输出 **SHA-256 指纹**，容器端 `--tls-pin` 强校验防中间人 |
| **想长期常驻 vs 临时用完即毁** | 临时用直接 `--daemon`（`setsid` 脱离终端，`stop` 秒断）；长期用直接套用 `deploy/sandbox-bridge-relay.service`（`systemd`）+ `.bridge.env` |

---

## 3. 快速开始（两步闭环）

### 第一步：在 VPS 上运行体检与配置向导（支持中/英双语）
```bash
git clone https://github.com/winstern1998-commits/http_only-sandbox-bridge.git
cd http_only-sandbox-bridge

# 交互式体检 + 自动选分支 + 公网可达性验证 + 生成容器命令与 AI 提示词卡片
python3 scripts/setup_vps.py
```
> 老手日常启停也可以直接用 `./scripts/start_vps.sh`：
> ```bash
> # 配合已有 Caddy/Cloudflare HTTPS（--reuse-tokens 可复用上次 Token，容器免重启）
> ./scripts/start_vps.sh --host 127.0.0.1 --port 8765 --public-url https://bridge.example.com:2087 --reuse-tokens --daemon
>
> # 常用管理命令
> ./scripts/start_vps.sh status            # 查看存活状态与在线容器列表
> ./scripts/start_vps.sh prompt --lang zh  # 重新打印给云端 AI 粘贴的提示词卡片（支持 zh / en）
> ./scripts/start_vps.sh stop              # 立即停止并切断全部外部访问
> ```

### 第二步：在目标容器里复制一行启动（无需 `git`，不污染项目目录）
直接复制 VPS 输出的那一行命令在目标容器（K8s Pod / GPU / NPU / WSL）运行即可：
```bash
curl -fsSL "https://bridge.example.com:2087/bootstrap/worker.py" -o /tmp/sandbox_worker.py && \
python3 /tmp/sandbox_worker.py \
  --relay "https://bridge.example.com:2087" \
  --worker-token "<VPS打印的WORKER_TOKEN>" \
  --scrub-env \
  --daemon
```
* **给多台容器起短别名（推荐）**：加 `--node-id npu16` / `--node-id cpu2` / `--node-id wsl`，方便 AI 精准调度。
* **容器端自管**：查状态 `python3 /tmp/sandbox_worker.py --status`；停止 `python3 /tmp/sandbox_worker.py --stop`。
* **连 `curl` 都没有的极简容器**：直接用 Python 下载：
  `python3 -c 'import urllib.request; urllib.request.urlretrieve("https://bridge.example.com:2087/bootstrap/worker.py", "/tmp/sandbox_worker.py")'`

### 第三步：把提示词卡片贴进任意云端 AI 沙盒
直接复制 `setup_vps.py` 或 `./scripts/start_vps.sh prompt --lang zh` 输出的提示词卡片，填上目标项目目录和需求发给云端 AI 即可开干；支持远程 MCP 的客户端直接填 `POST <Bridge URL>/mcp` + `Authorization: Bearer <CLIENT_TOKEN>`。

---

## 4. HTTP REST & MCP API 速查

除 `/health`、`/help`、`/bootstrap/worker.py` 外，均需携带 `Authorization: Bearer <CLIENT_TOKEN>`。

| 接口 | 用途 |
| :--- | :--- |
| `GET /health` | 公开健康检查（仅返回在线节点数 `online_node_count`，不暴露节点名） |
| `GET /help` | 自描述 API 文档与 `curl` 示例（供 AI 沙盒自动发现） |
| `GET /bootstrap/worker.py` | 下发单文件零依赖 Worker 脚本（容器免 `git` 启动） |
| `GET /nodes` | 列出所有已连接容器节点、环境类型（K8s/WSL/Docker）及自动探测到的 GPU/NPU 算力卡 |
| `POST /exec` | 同步执行短命令（`{cmd, cwd?, timeout?, env?, node_id?}`） |
| `POST /jobs` / `GET /jobs/<id>` / `POST /jobs/<id>/kill` | 异步耗时任务、元数据持久化、增量日志轮询（单日志上限 50 MB）与进程组终止 |
| `GET /file` / `PUT /file` | 原子读写文件（支持 `utf-8` / `base64`） |
| `POST /mcp` | 标准 Streamable HTTP MCP（JSON-RPC 2.0：`list_nodes`、`exec_command`、`start_job`、`poll_job`、`kill_job`、`read_file`、`write_file`） |

---

## 5. 安全设计（Security Model）

1. **双 Token 分离 + 7 天自动过期**：`WORKER_TOKEN` 与 `CLIENT_TOKEN` 独立校验（`hmac.compare_digest`），`CLIENT_TOKEN` 默认 7 天过期（`--ttl 604800`），凭据以 `chmod 600` 保存在 `.bridge.env`。
2. **401 限频防公网扫描**：单 IP 每分钟认证失败 15 次自动临时 `429` 封禁并静音日志；绑定 `127.0.0.1` 时自动开启 `--trust-proxy` 识别真实来源 IP。
3. **无域名防中间人**：纯 IP 场景使用 `--self-signed-tls` + 容器端 `--tls-pin <SHA256>` 证书指纹强校验。
4. **容器侧按需防护**：默认不做路径限制（`$HOME` 或 `/` 兜底，如需锁单目录可显式传 `--workdir <dir> --strict-workdir`）；支持 `--scrub-env` 剔除子进程敏感环境变量；单任务日志默认上限 50 MB 防爆盘。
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
