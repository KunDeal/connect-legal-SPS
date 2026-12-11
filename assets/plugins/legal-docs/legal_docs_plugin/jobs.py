"""Persistent background-job state and safe worker launching."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

from .config import PluginConfig
from .policy import PolicyError, ensure_within, validate_job_id

TERMINAL_STATES = {"succeeded", "failed"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def process_alive(pid: Any) -> bool:
    """Return process liveness without signaling or terminating it."""
    try:
        number = int(pid)
        if number <= 0:
            return False
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            process_query_limited_information = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            get_exit_code = kernel32.GetExitCodeProcess
            get_exit_code.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            get_exit_code.restype = wintypes.BOOL
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            handle = open_process(
                process_query_limited_information, False, number
            )
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                ok = get_exit_code(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == still_active)
            finally:
                close_handle(handle)
        os.kill(number, 0)
        return True
    except (TypeError, ValueError, ProcessLookupError, PermissionError, OSError):
        return False


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()


class JobStore:
    def __init__(self, config: PluginConfig):
        self.config = config
        self.jobs_dir = config.state_dir / "jobs"
        self.searches_dir = config.state_dir / "searches"
        self.logs_dir = config.plugin_dir / "logs"

    def ensure_idle(self) -> None:
        """Fail fast with ``busy`` if another job is currently queued or running."""
        if not self.jobs_dir.is_dir():
            return
        for path in self.jobs_dir.glob("*.json"):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if job.get("status") in TERMINAL_STATES:
                continue
            if process_alive(job.get("pid")):
                raise PolicyError(
                    "busy",
                    "Another LegalDocs job ({0}) is already running; wait for it to finish".format(
                        job.get("job_id", "unknown")
                    ),
                )

    def new_job(self, operation: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        job_id = "{0}-{1}".format(operation, uuid.uuid4().hex[:12])
        job = {
            "job_id": job_id,
            "operation": operation,
            "status": "queued",
            "created_at": _now(),
            "updated_at": _now(),
            "progress": {"stage": "queued", "current": 0, "total": 0},
            "request": payload,
            "result": None,
            "error": None,
        }
        self.write(job)
        return job

    def path(self, job_id: str) -> Path:
        safe_id = validate_job_id(job_id)
        return ensure_within(self.jobs_dir, self.jobs_dir / (safe_id + ".json"))

    def read(self, job_id: str) -> Dict[str, Any]:
        path = self.path(job_id)
        if not path.exists():
            raise PolicyError("job_not_found", "Job not found")
        return json.loads(path.read_text(encoding="utf-8"))

    def write(self, job: Dict[str, Any]) -> None:
        job["updated_at"] = _now()
        _atomic_write_json(self.path(job["job_id"]), job)

    def update(self, job_id: str, **changes: Any) -> Dict[str, Any]:
        job = self.read(job_id)
        job.update(changes)
        self.write(job)
        return job

    def recent_terminal_error(self, code: str, within_seconds: int = 900) -> Dict[str, Any] | None:
        """Return a recent matching failure so model retries can be fail-closed."""
        if not self.jobs_dir.is_dir():
            return None
        now = datetime.now(timezone.utc)
        for path in sorted(self.jobs_dir.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                updated = datetime.fromisoformat(str(job.get("updated_at", "")))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if (now - updated).total_seconds() > within_seconds:
                break
            if job.get("status") == "failed" and (job.get("error") or {}).get("code") == code:
                return job
        return None

    def save_search(self, search: Dict[str, Any]) -> Path:
        search_id = validate_job_id(search["search_id"])
        path = ensure_within(self.searches_dir, self.searches_dir / (search_id + ".json"))
        _atomic_write_json(path, search)
        return path

    def read_search(self, search_id: str) -> Dict[str, Any]:
        safe_id = validate_job_id(search_id)
        path = ensure_within(self.searches_dir, self.searches_dir / (safe_id + ".json"))
        if not path.exists():
            raise PolicyError("search_not_found", "Search result not found")
        return json.loads(path.read_text(encoding="utf-8"))

    def save_connection(self, payload: Dict[str, Any]) -> Path:
        path = ensure_within(
            self.config.state_dir, self.config.state_dir / "connection.json"
        )
        _atomic_write_json(path, payload)
        return path

    def python_executable(self) -> Path:
        posix = self.config.plugin_dir / ".venv" / "bin" / "python"
        windows = self.config.plugin_dir / ".venv" / "Scripts" / "python.exe"
        if posix.exists():
            return posix
        if windows.exists():
            return windows
        raise PolicyError("not_installed", "Run scripts/install_connectors.py from the skill before using the plugin")

    def launch(self, job_id: str) -> int:
        job = self.read(job_id)
        if job.get("status") != "queued":
            raise PolicyError("invalid_job_state", "Only queued jobs can be launched")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = ensure_within(self.logs_dir, self.logs_dir / (job_id + ".log"))
        command = [
            str(self.python_executable()),
            str(self.config.plugin_dir / "scripts" / "legal_docs_cli.py"),
            "worker",
            "--job-id",
            job_id,
        ]
        if (
            sys.platform.startswith("linux")
            and not self.config.headless
            and not os.environ.get("DISPLAY")
        ):
            xvfb_run = shutil.which("xvfb-run")
            if not xvfb_run:
                raise PolicyError(
                    "display_required",
                    "Headful Chromium on Linux requires xvfb-run or LEGAL_DOCS_HEADLESS=yes",
                )
            command = [xvfb_run, "-a", *command]
        with log_path.open("ab") as log_stream:
            process = subprocess.Popen(
                command,
                cwd=str(self.config.plugin_dir),
                stdin=subprocess.DEVNULL,
                stdout=log_stream,
                stderr=subprocess.STDOUT,
                start_new_session=(os.name != "nt"),
                close_fds=(os.name != "nt"),
            )
        self.update(job_id, pid=process.pid, log=str(log_path))
        return process.pid


class SingleRunLock:
    def __init__(self, config: PluginConfig):
        self.path = config.state_dir / "legal-docs.lock"
        self.acquired = False

    def __enter__(self) -> "SingleRunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(2):
            try:
                fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                try:
                    old = json.loads(self.path.read_text(encoding="utf-8"))
                    old_pid = int(old.get("pid", 0))
                    if process_alive(old_pid):
                        raise PolicyError("busy", "Another LegalDocs job is already running")
                    self.path.unlink(missing_ok=True)
                    continue
                except PolicyError:
                    raise
                except (ValueError, OSError, json.JSONDecodeError):
                    raise PolicyError("busy", "LegalDocs lock exists; inspect it before retrying")
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump({"pid": os.getpid(), "created_at": _now()}, stream)
                self.acquired = True
                return self
        raise PolicyError("busy", "Another LegalDocs job is already running")

    def __exit__(self, *_exc: object) -> None:
        if self.acquired:
            try:
                current = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                current = {}
            if current.get("pid") == os.getpid():
                self.path.unlink(missing_ok=True)
            self.acquired = False
