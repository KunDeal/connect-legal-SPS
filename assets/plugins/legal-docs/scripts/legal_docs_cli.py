#!/usr/bin/env python3
"""Hermes tool fallback, maintenance and worker CLI for the legal plugin."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import sys
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from legal_docs_plugin.config import PluginConfig  # noqa: E402
from legal_docs_plugin.policy import require_live_authorization  # noqa: E402
from legal_docs_plugin.jobs import TERMINAL_STATES  # noqa: E402


def emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _load_tools():
    """Load the installed plugin as a package so tools' relative imports work."""
    name = "_legal_docs_cli_" + hashlib.sha256(str(PLUGIN_DIR).encode()).hexdigest()[:16]
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)],
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
    return sys.modules[name].tools


def _print_response(response: str) -> int:
    print(response)
    return 0 if json.loads(response).get("ok", True) else 1


def check() -> int:
    return _print_response(_load_tools().docsearch_check())


def _status(tools, job_id: str, wait: float) -> str:
    deadline = time.monotonic() + min(600.0, max(0.0, wait))
    previous_wait = tools.STATUS_WAIT_SECONDS
    try:
        while True:
            tools.STATUS_WAIT_SECONDS = min(10.0, max(0.0, deadline - time.monotonic()))
            response = tools.docsearch_job_status({"job_id": job_id})
            payload = json.loads(response)
            if (not payload.get("ok") or payload.get("status") in TERMINAL_STATES
                    or time.monotonic() >= deadline):
                return response
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    finally:
        tools.STATUS_WAIT_SECONDS = previous_wait


async def auth() -> int:
    from legal_docs_plugin.browser_adapter import LegalDocsUiAdapter

    config = PluginConfig.load(PLUGIN_DIR)
    require_live_authorization(config)
    if config.headless:
        raise RuntimeError("Set LEGAL_DOCS_HEADLESS=no for interactive authentication")
    async with LegalDocsUiAdapter(config) as adapter:
        result = await adapter.authenticate()
        emit(result)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="LegalDocs Hermes plugin helper")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Offline readiness check")
    sub.add_parser("auth", help="Open/login and persist the browser session")
    sub.add_parser("connect", help="Verify login and search controls in a background job")
    search_parser = sub.add_parser("search", help="Search for document candidates")
    search_parser.add_argument("--query", required=True)
    search_parser.add_argument("--kind", choices=["regulation", "court_decision", "article", "both"], required=True)
    search_parser.add_argument("--limit", type=int, required=True)
    collect_parser = sub.add_parser("collect", help="Save explicitly selected candidates")
    collect_parser.add_argument("--search-id", required=True)
    collect_parser.add_argument("--candidate-ids", required=True)
    collect_parser.add_argument("--format", choices=["docx", "pdf", "markdown"], required=True)
    status_parser = sub.add_parser("status", help="Read job status, optionally waiting up to 600 seconds")
    status_parser.add_argument("--job-id", required=True)
    status_parser.add_argument("--wait", type=float, default=0)
    worker_parser = sub.add_parser("worker", help=argparse.SUPPRESS)
    worker_parser.add_argument("--job-id", required=True)
    args = parser.parse_args()

    if args.command == "check":
        return check()
    if args.command == "auth":
        return asyncio.run(auth())
    if args.command == "worker":
        from legal_docs_plugin.worker import run_job

        asyncio.run(run_job(args.job_id, PluginConfig.load(PLUGIN_DIR)))
        return 0
    tools = _load_tools()
    if args.command == "connect":
        response = tools.docsearch_start_connection()
    elif args.command == "search":
        response = tools.docsearch_start_search(
            {"query": args.query, "document_kind": args.kind, "limit": args.limit},
        )
    elif args.command == "collect":
        response = tools.docsearch_start_collection(
            {"search_id": args.search_id, "candidate_ids": args.candidate_ids.split(","),
             "output_format": args.format},
        )
    elif args.command == "status":
        response = _status(tools, args.job_id, args.wait)
    else:
        return 2
    return _print_response(response)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        emit(
            {
                "ok": False,
                "error": {
                    "code": getattr(exc, "code", "cli_error"),
                    "message": str(exc),
                },
            }
        )
        raise SystemExit(1)
