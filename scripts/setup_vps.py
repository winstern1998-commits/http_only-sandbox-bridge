#!/usr/bin/env python3
"""
Interactive VPS Setup Wizard & Environment Doctor for http_only-sandbox-bridge (v0.3.0).

Auto-detects VPS environment (Python, public IP, ports 80/443/8765, Caddy/Nginx,
ufw/firewalld, openssl, systemd), guides the user through the best deployment branch
(domain+fresh Caddy / domain+existing proxy / pure-IP self-signed HTTPS), checks
public reachability, and prints both:
  1. Zero-git one-liner to launch the standalone Worker inside any target container
  2. Ready-to-paste bilingual (中文 / English) prompt card for Cloud AI Sandboxes

Usage:
    python3 scripts/setup_vps.py                # Interactive wizard (choose 中文 / English)
    python3 scripts/setup_vps.py --lang zh      # Interactive wizard in Chinese
    python3 scripts/setup_vps.py --lang en      # Interactive wizard in English
    python3 scripts/setup_vps.py --doctor       # Non-interactive environment diagnostics
"""

import argparse
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

TEXT: Dict[str, Dict[str, str]] = {
    "zh": {
        "title": "=== http_only-sandbox-bridge VPS 环境体检与配置向导 ===",
        "detecting": "[1/4] 正在自动检测 VPS 环境...",
        "py_ok": "Python 版本: {ver} (满足 >= 3.8)",
        "pub_ip": "公网 IP: {ip}",
        "ports": "端口状态: 80={p80}, 443={p443}, 8765={p8765}",
        "proxies": "已检测到的反向代理: {proxies}",
        "firewall": "本机防火墙: {fw}",
        "systemd": "systemd 可用: {sd} | openssl 可用: {ssl}",
        "q_domain": "\n[2/4] 你是否有可以指向这台 VPS 的域名？\n  [1] 有域名（推荐：走正规 HTTPS，所有云端沙盒零警告直连）\n  [2] 没有域名，仅用纯 IP（使用内置自签名 HTTPS + SHA-256 指纹校验）\n请选择 [1/2] (默认 1): ",
        "q_domain_name": "请输入你要用于桥接的子域名（例如 bridge.example.com）: ",
        "caddy_fresh": "\n[分支：有域名 + 80/443 空闲 -> Caddy 自动 HTTPS 方案]",
        "caddy_fresh_steps": (
            "1. 在你的域名 DNS 服务商处添加一条 A 记录:\n"
            "   {domain}  ->  {ip}  (先关闭 CDN 代理 / 选 DNS only)\n"
            "2. 在 VPS 安装 Caddy（如尚未安装）并将以下 5 行写入 /etc/caddy/Caddyfile:\n\n"
            "   {domain} {{\n"
            "       reverse_proxy 127.0.0.1:8765 {{\n"
            "           flush_interval -1\n"
            "       }}\n"
            "   }}\n\n"
            "3. 重载 Caddy 并确保防火墙/云安全组放行 80/tcp 和 443/tcp:\n"
            "   caddy validate --config /etc/caddy/Caddyfile && systemctl reload caddy\n"
        ),
        "caddy_busy": "\n[分支：有域名 + 80/443 已被占用（检测到现有反代/服务）]",
        "caddy_busy_steps": (
            "检测到 80/443 已被现有服务占用，为避免冲突，请**不要**覆盖现有配置：\n"
            "• 若使用 Cloudflare 橙云代理（推荐复用已有通配证书），选一个空闲的 CF HTTPS 端口（如 2087 / 8443）：\n"
            "  1. Cloudflare 添加 A 记录: {domain} -> {ip}（开启橙云代理 Proxied）\n"
            "  2. 在 /etc/caddy/Caddyfile 末尾追加:\n\n"
            "     {domain}:{port} {{\n"
            "         tls /etc/caddy/caddy.crt /etc/caddy/caddy.key\n"
            "         reverse_proxy 127.0.0.1:8765 {{\n"
            "             flush_interval -1\n"
            "         }}\n"
            "     }}\n\n"
            "  3. 重载 Caddy 并放行 {port}/tcp（系统防火墙 + 云厂商安全组）\n"
        ),
        "q_port_custom": "请输入你的外部 HTTPS 端口（默认 2087；如果走了 443 直接回车填 443）: ",
        "pure_ip_branch": "\n[分支：无域名纯 IP -> 内置自签名 HTTPS + SHA-256 指纹校验]",
        "pure_ip_note": "提示：将使用 --self-signed-tls 加密流量并防中间人攻击；少数严格云端沙盒可能不信任自签名证书，长期使用仍建议配子域名。",
        "q_ip_port": "请输入 Relay 对外监听端口（默认 8765）: ",
        "q_mode": "\n[3/4] 选择运行方式：\n  [1] 后台守护模式 (--daemon，setsid 脱离终端，随时 start_vps.sh stop 关停)\n  [2] 仅生成 systemd 服务单元配置指引（适合长期开机自启）\n请选择 [1/2] (默认 1): ",
        "starting": "\n[4/4] 正在启动 VPS Relay 并做连通性自检...",
        "pub_check_ok": "[OK] 公网入口自检通过：{url}/health -> 200 OK",
        "pub_check_fail": "[WARN] 公网入口自检未通过 ({url}/health): {err}",
        "pub_hint_fw": "  -> 排查建议 1：检查 VPS 本机防火墙（例如 sudo ufw allow {port}/tcp）",
        "pub_hint_sg": "  -> 排查建议 2：检查云厂商控制台【安全组 / 云防火墙】入站规则是否放行 TCP {port}",
        "pub_hint_502": "  -> 502 Bad Gateway：Caddy/Nginx 已通，但后端 127.0.0.1:8765 端口未匹配或未启动",
        "pub_hint_hairpin": "  -> 提示：少数 VPS 不支持从本机回环访问自己的公网 IP，建议在你自己电脑跑一次 curl {url}/health 最终确认。",
        "systemd_guide": "\n已将环境变量写入 {env_file}（权限 600）。\n如需安装为 systemd 常驻服务，请以 root 执行：\n  sed 's|/opt/http_only-sandbox-bridge|{root}|g' {tpl} > /etc/systemd/system/sandbox-bridge-relay.service\n  systemctl daemon-reload && systemctl enable --now sandbox-bridge-relay\n",
        "done": "\n全部配置完成！随时可运行 `./scripts/start_vps.sh status` 查看状态，或 `./scripts/start_vps.sh prompt --lang zh` 重新打印 AI 提示词。",
    },
    "en": {
        "title": "=== http_only-sandbox-bridge VPS Doctor & Setup Wizard ===",
        "detecting": "[1/4] Auto-detecting VPS environment...",
        "py_ok": "Python version: {ver} (>= 3.8 OK)",
        "pub_ip": "Public IP: {ip}",
        "ports": "Port status: 80={p80}, 443={p443}, 8765={p8765}",
        "proxies": "Detected reverse proxies: {proxies}",
        "firewall": "Local firewall: {fw}",
        "systemd": "systemd available: {sd} | openssl available: {ssl}",
        "q_domain": "\n[2/4] Do you have a domain name that can point to this VPS?\n  [1] Yes (Recommended: trusted HTTPS for all cloud AI sandboxes)\n  [2] No, pure IP only (built-in self-signed HTTPS + SHA-256 certificate pinning)\nChoose [1/2] (default 1): ",
        "q_domain_name": "Enter the subdomain for the bridge (e.g. bridge.example.com): ",
        "caddy_fresh": "\n[Branch: Domain + Free 80/443 -> Automatic Caddy HTTPS]",
        "caddy_fresh_steps": (
            "1. Create a DNS A-record:\n"
            "   {domain}  ->  {ip}  (DNS only / proxy off while provisioning cert)\n"
            "2. Install Caddy (if missing) and add to /etc/caddy/Caddyfile:\n\n"
            "   {domain} {{\n"
            "       reverse_proxy 127.0.0.1:8765 {{\n"
            "           flush_interval -1\n"
            "       }}\n"
            "   }}\n\n"
            "3. Reload Caddy and allow 80/tcp & 443/tcp in both OS firewall and cloud security group:\n"
            "   caddy validate --config /etc/caddy/Caddyfile && systemctl reload caddy\n"
        ),
        "caddy_busy": "\n[Branch: Domain + Ports 80/443 Already In Use]",
        "caddy_busy_steps": (
            "Ports 80/443 are already occupied. Append a separate block without touching existing services:\n"
            "• If using Cloudflare Proxied (orange cloud) with an origin/wildcard cert, pick a CF HTTPS port (e.g. 2087 / 8443):\n"
            "  1. Add Cloudflare A-record: {domain} -> {ip} (Proxied / Orange Cloud)\n"
            "  2. Append to /etc/caddy/Caddyfile:\n\n"
            "     {domain}:{port} {{\n"
            "         tls /etc/caddy/caddy.crt /etc/caddy/caddy.key\n"
            "         reverse_proxy 127.0.0.1:8765 {{\n"
            "             flush_interval -1\n"
            "         }}\n"
            "     }}\n\n"
            "  3. Reload Caddy and allow {port}/tcp in OS firewall + cloud security group.\n"
        ),
        "q_port_custom": "Enter your external HTTPS port (default 2087; enter 443 if standard): ",
        "pure_ip_branch": "\n[Branch: Pure IP -> Built-in Self-Signed HTTPS + SHA-256 Pinning]",
        "pure_ip_note": "Note: Uses --self-signed-tls with SHA-256 pinning against MITM. Some strict cloud sandboxes reject self-signed certs; use a domain for long-term reliability.",
        "q_ip_port": "Enter Relay public port (default 8765): ",
        "q_mode": "\n[3/4] Choose hosting mode:\n  [1] Background daemon (--daemon via setsid; stop anytime with start_vps.sh stop)\n  [2] Generate systemd persistent service instructions\nChoose [1/2] (default 1): ",
        "starting": "\n[4/4] Starting VPS Relay & running reachability check...",
        "pub_check_ok": "[OK] Public endpoint verified: {url}/health -> 200 OK",
        "pub_check_fail": "[WARN] Public reachability check failed ({url}/health): {err}",
        "pub_hint_fw": "  -> Check 1: OS firewall (e.g. sudo ufw allow {port}/tcp)",
        "pub_hint_sg": "  -> Check 2: Cloud provider Security Group / Firewall inbound TCP {port}",
        "pub_hint_502": "  -> 502 Bad Gateway: Reverse proxy is reachable, but backend 127.0.0.1:8765 is down or mismatched",
        "pub_hint_hairpin": "  -> Note: Some VPS networks disallow loopback to their own public IP. Verify from your laptop via: curl {url}/health",
        "systemd_guide": "\nSaved credentials to {env_file} (mode 600).\nTo install as a persistent systemd service (as root):\n  sed 's|/opt/http_only-sandbox-bridge|{root}|g' {tpl} > /etc/systemd/system/sandbox-bridge-relay.service\n  systemctl daemon-reload && systemctl enable --now sandbox-bridge-relay\n",
        "done": "\nSetup complete! Use `./scripts/start_vps.sh status` anytime or `./scripts/start_vps.sh prompt --lang en` to reprint the AI prompt card.",
    },
}


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def detect_public_ip() -> str:
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=3) as resp:
                ip = resp.read().decode("utf-8", errors="ignore").strip()
                if ip and len(ip) <= 45:
                    return ip
        except Exception:
            continue
    try:
        out = subprocess.check_output(["hostname", "-I"], stderr=subprocess.DEVNULL, timeout=2)
        first = out.decode().strip().split()[0]
        if first:
            return first
    except Exception:
        pass
    return "<YOUR_VPS_PUBLIC_IP>"


