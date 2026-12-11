#!/usr/bin/env python3
"""Install the bundled authorized legal-browser connector for Hermes."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


SKILL_ROOT = Path(__file__).resolve().parents[1]
ASSETS = SKILL_ROOT / "assets" / "plugins"
PROFILE_TO_PLUGIN = {"legal": "legal-docs"}
PLUGIN_NAMES = tuple(PROFILE_TO_PLUGIN.values())
MIN_FREE_BYTES = 1024 * 1024 * 1024
ENV_KEYS = {
    "legal-docs": (
        "LEGAL_DOCS_LOGIN",
        "LEGAL_DOCS_PASSWORD",
        "LEGAL_DOCS_SECONDARY_LOGIN",
        "LEGAL_DOCS_SECONDARY_PASSWORD",
        "LEGAL_DOCS_AI_EXPORT_AUTHORIZED",
        "LEGAL_DOCS_AUTHORIZATION_REFERENCE",
        "LEGAL_DOCS_LOGIN_URL",
        "LEGAL_DOCS_ALLOWED_HOSTS",
        "LEGAL_DOCS_HEADLESS",
        "LEGAL_DOCS_MIN_INTERVAL_SECONDS",
        "LEGAL_DOCS_MAX_DOCUMENTS",
        "LEGAL_DOCS_MAX_SEARCH_CANDIDATES",
        "LEGAL_DOCS_SEARCH_TIMEOUT_SECONDS",
        "LEGAL_DOCS_OUTPUT_DIR",
    ),
}
REQUIRED_CREDENTIAL_KEYS = {
    "legal-docs": {
        "LEGAL_DOCS_LOGIN_URL",
        "LEGAL_DOCS_LOGIN",
        "LEGAL_DOCS_PASSWORD",
    },
}


class InstallError(RuntimeError):
    pass


def _plugin_python(plugin_dir: Path) -> Path:
    return plugin_dir / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")


def _nearest_existing(path: Path) -> Path:
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def runtime_preflight(
    hermes_home: Path, runtime_python: Path, *, require_install_tools: bool = True
) -> dict:
    """Check the exact Hermes Python and host without changing either one."""
    hermes_home = hermes_home.expanduser().absolute()
    runtime_python = Path(os.path.abspath(os.path.expanduser(runtime_python)))
    checks: dict[str, bool] = {
        "runtime_python_executable": runtime_python.is_file()
        and os.access(runtime_python, os.X_OK),
        "safe_hermes_home": hermes_home != Path("/") and len(hermes_home.parts) >= 3,
    }
    details: dict[str, object] = {
        "runtime_python": str(runtime_python),
        "hermes_home": str(hermes_home),
        "host_platform": platform.system().lower(),
    }
    if checks["runtime_python_executable"]:
        probe = subprocess.run(
            [
                str(runtime_python),
                "-c",
                (
                    "import json,sys,venv;"
                    "print(json.dumps({'version':list(sys.version_info[:3]),"
                    "'executable':sys.executable,'platform':sys.platform}))"
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
            check=False,
        )
        try:
            runtime = json.loads(probe.stdout.strip()) if probe.returncode == 0 else {}
        except json.JSONDecodeError:
            runtime = {}
        details["runtime"] = runtime
        version = runtime.get("version", []) if isinstance(runtime, dict) else []
        checks["python_supported"] = tuple(version[:2]) >= (3, 10) if len(version) >= 2 else False
        checks["venv_available"] = probe.returncode == 0
        # The plugin venv gets its own pip from ensurepip. The Hermes runtime
        # itself may have no pip at all (uv-managed venvs), so do not ask for it.
        pip_probe = subprocess.run(
            [str(runtime_python), "-c", "import ensurepip"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        checks["ensurepip_available"] = pip_probe.returncode == 0
    else:
        checks.update(python_supported=False, venv_available=False, ensurepip_available=False)

    disk_root = _nearest_existing(hermes_home)
    try:
        free_bytes = shutil.disk_usage(disk_root).free
    except OSError:
        free_bytes = 0
    details["free_bytes"] = free_bytes
    checks["free_space_1gib"] = free_bytes >= MIN_FREE_BYTES
    checks["supported_os"] = sys.platform == "darwin" or os.name == "nt" or sys.platform.startswith("linux")
    required_checks = dict(checks)
    if not require_install_tools:
        required_checks.pop("ensurepip_available", None)
    return {"ready_for_install": all(required_checks.values()), "checks": checks, **details}


def _linux_missing_browser_libraries(plugin_dir: Path) -> list[str]:
    """Return shared libraries Playwright Chromium cannot resolve on Linux.

    A clean Ubuntu (for example WSL) often lacks NSS/NSPR and other runtime
    libraries; installing them needs administrator rights, which the agent
    usually does not have. Detect this before the smoke test so the user gets
    one exact command instead of an opaque browser crash.
    """
    if not sys.platform.startswith("linux") or not shutil.which("ldd"):
        return []
    python = _plugin_python(plugin_dir)
    if not python.exists():
        return []
    try:
        probe = subprocess.run(
            [str(python), "-c",
             "from playwright.sync_api import sync_playwright\n"
             "p = sync_playwright().start()\n"
             "print(p.chromium.executable_path)\n"
             "p.stop()"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    candidates: list[Path] = []
    executable = Path(probe.stdout.strip()) if probe.returncode == 0 and probe.stdout.strip() else None
    if executable is not None:
        candidates.append(executable)
        browsers_root = executable
        while browsers_root.parent != browsers_root and not browsers_root.name.startswith("chromium-"):
            browsers_root = browsers_root.parent
        if browsers_root.name.startswith("chromium-"):
            candidates.extend(sorted(browsers_root.parent.glob("chromium_headless_shell-*/*/headless_shell")))
    missing: set[str] = set()
    for binary in candidates:
        if not binary.is_file():
            continue
        try:
            result = subprocess.run(
                ["ldd", str(binary)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=30, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        for line in result.stdout.splitlines():
            if "not found" in line:
                missing.add(line.split("=>", 1)[0].strip())
    return sorted(missing)


def _browser_smoke(plugin_dir: Path, hermes_home: Path | None = None) -> dict:
    """Prove that this plugin's matching Playwright Chromium works headlessly."""
    python = _plugin_python(plugin_dir)
    script = r'''
import asyncio, json, os, sys, tempfile
from pathlib import Path
from playwright.async_api import async_playwright

async def main():
    with tempfile.TemporaryDirectory(prefix="connector-browser-smoke-") as raw:
        root = Path(raw)
        launch_args = ["--disable-crash-reporter", "--disable-breakpad"]
        if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0:
            launch_args.append("--no-sandbox")
        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(root / "profile"),
                headless=True,
                args=launch_args,
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto("data:text/html,<h1 id='ready'>ready</h1>", wait_until="load")
                text = await page.locator("#ready").inner_text(timeout=15000)
                eval_ok = await page.evaluate("() => 1 + 1")
                if text != "ready" or eval_ok != 2:
                    raise RuntimeError("headless_readback_failed")
            finally:
                await context.close()
    print(json.dumps({"ok": True, "mode": "headless", "browser": "playwright-chromium"}))

asyncio.run(main())
'''
    env = dict(os.environ, PYTHONUTF8="1")
    completed = subprocess.run(
        [str(python), "-c", script],
        cwd=plugin_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
        check=False,
    )
    if completed.returncode:
        raw_err = (completed.stderr or completed.stdout or "").strip()
        log_hint = ""
        if hermes_home is not None:
            try:
                log_dir = hermes_home / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                log_file = log_dir / "legal-docs-install.log"
                log_file.write_text(raw_err + "\n", encoding="utf-8")
                log_hint = f" (full log: {log_file})"
            except OSError:
                pass
        lines = [line.strip() for line in raw_err.splitlines() if line.strip()]
        tail = " | ".join(lines[-8:])[:800] if lines else "unknown error"
        raise InstallError(
            "headless Chromium smoke failed for "
            + plugin_dir.name
            + ": "
            + tail
            + log_hint
        )
    try:
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise InstallError("headless Chromium smoke returned invalid output") from exc
    return {"plugin": plugin_dir.name, **payload}


