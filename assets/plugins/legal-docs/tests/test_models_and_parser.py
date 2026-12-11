import os
import unittest
from pathlib import Path

from legal_docs_plugin.browser_adapter import LOGOUT_RE, SEARCH_PROGRESS_RE
from legal_docs_plugin.models import classify_document, infer_profile_fields
from legal_docs_plugin.parser import candidates_from_html, candidates_from_records

FIXTURE = Path(__file__).parent / "fixtures" / "search_results.html"


class ModelsAndParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._store_old_hosts = os.environ.get("LEGAL_DOCS_ALLOWED_HOSTS")
        os.environ["LEGAL_DOCS_ALLOWED_HOSTS"] = "legal.example"

    @classmethod
    def tearDownClass(cls):
        if cls._store_old_hosts is None:
            os.environ.pop("LEGAL_DOCS_ALLOWED_HOSTS", None)
        else:
            os.environ["LEGAL_DOCS_ALLOWED_HOSTS"] = cls._store_old_hosts

    def test_detects_server_side_search_progress_page(self):
        self.assertIsNotNone(SEARCH_PROGRESS_RE.search("Поиск документов..."))
        self.assertIsNotNone(SEARCH_PROGRESS_RE.search("поиск документа"))
        self.assertIsNone(SEARCH_PROGRESS_RE.search("Результаты поиска"))

    def test_logout_control_match_is_exact(self):
        self.assertIsNotNone(LOGOUT_RE.search("Выйти"))
        self.assertIsNotNone(LOGOUT_RE.search("Сменить пользователя"))
        self.assertIsNone(LOGOUT_RE.search("Выйти из документа"))

    def test_classifies_supported_document_types(self):
        self.assertEqual(
            classify_document("Федеральный закон от 01.01.2026 № 1-ФЗ"),
            "regulation",
        )
        self.assertEqual(
            classify_document("Решение суда по делу № А40-123/2026"),
            "court_decision",
        )
        self.assertEqual(classify_document("Комментарий эксперта"), "article")
        self.assertEqual(
            classify_document("Конституция Российской Федерации"),
            "regulation",
        )
        self.assertEqual(
            classify_document("Статья: анализ судебной практики"),
            "article",
        )
        self.assertEqual(
            classify_document(
                'Обработка персональных данных (Иванов И.И.) '
                '("Трудовое право", 2026, N 4)'
            ),
            "article",
        )
        self.assertEqual(
            classify_document(
                '"Конституция Российской Федерации. Доктринальный комментарий"'
            ),
            "article",
        )
        self.assertEqual(classify_document("Статья 42. Авторские произведения"), "other")
        self.assertEqual(
            classify_document(
                'Постановление Правительства РФ от 31.12.2020 N 2463 "Об утверждении Правил продажи товаров"'
            ),
            "regulation",
        )
        self.assertEqual(
            classify_document(
                'Постановление Правительства Москвы от 12.12.2023 N 2463-ПП'
            ),
            "regulation",
        )
        self.assertEqual(
            classify_document(
                'Постановление Пленума ВАС РФ от 22.10.1997 N 18'
            ),
            "court_decision",
        )

    def test_extracts_only_legal_links(self):
        candidates = candidates_from_html(
            FIXTURE.read_text(encoding="utf-8"),
            "https://legal.example/search",
            "both",
        )
        self.assertEqual(len(candidates), 2)
        kinds = {item.document_kind for item in candidates}
        self.assertEqual(kinds, {"regulation", "court_decision"})
        self.assertTrue(all("sid=" not in item.source_url for item in candidates))
        self.assertTrue(all(len(item.candidate_id) == 20 for item in candidates))

    def test_kind_filter(self):
        candidates = candidates_from_html(
            FIXTURE.read_text(encoding="utf-8"),
            "https://legal.example/search",
            "regulation",
        )
        self.assertEqual([item.document_kind for item in candidates], ["regulation"])

    def test_article_filter_is_explicit_and_does_not_change_both(self):
        html = FIXTURE.read_text(encoding="utf-8")
        articles = candidates_from_html(
            html,
            "https://legal.example/search",
            "article",
        )
        both = candidates_from_html(
            html,
            "https://legal.example/search",
            "both",
        )
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].document_kind, "article")
        self.assertEqual(len(both), 2)
        self.assertNotIn("article", {item.document_kind for item in both})

    def test_ignores_fragments_and_deduplicates_document_identity(self):
        records = [
            {
                "href": "https://legal.example/cloud/cgi/online.cgi?req=doc&base=LAW&n=1&dst=100",
                "text": "Конституция Российской Федерации",
                "snippet": "Основной документ",
            },
            {
                "href": "https://legal.example/cloud/cgi/online.cgi?req=doc&base=LAW&n=1&dst=200",
                "text": "абз. 2 п. 1 ст. 53",
                "snippet": "Конституция Российской Федерации",
            },
            {
                "href": "https://legal.example/cloud/cgi/online.cgi?req=doc&base=CJI&n=2",
                "text": "Статья: Обзор судебной практики",
                "snippet": "Решение суда по делу № А40-1/2026",
            },
        ]
        candidates = candidates_from_records(
            records,
            "https://legal.example/",
            "both",
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].title, "Конституция Российской Федерации")

    def test_infers_profile_without_inventing_fields(self):
        fields = infer_profile_fields(
            "Решение суда от 01.02.2026 по делу № А40-12345/2026",
            "",
            "court_decision",
        )
        self.assertEqual(fields["case_number"], "А40-12345/2026")
        self.assertEqual(fields["decision_date"], "01.02.2026")
        self.assertIsNone(fields["court"])

        article_fields = infer_profile_fields(
            'Статья: Обработка персональных данных (Иванов И.И.) '
            '("Трудовое право", 2026, N 4)',
            "",
            "article",
        )
        self.assertEqual(article_fields["authors"], "Иванов И.И.")
        self.assertEqual(article_fields["publication"], "Трудовое право")
        self.assertEqual(article_fields["publication_year"], "2026")

        latin_court = infer_profile_fields(
            "Определение ВС РФ от 02.12.2026 N 301-ЭС26-9531 по делу N А17-6427/2022",
            "",
            "court_decision",
        )
        self.assertEqual(latin_court["case_number"], "А17-6427/2022")
        self.assertEqual(latin_court["decision_date"], "02.12.2026")

        latin_law = infer_profile_fields(
            'Гражданский кодекс РФ от 30.11.1994 N51-ФЗ',
            "Текст JSON 5 и NATO 123",
            "regulation",
        )
        self.assertEqual(latin_law["act_number"], "51-ФЗ")

        false_positive = infer_profile_fields(
            "Общий документ без номера",
            "Пример JSON 5 и NATO 123 в тексте",
            "regulation",
        )
        self.assertIsNone(false_positive["act_number"])


if __name__ == "__main__":
    unittest.main()
