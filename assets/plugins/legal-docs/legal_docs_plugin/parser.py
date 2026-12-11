"""Conservative extraction of legal-document candidates from rendered HTML."""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Dict, Iterable, List
from urllib.parse import parse_qs, urljoin, urlsplit

from .models import (
    DocumentCandidate,
    classify_document,
    normalize_space,
    stable_candidate_id,
)
from .policy import is_allowed_legal_docs_url, sanitize_source_url


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Dict[str, str]] = []
        self._href = ""
        self._parts: List[str] = []
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: List[tuple]) -> None:
        if tag.lower() == "a" and not self._href:
            values = dict(attrs)
            self._href = values.get("href", "")
            self._parts = [values.get("aria-label", ""), values.get("title", "")]
            self._depth = 1
        elif self._href:
            self._depth += 1

    def handle_endtag(self, tag: str) -> None:
        if not self._href:
            return
        self._depth -= 1
        if tag.lower() == "a" or self._depth <= 0:
            self.links.append({"href": self._href, "text": normalize_space(" ".join(self._parts))})
            self._href = ""
            self._parts = []
            self._depth = 0

    def handle_data(self, data: str) -> None:
        if self._href:
            self._parts.append(data)


def candidates_from_records(
    records: Iterable[Dict[str, str]],
    base_url: str,
    requested_kind: str,
    page_number: int = 1,
) -> List[DocumentCandidate]:
    candidates: List[DocumentCandidate] = []
    seen = set()
    for record in records:
        title = normalize_space(record.get("text", ""))
        raw_href = record.get("href", "").strip()
        if len(title) < 12 or not raw_href or raw_href.lower().startswith("javascript:"):
            continue
        absolute = sanitize_source_url(urljoin(base_url, raw_href))
        if not absolute or not is_allowed_legal_docs_url(absolute):
            continue
        # Result snippets contain citations and internal document anchors.
        # Classify the actual link title only, otherwise a phrase such as
        # "часть шестая статьи 193" inherits the surrounding act's type.
        kind = classify_document(title)
        if kind == "other":
            continue
        # "both" intentionally means primary law plus court decisions.  Articles
        # are an explicit opt-in kind so adding them cannot change existing
        # research results.
        if requested_kind == "both" and kind not in {"regulation", "court_decision"}:
            continue
        if requested_kind != "both" and kind != requested_kind:
            continue
        parsed = urlsplit(absolute)
        query = parse_qs(parsed.query)
        if query.get("req", [""])[0] == "doc" and query.get("n"):
            document_key = "|".join(
                (
                    parsed.netloc.lower(),
                    query.get("base", [""])[0].upper(),
                    query["n"][0],
                )
            )
        else:
            document_key = absolute
        if document_key in seen:
            continue
        seen.add(document_key)
        candidate_id = stable_candidate_id(document_key, "")
        candidates.append(
            DocumentCandidate(
                candidate_id=candidate_id,
                title=title[:500],
                snippet=normalize_space(record.get("snippet", ""))[:1200],
                document_kind=kind,
                source_url=absolute,
                page_number=page_number,
            )
        )
    return candidates


def candidates_from_html(
    html: str,
    base_url: str,
    requested_kind: str = "both",
    page_number: int = 1,
) -> List[DocumentCandidate]:
    parser = _AnchorParser()
    parser.feed(html)
    return candidates_from_records(parser.links, base_url, requested_kind, page_number)
