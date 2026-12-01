#!/usr/bin/env python3
"""
End-to-end verification script for a live http_only-sandbox-bridge deployment.

Usage:
    python3 scripts/verify_bridge.py --url http://64.90.22.16:8765 --client-token <CLIENT_TOKEN>
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def request_json(url, method="GET", token=None, body=None, timeout=20):
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description="Verify live bridge connectivity")
    parser.add_argument("--url", required=True, help="Relay base URL")
    parser.add_argument("--client-token", required=True, help="CLIENT_TOKEN")
    parser.add_argument("--node-id", default="", help="Optional node_id")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    tok = args.client_token

    st, health = request_json(f"{base}/health")
    assert st == 200 and health.get("status") == "ok", f"Bad /health: {health}"
    print(f"[OK] /health -> online_node_count={health.get('online_node_count')}")
    if health.get("online_node_count", 0) == 0:
        print("[ERROR] Relay is up, but 0 container workers are online.", file=sys.stderr)
        sys.exit(1)

    st, nodes = request_json(f"{base}/nodes", token=tok)
    assert st == 200, f"Bad /nodes: {nodes}"
    print(f"[OK] /nodes -> {len(nodes['nodes'])} node(s)")

    payload = {"cmd": "echo bridge_ok && pwd"}
    if args.node_id:
        payload["node_id"] = args.node_id
    st, res = request_json(f"{base}/exec", method="POST", token=tok, body=payload)
    assert st == 200 and res.get("exit_code") == 0, f"Bad /exec: {res}"
    print(f"[OK] /exec -> {res['stdout'].strip().splitlines()[0]}")

    job_body = {"cmd": "echo job_step1; sleep 0.3; echo job_step2"}
    if args.node_id:
        job_body["node_id"] = args.node_id
    st, job = request_json(f"{base}/jobs", method="POST", token=tok, body=job_body)
    assert st == 202 and "job_id" in job, f"Bad /jobs: {job}"
    jid = job["job_id"]
    time.sleep(0.8)
    q = f"?offset=0&node_id={args.node_id}" if args.node_id else "?offset=0"
    st, poll = request_json(f"{base}/jobs/{jid}{q}", token=tok)
    assert st == 200 and poll.get("status") == "finished" and "job_step2" in poll.get("output", "")
    print(f"[OK] /jobs/{jid} -> async job + incremental log verified")

    print("\n[OK] ALL BRIDGE CHECKS PASSED — Ready for HTTP-only Cloud AI Sandboxes!")


if __name__ == "__main__":
    main()
