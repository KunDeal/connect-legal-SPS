#!/usr/bin/env python3
"""Create minimal credential inputs for the bundled profile aliases."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path

from install_connectors import InstallError, PROFILE_TO_PLUGIN, _write_selected_env


def _sources(values: list[str]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for raw in values:
        alias, separator, path = raw.partition("=")
        if not separator or alias not in PROFILE_TO_PLUGIN or not path:
            raise InstallError("--profile-source must use a known alias=/absolute/path")
        if alias in result:
            raise InstallError(f"duplicate profile alias: {alias}")
        result[alias] = Path(path)
    if not result:
        raise InstallError("at least one bundled profile alias is required")
    return result


def prepare(sources: dict[str, Path], output_dir: Path) -> dict:
    output_dir = output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    os.chmod(output_dir, 0o700)
    paths: dict[str, str] = {}
    try:
        for alias, source in sources.items():
            plugin = PROFILE_TO_PLUGIN[alias]
            destination = output_dir / f"{alias}.env"
            _write_selected_env(source, destination, plugin)
            paths[alias] = str(destination)
    except Exception:
        for path in output_dir.iterdir():
            if path.is_file():
                path.unlink(missing_ok=True)
        output_dir.rmdir()
        raise
    return {"ok": True, "profiles": list(sources), "paths": paths}


def self_test() -> dict:
    with tempfile.TemporaryDirectory(prefix="profile-env-self-test-") as raw:
        root = Path(raw)
        source = root / "legal.source"
        source.write_text(
            "LEGAL_DOCS_LOGIN=user\nLEGAL_DOCS_PASSWORD=secret-two\n"
            "LEGAL_DOCS_LOGIN_URL=https://legal.example/login\n"
            "LEGAL_DOCS_ALLOWED_HOSTS=legal.example\n"
            "LEGAL_DOCS_AI_EXPORT_AUTHORIZED=yes\nLEGAL_DOCS_AUTHORIZATION_REFERENCE=test\n",
            encoding="utf-8",
        )
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture):
            result = prepare({"legal": source}, root / "prepared")
        visible = json.dumps(result, ensure_ascii=False) + capture.getvalue()
        if "secret-two" in visible:
            raise InstallError("self-test exposed a credential")
        for path in (root / "prepared").glob("*.env"):
            if path.stat().st_mode & 0o077:
                raise InstallError("self-test produced insecure permissions")
        return {"ok": True, "self_test": True, "profiles": list(PROFILE_TO_PLUGIN)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-source", action="append", default=[])
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        if args.self_test:
            result = self_test()
        else:
            if args.output_dir is None:
                parser.error("--output-dir is required")
            result = prepare(_sources(args.profile_source), args.output_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except InstallError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
