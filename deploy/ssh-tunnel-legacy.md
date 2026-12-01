# 备选方案：SSH 反向隧道 + socat（Legacy Mode）

> 主仓库默认采用 **纯 Python 零依赖的 Relay + Worker 长轮询架构**，不需要 `ssh`、`socat` 或 `apt`。  
> 如果你的场景更倾向使用原生 SSH 加密隧道，可按以下方式部署，并留意其额外隐含前提。

## 额外隐含前提（与主方案相比）

| 前提条件 | 说明 |
| :--- | :--- |
| **容器装有 `openssh-client`** | 容器内必须能执行 `ssh` 命令 |
| **VPS 开启 `sshd` 且允许端口转发** | `/etc/ssh/sshd_config` 中 `AllowTcpForwarding yes`（默认开启） |
| **已配置免密 SSH 公钥** | 容器公钥已写入 VPS 的 `~/.ssh/authorized_keys`（若 VPS 禁用密码登录） |
| **VPS 可安装 `socat`（或已有 Nginx/Caddy）** | 若 VPS 未预装，需能正常执行 `apt update && apt install -y socat` |

## 快速步骤

1. **在容器内启动本地 HTTP 服务**（只监听 `127.0.0.1:8765`），并建立 SSH 反向隧道到 VPS：
   ```bash
   ssh -N -p <VPS_SSH_PORT> \
     -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
     -R 127.0.0.1:18765:127.0.0.1:8765 \
     root@<VPS_IP>
   ```
2. **在 VPS 上验证隧道并暴露公网端口**：
   ```bash
   curl http://127.0.0.1:18765/health
   socat TCP-LISTEN:8765,fork,reuseaddr TCP:127.0.0.1:18765
   ```
3. **放行 VPS 系统防火墙与云安全组**的 `8765/tcp` 端口。
