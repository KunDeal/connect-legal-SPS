"""Run output, manifests, ZIP packaging and cross-run deduplication."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from .config import PluginConfig
from .models import DocumentCandidate
from .policy import canonical_document_url, ensure_within

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def append_ext(base: Path, suffix: str) -> Path:
    """Append a file extension without truncating dots inside the stem."""
    ext = suffix if suffix.startswith(".") else "." + suffix
    return base.parent / (base.name + ext)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def safe_name(value: str, limit: int = 100, max_bytes: int = 160) -> str:
    cleaned = re.sub(r"[<>:\"/\\|?*\x00-\x1f]+", "_", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    cleaned = _truncate_utf8(cleaned[:limit], max_bytes).rstrip(" ._")
    if not cleaned:
        return "document"
    if cleaned.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        cleaned = "_" + cleaned
    return cleaned


def query_slug(value: str, limit: int = 48) -> str:
    slug = safe_name(value.lower(), limit=limit, max_bytes=90).replace(" ", "_")
    return re.sub(r"_+", "_", slug)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_json(path: Path, payload: Dict[str, Any]) -> None:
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


class Catalog:
    def __init__(self, config: PluginConfig):
        config.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = config.state_dir / "catalog.sqlite3"
        with contextlib.closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA busy_timeout = 20000")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    source_url TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    title TEXT NOT NULL,
                    document_kind TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL,
                    output_format TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (source_url, output_format)
                )
                """
            )
            info = connection.execute("PRAGMA table_info(documents)").fetchall()
            columns = {row[1] for row in info}
            if "output_format" not in columns:
                connection.execute(
                    "ALTER TABLE documents ADD COLUMN output_format TEXT NOT NULL DEFAULT ''"
                )
                info = connection.execute("PRAGMA table_info(documents)").fetchall()
            connection.execute(
                "UPDATE documents SET output_format = CASE "
                "WHEN lower(local_path) LIKE '%.pdf' THEN 'pdf' "
                "WHEN lower(local_path) LIKE '%.md' THEN 'markdown' "
                "WHEN lower(local_path) LIKE '%.doc' OR lower(local_path) LIKE '%.docx' "
                "OR lower(local_path) LIKE '%.rtf' THEN 'docx' ELSE COALESCE(output_format, '') END "
                "WHERE output_format IS NULL OR output_format = ''"
            )
            pk_cols = [row[1] for row in sorted(info, key=lambda r: r[5]) if row[5] > 0]
            if pk_cols != ["source_url", "output_format"]:
                connection.execute("DROP TABLE IF EXISTS documents_v2")
                connection.execute(
                    """
                    CREATE TABLE documents_v2 (
                        source_url TEXT NOT NULL,
                        sha256 TEXT NOT NULL,
                        local_path TEXT NOT NULL,
                        title TEXT NOT NULL,
                        document_kind TEXT NOT NULL,
                        retrieved_at TEXT NOT NULL,
                        output_format TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY (source_url, output_format)
                    )
                    """
                )
                connection.execute(
                    "INSERT OR REPLACE INTO documents_v2 "
                    "(source_url, sha256, local_path, title, document_kind, retrieved_at, output_format) "
                    "SELECT source_url, sha256, local_path, title, document_kind, retrieved_at, "
                    "COALESCE(output_format, '') FROM documents"
                )
                connection.execute("DROP TABLE documents")
                connection.execute("ALTER TABLE documents_v2 RENAME TO documents")
            rows = connection.execute(
                "SELECT source_url, sha256, local_path, title, document_kind, retrieved_at, output_format "
                "FROM documents"
            ).fetchall()
            for row in rows:
                stable_url = canonical_document_url(row[0]) or row[0]
                if stable_url == row[0]:
                    continue
                connection.execute(
                    "INSERT OR IGNORE INTO documents "
                    "(source_url, sha256, local_path, title, document_kind, retrieved_at, output_format) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (stable_url, *row[1:]),
                )
                connection.execute(
                    "DELETE FROM documents WHERE source_url = ? AND output_format = ?",
                    (row[0], row[6]),
                )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.path), timeout=20)

    def find(
        self,
        source_url: str,
        output_format: str = "",
        *,
        require_existing_file: bool = False,
    ) -> Optional[Dict[str, str]]:
        source_url = canonical_document_url(source_url) or source_url
        with contextlib.closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT source_url, sha256, local_path, title, document_kind, retrieved_at, output_format "
                "FROM documents WHERE source_url = ?"
                + (" AND output_format = ?" if output_format else ""),
                (source_url, output_format) if output_format else (source_url,),
            ).fetchone()
        if not row:
            return None
        keys = (
            "source_url",
            "sha256",
            "local_path",
            "title",
            "document_kind",
            "retrieved_at",
            "output_format",
        )
        record = dict(zip(keys, row))
        if require_existing_file:
            try:
                local = Path(record["local_path"])
                if not local.is_file() or local.stat().st_size == 0:
                    return None
            except OSError:
                return None
        return record

    def add(
        self,
        source_url: str,
        sha256: str,
        local_path: str,
        title: str,
        document_kind: str,
        retrieved_at: str,
        output_format: str = "",
    ) -> Optional[Dict[str, str]]:
        source_url = canonical_document_url(source_url) or source_url
        fmt = output_format or ""
        with contextlib.closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT OR REPLACE INTO documents "
                "(source_url, sha256, local_path, title, document_kind, retrieved_at, output_format) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    source_url,
                    sha256,
                    local_path,
                    title,
                    document_kind,
                    retrieved_at,
                    fmt,
                ),
            )
        return self.find(source_url, fmt)


