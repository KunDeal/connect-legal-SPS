"""Hermes handlers. Browser work is isolated in background subprocesses."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict

from .legal_docs_plugin.config import PluginConfig
from .legal_docs_plugin.jobs import TERMINAL_STATES, JobStore, process_alive
from .legal_docs_plugin.policy import (
    PolicyError,
    validate_candidate_ids,
    validate_job_id,
    validate_kind,
    validate_limit,
    validate_output_format,
    validate_query,
)

PLUGIN_DIR = Path(__file__).resolve().parent
STATUS_WAIT_SECONDS = max(
    0.0, min(float(os.environ.get("LEGAL_DOCS_STATUS_WAIT_SECONDS", "5")), 10.0)
)


def _emit(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _error(exc: Exception) -> str:
    return _emit(
        {
            "ok": False,
            "error": {
                "code": getattr(exc, "code", "plugin_error"),
                "message": str(exc),
            },
        }
    )


def docsearch_check(_args: dict = None, **_kwargs: Any) -> str:
    try:
        config = PluginConfig.load(PLUGIN_DIR)
        venv_python = config.plugin_dir / ".venv" / "bin" / "python"
        if os.name == "nt":
            venv_python = config.plugin_dir / ".venv" / "Scripts" / "python.exe"
        account_profiles = [account.profile_dir for account in config.configured_accounts()]
        connection_path = config.state_dir / "connection.json"
        connection_attested = False
        if connection_path.is_file():
            try:
                connection = json.loads(connection_path.read_text(encoding="utf-8"))
                connection_attested = bool(
                    connection.get("connector") == "legal-docs"
                    and connection.get("status") == "connected"
                    and connection.get("browser_mode") == "headless"
                    and connection.get("verified_at")
                )
            except (OSError, json.JSONDecodeError):
                connection_attested = False
        checks = {
            "plugin_files": all(
                (config.plugin_dir / name).exists()
                for name in ("plugin.yaml", "__init__.py", "scripts/legal_docs_cli.py")
            ),
            "dependencies_installed": venv_python.exists(),
            "credentials_configured": bool(config.configured_accounts()),
            "accounts_configured": len(config.configured_accounts()),
            "credential_pairs_complete": config.credential_pairs_complete(),
            "service_login_url_configured": bool(config.login_url.strip()),
            "service_allowed_hosts_configured": bool(config.allowed_hosts),
            "optional_authorization_reference_present": bool(
                config.ai_export_authorized and config.authorization_reference
            ),
            "env_permissions_secure": config.env_permissions_secure(),
            "browser_profile_exists": any(path.exists() for path in account_profiles),
            "browser_display_ready": bool(
                config.headless
                or not sys.platform.startswith("linux")
                or os.environ.get("DISPLAY")
                or shutil.which("xvfb-run")
            ),
            "output_dir": str(config.output_dir),
            "max_documents": config.max_documents,
            "max_search_candidates": config.max_search_candidates,
            "search_timeout_seconds": config.search_timeout_seconds,
            "browser_mode": "headless" if config.headless else "visible",
            "online_session_verified": connection_attested,
            "connection_state": (
                str(connection_path)
                if connection_attested
                else None
            ),
        }
        ready = all(
            checks[key]
            for key in (
                "plugin_files",
                "dependencies_installed",
                "credentials_configured",
                "credential_pairs_complete",
                "service_login_url_configured",
                "service_allowed_hosts_configured",
                "browser_display_ready",
            )
        ) and checks["env_permissions_secure"] is not False
        return _emit({"ok": True, "ready": ready, "checks": checks})
    except Exception as exc:
        return _error(exc)


def docsearch_start_connection(_args: dict = None, **_kwargs: Any) -> str:
    try:
        config = PluginConfig.load(PLUGIN_DIR)
        if not config.configured_accounts():
            raise PolicyError(
                "credentials_required", "Configure a complete LegalDocs account pair"
            )
        store = JobStore(config)
        store.ensure_idle()
        job = store.new_job("connect", {})
        pid = store.launch(job["job_id"])
        return _emit(
            {
                "ok": True,
                "job_id": job["job_id"],
                "status": "queued",
                "pid": pid,
                "poll_after_seconds": 5,
                "next": "Call docsearch_job_status with this job_id",
            }
        )
    except Exception as exc:
        return _error(exc)


def docsearch_start_search(args: dict, **_kwargs: Any) -> str:
    try:
        config = PluginConfig.load(PLUGIN_DIR)
        if not config.configured_accounts():
            raise PolicyError(
                "credentials_required",
                "Configure credentials locally or create an authenticated browser profile",
            )
        request = {
            "query": validate_query(args.get("query")),
            "document_kind": validate_kind(args.get("document_kind")),
            "limit": validate_limit(args.get("limit"), config.max_search_candidates),
        }
        store = JobStore(config)
        store.ensure_idle()
        job = store.new_job("search", request)
        pid = store.launch(job["job_id"])
        return _emit(
            {
                "ok": True,
                "job_id": job["job_id"],
                "status": "queued",
                "pid": pid,
                "poll_after_seconds": 5,
                "next": "Call docsearch_job_status with this job_id",
            }
        )
    except Exception as exc:
        return _error(exc)


def docsearch_start_collection(args: dict, **_kwargs: Any) -> str:
    try:
        config = PluginConfig.load(PLUGIN_DIR)
        store = JobStore(config)
        store.ensure_idle()
        search_id = validate_job_id(args.get("search_id"))
        search = store.read_search(search_id)
        candidate_ids = validate_candidate_ids(
            args.get("candidate_ids"), config.max_documents
        )
        available = {row["candidate_id"] for row in search.get("candidates", [])}
        if any(candidate_id not in available for candidate_id in candidate_ids):
            raise PolicyError(
                "candidate_not_found",
                "All candidate_ids must come from the selected saved search",
            )
        job = store.new_job(
            "collect",
            {
                "search_id": search_id,
                "candidate_ids": candidate_ids,
                "output_format": validate_output_format(args.get("output_format")),
            },
        )
        pid = store.launch(job["job_id"])
        return _emit(
            {
                "ok": True,
                "job_id": job["job_id"],
                "status": "queued",
                "pid": pid,
                "poll_after_seconds": 5,
                "next": "Call docsearch_job_status with this job_id",
            }
        )
    except Exception as exc:
        return _error(exc)


def docsearch_job_status(args: dict, **_kwargs: Any) -> str:
    try:
        config = PluginConfig.load(PLUGIN_DIR)
        store = JobStore(config)
        job_id = validate_job_id(args.get("job_id"))
        job = store.read(job_id)
        deadline = time.monotonic() + STATUS_WAIT_SECONDS
        while job.get("status") not in TERMINAL_STATES and time.monotonic() < deadline:
            if job.get("pid") and not process_alive(job["pid"]):
                break
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
            job = store.read(job_id)
        if job.get("status") not in TERMINAL_STATES and job.get("pid"):
            if not process_alive(job["pid"]):
                job = store.update(
                    job_id,
                    status="failed",
                    error={
                        "code": "worker_exited",
                        "message": "Worker exited before writing a terminal status",
                    },
                )
        payload = {"ok": job.get("status") != "failed", **job}
        # Hermes' generic failure detector treats the mere JSON key
        # ``error`` as a failed tool call, even when its value is null.
        # Keep successful/running responses free of null error/result fields;
        # preserve the structured error for genuinely failed jobs.
        if payload.get("error") is None:
            payload.pop("error", None)
        if payload.get("result") is None:
            payload.pop("result", None)
        return _emit(payload)
    except Exception as exc:
        return _error(exc)
