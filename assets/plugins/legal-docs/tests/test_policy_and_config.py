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

    def test_search_limit_up_to_30_while_collection_stays_capped_at_10(self):
        import schemas

        self.assertEqual(schemas.DOCSEARCH_START_SEARCH["parameters"]["properties"]["limit"]["maximum"], 30)
        self.assertEqual(validate_limit(1, 30), 1)
        self.assertEqual(validate_limit(30, 30), 30)
        self.assertEqual(validate_limit(30, 50), 30)
        with self.assertRaises(PolicyError):
            validate_limit(31, 30)
        with self.assertRaises(PolicyError):
            validate_limit(0, 30)

        ids_11 = [f"{i:012x}" for i in range(11)]
        with self.assertRaises(PolicyError):
            validate_candidate_ids(ids_11, 30)
        self.assertEqual(len(validate_candidate_ids(ids_11[:10], 30)), 10)

    def test_v5_config_defaults_and_clamping(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            default_cfg = PluginConfig.load(root)
            self.assertEqual(default_cfg.max_search_candidates, 30)
            self.assertEqual(default_cfg.search_timeout_seconds, 75.0)

            (root / ".env").write_text(
                "LEGAL_DOCS_MAX_SEARCH_CANDIDATES=999\n"
                "LEGAL_DOCS_SEARCH_TIMEOUT_SECONDS=5\n",
                encoding="utf-8",
            )
            clamped = PluginConfig.load(root)
            self.assertEqual(clamped.max_search_candidates, 30)
            self.assertEqual(clamped.search_timeout_seconds, 15.0)

            (root / ".env").write_text(
                "LEGAL_DOCS_MAX_SEARCH_CANDIDATES=20\n"
                "LEGAL_DOCS_SEARCH_TIMEOUT_SECONDS=250\n",
                encoding="utf-8",
            )
            clamped_hi = PluginConfig.load(root)
            self.assertEqual(clamped_hi.max_search_candidates, 20)
            self.assertEqual(clamped_hi.search_timeout_seconds, 180.0)


if __name__ == "__main__":
    unittest.main()
