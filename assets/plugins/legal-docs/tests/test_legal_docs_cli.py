import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]


class LegalDocsCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="legal cli test ")
        self.root = Path(self.temporary.name) / "plugin"
        shutil.copytree(PLUGIN, self.root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (self.root / ".env").write_text(
            'LEGAL_DOCS_LOGIN="tester"\nLEGAL_DOCS_PASSWORD="private-cli-secret"\n'
            'LEGAL_DOCS_LOGIN_URL="https://legal.example/login"\n', encoding="utf-8",
        )
        (self.root / ".env").chmod(0o600)
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        spec = importlib.util.spec_from_file_location("test_legal_cli", self.root / "scripts" / "legal_docs_cli.py")
        self.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cli)
        self.tools = self.cli._load_tools()
        self.tools.STATUS_WAIT_SECONDS = 0
        self.store = self.tools.JobStore(self.tools.PluginConfig.load(self.root))

    def tearDown(self):
        self.environment.stop()
        if str(self.root) in sys.path:
            sys.path.remove(str(self.root))
        for name in list(sys.modules):
            if name.startswith("_legal_docs_cli_"):
                del sys.modules[name]
        self.temporary.cleanup()

    def invoke(self, *args):
        capture = io.StringIO()
        with patch.object(sys, "argv", ["legal_docs_cli.py", *args]), contextlib.redirect_stdout(capture):
            code = self.cli.main()
        self.assertNotIn("private-cli-secret", capture.getvalue())
        return code, json.loads(capture.getvalue())

    def test_search_creates_same_job_as_tool_without_browser(self):
        with patch.object(self.tools.JobStore, "launch", return_value=os.getpid()) as launch:
            code, payload = self.invoke("search", "--query", "судебная практика", "--kind", "court_decision", "--limit", "3")
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "queued")
        launch.assert_called_once_with(payload["job_id"])
        job = self.store.read(payload["job_id"])
        self.assertEqual(job["request"], {"query": "судебная практика", "document_kind": "court_decision", "limit": 3})
        code, status = self.invoke("status", "--job-id", payload["job_id"])
        self.assertEqual(code, 0)
        self.assertEqual(status["status"], "queued")
        self.assertNotIn("error", status)

    def test_check_json_matches_handler_and_process_startup(self):
        code, payload = self.invoke("check")
        self.assertEqual(code, 0)
        self.assertEqual(payload, json.loads(self.tools.docsearch_check()))
        result = subprocess.run([sys.executable, str(self.root / "scripts" / "legal_docs_cli.py"), "check"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), payload)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-cli-secret", result.stdout)

    def test_connect_and_collect_delegate_to_existing_handlers(self):
        search_id = "search-abcdef123456"
        self.store.save_search({"search_id": search_id, "candidates": [
            {"candidate_id": "abcdef123456"}, {"candidate_id": "abcdef123457"},
        ]})
        with patch.object(self.tools.JobStore, "launch", return_value=os.getpid()):
            code, connection = self.invoke("connect")
            self.assertEqual(code, 0)
            self.assertEqual(self.store.read(connection["job_id"])["operation"], "connect")
            code, collection = self.invoke("collect", "--search-id", search_id, "--candidate-ids", "abcdef123456,abcdef123457", "--format", "markdown")
            self.assertEqual(code, 0)
            request = self.store.read(collection["job_id"])["request"]
            self.assertEqual(request, {"search_id": search_id, "candidate_ids": ["abcdef123456", "abcdef123457"], "output_format": "markdown"})
        code, payload = self.invoke("collect", "--search-id", search_id, "--candidate-ids", "abcdef123458", "--format", "docx")
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "candidate_not_found")

    def test_status_wait_observes_terminal_job_and_preserves_json(self):
        job = self.store.new_job("search", {"query": "тест"})
        original = self.tools.docsearch_job_status
        completion = threading.Timer(0.05, lambda: self.store.update(
            job["job_id"], status="succeeded", result={"candidates": []},
        ))
        completion.start()
        try:
            code, payload = self.invoke("status", "--job-id", job["job_id"], "--wait", "1")
        finally:
            completion.join()
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(payload, json.loads(original({"job_id": job["job_id"]})))
        self.assertEqual(self.tools.STATUS_WAIT_SECONDS, 0)

    def test_status_failed_and_missing_jobs_return_json_errors(self):
        job = self.store.new_job("connect", {})
        self.store.update(job["job_id"], status="failed", error={"code": "ui_changed", "message": "UI changed"})
        code, payload = self.invoke("status", "--job-id", job["job_id"], "--wait", "600")
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "ui_changed")
        code, payload = self.invoke("status", "--job-id", "search-abcdef123456")
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "job_not_found")

    def test_wait_is_capped_at_600_and_returns_running_job_on_timeout(self):
        payload = json.dumps({"ok": True, "status": "running"})
        with patch.object(self.tools, "docsearch_job_status", return_value=payload), \
             patch.object(self.cli.time, "monotonic", side_effect=[100.0, 100.0, 701.0]):
            response = self.cli._status(self.tools, "search-abcdef123456", 99999)
        self.assertEqual(response, payload)
        self.assertEqual(self.tools.STATUS_WAIT_SECONDS, 0)


if __name__ == "__main__":
    unittest.main()
