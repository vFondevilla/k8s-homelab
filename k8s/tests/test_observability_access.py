"""Static validation for the VFO-63 private access implementation.

Runs without cluster access: parses rendered-source YAML and the nginx
proxy configuration, and asserts the access/secret contract. Execute from
the repository root:

    python3 -m unittest discover -s k8s/tests
"""

import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "k8s/apps/platform/observability-ingress"
PROM_OVERLAY = ROOT / "k8s/apps/platform/prometheus/overlays/management"
WEBHOOK_RE = re.compile(r"hooks\.slack\.com")


def load_docs(path):
    with open(path, encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle) if doc]


def component_files():
    return sorted(COMPONENT.rglob("*.yaml"))


class NoCommittedWebhook(unittest.TestCase):
    def test_webhook_absent_from_tracked_files(self):
        result = subprocess.run(
            ["git", "grep", "-I", "-l", "hooks.slack.com"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1,
                         "committed Slack webhook found in: " + result.stdout)

    def test_prometheus_alertmanager_uses_external_secret(self):
        values = load_docs(PROM_OVERLAY / "values.yaml")[0]
        alertmanager = values["alertmanager"]
        self.assertEqual(alertmanager.get("configFromSecret"),
                         "alertmanager-slack-config")
        self.assertNotIn("config", alertmanager)
        text = (PROM_OVERLAY / "values.yaml").read_text(encoding="utf-8")
        self.assertNotIn("slack_api_url", text)

    def test_alertmanager_externalsecret_contract(self):
        docs = load_docs(PROM_OVERLAY / "external-secret-alertmanager.yaml")
        self.assertEqual(len(docs), 1)
        secret = docs[0]
        self.assertEqual(secret["kind"], "ExternalSecret")
        self.assertEqual(secret["metadata"]["namespace"], "prom")
        spec = secret["spec"]
        self.assertEqual(spec["secretStoreRef"]["name"], "1password")
        self.assertEqual(spec["target"]["name"], "alertmanager-slack-config")
        template = spec["template"]["data"]["alertmanager.yaml"]
        self.assertIn("{{ .slack_webhook_url }}", template)
        self.assertIsNone(WEBHOOK_RE.search(template))
        rendered = yaml.safe_load(template)
        self.assertEqual(rendered["route"]["group_by"], ["job"])
        self.assertEqual(rendered["route"]["group_wait"], "30s")
        self.assertEqual(rendered["global"]["resolve_timeout"], "5m")
        data = spec["data"][0]
        self.assertEqual(data["secretKey"], "slack_webhook_url")
        self.assertEqual(data["remoteRef"]["key"], "Alertmanager Slack Webhook")
        self.assertEqual(data["remoteRef"]["property"], "webhook_url")


class ComponentManifests(unittest.TestCase):
    def test_all_yaml_parses(self):
        self.assertTrue(component_files())
        for path in component_files():
            with self.subTest(path=str(path.relative_to(ROOT))):
                load_docs(path)

    def test_no_literal_secrets(self):
        for path in component_files() + sorted(PROM_OVERLAY.glob("*.yaml")):
            with self.subTest(path=str(path.relative_to(ROOT))):
                text = path.read_text(encoding="utf-8")
                self.assertIsNone(WEBHOOK_RE.search(text))
                for doc in load_docs(path):
                    if isinstance(doc, dict):
                        self.assertNotIn("stringData", doc.get("spec", {}) or {})

    def test_externalsecrets_use_onepassword_store(self):
        found = set()
        for path in component_files() + sorted(PROM_OVERLAY.glob("*.yaml")):
            for doc in load_docs(path):
                if isinstance(doc, dict) and doc.get("kind") == "ExternalSecret":
                    found.add(str(path))
                    self.assertEqual(
                        doc["spec"]["secretStoreRef"]["name"], "1password")
        self.assertTrue(found)


class WriteProxyContract(unittest.TestCase):
    EXPECTED = {
        "/v1/traces": "alloy.alloy.svc.cluster.local:4318",
        "/v1/metrics": "alloy.alloy.svc.cluster.local:4318",
        "/v1/logs": "alloy.alloy.svc.cluster.local:4318",
        "/api/v1/write": "kube-prometheus-stack-prometheus.prom.svc.cluster.local:9090",
        "/loki/api/v1/push": "loki.loki.svc.cluster.local:3100",
    }

    def setUp(self):
        docs = load_docs(COMPONENT / "base/configmap-proxy.yaml")
        self.conf = docs[0]["data"]["nginx.conf"]

    def locations(self):
        return re.findall(r"location (?:= )?(\S+) \{(.*?)\n    \}", self.conf, re.S)

    def test_allowlist_exact(self):
        paths = {path for path, _ in self.locations()
                 if path not in ("=", "/", "/-/healthy")}
        self.assertEqual(paths, set(self.EXPECTED))

    def test_write_locations_authenticated_post_only(self):
        for path, body in self.locations():
            if path in self.EXPECTED:
                with self.subTest(path=path):
                    self.assertIn("auth_basic \"telemetry\"", body)
                    self.assertIn("auth_basic_user_file", body)
                    self.assertIn("limit_except POST { deny all; }", body)

    def test_upstreams_internal_only(self):
        targets = re.findall(r"proxy_pass http://([^;]+);", self.conf)
        self.assertEqual(sorted(set(targets)), sorted(set(self.EXPECTED.values())))
        for target in targets:
            self.assertIn(".svc.cluster.local:", target,
                          f"non-service upstream {target}")

    def test_default_deny_and_no_admin_paths(self):
        self.assertIn("return 403;", self.conf)
        for forbidden in ("/graph", "/api/v1/query", "/ready", "/metrics",
                          "/debug", "/config"):
            self.assertNotIn(f"location = {forbidden}", self.conf)

    def test_source_identity_logged(self):
        self.assertIn("$remote_user", self.conf)


class AccessPaths(unittest.TestCase):
    def docs(self, name):
        return load_docs(COMPONENT / "base" / name)

    def test_tailscale_ingresses(self):
        telemetry = self.docs("ingress-telemetry.yaml")[0]
        self.assertEqual(telemetry["spec"]["ingressClassName"], "tailscale")
        self.assertEqual(telemetry["metadata"]["annotations"]["tailscale.com/tags"],
                         "tag:telemetry-ingress")
        grafana = self.docs("ingress-grafana-tailscale.yaml")[0]
        self.assertEqual(grafana["metadata"]["namespace"], "prom")
        backend = grafana["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
        self.assertEqual(backend["name"], "kube-prometheus-stack-grafana")
        prometheus = self.docs("ingress-prometheus-tailscale.yaml")[0]
        backend = prometheus["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
        self.assertEqual(backend["name"], "kube-prometheus-stack-prometheus")
        for doc in (grafana, prometheus):
            self.assertEqual(doc["spec"]["ingressClassName"], "tailscale")
            self.assertEqual(doc["metadata"]["annotations"]["tailscale.com/tls"], "true")

    def test_lan_grafana_and_prometheus_ingress_retained(self):
        values = load_docs(PROM_OVERLAY / "values.yaml")[0]
        grafana_ingress = values["grafana"]["ingress"]
        self.assertTrue(grafana_ingress["enabled"])
        self.assertEqual(grafana_ingress["ingressClassName"], "cilium")
        self.assertIn("grafana.prod.fondevilla.io", grafana_ingress["hosts"])
        self.assertTrue(values["prometheus"]["ingress"]["enabled"])
        grafana = values["grafana"]
        self.assertNotIn("anonymous", str(grafana).lower())


class NetworkPolicies(unittest.TestCase):
    def test_proxy_namespace_default_deny(self):
        docs = load_docs(COMPONENT / "base/networkpolicy.yaml")
        default = [d for d in docs if d["metadata"]["name"] == "default-deny"][0]
        self.assertEqual(default["spec"]["podSelector"], {})
        self.assertEqual(set(default["spec"]["policyTypes"]),
                         {"Ingress", "Egress"})

    def test_proxy_ingress_only_from_tailscale_proxy_pods(self):
        docs = load_docs(COMPONENT / "base/networkpolicy.yaml")
        policy = [d for d in docs
                  if d["metadata"]["name"] == "telemetry-proxy-ingress"][0]
        rule = policy["spec"]["ingress"][0]
        selector = rule["from"][0]["podSelector"]["matchExpressions"][0]
        self.assertEqual(selector["key"], "tailscale.com/proxy")
        self.assertEqual(rule["ports"][0]["port"], 8080)

    def test_proxy_egress_limited(self):
        docs = load_docs(COMPONENT / "base/networkpolicy.yaml")
        policy = [d for d in docs
                  if d["metadata"]["name"] == "telemetry-proxy-egress"][0]
        ports = sorted({p["port"] for rule in policy["spec"]["egress"]
                        for p in rule["ports"]})
        self.assertEqual(ports, [53, 3100, 4318, 9090])

    def test_gated_backend_policies(self):
        docs = load_docs(COMPONENT / "overlays/gated/networkpolicy-backends.yaml")
        namespaces = {d["metadata"]["namespace"] for d in docs}
        self.assertEqual(namespaces, {"prom", "loki", "alloy"})
        for doc in docs:
            self.assertEqual(doc["kind"], "NetworkPolicy")
            self.assertIn("Ingress", doc["spec"]["policyTypes"])
            self.assertNotIn("Egress", doc["spec"]["policyTypes"])

    def test_gated_garage_ingress(self):
        docs = load_docs(COMPONENT / "overlays/gated/ingress-garage-s3.yaml")
        ingress = docs[0]
        self.assertEqual(ingress["spec"]["ingressClassName"], "tailscale")
        self.assertEqual(ingress["metadata"]["annotations"]["tailscale.com/tags"],
                         "tag:garage-s3")


class Registration(unittest.TestCase):
    def test_management_overlay_registered(self):
        text = (ROOT / "k8s/argocd/applicationsets/management/"
                "apps-control-plane.yaml").read_text(encoding="utf-8")
        self.assertIn("k8s/apps/platform/observability-ingress/overlays/management",
                      text)

    def test_gated_overlay_not_registered(self):
        text = (ROOT / "k8s/argocd/applicationsets/management/"
                "apps-control-plane.yaml").read_text(encoding="utf-8")
        self.assertNotIn("observability-ingress/overlays/gated", text)

    def test_ansible_secret_injection(self):
        text = (ROOT / "ansible/group_vars/all/secrets.yml").read_text(encoding="utf-8")
        self.assertIn("telemetry_ingress_user", text)
        self.assertIn("telemetry_ingress_password", text)
        self.assertIn("community.general.onepassword", text)


if __name__ == "__main__":
    unittest.main()