def detect_firewall() -> str:
    if shutil.which("ufw"):
        try:
            out = subprocess.check_output(["ufw", "status"], stderr=subprocess.DEVNULL, timeout=2).decode()
            first = out.splitlines()[0].strip() if out.splitlines() else "unknown"
            return f"ufw ({first})"
        except Exception:
            return "ufw (requires sudo to inspect)"
    if shutil.which("firewall-cmd"):
        try:
            out = subprocess.check_output(
                ["firewall-cmd", "--state"], stderr=subprocess.DEVNULL, timeout=2
            ).decode().strip()
            return f"firewalld ({out})"
        except Exception:
            return "firewalld (requires sudo to inspect)"
    return "none detected (check cloud security group)"


def run_doctor() -> Dict[str, Any]:
    proxies: List[str] = []
    if shutil.which("caddy") or Path("/etc/caddy/Caddyfile").exists():
        proxies.append("caddy")
    if shutil.which("nginx"):
        proxies.append("nginx")

    has_systemd = Path("/run/systemd/system").exists() and shutil.which("systemctl") is not None
    info = {
        "python": sys.version.split()[0],
        "public_ip": detect_public_ip(),
        "port_80_in_use": port_in_use(80),
        "port_443_in_use": port_in_use(443),
        "port_8765_in_use": port_in_use(8765),
        "proxies": proxies,
        "firewall": detect_firewall(),
        "systemd": has_systemd,
        "openssl": shutil.which("openssl") is not None,
    }
    return info


