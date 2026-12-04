"""Static validation of the staged VFO-75 Grafana provisioning and dashboards.

Behavior-focused: datasource cross-references, link safety, cardinality and
secret hygiene, and a metric allowlist derived from the reviewed contracts.
Run: python3 -m unittest discover -s tests -p 'test_static.py' -v
"""
import json
import os
import re
import sys
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
STAGED = os.path.dirname(HERE)
DASH_DIR = os.path.join(STAGED, "dashboards")
sys.path.insert(0, os.path.join(STAGED, "tools"))
import build_dashboards  # noqa: E402  (metric allowlist + check())

REPO_DASH_DIR = os.path.abspath(os.path.join(STAGED, "..", "..", "dashboards"))
NEW_UIDS = {
    "lab-overview", "lab-fleet-kubernetes", "lab-linux-inference",
    "lab-network", "lab-app-llm", "lab-pipeline-storage",
}
DS_UIDS = {"prometheus", "loki", "tempo"}
HIGH_CARD = re.compile(r"(trace_?id|span_?id|request_?id|session_?id|payload_?ref)", re.I)
SECRET_PATTERNS = [
    re.compile(r"hooks\.slack\.com"),
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"[?&](token|key|sig|signature)=", re.I),
]


def load_dashboards():
    out = {}
    for name in sorted(os.listdir(DASH_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(DASH_DIR, name)) as f:
                out[name] = json.load(f)
    return out


def walk(o, key):
    if isinstance(o, dict):
        if key in o:
            yield o[key]
        for v in o.values():
            yield from walk(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v, key)


class TestDashboards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dashs = load_dashboards()

    def test_expected_set_and_unique_uids(self):
        uids = {d["uid"] for d in self.dashs.values()}
        self.assertEqual(uids, NEW_UIDS)
        existing = {
            json.load(open(os.path.join(REPO_DASH_DIR, f)))["uid"]
            for f in os.listdir(REPO_DASH_DIR)
        }
        self.assertFalse(uids & existing, "must not shadow existing dashboards")

    def test_structure(self):
        for name, d in self.dashs.items():
            self.assertGreaterEqual(d["schemaVersion"], 39, name)
            self.assertTrue(d["title"], name)
            self.assertTrue(d["panels"], name)

    def test_datasource_uids_resolve(self):
        for name, d in self.dashs.items():
            for ds in walk(d, "datasource"):
                if isinstance(ds, dict) and "uid" in ds:
                    self.assertIn(ds["uid"], DS_UIDS,
                                  f"{name}: unknown datasource {ds['uid']}")

    def test_no_high_cardinality_variables(self):
        for name, d in self.dashs.items():
            for var in d["templating"]["list"]:
                self.assertFalse(HIGH_CARD.search(var["name"]),
                                 f"{name}: high-cardinality variable {var['name']}")
                q = str(var.get("query", ""))
                self.assertFalse(HIGH_CARD.search(q),
                                 f"{name}: variable query exposes {var['name']}")

    def test_no_secrets_or_tokens_in_links(self):
        blob = json.dumps(self.dashs)
        for pat in SECRET_PATTERNS:
            self.assertIsNone(pat.search(blob), f"secret-like pattern {pat.pattern}")

    def test_metric_allowlist(self):
        for name, d in self.dashs.items():
            for pan in d["panels"]:
                for t in pan.get("targets", []):
                    if "expr" in t and pan.get("datasource", {}).get("uid") == "prometheus":
                        build_dashboards.check(t["expr"])

    def test_unsupported_telemetry_is_explicit(self):
        blob = json.dumps(self.dashs).lower()
        for marker in ("vfo-70", "vfo-71", "vfo-72", "not collected", "staged"):
            self.assertIn(marker, blob, f"missing visible unsupported note: {marker}")


class TestDatasourceProvisioning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(STAGED, "datasources", "lab-datasources.yaml")) as f:
            cls.doc = yaml.safe_load(f)
        cls.by_uid = {d["uid"]: d for d in cls.doc["datasources"]}

    def test_uids_and_no_prometheus_override(self):
        self.assertEqual(set(self.by_uid), {"loki", "tempo"})

    def test_trace_to_logs_cross_reference(self):
        jd = self.by_uid["tempo"]["jsonData"]
        self.assertEqual(jd["tracesToLogsV2"]["datasourceUid"], "loki")
        self.assertTrue(jd["tracesToLogsV2"]["filterByTraceID"])
        self.assertEqual(jd["lokiSearch"]["datasourceUid"], "loki")
        self.assertNotIn("serviceMap", jd)  # metrics-generator not assumed
        self.assertNotIn("tracesToMetrics", jd)  # no invented span metrics

    def test_derived_fields(self):
        fields = {f["name"]: f for f in
                  self.by_uid["loki"]["jsonData"]["derivedFields"]}
        self.assertEqual(fields["TraceID"]["datasourceUid"], "tempo")
        payload = fields["LLMPayload"]
        url = payload["url"]
        self.assertTrue(url.startswith("https://"), "reader link must be HTTPS")
        self.assertNotIn("?", url, "no query string in payload link")
        self.assertIn("REPLACE_PAYLOAD_READER_HOST", url,
                      "staged file must keep the reader-host gate explicit")
        self.assertIn("/payloads/${__value.raw}", url)
        self.assertNotRegex(url, SECRET_PATTERNS[2])

    def test_derived_field_regexes_match_contract_log_shape(self):
        # PR56 body-free JSON event log and PR52-retained payload ref.
        line = ('{"event":"tool_completed","trace_id":"0af7651916cd43dd8448eb'
                '211c9ad6d7","span_id":"b7ad6b7169203331",'
                '"llm.payload.ref":"0123456789abcdef0123456789abcdef",'
                '"llm.payload.status":"available"}')
        fields = {f["name"]: f for f in
                  self.by_uid["loki"]["jsonData"]["derivedFields"]}
        m = re.search(fields["TraceID"]["matcher"], line)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "0af7651916cd43dd8448eb211c9ad6d7")
        m = re.search(fields["LLMPayload"]["matcher"], line)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "0123456789abcdef0123456789abcdef")
        # A prompt body must not be matched as a ref.
        self.assertIsNone(re.search(fields["LLMPayload"]["matcher"],
                                    '{"messages":[{"content":"hello"}]}'))

    def test_no_secrets(self):
        with open(os.path.join(STAGED, "datasources", "lab-datasources.yaml")) as f:
            blob = f.read()
        for pat in SECRET_PATTERNS:
            self.assertIsNone(pat.search(blob))


