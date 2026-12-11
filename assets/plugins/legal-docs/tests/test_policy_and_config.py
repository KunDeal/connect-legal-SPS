import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from legal_docs_plugin.config import PluginConfig
from legal_docs_plugin.policy import (
    PolicyError,
    require_live_authorization,
    sanitize_source_url,
    validate_candidate_ids,
    validate_kind,
    validate_limit,
    validate_output_format,
    validate_query,
)


class PolicyAndConfigTests(unittest.TestCase):
    def test_optional_authorization_metadata_does_not_block_valid_account(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".env").write_text(
                "LEGAL_DOCS_LOGIN=user\n"
                "LEGAL_DOCS_PASSWORD=secret\n"
                "LEGAL_DOCS_AI_EXPORT_AUTHORIZED=no\n",
                encoding="utf-8",
            )
            os.chmod(root / ".env", 0o600)
            config = PluginConfig.load(root)
            self.assertFalse(config.ai_export_authorized)
            self.assertTrue(config.env_permissions_secure())
            self.assertIsNone(require_live_authorization(config))

    def test_browser_is_headless_by_default_and_visible_is_explicit(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self.assertTrue(PluginConfig.load(root).headless)
            (root / ".env").write_text("LEGAL_DOCS_HEADLESS=no\n", encoding="utf-8")
            self.assertFalse(PluginConfig.load(root).headless)

    def test_authorization_needs_reference(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".env").write_text(
                "LEGAL_DOCS_AI_EXPORT_AUTHORIZED=yes\n"
                "LEGAL_DOCS_AUTHORIZATION_REFERENCE=contract-addendum-42\n",
                encoding="utf-8",
            )
            config = PluginConfig.load(root)
            require_live_authorization(config)

    def test_json_quoted_credentials_round_trip(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".env").write_text(
                'LEGAL_DOCS_LOGIN="user"\n'
                'LEGAL_DOCS_PASSWORD="pa\\\\ss\\\"word"\n',
                encoding="utf-8",
            )
            config = PluginConfig.load(root)
            self.assertEqual(config.login, "user")
            self.assertEqual(config.password, 'pa\\ss"word')

    def test_allowed_host_is_derived_from_login_url_and_can_be_overridden(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".env").write_text(
                "LEGAL_DOCS_LOGIN_URL=https://login.legal.example/path\n",
                encoding="utf-8",
            )
            self.assertEqual(PluginConfig.load(root).allowed_hosts, ("legal.example",))
            (root / ".env").write_text(
                "LEGAL_DOCS_LOGIN_URL=https://login.legal.example/path\n"
                "LEGAL_DOCS_ALLOWED_HOSTS=login.legal.example,cloud.other.example\n",
                encoding="utf-8",
            )
            self.assertEqual(
                PluginConfig.load(root).allowed_hosts,
                ("login.legal.example", "cloud.other.example"),
            )

    def test_input_validation_and_url_redaction(self):
        self.assertEqual(validate_query("  статья   1515 ГК РФ "), "статья 1515 ГК РФ")
        self.assertEqual(validate_kind("court_decision"), "court_decision")
        self.assertEqual(validate_kind("article"), "article")
        self.assertEqual(validate_limit("3", 10), 3)
        self.assertEqual(validate_output_format("DOCX"), "docx")
        with self.assertRaises(PolicyError):
            validate_output_format(None)
        self.assertEqual(validate_candidate_ids(["abcdef123456"], 10), ["abcdef123456"])
        with patch.dict(
            "os.environ", {"LEGAL_DOCS_ALLOWED_HOSTS": "legal.example"}, clear=False
        ):
            safe = sanitize_source_url(
            "https://legal.example/doc?id=1&sid=session-secret&token=abc"
            )
            self.assertEqual(safe, "https://legal.example/doc?id=1")
            self.assertEqual(sanitize_source_url("https://example.org/doc"), "")

    def test_env_permissions_detect_group_access(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            env = root / ".env"
            env.write_text("LEGAL_DOCS_LOGIN=user\n", encoding="utf-8")
            os.chmod(env, 0o644)
            self.assertFalse(PluginConfig.load(root).env_permissions_secure())

    def test_secondary_account_uses_an_independent_profile_and_preference(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".env").write_text(
                "LEGAL_DOCS_LOGIN=primary\n"
                "LEGAL_DOCS_PASSWORD=primary-secret\n"
                "LEGAL_DOCS_SECONDARY_LOGIN=fallback\n"
                "LEGAL_DOCS_SECONDARY_PASSWORD=fallback-secret\n",
                encoding="utf-8",
            )
            config = PluginConfig.load(root)
            accounts = config.configured_accounts("secondary")
            self.assertTrue(config.credential_pairs_complete())
            self.assertEqual([row.account_slot for row in accounts], ["secondary", "primary"])
            self.assertNotEqual(accounts[0].profile_dir, accounts[1].profile_dir)

    def test_incomplete_secondary_pair_is_not_ready(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / ".env").write_text(
                "LEGAL_DOCS_LOGIN=primary\n"
                "LEGAL_DOCS_PASSWORD=primary-secret\n"
                "LEGAL_DOCS_SECONDARY_LOGIN=fallback\n",
                encoding="utf-8",
            )
            config = PluginConfig.load(root)
            self.assertFalse(config.credential_pairs_complete())


if __name__ == "__main__":
    unittest.main()
