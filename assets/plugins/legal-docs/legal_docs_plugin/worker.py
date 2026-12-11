"""Search and collection worker executed outside the Hermes process."""

from __future__ import annotations

import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List

from .browser_adapter import LegalDocsUiAdapter, LegalDocsUiError
from .config import PluginConfig
from .jobs import JobStore, SingleRunLock
from .models import (
    CollectedDocument,
    DocumentCandidate,
    QuerySpec,
    infer_profile_fields,
    utc_now,
)
from .policy import PolicyError
from .store import Catalog, RunOutput, sha256_file

ACCOUNT_FALLBACK_CODES = {"account_in_use", "login_failed"}
REQUIRED_DOCX_MEMBERS = {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}


def _validate_user_document(path: Path, output_format: str) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise LegalDocsUiError("invalid_output", "Collected document is empty or missing")
    if output_format == "pdf":
        with path.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                raise LegalDocsUiError("invalid_output", "Collected PDF has an invalid signature")
    elif output_format == "docx":
        try:
            with zipfile.ZipFile(path) as archive:
                names = set(archive.namelist())
                if not REQUIRED_DOCX_MEMBERS.issubset(names) or archive.testzip() is not None:
                    raise LegalDocsUiError("invalid_output", "Collected DOCX is invalid")
        except zipfile.BadZipFile as exc:
            raise LegalDocsUiError("invalid_output", "Collected DOCX is invalid") from exc


def _account_failure(
    errors: List[Dict[str, str]], *, has_secondary: bool = False
) -> LegalDocsUiError:
    if len(errors) == 1:
        code = errors[0]["code"]
        message = errors[0]["message"]
        if code == "account_in_use" and not has_secondary:
            message += (
                " You can also configure a separate account via"
                " LEGAL_DOCS_SECONDARY_LOGIN in .env to avoid session conflicts."
            )
        return LegalDocsUiError(code, message)
    summary = ", ".join(
        "{0}:{1}".format(row["account_slot"], row["code"]) for row in errors
    )
    message = "All configured LegalDocs accounts were unavailable ({0})".format(summary)
    if any(row.get("code") == "account_in_use" for row in errors):
        message += (
            ". Check all devices, browsers, and open tabs, click Logout in any"
            " active session, wait 1-2 minutes, and retry."
        )
    return LegalDocsUiError("accounts_exhausted", message)


async def _open_authenticated_adapter(
    config: PluginConfig, preferred_slot: str = ""
) -> tuple[LegalDocsUiAdapter, str]:
    errors: List[Dict[str, str]] = []
    accounts = config.configured_accounts(preferred_slot)
    for account in accounts:
        adapter = LegalDocsUiAdapter(account)
        await adapter.__aenter__()
        try:
            await adapter.authenticate()
            return adapter, account.account_slot
        except LegalDocsUiError as exc:
            await adapter.__aexit__(None, None, None)
            if exc.code not in ACCOUNT_FALLBACK_CODES:
                raise
            errors.append(
                {
                    "account_slot": account.account_slot,
                    "code": exc.code,
                    "message": str(exc),
                }
            )
    if not errors:
        raise LegalDocsUiError("credentials_required", "No complete account pair is configured")
    raise _account_failure(errors, has_secondary=len(accounts) > 1)


async def _search(job: Dict[str, Any], config: PluginConfig, store: JobStore) -> Dict[str, Any]:
    request = job["request"]
    spec = QuerySpec(
        query=request["query"],
        document_kind=request["document_kind"],
        limit=request["limit"],
    )
    store.update(
        job["job_id"],
        status="running",
        progress={"stage": "opening_legal_docs", "current": 0, "total": spec.limit},
    )
    account_errors: List[Dict[str, str]] = []
    candidates = []
    search_evidence: Dict[str, Any] = {}
    account_slot = ""
    accounts = config.configured_accounts()
    for account in accounts:
        try:
            async with LegalDocsUiAdapter(account) as adapter:
                candidates = await adapter.search(spec)
                search_evidence = dict(adapter.last_search_evidence)
            account_slot = account.account_slot
            break
        except LegalDocsUiError as exc:
            if exc.code not in ACCOUNT_FALLBACK_CODES:
                raise
            account_errors.append(
                {
                    "account_slot": account.account_slot,
                    "code": exc.code,
                    "message": str(exc),
                }
            )
    if not account_slot:
        if not account_errors:
            raise LegalDocsUiError("credentials_required", "No complete account pair is configured")
        raise _account_failure(account_errors, has_secondary=len(accounts) > 1)
    search_id = "search-" + uuid.uuid4().hex[:14]
    payload = {
        "search_id": search_id,
        "created_at": utc_now(),
        "source": "legal_docs_online",
        "query": spec.to_dict(),
        "account_slot": account_slot,
        "search_evidence": search_evidence,
        "candidates": [candidate.to_dict() for candidate in candidates],
    }
    search_path = store.save_search(payload)
    return {
        "search_id": search_id,
        "candidate_count": len(candidates),
        "account_slot": account_slot,
        "search_evidence": search_evidence,
        "candidates": payload["candidates"],
        "search_file": str(search_path),
    }


