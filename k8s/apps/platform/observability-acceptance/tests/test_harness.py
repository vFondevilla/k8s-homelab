"""Failure semantics for the disposable acceptance evidence runner."""
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "composition", pathlib.Path(__file__).with_name("compose-correlation.py"))
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class EvidenceTests(unittest.TestCase):
    def test_exact_pins(self):
        for name, version in runner.EXPECTED_VERSIONS.items():
            text = f"{name} v{version}" if name == "garage" else f"{name}, version v{version} (branch: HEAD)"
            result = subprocess.CompletedProcess([], 0, text)
            with self.subTest(name=name), patch.object(runner.subprocess, "run", return_value=result):
                self.assertEqual(runner.pinned_version(name, "/unused"), version)

    def test_similar_versions_and_failed_commands_are_rejected(self):
        for text, code in [("tempo, version 2.9.01", 0), ("tempo, version 2.9.0-rc1", 0),
                           ("tempo, version 2.9.0", 1), ("diagnostic mentions 2.9.0", 0)]:
            with self.subTest(text=text, code=code), patch.object(runner.subprocess, "run",
                    return_value=subprocess.CompletedProcess([], code, text)):
                with self.assertRaises(RuntimeError):
                    runner.pinned_version("tempo", "/unused")

    def test_http_failure_cannot_be_empty_query_evidence(self):
        with self.assertRaises(RuntimeError) as caught:
            runner.query_json(503, b"private fixture body", "query")
        self.assertNotIn("private fixture body", str(caught.exception))

    def test_query_error_cannot_be_empty_query_evidence(self):
        with self.assertRaises(RuntimeError) as caught:
            runner.query_json(200, b'{"status":"error","error":"private fixture body"}', "query")
        self.assertNotIn("private fixture body", str(caught.exception))

    def test_successful_empty_result_is_distinct(self):
        with patch.object(runner, "http", return_value=(200, b'{"status":"success","data":{"result":[]}}')):
            self.assertEqual(runner.prom_query(1, "fixture"), [])
        with patch.object(runner, "http", return_value=(503, b"unavailable")):
            with self.assertRaises(RuntimeError):
                runner.prom_query(1, "fixture")
            with self.assertRaises(RuntimeError):
                runner.prom_query_exemplars(1, "fixture")

    def test_index_evidence_uses_series_endpoint(self):
        response = {"status": "success", "data": [{"service_name": "fixture"}]}
        with patch.object(runner, "http", return_value=(200, json.dumps(response).encode())) as request:
            self.assertEqual(runner.loki_series(1, '{service_name="fixture"}'), response["data"])
        self.assertIn("/loki/api/v1/series?", request.call_args.args[0])

    def test_failed_checks_never_export_diagnostic_values(self):
        with tempfile.TemporaryDirectory() as directory:
            source = pathlib.Path(directory) / "values.yaml"
            source.write_text("fixture source")
            with patch.object(runner, "GATEWAY_VALUES", source), patch.object(runner, "results",
                    [("fixed check name", False, "private fixture body")]):
                summary = runner.evidence_summary(False)
        self.assertFalse(summary["completed"])
        self.assertEqual(summary["checks"], [{"name": "fixed check name", "passed": False}])
        self.assertNotIn("private fixture body", json.dumps(summary))


if __name__ == "__main__":
    unittest.main()
