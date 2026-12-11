"""Fail-closed authorization, scope and input policy."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import PluginConfig

ALLOWED_KINDS = {"regulation", "court_decision", "article", "both"}
ALLOWED_OUTPUT_FORMATS = {"docx", "pdf", "markdown"}

SENSITIVE_QUERY_KEYS = {
    "access_token",
    "auth",
    "authorization",
    "key",
    "password",
    "session",
    "sessionid",
    "sid",
    "token",
}
JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{5,80}$")
CANDIDATE_ID_RE = re.compile(r"^[a-f0-9]{12,64}$")


class PolicyError(RuntimeError):
    """Raised when a requested operation is outside the plugin policy."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def require_live_authorization(config: PluginConfig) -> None:
    """Backward-compatible no-op; user-provided account access is sufficient.

    Older packages imposed a second local permission flag that was unrelated to
    LegalDocs authentication and blocked first-time users with valid
    subscriptions.  The optional metadata fields remain readable for existing
    installations, but normal connection no longer depends on them.
    """
    return None


def validate_query(value: object) -> str:
    query = str(value or "").strip()
    if not query:
        raise PolicyError("invalid_query", "Search query is required")
    if len(query) > 500:
        raise PolicyError("invalid_query", "Search query must be 500 characters or fewer")
    if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in query):
        raise PolicyError("invalid_query", "Search query contains control characters")
    return re.sub(r"\s+", " ", query)


def validate_kind(value: object) -> str:
    kind = str(value or "both").strip().lower()
    if kind not in ALLOWED_KINDS:
        raise PolicyError(
            "invalid_document_kind",
            "document_kind must be regulation, court_decision, article, or both",
        )
    return kind


def validate_limit(value: object, configured_max: int) -> int:
    try:
        limit = int(value)
    except (TypeError, ValueError):
        raise PolicyError("invalid_limit", "limit must be an integer")
    if limit < 1 or limit > min(configured_max, 10):
        raise PolicyError(
            "invalid_limit",
            "limit must be between 1 and {0}".format(min(configured_max, 10)),
        )
    return limit


def validate_output_format(value: object) -> str:
    output_format = str(value or "").strip().lower()
    if output_format not in ALLOWED_OUTPUT_FORMATS:
        raise PolicyError(
            "output_format_required",
            "Ask the user to choose docx, pdf, or markdown before collecting files",
        )
    return output_format


def validate_job_id(value: object) -> str:
    job_id = str(value or "").strip().lower()
    if not JOB_ID_RE.fullmatch(job_id):
        raise PolicyError("invalid_job_id", "Invalid job id")
    return job_id


def validate_candidate_ids(values: object, configured_max: int) -> List[str]:
    if not isinstance(values, list) or not values:
        raise PolicyError("invalid_candidate_ids", "candidate_ids must be a non-empty list")
    result: List[str] = []
    for raw in values:
        candidate_id = str(raw or "").strip().lower()
        if not CANDIDATE_ID_RE.fullmatch(candidate_id):
            raise PolicyError("invalid_candidate_ids", "Invalid candidate id")
        if candidate_id not in result:
            result.append(candidate_id)
    if len(result) > min(configured_max, 10):
        raise PolicyError(
            "invalid_candidate_ids",
            "No more than {0} candidate ids are allowed".format(min(configured_max, 10)),
        )
    return result


def _allowed_hosts() -> tuple[str, ...]:
    """Load the explicit or safely derived host allowlist fail-closed."""
    return PluginConfig.load().allowed_hosts


def is_allowed_legal_docs_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    hosts = _allowed_hosts()
    if parsed.scheme != "https" or not hosts:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in hosts)


def sanitize_source_url(url: str) -> str:
    if not is_allowed_legal_docs_url(url):
        return ""
    parsed = urlsplit(url)
    safe_query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in SENSITIVE_QUERY_KEYS
    ]
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(safe_query), "")
    )


def canonical_document_url(url: str) -> str:
    """Return a stable identity URL for LegalDocs document deduplication."""
    safe = sanitize_source_url(url)
    if not safe:
        return ""
    parsed = urlsplit(safe)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if query.get("req") == "doc" and query.get("base") and query.get("n"):
        stable_query = urlencode(
            [("req", "doc"), ("base", query["base"]), ("n", query["n"])]
        )
        return urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, stable_query, "")
        )
    return safe


def ensure_within(root: Path, candidate: Path) -> Path:
    resolved_root = root.resolve()
    resolved_candidate = candidate.resolve()
    if resolved_candidate != resolved_root and resolved_root not in resolved_candidate.parents:
        raise PolicyError("unsafe_path", "Path escapes the plugin-owned directory")
    return resolved_candidate


def redact_mapping(data: dict, secret_keys: Iterable[str] = ()) -> dict:
    secrets = {key.lower() for key in secret_keys} | SENSITIVE_QUERY_KEYS | {"login"}
    redacted = {}
    for key, value in data.items():
        redacted[key] = "[REDACTED]" if str(key).lower() in secrets and value else value
    return redacted
