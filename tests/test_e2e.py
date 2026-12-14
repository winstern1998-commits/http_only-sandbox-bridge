"""Automated end-to-end tests for Relay + Worker v0.2.0 (zero external dependencies)."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from bridge.relay import RelayHTTPServer, RelayState
from bridge.worker import JobManager, TaskExecutor, WorkerClient


class BridgeE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmpdir.name) / "work"
        self.logdir = Path(self.tmpdir.name) / "logs"
        self.audit_file = Path(self.tmpdir.name) / "audit.jsonl"

        self.client_token = "test_client_tok_abc"
        self.worker_token = "test_worker_tok_xyz"

        self.state = RelayState(
            client_token=self.client_token,
            worker_token=self.worker_token,
            client_token_ttl=3600,
            audit_log_path=str(self.audit_file),
            rate_limit_max_failures=4,
            rate_limit_window_sec=60.0,
            rate_limit_ban_sec=30.0,
        )
        self.server = RelayHTTPServer(("127.0.0.1", 0), self.state)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"

        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

        executor = TaskExecutor(
            workdir=self.workdir,
            strict_workdir=True,
            log_dir=self.logdir,
            scrub_env=True,
            max_log_bytes=2048,
        )
        self.worker = WorkerClient(
            relay_url=self.base_url,
            worker_token=self.worker_token,
            node_id="test-pod-01",
            executor=executor,
            poll_wait=2,
        )
        self.worker_thread = threading.Thread(target=self.worker.run_forever, daemon=True)
        self.worker_thread.start()

        for _ in range(40):
            _, health = self._req("GET", "/health", auth=False)
            if health.get("online_node_count", 0) == 1:
                break
            time.sleep(0.1)

    def tearDown(self) -> None:
        self.worker.stop()
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, body=None, auth: bool = True, token: str = None):
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {token or self.client_token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, (json.loads(raw.decode("utf-8")) if raw else None)

    def test_health_help_and_auth(self) -> None:
        st, health = self._req("GET", "/health", auth=False)
        self.assertEqual(st, 200)
        self.assertEqual(health["online_node_count"], 1)
        self.assertNotIn("online_nodes", health)

        st, help_doc = self._req("GET", "/help", auth=False)
        self.assertEqual(st, 200)
        self.assertIn("POST /exec", help_doc["endpoints"])
        self.assertIn("POST /mcp", help_doc["endpoints"])

        st, _ = self._req("GET", "/nodes", auth=False)
        self.assertEqual(st, 401)
        st, _ = self._req("GET", "/nodes", token="wrong_token")
        self.assertEqual(st, 401)

    def test_exec_and_scrub_env(self) -> None:
        os.environ["DUMMY_TEST_SECRET"] = "top_secret_val"
        try:
            st, res = self._req("POST", "/exec", {"cmd": "echo hello_bridge:$DUMMY_TEST_SECRET"})
            self.assertEqual(st, 200)
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(res["stdout"].strip(), "hello_bridge:")
        finally:
            os.environ.pop("DUMMY_TEST_SECRET", None)

    def test_file_rw_and_strict_workdir(self) -> None:
        st, res = self._req(
            "PUT",
            "/file",
            {"path": "nested/demo.txt", "content": "alpha\nbeta\n"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(res["bytes_written"], 11)

        st, res = self._req("GET", "/file?path=nested/demo.txt")
        self.assertEqual(st, 200)
        self.assertEqual(res["content"], "alpha\nbeta\n")

        st, _ = self._req("GET", "/file?path=../../etc/passwd")
        self.assertEqual(st, 403)
        st, _ = self._req("POST", "/exec", {"cmd": "ls", "cwd": "/tmp"})
        self.assertEqual(st, 403)

    def test_async_job_persistence_and_log_cap(self) -> None:
        st, job = self._req(
            "POST",
            "/jobs",
            {"cmd": "python3 -c 'print(\"A\" * 5000)'"},
        )
        self.assertEqual(st, 202)
        jid = job["job_id"]

        for _ in range(30):
            st, poll = self._req("GET", f"/jobs/{jid}?offset=0")
            if poll.get("status") == "finished":
                break
            time.sleep(0.1)

        self.assertEqual(st, 200)
        self.assertEqual(poll["status"], "finished")
        self.assertEqual(poll["exit_code"], 0)
        self.assertTrue(poll["log_truncated"])
        self.assertIn("[TRUNCATED:", poll["output"])

        # Re-instantiate JobManager on the same log_dir to verify persistence
        reloaded = JobManager(self.logdir)
        persisted = reloaded.get_job(jid)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted["status"], "finished")
        self.assertEqual(persisted["exit_code"], 0)

        self.assertTrue(self.audit_file.exists())
        self.assertGreater(len(self.audit_file.read_text().splitlines()), 0)

    def test_mcp_protocol(self) -> None:
        # 1. initialize
        st, resp = self._req(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        self.assertEqual(st, 200)
        self.assertIn("protocolVersion", resp["result"])
        self.assertIn("tools", resp["result"]["capabilities"])

        # 2. notification
        st, _ = self._req(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        self.assertEqual(st, 202)

        # 3. tools/list
        st, resp = self._req(
            "POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        self.assertEqual(st, 200)
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertTrue({"list_nodes", "exec_command", "start_job", "poll_job", "read_file", "write_file"}.issubset(names))

        # 4. tools/call -> exec_command
        st, resp = self._req(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "exec_command", "arguments": {"cmd": "echo mcp_ok"}},
            },
        )
        self.assertEqual(st, 200)
        self.assertFalse(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["stdout"].strip(), "mcp_ok")

    def test_rate_limiting(self) -> None:
        # Trigger 4 failed auth attempts -> 5th should return 429
        for _ in range(4):
            st, _ = self._req("GET", "/nodes", token="bad_token")
            self.assertEqual(st, 401)
        st, resp = self._req("GET", "/nodes", token="bad_token")
        self.assertEqual(st, 429)
        self.assertIn("retry_after_sec", resp)


    def test_unrestricted_default_path(self) -> None:
        unrestricted = TaskExecutor(
            workdir=self.workdir,
            strict_workdir=False,
            log_dir=self.logdir,
        )
        st, res = unrestricted.execute("exec", {"cmd": "pwd", "cwd": "/tmp"})
        self.assertEqual(st, 200)
        self.assertEqual(res["exit_code"], 0)

    def test_bootstrap_worker_download(self) -> None:
        req = urllib.request.Request(f"{self.base_url}/bootstrap/worker.py")
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
        self.assertIn("Standalone, zero-dependency Worker", body)
        self.assertNotIn("from bridge.", body)

    def test_windows_powershell_invocation_builder(self) -> None:
        import base64
        from bridge.worker import build_shell_invocation, default_node_id, POWERSHELL_UTF8_PREFIX

        cmd = 'Write-Output "你好 $env:USERNAME"'
        args, kwargs = build_shell_invocation(cmd, is_windows=True, shell_exe="powershell.exe")
        self.assertFalse(kwargs["shell"])
        self.assertEqual(args[0], "powershell.exe")
        self.assertIn("-EncodedCommand", args)
        decoded = base64.b64decode(args[-1]).decode("utf-16-le")
        self.assertTrue(decoded.startswith(POWERSHELL_UTF8_PREFIX))
        self.assertTrue(decoded.endswith(cmd))
        self.assertTrue(default_node_id(is_windows=True).endswith("-win"))
        self.assertFalse(default_node_id(is_windows=False).endswith("-win"))

if __name__ == "__main__":
    unittest.main()