class TestValuesFragment(unittest.TestCase):
    def test_preserves_prometheus_datasource(self):
        with open(os.path.join(STAGED, "values-fragment.yaml")) as f:
            doc = yaml.safe_load(f)
        ds = doc["grafana"]["sidecar"]["datasources"]
        self.assertNotIn("uid", ds, "must not override the chart datasource uid")
        self.assertNotIn("url", ds)
        self.assertEqual(ds["exemplarTraceIdDestinations"]["datasourceUid"], "tempo")
        self.assertEqual(ds["exemplarTraceIdDestinations"]["name"], "trace_id")


class TestKustomizationFragment(unittest.TestCase):
    def test_generators(self):
        with open(os.path.join(STAGED, "kustomization-fragment.yaml")) as f:
            doc = yaml.safe_load(f)
        names = {g["name"] for g in doc["configMapGenerator"]}
        self.assertIn("grafana-datasource-lab", names)
        self.assertEqual(len(names), 7)
        for g in doc["configMapGenerator"]:
            self.assertEqual(g["namespace"], "prom")
            self.assertTrue(g["options"]["disableNameSuffixHash"])
            labels = g["options"]["labels"]
            self.assertTrue(labels.get("grafana_dashboard") == "1"
                            or labels.get("grafana_datasource") == "1")

    def test_referenced_files_exist(self):
        with open(os.path.join(STAGED, "kustomization-fragment.yaml")) as f:
            doc = yaml.safe_load(f)
        overlay = os.path.abspath(os.path.join(STAGED, "..", ".."))
        for g in doc["configMapGenerator"]:
            for entry in g["files"]:
                path = entry.split("=")[-1]
                self.assertTrue(os.path.isfile(os.path.join(overlay, path)),
                                f"missing {path}")


if __name__ == "__main__":
    unittest.main()