async def _collect(job: Dict[str, Any], config: PluginConfig, store: JobStore) -> Dict[str, Any]:
    request = job["request"]
    search = store.read_search(request["search_id"])
    requested_ids = set(request["candidate_ids"])
    output_format = request["output_format"]
    candidates = [
        DocumentCandidate.from_dict(raw)
        for raw in search["candidates"]
        if raw.get("candidate_id") in requested_ids
    ]
    if len(candidates) != len(requested_ids):
        raise PolicyError(
            "candidate_not_found",
            "One or more candidate ids are not part of the saved search",
        )

    output = RunOutput(config, search["query"]["query"])
    catalog = Catalog(config)
    documents: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    zip_inputs: List[Path] = []
    store.update(
        job["job_id"],
        status="running",
        progress={"stage": "collecting", "current": 0, "total": len(candidates)},
    )

    adapter, account_slot = await _open_authenticated_adapter(
        config, str(search.get("account_slot") or "")
    )
    try:
        for index, candidate in enumerate(candidates, start=1):
            existing = catalog.find(
                candidate.source_url, output_format, require_existing_file=True
            )
            if existing:
                documents.append(
                    {
                        "candidate_id": candidate.candidate_id,
                        "title": candidate.title,
                        "document_kind": candidate.document_kind,
                        "source_url": candidate.source_url,
                        "status": "duplicate",
                        "duplicate_of": existing["local_path"],
                        "sha256": existing["sha256"],
                        "output_format": output_format,
                    }
                )
                store.update(
                    job["job_id"],
                    progress={"stage": "collecting", "current": index, "total": len(candidates)},
                )
                continue

            base = output.base_for(candidate, index)
            try:
                raw = await adapter.collect_document(candidate, base, output_format)
                downloaded_path = Path(raw["downloaded_path"]) if raw["downloaded_path"] else None
                if downloaded_path is not None:
                    primary_path = downloaded_path
                elif output_format == "docx":
                    primary_path = output.write_docx(
                        base, raw["title"], raw["source_url"], raw["visible_text"]
                    )
                elif output_format == "markdown":
                    primary_path = output.write_markdown(
                        base, raw["title"], raw["source_url"], raw["visible_text"]
                    )
                else:
                    raise LegalDocsUiError(
                        "pdf_generation_failed", "The requested PDF could not be created"
                    )
                _validate_user_document(primary_path, output_format)
                checksum = sha256_file(primary_path)
                retrieved_at = utc_now()
                profile_fields = infer_profile_fields(
                    raw["title"], raw["visible_text"], candidate.document_kind
                )
                export_method = raw.get("export_method", "visible_text")
                if export_method in {"official_export", "official_docx_to_markdown"}:
                    warnings: List[str] = []
                elif export_method == "rendered_pdf_from_official_docx":
                    warnings = ["official_pdf_export_unavailable_pdf_rendered_from_official_docx"]
                elif output_format == "markdown":
                    warnings = ["markdown_generated_from_visible_text", "possibly_truncated"]
                elif output_format == "docx":
                    warnings = [
                        "official_word_export_unavailable_docx_generated_from_visible_text",
                        "possibly_truncated",
                    ]
                else:
                    warnings = [
                        "official_pdf_export_unavailable_pdf_rendered_from_visible_text",
                        "possibly_truncated",
                    ]
                collected = CollectedDocument(
                    candidate_id=candidate.candidate_id,
                    title=raw["title"],
                    document_kind=candidate.document_kind,
                    source_url=raw["source_url"],
                    retrieved_at=retrieved_at,
                    file=str(primary_path),
                    text_file=(str(primary_path) if output_format == "markdown" else None),
                    sha256=checksum,
                    bytes=primary_path.stat().st_size,
                    warnings=warnings,
                    **profile_fields,
                )
                documents.append(
                    {
                        "status": "collected",
                        "output_format": output_format,
                        "export_method": export_method,
                        **collected.to_dict(),
                    }
                )
                catalog.add(
                    source_url=collected.source_url,
                    sha256=checksum,
                    local_path=str(primary_path),
                    title=collected.title,
                    document_kind=collected.document_kind,
                    retrieved_at=retrieved_at,
                    output_format=output_format,
                )
                zip_inputs.append(primary_path)
            except (LegalDocsUiError, PolicyError) as exc:
                errors.append(
                    {
                        "candidate_id": candidate.candidate_id,
                        "code": getattr(exc, "code", "document_error"),
                        "message": str(exc),
                    }
                )
            store.update(
                job["job_id"],
                progress={"stage": "collecting", "current": index, "total": len(candidates)},
            )
    finally:
        await adapter.__aexit__(None, None, None)

    manifest = {
        "source": "legal_docs_online",
        "retrieved_at": utc_now(),
        "query": search["query"],
        "output_format": output_format,
        "user_requested_collection": True,
        "account_slot": account_slot,
        "documents": documents,
        "errors": errors,
        "summary": {
            "requested": len(candidates),
            "collected": sum(1 for row in documents if row.get("status") == "collected"),
            "duplicates": sum(1 for row in documents if row.get("status") == "duplicate"),
            "failed": len(errors),
        },
    }
    manifest_path = output.write_manifest(manifest)
    zip_inputs.append(manifest_path)
    zip_path = output.build_zip(zip_inputs)
    return {
        "folder": str(output.root),
        "manifest": str(manifest_path),
        "zip": str(zip_path),
        "summary": manifest["summary"],
        "documents": documents,
        "errors": errors,
        "output_format": output_format,
    }