class RunOutput:
    def __init__(self, config: PluginConfig, query: str):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        config.output_dir.mkdir(parents=True, exist_ok=True)
        folder = config.output_dir / (stamp + "_" + query_slug(query))
        suffix = 1
        while folder.exists():
            suffix += 1
            folder = config.output_dir / (
                stamp + "_" + query_slug(query) + "_" + str(suffix)
            )
        folder.mkdir(parents=True, mode=0o700)
        self.root = ensure_within(config.output_dir, folder)

    def base_for(self, candidate: DocumentCandidate, index: int) -> Path:
        win_budget = max(32, 240 - len(str(self.root))) if os.name == "nt" else 100
        char_limit = min(100, win_budget)
        clean_title = safe_name(candidate.title, limit=char_limit, max_bytes=150)
        if len(clean_title) < len(re.sub(r"\s+", " ", candidate.title or "").strip()):
            short_id = (candidate.candidate_id or "")[:6]
            if short_id:
                clean_title = safe_name(clean_title, limit=max(16, char_limit - 7), max_bytes=140)
                clean_title = f"{clean_title}_{short_id}"
        label = "{0:02d}_{1}".format(index, clean_title)
        return ensure_within(self.root, self.root / label)

    def _atomic_write_text(self, target: Path, content: str) -> Path:
        fd, raw_tmp = tempfile.mkstemp(
            prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
        )
        tmp = Path(raw_tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
            os.replace(str(tmp), str(target))
        finally:
            if tmp.exists():
                tmp.unlink()
        return target

    def write_text(self, base: Path, text: str) -> Path:
        path = ensure_within(self.root, append_ext(base, ".txt"))
        return self._atomic_write_text(path, text)

    def write_markdown(self, base: Path, title: str, source_url: str, text: str) -> Path:
        path = ensure_within(self.root, append_ext(base, ".md"))
        content = "# {0}\n\nИсточник: {1}\n\n{2}\n".format(
            title.strip(), source_url.strip(), text.strip()
        )
        return self._atomic_write_text(path, content)

    def write_docx(self, base: Path, title: str, source_url: str, text: str) -> Path:
        from docx import Document

        path = ensure_within(self.root, append_ext(base, ".docx"))
        document = Document()
        document.add_heading(title.strip(), level=1)
        document.add_paragraph("Источник: " + source_url.strip())
        for paragraph in text.splitlines():
            document.add_paragraph(paragraph)
        fd, raw_tmp = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        os.close(fd)
        tmp = Path(raw_tmp)
        try:
            document.save(str(tmp))
            os.replace(str(tmp), str(path))
        finally:
            if tmp.exists():
                tmp.unlink()
        return path

    def write_manifest(self, payload: Dict[str, Any]) -> Path:
        path = ensure_within(self.root, self.root / "manifest.json")
        atomic_json(path, payload)
        return path

    def build_zip(self, include_paths: Iterable[Path]) -> Path:
        zip_path = ensure_within(self.root, self.root / "legal_documents.zip")
        seen = set()
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for raw_path in include_paths:
                path = Path(raw_path).resolve()
                if not path.exists() or path == zip_path or path in seen:
                    continue
                if self.root not in path.parents:
                    continue
                seen.add(path)
                archive.write(path, arcname=str(path.relative_to(self.root)))
        return zip_path