def _parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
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
        values[key] = value
    return values


def _write_selected_env(source: Path | None, destination: Path, plugin: str) -> bool:
    if source is None:
        return False
    source = source.expanduser().resolve()
    if not source.is_file():
        raise InstallError(f"credential source is not a file: {source}")
    values = _parse_env(source)
    selected = [(key, values[key]) for key in ENV_KEYS[plugin] if values.get(key)]
    required = REQUIRED_CREDENTIAL_KEYS[plugin]
    if not required.issubset({key for key, _value in selected}):
        raise InstallError(f"credential source lacks required {plugin} keys")
    # A fresh installation is always invisible.  A model may deliberately
    # change this later for one notified CAPTCHA recovery, then restore it.
    headless_key = "LEGAL_DOCS_HEADLESS"
    headless_value = "yes"
    selected = [(key, value) for key, value in selected if key != headless_key]
    selected.append((headless_key, headless_value))
    _atomic_write_env(destination,
        "".join(f"{key}={json.dumps(value, ensure_ascii=False)}\n" for key, value in selected),
    )
    return True


def _atomic_write_env(destination: Path, content: str) -> None:
    """Replace credentials only after the complete private file is ready."""
    fd, raw = tempfile.mkstemp(prefix=".credentials-", dir=destination.parent)
    temporary = Path(raw)
    marker = temporary.with_name(temporary.name + ".acl.sha256")
    try:
        os.close(fd)
        # On Windows, restrict the empty file before writing any secrets.
        _secure_env_file(temporary)
        temporary.write_text(content, encoding="utf-8")
        _secure_env_file(temporary)
        os.replace(temporary, destination)
        if marker.exists():
            os.replace(marker, destination.with_name(destination.name + ".acl.sha256"))
    finally:
        temporary.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)


