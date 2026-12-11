"""Shared Playwright launch settings for the Hermes network environment."""

from __future__ import annotations

import os
from typing import Dict, Optional
from urllib.parse import unquote, urlsplit


def playwright_proxy_settings() -> Optional[Dict[str, str]]:
    raw = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
    )
    if not raw:
        return None
    parsed = urlsplit(raw if "://" in raw else "http://" + raw)
    if not parsed.hostname:
        return None
    server = f"{parsed.scheme or 'http'}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    settings = {"server": server}
    if parsed.username:
        settings["username"] = unquote(parsed.username)
    if parsed.password:
        settings["password"] = unquote(parsed.password)
    bypass = os.environ.get("NO_PROXY") or os.environ.get("no_proxy")
    if bypass:
        settings["bypass"] = bypass
    return settings