async def _connect(
    job: Dict[str, Any], config: PluginConfig, store: JobStore
) -> Dict[str, Any]:
    store.update(
        job["job_id"],
        status="running",
        progress={"stage": "verifying_connection", "current": 0, "total": 1},
    )
    errors: List[Dict[str, str]] = []
    accounts = config.configured_accounts()
    for account in accounts:
        try:
            async with LegalDocsUiAdapter(account) as adapter:
                observation = await adapter.verify_connection()
            payload = {
                "connector": "legal-docs",
                "status": "connected",
                "verified_at": utc_now(),
                "account_slot": account.account_slot,
                **observation,
            }
            path = store.save_connection(payload)
            return {**payload, "connection_state": str(path)}
        except LegalDocsUiError as exc:
            if exc.code not in ACCOUNT_FALLBACK_CODES:
                raise
            errors.append(
                {
                    "account_slot": account.account_slot,
                    "code": exc.code,
                    "message": str(exc),
                }
            )
    if not errors:
        raise LegalDocsUiError("credentials_required", "No complete account pair is configured")
    raise _account_failure(errors, has_secondary=len(accounts) > 1)


async def run_job(job_id: str, config: PluginConfig = None) -> Dict[str, Any]:
    config = config or PluginConfig.load()
    store = JobStore(config)
    job = store.read(job_id)
    try:
        with SingleRunLock(config):
            if job["operation"] == "connect":
                result = await _connect(job, config, store)
            elif job["operation"] == "search":
                result = await _search(job, config, store)
            elif job["operation"] == "collect":
                result = await _collect(job, config, store)
            else:
                raise PolicyError("invalid_operation", "Unknown job operation")
        if (
            job["operation"] == "collect"
            and result.get("summary", {}).get("requested", 0)
            and not (
                result.get("summary", {}).get("collected", 0)
                or result.get("summary", {}).get("duplicates", 0)
            )
        ):
            return store.update(
                job_id,
                status="failed",
                progress={"stage": "failed", "current": 0, "total": 0},
                result=result,
                error={
                    "code": "collection_failed",
                    "message": "No requested document was collected",
                },
            )
        return store.update(
            job_id,
            status="succeeded",
            progress={"stage": "done", "current": 1, "total": 1},
            result=result,
            error=None,
        )
    except Exception as exc:
        code = getattr(exc, "code", "worker_error")
        store.update(
            job_id,
            status="failed",
            progress={"stage": "failed", "current": 0, "total": 0},
            error={"code": code, "message": str(exc)},
        )
        raise