def _secure_directory(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o700)
    else:
        _restrict_windows_acl(path, directory=True)


def _restrict_windows_acl(path: Path, *, directory: bool = False) -> None:
    username = os.environ.get("USERNAME", "").strip()
    if not username:
        raise InstallError("cannot determine the Windows user for credential ACL")
    rights = "(OI)(CI)(F)" if directory else "(F)"
    completed = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r",
         f"{username}:{rights}", f"*S-1-5-18:{rights}", f"*S-1-5-32-544:{rights}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    if completed.returncode:
        raise InstallError("failed to restrict the Windows credential ACL")


def _secure_env_file(path: Path) -> None:
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    marker = path.with_name(path.name + ".acl.sha256")
    marker.write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n", encoding="ascii")
    for target in (path, marker):
        _restrict_windows_acl(target)


def _run(command: list[str], *, cwd: Path) -> None:
    # Keep stdout reserved for the final JSON payload: agents parse the whole
    # stdout with one json.loads, so pip/Playwright progress goes to stderr.
    completed = subprocess.run(command, cwd=cwd, stdout=sys.stderr, check=False)
    if completed.returncode:
        raise InstallError(f"command failed with exit code {completed.returncode}: {command[0]}")


def _install_dependencies(plugin_dir: Path, runtime_python: Path) -> None:
    venv = plugin_dir / ".venv"
    _run([str(runtime_python), "-m", "venv", str(venv)], cwd=plugin_dir)
    python = _plugin_python(plugin_dir)
    _run(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(plugin_dir / "requirements.txt")],
        cwd=plugin_dir,
    )
    _run([str(python), "-m", "playwright", "install", "chromium"], cwd=plugin_dir)


def _validate_assets() -> None:
    expected = {
        "legal-docs": (
            "plugin.yaml",
            "__init__.py",
            "tools.py",
            "legal_docs_plugin/browser_adapter.py",
            "legal_docs_plugin/worker.py",
            "requirements.txt",
        ),
    }
    for plugin, files in expected.items():
        for relative in files:
            if not (ASSETS / plugin / relative).is_file():
                raise InstallError(f"bundled asset missing: {plugin}/{relative}")


