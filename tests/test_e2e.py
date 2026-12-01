"""Automated end-to-end tests for Relay + Worker (zero external dependencies)."""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from bridge.relay import RelayHTTPServer, RelayState
from bridge.worker import TaskExecutor, WorkerClient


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

        # Wait for worker registration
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
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health_help_and_auth(self) -> None:
        st, health = self._req("GET", "/health", auth=False)
        self.assertEqual(st, 200)
        self.assertEqual(health["online_node_count"], 1)
        self.assertNotIn("online_nodes", health)

        st, help_doc = self._req("GET", "/help", auth=False)
        self.assertEqual(st, 200)
        self.assertIn("POST /exec", help_doc["endpoints"])

        st, _ = self._req("GET", "/nodes", auth=False)
        self.assertEqual(st, 401)
        st, _ = self._req("GET", "/nodes", token="wrong_token")
        self.assertEqual(st, 401)

    def test_exec_sync(self) -> None:
        st, res = self._req("POST", "/exec", {"cmd": "echo hello_bridge"})
        self.assertEqual(st, 200)
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["stdout"].strip(), "hello_bridge")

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

        # Strict workdir must block path traversal
        st, _ = self._req("GET", "/file?path=../../etc/passwd")
        self.assertEqual(st, 403)
        st, _ = self._req("POST", "/exec", {"cmd": "ls", "cwd": "/tmp"})
        self.assertEqual(st, 403)

    def test_async_job_and_incremental_logs(self) -> None:
        st, job = self._req(
            "POST", "/jobs", {"cmd": "echo part1; sleep 0.2; echo part2"}
        )
        self.assertEqual(st, 202)
        jid = job["job_id"]

        time.sleep(0.6)
        st, poll = self._req("GET", f"/jobs/{jid}?offset=0")
        self.assertEqual(st, 200)
        self.assertEqual(poll["status"], "finished")
        self.assertEqual(poll["exit_code"], 0)
        self.assertIn("part1", poll["output"])
        self.assertIn("part2", poll["output"])
        self.assertTrue(poll["eof"])

        # Audit log should have recorded requests
        self.assertTrue(self.audit_file.exists())
        self.assertGreater(len(self.audit_file.read_text().splitlines()), 0)


if __name__ == "__main__":
    unittest.main()
