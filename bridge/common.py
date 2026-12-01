"""Shared utilities for http_only-sandbox-bridge (zero external dependencies)."""

import hmac
import json
import sys
import time
from typing import Any, Dict, Optional

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
MAX_BODY_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_EXEC_OUTPUT_BYTES = 512 * 1024  # 512 KB per stream


def now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def log(level: str, message: str) -> None:
    print(f"[{now_iso()}] [{level}] {message}", flush=True)


def audit_log(path: Optional[str], event: Dict[str, Any]) -> None:
    if not path:
        return
    record = {"ts": time.time(), "time": now_iso(), **event}
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[{now_iso()}] [WARN] Failed to write audit log: {exc}", file=sys.stderr, flush=True)


def safe_equal(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
