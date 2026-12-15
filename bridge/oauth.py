"""
Zero-dependency OAuth 2.1 Authorization Server for http_only-sandbox-bridge MCP.

Implements the MCP Remote Authorization specification (2025-03-26 / 2025-06-18):
  - RFC 9728: OAuth Protected Resource Metadata (/.well-known/oauth-protected-resource)
  - RFC 8414: OAuth Authorization Server Metadata (/.well-known/oauth-authorization-server)
  - RFC 7591: Dynamic Client Registration (POST /oauth/register)
  - OAuth 2.1 Authorization Code + PKCE (S256 / plain) + Refresh Tokens
  - Optional pre-configured static Client ID / Client Secret for UI forms

Uses Python 3.8+ standard library only.
"""

import base64
import hashlib
import html
import json
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bridge.common import safe_equal

DEFAULT_ACCESS_TOKEN_TTL = 7 * 24 * 3600    # 7 days
DEFAULT_REFRESH_TOKEN_TTL = 90 * 24 * 3600  # 90 days
AUTH_CODE_TTL = 180                         # 3 minutes
DEFAULT_STATIC_CLIENT_ID = "sandbox-bridge"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def verify_pkce(code_verifier: str, code_challenge: str, method: str) -> bool:
    if not code_challenge:
        return True
    if not code_verifier:
        return False
    m = (method or "plain").upper()
    if m == "S256":
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        return safe_equal(_b64url(digest), code_challenge)
    if m == "PLAIN":
        return safe_equal(code_verifier, code_challenge)
    return False


