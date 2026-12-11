#!/usr/bin/env python3
"""Build and verify a deterministic connect-legal-browser-service ZIP."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
import zipfile
from pathlib import Path


NAME = "connect-legal-browser-service"
VERSION = "2026.10.29.1"
REQUIRED = {
    "SKILL.md",
    "agents/openai.yaml",
    "scripts/install_connectors.py",
    "scripts/import_credentials.py",
    "scripts/prepare_profile_envs.py",
    "scripts/package_skill.py",
    "assets/plugins/legal-docs/plugin.yaml",
    "assets/plugins/legal-docs/legal_docs_plugin/worker.py",
}
ZIP_TIME = (2026, 1, 1, 0, 0, 0)
FORBIDDEN_MARKERS = tuple(
    "".join(parts)
    for parts in (
        ("consul", "tant"),
        ("консуль", "тант"),
        ("case", "look"),
        ("case ", "look"),
        ("case-", "look"),
        ("кейс", "лук"),
        ("кейс ", "лук"),
        ("кейс-", "лук"),
        ("kun", "deal"),
        ("kun", "dil"),
        ("кун", "дил"),
    )
)


def files(root: Path) -> dict[str, bytes]:
    result = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc" or relative == "PACKAGE-MANIFEST.json":
            continue
        result[relative] = path.read_bytes()
    return result


def audit_anonymity(payloads: dict[str, bytes]) -> None:
    """Reject service-brand markers in member names or UTF-8 text."""
    for name, data in payloads.items():
        lowered_name = name.lower()
        try:
            lowered_text = data.decode("utf-8").lower()
        except UnicodeDecodeError:
            lowered_text = ""
        for marker in FORBIDDEN_MARKERS:
            if marker in lowered_name or marker in lowered_text:
                raise ValueError(f"service_brand_marker:{name}")


def entry(archive: zipfile.ZipFile, name: str, payload: bytes) -> None:
    info = zipfile.ZipInfo(name, ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    archive.writestr(info, payload)


def build(root: Path, output: Path, version: str) -> dict:
    payloads = files(root)
    audit_anonymity(payloads)
    missing = sorted(REQUIRED - set(payloads))
    if missing:
        raise ValueError("required_files_missing:" + ",".join(missing))
    manifest = {
        "schema_version": 1,
        "name": NAME,
        "version": version,
        "files": {name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)} for name, data in payloads.items()},
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    with zipfile.ZipFile(temporary, "w") as archive:
        for name, data in payloads.items():
            entry(archive, f"{NAME}/{name}", data)
        entry(archive, f"{NAME}/PACKAGE-MANIFEST.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
    temporary.replace(output)
    verify(output, payloads)
    return {"ok": True, "output": str(output), "version": version, "files": len(payloads), "sha256": hashlib.sha256(output.read_bytes()).hexdigest()}


def verify(path: Path, expected: dict[str, bytes] | None = None) -> dict:
    with zipfile.ZipFile(path) as archive:
        if len(archive.namelist()) != len(set(archive.namelist())):
            raise ValueError("duplicate_member")
        manifest_name = f"{NAME}/PACKAGE-MANIFEST.json"
        manifest = json.loads(archive.read(manifest_name))
        declared = {f"{NAME}/{name}" for name in manifest["files"]} | {manifest_name}
        if set(archive.namelist()) != declared:
            raise ValueError("member_set_mismatch")
        observed: dict[str, bytes] = {}
        for name, metadata in manifest["files"].items():
            data = archive.read(f"{NAME}/{name}")
            observed[name] = data
            if hashlib.sha256(data).hexdigest() != metadata["sha256"] or len(data) != metadata["size"]:
                raise ValueError("member_hash_mismatch:" + name)
            if expected is not None and expected.get(name) != data:
                raise ValueError("canonical_mismatch:" + name)
        audit_anonymity(observed)
    return {"ok": True, "version": manifest["version"], "files": len(manifest["files"])}


def self_test(root: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="browser-service-package-") as directory:
        output = Path(directory) / "skill.zip"
        build(root, output, "self-test")
        first = output.read_bytes()
        build(root, output, "self-test")
        if output.read_bytes() != first:
            return 1
        for marker in FORBIDDEN_MARKERS:
            for payload in ({"neutral.txt": marker.encode("utf-8")}, {marker + ".txt": b"neutral"}):
                try:
                    audit_anonymity(payload)
                except ValueError:
                    pass
                else:
                    return 1
    print(json.dumps({"ok": True}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill-dir", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--version", default=VERSION)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    root = args.skill_dir.expanduser().resolve()
    try:
        if args.self_test:
            return self_test(root)
        if args.output:
            result = build(root, args.output.expanduser().resolve(), args.version)
        elif args.verify:
            result = verify(args.verify.expanduser().resolve(), files(root))
        else:
            parser.error("--output, --verify, or --self-test is required")
    except Exception as exc:
        result = {"ok": False, "code": type(exc).__name__, "detail": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
