#!/usr/bin/env python3
"""
VPS-side zero-dependency HTTP Relay & OAuth 2.1 Streamable HTTP MCP Server (v0.5.0).

Architecture:
    Gemini Web / Claude Web / MCP Client / HTTP-only Cloud Sandbox
        --[OAuth 2.1 or Bearer CLIENT_TOKEN]--> VPS Relay (REST API + Streamable HTTP /mcp)
        <--[HTTP Long-Polling + WORKER_TOKEN]-- Target Workers (Linux / WSL / Windows / K8s)

All communication uses Python 3 standard library only (no pip, no socat, no SSH).
"""

import argparse
import base64
import json
import os
import queue
import secrets
import ssl
import threading
import time
import urllib.parse
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from bridge import __version__
from bridge.common import MAX_BODY_BYTES, audit_log, log, safe_equal
from bridge.oauth import (
    DEFAULT_STATIC_CLIENT_ID,
    OAuthStore,
    build_authorization_server_metadata,
    build_protected_resource_metadata,
    render_authorize_html,
)

NODE_OFFLINE_SEC = 75.0
SUPPORTED_MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_nodes",
        "description": "List all connected workers (Linux containers, WSL, Windows PowerShell, VPS) with their online status, OS, shell type, and metadata.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "exec_command",
        "description": "Execute a synchronous shell command on a target node (bash on Linux/WSL/macOS, PowerShell on Windows; max timeout 120s).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd": {"type": "string", "description": "Shell command to run"},
                "cwd": {"type": "string", "description": "Optional working directory"},
                "timeout": {"type": "number", "description": "Timeout in seconds (1-120, default 30)"},
                "node_id": {"type": "string", "description": "Target node_id (optional when only 1 node is online; check list_nodes)"},
            },
            "required": ["cmd"],
        },
    },
    {
        "name": "start_job",
        "description": "Start a long-running background shell job on a target node and return its job_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd": {"type": "string", "description": "Shell command to run asynchronously"},
                "cwd": {"type": "string", "description": "Optional working directory"},
                "node_id": {"type": "string", "description": "Optional target node_id"},
            },
            "required": ["cmd"],
        },
    },
    {
        "name": "poll_job",
        "description": "Poll the status and incremental log output of a background job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by start_job"},
                "offset": {"type": "integer", "description": "Byte offset into log output (default 0)"},
                "limit": {"type": "integer", "description": "Max bytes to read (default 65536)"},
                "node_id": {"type": "string", "description": "Optional target node_id"},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "kill_job",
        "description": "Terminate a running background job and its process tree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID to terminate"},
                "force": {"type": "boolean", "description": "Force kill (SIGKILL / taskkill /F)"},
                "node_id": {"type": "string", "description": "Optional target node_id"},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a file on a target node (utf-8 or base64, supports byte offset/limit).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative or absolute file path"},
                "encoding": {"type": "string", "enum": ["utf-8", "base64"], "description": "Default utf-8"},
                "offset": {"type": "integer", "description": "Byte offset (default 0)"},
                "limit": {"type": "integer", "description": "Max bytes (default 262144)"},
                "node_id": {"type": "string", "description": "Optional target node_id"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Atomically write content to a file on a target node.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path"},
                "content": {"type": "string", "description": "File content (utf-8 or base64)"},
                "encoding": {"type": "string", "enum": ["utf-8", "base64"], "description": "Default utf-8"},
                "mkdir": {"type": "boolean", "description": "Create parent directories if missing (default true)"},
                "node_id": {"type": "string", "description": "Optional target node_id"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "In-place targeted text replacement inside a UTF-8 file on a target node (requires unique match unless replace_all=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path"},
                "old_text": {"type": "string", "description": "Exact text to find"},
                "new_text": {"type": "string", "description": "Replacement text"},
                "replace_all": {"type": "boolean", "description": "Replace all occurrences (default false)"},
                "node_id": {"type": "string", "description": "Optional target node_id"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
]


class AuthRateLimiter:
    """In-memory per-IP sliding window rate limiter for 401 auth failures."""

    def __init__(
        self, max_failures: int = 15, window_sec: float = 60.0, ban_sec: float = 120.0
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.ban_sec = ban_sec
        self._lock = threading.Lock()
        self._failures: Dict[str, Deque[float]] = {}
        self._banned_until: Dict[str, float] = {}

    def is_banned(self, ip: str) -> Tuple[bool, int]:
        if self.max_failures <= 0:
            return False, 0
        now = time.time()
        with self._lock:
            until = self._banned_until.get(ip, 0.0)
            if until > now:
                return True, max(1, int(until - now))
            if until:
                self._banned_until.pop(ip, None)
        return False, 0

    def record_failure(self, ip: str) -> bool:
        """Record an auth failure; returns True if IP just became banned."""
        if self.max_failures <= 0:
            return False
        now = time.time()
        with self._lock:
            dq = self._failures.setdefault(ip, deque())
            dq.append(now)
            cutoff = now - self.window_sec
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_failures:
                self._banned_until[ip] = now + self.ban_sec
                dq.clear()
                return True
        return False


class NodeSession:
    def __init__(self, node_id: str, meta: Dict[str, Any]) -> None:
        self.node_id = node_id
        self.meta = meta
        self.last_seen = time.time()
        self.task_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()

    def touch(self, meta: Optional[Dict[str, Any]] = None) -> None:
        self.last_seen = time.time()
        if meta:
            self.meta.update(meta)

    def is_online(self) -> bool:
        return (time.time() - self.last_seen) <= NODE_OFFLINE_SEC

    def summary(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "online": self.is_online(),
            "last_seen_ago_sec": round(time.time() - self.last_seen, 1),
            "meta": self.meta,
        }


class PendingRequest:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.status_code: int = 504
        self.payload: Dict[str, Any] = {"error": "Worker timed out"}


class RelayState:
    def __init__(
        self,
        client_token: str,
        worker_token: str,
        client_token_ttl: int = 0,
        audit_log_path: Optional[str] = None,
        trust_proxy: bool = False,
        rate_limit_max_failures: int = 15,
        rate_limit_window_sec: float = 60.0,
        rate_limit_ban_sec: float = 120.0,
        public_url: str = "",
        oauth_state_file: Optional[str] = None,
        oauth_client_id: str = DEFAULT_STATIC_CLIENT_ID,
        oauth_client_secret: Optional[str] = None,
    ) -> None:
        self.client_token = client_token
        self.worker_token = worker_token
        self.public_url = public_url.strip().rstrip("/")
        self.started_at = time.time()
        self.client_token_expires_at = (
            self.started_at + client_token_ttl if client_token_ttl > 0 else 0.0
        )
        self.audit_log_path = audit_log_path
        self.trust_proxy = trust_proxy
        self.rate_limiter = AuthRateLimiter(
            max_failures=rate_limit_max_failures,
            window_sec=rate_limit_window_sec,
            ban_sec=rate_limit_ban_sec,
        )
        self.oauth = OAuthStore(
            admin_secret=client_token,
            static_client_id=oauth_client_id,
            static_client_secret=oauth_client_secret,
            access_token_ttl=client_token_ttl if client_token_ttl > 0 else 7 * 24 * 3600,
            state_file=oauth_state_file,
        )
        self._lock = threading.Lock()
        self._nodes: Dict[str, NodeSession] = {}
        self._pending: Dict[str, PendingRequest] = {}

    def is_client_token_valid(self, token: str) -> Tuple[bool, str]:
        if safe_equal(token, self.client_token):
            if self.client_token_expires_at and time.time() > self.client_token_expires_at:
                return False, "Client token expired"
            return True, ""
        ok, _ = self.oauth.is_access_token_valid(token)
        if ok:
            return True, ""
        return False, "Invalid client token"

    def register_node(self, node_id: str, meta: Dict[str, Any]) -> NodeSession:
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None:
                node = NodeSession(node_id, meta)
                self._nodes[node_id] = node
                log("INFO", f"Worker registered: node_id={node_id} meta={meta}")
            else:
                node.touch(meta)
            return node

    def get_node(self, node_id: Optional[str]) -> Tuple[Optional[NodeSession], str]:
        with self._lock:
            online = [n for n in self._nodes.values() if n.is_online()]
            if node_id:
                node = self._nodes.get(node_id)
                if not node:
                    return None, f"Unknown node_id: {node_id}"
                if not node.is_online():
                    return None, f"Node '{node_id}' is offline"
                return node, ""
            if len(online) == 1:
                return online[0], ""
            if len(online) == 0:
                return None, "No worker is currently online"
            ids = ", ".join(n.node_id for n in online)
            return None, f"Multiple nodes online ({ids}); please specify 'node_id'"

    def list_nodes(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [n.summary() for n in self._nodes.values()]

    def online_node_ids(self) -> List[str]:
        with self._lock:
            return [n.node_id for n in self._nodes.values() if n.is_online()]

    def dispatch(
        self,
        node: NodeSession,
        action: str,
        payload: Dict[str, Any],
        timeout: float = 130.0,
    ) -> Tuple[int, Dict[str, Any]]:
        req_id = uuid.uuid4().hex
        pending = PendingRequest()
        with self._lock:
            self._pending[req_id] = pending

        node.task_queue.put(
            {
                "request_id": req_id,
                "action": action,
                "payload": payload,
            }
        )
        finished = pending.event.wait(timeout=timeout)
        with self._lock:
            self._pending.pop(req_id, None)

        if not finished:
            return 504, {"error": f"Timed out waiting for worker '{node.node_id}'"}
        return pending.status_code, pending.payload

    def complete_request(
        self, req_id: str, status_code: int, payload: Dict[str, Any]
    ) -> bool:
        with self._lock:
            pending = self._pending.get(req_id)
        if pending is None:
            return False
        pending.status_code = status_code
        pending.payload = payload
        pending.event.set()
        return True


class RelayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple, state: RelayState) -> None:
        super().__init__(server_address, RelayHandler)
        self.state = state


class RelayHandler(BaseHTTPRequestHandler):
    server: RelayHTTPServer  # type: ignore[assignment]

    def _client_ip(self) -> str:
        if self.server.state.trust_proxy:
            cf_ip = self.headers.get("CF-Connecting-IP", "").strip()
            if cf_ip:
                return cf_ip
            xff = self.headers.get("X-Forwarded-For", "").strip()
            if xff:
                return xff.split(",")[0].strip()
        return self.client_address[0]

    def _public_origin(self) -> str:
        if self.server.state.public_url:
            return self.server.state.public_url
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
        if not proto:
            proto = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
        host = self.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        if not host:
            host = self.headers.get("Host", "").strip()
        if not host:
            h, p = self.server.server_address[:2]
            host = f"{h}:{p}"
        return f"{proto}://{host}".rstrip("/")

    def _cors_headers(self) -> Dict[str, str]:
        return {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
            "Access-Control-Expose-Headers": "Mcp-Session-Id, WWW-Authenticate",
        }

    def log_message(self, format: str, *args: Any) -> None:
        if args and isinstance(args[0], str) and "/_internal/worker/poll" in args[0]:
            return
        ip = self._client_ip()
        banned, _ = self.server.state.rate_limiter.is_banned(ip)
        if banned:
            return
        log("HTTP", f"{ip} - {format % args}")

    def _send_json(
        self, status: int, payload: Dict[str, Any], extra_headers: Optional[Dict[str, str]] = None
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in self._cors_headers().items():
            self.send_header(k, v)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, html_body: str) -> None:
        raw = html_body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _send_empty(self, status: int, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        for k, v in self._cors_headers().items():
            self.send_header(k, v)
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _read_raw_body(self) -> Optional[bytes]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "Payload too large"})
            return None
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> Optional[Dict[str, Any]]:
        raw = self._read_raw_body()
        if raw is None:
            return None
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return data

    def _read_form_or_json(self) -> Optional[Dict[str, str]]:
        raw = self._read_raw_body()
        if raw is None:
            return None
        ctype = (self.headers.get("Content-Type") or "").lower()
        text = raw.decode("utf-8", errors="replace")
        if "application/json" in ctype:
            try:
                obj = json.loads(text) if text.strip() else {}
                return {str(k): "" if v is None else str(v) for k, v in obj.items()}
            except Exception as exc:
                self._send_json(400, {"error": "invalid_request", "error_description": str(exc)})
                return None
        parsed = urllib.parse.parse_qs(text, keep_blank_values=True)
        return {k: v[0] if v else "" for k, v in parsed.items()}

    def _check_rate_limit(self) -> bool:
        ip = self._client_ip()
        banned, retry_after = self.server.state.rate_limiter.is_banned(ip)
        if banned:
            self._send_json(
                429,
                {"error": "Too many failed authentication attempts", "retry_after_sec": retry_after},
                extra_headers={"Retry-After": str(retry_after)},
            )
            return False
        return True

    def _record_auth_failure(self, message: str, include_oauth_challenge: bool = False) -> None:
        ip = self._client_ip()
        newly_banned = self.server.state.rate_limiter.record_failure(ip)
        if newly_banned:
            log("WARN", f"Rate-limiting IP {ip} after repeated 401 failures")
        extra: Optional[Dict[str, str]] = None
        if include_oauth_challenge:
            origin = self._public_origin()
            extra = {
                "WWW-Authenticate": f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource"'
            }
        self._send_json(401, {"error": message}, extra_headers=extra)

    def _auth_worker(self) -> bool:
        if not self._check_rate_limit():
            return False
        token = self.headers.get("X-Worker-Token", "").strip()
        if not safe_equal(token, self.server.state.worker_token):
            self._record_auth_failure("Invalid worker token")
            return False
        return True

    def _auth_client(self, include_oauth_challenge: bool = True) -> bool:
        if not self._check_rate_limit():
            return False
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._record_auth_failure(
                "Missing Authorization: Bearer <token>",
                include_oauth_challenge=include_oauth_challenge,
            )
            return False
        token = auth[len("Bearer ") :].strip()
        ok, reason = self.server.state.is_client_token_valid(token)
        if not ok:
            self._record_auth_failure(reason, include_oauth_challenge=include_oauth_challenge)
            return False
        return True

    def _dispatch_to_node_raw(
        self,
        node_id: Optional[str],
        action: str,
        payload: Dict[str, Any],
        timeout: float = 130.0,
    ) -> Tuple[int, Dict[str, Any]]:
        node, err = self.server.state.get_node(node_id)
        if node is None:
            return 503, {"error": err}
        audit_log(
            self.server.state.audit_log_path,
            {
                "client_ip": self._client_ip(),
                "node_id": node.node_id,
                "action": action,
                "cmd": payload.get("cmd"),
                "path": payload.get("path"),
                "job_id": payload.get("job_id"),
            },
        )
        return self.server.state.dispatch(node, action, payload, timeout=timeout)

    def _dispatch_to_node(
        self,
        node_id: Optional[str],
        action: str,
        payload: Dict[str, Any],
        timeout: float = 130.0,
    ) -> None:
        status, res = self._dispatch_to_node_raw(node_id, action, payload, timeout=timeout)
        self._send_json(status, res)

    # ---------------- OAuth 2.1 Handlers ----------------

    def _handle_oauth_register(self) -> None:
        body = self._read_json()
        if body is None:
            return
        try:
            rec = self.server.state.oauth.register_client(body)
        except ValueError as exc:
            self._send_json(400, {"error": "invalid_client_metadata", "error_description": str(exc)})
            return
        self._send_json(201, rec)

    def _handle_oauth_authorize_get(self, query: Dict[str, List[str]]) -> None:
        response_type = (query.get("response_type") or [""])[0]
        client_id = (query.get("client_id") or [""])[0].strip()
        redirect_uri = (query.get("redirect_uri") or [""])[0].strip()
        state = (query.get("state") or [""])[0]
        scope = (query.get("scope") or ["mcp:tools"])[0]
        code_challenge = (query.get("code_challenge") or [""])[0]
        code_challenge_method = (query.get("code_challenge_method") or ["S256"])[0]
        resource = (query.get("resource") or [""])[0]

        if response_type != "code":
            self._send_json(400, {"error": "unsupported_response_type"})
            return
        client = self.server.state.oauth.get_client(client_id)
        if not client:
            self._send_json(400, {"error": "invalid_client", "error_description": f"Unknown client_id: {client_id}"})
            return
        if not self.server.state.oauth.is_redirect_uri_allowed(client, redirect_uri):
            self._send_json(400, {"error": "invalid_redirect_uri"})
            return

        page = render_authorize_html(
            origin=self._public_origin(),
            client_name=str(client.get("client_name") or client_id),
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            resource=resource,
        )
        self._send_html(200, page)

    def _handle_oauth_authorize_post(self) -> None:
        if not self._check_rate_limit():
            return
        form = self._read_form_or_json()
        if form is None:
            return
        client_id = form.get("client_id", "").strip()
        redirect_uri = form.get("redirect_uri", "").strip()
        state = form.get("state", "")
        scope = form.get("scope", "mcp:tools")
        code_challenge = form.get("code_challenge", "")
        code_challenge_method = form.get("code_challenge_method", "S256")
        resource = form.get("resource", "")
        decision = form.get("decision", "deny")
        admin_secret = form.get("admin_secret", "")

        client = self.server.state.oauth.get_client(client_id)
        if not client or not self.server.state.oauth.is_redirect_uri_allowed(client, redirect_uri):
            self._send_json(400, {"error": "invalid_request"})
            return

        sep = "&" if "?" in redirect_uri else "?"
        if decision != "approve":
            params = {"error": "access_denied"}
            if state:
                params["state"] = state
            self._send_redirect(f"{redirect_uri}{sep}{urllib.parse.urlencode(params)}")
            return

        if not self.server.state.oauth.verify_admin_secret(admin_secret):
            self.server.state.rate_limiter.record_failure(self._client_ip())
            page = render_authorize_html(
                origin=self._public_origin(),
                client_name=str(client.get("client_name") or client_id),
                client_id=client_id,
                redirect_uri=redirect_uri,
                state=state,
                scope=scope,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                resource=resource,
                error_msg="CLIENT_TOKEN 不正确，请重新输入 / Invalid CLIENT_TOKEN.",
            )
            self._send_html(401, page)
            return

        code = self.server.state.oauth.issue_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            resource=resource,
        )
        params = {"code": code}
        if state:
            params["state"] = state
        self._send_redirect(f"{redirect_uri}{sep}{urllib.parse.urlencode(params)}")

    def _extract_oauth_client_creds(self, form: Dict[str, str]) -> Tuple[str, str]:
        client_id = form.get("client_id", "").strip()
        client_secret = form.get("client_secret", "").strip()
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
                if ":" in decoded:
                    cid, csec = decoded.split(":", 1)
                    client_id = client_id or urllib.parse.unquote_plus(cid)
                    client_secret = client_secret or urllib.parse.unquote_plus(csec)
            except Exception:
                pass
        return client_id, client_secret

    def _handle_oauth_token(self) -> None:
        form = self._read_form_or_json()
        if form is None:
            return
        grant_type = form.get("grant_type", "").strip()
        client_id, client_secret = self._extract_oauth_client_creds(form)

        if grant_type == "authorization_code":
            tokens, err = self.server.state.oauth.exchange_code(
                code=form.get("code", "").strip(),
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=form.get("redirect_uri", "").strip(),
                code_verifier=form.get("code_verifier", "").strip(),
            )
        elif grant_type == "refresh_token":
            tokens, err = self.server.state.oauth.refresh(
                refresh_token=form.get("refresh_token", "").strip(),
                client_id=client_id,
                client_secret=client_secret,
            )
        else:
            self._send_json(400, {"error": "unsupported_grant_type"})
            return

        if not tokens:
            self._send_json(400, {"error": err or "invalid_grant"})
            return
        self._send_json(200, tokens, extra_headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    # ---------------- MCP Handler ----------------

    def _handle_mcp(self, body: Dict[str, Any]) -> None:
        """Standards-compliant Streamable HTTP MCP (JSON-RPC 2.0) endpoint."""
        if body.get("jsonrpc") != "2.0" or "method" not in body:
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
                },
            )
            return

        req_id = body.get("id")
        method = str(body.get("method", ""))
        params = body.get("params") if isinstance(body.get("params"), dict) else {}

        # Notifications carry no id and expect 202 Accepted
        if req_id is None and method.startswith("notifications/"):
            self._send_empty(202)
            return

        if method == "initialize":
            req_ver = str(params.get("protocolVersion") or "")
            ver = req_ver if req_ver in SUPPORTED_MCP_VERSIONS else DEFAULT_MCP_PROTOCOL_VERSION
            session_id = self.headers.get("Mcp-Session-Id") or uuid.uuid4().hex
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": ver,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {
                            "name": "http_only-sandbox-bridge",
                            "version": __version__,
                        },
                    },
                },
                extra_headers={"Mcp-Session-Id": session_id},
            )
            return

        if method == "ping":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "tools/list":
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}},
            )
            return

        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            node_id = args.get("node_id")

            if tool_name == "list_nodes":
                status, res = 200, {"nodes": self.server.state.list_nodes()}
            elif tool_name == "exec_command":
                timeout = 30.0
                try:
                    timeout = max(1.0, min(float(args.get("timeout", 30)), 120.0))
                except (TypeError, ValueError):
                    pass
                status, res = self._dispatch_to_node_raw(
                    node_id, "exec", args, timeout=timeout + 15.0
                )
            elif tool_name == "start_job":
                status, res = self._dispatch_to_node_raw(
                    node_id, "jobs_start", args, timeout=30.0
                )
            elif tool_name == "poll_job":
                status, res = self._dispatch_to_node_raw(
                    node_id,
                    "jobs_get",
                    {
                        "job_id": args.get("job_id", ""),
                        "offset": int(args.get("offset", 0)),
                        "limit": int(args.get("limit", 65536)),
                    },
                    timeout=30.0,
                )
            elif tool_name == "kill_job":
                status, res = self._dispatch_to_node_raw(
                    node_id,
                    "jobs_kill",
                    {"job_id": args.get("job_id", ""), "force": bool(args.get("force", False))},
                    timeout=30.0,
                )
            elif tool_name == "read_file":
                status, res = self._dispatch_to_node_raw(
                    node_id,
                    "file_read",
                    {
                        "path": args.get("path", ""),
                        "encoding": args.get("encoding", "utf-8"),
                        "offset": int(args.get("offset", 0)),
                        "limit": int(args.get("limit", 262144)),
                    },
                    timeout=30.0,
                )
            elif tool_name == "write_file":
                status, res = self._dispatch_to_node_raw(
                    node_id, "file_write", args, timeout=45.0
                )
            elif tool_name == "edit_file":
                status, res = self._dispatch_to_node_raw(
                    node_id, "file_edit", args, timeout=45.0
                )
            else:
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    },
                )
                return

            is_error = status >= 400
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(res, ensure_ascii=False)}
                        ],
                        "isError": is_error,
                    },
                },
            )
            return

        self._send_json(
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            },
        )

    # ---------------- HTTP Method Dispatch ----------------

    def do_OPTIONS(self) -> None:
        self._send_empty(204)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/mcp":
            if not self._auth_client():
                return
            self._send_empty(200)
            return
        self._send_json(404, {"error": "Not found"})

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

        # Public OAuth 2.1 discovery & authorization UI
        if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            self._send_json(200, build_protected_resource_metadata(self._public_origin()))
            return

        if path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
            self._send_json(200, build_authorization_server_metadata(self._public_origin()))
            return

        if path == "/oauth/authorize":
            self._handle_oauth_authorize_get(query)
            return

        if path == "/health":
            online = self.server.state.online_node_ids()
            self._send_json(
                200,
                {
                    "status": "ok",
                    "online_node_count": len(online),
                },
            )
            return

        if path == "/help":
            self._send_json(
                200,
                {
                    "service": "http_only-sandbox-bridge",
                    "version": __version__,
                    "auth": "Authorization: Bearer <CLIENT_TOKEN> OR OAuth 2.1 (/.well-known/oauth-protected-resource)",
                    "endpoints": {
                        "GET /health": "Public health check (returns online_node_count)",
                        "GET /nodes": "List connected workers with metadata (OS, shell, accelerators)",
                        "POST /exec": "Sync shell command: {cmd, cwd?, timeout?, env?, node_id?}",
                        "POST /jobs": "Start async background job: {cmd, cwd?, env?, node_id?}",
                        "GET /jobs": "List tracked async jobs (?node_id=...)",
                        "GET /jobs/<id>": "Poll job status & incremental log (?offset=0&limit=65536&node_id=...)",
                        "POST /jobs/<id>/kill": "Kill a running job: {force?: bool, node_id?}",
                        "GET /file": "Read file: ?path=...&encoding=utf-8|base64&offset=0&limit=262144&node_id=...",
                        "PUT /file": "Write file atomically: {path, content, encoding?, mkdir?, node_id?}",
                        "POST /file/edit": "In-place text replacement: {path, old_text, new_text, replace_all?, node_id?}",
                        "POST /mcp": "Streamable HTTP MCP endpoint (OAuth 2.1 + Bearer, JSON-RPC 2.0)",
                        "GET /bootstrap/worker.py": "Download standalone cross-platform worker script (Linux/WSL/macOS/Windows)",
                    },
                    "examples": {
                        "exec": 'curl -sS -X POST "$BASE/exec" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d \'{"cmd":"pwd && ls -la"}\'',
                        "async_job": 'curl -sS -X POST "$BASE/jobs" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d \'{"cmd":"python3 train.py"}\'',
                    },
                },
            )
            return

        if path == "/bootstrap/worker.py":
            worker_path = Path(__file__).resolve().with_name("worker.py")
            if not worker_path.is_file():
                self._send_json(500, {"error": "worker.py not found on relay"})
                return
            raw = worker_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/x-python; charset=utf-8")
            self.send_header("Content-Disposition", 'inline; filename="sandbox_worker.py"')
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/_internal/worker/poll":
            if not self._auth_worker():
                return
            node_id = query.get("node_id", [""])[0].strip()
            if not node_id:
                self._send_json(400, {"error": "node_id is required"})
                return
            wait = 25.0
            try:
                wait = max(1.0, min(float(query.get("wait", ["25"])[0]), 55.0))
            except ValueError:
                pass
            node = self.server.state.register_node(node_id, {})
            try:
                task = node.task_queue.get(timeout=wait)
                node.touch()
                self._send_json(200, task)
            except queue.Empty:
                node.touch()
                self._send_empty(204)
            return

        if not self._auth_client():
            return

        if path == "/mcp":
            # Streamable HTTP MCP: server does not offer unsolicited SSE stream
            self._send_json(405, {"error": "Method Not Allowed: use POST /mcp"})
            return

        node_id = query.get("node_id", [None])[0]

        if path == "/nodes":
            self._send_json(200, {"nodes": self.server.state.list_nodes()})
            return

        if path == "/jobs":
            self._dispatch_to_node(node_id, "jobs_list", {}, timeout=30.0)
            return

        if path.startswith("/jobs/"):
            job_id = path[len("/jobs/") :]
            try:
                offset = int(query.get("offset", ["0"])[0])
                limit = int(query.get("limit", ["65536"])[0])
            except ValueError:
                self._send_json(400, {"error": "offset and limit must be integers"})
                return
            self._dispatch_to_node(
                node_id,
                "jobs_get",
                {"job_id": job_id, "offset": offset, "limit": limit},
                timeout=30.0,
            )
            return

        if path == "/file":
            file_path = query.get("path", [None])[0]
            if not file_path:
                self._send_json(400, {"error": "Query parameter 'path' is required"})
                return
            encoding = query.get("encoding", ["utf-8"])[0]
            try:
                offset = int(query.get("offset", ["0"])[0])
                limit = int(query.get("limit", ["262144"])[0])
            except ValueError:
                self._send_json(400, {"error": "offset and limit must be integers"})
                return
            self._dispatch_to_node(
                node_id,
                "file_read",
                {
                    "path": file_path,
                    "encoding": encoding,
                    "offset": offset,
                    "limit": limit,
                },
                timeout=30.0,
            )
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        # Public OAuth 2.1 endpoints (do not require Bearer token)
        if path == "/oauth/register":
            self._handle_oauth_register()
            return
        if path == "/oauth/authorize":
            self._handle_oauth_authorize_post()
            return
        if path == "/oauth/token":
            self._handle_oauth_token()
            return

        body = self._read_json()
        if body is None:
            return

        if path == "/_internal/worker/register":
            if not self._auth_worker():
                return
            node_id = str(body.get("node_id", "")).strip()
            if not node_id:
                self._send_json(400, {"error": "'node_id' is required"})
                return
            meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
            node = self.server.state.register_node(node_id, meta)
            self._send_json(200, {"status": "registered", "node": node.summary()})
            return

        if path == "/_internal/worker/result":
            if not self._auth_worker():
                return
            req_id = str(body.get("request_id", "")).strip()
            status_code = int(body.get("status_code", 200))
            payload = body.get("payload")
            if not isinstance(payload, dict):
                payload = {"result": payload}
            matched = self.server.state.complete_request(req_id, status_code, payload)
            self._send_json(200, {"accepted": matched})
            return

        if not self._auth_client():
            return

        if path == "/mcp":
            self._handle_mcp(body)
            return

        node_id = body.get("node_id")

        if path == "/exec":
            timeout = 30.0
            try:
                timeout = max(1.0, min(float(body.get("timeout", 30)), 120.0))
            except (TypeError, ValueError):
                pass
            self._dispatch_to_node(node_id, "exec", body, timeout=timeout + 15.0)
            return

        if path == "/jobs":
            self._dispatch_to_node(node_id, "jobs_start", body, timeout=30.0)
            return

        if path.startswith("/jobs/") and path.endswith("/kill"):
            job_id = path[len("/jobs/") : -len("/kill")]
            self._dispatch_to_node(
                node_id,
                "jobs_kill",
                {"job_id": job_id, "force": bool(body.get("force", False))},
                timeout=30.0,
            )
            return

        if path == "/file/edit":
            self._dispatch_to_node(node_id, "file_edit", body, timeout=45.0)
            return

        self._send_json(404, {"error": "Not found"})

    def do_PUT(self) -> None:
        if not self._auth_client():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path != "/file":
            self._send_json(404, {"error": "Not found"})
            return
        body = self._read_json()
        if body is None:
            return
        node_id = body.get("node_id")
        self._dispatch_to_node(node_id, "file_write", body, timeout=45.0)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="VPS-side zero-dependency HTTP Relay & OAuth 2.1 MCP Server for http_only-sandbox-bridge"
    )
    parser.add_argument("--host", default=os.environ.get("RELAY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("RELAY_PORT", "8765")))
    parser.add_argument("--public-url", default=os.environ.get("PUBLIC_URL", ""))
    parser.add_argument("--client-token", default=os.environ.get("CLIENT_TOKEN", ""))
    parser.add_argument("--worker-token", default=os.environ.get("WORKER_TOKEN", ""))
    parser.add_argument(
        "--client-token-ttl",
        type=int,
        default=int(os.environ.get("CLIENT_TOKEN_TTL", "0")),
        help="Optional TTL in seconds for CLIENT_TOKEN (0 = never expires)",
    )
    parser.add_argument(
        "--audit-log",
        default=os.environ.get("RELAY_AUDIT_LOG", ""),
        help="Optional JSONL path to record all client requests",
    )
    parser.add_argument(
        "--oauth-state-file",
        default=os.environ.get("OAUTH_STATE_FILE", ""),
        help="Optional JSON path to persist OAuth 2.1 clients and tokens across restarts",
    )
    parser.add_argument(
        "--oauth-client-id",
        default=os.environ.get("OAUTH_CLIENT_ID", DEFAULT_STATIC_CLIENT_ID),
        help="Optional pre-configured static OAuth Client ID (default: sandbox-bridge)",
    )
    parser.add_argument(
        "--oauth-client-secret",
        default=os.environ.get("OAUTH_CLIENT_SECRET", ""),
        help="Optional pre-configured static OAuth Client Secret (default: CLIENT_TOKEN)",
    )
    parser.add_argument(
        "--trust-proxy",
        action="store_true",
        help="Use CF-Connecting-IP / X-Forwarded-For for logging and rate limiting (enable behind Caddy/Cloudflare)",
    )
    parser.add_argument(
        "--rate-limit-failures",
        type=int,
        default=int(os.environ.get("RELAY_RATE_LIMIT_FAILURES", "15")),
        help="Max 401 failures per IP per minute before temporary 429 ban (0 = disable)",
    )
    parser.add_argument("--tls-cert", default=os.environ.get("RELAY_TLS_CERT", ""))
    parser.add_argument("--tls-key", default=os.environ.get("RELAY_TLS_KEY", ""))
    args = parser.parse_args()

    client_token = args.client_token.strip() or secrets.token_hex(24)
    worker_token = args.worker_token.strip() or secrets.token_hex(24)

    state = RelayState(
        client_token=client_token,
        worker_token=worker_token,
        client_token_ttl=args.client_token_ttl,
        audit_log_path=args.audit_log.strip() or None,
        trust_proxy=args.trust_proxy,
        rate_limit_max_failures=args.rate_limit_failures,
        public_url=args.public_url,
        oauth_state_file=args.oauth_state_file.strip() or None,
        oauth_client_id=args.oauth_client_id,
        oauth_client_secret=args.oauth_client_secret.strip() or None,
    )
    server = RelayHTTPServer((args.host, args.port), state)

    scheme = "http"
    if args.tls_cert and args.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=args.tls_cert, keyfile=args.tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"

    log("INFO", f"Relay v{__version__} listening on {scheme}://{args.host}:{args.port}")
    if args.public_url:
        log("INFO", f"Public URL / OAuth Issuer: {args.public_url}")
    log("INFO", f"CLIENT_TOKEN={client_token}")
    log("INFO", f"WORKER_TOKEN={worker_token}")
    if args.client_token_ttl > 0:
        log("INFO", f"CLIENT_TOKEN expires in {args.client_token_ttl}s")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("INFO", "Relay shutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
