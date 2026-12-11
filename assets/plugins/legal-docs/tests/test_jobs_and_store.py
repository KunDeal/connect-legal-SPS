import tempfile
import os
import unittest
import zipfile
from pathlib import Path

from legal_docs_plugin.config import PluginConfig
from legal_docs_plugin.jobs import JobStore
from legal_docs_plugin.store import Catalog, RunOutput, sha256_file


class JobsAndStoreTests(unittest.TestCase):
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

    def _config(self, root: Path) -> PluginConfig:
        (root / ".env").write_text(
            "LEGAL_DOCS_OUTPUT_DIR={0}\n".format(root / "exports"),
            encoding="utf-8",
        )
        return PluginConfig.load(root)

    def test_job_round_trip_and_search_storage(self):
        with tempfile.TemporaryDirectory() as raw:
            config = self._config(Path(raw))
            store = JobStore(config)
            job = store.new_job("search", {"query": "тест"})
            loaded = store.read(job["job_id"])
            self.assertEqual(loaded["status"], "queued")
            updated = store.update(job["job_id"], status="running")
            self.assertEqual(updated["status"], "running")

            search = {"search_id": "search-abcdef123456", "candidates": []}
            path = store.save_search(search)
            self.assertTrue(path.exists())
            self.assertEqual(store.read_search(search["search_id"]), search)
            connection = store.save_connection({"status": "connected"})
            self.assertEqual(connection.name, "connection.json")
            self.assertTrue(connection.exists())

    def test_recent_account_conflict_is_detected(self):
        with tempfile.TemporaryDirectory() as raw:
            config = self._config(Path(raw))
            store = JobStore(config)
            job = store.new_job("search", {"query": "тест"})
            store.update(
                job["job_id"],
                status="failed",
                error={"code": "account_in_use", "message": "occupied"},
            )
            found = store.recent_terminal_error("account_in_use")
            self.assertEqual(found["job_id"], job["job_id"])
            self.assertIsNone(store.recent_terminal_error("ui_changed"))

    def test_catalog_and_zip(self):
        with tempfile.TemporaryDirectory() as raw:
            config = self._config(Path(raw))
            output = RunOutput(config, "товарный знак")
            text = output.root / "document.txt"
            text.write_text("legal text", encoding="utf-8")
            checksum = sha256_file(text)

            catalog = Catalog(config)
            self.assertIsNone(catalog.find("https://legal.example/doc/1"))
            catalog.add(
                "https://legal.example/doc/1",
                checksum,
                str(text),
                "Документ",
                "regulation",
                "2026-08-06T00:00:00+00:00",
            )
            self.assertEqual(
                catalog.find("https://legal.example/doc/1")["sha256"],
                checksum,
            )

            first_url = (
                "https://legal.example/cloud/cgi/online.cgi?"
                "req=doc&base=LAW&n=42&cacheid=one&rnd=first&dst=100"
            )
            second_url = (
                "https://legal.example/cloud/cgi/online.cgi?"
                "req=doc&base=LAW&n=42&cacheid=two&rnd=second&dst=200"
            )
            catalog.add(
                first_url,
                checksum,
                str(text),
                "Закон",
                "regulation",
                "2026-08-06T00:00:00+00:00",
            )
            self.assertEqual(catalog.find(second_url)["sha256"], checksum)

            manifest = output.write_manifest({"documents": []})
            archive = output.build_zip([text, manifest])
            with zipfile.ZipFile(archive) as zipped:
                self.assertEqual(set(zipped.namelist()), {"document.txt", "manifest.json"})

    def test_append_ext_preserves_dots_and_safe_name_utf8(self):
        from legal_docs_plugin.store import append_ext, safe_name

        with tempfile.TemporaryDirectory() as raw:
            config = self._config(Path(raw))
            output = RunOutput(config, "тест")
            base = output.root / "01_Определение от 02.12.2026"
            md = output.write_markdown(base, "Заголовок", "https://legal.example/doc/1", "Текст")
            self.assertEqual(md.name, "01_Определение от 02.12.2026.md")
            self.assertEqual(append_ext(base, ".docx").name, "01_Определение от 02.12.2026.docx")
            self.assertTrue(safe_name("CON").startswith("_"))
            long_cyr = "А" * 200
            self.assertLessEqual(len(safe_name(long_cyr).encode("utf-8")), 160)

    def test_catalog_composite_pk_migration_and_missing_file(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as raw:
            config = self._config(Path(raw))
            config.state_dir.mkdir(parents=True, exist_ok=True)
            db = config.state_dir / "catalog.sqlite3"
            # Create legacy single-column PK schema before opening Catalog
            conn = sqlite3.connect(str(db))
            conn.execute(
                "CREATE TABLE documents (source_url TEXT PRIMARY KEY, sha256 TEXT NOT NULL, "
                "local_path TEXT NOT NULL, title TEXT NOT NULL, document_kind TEXT NOT NULL, "
                "retrieved_at TEXT NOT NULL, output_format TEXT NOT NULL DEFAULT '')"
            )
            f_docx = Path(raw) / "a.docx"
            f_md = Path(raw) / "a.md"
            f_docx.write_text("docx", encoding="utf-8")
            f_md.write_text("md", encoding="utf-8")
            conn.execute(
                "INSERT INTO documents VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("https://legal.example/doc/9", "h1", str(f_docx), "T", "regulation", "2026-01-01", "docx"),
            )
            conn.commit()
            conn.close()

            catalog = Catalog(config)
            catalog.add(
                "https://legal.example/doc/9",
                "h2",
                str(f_md),
                "T",
                "regulation",
                "2026-01-02",
                output_format="markdown",
            )
            # Reopen catalog to verify commit survived closing
            catalog2 = Catalog(config)
            self.assertEqual(catalog2.find("https://legal.example/doc/9", "docx")["sha256"], "h1")
            self.assertEqual(catalog2.find("https://legal.example/doc/9", "markdown")["sha256"], "h2")
            f_md.unlink()
            self.assertIsNone(
                catalog2.find("https://legal.example/doc/9", "markdown", require_existing_file=True)
            )


if __name__ == "__main__":
    unittest.main()
