import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]


class FakeContext:
    def __init__(self):
        self.tools = []
        self.skills = []

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)

    def register_skill(self, name, path, description=""):
        self.skills.append((name, Path(path), description))


class PluginRegistrationTests(unittest.TestCase):
    def test_registers_five_tools_without_a_competing_skill(self):
        spec = importlib.util.spec_from_file_location(
            "legal_docs_test_plugin",
            PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)

        context = FakeContext()
        module.register(context)
        names = {row["name"] for row in context.tools}
        self.assertEqual(
            names,
            {
                "docsearch_check",
                "docsearch_start_connection",
                "docsearch_start_search",
                "docsearch_start_collection",
                "docsearch_job_status",
            },
        )
        self.assertEqual(context.skills, [])
        with patch.dict(
            "os.environ",
            {"LEGAL_DOCS_LOGIN_URL": "", "LEGAL_DOCS_ALLOWED_HOSTS": ""},
            clear=False,
        ):
            readiness = json.loads(module.tools.docsearch_check())
        self.assertFalse(readiness["checks"]["service_login_url_configured"])
        self.assertFalse(readiness["checks"]["service_allowed_hosts_configured"])
        self.assertFalse(readiness["ready"])
        search_tool = next(
            row for row in context.tools if row["name"] == "docsearch_start_search"
        )
        kinds = search_tool["schema"]["parameters"]["properties"]["document_kind"][
            "enum"
        ]
        self.assertEqual(
            kinds,
            ["regulation", "court_decision", "article", "both"],
        )
        collection_tool = next(
            row for row in context.tools if row["name"] == "docsearch_start_collection"
        )
        collection_parameters = collection_tool["schema"]["parameters"]
        self.assertIn("output_format", collection_parameters["required"])
        self.assertEqual(
            collection_parameters["properties"]["output_format"]["enum"],
            ["docx", "pdf", "markdown"],
        )

    def test_job_status_uses_unambiguous_success_and_failure_payloads(self):
        spec = importlib.util.spec_from_file_location(
            "legal_docs_status_test_plugin",
            PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)

        class FakeStore:
            def __init__(self, payload):
                self.payload = payload

            def read(self, _job_id):
                return dict(self.payload)

        succeeded = {
            "job_id": "search-abcdef123456",
            "status": "succeeded",
            "result": {"candidate_count": 1},
            "error": None,
        }
        with (
            patch.object(module.tools.PluginConfig, "load", return_value=object()),
            patch.object(module.tools, "JobStore", return_value=FakeStore(succeeded)),
        ):
            payload = json.loads(
                module.tools.docsearch_job_status(
                    {"job_id": "search-abcdef123456"}
                )
            )
        self.assertTrue(payload["ok"])
        self.assertNotIn("error", payload)

        failed = {
            "job_id": "search-abcdef123456",
            "status": "failed",
            "result": None,
            "error": {"code": "ui_changed", "message": "UI changed"},
        }
        with (
            patch.object(module.tools.PluginConfig, "load", return_value=object()),
            patch.object(module.tools, "JobStore", return_value=FakeStore(failed)),
        ):
            payload = json.loads(
                module.tools.docsearch_job_status(
                    {"job_id": "search-abcdef123456"}
                )
            )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "ui_changed")


if __name__ == "__main__":
    unittest.main()
