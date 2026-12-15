#!/usr/bin/env python3
"""
Standalone, zero-dependency Worker for http_only-sandbox-bridge (v0.4.0).

Cross-platform: works on Linux, WSL, macOS, and native Windows (PowerShell).
100% self-contained (Python 3.8+ standard library only, zero local imports).

Download directly from your VPS Relay:
  Linux/WSL/macOS:
    curl -fsSL <RELAY_URL>/bootstrap/worker.py -o /tmp/sandbox_worker.py
  Windows (PowerShell):
    curl.exe -fsSL <RELAY_URL>/bootstrap/worker.py -o "$env:TEMP\\sandbox_worker.py"

Usage:
    # Start in background (setsid on POSIX, detached process on Windows)
    python3 /tmp/sandbox_worker.py \\
      --relay https://bridge.example.com \\
      --worker-token <WORKER_TOKEN> \\
      --scrub-env --daemon

    # Check status & print node info
    python3 /tmp/sandbox_worker.py --status

    # Stop background worker
    python3 /tmp/sandbox_worker.py --stop
"""

import argparse
import base64
import hashlib
import json
import os
import platform
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

__version__ = "0.5.0"

IS_WINDOWS = os.name == "nt"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MAX_EXEC_OUTPUT_BYTES = 512 * 1024  # 512 KB per stream
DEFAULT_MAX_LOG_BYTES = 50 * 1024 * 1024  # 50 MB per async job

if IS_WINDOWS:
    _TEMP_DIR = tempfile.gettempdir()
    DEFAULT_PID_FILE = os.path.join(_TEMP_DIR, "sandbox_worker.pid")
    DEFAULT_LOG_FILE = os.path.join(_TEMP_DIR, "sandbox_worker.log")
    DEFAULT_JOBS_DIR = os.path.join(_TEMP_DIR, "sandbox_bridge_jobs")
    DEFAULT_SHELL = (
        os.environ.get("BRIDGE_SHELL")
        or shutil.which("powershell.exe")
        or shutil.which("pwsh")
        or "powershell.exe"
    )
else:
    DEFAULT_PID_FILE = "/tmp/sandbox_worker.pid"
    DEFAULT_LOG_FILE = "/tmp/sandbox_worker.log"
    DEFAULT_JOBS_DIR = "/tmp/sandbox_bridge_jobs"
    DEFAULT_SHELL = (
        os.environ.get("BRIDGE_SHELL")
        or ("/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh")
    )

SENSITIVE_ENV_PREFIXES = (
    "AWS_",
    "GITHUB_",
    "GH_",
    "HF_",
    "HUGGINGFACE_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "GOOGLE_API",
    "AZURE_",
    "KUBERNETES_",
    "WORKER_TOKEN",
    "CLIENT_TOKEN",
)
SENSITIVE_ENV_SUFFIXES = (
    "_TOKEN",
    "_SECRET",
    "_KEY",
    "_PASSWORD",
    "_PASSWD",
    "_CREDENTIAL",
    "_CREDENTIALS",
)

POWERSHELL_UTF8_PREFIX = (
    "$ProgressPreference = 'SilentlyContinue'; "
    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$OutputEncoding = [System.Text.Encoding]::UTF8;\n"
)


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
        print(
            f"[{now_iso()}] [WARN] Failed to write audit log: {exc}",
            file=sys.stderr,
            flush=True,
        )


def build_subprocess_env(
    scrub_env: bool, extra_env: Optional[Dict[str, str]] = None
) -> Dict[str, str]:
    env = os.environ.copy()
    if scrub_env:
        for k in list(env.keys()):
            upper = k.upper()
            if upper.startswith(SENSITIVE_ENV_PREFIXES) or upper.endswith(
                SENSITIVE_ENV_SUFFIXES
            ):
                env.pop(k, None)
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return env


def build_shell_invocation(
    cmd: str, is_windows: bool = IS_WINDOWS, shell_exe: str = DEFAULT_SHELL
) -> Tuple[Any, Dict[str, Any]]:
    """
    Build platform-appropriate subprocess args and kwargs for executing `cmd`.
    - On Windows: uses PowerShell `-EncodedCommand` (UTF-16LE base64) with UTF-8
      console encoding prefix to avoid quoting/escaping bugs and GBK mojibake.
    - On POSIX: uses `shell=True, executable=<bash/sh>`.
    """
    if is_windows:
        wrapped = POWERSHELL_UTF8_PREFIX + cmd
        encoded = base64.b64encode(wrapped.encode("utf-16-le")).decode("ascii")
        args: List[str] = [
            shell_exe,
            "-NoProfile",
            "-NonInteractive",
            "-InputFormat",
            "None",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ]
        kwargs: Dict[str, Any] = {
            "shell": False,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        }
        return args, kwargs
    return cmd, {"shell": True, "executable": shell_exe}


