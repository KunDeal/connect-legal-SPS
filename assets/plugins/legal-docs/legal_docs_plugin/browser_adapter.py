"""Playwright UI adapter for an authorized online legal-reference account.

The adapter drives the ordinary rendered UI of a standard Playwright Chromium
with persistent cookies and throttling. It does not mask the browser
fingerprint and never bypasses browser checks or CAPTCHA: when the service
shows such a check, the job stops and the user is told to work manually.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .browser_runtime import playwright_proxy_settings
from .config import PluginConfig, is_truthy
from .models import DocumentCandidate, QuerySpec
from .parser import candidates_from_records
from .policy import is_allowed_legal_docs_url, sanitize_source_url
from .store import append_ext, safe_name

WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MAX_DOCX_XML_BYTES = 50 * 1024 * 1024


def extract_text_from_docx(path: Path) -> str:
    """Extract full plain text from a validated .docx preserving body order."""
    if not path.is_file() or path.stat().st_size == 0 or not zipfile.is_zipfile(path):
        raise ValueError("invalid_docx")
    with zipfile.ZipFile(path) as archive:
        if "word/document.xml" not in archive.namelist():
            raise ValueError("missing_document_xml")
        info = archive.getinfo("word/document.xml")
        if info.file_size > MAX_DOCX_XML_BYTES:
            raise ValueError("docx_xml_too_large")
        xml_bytes = archive.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{WORD_NS}body")
    if body is None:
        return ""

    def paragraph_text(p_elem: ET.Element) -> str:
        parts: List[str] = []
        for node in p_elem.iter():
            tag = node.tag
            if tag == f"{WORD_NS}t" and node.text:
                parts.append(node.text)
            elif tag == f"{WORD_NS}tab":
                parts.append("\t")
            elif tag in (f"{WORD_NS}br", f"{WORD_NS}cr"):
                parts.append("\n")
        text = "".join(parts).replace("\xa0", " ").replace("\xad", "")
        return text.strip()

    lines: List[str] = []
    for child in body:
        if child.tag == f"{WORD_NS}p":
            txt = paragraph_text(child)
            if txt:
                lines.append(txt)
        elif child.tag == f"{WORD_NS}tbl":
            for tr in child.findall(f"{WORD_NS}tr"):
                cells = []
                for tc in tr.findall(f"{WORD_NS}tc"):
                    cell_parts = [
                        paragraph_text(p) for p in tc.findall(f"{WORD_NS}p")
                    ]
                    cell_txt = " ".join(x for x in cell_parts if x)
                    cells.append(cell_txt)
                if any(cells):
                    lines.append(" | ".join(cells))
    return "\n\n".join(lines).strip()

SEARCH_TEXT_RE = re.compile(
    r"(быстр(?:ый|ого)\s+поиск|поиск|найти\s+документ|текст\s+запроса|запрос)",
    re.IGNORECASE,
)
SEARCH_TAB_RE = re.compile(r"^(быстрый\s+поиск|поиск|карточка\s+поиска)$", re.IGNORECASE)
QUICK_SEARCH_TAB_RE = re.compile(r"^\s*быстрый\s+поиск\s*$", re.IGNORECASE)
SEARCH_SUBMIT_RE = re.compile(r"^\s*найти\s*$", re.IGNORECASE)
SEARCH_CATEGORY = {
    "regulation": re.compile(r"^\s*законодательство\s*$", re.IGNORECASE),
    "court_decision": re.compile(r"^\s*судебная\s+практика\s*$", re.IGNORECASE),
    "both": re.compile(r"^\s*все\s*$", re.IGNORECASE),
}
NEXT_RE = re.compile(r"(следующ|далее|впер[её]д|next)", re.IGNORECASE)
ALL_RESULTS_RE = re.compile(r"^\s*все\s+результаты\s+поиска\s*$", re.IGNORECASE)
DIRECT_EXPORT_RE = re.compile(
    r"(экспорт.*(?:word|docx)|сохранить.*(?:word|docx)|скачать.*(?:word|docx)|ms\s*word)",
    re.IGNORECASE,
)
EXPORT_MENU_RE = re.compile(r"^(экспорт|сохранить|скачать)$", re.IGNORECASE)
WORD_OPTION_RE = re.compile(r"(word|docx|rtf)", re.IGNORECASE)
PDF_OPTION_RE = re.compile(r"(?:^|\b)pdf(?:\b|$)", re.IGNORECASE)
COURT_RESULT_BRANCHES = [
    re.compile(r"^\s*решения\s+высших\s+судов(?:\s*\d+)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*суды\s+общей\s+юрисдикции(?:\s*[≥>]?[\d\s]+)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*арбитражные\s+суды(?:\s*[≥>]?[\d\s]+)?\s*$", re.IGNORECASE),
    re.compile(
        r"^\s*суд\s+по\s+интеллектуальным\s+правам(?:\s*[≥>]?[\d\s]+)?\s*$",
        re.IGNORECASE,
    ),
]
COURT_SECTION_RE = re.compile(r"^\s*судебная\s+практика\s*[≥>]?[\d\s]+$", re.IGNORECASE)
ARTICLE_RESULT_BRANCHES = [
    re.compile(
        r"^\s*комментарии\s+законодательства(?:\s*[≥>]?[\d\s]+)?\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*юридическая\s+пресса(?:\s*[≥>]?[\d\s]+)?\s*$", re.IGNORECASE),
    re.compile(r"^\s*статьи(?:\s*[≥>]?[\d\s]+)?\s*$", re.IGNORECASE),
]
ARTICLE_SECTION_RE = re.compile(
    r"^\s*комментарии\s+законодательства(?:\s*[≥>]?[\d\s]+)?\s*$", re.IGNORECASE
)
ARTICLE_LEAF_BRANCHES = [
    re.compile(r"^\s*юридическая\s+пресса(?:\s*[≥>]?[\d\s]+)?\s*$", re.IGNORECASE),
    re.compile(
        r"^\s*постатейные\s+комментарии(?:\s+и\s+книги)?(?:\s*[≥>]?[\d\s]+)?\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*статьи(?:\s*[≥>]?[\d\s]+)?\s*$", re.IGNORECASE),
]
ACCOUNT_IN_USE_RE = re.compile(
    r"(уч[её]тная\s+запись\s+занята|уч[её]тная\s+запись\s+уже\s+используется|"
    r"пользователь\s+уже\s+работает)",
    re.IGNORECASE,
)
ACCESS_RESTRICTED_RE = re.compile(r"\bограничение\s+доступа\b", re.IGNORECASE)
CAPTCHA_RE = re.compile(r"\b(captcha|капч[аи]|я\s+не\s+робот)\b", re.IGNORECASE)
BROWSER_CHECK_RE = re.compile(
    r"(checking\s+your\s+browser|"
    r"провер(?:яем|ка)\s+(?:ваш\s+)?браузер)",
    re.IGNORECASE,
)
INVALID_CREDENTIALS_RE = re.compile(
    r"(неверно\s+указаны\s+данные\s+для\s+входа|"
    r"неверн(?:ый|ые)\s+(?:логин|данные)|неверн(?:ый|ые)\s+парол)",
    re.IGNORECASE,
)
SEARCH_PROGRESS_RE = re.compile(r"\bпоиск\s+документ(?:а|ов)?\s*\.{0,3}", re.IGNORECASE)
EMPTY_RESULTS_RE = re.compile(
    r"(?:список\s+не\s+содержит\s+документов|документы\s+не\s+найдены)",
    re.IGNORECASE,
)
SEARCH_REMAINING_SECTIONS_RE = re.compile(
    r"^\s*искать\s+по\s+оставшимся\s+разделам\s*$",
    re.IGNORECASE,
)
LOGOUT_RE = re.compile(r"^\s*(?:выйти|выход|сменить\s+пользователя)\s*$", re.IGNORECASE)


def detect_access_restriction(text: str) -> Optional[Tuple[str, str]]:
    """Map rendered access-control notices to stable, actionable error codes."""
    if ACCOUNT_IN_USE_RE.search(text or ""):
        return (
            "account_in_use",
            "The LegalDocs account is active in another session (another device, browser tab,"
            " or desktop app). Click Logout in that session, wait 1-2 minutes, and retry.",
        )
    if INVALID_CREDENTIALS_RE.search(text or ""):
        return (
            "login_failed",
            "LegalDocs rejected the configured account credentials",
        )
    if CAPTCHA_RE.search(text or ""):
        return (
            "captcha_required",
            "LegalDocs requires an interactive CAPTCHA; complete it manually",
        )
    if BROWSER_CHECK_RE.search(text or ""):
        return (
            "anti_bot_gate",
            "The service displayed a browser check; the plugin does not bypass it",
        )
    if ACCESS_RESTRICTED_RE.search(text or ""):
        return (
            "access_restricted",
            "LegalDocs displayed an access restriction; manual review is required",
        )
    return None


class LegalDocsUiError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class LegalDocsUiAdapter:
    def __init__(self, config: PluginConfig):
        self.config = config
        self._playwright = None
        self.context = None
        self.page = None
        self._last_action = 0.0
        self.last_search_evidence: Dict[str, Any] = {}

    async def __aenter__(self) -> "LegalDocsUiAdapter":
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise LegalDocsUiError(
                "not_installed", "Playwright is not installed"
            ) from exc

        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = await async_playwright().start()
        launch_args = ["--disable-crash-reporter", "--disable-breakpad"]
        if is_truthy(os.environ.get("LEGAL_DOCS_NO_SANDBOX", "")):
            launch_args.append("--no-sandbox")
        launch_options: Dict[str, Any] = {
            "user_data_dir": str(self.config.profile_dir),
            "headless": self.config.headless,
            "locale": "ru-RU",
            "accept_downloads": True,
            "args": launch_args,
        }
        proxy = playwright_proxy_settings()
        if proxy:
            launch_options["proxy"] = proxy
        self.context = await self._playwright.chromium.launch_persistent_context(
            **launch_options,
        )
        self.page = self.context.pages[-1] if self.context.pages else await self.context.new_page()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        try:
            if self.context:
                # LegalDocs licenses are single-session. Closing Chromium
                # without using the visible logout control can leave the account
                # occupied server-side and make the next clean profile fail with
                # ``account_in_use``.
                try:
                    await self._logout()
                except Exception:
                    # Cleanup must never hide the search/collection result.
                    pass
                await self.context.close()
        finally:
            if self._playwright:
                await self._playwright.stop()

    async def _logout(self) -> bool:
        async def find_control() -> Optional[Any]:
            pages = [page for page in self.context.pages if not page.is_closed()]
            for page in reversed(pages):
                for frame in page.frames:
                    control = await self._visible(
                        [
                            frame.get_by_role("link", name=LOGOUT_RE),
                            frame.get_by_role("button", name=LOGOUT_RE),
                        ]
                    )
                    if control is not None:
                        return control
            return None

        logout = await find_control()
        if logout is None:
            # The current LegalDocs toolbar hides "Сменить пользователя"
            # behind an icon-only account menu.
            pages = [page for page in self.context.pages if not page.is_closed()]
            for page in reversed(pages):
                menu_opened = False
                for frame in page.frames:
                    icons = frame.locator(".icon.topToolbarUser-24")
                    for index in range(min(await icons.count(), 5)):
                        icon = icons.nth(index)
                        if await icon.is_visible():
                            await icon.locator("xpath=..").click(timeout=5_000)
                            await page.wait_for_timeout(350)
                            menu_opened = True
                            break
                    if menu_opened:
                        break
                if menu_opened:
                    break
            logout = await find_control()
        if logout is None:
            return False
        await self._throttle()
        await logout.click(timeout=5_000)
        page = await self._active_page()
        await page.wait_for_timeout(900)
        return True

    async def _throttle(self) -> None:
        remaining = self.config.min_interval_seconds - (time.monotonic() - self._last_action)
        if remaining > 0:
            await asyncio.sleep(remaining)
        self._last_action = time.monotonic()

    async def _active_page(self):
        pages = [page for page in self.context.pages if not page.is_closed()]
        for page in reversed(pages):
            if "Авторизация" not in (await page.title()).strip():
                self.page = page
                return page
        self.page = pages[-1] if pages else await self.context.new_page()
        return self.page

    async def _find_access_restriction(self, page: Any = None) -> Optional[Tuple[str, str]]:
        pages = [page] if page is not None else [
            item for item in self.context.pages if not item.is_closed()
        ]
        for candidate_page in pages:
            for frame in candidate_page.frames:
                if BROWSER_CHECK_RE.search(frame.url or ""):
                    return (
                        "anti_bot_gate",
                        "The service displayed a browser check; the plugin does not bypass it",
                    )
                try:
                    body_text = await frame.locator("body").inner_text(timeout=3_000)
                except Exception:
                    continue
                restriction = detect_access_restriction(body_text)
                if restriction:
                    return restriction
        return None

    async def _raise_for_access_restrictions(self, page: Any = None) -> None:
        restriction = await self._find_access_restriction(page)
        if restriction:
            raise LegalDocsUiError(*restriction)

    async def _wait_out_browser_integrity_gate(
        self, page: Any, timeout_seconds: float = 0.0
    ) -> None:
        """Fail closed as soon as a browser check is shown (no waiting, no bypass)."""
        restriction = await self._find_access_restriction(page)
        if restriction is None:
            return
        if restriction[0] == "anti_bot_gate":
            await self.save_diagnostics("browser-check")
        raise LegalDocsUiError(*restriction)

    async def _wait_for_search_completion(self, timeout_seconds: Optional[float] = None) -> None:
        """Wait for the server-side quick search instead of sampling its progress page.

        LegalDocs first renders a normal page with the text ``Поиск
        документов...`` and only later replaces its body with the result tree.
        ``domcontentloaded`` has already fired by then, so a fixed short sleep can
        mistake that intermediate page for an empty result set.
        """
        effective_timeout = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(self.config.search_timeout_seconds)
        )
        started = time.monotonic()
        deadline = started + effective_timeout
        loading_seen = False
        remaining_clicked = False
        last_frames = 0
        while time.monotonic() < deadline:
            page = await self._active_page()
            await self._raise_for_access_restrictions(page)
            loading = False
            empty_seen = False
            last_frames = len(page.frames)
            for frame in page.frames:
                try:
                    body_text = await frame.locator("body").inner_text(timeout=1_500)
                except Exception:
                    continue
                if SEARCH_PROGRESS_RE.search(body_text):
                    loading = True
                    loading_seen = True
                    break
                if EMPTY_RESULTS_RE.search(body_text):
                    empty_seen = True
            if loading_seen and not loading:
                await page.wait_for_timeout(350)
                return
            # Very fast searches can replace the page before the polling loop
            # observes the progress text. A real document link is sufficient
            # positive evidence that results are ready; the unchanged search
            # form alone is not.
            has_doc_links = False
            try:
                has_doc_links = bool(await page.locator('a[href*="req=doc"]').count())
            except Exception:
                has_doc_links = False
            if has_doc_links:
                await page.wait_for_timeout(350)
                return
            if not loading and empty_seen:
                if not remaining_clicked:
                    remaining_btn = None
                    for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
                        remaining_btn = await self._visible(
                            [
                                frame.get_by_role("link", name=SEARCH_REMAINING_SECTIONS_RE),
                                frame.get_by_role("button", name=SEARCH_REMAINING_SECTIONS_RE),
                                frame.get_by_text(SEARCH_REMAINING_SECTIONS_RE),
                            ]
                        )
                        if remaining_btn is not None:
                            break
                    if remaining_btn is not None:
                        remaining_clicked = True
                        loading_seen = False
                        await self._throttle()
                        await remaining_btn.click(timeout=5_000)
                        await page.wait_for_timeout(700)
                        continue
                await page.wait_for_timeout(350)
                return
            await asyncio.sleep(0.5)
        elapsed = round(time.monotonic() - started, 1)
        await self.save_diagnostics("search-timeout")
        raise LegalDocsUiError(
            "search_timeout",
            "LegalDocs did not finish the server-side document search within"
            " {0:.0f}s (elapsed={1}s, loading_seen={2}, frames={3})."
            " Try narrowing or simplifying the query.".format(
                effective_timeout, elapsed, loading_seen, last_frames
            ),
        )

    async def authenticate(self) -> Dict[str, Any]:
        await self._throttle()
        if not self.config.login_url:
            raise LegalDocsUiError(
                "not_configured",
                "LegalDocs login URL is not set: configure LEGAL_DOCS_LOGIN_URL in the local .env",
            )
        await self.page.goto(self.config.login_url, wait_until="domcontentloaded", timeout=30_000)
        await self.page.wait_for_timeout(800)
        await self._wait_out_browser_integrity_gate(self.page)
        await self._raise_for_access_restrictions(self.page)

        login_input = self.page.locator("#loginform-login")
        if await login_input.count() and await login_input.first.is_visible():
            if not self.config.login or not self.config.password:
                raise LegalDocsUiError(
                    "credentials_required",
                    "LegalDocs login and password are not configured in the local .env",
                )
            login_page = self.page
            # A persisted LegalDocs session briefly renders a readonly,
            # prefilled login field while token authentication redirects to
            # The service may redirect to an authorized host during token auth. Do not fight it with fill().
            # Only submit credentials when the form is actually editable.
            if await login_input.first.is_editable():
                await login_input.first.fill(self.config.login)
                password_input = self.page.locator("#loginform-password")
                await password_input.fill(self.config.password)
                consent = self.page.locator("#loginform-confirmTOU")
                if (
                    await consent.count()
                    and await consent.first.is_visible()
                    and not await consent.first.is_checked()
                ):
                    await consent.first.check()
                await self.page.get_by_role(
                    "button", name=re.compile(r"^войти$", re.IGNORECASE)
                ).click()
            authenticated_page = None
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                for candidate_page in reversed(
                    [page for page in self.context.pages if not page.is_closed()]
                ):
                    if not is_allowed_legal_docs_url(candidate_page.url):
                        continue
                    if await candidate_page.locator("#loginform-login").count() == 0:
                        authenticated_page = candidate_page
                        break
                if authenticated_page is not None:
                    break
                await self._raise_for_access_restrictions(login_page)
                await asyncio.sleep(0.5)
            if authenticated_page is None:
                errors = login_page.locator(".form__input-error")
                messages = []
                for index in range(await errors.count()):
                    text = (await errors.nth(index).inner_text()).strip()
                    if text:
                        messages.append(text)
                raise LegalDocsUiError(
                    "login_failed",
                    "LegalDocs did not accept the login" + (
                        ": " + "; ".join(messages[:2]) if messages else ""
                    ),
                )
            self.page = authenticated_page

        await self.page.wait_for_timeout(1200)
        page = await self._active_page()
        await self._raise_for_access_restrictions(page)
        current_url = page.url
        if not is_allowed_legal_docs_url(current_url):
            raise LegalDocsUiError("unexpected_host", "Login redirected outside the configured allowed hosts")
        if await page.locator("#loginform-login").count():
            raise LegalDocsUiError("login_failed", "LegalDocs login form is still visible")
        return {
            "authenticated": True,
            "page_title": (await page.title())[:200],
            "source_url": sanitize_source_url(current_url),
        }

    async def verify_connection(self) -> Dict[str, Any]:
        """Verify login and remember the live search controls without submitting a query."""
        authentication = await self.authenticate()
        found = await self._find_search_box()
        if found is None:
            await self._open_search_surface()
            found = await self._find_search_box()
        if found is None:
            await self.save_diagnostics("connection-search-surface-not-found")
            raise LegalDocsUiError(
                "ui_changed", "LegalDocs search surface was not available after login"
            )
        frame, _search_box = found
        observed_categories: List[str] = []
        for category_id, category_name in SEARCH_CATEGORY.items():
            control = await self._visible(
                [
                    frame.get_by_role("tab", name=category_name),
                    frame.get_by_role("button", name=category_name),
                    frame.get_by_text(category_name, exact=True),
                ]
            )
            if control is not None:
                observed_categories.append(category_id)
        return {
            "authenticated": True,
            "source_url": authentication["source_url"],
            "browser_mode": "headless" if self.config.headless else "visible",
            "observed_controls": ["quick_search", *observed_categories],
        }

    async def _visible(self, locators: Sequence[Any]) -> Optional[Any]:
        for locator in locators:
            try:
                count = min(await locator.count(), 20)
                for index in range(count):
                    candidate = locator.nth(index)
                    if await candidate.is_visible() and await candidate.is_enabled():
                        return candidate
            except Exception:
                continue
        return None

    async def _find_search_box(self) -> Optional[Tuple[Any, Any]]:
        pages = [page for page in self.context.pages if not page.is_closed()]
        for page in reversed(pages):
            frames = [page.main_frame] + [frame for frame in page.frames if frame != page.main_frame]
            for frame in frames:
                locators = [
                    frame.get_by_role("textbox", name=SEARCH_TEXT_RE),
                    frame.get_by_placeholder(SEARCH_TEXT_RE),
                    frame.locator('input[type="search"]'),
                    frame.locator(
                        'input[placeholder*="поиск" i], input[aria-label*="поиск" i], '
                        'textarea[placeholder*="поиск" i], [contenteditable="true"]'
                    ),
                ]
                found = await self._visible(locators)
                if found is not None:
                    element_id = (await found.get_attribute("id")) or ""
                    if element_id in {"loginform-login", "loginform-password"}:
                        continue
                    return frame, found

                # The current LegalDocs quick-search UI exposes an input
                # with a single-space placeholder and no accessible name.  Tie
                # that otherwise-anonymous input to the visible "Найти" button
                # instead of relying on unstable generated classes or ids.
                submit = await self._visible(
                    [
                        frame.get_by_role("button", name=SEARCH_SUBMIT_RE),
                        frame.locator("button").filter(has_text=SEARCH_SUBMIT_RE),
                        frame.locator('input[type="submit"][value="Найти" i]'),
                    ]
                )
                if submit is None:
                    continue
                adjacent_inputs = [
                    submit.locator("xpath=ancestor::form[1]").locator(
                        'input:not([type="hidden"]):not([type="password"]), textarea'
                    ),
                    submit.locator(
                        'xpath=preceding::input[not(@type="hidden") and not(@type="password")][1]'
                    ),
                ]
                found = await self._visible(adjacent_inputs)
                if found is not None:
                    return frame, found
        return None

    async def _open_search_surface(self, *, quick_only: bool = False) -> Optional[str]:
        label_pattern = QUICK_SEARCH_TAB_RE if quick_only else SEARCH_TAB_RE
        for page in reversed([p for p in self.context.pages if not p.is_closed()]):
            for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
                control = await self._visible(
                    [
                        frame.get_by_role("link", name=label_pattern),
                        frame.get_by_role("button", name=label_pattern),
                        frame.get_by_text(label_pattern, exact=True),
                    ]
                )
                if control is not None:
                    try:
                        observed = (await control.inner_text()).strip()
                    except Exception:
                        observed = (await control.get_attribute("aria-label") or "").strip()
                    await self._throttle()
                    await control.click()
                    await page.wait_for_timeout(700)
                    return observed or ("Быстрый поиск" if quick_only else "Поиск")
        return None

    async def _select_search_category(self, frame: Any, document_kind: str) -> Dict[str, Any]:
        category_name = SEARCH_CATEGORY[document_kind]
        control = await self._visible(
            [
                frame.get_by_role("tab", name=category_name),
                frame.get_by_role("button", name=category_name),
                frame.get_by_text(category_name, exact=True),
            ]
        )
        if control is None:
            await self.save_diagnostics("search-category-not-found")
            raise LegalDocsUiError(
                "ui_changed",
                "Could not select the requested LegalDocs search category",
            )
        await self._throttle()
        observed_label = ""
        try:
            observed_label = (await control.inner_text()).strip()
        except Exception:
            observed_label = (await control.get_attribute("aria-label") or "").strip()
        await control.click()
        # The category tab navigates to a card shell first and hydrates the
        # actual fields asynchronously. Sampling it after a fixed short sleep
        # sees only the "Карточка поиска" heading on slower connections.
        started = time.monotonic()
        deadline = started + 30.0
        while time.monotonic() < deadline:
            page = await self._active_page()
            await self._raise_for_access_restrictions(page)
            # Some deployments keep the category as a tab inside quick
            # search (no detailed card). After a short grace period, if the
            # quick-search box is still present and no card fields appeared,
            # continue via the quick-search route instead of timing out.
            if time.monotonic() - started > 4.0 and not await page.locator(
                "span.x-page-card-field-name"
            ).count():
                if await self._find_search_box() is not None:
                    return {
                        "field": "search_category",
                        "requested": document_kind,
                        "observed_label": observed_label,
                        "selection_observed": True,
                        "selection_state": {"route": "quick_search_tab"},
                        "card_fields_observed": [],
                    }
            fields = page.locator("span.x-page-card-field-name")
            if await fields.count():
                field_labels = [
                    (await fields.nth(index).inner_text()).strip()
                    for index in range(min(await fields.count(), 20))
                ]
                observed_after_click = observed_label
                selection_state: Dict[str, str] = {}
                for active_frame in [page.main_frame] + [
                    item for item in page.frames if item != page.main_frame
                ]:
                    active_control = await self._visible(
                        [
                            active_frame.get_by_role("tab", name=category_name),
                            active_frame.get_by_role("button", name=category_name),
                            active_frame.get_by_text(category_name, exact=True),
                        ]
                    )
                    if active_control is None:
                        continue
                    try:
                        observed_after_click = (await active_control.inner_text()).strip()
                    except Exception:
                        pass
                    for attribute in ("aria-selected", "aria-current", "data-state", "class"):
                        value = await active_control.get_attribute(attribute)
                        if value:
                            selection_state[attribute] = value[:300]
                    break
                return {
                    "field": "search_category",
                    "requested": document_kind,
                    "observed_label": observed_after_click or observed_label,
                    "selection_observed": True,
                    "selection_state": selection_state,
                    "card_fields_observed": field_labels,
                }
            await asyncio.sleep(0.5)
        await self.save_diagnostics("search-card-timeout")
        raise LegalDocsUiError(
            "search_card_timeout",
            "LegalDocs did not finish loading the court-practice search card within 30 seconds",
        )

    async def _submit_card_search(self, spec: QuerySpec) -> Optional[Dict[str, Any]]:
        """Fill LegalDocs' custom card widget when category tabs open it."""
        page = await self._active_page()
        field_name = page.locator("span.x-page-card-field-name").filter(
            has_text=re.compile(r"^\s*текст\s+документа\s*$", re.IGNORECASE)
        )
        if not await field_name.count():
            return None

        query_field_label = (await field_name.first.inner_text()).strip()
        row = field_name.first.locator("xpath=ancestor::tr[1]")
        await self._throttle()
        await row.click()

        # The field is a focusable table row, not an input.  One keyboard
        # event opens its modal editor; overwrite the sacrificial character
        # once the real textbox exists.
        await page.keyboard.type("x")
        editor = page.locator('input[type="text"]:visible').first
        try:
            await editor.wait_for(state="visible", timeout=10_000)
        except Exception as exc:
            await self.save_diagnostics("card-query-editor-not-found")
            raise LegalDocsUiError(
                "ui_changed",
                "Could not open the LegalDocs card query editor",
            ) from exc
        await editor.fill(spec.query)
        query_readback = await editor.input_value()
        if query_readback.strip() != spec.query.strip():
            raise LegalDocsUiError(
                "query_not_applied", "LegalDocs card did not retain the requested query"
            )

        find_button = await self._visible(
            [page.locator("button").filter(has_text=SEARCH_SUBMIT_RE)]
        )
        if find_button is None:
            await self.save_diagnostics("card-query-find-not-found")
            raise LegalDocsUiError(
                "ui_changed",
                "Could not find the LegalDocs card-field confirmation button",
            )
        await self._throttle()
        await find_button.click()
        field_readback = ""
        readback_deadline = time.monotonic() + 5.0
        normalized_query = re.sub(r"\s+", " ", spec.query).strip()
        while time.monotonic() < readback_deadline:
            try:
                row_text = re.sub(r"\s+", " ", await row.inner_text()).strip()
            except Exception:
                row_text = ""
            if normalized_query in row_text:
                field_readback = normalized_query
                break
            await asyncio.sleep(0.2)
        if field_readback != normalized_query:
            await self.save_diagnostics("card-query-readback-missing")
            raise LegalDocsUiError(
                "query_not_applied",
                "LegalDocs card did not display the requested query after confirmation",
            )

        submit_locators = [
            page.get_by_role(
                "button",
                name=re.compile(r"^\s*показать\s+список\s+документов\s*$", re.IGNORECASE),
            ),
            page.locator("button.x-page-card-submit-buttons__search"),
        ]
        submit = None
        submit_deadline = time.monotonic() + 20.0
        while time.monotonic() < submit_deadline:
            submit = await self._visible(submit_locators)
            if submit is not None:
                break
            await asyncio.sleep(0.25)
        if submit is None:
            await self.save_diagnostics("card-submit-not-found")
            raise LegalDocsUiError(
                "ui_changed",
                "Could not submit the LegalDocs card search",
            )
        await self._throttle()
        await submit.click()
        return {
            "route": "court_practice_card",
            # Capture this before submit: the card is intentionally detached
            # when LegalDocs navigates to its result list.
            "query_field": query_field_label,
            "query_readback": query_readback,
            "field_readback": field_readback,
            "submitted": True,
        }

    async def _collect_primary_court_results(
        self, spec: QuerySpec
    ) -> List[DocumentCandidate]:
        """Collect primary acts across court branches until the limit is met."""
        page = await self._active_page()
        candidates: List[DocumentCandidate] = []
        seen = set()
        branch_found = False

        async def any_branch_visible(active_page: Any) -> bool:
            for name in COURT_RESULT_BRANCHES:
                if await self._visible(
                    [
                        active_page.get_by_text(name, exact=True),
                        active_page.locator("a, span, div").filter(has_text=name),
                    ]
                ) is not None:
                    return True
            return False

        # Some deployments: quick search first shows a short "most relevant"
        # list; court branches appear only after "Все результаты поиска".
        quick_candidates: List[DocumentCandidate] = []
        if not await any_branch_visible(page):
            try:
                quick_candidates = await self._extract_candidates(
                    spec.document_kind, page_number=1
                )
            except Exception:
                quick_candidates = []
            all_results = await self._visible(
                [
                    page.get_by_role("link", name=ALL_RESULTS_RE),
                    page.get_by_role("button", name=ALL_RESULTS_RE),
                    page.get_by_text(ALL_RESULTS_RE, exact=True),
                ]
            )
            if all_results is not None:
                await self._throttle()
                await all_results.click()
                section_clicked = False
                for _ in range(30):
                    await page.wait_for_timeout(700)
                    page = await self._active_page()
                    if await any_branch_visible(page):
                        break
                    # "Все результаты" lists top-level sections; the court
                    # tree opens only after clicking "Судебная практика N".
                    if not section_clicked:
                        for frame in [page.main_frame] + [
                            f for f in page.frames if f != page.main_frame
                        ]:
                            section = frame.get_by_text(COURT_SECTION_RE)
                            try:
                                if await section.count():
                                    await self._throttle()
                                    await section.first.click()
                                    section_clicked = True
                                    break
                            except Exception:
                                continue
                await self._raise_for_access_restrictions(page)
        quick_quota = min(max(1, spec.limit // 3), 5)
        for candidate in quick_candidates:
            if len(candidates) >= quick_quota:
                break
            if candidate.candidate_id not in seen:
                seen.add(candidate.candidate_id)
                candidates.append(candidate)
        leftovers: List[DocumentCandidate] = []
        branches_total = len(COURT_RESULT_BRANCHES)
        for branch_index, branch_name in enumerate(COURT_RESULT_BRANCHES):
            branches_left = branches_total - branch_index
            branch_quota = max(1, -(-(spec.limit - len(candidates)) // branches_left))
            branch_taken = 0
            control = await self._visible(
                [
                    page.get_by_text(branch_name, exact=True),
                    page.locator("a, span, div").filter(has_text=branch_name),
                ]
            )
            if control is None:
                continue
            branch_found = True
            before = {c.candidate_id for c in await self._extract_active_candidates(spec.document_kind)}
            await self._throttle()
            await control.click()
            branch_candidates: List[DocumentCandidate] = []
            for _ in range(20):
                await page.wait_for_timeout(700)
                page = await self._active_page()
                branch_candidates = await self._extract_active_candidates(spec.document_kind)
                if branch_candidates and {c.candidate_id for c in branch_candidates} != before:
                    break
            await self._raise_for_access_restrictions(page)
            for candidate in branch_candidates:
                if candidate.candidate_id in seen:
                    continue
                if branch_taken < branch_quota and len(candidates) < spec.limit:
                    seen.add(candidate.candidate_id)
                    candidates.append(candidate)
                    branch_taken += 1
                    if len(candidates) >= spec.limit:
                        return candidates
                else:
                    leftovers.append(candidate)
        # Second pass: top up from branch leftovers before falling back to the quick list.
        for candidate in leftovers:
            if len(candidates) >= spec.limit:
                break
            if candidate.candidate_id not in seen:
                seen.add(candidate.candidate_id)
                candidates.append(candidate)
        # Top up from the quick list if branches were sparse.
        for candidate in quick_candidates:
            if len(candidates) >= spec.limit:
                break
            if candidate.candidate_id not in seen:
                seen.add(candidate.candidate_id)
                candidates.append(candidate)
        if not branch_found and not candidates:
            await self.save_diagnostics("court-primary-branch-not-found")
            raise LegalDocsUiError(
                "no_results",
                "No primary court-decision branch was available for this search",
            )
        return candidates

    async def _collect_article_results(self, spec: QuerySpec) -> List[DocumentCandidate]:
        """Collect direct article hits, then the leaf article branches.

        "Все результаты поиска" shows a tree. The section "Комментарии
        законодательства" only expands; documents are listed under its leaf
        branches ("Юридическая пресса", "Постатейные комментарии и книги").
        The limit is shared between the quick list and the leaf branches.
        """
        page = await self._active_page()
        candidates: List[DocumentCandidate] = []
        seen = set()
        quick = await self._extract_active_candidates("article")
        quick_quota = min(max(1, spec.limit // 3), 5)
        for candidate in quick:
            if len(candidates) >= quick_quota:
                break
            if candidate.candidate_id not in seen:
                seen.add(candidate.candidate_id)
                candidates.append(candidate)

        async def find(active_page: Any, pattern: Any) -> Optional[Any]:
            return await self._visible(
                [
                    active_page.get_by_role("link", name=pattern),
                    active_page.get_by_text(pattern, exact=True),
                ]
            )

        async def any_leaf(active_page: Any) -> bool:
            for pattern in ARTICLE_LEAF_BRANCHES:
                if await find(active_page, pattern) is not None:
                    return True
            return False

        if not await any_leaf(page):
            all_results = await self._visible(
                [
                    page.get_by_role("link", name=ALL_RESULTS_RE),
                    page.get_by_role("button", name=ALL_RESULTS_RE),
                    page.get_by_text(ALL_RESULTS_RE, exact=True),
                ]
            )
            if all_results is not None:
                await self._throttle()
                await all_results.click()
                section_clicked = False
                for _ in range(30):
                    await page.wait_for_timeout(700)
                    page = await self._active_page()
                    await self._raise_for_access_restrictions(page)
                    if await any_leaf(page):
                        break
                    if not section_clicked:
                        section = await find(page, ARTICLE_SECTION_RE)
                        if section is not None:
                            await self._throttle()
                            await section.click()
                            section_clicked = True

        leaves = [
            pattern for pattern in ARTICLE_LEAF_BRANCHES
            if await find(page, pattern) is not None
        ]
        leftovers: List[DocumentCandidate] = []
        for index, pattern in enumerate(leaves):
            if len(candidates) >= spec.limit:
                break
            control = await find(page, pattern)
            if control is None:
                continue
            # Share the remaining limit only among branches that exist; the
            # last branch takes whatever earlier branches could not fill.
            quota = max(1, -(-(spec.limit - len(candidates)) // (len(leaves) - index)))
            before = {c.candidate_id for c in await self._extract_active_candidates("article")}
            await self._throttle()
            await control.click()
            fresh: List[DocumentCandidate] = []
            for _ in range(30):
                await page.wait_for_timeout(700)
                page = await self._active_page()
                await self._raise_for_access_restrictions(page)
                fresh = await self._extract_active_candidates("article")
                if fresh and {c.candidate_id for c in fresh} != before:
                    break
            taken = 0
            for candidate in fresh:
                if candidate.candidate_id in seen:
                    continue
                if taken < quota and len(candidates) < spec.limit:
                    seen.add(candidate.candidate_id)
                    candidates.append(candidate)
                    taken += 1
                else:
                    leftovers.append(candidate)
        for candidate in leftovers:
            if len(candidates) >= spec.limit:
                break
            if candidate.candidate_id not in seen:
                seen.add(candidate.candidate_id)
                candidates.append(candidate)
        for candidate in quick:
            if len(candidates) >= spec.limit:
                break
            if candidate.candidate_id not in seen:
                seen.add(candidate.candidate_id)
                candidates.append(candidate)
        if not candidates:
            await self.save_diagnostics("article-branch-not-found")
            raise LegalDocsUiError(
                "no_results",
                "The LegalDocs commentary branch was not available for this search",
            )
        return candidates[: spec.limit]

    async def search(self, spec: QuerySpec) -> List[DocumentCandidate]:
        await self.authenticate()
        quick_surface_label = None
        if spec.document_kind != "court_decision":
            # Persistent profiles may remember a detailed card from a previous
            # run. Explicitly return to quick search for regulation, article,
            # and mixed searches before locating the input.
            quick_surface_label = await self._open_search_surface(quick_only=True)
        found = await self._find_search_box()
        if found is None:
            await self._open_search_surface()
            found = await self._find_search_box()
        if found is None:
            await self.save_diagnostics("search-box-not-found")
            raise LegalDocsUiError(
                "ui_changed",
                "Could not find the LegalDocs search box; diagnostics were saved locally",
            )

        frame, search_box = found
        category_evidence: Dict[str, Any] = {}
        card_evidence: Optional[Dict[str, Any]] = None
        if spec.document_kind == "court_decision":
            category_evidence = await self._select_search_category(frame, spec.document_kind)
            card_evidence = await self._submit_card_search(spec)
        else:
            category_evidence = {
                "field": "search_route",
                "requested": spec.document_kind,
                "observed_label": quick_surface_label or "quick_search_input",
                "selection_observed": True,
            }
        card_submitted = card_evidence is not None
        if not card_submitted and spec.document_kind == "court_decision":
            # Some subscriptions retain quick-search tabs in place rather than
            # navigating to the detailed card.  Re-resolve the possibly
            # re-rendered input and submit it normally.
            found = await self._find_search_box()
            if found is None:
                await self.save_diagnostics("search-box-after-category-not-found")
                raise LegalDocsUiError(
                    "ui_changed",
                    "Could not find the LegalDocs search box after selecting its category",
                )
            frame, search_box = found
        if not card_submitted:
            await self._throttle()
            await search_box.fill(spec.query)
            query_readback = await search_box.input_value()
            if query_readback.strip() != spec.query.strip():
                await self._raise_for_access_restrictions(await self._active_page())
                raise LegalDocsUiError(
                    "query_not_applied", "LegalDocs quick search did not retain the query"
                )
            await search_box.press("Enter")
            card_evidence = {
                "route": "quick_search",
                "query_field": "quick_search",
                "query_readback": query_readback,
                "submitted": True,
            }
        self.last_search_evidence = {
            "document_kind": spec.document_kind,
            "category": category_evidence,
            "query": card_evidence,
        }
        page = await self._active_page()
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=30_000)
        except Exception:
            pass
        await self._wait_for_search_completion()
        page = await self._active_page()
        if spec.document_kind == "court_decision":
            all_candidates = await self._collect_primary_court_results(spec)
            if not all_candidates:
                await self.save_diagnostics("no-legal-results")
                raise LegalDocsUiError(
                    "no_results",
                    "No primary court-decision links were recognized in the result page",
                )
            return all_candidates[: spec.limit]

        if spec.document_kind == "article":
            all_candidates = await self._collect_article_results(spec)
            if not all_candidates:
                await self.save_diagnostics("no-article-results")
                raise LegalDocsUiError(
                    "no_results",
                    "No author articles or commentaries were recognized in the result page",
                )
            return all_candidates[: spec.limit]

        all_candidates: List[DocumentCandidate] = []
        seen = set()
        for page_number in range(1, 11):
            current = await self._extract_candidates(spec.document_kind, page_number)
            for candidate in current:
                if candidate.candidate_id not in seen:
                    seen.add(candidate.candidate_id)
                    all_candidates.append(candidate)
            if len(all_candidates) >= spec.limit:
                break
            if not await self._go_next_page():
                break

        if not all_candidates:
            await self.save_diagnostics("no-legal-results")
            raise LegalDocsUiError(
                "no_results",
                "No regulation or court-decision links were recognized in the result page",
            )
        return all_candidates[: spec.limit]

    async def _extract_active_candidates(self, requested_kind: str) -> List[DocumentCandidate]:
        """Extract result links from the active page only (not stale tabs)."""
        page = await self._active_page()
        records: List[Dict[str, str]] = []
        for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
            try:
                records.extend(
                    await frame.locator("a[href]").evaluate_all(
                        """
                        els => els.map(el => {
                          const box = el.closest('li, tr, article, [role="listitem"], div');
                          return {
                            href: el.href || el.getAttribute('href') || '',
                            text: (el.innerText || el.getAttribute('aria-label') || el.title || '').trim(),
                            snippet: box ? (box.innerText || '').trim().slice(0, 1600) : ''
                          };
                        })
                        """
                    )
                )
            except Exception:
                continue
        return candidates_from_records(records, page.url, requested_kind, 1)

    async def _extract_candidates(self, requested_kind: str, page_number: int) -> List[DocumentCandidate]:
        records: List[Dict[str, str]] = []
        pages = [page for page in self.context.pages if not page.is_closed()]
        for page in pages:
            for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
                try:
                    frame_records = await frame.locator("a[href]").evaluate_all(
                        """
                        els => els.map(el => {
                          const box = el.closest('li, tr, article, [role="listitem"], div');
                          return {
                            href: el.href || el.getAttribute('href') || '',
                            text: (el.innerText || el.getAttribute('aria-label') || el.title || '').trim(),
                            snippet: box ? (box.innerText || '').trim().slice(0, 1600) : ''
                          };
                        })
                        """
                    )
                    records.extend(frame_records)
                except Exception:
                    continue
        base_url = (await self._active_page()).url
        return candidates_from_records(records, base_url, requested_kind, page_number)

    async def _go_next_page(self) -> bool:
        pages = [page for page in self.context.pages if not page.is_closed()]
        for page in reversed(pages):
            for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
                control = await self._visible(
                    [
                        frame.get_by_role("link", name=NEXT_RE),
                        frame.get_by_role("button", name=NEXT_RE),
                    ]
                )
                if control is None:
                    continue
                await self._throttle()
                await control.click()
                await page.wait_for_timeout(1300)
                return True
        return False

    async def collect_document(
        self,
        candidate: DocumentCandidate,
        base_path: Path,
        output_format: str,
    ) -> Dict[str, Any]:
        if not is_allowed_legal_docs_url(candidate.source_url):
            raise LegalDocsUiError("unsafe_url", "Candidate URL is outside the configured allowed hosts")
        page = await self.context.new_page()
        try:
            await self._throttle()
            await page.goto(candidate.source_url, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(1200)
            await self._raise_for_access_restrictions(page)
            if await page.locator("#loginform-login").count():
                self.page = page
                await self.authenticate()
                await page.goto(candidate.source_url, wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(900)
                await self._raise_for_access_restrictions(page)
            title = (await page.title()).strip() or candidate.title
            frame_texts: List[str] = []
            for frame in page.frames:
                try:
                    text = (await frame.locator("body").inner_text(timeout=20_000)).strip()
                except Exception:
                    continue
                if text and text not in frame_texts:
                    frame_texts.append(text)
            visible_text = max(frame_texts, key=len, default="")
            if len(visible_text) < 100:
                raise LegalDocsUiError("empty_document", "Document text was not available")

            downloaded = None
            export_method = "visible_text"
            document_text = visible_text
            if output_format in {"docx", "pdf"}:
                downloaded = await self._try_official_export(
                    page, base_path, output_format
                )
                if downloaded is not None:
                    export_method = "official_export"
            if output_format == "markdown" or (output_format == "pdf" and downloaded is None):
                with tempfile.TemporaryDirectory(prefix="legal-docs-docx-") as raw_tmp:
                    tmp_docx = await self._try_official_export(
                        page, Path(raw_tmp) / "export", "docx"
                    )
                    if tmp_docx is not None:
                        try:
                            extracted = extract_text_from_docx(tmp_docx)
                            if len(extracted) >= 100:
                                document_text = extracted
                                if output_format == "markdown":
                                    export_method = "official_docx_to_markdown"
                                else:
                                    export_method = "rendered_pdf_from_official_docx"
                        except Exception:
                            pass
            if output_format == "pdf" and downloaded is None:
                target = append_ext(base_path, ".pdf")
                rendered = (
                    "<!doctype html><meta charset='utf-8'><title>"
                    + html.escape(title)
                    + "</title><style>body{font-family:Arial,sans-serif;margin:28mm;}"
                    + "pre{white-space:pre-wrap;font:12pt/1.45 Arial,sans-serif;}</style>"
                    + "<h1>"
                    + html.escape(title)
                    + "</h1><p>Источник: "
                    + html.escape(sanitize_source_url(page.url) or candidate.source_url)
                    + "</p><pre>"
                    + html.escape(document_text)
                    + "</pre>"
                )
                await page.set_content(rendered, wait_until="load")
                await page.pdf(path=str(target), format="A4", print_background=True)
                downloaded = target
                if export_method == "visible_text":
                    export_method = "rendered_pdf_from_visible_text"
            return {
                "title": title[:500],
                "visible_text": document_text,
                "downloaded_path": str(downloaded) if downloaded else None,
                "source_url": sanitize_source_url(page.url) or candidate.source_url,
                "output_format": output_format,
                "export_method": export_method,
            }
        finally:
            await page.close()

    async def _try_official_export(
        self, page: Any, base_path: Path, output_format: str
    ) -> Optional[Path]:
        option_re = PDF_OPTION_RE if output_format == "pdf" else WORD_OPTION_RE
        direct = await self._visible(
            [
                page.get_by_role("button", name=option_re),
                page.get_by_role("link", name=option_re),
                page.locator(
                    '[title*="PDF" i], [aria-label*="PDF" i]'
                    if output_format == "pdf"
                    else '[title*="Word" i], [aria-label*="Word" i]'
                ),
            ]
        )
        if direct is not None:
            downloaded = await self._click_for_download(
                page, direct, base_path, output_format
            )
            if downloaded:
                return downloaded

        menu = await self._visible(
            [
                page.get_by_role("button", name=EXPORT_MENU_RE),
                page.get_by_role("link", name=EXPORT_MENU_RE),
            ]
        )
        if menu is None:
            return None
        await menu.click()
        await page.wait_for_timeout(350)
        option = await self._visible(
            [
                page.get_by_role("menuitem", name=option_re),
                page.get_by_role("button", name=option_re),
                page.get_by_role("link", name=option_re),
                page.get_by_text(option_re),
            ]
        )
        if option is None:
            return None
        return await self._click_for_download(page, option, base_path, output_format)

    async def _click_for_download(
        self, page: Any, control: Any, base_path: Path, output_format: str
    ) -> Optional[Path]:
        try:
            async with page.expect_download(timeout=25_000) as event:
                await control.click()
            download = await event.value
        except Exception:
            return None
        suggested = safe_name(download.suggested_filename or "document")
        suffix = Path(suggested).suffix.lower()
        # The public contract promises a real .docx file.  Legacy .doc/.rtf
        # downloads are discarded so the worker can generate a valid DOCX
        # from the visible licensed text instead of silently returning a
        # differently formatted file.
        allowed = {".pdf"} if output_format == "pdf" else {".docx"}
        if suffix not in allowed:
            try:
                await download.delete()
            except Exception:
                pass
            return None
        target = append_ext(base_path, suffix)
        await download.save_as(str(target))
        return target

    async def save_diagnostics(self, label: str) -> Dict[str, str]:
        diagnostics = self.config.state_dir / "diagnostics"
        diagnostics.mkdir(parents=True, exist_ok=True)
        stamp = hashlib.sha256((label + str(time.time_ns())).encode("utf-8")).hexdigest()[:12]
        screenshot_path = diagnostics / (stamp + "_" + safe_name(label, 40) + ".png")
        summary_path = diagnostics / (stamp + "_" + safe_name(label, 40) + ".json")
        page = await self._active_page()
        screenshot_value = str(screenshot_path)
        try:
            await page.screenshot(path=str(screenshot_path), full_page=False)
        except Exception:
            screenshot_value = ""

        elements: List[Dict[str, str]] = []
        for frame in [page.main_frame] + [f for f in page.frames if f != page.main_frame]:
            try:
                rows = await frame.locator("a, button, input, textarea, [role]").evaluate_all(
                    """
                    els => els.slice(0, 400).map(el => ({
                      tag: el.tagName.toLowerCase(),
                      role: el.getAttribute('role') || '',
                      id: el.id || '',
                      className: typeof el.className === 'string' ? el.className.slice(0, 200) : '',
                      name: (el.getAttribute('name') || '').slice(0, 120),
                      inputType: (el.getAttribute('type') || '').slice(0, 40),
                      text: (el.innerText || '').trim().slice(0, 300),
                      label: (el.getAttribute('aria-label') || '').slice(0, 200),
                      placeholder: (el.getAttribute('placeholder') || '').slice(0, 200),
                      href: el.href || ''
                    }))
                    """
                )
                for row in rows:
                    row["href"] = sanitize_source_url(row.get("href", ""))
                    elements.append(row)
            except Exception:
                continue
        summary = {
            "label": label,
            "page_title": (await page.title())[:200],
            "source_url": sanitize_source_url(page.url),
            "elements": elements[:600],
        }
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "screenshot": screenshot_value,
            "summary": str(summary_path),
        }
