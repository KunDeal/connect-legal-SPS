"""Normalized source-independent document models."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

COURT_PATTERNS = re.compile(
    r"\b(решени[ея]|постановлени[ея]|определени[ея]|приговор|судебн|дел[оу]\s*№)",
    re.IGNORECASE,
)
REGULATION_PATTERNS = re.compile(
    r"\b(конституци(?:я|и)|федеральн(?:ый|ого)\s+закон|"
    r"закон\s+(?:рф|российской)|кодекс|указ\s+"
    r"президент|приказ|постановление\s+(?:правительства|пленума)|распоряжение|нормативн)\b",
    re.IGNORECASE,
)
GOVERNMENT_REGULATION_RE = re.compile(
    r"(?:^\s*[\"«]?(?:федеральн(?:ый|ого)\s+закон|закон\s+(?:рф|российской)|"
    r"указ\s+президент|приказ|распоряжение|конституци(?:я|и))|"
    r"\bпостановлени[ея]\s+правительства\b)",
    re.IGNORECASE,
)
ARTICLE_PREFIXES = re.compile(
    r"^[\s\"«]*(статья|комментарий|интервью|публикация|мнение)\s*[:.]",
    re.IGNORECASE,
)
ARTICLE_MARKERS = re.compile(
    r"\b(комментари(?:й|и|я|ев)|постатейн(?:ый|ого|ая|ое)|"
    r"научно-практический\s+комментарий|авторск(?:ий|ого|ая|ое)\s+материал|"
    r"интервью)\b",
    re.IGNORECASE,
)
UNSUPPORTED_SECONDARY_PREFIXES = re.compile(
    r"^[\s\"«]*(консультация|вопрос|готовое\s+решение|путеводитель|"
    r"перспективы\s+и\s+риски(?:\s+спор(?:а|ов))?|ситуация|типовая\s+ситуация|"
    r"форма|корреспонденция\s+счетов)\s*[:.]",
    re.IGNORECASE,
)
CASE_NUMBER_RE = re.compile(
    r"(?:дел[оу]\s*)?(?:№+|(?<![\wА-Яа-яЁё])N(?:[оo°º]?\.?)?)\s*"
    r"([А-Яа-яA-Za-z0-9-]+/[0-9-]+(?:-[А-Яа-яA-Za-z0-9]+)?)"
)
DATE_RE = re.compile(r"\b([0-3]?\d[./-][01]?\d[./-](?:19|20)\d{2})\b")
ACT_NUMBER_RE = re.compile(
    r"(?:№+|(?<![\wА-Яа-яЁё])N(?:[оo°º]?\.?)?)\s*([0-9]+[А-Яа-яA-Za-z0-9./()-]*)"
)
ARTICLE_CITATION_RE = re.compile(
    r"\((?P<authors>[^()\n]{3,250})\)\s*"
    r"\(\s*[\"«](?P<publication>[^\"»\n]{2,250})[\"»]\s*,\s*"
    r"(?P<year>(?:19|20)\d{2})\b",
    re.IGNORECASE,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def classify_document(text: str) -> str:
    normalized = normalize_space(text)
    if (
        ARTICLE_PREFIXES.search(normalized)
        or ARTICLE_MARKERS.search(normalized)
        or ARTICLE_CITATION_RE.search(normalized)
    ):
        return "article"
    if UNSUPPORTED_SECONDARY_PREFIXES.search(normalized):
        return "other"
    if GOVERNMENT_REGULATION_RE.search(normalized):
        return "regulation"
    court = bool(COURT_PATTERNS.search(normalized))
    regulation = bool(REGULATION_PATTERNS.search(normalized))
    if court and not regulation:
        return "court_decision"
    if regulation and not court:
        return "regulation"
    if court:
        return "court_decision"
    return "other"


def stable_candidate_id(source_url: str, title: str) -> str:
    raw = (source_url.strip() + "\n" + normalize_space(title)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:20]


@dataclass
class QuerySpec:
    query: str
    document_kind: str
    limit: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DocumentCandidate:
    candidate_id: str
    title: str
    snippet: str
    document_kind: str
    source_url: str
    page_number: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Dict[str, Any]) -> "DocumentCandidate":
        return cls(**value)


@dataclass
class CollectedDocument:
    candidate_id: str
    title: str
    document_kind: str
    source_url: str
    retrieved_at: str
    file: str
    text_file: Optional[str]
    sha256: str
    bytes: int
    duplicate_of: Optional[str] = None
    case_number: Optional[str] = None
    court: Optional[str] = None
    decision_date: Optional[str] = None
    act_type: Optional[str] = None
    act_number: Optional[str] = None
    adoption_date: Optional[str] = None
    authority: Optional[str] = None
    authors: Optional[str] = None
    publication: Optional[str] = None
    publication_year: Optional[str] = None
    metadata_quality: str = "heuristic"
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def infer_profile_fields(title: str, visible_text: str, kind: str) -> Dict[str, Any]:
    header = normalize_space(title)
    sample = normalize_space(title + " " + visible_text[:2500])
    date_match = DATE_RE.search(header) or DATE_RE.search(sample)
    number_match = ACT_NUMBER_RE.search(header) or ACT_NUMBER_RE.search(sample)
    fields: Dict[str, Any] = {}
    if kind == "court_decision":
        case_match = CASE_NUMBER_RE.search(header) or CASE_NUMBER_RE.search(sample)
        fields.update(
            case_number=case_match.group(1) if case_match else None,
            decision_date=date_match.group(1) if date_match else None,
            act_type=(COURT_PATTERNS.search(title).group(1) if COURT_PATTERNS.search(title) else None),
            court=None,
        )
    elif kind == "regulation":
        fields.update(
            act_number=number_match.group(1) if number_match else None,
            adoption_date=date_match.group(1) if date_match else None,
            authority=None,
        )
    elif kind == "article":
        citation_match = ARTICLE_CITATION_RE.search(sample)
        fields.update(
            authors=(
                normalize_space(citation_match.group("authors"))
                if citation_match
                else None
            ),
            publication=(
                normalize_space(citation_match.group("publication"))
                if citation_match
                else None
            ),
            publication_year=(citation_match.group("year") if citation_match else None),
        )
    return fields