def default_node_id(is_windows: bool = IS_WINDOWS) -> str:
    host = socket.gethostname()
    return f"{host}-win" if is_windows else host


def detect_environment() -> Dict[str, Any]:
    """Best-effort detection of runtime environment (Windows/macOS/K8s/WSL/Docker) and GPU/NPU."""
    if IS_WINDOWS:
        env_type = "windows"
        shell_name = "powershell"
    elif sys.platform == "darwin":
        env_type = "macos"
        shell_name = os.path.basename(DEFAULT_SHELL)
    else:
        env_type = "linux"
        shell_name = os.path.basename(DEFAULT_SHELL)
        if os.environ.get("KUBERNETES_SERVICE_HOST"):
            env_type = "kubernetes"
        elif Path("/proc/version").exists():
            try:
                pv = (
                    Path("/proc/version")
                    .read_text(encoding="utf-8", errors="ignore")
                    .lower()
                )
                if "microsoft" in pv or "wsl" in pv:
                    env_type = "wsl"
                elif Path("/.dockerenv").exists():
                    env_type = "docker"
            except OSError:
                pass

    accelerators: Dict[str, Any] = {}
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            extra_kw: Dict[str, Any] = {}
            if IS_WINDOWS:
                extra_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.check_output(
                [nvidia_smi, "--query-gpu=name", "--format=csv,noheader"],
                stderr=subprocess.DEVNULL,
                timeout=3,
                **extra_kw,
            ).decode("utf-8", errors="ignore")
            gpus = [line.strip() for line in out.splitlines() if line.strip()]
            if gpus:
                accelerators["gpu_count"] = len(gpus)
                accelerators["gpu_model"] = gpus[0]
        except Exception:
            pass
    npu_smi = shutil.which("npu-smi")
    if npu_smi:
        try:
            out = subprocess.check_output(
                [npu_smi, "info", "-l"],
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).decode("utf-8", errors="ignore")
            for line in out.splitlines():
                if "Total Count" in line and ":" in line:
                    accelerators["npu_count"] = int(line.split(":", 1)[1].strip())
                    break
        except Exception:
            pass

    info: Dict[str, Any] = {"env_type": env_type, "shell": shell_name}
    if accelerators:
        info["accelerators"] = accelerators
    return info


def normalize_fingerprint(fp: str) -> str:
    return fp.strip().lower().replace(":", "").replace(" ", "")