class OAuthStore:
    """Thread-safe OAuth 2.1 client, auth-code, and token store with optional JSON persistence."""

    def __init__(
        self,
        admin_secret: str,
        static_client_id: str = DEFAULT_STATIC_CLIENT_ID,
        static_client_secret: Optional[str] = None,
        access_token_ttl: int = DEFAULT_ACCESS_TOKEN_TTL,
        refresh_token_ttl: int = DEFAULT_REFRESH_TOKEN_TTL,
        state_file: Optional[str] = None,
    ) -> None:
        self.admin_secret = admin_secret
        self.static_client_id = static_client_id.strip() or DEFAULT_STATIC_CLIENT_ID
        self.static_client_secret = (
            static_client_secret.strip()
            if static_client_secret is not None and static_client_secret.strip()
            else admin_secret
        )
        self.access_token_ttl = max(300, int(access_token_ttl or DEFAULT_ACCESS_TOKEN_TTL))
        self.refresh_token_ttl = max(3600, int(refresh_token_ttl or DEFAULT_REFRESH_TOKEN_TTL))
        self.state_file = Path(state_file) if state_file else None
        self._lock = threading.Lock()
        self._clients: Dict[str, Dict[str, Any]] = {}
        self._codes: Dict[str, Dict[str, Any]] = {}
        self._access_tokens: Dict[str, Dict[str, Any]] = {}
        self._refresh_tokens: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_file or not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            now = time.time()
            self._clients = data.get("clients", {}) or {}
            self._access_tokens = {
                k: v
                for k, v in (data.get("access_tokens", {}) or {}).items()
                if v.get("expires_at", 0) > now
            }
            self._refresh_tokens = {
                k: v
                for k, v in (data.get("refresh_tokens", {}) or {}).items()
                if v.get("expires_at", 0) > now
            }
        except Exception:
            pass

    def _save_locked(self) -> None:
        if not self.state_file:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "clients": self._clients,
                "access_tokens": self._access_tokens,
                "refresh_tokens": self._refresh_tokens,
            }
            tmp = self.state_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.state_file)
            try:
                os.chmod(self.state_file, 0o600)
            except OSError:
                pass
        except OSError:
            pass

    def register_client(self, req: Dict[str, Any]) -> Dict[str, Any]:
        redirect_uris = req.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            raise ValueError("redirect_uris must be a non-empty array")
        clean_uris = [str(u).strip() for u in redirect_uris if str(u).strip()]
        if not clean_uris:
            raise ValueError("redirect_uris must contain valid URIs")

        auth_method = str(req.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            auth_method = "none"

        client_id = f"mcp_{secrets.token_hex(12)}"
        client_secret = "" if auth_method == "none" else f"mcs_{secrets.token_hex(24)}"
        now = int(time.time())
        record: Dict[str, Any] = {
            "client_id": client_id,
            "client_name": str(req.get("client_name") or "MCP Client")[:128],
            "redirect_uris": clean_uris,
            "grant_types": req.get("grant_types") or ["authorization_code", "refresh_token"],
            "response_types": req.get("response_types") or ["code"],
            "token_endpoint_auth_method": auth_method,
            "client_id_issued_at": now,
        }
        if client_secret:
            record["client_secret"] = client_secret
            record["client_secret_expires_at"] = 0

        with self._lock:
            self._clients[client_id] = record
            self._save_locked()
        return dict(record)

    def get_client(self, client_id: str) -> Optional[Dict[str, Any]]:
        if safe_equal(client_id, self.static_client_id):
            return {
                "client_id": self.static_client_id,
                "client_secret": self.static_client_secret,
                "client_name": "Pre-configured MCP Client",
                "redirect_uris": [],  # Allow any HTTPS / localhost redirect URI for static client
                "token_endpoint_auth_method": "client_secret_post",
                "static": True,
            }
        with self._lock:
            rec = self._clients.get(client_id)
            return dict(rec) if rec else None

    def is_redirect_uri_allowed(self, client: Dict[str, Any], redirect_uri: str) -> bool:
        if not redirect_uri:
            return False
        parsed = urllib.parse.urlparse(redirect_uri)
        if parsed.scheme not in ("https", "http"):
            return False
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            return False
        if client.get("static"):
            return True
        allowed: List[str] = client.get("redirect_uris") or []
        return redirect_uri in allowed

    def verify_admin_secret(self, secret: str) -> bool:
        return bool(secret) and safe_equal(secret.strip(), self.admin_secret)

    def issue_code(
        self,
        client_id: str,
        redirect_uri: str,
        scope: str,
        code_challenge: str,
        code_challenge_method: str,
        resource: str = "",
    ) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock:
            # Prune expired codes
            now = time.time()
            self._codes = {k: v for k, v in self._codes.items() if v["expires_at"] > now}
            self._codes[code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope or "mcp:tools",
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method or "S256",
                "resource": resource,
                "expires_at": now + AUTH_CODE_TTL,
            }
        return code

    def _authenticate_client(
        self, client_id: str, client_secret: str
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        if not client_id:
            return None, "invalid_client"
        client = self.get_client(client_id)
        if not client:
            return None, "invalid_client"
        expected_secret = client.get("client_secret", "")
        if expected_secret:
            if not client_secret or not safe_equal(client_secret, expected_secret):
                return None, "invalid_client"
        return client, ""

    def exchange_code(
        self,
        code: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        client, err = self._authenticate_client(client_id, client_secret)
        if not client:
            return None, err

        with self._lock:
            rec = self._codes.pop(code, None)

        if not rec or rec["expires_at"] < time.time():
            return None, "invalid_grant"
        if not safe_equal(rec["client_id"], client_id):
            return None, "invalid_grant"
        if redirect_uri and rec["redirect_uri"] != redirect_uri:
            return None, "invalid_grant"
        if not verify_pkce(code_verifier, rec["code_challenge"], rec["code_challenge_method"]):
            return None, "invalid_grant"

        return self._mint_tokens(client_id, rec["scope"]), ""

    def refresh(
        self,
        refresh_token: str,
        client_id: str,
        client_secret: str,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        with self._lock:
            rec = self._refresh_tokens.get(refresh_token)
        if not rec or rec["expires_at"] < time.time():
            return None, "invalid_grant"

        effective_client_id = client_id or rec["client_id"]
        if not safe_equal(effective_client_id, rec["client_id"]):
            return None, "invalid_grant"
        client, err = self._authenticate_client(effective_client_id, client_secret)
        if not client:
            return None, err

        with self._lock:
            self._refresh_tokens.pop(refresh_token, None)
        return self._mint_tokens(effective_client_id, rec.get("scope", "mcp:tools")), ""

    def _mint_tokens(self, client_id: str, scope: str) -> Dict[str, Any]:
        now = time.time()
        access_tok = f"bmo_{secrets.token_urlsafe(32)}"
        refresh_tok = f"bmr_{secrets.token_urlsafe(36)}"
        with self._lock:
            self._access_tokens[access_tok] = {
                "client_id": client_id,
                "scope": scope,
                "issued_at": now,
                "expires_at": now + self.access_token_ttl,
            }
            self._refresh_tokens[refresh_tok] = {
                "client_id": client_id,
                "scope": scope,
                "issued_at": now,
                "expires_at": now + self.refresh_token_ttl,
            }
            self._save_locked()
        return {
            "access_token": access_tok,
            "token_type": "Bearer",
            "expires_in": self.access_token_ttl,
            "refresh_token": refresh_tok,
            "scope": scope,
        }

    def is_access_token_valid(self, token: str) -> Tuple[bool, str]:
        with self._lock:
            rec = self._access_tokens.get(token)
        if not rec:
            return False, "Invalid access token"
        if rec["expires_at"] < time.time():
            with self._lock:
                self._access_tokens.pop(token, None)
                self._save_locked()
            return False, "OAuth access token expired"
        return True, ""


def build_protected_resource_metadata(origin: str) -> Dict[str, Any]:
    origin = origin.rstrip("/")
    return {
        "resource": f"{origin}/mcp",
        "authorization_servers": [origin],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["mcp:tools"],
    }


def build_authorization_server_metadata(origin: str) -> Dict[str, Any]:
    origin = origin.rstrip("/")
    return {
        "issuer": origin,
        "authorization_endpoint": f"{origin}/oauth/authorize",
        "token_endpoint": f"{origin}/oauth/token",
        "registration_endpoint": f"{origin}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256", "plain"],
        "token_endpoint_auth_methods_supported": [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ],
        "scopes_supported": ["mcp:tools"],
    }


def render_authorize_html(
    *,
    origin: str,
    client_name: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    scope: str,
    code_challenge: str,
    code_challenge_method: str,
    resource: str,
    error_msg: str = "",
) -> str:
    e = html.escape
    err_html = (
        f'<div class="err">{e(error_msg)}</div>' if error_msg else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Authorize MCP Access · http_only-sandbox-bridge</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    display: flex; align-items: center; justify-content: center;
    min-height: 100vh; margin: 0; padding: 16px;
    background: #0f172a; color: #e2e8f0;
  }}
  .card {{
    width: 100%; max-width: 440px; padding: 28px; border-radius: 14px;
    background: #1e293b; border: 1px solid #334155;
    box-shadow: 0 20px 45px rgba(0,0,0,.35);
  }}
  h1 {{ font-size: 19px; margin: 0 0 6px; }}
  p.sub {{ font-size: 13px; color: #94a3b8; margin: 0 0 18px; line-height: 1.5; }}
  .meta {{
    background: #0f172a; border: 1px solid #334155; border-radius: 10px;
    padding: 12px 14px; font-size: 12.5px; margin-bottom: 18px; word-break: break-all;
  }}
  .meta div {{ margin: 4px 0; }}
  .meta span {{ color: #94a3b8; }}
  label {{ display: block; font-size: 13px; margin-bottom: 6px; color: #cbd5e1; }}
  input[type=password] {{
    width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 8px;
    border: 1px solid #475569; background: #0f172a; color: #f8fafc;
    font-size: 14px; margin-bottom: 14px;
  }}
  .err {{
    background: rgba(239,68,68,.15); border: 1px solid #ef4444; color: #fecaca;
    padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-bottom: 14px;
  }}
  .actions {{ display: flex; gap: 10px; }}
  button {{
    flex: 1; padding: 10px 14px; border-radius: 8px; font-size: 14px;
    font-weight: 600; cursor: pointer; border: none;
  }}
  .approve {{ background: #2563eb; color: #fff; }}
  .approve:hover {{ background: #1d4ed8; }}
  .deny {{ background: #334155; color: #e2e8f0; }}
  .deny:hover {{ background: #475569; }}
</style>
</head>
<body>
  <div class="card">
    <h1>授权 MCP 客户端接入 / Authorize MCP</h1>
    <p class="sub">允许该 AI 客户端通过你的 Bridge 远程执行命令和读写文件。<br>输入 VPS 上的 <code>CLIENT_TOKEN</code> 以确认授权。</p>
    <div class="meta">
      <div><span>Bridge:</span> {e(origin)}/mcp</div>
      <div><span>Client:</span> {e(client_name)} ({e(client_id)})</div>
      <div><span>Redirect:</span> {e(redirect_uri)}</div>
    </div>
    {err_html}
    <form method="POST" action="/oauth/authorize">
      <input type="hidden" name="client_id" value="{e(client_id)}">
      <input type="hidden" name="redirect_uri" value="{e(redirect_uri)}">
      <input type="hidden" name="state" value="{e(state)}">
      <input type="hidden" name="scope" value="{e(scope)}">
      <input type="hidden" name="code_challenge" value="{e(code_challenge)}">
      <input type="hidden" name="code_challenge_method" value="{e(code_challenge_method)}">
      <input type="hidden" name="resource" value="{e(resource)}">
      <label for="token">CLIENT_TOKEN</label>
      <input id="token" type="password" name="admin_secret" placeholder="输入 CLIENT_TOKEN" autocomplete="off" autofocus>
      <div class="actions">
        <button class="deny" type="submit" name="decision" value="deny">拒绝 / Deny</button>
        <button class="approve" type="submit" name="decision" value="approve">授权 / Approve</button>
      </div>
    </form>
  </div>
</body>
</html>"""
