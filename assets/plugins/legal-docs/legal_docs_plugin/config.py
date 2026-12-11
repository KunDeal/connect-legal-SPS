"""Configuration loading without importing third-party packages."""

from __future__ import annotations

import os
import hashlib
import json
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlsplit

TRUE_VALUES = {"1", "true", "yes", "on", "да"}


def is_truthy(value: object) -> bool:
    return str(value or "").strip().lower() in TRUE_VALUES


def _parse_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = value[1:-1]
        elif len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _env_value(file_values: Dict[str, str], key: str, default: str = "") -> str:
    return os.environ.get(key, file_values.get(key, default)).strip()


def _derived_host(login_url: str) -> str:
    """Derive the common parent host used by a login-to-cloud redirect.

    Operators can always provide LEGAL_DOCS_ALLOWED_HOSTS explicitly for
    multi-label public suffixes or deployments split across unrelated hosts.
    """
    try:
        host = (urlsplit(login_url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    labels = [label for label in host.split(".") if label]
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def _default_output_dir() -> Path:
    """Resolve the default output folder without breaking existing installs."""
    home = Path.home()
    legacy = home / "Desktop" / "LegalDocs"
    if legacy.exists():
        return legacy
    if os.name == "nt":
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                desktop_raw, _ = winreg.QueryValueEx(key, "Desktop")
            if desktop_raw:
                desktop = Path(os.path.expandvars(str(desktop_raw))).expanduser()
                if desktop.is_dir():
                    return desktop / "LegalDocs"
        except Exception:
            pass
        for env_key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            base = os.environ.get(env_key, "").strip()
            if base:
                candidate = Path(base) / "Desktop"
                if candidate.is_dir():
                    return candidate / "LegalDocs"
        return legacy
    if (home / "Desktop").is_dir():
        return legacy
    return home / "LegalDocs"


@dataclass(frozen=True)
class PluginConfig:
    plugin_dir: Path
    env_path: Path
    login: str
    password: str = field(repr=False)
    secondary_login: str
    secondary_password: str = field(repr=False)
    ai_export_authorized: bool
    authorization_reference: str
    headless: bool
    min_interval_seconds: float
    max_documents: int
    profile_dir: Path
    state_dir: Path
    output_dir: Path
    account_slot: str = "primary"
    login_url: str = ""
    allowed_hosts: tuple[str, ...] = ()
    max_search_candidates: int = 30
    search_timeout_seconds: float = 75.0

    @classmethod
    def load(cls, plugin_dir: Optional[Path] = None) -> "PluginConfig":
        root = (plugin_dir or Path(__file__).resolve().parents[1]).resolve()
        env_path = root / ".env"
        file_values = _parse_env_file(env_path)

        raw_interval = _env_value(file_values, "LEGAL_DOCS_MIN_INTERVAL_SECONDS", "3.0")
        raw_max = _env_value(file_values, "LEGAL_DOCS_MAX_DOCUMENTS", "10")
        raw_max_search = _env_value(file_values, "LEGAL_DOCS_MAX_SEARCH_CANDIDATES", "30")
        raw_search_timeout = _env_value(file_values, "LEGAL_DOCS_SEARCH_TIMEOUT_SECONDS", "75.0")
        try:
            interval = max(2.0, min(float(raw_interval), 30.0))
        except ValueError:
            interval = 3.0
        try:
            max_documents = max(1, min(int(raw_max), 10))
        except ValueError:
            max_documents = 10
        try:
            max_search_candidates = max(1, min(int(raw_max_search), 30))
        except ValueError:
            max_search_candidates = 30
        try:
            search_timeout_seconds = max(15.0, min(float(raw_search_timeout), 180.0))
        except ValueError:
            search_timeout_seconds = 75.0

        raw_output = _env_value(file_values, "LEGAL_DOCS_OUTPUT_DIR")
        output_dir = (
            Path(os.path.expandvars(raw_output)).expanduser()
            if raw_output
            else _default_output_dir()
        )
        state_dir = root / "state"
        login_url = _env_value(file_values, "LEGAL_DOCS_LOGIN_URL")
        configured_hosts = tuple(
            h.strip().lower().lstrip(".").rstrip(".")
            for h in _env_value(file_values, "LEGAL_DOCS_ALLOWED_HOSTS", "").split(",")
            if h.strip()
        )
        allowed_hosts = configured_hosts or tuple(
            host for host in (_derived_host(login_url),) if host
        )
        return cls(
            plugin_dir=root,
            env_path=env_path,
            login_url=login_url,
            allowed_hosts=allowed_hosts,
            login=_env_value(file_values, "LEGAL_DOCS_LOGIN"),
            password=_env_value(file_values, "LEGAL_DOCS_PASSWORD"),
            secondary_login=_env_value(file_values, "LEGAL_DOCS_SECONDARY_LOGIN"),
            secondary_password=_env_value(file_values, "LEGAL_DOCS_SECONDARY_PASSWORD"),
            ai_export_authorized=is_truthy(
                _env_value(file_values, "LEGAL_DOCS_AI_EXPORT_AUTHORIZED", "no")
            ),
            authorization_reference=_env_value(
                file_values, "LEGAL_DOCS_AUTHORIZATION_REFERENCE"
            ),
            headless=is_truthy(_env_value(file_values, "LEGAL_DOCS_HEADLESS", "yes")),
            min_interval_seconds=interval,
            max_documents=max_documents,
            max_search_candidates=max_search_candidates,
            search_timeout_seconds=search_timeout_seconds,
            profile_dir=state_dir / "browser-profile",
            state_dir=state_dir,
            output_dir=output_dir.resolve(),
        )

    def credential_pairs_complete(self) -> bool:
        return all(
            bool(login) == bool(password)
            for login, password in (
                (self.login, self.password),
                (self.secondary_login, self.secondary_password),
            )
        )

    def configured_accounts(self, preferred_slot: str = "") -> list["PluginConfig"]:
        rows = []
        if self.login and self.password:
            rows.append(
                replace(
                    self,
                    account_slot="primary",
                    profile_dir=self.state_dir / "browser-profile-primary",
                )
            )
        if self.secondary_login and self.secondary_password:
            rows.append(
                replace(
                    self,
                    login=self.secondary_login,
                    password=self.secondary_password,
                    account_slot="secondary",
                    profile_dir=self.state_dir / "browser-profile-secondary",
                )
            )
        if preferred_slot:
            rows.sort(key=lambda item: item.account_slot != preferred_slot)
        return rows

    def env_permissions_secure(self) -> Optional[bool]:
        if not self.env_path.exists():
            return None
        if os.name == "nt":
            marker = self.env_path.with_name(self.env_path.name + ".acl.sha256")
            if not marker.is_file():
                return False
            try:
                expected = marker.read_text(encoding="ascii").strip()
            except OSError:
                return False
            return expected == hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        mode = stat.S_IMODE(self.env_path.stat().st_mode)
        return mode & 0o077 == 0