def verify_tls_pin(relay_url: str, expected_pin: str, timeout: float = 8.0) -> None:
    """Verify the server's leaf certificate SHA-256 fingerprint (Certificate Pinning)."""
    parsed = urllib.parse.urlparse(relay_url)
    if parsed.scheme != "https":
        raise RuntimeError("--tls-pin can only be used with an https:// relay URL")
    host = parsed.hostname
    port = parsed.port or 443
    if not host:
        raise RuntimeError(f"Invalid relay URL: {relay_url}")

    ctx = ssl._create_unverified_context()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as ssock:
            der = ssock.getpeercert(binary_form=True)
            if not der:
                raise RuntimeError("Server did not present a TLS certificate")
            actual = hashlib.sha256(der).hexdigest().lower()
            expected = normalize_fingerprint(expected_pin)
            if actual != expected:
                raise RuntimeError(
                    f"TLS certificate fingerprint mismatch! expected={expected} actual={actual}"
                )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WINDOWS:
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate_process_tree(pid: int, force: bool = False) -> None:
    if IS_WINDOWS:
        args = ["taskkill", "/T", "/PID", str(pid)]
        if force:
            args.insert(1, "/F")
        try:
            subprocess.run(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except Exception:
            pass
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        return

    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


class JobManager:
    def __init__(
        self, log_dir: Path, max_log_bytes: int = DEFAULT_MAX_LOG_BYTES
    ) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.max_log_bytes = max(1024, max_log_bytes)
        self._lock = threading.Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._load_persisted()

    def _meta_path(self, job_id: str) -> Path:
        return self.log_dir / f"{job_id}.json"

    def _persist(self, record: Dict[str, Any]) -> None:
        meta = self._serialize(record)
        meta["log_path"] = record["log_path"]
        target = self._meta_path(record["job_id"])
        try:
            tmp = target.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            pass

    def _load_persisted(self) -> None:
        for meta_file in self.log_dir.glob("*.json"):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                jid = data.get("job_id")
                if not jid:
                    continue
                if data.get("status") == "running":
                    data["status"] = "interrupted"
                data["proc"] = None
                data.setdefault("log_path", str(self.log_dir / f"{jid}.log"))
                self._jobs[jid] = data
            except Exception:
                continue

    def start_job(
        self,
        cmd: str,
        cwd: str,
        env: Dict[str, str],
    ) -> Dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        log_path = self.log_dir / f"{job_id}.log"

        proc_args, proc_kwargs = build_shell_invocation(cmd)
        if IS_WINDOWS:
            proc_kwargs["creationflags"] = proc_kwargs.get("creationflags", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            proc_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            proc_args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **proc_kwargs,
        )

        record = {
            "job_id": job_id,
            "cmd": cmd,
            "cwd": cwd,
            "pid": proc.pid,
            "proc": proc,
            "log_path": str(log_path),
            "log_truncated": False,
            "status": "running",
            "exit_code": None,
            "started_at": time.time(),
            "finished_at": None,
        }
        with self._lock:
            self._jobs[job_id] = record
            self._persist(record)

        threading.Thread(
            target=self._pump_and_watch, args=(job_id,), daemon=True
        ).start()
        return self._serialize(record)

    def _pump_and_watch(self, job_id: str) -> None:
        with self._lock:
            record = self._jobs.get(job_id)
        if not record:
            return
        proc = record["proc"]
        log_path = Path(record["log_path"])
        written = 0
        truncated = False
        try:
            with open(log_path, "wb") as log_fh:
                assert proc.stdout is not None
                while True:
                    chunk = proc.stdout.read(8192)
                    if not chunk:
                        break
                    if not truncated:
                        remaining = self.max_log_bytes - written
                        if remaining <= 0:
                            log_fh.write(
                                b"\n[TRUNCATED: job log exceeded max_log_bytes]\n"
                            )
                            log_fh.flush()
                            truncated = True
                        elif len(chunk) <= remaining:
                            log_fh.write(chunk)
                            log_fh.flush()
                            written += len(chunk)
                        else:
                            log_fh.write(chunk[:remaining])
                            log_fh.write(
                                b"\n[TRUNCATED: job log exceeded max_log_bytes]\n"
                            )
                            log_fh.flush()
                            written += remaining
                            truncated = True
        except Exception:
            pass
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass

        code = proc.wait()
        with self._lock:
            record["exit_code"] = code
            record["finished_at"] = time.time()
            record["log_truncated"] = truncated
            if record["status"] == "running":
                record["status"] = "finished"
            self._persist(record)

    def list_jobs(self) -> list:
        with self._lock:
            return [self._serialize(r) for r in self._jobs.values()]

    def get_job(
        self, job_id: str, offset: int = 0, limit: int = 65536
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            record = self._jobs.get(job_id)
            if not record:
                return None
            meta = self._serialize(record)
            log_path = Path(record["log_path"])

        offset = max(0, offset)
        limit = max(1, min(limit, 512 * 1024))
        chunk = b""
        file_size = 0
        if log_path.exists():
            file_size = log_path.stat().st_size
            with open(log_path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read(limit)

        next_offset = offset + len(chunk)
        meta["offset"] = offset
        meta["next_offset"] = next_offset
        meta["total_bytes"] = file_size
        meta["eof"] = meta["status"] != "running" and next_offset >= file_size
        meta["output"] = chunk.decode("utf-8", errors="replace")
        return meta

    def kill_job(self, job_id: str, force: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock:
            record = self._jobs.get(job_id)
            if not record:
                return None
            proc = record.get("proc")
            if proc is not None and proc.poll() is None:
                _terminate_process_tree(proc.pid, force=force)
                record["status"] = "killed"
                self._persist(record)
            return self._serialize(record)

    @staticmethod
    def _serialize(record: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "job_id": record["job_id"],
            "cmd": record["cmd"],
            "cwd": record["cwd"],
            "pid": record["pid"],
            "status": record["status"],
            "exit_code": record["exit_code"],
            "log_truncated": bool(record.get("log_truncated", False)),
            "started_at": record["started_at"],
            "finished_at": record["finished_at"],
        }


class TaskExecutor:
    def __init__(
        self,
        workdir: Path,
        strict_workdir: bool,
        log_dir: Path,
        audit_log_path: Optional[str] = None,
        scrub_env: bool = False,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
    ) -> None:
        self.workdir = workdir.resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.strict_workdir = strict_workdir
        self.scrub_env = scrub_env
        self.jobs = JobManager(log_dir, max_log_bytes=max_log_bytes)
        self.audit_log_path = audit_log_path

    def _resolve_path(self, raw_path: Optional[str]) -> Tuple[Optional[Path], str]:
        if not raw_path:
            target = self.workdir
        else:
            p = Path(raw_path).expanduser()
            target = p.resolve() if p.is_absolute() else (self.workdir / p).resolve()

        if self.strict_workdir:
            try:
                target.relative_to(self.workdir)
            except ValueError:
                return None, f"Path escapes workdir ({self.workdir}): {target}"
        return target, ""

    def execute(self, action: str, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        audit_log(
            self.audit_log_path,
            {
                "action": action,
                "cmd": payload.get("cmd"),
                "path": payload.get("path"),
                "job_id": payload.get("job_id"),
            },
        )
        try:
            if action == "exec":
                return self._handle_exec(payload)
            if action == "jobs_start":
                return self._handle_jobs_start(payload)
            if action == "jobs_list":
                return 200, {"jobs": self.jobs.list_jobs()}
            if action == "jobs_get":
                return self._handle_jobs_get(payload)
            if action == "jobs_kill":
                return self._handle_jobs_kill(payload)
            if action == "file_read":
                return self._handle_file_read(payload)
            if action == "file_write":
                return self._handle_file_write(payload)
            if action == "file_edit":
                return self._handle_file_edit(payload)
            return 400, {"error": f"Unsupported action: {action}"}
        except Exception as exc:
            return 500, {"error": f"Worker execution error: {exc}"}

    def _handle_exec(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        cmd = body.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            return 400, {"error": "'cmd' must be a non-empty string"}
        cwd_path, err = self._resolve_path(body.get("cwd"))
        if cwd_path is None:
            return 403, {"error": err}
        if not cwd_path.is_dir():
            return 400, {"error": f"cwd is not a directory: {cwd_path}"}
        try:
            timeout = max(1.0, min(float(body.get("timeout", 30)), 120.0))
        except (TypeError, ValueError):
            return 400, {"error": "Invalid timeout"}

        extra_env = body.get("env") if isinstance(body.get("env"), dict) else None
        env = build_subprocess_env(self.scrub_env, extra_env)

        proc_args, proc_kwargs = build_shell_invocation(cmd)
        t0 = time.time()
        try:
            res = subprocess.run(
                proc_args,
                cwd=str(cwd_path),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                **proc_kwargs,
            )
            duration = round(time.time() - t0, 3)
            return 200, {
                "exit_code": res.returncode,
                "stdout": res.stdout[:MAX_EXEC_OUTPUT_BYTES].decode(
                    "utf-8", errors="replace"
                ),
                "stderr": res.stderr[:MAX_EXEC_OUTPUT_BYTES].decode(
                    "utf-8", errors="replace"
                ),
                "stdout_truncated": len(res.stdout) > MAX_EXEC_OUTPUT_BYTES,
                "stderr_truncated": len(res.stderr) > MAX_EXEC_OUTPUT_BYTES,
                "timed_out": False,
                "duration_sec": duration,
            }
        except subprocess.TimeoutExpired as exc:
            duration = round(time.time() - t0, 3)
            out = (exc.stdout or b"")[:MAX_EXEC_OUTPUT_BYTES]
            err_b = (exc.stderr or b"")[:MAX_EXEC_OUTPUT_BYTES]
            return 200, {
                "exit_code": None,
                "stdout": out.decode("utf-8", errors="replace")
                if isinstance(out, bytes)
                else out,
                "stderr": err_b.decode("utf-8", errors="replace")
                if isinstance(err_b, bytes)
                else err_b,
                "timed_out": True,
                "duration_sec": duration,
            }

    def _handle_jobs_start(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        cmd = body.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            return 400, {"error": "'cmd' must be a non-empty string"}
        cwd_path, err = self._resolve_path(body.get("cwd"))
        if cwd_path is None:
            return 403, {"error": err}
        if not cwd_path.is_dir():
            return 400, {"error": f"cwd is not a directory: {cwd_path}"}
        extra_env = body.get("env") if isinstance(body.get("env"), dict) else None
        env = build_subprocess_env(self.scrub_env, extra_env)
        job = self.jobs.start_job(cmd, str(cwd_path), env)
        return 202, job

    def _handle_jobs_get(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        job_id = str(body.get("job_id", ""))
        offset = int(body.get("offset", 0))
        limit = int(body.get("limit", 65536))
        info = self.jobs.get_job(job_id, offset=offset, limit=limit)
        if info is None:
            return 404, {"error": "Job not found"}
        return 200, info

    def _handle_jobs_kill(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        job_id = str(body.get("job_id", ""))
        force = bool(body.get("force", False))
        info = self.jobs.kill_job(job_id, force=force)
        if info is None:
            return 404, {"error": "Job not found"}
        return 200, info

    def _handle_file_read(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        target, err = self._resolve_path(body.get("path"))
        if target is None:
            return 403, {"error": err}
        if not target.exists() or not target.is_file():
            return 404, {"error": f"File not found: {target}"}
        encoding = str(body.get("encoding", "utf-8"))
        offset = max(0, int(body.get("offset", 0)))
        limit = max(1, min(int(body.get("limit", 262144)), 2 * 1024 * 1024))
        total = target.stat().st_size
        with open(target, "rb") as fh:
            fh.seek(offset)
            data = fh.read(limit)
        content = (
            base64.b64encode(data).decode("ascii")
            if encoding == "base64"
            else data.decode("utf-8", errors="replace")
        )
        return 200, {
            "path": str(target),
            "encoding": encoding,
            "offset": offset,
            "next_offset": offset + len(data),
            "total_bytes": total,
            "eof": offset + len(data) >= total,
            "content": content,
        }

    def _handle_file_write(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        raw_p = body.get("path")
        if not isinstance(raw_p, str) or not raw_p.strip():
            return 400, {"error": "'path' is required"}
        target, err = self._resolve_path(raw_p)
        if target is None:
            return 403, {"error": err}
        content = body.get("content")
        if not isinstance(content, str):
            return 400, {"error": "'content' must be a string"}
        encoding = str(body.get("encoding", "utf-8"))
        try:
            raw_bytes = (
                base64.b64decode(content)
                if encoding == "base64"
                else content.encode("utf-8")
            )
        except Exception as exc:
            return 400, {"error": f"Failed to decode content: {exc}"}
        if body.get("mkdir", True):
            target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_bridge_")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
            os.replace(tmp_name, target)
        except Exception as exc:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            return 500, {"error": f"Write failed: {exc}"}
        return 200, {"path": str(target), "bytes_written": len(raw_bytes)}


    def _handle_file_edit(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        raw_p = body.get("path")
        if not isinstance(raw_p, str) or not raw_p.strip():
            return 400, {"error": "'path' is required"}
        old_text = body.get("old_text")
        new_text = body.get("new_text")
        if not isinstance(old_text, str) or old_text == "":
            return 400, {"error": "'old_text' must be a non-empty string"}
        if not isinstance(new_text, str):
            return 400, {"error": "'new_text' must be a string"}
        replace_all = bool(body.get("replace_all", False))

        target, err = self._resolve_path(raw_p)
        if target is None:
            return 403, {"error": err}
        if not target.exists() or not target.is_file():
            return 404, {"error": f"File not found: {target}"}

        raw_bytes = target.read_bytes()
        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            return 400, {"error": f"File is not valid UTF-8: {exc}"}

        count = content.count(old_text)
        if count == 0:
            return 409, {"error": "'old_text' not found in file", "path": str(target)}
        if count > 1 and not replace_all:
            return 409, {
                "error": f"'old_text' matched {count} times; pass replace_all=true or provide more context",
                "matches": count,
                "path": str(target),
            }

        updated = content.replace(old_text, new_text) if replace_all else content.replace(old_text, new_text, 1)
        replaced = count if replace_all else 1
        out_bytes = updated.encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_bridge_")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(out_bytes)
            os.replace(tmp_name, target)
        except Exception as exc:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            return 500, {"error": f"Edit write failed: {exc}"}
        return 200, {
            "path": str(target),
            "replacements": replaced,
            "bytes_written": len(out_bytes),
        }


class WorkerClient:
    def __init__(
        self,
        relay_url: str,
        worker_token: str,
        node_id: str,
        executor: TaskExecutor,
        poll_wait: int = 25,
        insecure_tls: bool = False,
        tls_pin: str = "",
    ) -> None:
        self.relay_url = relay_url.rstrip("/")
        self.worker_token = worker_token
        self.node_id = node_id
        self.executor = executor
        self.poll_wait = poll_wait
        self.tls_pin = tls_pin.strip()
        self._stop = threading.Event()
        self._ssl_ctx = None
        if insecure_tls or self.tls_pin:
            self._ssl_ctx = ssl._create_unverified_context()
        self._env_meta = detect_environment()

    def _http_json(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 35.0,
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        headers = {
            "X-Worker-Token": self.worker_token,
            "User-Agent": USER_AGENT,
        }
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{self.relay_url}{path}", data=data, headers=headers, method=method
        )
        with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_ctx) as resp:
            status = resp.status
            raw = resp.read()
            if not raw:
                return status, None
            return status, json.loads(raw.decode("utf-8"))

    def register(self) -> Dict[str, Any]:
        if self.tls_pin:
            verify_tls_pin(self.relay_url, self.tls_pin)
        meta = {
            "hostname": socket.gethostname(),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "default_cwd": str(self.executor.workdir),
            "strict_workdir": self.executor.strict_workdir,
            "scrub_env": self.executor.scrub_env,
            "worker_version": __version__,
            **self._env_meta,
        }
        status, resp = self._http_json(
            "POST",
            "/_internal/worker/register",
            {"node_id": self.node_id, "meta": meta},
            timeout=15.0,
        )
        if status != 200 or not resp:
            raise RuntimeError(f"Register failed: status={status} resp={resp}")
        return resp

    def _run_task(self, task: Dict[str, Any]) -> None:
        req_id = task["request_id"]
        action = task["action"]
        payload = task.get("payload", {})
        status_code, result = self.executor.execute(action, payload)
        try:
            self._http_json(
                "POST",
                "/_internal/worker/result",
                {
                    "request_id": req_id,
                    "status_code": status_code,
                    "payload": result,
                },
                timeout=30.0,
            )
        except Exception as exc:
            log("ERROR", f"Failed to post result for {req_id}: {exc}")

    def run_forever(self) -> None:
        backoff = 1.0
        connected = False
        while not self._stop.is_set():
            try:
                if not connected:
                    self.register()
                    log(
                        "OK",
                        f"Connected to Relay ({self.relay_url}) as node '{self.node_id}' "
                        f"[default_cwd={self.executor.workdir}, strict={self.executor.strict_workdir}, "
                        f"scrub_env={self.executor.scrub_env}, env={self._env_meta.get('env_type')}, "
                        f"shell={self._env_meta.get('shell')}]",
                    )
                    connected = True
                    backoff = 1.0

                q = urllib.parse.urlencode(
                    {"node_id": self.node_id, "wait": self.poll_wait}
                )
                status, task = self._http_json(
                    "GET",
                    f"/_internal/worker/poll?{q}",
                    timeout=self.poll_wait + 15.0,
                )
                if status == 200 and task:
                    threading.Thread(
                        target=self._run_task, args=(task,), daemon=True
                    ).start()
            except urllib.error.HTTPError as exc:
                connected = False
                log("ERROR", f"Relay HTTP error {exc.code}: {exc.reason}")
                if exc.code == 401:
                    log("ERROR", "Authentication failed: check --worker-token")
                    time.sleep(min(backoff, 10.0))
                elif exc.code == 403:
                    log("ERROR", "403 Forbidden: check Cloudflare WAF or proxy rules")
                    time.sleep(min(backoff, 10.0))
                else:
                    time.sleep(backoff)
                backoff = min(backoff * 2.0, 15.0)
            except Exception as exc:
                connected = False
                log("WARN", f"Connection lost ({exc}); retrying in {backoff:.0f}s...")
                time.sleep(backoff)
                backoff = min(backoff * 2.0, 15.0)

    def stop(self) -> None:
        self._stop.set()


def handle_stop(pid_file: str) -> int:
    pf = Path(pid_file)
    if not pf.exists():
        print(f"[INFO] No running worker PID file ({pid_file}).")
        return 0
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
    except ValueError:
        pf.unlink(missing_ok=True)
        print("[INFO] Removed invalid PID file.")
        return 0
    if _pid_alive(pid):
        _terminate_process_tree(pid, force=False)
        time.sleep(0.5)
        if _pid_alive(pid):
            _terminate_process_tree(pid, force=True)
        print(f"[OK] Stopped Worker (PID {pid}).")
    else:
        print(f"[INFO] Stale PID file found (PID {pid} not running).")
    pf.unlink(missing_ok=True)
    return 0


def handle_status(pid_file: str, log_file: str) -> int:
    pf = Path(pid_file)
    if not pf.exists():
        print(f"[STOPPED] No worker PID file ({pid_file}).")
        return 1
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
    except ValueError:
        print(f"[STOPPED] Invalid PID file ({pid_file}).")
        return 1
    if not _pid_alive(pid):
        print(f"[STOPPED] Worker PID {pid} is no longer running.")
        return 1
    print(f"[RUNNING] Worker PID {pid} (log: {log_file})")
    lf = Path(log_file)
    if lf.exists():
        lines = lf.read_text(encoding="utf-8", errors="replace").splitlines()
        print("\n".join(lines[:25]))
    return 0


def precheck_relay(relay_url: str, insecure_tls: bool, tls_pin: str) -> None:
    if tls_pin:
        try:
            verify_tls_pin(relay_url, tls_pin)
            print("[OK] Verified TLS certificate SHA-256 pin.")
        except Exception as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            sys.exit(1)

    url = relay_url.rstrip("/") + "/health"
    ctx = ssl._create_unverified_context() if (insecure_tls or tls_pin) else None
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Unexpected status {resp.status}")
    except urllib.error.HTTPError as exc:
        print(
            f"[ERROR] Relay health check failed ({url}): HTTP {exc.code} {exc.reason}",
            file=sys.stderr,
        )
        if exc.code == 502:
            print(
                "[HINT] 502 Bad Gateway: Caddy/Nginx is up, but VPS Relay is not running on the backend port.",
                file=sys.stderr,
            )
        elif exc.code == 403:
            print(
                "[HINT] 403 Forbidden: Blocked by Cloudflare WAF or proxy.",
                file=sys.stderr,
            )
        sys.exit(1)
    except ssl.SSLError as exc:
        print(f"[ERROR] TLS verification failed for {url}: {exc}", file=sys.stderr)
        print(
            "[HINT] If VPS uses a self-signed certificate, pass --tls-pin <SHA256> (recommended) or --insecure-tls.",
            file=sys.stderr,
        )
        sys.exit(1)
    except Exception as exc:
        print(f"[ERROR] Cannot reach VPS Relay at {url}: {exc}", file=sys.stderr)
        print(
            "[HINT] Check: (1) VPS Relay is running, (2) VPS firewall & cloud security group allow the port, (3) machine has outbound access.",
            file=sys.stderr,
        )
        sys.exit(1)


def launch_daemon(args: argparse.Namespace) -> int:
    precheck_relay(args.relay, args.insecure_tls, args.tls_pin)

    pf = Path(args.pid_file)
    if pf.exists():
        try:
            old_pid = int(pf.read_text(encoding="utf-8").strip())
            if _pid_alive(old_pid):
                print(
                    f"[ERROR] Worker is already running (PID {old_pid}). Run with --stop first.",
                    file=sys.stderr,
                )
                return 1
        except ValueError:
            pass

    lf = Path(args.log_file)
    lf.parent.mkdir(parents=True, exist_ok=True)
    lf.write_text("", encoding="utf-8")

    # Build child command without --daemon
    script_path = os.path.abspath(__file__)
    daemon_py = sys.executable
    if IS_WINDOWS:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        if pyw.exists():
            daemon_py = str(pyw)
    cmd = [
        daemon_py,
        script_path,
        "--relay",
        args.relay,
        "--worker-token",
        args.worker_token,
        "--node-id",
        args.node_id,
        "--workdir",
        args.workdir,
        "--max-log-mb",
        str(args.max_log_mb),
        "--log-dir",
        args.log_dir,
    ]
    if args.strict_workdir:
        cmd.append("--strict-workdir")
    if args.scrub_env:
        cmd.append("--scrub-env")
    if args.insecure_tls:
        cmd.append("--insecure-tls")
    if args.tls_pin:
        cmd.extend(["--tls-pin", args.tls_pin])
    if args.audit_log:
        cmd.extend(["--audit-log", args.audit_log])

    popen_kwargs: Dict[str, Any] = {}
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True  # Equivalent to setsid

    with open(lf, "ab") as log_fh, open(os.devnull, "rb") as devnull:
        proc = subprocess.Popen(
            cmd,
            stdin=devnull,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )

    pf.write_text(f"{proc.pid}\n", encoding="utf-8")

    connected_line = ""
    for _ in range(32):
        if not _pid_alive(proc.pid):
            break
        try:
            text = lf.read_text(encoding="utf-8", errors="replace")
            for line in text.splitlines():
                if "[OK] Connected to Relay" in line:
                    connected_line = line
                    break
        except OSError:
            pass
        if connected_line:
            break
        time.sleep(0.25)

    if not connected_line:
        print("[ERROR] Worker failed to connect within 8s. Recent log:", file=sys.stderr)
        if lf.exists():
            print(
                lf.read_text(encoding="utf-8", errors="replace")[-2000:],
                file=sys.stderr,
            )
        handle_stop(args.pid_file)
        return 1

    py_cmd = f'python "{script_path}"' if IS_WINDOWS else f"python3 {script_path}"
    banner = (
        "\n========================================================================\n"
        "[OK] Worker is running and connected to Relay!\n"
        "========================================================================\n"
        f"{connected_line}\n\n"
        f"Node ID:   {args.node_id}\n"
        f"Relay URL: {args.relay}\n"
        f"Mode:      DAEMON (PID {proc.pid}, log: {args.log_file})\n"
        f"Status:    {py_cmd} --status\n"
        f"Stop:      {py_cmd} --stop\n\n"
        "Tip for Cloud AI Sandbox (specify node_id when multiple nodes are online):\n"
        f"  Bridge URL: {args.relay}\n"
        f"  Target Node (node_id): {args.node_id}\n"
        "========================================================================\n"
    )
    print(banner, end="", flush=True)
    with open(lf, "a", encoding="utf-8") as log_fh:
        log_fh.write(banner)
    return 0


def main() -> None:
    default_cwd = os.environ.get("BRIDGE_WORKDIR") or os.path.expanduser("~") or (
        os.getcwd() if IS_WINDOWS else "/"
    )
    parser = argparse.ArgumentParser(
        description="Standalone Cross-Platform Worker for http_only-sandbox-bridge"
    )
    parser.add_argument(
        "--relay", default=os.environ.get("RELAY_URL", ""), help="VPS Relay URL"
    )
    parser.add_argument(
        "--worker-token",
        default=os.environ.get("WORKER_TOKEN", ""),
        help="Shared WORKER_TOKEN printed by the VPS Relay",
    )
    parser.add_argument(
        "--node-id",
        default=os.environ.get("NODE_ID", default_node_id()),
        help="Short identifier for this node (e.g. npu16, cpu2, wsl, laptop-win)",
    )
    parser.add_argument(
        "--workdir",
        default=default_cwd,
        help="Fallback cwd when a request omits 'cwd' (default: user home directory)",
    )
    parser.add_argument(
        "--strict-workdir",
        action="store_true",
        help="Optional: restrict cwd and /file operations strictly inside --workdir",
    )
    parser.add_argument(
        "--scrub-env",
        action="store_true",
        help="Strip common secret env vars from child processes",
    )
    parser.add_argument(
        "--max-log-mb",
        type=int,
        default=int(os.environ.get("BRIDGE_MAX_LOG_MB", "50")),
        help="Max log size per async job in MB before truncation (default: 50)",
    )
    parser.add_argument(
        "--log-dir",
        default=os.environ.get("BRIDGE_LOG_DIR", DEFAULT_JOBS_DIR),
    )
    parser.add_argument(
        "--audit-log",
        default=os.environ.get("WORKER_AUDIT_LOG", ""),
        help="Optional JSONL path to log executed actions locally",
    )
    parser.add_argument(
        "--tls-pin",
        default=os.environ.get("RELAY_TLS_PIN", ""),
        help="Expected SHA-256 fingerprint of VPS self-signed TLS certificate",
    )
    parser.add_argument(
        "--insecure-tls",
        action="store_true",
        help="Skip TLS certificate verification (use --tls-pin instead when possible)",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Run detached in background and write PID/log files",
    )
    parser.add_argument(
        "--status", action="store_true", help="Check daemon worker status"
    )
    parser.add_argument("--stop", action="store_true", help="Stop daemon worker")
    parser.add_argument(
        "--pid-file", default=os.environ.get("WORKER_PID_FILE", DEFAULT_PID_FILE)
    )
    parser.add_argument(
        "--log-file", default=os.environ.get("WORKER_LOG_FILE", DEFAULT_LOG_FILE)
    )
    args = parser.parse_args()

    if args.stop:
        sys.exit(handle_stop(args.pid_file))
    if args.status:
        sys.exit(handle_status(args.pid_file, args.log_file))

    if not args.relay:
        parser.error("--relay (or RELAY_URL) is required")
    if not args.worker_token:
        parser.error("--worker-token (or WORKER_TOKEN) is required")

    if args.daemon:
        sys.exit(launch_daemon(args))

    precheck_relay(args.relay, args.insecure_tls, args.tls_pin)
    executor = TaskExecutor(
        workdir=Path(args.workdir),
        strict_workdir=args.strict_workdir,
        log_dir=Path(args.log_dir),
        audit_log_path=args.audit_log.strip() or None,
        scrub_env=args.scrub_env,
        max_log_bytes=max(1, args.max_log_mb) * 1024 * 1024,
    )
    client = WorkerClient(
        relay_url=args.relay,
        worker_token=args.worker_token,
        node_id=args.node_id,
        executor=executor,
        insecure_tls=args.insecure_tls,
        tls_pin=args.tls_pin,
    )
    try:
        client.run_forever()
    except KeyboardInterrupt:
        log("INFO", "Worker shutting down...")
        client.stop()


if __name__ == "__main__":
    main()
