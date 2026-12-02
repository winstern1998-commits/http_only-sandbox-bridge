#!/usr/bin/env python3
"""
VPS-side zero-dependency HTTP Relay Server (v0.2.0).

Architecture:
    Cloud Sandbox (HTTP/HTTPS outbound only) or MCP Client
        --[Bearer CLIENT_TOKEN]--> VPS Relay (REST API + Streamable HTTP /mcp)
        <--[HTTP Long-Polling + WORKER_TOKEN]-- Target Container Worker

All communication uses Python 3 standard library only (no pip, no socat, no SSH).
"""

import argparse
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
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Deque, Dict, List, Optional, Tuple

from bridge import __version__
from bridge.common import MAX_BODY_BYTES, audit_log, log, safe_equal

NODE_OFFLINE_SEC = 75.0
MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "list_nodes",
        "description": "List all connected container workers and their status/metadata.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "exec_command",
        "description": "Execute a synchronous shell command inside the target container (max timeout 120s).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd": {"type": "string", "description": "Shell command to run"},
                "cwd": {"type": "string", "description": "Optional working directory"},
                "timeout": {"type": "number", "description": "Timeout in seconds (1-120, default 30)"},
                "node_id": {"type": "string", "description": "Optional target node_id when multiple nodes are online"},
            },
            "required": ["cmd"],
        },
    },
    {
        "name": "start_job",
        "description": "Start a long-running background shell job in the container and return its job_id.",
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
        "description": "Terminate a running background job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID to terminate"},
                "force": {"type": "boolean", "description": "Send SIGKILL instead of SIGTERM"},
                "node_id": {"type": "string", "description": "Optional target node_id"},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a file inside the container working directory (utf-8 or base64).",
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
        "description": "Atomically write content to a file inside the container working directory.",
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
    ) -> None:
        self.client_token = client_token
        self.worker_token = worker_token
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
        self._lock = threading.Lock()
        self._nodes: Dict[str, NodeSession] = {}
        self._pending: Dict[str, PendingRequest] = {}

    def is_client_token_valid(self, token: str) -> Tuple[bool, str]:
        if not safe_equal(token, self.client_token):
            return False, "Invalid client token"
        if self.client_token_expires_at and time.time() > self.client_token_expires_at:
            return False, "Client token expired"
        return True, ""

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
                return None, "No container worker is currently online"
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
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json(self) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "Payload too large"})
            return None
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "JSON body must be an object"})
            return None
        return data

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

    def _record_auth_failure(self, message: str) -> None:
        ip = self._client_ip()
        newly_banned = self.server.state.rate_limiter.record_failure(ip)
        if newly_banned:
            log("WARN", f"Rate-limiting IP {ip} after repeated 401 failures")
        self._send_json(401, {"error": message})

    def _auth_worker(self) -> bool:
        if not self._check_rate_limit():
            return False
        token = self.headers.get("X-Worker-Token", "").strip()
        if not safe_equal(token, self.server.state.worker_token):
            self._record_auth_failure("Invalid worker token")
            return False
        return True

    def _auth_client(self) -> bool:
        if not self._check_rate_limit():
            return False
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._record_auth_failure("Missing Authorization: Bearer <token>")
            return False
        token = auth[len("Bearer ") :].strip()
        ok, reason = self.server.state.is_client_token_valid(token)
        if not ok:
            self._record_auth_failure(reason)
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

    def _handle_mcp(self, body: Dict[str, Any]) -> None:
        """Minimal standards-compliant Streamable HTTP MCP (JSON-RPC 2.0) endpoint."""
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
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": "http_only-sandbox-bridge",
                            "version": __version__,
                        },
                    },
                },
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

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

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
                    "auth": "Authorization: Bearer <CLIENT_TOKEN>",
                    "endpoints": {
                        "GET /health": "Public health check (returns online_node_count)",
                        "GET /nodes": "List connected container workers with metadata",
                        "POST /exec": "Sync shell command: {cmd, cwd?, timeout?, env?, node_id?}",
                        "POST /jobs": "Start async background job: {cmd, cwd?, env?, node_id?}",
                        "GET /jobs": "List tracked async jobs (?node_id=...)",
                        "GET /jobs/<id>": "Poll job status & incremental log (?offset=0&limit=65536&node_id=...)",
                        "POST /jobs/<id>/kill": "Kill a running job: {force?: bool, node_id?}",
                        "GET /file": "Read file: ?path=...&encoding=utf-8|base64&offset=0&limit=262144&node_id=...",
                        "PUT /file": "Write file atomically: {path, content, encoding?, mkdir?, node_id?}",
                        "POST /mcp": "Streamable HTTP MCP endpoint (JSON-RPC 2.0: initialize, tools/list, tools/call)",
                        "GET /bootstrap/worker.py": "Download standalone zero-dependency container worker script",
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
        description="VPS-side zero-dependency HTTP Relay for http_only-sandbox-bridge"
    )
    parser.add_argument("--host", default=os.environ.get("RELAY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("RELAY_PORT", "8765")))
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
    )
    server = RelayHTTPServer((args.host, args.port), state)

    scheme = "http"
    if args.tls_cert and args.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=args.tls_cert, keyfile=args.tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"

    log("INFO", f"Relay v{__version__} listening on {scheme}://{args.host}:{args.port}")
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
