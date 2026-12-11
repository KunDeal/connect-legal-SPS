import unittest
from unittest.mock import patch

from legal_docs_plugin.browser_adapter import detect_access_restriction
from legal_docs_plugin.browser_runtime import playwright_proxy_settings


class BrowserAdapterTests(unittest.TestCase):
    def test_detects_account_in_use_before_generic_access_restriction(self):
        restriction = detect_access_restriction(
            "Ограничение доступа\nУчетная запись занята."
        )
        self.assertIsNotNone(restriction)
        self.assertEqual(restriction[0], "account_in_use")

    def test_does_not_flag_normal_page_text(self):
        self.assertIsNone(detect_access_restriction("Быстрый поиск Легальная справочно-правовая система"))

    def test_detects_rejected_credentials_for_fast_account_fallback(self):
        restriction = detect_access_restriction(
            "Неверно указаны данные для входа в систему."
        )
        self.assertEqual(restriction[0], "login_failed")

    def test_detects_browser_check_without_misclassifying_it_as_captcha(self):
        restriction = detect_access_restriction(
            "Checking your browser before continuing"
        )
        self.assertEqual(restriction[0], "anti_bot_gate")

    def test_proxy_settings_split_credentials_without_logging_them(self):
        with patch.dict(
            "os.environ",
            {
                "HTTPS_PROXY": "http://proxy-user:proxy-pass@127.0.0.1:8080",
                "NO_PROXY": "localhost,127.0.0.1",
            },
            clear=True,
        ):
            settings = playwright_proxy_settings()
        self.assertEqual(settings["server"], "http://127.0.0.1:8080")
        self.assertEqual(settings["username"], "proxy-user")
        self.assertEqual(settings["password"], "proxy-pass")
        self.assertEqual(settings["bypass"], "localhost,127.0.0.1")

    def test_extract_text_from_docx_preserves_order_and_rejects_html(self):
        import tempfile, zipfile
        from pathlib import Path
        from legal_docs_plugin.browser_adapter import extract_text_from_docx

        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body>'
            '<w:p><w:r><w:t>Статья\xa0395.</w:t></w:r></w:p>'
            '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Колонка 1</w:t></w:r></w:p></w:tc>'
            '<w:tc><w:p><w:r><w:t>Колонка 2</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
            '<w:p><w:r><w:t>Пункт 6. Снижение.</w:t></w:r></w:p>'
            '</w:body></w:document>'
        )
        with tempfile.TemporaryDirectory() as raw:
            docx_path = Path(raw) / "sample.docx"
            with zipfile.ZipFile(docx_path, "w") as zf:
                zf.writestr("word/document.xml", xml)
            extracted = extract_text_from_docx(docx_path)
            self.assertEqual(extracted, "Статья 395.\n\nКолонка 1 | Колонка 2\n\nПункт 6. Снижение.")

            fake = Path(raw) / "error.docx"
            fake.write_text("<html><body>Error 500</body></html>", encoding="utf-8")
            with self.assertRaises(ValueError):
                extract_text_from_docx(fake)

    def test_account_failure_guidance_single_and_dual_account(self):
        from legal_docs_plugin.worker import _account_failure

        single_no_sec = _account_failure(
            [{"account_slot": "primary", "code": "account_in_use", "message": "Account active."}],
            has_secondary=False,
        )
        self.assertEqual(single_no_sec.code, "account_in_use")
        self.assertIn("LEGAL_DOCS_SECONDARY_LOGIN", str(single_no_sec))

        single_with_sec = _account_failure(
            [{"account_slot": "primary", "code": "account_in_use", "message": "Account active."}],
            has_secondary=True,
        )
        self.assertNotIn("LEGAL_DOCS_SECONDARY_LOGIN", str(single_with_sec))

        both = _account_failure(
            [
                {"account_slot": "primary", "code": "account_in_use", "message": "busy"},
                {"account_slot": "secondary", "code": "account_in_use", "message": "busy"},
            ],
            has_secondary=True,
        )
        self.assertEqual(both.code, "accounts_exhausted")
        self.assertIn("click Logout", str(both))


if __name__ == "__main__":
    unittest.main()
