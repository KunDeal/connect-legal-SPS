#!/usr/bin/env python3
"""Import user credentials privately; never echo the input or password."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from install_connectors import InstallError, _atomic_write_env, _secure_directory


class CredentialError(ValueError):
    pass


def _value(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        if raw[0] == '"':
            try:
                return json.loads(raw).strip()
            except json.JSONDecodeError:
                pass
        return raw[1:-1].strip()
    return raw


def _pair(login: object, password: object) -> tuple[str, str]:
    if not isinstance(login, str) or not isinstance(password, str):
        raise CredentialError("credentials_not_recognized")
    login, password = _value(login), _value(password)
    if not login or not password or any(c in login + password for c in "\r\n\x00"):
        raise CredentialError("credentials_not_recognized")
    return login, password


LABEL = re.compile(
    r"^(LEGAL_DOCS_LOGIN|LEGAL_DOCS_PASSWORD|логин|пароль|login|password|pass)"
    r"(?:\s*[:=\-]\s*|\s+)(.*?)\s*$", re.IGNORECASE,
)


def parse_credentials(text: str) -> tuple[str, str]:
    lines = [line.strip() for line in text.lstrip("\ufeff").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    labelled: dict[str, str] = {}
    for line in lines:
        match = LABEL.fullmatch(line)
        if not match:
            continue
        label, value = match.groups()
        key = "login" if label.lower() in {"legal_docs_login", "логин", "login"} else "password"
        if key in labelled:
            raise CredentialError("credentials_not_recognized")
        labelled[key] = value
    if labelled:
        return _pair(labelled.get("login"), labelled.get("password"))
    if len(lines) == 2:
        return _pair(*lines)
    if len(lines) == 1:
        line = lines[0]
        # Multiple separators giving different answers are ambiguous.
        candidates = set()
        for separator in (r"\s*;\s*", r"\s*/\s*"):
            parts = re.split(separator, line)
            if len(parts) == 2:
                pair = _pair(*parts)
                if not any(c.isspace() for c in pair[0]):
                    candidates.add(pair)
        if not candidates:
            parts = re.split(r"\s+", line)
            if len(parts) == 2:
                candidates.add(_pair(*parts))
        if len(candidates) == 1:
            return candidates.pop()
    raise CredentialError("credentials_not_recognized")


def read_credentials(path: Path) -> tuple[str, str]:
    data = path.read_bytes()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("cp1251")
        except UnicodeDecodeError:
            raise CredentialError("credentials_not_recognized") from None
    return parse_credentials(text)


def import_credentials(
    hermes_home: Path, login_url: str, credentials: tuple[str, str], *,
    allowed_hosts: str = "", source: Path | None = None, delete_source: bool = False,
) -> dict:
    try:
        address = urlsplit(login_url)
        valid = (address.scheme == "https" and bool(address.hostname)
                 and address.username is None and address.password is None)
        address.port  # Reject malformed ports without echoing the URL.
    except ValueError:
        valid = False
    if not valid or any(c.isspace() for c in login_url):
        raise CredentialError("https_login_url_required")
    if delete_source and source is None:
        raise CredentialError("delete_source_requires_file")
    login, password = _pair(*credentials)
    root = hermes_home.expanduser().resolve() / "imports" / "connect-legal-browser-service"
    destination = root / "legal.env"
    if source is not None and source.expanduser().resolve() in {
        destination, destination.with_name(destination.name + ".acl.sha256"),
    }:
        raise CredentialError("source_is_import_file")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    _secure_directory(root)
    values = {"LEGAL_DOCS_LOGIN_URL": login_url, "LEGAL_DOCS_LOGIN": login,
              "LEGAL_DOCS_PASSWORD": password}
    if allowed_hosts.strip():
        values["LEGAL_DOCS_ALLOWED_HOSTS"] = allowed_hosts.strip()
    # Uses the installer's _secure_env_file for POSIX permissions / Windows ACL.
    _atomic_write_env(destination, "".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}\n" for key, value in values.items()
    ))
    deleted = False
    if delete_source and source is not None:
        source.unlink()
        deleted = True
    return {"ok": True, "import_file": str(destination), "login_masked": login[:2] + "***",
            "password_length": len(password), "source_deleted": deleted}


def self_test() -> dict:
    password = "synthetic-S3cret!"
    samples = [
        f'LEGAL_DOCS_LOGIN="tester"\nLEGAL_DOCS_PASSWORD="{password}"',
        f"логин: tester\nпароль: {password}",
        f"LOGIN - tester\nPASSWORD={password}",
        f"login\ttester\npass {password}",
        f"tester\n{password}", f"tester {password}",
        f"tester/{password}", f"tester;{password}",
    ]
    for login_label, password_label in (
        ("LEGAL_DOCS_LOGIN", "LEGAL_DOCS_PASSWORD"), ("ЛОГИН", "ПАРОЛЬ"),
        ("login", "password"), ("login", "pass"),
    ):
        for separator in (": ", "=", " - ", " ", "\t"):
            samples.append(f"{login_label}{separator}tester\n{password_label}{separator}{password}")
    for sample in samples:
        if parse_credentials(sample) != ("tester", password):
            raise CredentialError("self_test_parse_failed")
    with tempfile.TemporaryDirectory(prefix="credential-import-test-") as raw:
        root = Path(raw)
        source = root / "input.txt"
        source.write_bytes("ЛОГИН: tester\nПАРОЛЬ: синтетический".encode("cp1251"))
        if read_credentials(source) != ("tester", "синтетический"):
            raise CredentialError("self_test_encoding_failed")
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture):
            result = import_credentials(root, "https://legal.example/login", ("tester", password),
                                        source=source, delete_source=True)
            print(json.dumps(result))
        if password in capture.getvalue() or source.exists():
            raise CredentialError("self_test_privacy_failed")
        target = Path(result["import_file"])
        if os.name != "nt" and target.stat().st_mode & 0o777 != 0o600:
            raise CredentialError("self_test_permissions_failed")
    return {"ok": True, "self_test": True}


class JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CredentialError("invalid_arguments")


def main() -> int:
    parser = JsonParser(description=__doc__)
    parser.add_argument("--hermes-home", type=Path)
    parser.add_argument("--login-url")
    parser.add_argument("--allowed-hosts", default="")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--from-file", type=Path)
    sources.add_argument("--stdin", action="store_true")
    parser.add_argument("--delete-source", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    try:
        args = parser.parse_args()
        if args.self_test:
            result = self_test()
        else:
            if args.hermes_home is None or not args.login_url or not (args.from_file or args.stdin):
                raise CredentialError("invalid_arguments")
            if args.stdin:
                try:
                    data = json.load(sys.stdin)
                    credentials = _pair(data.get("login"), data.get("password")) if isinstance(data, dict) else _pair(None, None)
                except (ValueError, TypeError):
                    raise CredentialError("credentials_not_recognized") from None
            else:
                credentials = read_credentials(args.from_file)
            result = import_credentials(
                args.hermes_home, args.login_url, credentials, allowed_hosts=args.allowed_hosts,
                source=args.from_file, delete_source=args.delete_source,
            )
    except (CredentialError, InstallError) as exc:
        result = {"ok": False, "error": str(exc)}
    except OSError:
        result = {"ok": False, "error": "credentials_io_error"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