def check_public_health(url: str, insecure: bool = False) -> Tuple[bool, str]:
    target = url.rstrip("/") + "/health"
    ctx = ssl._create_unverified_context() if insecure else None
    req = urllib.request.Request(target, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=6, context=ctx) as resp:
            if resp.status == 200:
                return True, "200 OK"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} {exc.reason}"
    except Exception as exc:
        return False, str(exc)


def print_doctor_summary(info: Dict[str, Any], lang: str) -> None:
    t = TEXT[lang]
    print(t["title"])
    print(t["detecting"])
    print("  • " + t["py_ok"].format(ver=info["python"]))
    print("  • " + t["pub_ip"].format(ip=info["public_ip"]))
    print(
        "  • "
        + t["ports"].format(
            p80="USED" if info["port_80_in_use"] else "free",
            p443="USED" if info["port_443_in_use"] else "free",
            p8765="USED" if info["port_8765_in_use"] else "free",
        )
    )
    print(
        "  • "
        + t["proxies"].format(
            proxies=", ".join(info["proxies"]) if info["proxies"] else "none"
        )
    )
    print("  • " + t["firewall"].format(fw=info["firewall"]))
    print(
        "  • "
        + t["systemd"].format(
            sd="yes" if info["systemd"] else "no",
            ssl="yes" if info["openssl"] else "no",
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Interactive VPS setup wizard & environment doctor"
    )
    parser.add_argument("--lang", choices=["zh", "en"], default="", help="Language (zh or en)")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Run non-interactive environment diagnostics and exit",
    )
    parser.add_argument("--json", action="store_true", help="Output --doctor report as JSON")
    args = parser.parse_args()

    lang = args.lang
    if not lang:
        if args.doctor:
            lang = "en"
        else:
            choice = input("Select language / 选择语言: [1] 中文  [2] English (default 1): ").strip()
            lang = "en" if choice == "2" else "zh"

    info = run_doctor()
    if args.doctor:
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print_doctor_summary(info, lang)
        return

    t = TEXT[lang]
    print_doctor_summary(info, lang)

    dom_choice = input(t["q_domain"]).strip() or "1"
    start_cmd = [str(ROOT_DIR / "scripts" / "start_vps.sh")]
    public_url = ""
    check_port = 8765
    is_self_signed = False

    if dom_choice == "1":
        domain = input(t["q_domain_name"]).strip()
        if not domain:
            print("[ERROR] Domain name cannot be empty.", file=sys.stderr)
            sys.exit(1)
        if info["port_80_in_use"] or info["port_443_in_use"] or "caddy" in info["proxies"]:
            ext_port = input(t["q_port_custom"]).strip() or "2087"
            print(t["caddy_busy"])
            print(
                t["caddy_busy_steps"].format(
                    domain=domain, ip=info["public_ip"], port=ext_port
                )
            )
            public_url = f"https://{domain}" if ext_port == "443" else f"https://{domain}:{ext_port}"
            check_port = int(ext_port)
        else:
            print(t["caddy_fresh"])
            print(t["caddy_fresh_steps"].format(domain=domain, ip=info["public_ip"]))
            public_url = f"https://{domain}"
            check_port = 443
        start_cmd.extend(["--host", "127.0.0.1", "--port", "8765", "--public-url", public_url])
    else:
        print(t["pure_ip_branch"])
        print(t["pure_ip_note"])
        ext_port = input(t["q_ip_port"]).strip() or "8765"
        check_port = int(ext_port)
        if info["openssl"]:
            is_self_signed = True
            public_url = f"https://{info['public_ip']}:{ext_port}"
            start_cmd.extend(
                ["--host", "0.0.0.0", "--port", ext_port, "--public-url", public_url, "--self-signed-tls"]
            )
        else:
            public_url = f"http://{info['public_ip']}:{ext_port}"
            start_cmd.extend(["--host", "0.0.0.0", "--port", ext_port, "--public-url", public_url])

    mode_choice = input(t["q_mode"]).strip() or "1"
    start_cmd.append("--daemon")

    print(t["starting"])
    res = subprocess.run(start_cmd)
    if res.returncode != 0:
        sys.exit(res.returncode)

    ok, detail = check_public_health(public_url, insecure=is_self_signed)
    if ok:
        print("\n" + t["pub_check_ok"].format(url=public_url))
    else:
        print("\n" + t["pub_check_fail"].format(url=public_url, err=detail))
        if "502" in detail:
            print(t["pub_hint_502"])
        print(t["pub_hint_fw"].format(port=check_port))
        print(t["pub_hint_sg"].format(port=check_port))
        print(t["pub_hint_hairpin"].format(url=public_url))

    if mode_choice == "2":
        print(
            t["systemd_guide"].format(
                env_file=ROOT_DIR / ".bridge.env",
                root=ROOT_DIR,
                tpl=ROOT_DIR / "deploy" / "sandbox-bridge-relay.service",
            )
        )

    print("")
    subprocess.run([str(ROOT_DIR / "scripts" / "start_vps.sh"), "prompt", "--lang", lang])
    print(t["done"])


if __name__ == "__main__":
    main()