def _enable_plugins(
    hermes_home: Path,
    runtime_python: Path,
    hermes_source: Path | None,
    hermes_command: Path | None = None,
) -> bool:
    environment = os.environ.copy()
    environment["HERMES_HOME"] = str(hermes_home)
    cwd = Path.cwd()
    if hermes_source is not None and hermes_command is None:
        hermes_source = hermes_source.expanduser().resolve()
        if not (hermes_source / "hermes_cli").is_dir():
            raise InstallError(f"Hermes source is invalid: {hermes_source}")
        current = environment.get("PYTHONPATH", "")
        environment["PYTHONPATH"] = str(hermes_source) + (os.pathsep + current if current else "")
        cwd = hermes_source
    for plugin in PLUGIN_NAMES:
        suffix = ["plugins", "enable", "--no-allow-tool-override", plugin]
        prefix = ([str(hermes_command.expanduser().absolute())] if hermes_command else
                  [str(runtime_python), "-m", "hermes_cli.main"])

        def attempt(command: list[str]) -> bool:
            try:
                return subprocess.run(
                    command, cwd=cwd, env=environment,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                ).returncode == 0
            except OSError:
                return False

        enabled = attempt(prefix + suffix)
        if not enabled and hermes_command is None:
            launcher = shutil.which("hermes")
            enabled = bool(launcher and attempt([launcher] + suffix))
        if not enabled:
            return False
    return True


def _credential_sources(profile_envs: dict[str, Path]) -> dict[str, Path | None]:
    if set(profile_envs) - set(PROFILE_TO_PLUGIN):
        raise InstallError("unknown profile alias")
    return {plugin: profile_envs.get(alias) for alias, plugin in PROFILE_TO_PLUGIN.items()}


def _consumable_sources(hermes_home: Path, profile_envs: dict[str, Path]) -> list[Path]:
    import_root = (hermes_home / "imports" / "connect-legal-browser-service").resolve()
    sources = [path.expanduser().resolve() for path in profile_envs.values()]
    if any(not path.is_relative_to(import_root) for path in sources):
        raise InstallError("refusing to consume a profile env outside the dedicated import directory")
    return sources


def _consume_sources(sources: list[Path]) -> None:
    for path in sources:
        path.unlink(missing_ok=True)
        path.with_name(path.name + ".acl.sha256").unlink(missing_ok=True)
    for parent in {path.parent for path in sources}:
        try:
            parent.rmdir()
        except OSError:
            pass


def configure(
    hermes_home: Path, profile_envs: dict[str, Path], *, consume_profile_envs: bool = False,
) -> dict:
    """Configure an installed plugin without touching dependencies or browser state."""
    hermes_home = hermes_home.expanduser().resolve()
    sources = _credential_sources(profile_envs)
    if not profile_envs:
        raise InstallError("--configure-only requires --profile-env")
    consumable = _consumable_sources(hermes_home, profile_envs) if consume_profile_envs else []
    imported = {}
    for alias, plugin in PROFILE_TO_PLUGIN.items():
        destination = hermes_home / "plugins" / plugin
        if sources[plugin] is not None and not (destination / "plugin.yaml").is_file():
            raise InstallError("plugin is not installed; run installation first")
        imported[alias] = _write_selected_env(sources[plugin], destination / ".env", plugin)
    _consume_sources(consumable)
    return {"ok": True, "configured": True, "credentials_imported": imported,
            "profile_envs_consumed": bool(consumable)}


