import unittest.mock
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import import_credentials as credentials
import install_connectors as installer


class CredentialTests(unittest.TestCase):
    def test_all_labels_separators_and_quotes(self):
        for login_label, password_label in (
            ("LEGAL_DOCS_LOGIN", "LEGAL_DOCS_PASSWORD"),
            ("логин", "пароль"), ("LOGIN", "PASSWORD"), ("login", "pass"),
        ):
            for separator in (": ", "=", " - ", " ", "\t"):
                with self.subTest(label=login_label, separator=separator):
                    text = f'{login_label}{separator}"tester"\n{password_label}{separator}\'secret-42\''
                    self.assertEqual(credentials.parse_credentials(text), ("tester", "secret-42"))
        for text in (" tester \r\n secret-42 ", "tester secret-42", "tester/secret-42", "tester;secret-42",
                     "tester; secret-42", "tester / secret-42", "tester\tsecret-42"):
            self.assertEqual(credentials.parse_credentials(text), ("tester", "secret-42"))
        self.assertEqual(credentials.parse_credentials(
            '# Comment\nAccount for access:\nлогин: tester\nпароль: "secret with spaces"\nThank you'
        ), ("tester", "secret with spaces"))
        self.assertEqual(credentials.parse_credentials(
            'LEGAL_DOCS_LOGIN="tester"\nLEGAL_DOCS_PASSWORD="escaped\\\\backslash\\\"quote"'
        ), ("tester", 'escaped\\backslash"quote'))

    def test_ambiguous_or_incomplete_input_is_rejected(self):
        for text in ("", "one", "one\ntwo\nthree", "one two three", "a/b/c",
                     "login: a", "pass: b", "login: a\nlogin: c\npassword: b",
                     "логин: \nпароль: b", "a;b/c", "a;", "a\x00\nb"):
            with self.subTest(sample_index=len(text)):
                with self.assertRaisesRegex(credentials.CredentialError, "^credentials_not_recognized$"):
                    credentials.parse_credentials(text)

    def test_encodings(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "input.txt"
            for encoding in ("utf-8", "utf-8-sig", "cp1251"):
                source.write_bytes("ЛОГИН: юзер\r\nПАРОЛЬ: сложный-пароль".encode(encoding))
                self.assertEqual(credentials.read_credentials(source), ("юзер", "сложный-пароль"))

    def run_importer(self, args, stdin=None):
        result = subprocess.run([sys.executable, str(SCRIPTS / "import_credentials.py"), *args],
                                input=stdin, capture_output=True, text=True)
        self.assertEqual(result.stderr, "")
        return result, json.loads(result.stdout)

    def test_stdin_privacy_and_permissions(self):
        with tempfile.TemporaryDirectory() as raw:
            result, payload = self.run_importer(
                ["--hermes-home", raw, "--login-url", "https://legal.example/login", "--stdin"],
                json.dumps({"login": "tester", "password": 'private-\\"пароль'}),
            )
            self.assertEqual(result.returncode, 0)
            self.assertNotIn("private-", result.stdout + result.stderr)
            self.assertEqual(payload["login_masked"], "te***")
            target = Path(payload["import_file"])
            self.assertEqual(installer._parse_env(target)["LEGAL_DOCS_PASSWORD"], 'private-\\"пароль')
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
            else:
                self.assertTrue(target.with_name(target.name + ".acl.sha256").exists())

    def test_file_deleted_only_on_success_and_no_secret_in_errors(self):
        with tempfile.TemporaryDirectory() as raw:
            source = Path(raw) / "input.txt"
            source.write_text("tester\nprivate-secret", encoding="utf-8")
            base = ["--hermes-home", raw, "--from-file", str(source), "--delete-source"]
            result, payload = self.run_importer([*base, "--login-url", "http://legal.example"])
            self.assertFalse(payload["ok"])
            self.assertTrue(source.exists())
            self.assertNotIn("private-secret", result.stdout + result.stderr)
            result, payload = self.run_importer([*base, "--login-url", "https://legal.example"])
            self.assertTrue(payload["source_deleted"])
            self.assertFalse(source.exists())
            source.write_text("private-secret", encoding="utf-8")
            result, payload = self.run_importer([*base, "--login-url", "https://legal.example"])
            self.assertEqual(payload["error"], "credentials_not_recognized")
            self.assertNotIn("private-secret", result.stdout + result.stderr)
            self.assertTrue(source.exists())

    def test_invalid_stdin_and_arguments_are_json_only(self):
        with tempfile.TemporaryDirectory() as raw:
            base = ["--hermes-home", raw, "--login-url", "https://legal.example", "--stdin"]
            for value in ('{"login":"tester","password":null}', '[]', '{private-secret',
                          '{"login":"tester","password":""}'):
                result, payload = self.run_importer(base, value)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(payload["error"], "credentials_not_recognized")
                self.assertNotIn("private-secret", result.stdout + result.stderr)
            result, payload = self.run_importer([*base, "--from-file", "private-secret"])
            self.assertEqual(payload["error"], "invalid_arguments")
            self.assertNotIn("private-secret", result.stdout + result.stderr)

    def test_invalid_urls_never_write_credentials(self):
        with tempfile.TemporaryDirectory() as raw:
            for url in ("http://legal.example", "https://", "https://u:p@legal.example",
                        "https://legal.example:invalid", "https://legal.example/white space"):
                with self.assertRaises(credentials.CredentialError):
                    credentials.import_credentials(Path(raw), url, ("tester", "secret"))
            self.assertFalse((Path(raw) / "imports").exists())


class InstallerTests(unittest.TestCase):
    def fresh_install(self, root, **kwargs):
        return installer.install(root, Path(sys.executable), {},
                                 install_dependencies=False, enable_plugins=False, **kwargs)

    def test_install_without_credentials_and_lazy_backup(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "hermes"
            result = self.fresh_install(root)
            self.assertTrue(result["ok"])
            self.assertEqual(result["credentials_imported"], {"legal": False})
            self.assertEqual(result["next"], "configure credentials")
            self.assertIsNone(result["backup"])
            self.assertFalse((root / "backups").exists())
            plugin = root / "plugins" / "legal-docs"
            (plugin / "old.txt").write_text("old")
            result = self.fresh_install(root)
            backup = Path(result["backup"])
            self.assertEqual((backup / "legal-docs" / "old.txt").read_text(), "old")
            self.assertFalse((plugin / "old.txt").exists())

    def test_configure_only_cli_preserves_runtime_and_browser_state(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "hermes"
            self.fresh_install(root)
            plugin = root / "plugins" / "legal-docs"
            (plugin / ".venv").mkdir()
            (plugin / ".venv" / "unchanged").write_text("venv")
            (plugin / "state").mkdir()
            (plugin / "state" / "connection.json").write_text("saved")
            (plugin / ".env").write_text("old env")
            imported = credentials.import_credentials(root, "https://legal.example/login", ("tester", "private-secret"))
            source = Path(imported["import_file"])
            with source.open("a", encoding="utf-8") as stream:
                stream.write('UNKNOWN_SECRET="unwanted"\nLEGAL_DOCS_HEADLESS="no"\n')
            result = subprocess.run([
                sys.executable, str(SCRIPTS / "install_connectors.py"),
                "--hermes-home", str(root), "--configure-only", "--profile-env", f"legal={source}",
                "--consume-profile-envs",
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stderr, "")
            payload = json.loads(result.stdout)
            self.assertTrue(payload["configured"])
            self.assertEqual(payload["credentials_imported"], {"legal": True})
            self.assertTrue(payload["profile_envs_consumed"])
            self.assertNotIn("private-secret", result.stdout + result.stderr)
            self.assertFalse(source.exists())
            env = installer._parse_env(plugin / ".env")
            self.assertEqual(env["LEGAL_DOCS_PASSWORD"], "private-secret")
            self.assertEqual(env["LEGAL_DOCS_HEADLESS"], "yes")
            self.assertNotIn("UNKNOWN_SECRET", env)
            self.assertEqual((plugin / ".venv" / "unchanged").read_text(), "venv")
            self.assertEqual((plugin / "state" / "connection.json").read_text(), "saved")
            self.assertFalse((root / "backups").exists())

    def test_failed_atomic_write_leaves_old_env(self):
        with tempfile.TemporaryDirectory() as raw:
            destination = Path(raw) / ".env"
            destination.write_text("old value")
            with patch.object(installer.os, "replace", side_effect=OSError("failed")):
                with self.assertRaises(OSError):
                    installer._atomic_write_env(destination, "private-secret")
            self.assertEqual(destination.read_text(), "old value")
            self.assertEqual(list(Path(raw).iterdir()), [destination])

    def test_configure_missing_plugin_or_keys_preserves_source_and_env(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "hermes"
            imported = credentials.import_credentials(root, "https://legal.example", ("tester", "secret"))
            source = Path(imported["import_file"])
            with self.assertRaises(installer.InstallError):
                installer.configure(root, {"legal": source}, consume_profile_envs=True)
            self.assertTrue(source.exists())
            self.fresh_install(root)
            destination = root / "plugins" / "legal-docs" / ".env"
            destination.write_text("old env")
            source.write_text("LEGAL_DOCS_LOGIN=tester")
            with self.assertRaises(installer.InstallError):
                installer.configure(root, {"legal": source}, consume_profile_envs=True)
            self.assertEqual(destination.read_text(), "old env")
            self.assertTrue(source.exists())

    def test_refuses_consuming_external_source_before_configuration(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "hermes"
            self.fresh_install(root)
            source = Path(raw) / "external.env"
            source.write_text("LEGAL_DOCS_LOGIN=tester")
            with self.assertRaises(installer.InstallError):
                installer.configure(root, {"legal": source}, consume_profile_envs=True)
            self.assertTrue(source.exists())
            self.assertFalse((root / "plugins" / "legal-docs" / ".env").exists())

    def fake_launcher(self, root):
        capture = root / "arguments.json"
        script = root / "fake_launcher.py"
        script.write_text(
            "import json,os,sys\nfrom pathlib import Path\n"
            f"Path({str(capture)!r}).write_text(json.dumps([sys.argv[1:],os.environ.get('HERMES_HOME')]))\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            launcher = root / "hermes.cmd"
            launcher.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n')
        else:
            launcher = script
            script.write_text(f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"), encoding="utf-8")
            script.chmod(0o700)
        return launcher, capture

    def test_hermes_command_with_home_and_exact_arguments(self):
        with tempfile.TemporaryDirectory(prefix="launcher space ") as raw:
            root = Path(raw)
            launcher, capture = self.fake_launcher(root)
            home = root / "hermes home"
            # A supplied launcher takes precedence over an unavailable source checkout.
            self.assertTrue(installer._enable_plugins(home, Path(sys.executable), root / "missing", launcher))
            args, actual_home = json.loads(capture.read_text())
            self.assertEqual(args, ["plugins", "enable", "--no-allow-tool-override", "legal-docs"])
            self.assertEqual(actual_home, str(home))

    def test_legacy_fallback_to_path_launcher(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            launcher, capture = self.fake_launcher(root)
            with patch.object(installer.shutil, "which", return_value=str(launcher)):
                self.assertTrue(installer._enable_plugins(root, root / "missing-python", None))
            self.assertTrue(capture.exists())
            with patch.object(installer.shutil, "which") as which:
                self.assertFalse(installer._enable_plugins(root, Path(sys.executable), None, root / "missing-hermes"))
                which.assert_not_called()

    def test_main_passes_hermes_command_to_install(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            launcher, capture = self.fake_launcher(root)
            stdout = io.StringIO()
            with patch.object(installer, "_install_dependencies"), \
                 patch.object(installer, "_browser_smoke", return_value={"ok": True}), \
                 patch.object(sys, "argv", ["install_connectors.py", "--hermes-home", str(root / "hermes"),
                                          "--runtime-python", sys.executable, "--hermes-command", str(launcher)]), \
                 contextlib.redirect_stdout(stdout):
                code = installer.main()
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(stdout.getvalue())["enabled"])
            self.assertTrue(capture.exists())

    def test_missing_linux_browser_libraries_stop_before_smoke(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            smoke = unittest.mock.MagicMock(return_value={"ok": True})
            with patch.object(installer, "_install_dependencies"), \
                 patch.object(installer, "_linux_missing_browser_libraries",
                              return_value=["libnspr4.so", "libnss3.so"]), \
                 patch.object(installer, "_browser_smoke", smoke):
                result = installer.install(root / "hermes", Path(sys.executable), {},
                                           enable_plugins=False)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "system_libraries_missing")
            self.assertIn("install-deps chromium", result["user_action"])
            self.assertEqual(result["missing_libraries"]["legal-docs"], ["libnspr4.so", "libnss3.so"])
            smoke.assert_not_called()
            self.assertTrue((root / "hermes" / "plugins" / "legal-docs" / "plugin.yaml").is_file())

    def test_windows_acl_command_and_failure(self):
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "legal.env"
            target.write_text("synthetic")
            with patch.dict(os.environ, {"USERNAME": "TestUser"}), \
                 patch.object(installer.subprocess, "run") as run:
                run.return_value.returncode = 0
                installer._restrict_windows_acl(target)
                args = run.call_args.args[0]
                self.assertEqual(args[:4], ["icacls", str(target), "/inheritance:r", "/grant:r"])
                self.assertIn("TestUser:(F)", args)
                installer._restrict_windows_acl(target.parent, directory=True)
                self.assertIn("TestUser:(OI)(CI)(F)", run.call_args.args[0])
                run.return_value.returncode = 1
                with self.assertRaises(installer.InstallError):
                    installer._restrict_windows_acl(target)


if __name__ == "__main__":
    unittest.main()