def install(
    hermes_home: Path,
    runtime_python: Path,
    profile_envs: dict[str, Path],
    hermes_source: Path | None = None,
    *,
    install_dependencies: bool = True,
    enable_plugins: bool = True,
    consume_profile_envs: bool = False,
    hermes_command: Path | None = None,
) -> dict:
    _validate_assets()
    hermes_home = hermes_home.expanduser().resolve()
    sources = _credential_sources(profile_envs)
    consumable = _consumable_sources(hermes_home, profile_envs) if consume_profile_envs else []
    # Keep a venv interpreter symlink intact. Resolving it on macOS turns
    # venv/bin/python into the base interpreter and loses the Hermes runtime.
    runtime_python = Path(os.path.abspath(os.path.expanduser(runtime_python)))
    preflight = runtime_preflight(
        hermes_home, runtime_python, require_install_tools=install_dependencies
    )
    if not preflight["ready_for_install"]:
        ignored = set() if install_dependencies else {"ensurepip_available"}
        failed = [
            name
            for name, passed in preflight["checks"].items()
            if not passed and name not in ignored
        ]
        raise InstallError("runtime preflight failed: " + ", ".join(failed))

    plugins_root = hermes_home / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)
    os.chmod(plugins_root, 0o700)
    backup_root: Path | None = None
    touched: list[str] = []
    imported: dict[str, bool] = {}
    browser_smoke: list[dict] = []
    system_libraries_missing: dict[str, list[str]] = {}
    try:
        for plugin in PLUGIN_NAMES:
            destination = plugins_root / plugin
            if destination.exists():
                if backup_root is None:
                    backup_parent = hermes_home / "backups" / "connect-legal-browser-service"
                    backup_parent.mkdir(parents=True, exist_ok=True)
                    backup_root = Path(tempfile.mkdtemp(
                        prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=backup_parent,
                    ))
                    _secure_directory(backup_root)
                destination.rename(backup_root / plugin)
            touched.append(plugin)
            shutil.copytree(
                ASSETS / plugin,
                destination,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
            )
            imported[plugin] = _write_selected_env(sources[plugin], destination / ".env", plugin)
            if install_dependencies:
                _install_dependencies(destination, runtime_python)
                missing_libraries = _linux_missing_browser_libraries(destination)
                if missing_libraries:
                    system_libraries_missing[plugin] = missing_libraries
                else:
                    browser_smoke.append(_browser_smoke(destination, hermes_home))
            # Preserve existing .env and state/ across upgrades so credentials
            # and browser cookies neither get lost nor pile up inside backups.
            if backup_root is not None:
                backed = backup_root / plugin
                old_env = backed / ".env"
                if old_env.is_file():
                    if not imported[plugin] and not (destination / ".env").exists():
                        old_env.rename(destination / ".env")
                    else:
                        old_env.unlink(missing_ok=True)
                old_state = backed / "state"
                if old_state.is_dir() and not (destination / "state").exists():
                    old_state.rename(destination / "state")
    except Exception:
        for plugin in reversed(touched):
            destination = plugins_root / plugin
            if destination.exists():
                shutil.rmtree(destination)
            backup = backup_root / plugin if backup_root is not None else None
            if backup is not None and backup.exists():
                backup.rename(destination)
        raise

    if system_libraries_missing:
        plugin_python = _plugin_python(plugins_root / PLUGIN_NAMES[0])
        return {
            "ok": False,
            "error": "system_libraries_missing",
            "missing_libraries": system_libraries_missing,
            "user_action": (
                "Chromium is installed but the system lacks libraries it needs. "
                "Ask the user to run this once in their own terminal (it asks for the "
                "administrator password), then rerun this installer: "
                f'sudo "{plugin_python}" -m playwright install-deps chromium'
            ),
            "backup": str(backup_root) if backup_root else None,
            "enabled": False,
            "environment": preflight,
            "next": "install system libraries, then rerun installer",
        }
    enabled = _enable_plugins(hermes_home, runtime_python, hermes_source, hermes_command) if enable_plugins else False
    ok = enabled if enable_plugins else True
    consumed = False
    if consume_profile_envs and ok:
        _consume_sources(consumable)
        consumed = bool(consumable)
    aliases = list(PROFILE_TO_PLUGIN)
    return {
        "ok": ok,
        "installed_profiles": aliases,
        "credentials_imported": {
            alias: imported[plugin] for alias, plugin in PROFILE_TO_PLUGIN.items()
        },
        "backup": str(backup_root) if backup_root else None,
        "enabled": enabled,
        "environment": preflight,
        "browser_smoke": browser_smoke,
        "profile_envs_consumed": consumed,
        "restart_required": False,
        "next": "configure credentials" if not all(imported.values()) else "connect",
    }


def self_test() -> dict:
    with tempfile.TemporaryDirectory(prefix="connect-legal-browser-service-") as raw:
        root = Path(raw)
        legal_docs = root / "legal-docs.env"
        legal_docs_password = 'secret-two\\with"quote'
        legal_docs.write_text(
            "LEGAL_DOCS_LOGIN=user\nLEGAL_DOCS_PASSWORD=" + legal_docs_password + "\n"
            "LEGAL_DOCS_SECONDARY_LOGIN=fallback\n"
            "LEGAL_DOCS_SECONDARY_PASSWORD=secret-three\n"
            "LEGAL_DOCS_LOGIN_URL=https://legal.example/login\n"
            "LEGAL_DOCS_ALLOWED_HOSTS=legal.example\n"
            "LEGAL_DOCS_AI_EXPORT_AUTHORIZED=yes\nLEGAL_DOCS_AUTHORIZATION_REFERENCE=test\n",
            encoding="utf-8",
        )
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture):
            result = install(
                root / "hermes-home",
                Path(sys.executable),
                {"legal": legal_docs},
                install_dependencies=False,
                enable_plugins=False,
            )
        visible = json.dumps(result, ensure_ascii=False) + capture.getvalue()
        if any(secret in visible for secret in (legal_docs_password, "secret-three")):
            raise InstallError("self-test exposed a credential")
        for plugin in PLUGIN_NAMES:
            target = root / "hermes-home" / "plugins" / plugin
            if not (target / "plugin.yaml").is_file():
                raise InstallError(f"self-test did not install {plugin}")
            if os.name != "nt" and (target / ".env").stat().st_mode & 0o077:
                raise InstallError(f"self-test produced insecure permissions for {plugin}")
            if os.name == "nt" and not (target / ".env.acl.sha256").is_file():
                raise InstallError(f"self-test did not secure credential ACL for {plugin}")
        imported_legal_docs = _parse_env(
            root / "hermes-home" / "plugins" / "legal-docs" / ".env"
        )
        if not imported_legal_docs.get("LEGAL_DOCS_SECONDARY_PASSWORD"):
            raise InstallError("self-test did not import the LegalDocs fallback account")
        if imported_legal_docs.get("LEGAL_DOCS_PASSWORD") != legal_docs_password:
            raise InstallError("self-test did not round-trip a quoted credential")
        if (
            imported_legal_docs.get("LEGAL_DOCS_LOGIN_URL")
            != "https://legal.example/login"
            or imported_legal_docs.get("LEGAL_DOCS_ALLOWED_HOSTS") != "legal.example"
        ):
            raise InstallError("self-test did not import the legal service addresses")
        if imported_legal_docs.get("LEGAL_DOCS_HEADLESS") != "yes":
            raise InstallError("self-test did not force headless mode")
        return {"ok": True, "self_test": True, "profiles": list(PROFILE_TO_PLUGIN)}


def _profile_envs(values: list[str]) -> dict[str, Path]:
    parsed: dict[str, Path] = {}
    for raw in values:
        alias, separator, path = raw.partition("=")
        if not separator or not alias or not path:
            raise InstallError("--profile-env must use alias=/absolute/path")
        if alias in parsed:
            raise InstallError(f"duplicate profile alias: {alias}")
        parsed[alias] = Path(path)
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-home", type=Path)
    parser.add_argument("--runtime-python", type=Path)
    parser.add_argument("--hermes-source", type=Path)
    parser.add_argument("--hermes-command", type=Path)
    parser.add_argument("--profile-env", action="append", default=[])
    parser.add_argument("--consume-profile-envs", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--preflight-only", action="store_true")
    modes.add_argument("--configure-only", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        if args.self_test:
            payload = self_test()
        else:
            if args.hermes_home is None:
                parser.error("--hermes-home is required")
            if args.configure_only:
                payload = configure(args.hermes_home, _profile_envs(args.profile_env),
                                    consume_profile_envs=args.consume_profile_envs)
            elif args.runtime_python is None:
                parser.error("--runtime-python is required for installation/preflight")
            elif args.preflight_only:
                payload = runtime_preflight(args.hermes_home, args.runtime_python)
                payload["ok"] = payload["ready_for_install"]
            else:
                payload = install(
                    args.hermes_home,
                    args.runtime_python,
                    _profile_envs(args.profile_env),
                    args.hermes_source,
                    consume_profile_envs=args.consume_profile_envs,
                    hermes_command=args.hermes_command,
                )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload.get("ok") else 1
    except InstallError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    except (OSError, ValueError):
        print(json.dumps({"ok": False, "error": "configuration_io_error"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
