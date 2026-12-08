"""Source and integration contract checks for VFO-63.

The tests intentionally inspect the committed files and fail on the original
missing overlay, unsupported Alertmanager setting, bad ESO shape, guessed
Tailscale label, incomplete network matrix, unsafe logging and webhook scan.
Chart/schema/amtool render checks are run by the documented validation command.
"""

import json
import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "k8s/apps/platform/observability-ingress"
PROM = ROOT / "k8s/apps/platform/prometheus"
PROM_VALUES = PROM / "overlays/management/values.yaml"


def load_docs(path):
    with open(path, encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle) if doc]


def docs_under(path):
    return [doc for file in sorted(path.rglob("*.yaml")) for doc in load_docs(file)]


def resource(docs, kind, name):
    return next(d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == name)


def policy_peer(policy, direction, namespace, labels, port):
    peers_key = "from" if direction == "ingress" else "to"
    for rule in policy["spec"][direction]:
        if not any(
            (
                namespace == policy["metadata"].get("namespace")
                if "namespaceSelector" not in peer
                else not peer["namespaceSelector"].get("matchLabels", {})
                or peer["namespaceSelector"].get("matchLabels", {}).get(
                    "kubernetes.io/metadata.name") == namespace
            )
            and all(peer.get("podSelector", {}).get("matchLabels", {}).get(k) == v
                    for k, v in labels.items())
            for peer in rule.get(peers_key, [])
        ):
            continue
        if not rule.get("ports") or any(p["port"] == port for p in rule["ports"]):
            return True
    return False


class SecretSafety(unittest.TestCase):
    def test_no_credential_shaped_slack_urls_in_tracked_files(self):
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT, capture_output=True,
        )
        self.assertEqual(listing.returncode, 0, "git ls-files failed; scan not performed")
        # Match only complete, credential-shaped Slack webhook URLs. Values are
        # never included in the assertion message or subprocess output.
        pattern = re.compile(
            rb"https?://hooks\.slack\.com/services/[A-Z0-9]+/[A-Z0-9]+/[A-Za-z0-9]+"
        )
        matches = []
        for raw in set(listing.stdout.split(b"\0")):
            if not raw or raw.decode("utf-8", "surrogateescape") == str(
                Path("k8s/tests/test_observability_access.py")
            ):
                continue
            path = ROOT / raw.decode("utf-8", "surrogateescape")
            if not path.is_file():
                continue  # removed or renamed tracked source
            try:
                if pattern.search(path.read_bytes()):
                    matches.append(path.relative_to(ROOT).as_posix())
            except OSError as exc:
                self.fail(f"unable to scan tracked path {path.relative_to(ROOT)}: {exc}")
        self.assertEqual(matches, [], "credential-shaped Slack URL found in tracked paths: " + ", ".join(matches))


class AlertmanagerContract(unittest.TestCase):
    def test_chart_values_use_pinned_supported_secret_fields(self):
        values = load_docs(PROM_VALUES)[0]
        spec = values["alertmanager"]["alertmanagerSpec"]
        self.assertNotIn("configSecret", spec)
        cutover = load_docs(PROM / "staged/alertmanager-secret-bootstrap/cutover-values.yaml")[0]
        self.assertEqual(cutover["alertmanager"]["alertmanagerSpec"]["configSecret"], "alertmanager-slack-config")
        self.assertIs(spec["useExistingSecret"], True)
        self.assertNotIn("configFromSecret", values["alertmanager"])

    def test_external_secret_template_and_full_alertmanager_config(self):
        manifest = resource(
            load_docs(PROM / "staged/alertmanager-secret-bootstrap/external-secret.yaml"),
            "ExternalSecret", "alertmanager-slack-config",
        )
        spec = manifest["spec"]
        self.assertEqual(spec["target"]["name"], "alertmanager-slack-config")
        self.assertEqual(spec["target"]["creationPolicy"], "Owner")
        self.assertNotIn("template", spec)
        template = spec["target"]["template"]
        config = template["data"]["alertmanager.yaml"]
        self.assertIn("{{ .slack_webhook_url }}", config)
        fake_config = yaml.safe_load(config.replace(
            "{{ .slack_webhook_url }}", "https://hooks.slack.invalid/services/fake"
        ))
        self.assertEqual(fake_config["route"]["receiver"], "slack-default")
        self.assertEqual(fake_config["receivers"][0]["name"], "slack-default")
        self.assertEqual(fake_config["receivers"][0]["slack_configs"][0]["send_resolved"], True)
        data = spec["data"][0]
        self.assertEqual(data["secretKey"], "slack_webhook_url")
        self.assertEqual(data["remoteRef"]["key"], "Alertmanager Slack Webhook")
        self.assertEqual(data["remoteRef"]["property"], "webhook_url")

    def test_bootstrap_is_separate_from_chart_cutover(self):
        bootstrap = load_docs(PROM / "staged/alertmanager-secret-bootstrap/kustomization.yaml")[0]
        self.assertIn("external-secret.yaml", bootstrap["resources"])
        management = load_docs(PROM / "overlays/management/kustomization.yaml")[0]
        self.assertNotIn("external-secret-alertmanager.yaml", management["resources"])


class RenderableLayout(unittest.TestCase):
    def test_management_role_exists_and_activation_is_staged(self):
        overlay = COMPONENT / "overlays/management/kustomization.yaml"
        self.assertTrue(overlay.is_file())
        self.assertIn("../../base", load_docs(overlay)[0]["resources"])
        appset = (ROOT / "k8s/argocd/applicationsets/management/apps-control-plane.yaml").read_text()
        self.assertNotIn("observability-ingress/overlays/management", appset)
        self.assertTrue((COMPONENT / "staged/backend-networkpolicies/kustomization.yaml").is_file())

    def test_codex_agent_lan_metrics_and_hermes_traces_routes(self):
        lan = COMPONENT / "overlays/codex-agent-lan"
        appset = (ROOT / "k8s/argocd/applicationsets/management/apps-control-plane.yaml").read_text()
        self.assertIn("observability-ingress/overlays/codex-agent-lan", appset)
        docs = docs_under(lan)
        ingress = resource(docs, "Ingress", "otlp-metrics-lan")["spec"]
        self.assertEqual(ingress["ingressClassName"], "cilium")
        rule, = ingress["rules"]
        self.assertEqual(ingress["tls"][0]["hosts"], [rule["host"]])
        # VFO-15: the codex-agent metrics route and the Hermes traces route
        # are both exact paths on the same host, routed to the proxy. No
        # prefix route and no other path may appear here.
        routes = rule["http"]["paths"]
        self.assertEqual({(route["pathType"], route["path"]) for route in routes},
                         {("Exact", "/v1/metrics"), ("Exact", "/v1/traces")})
        for route in routes:
            self.assertEqual(route["backend"]["service"],
                             {"name": "telemetry-proxy", "port": {"name": "http"}})
        policy = resource(docs, "CiliumNetworkPolicy", "telemetry-proxy-lan")["spec"]
        self.assertEqual(policy["ingress"], [{"fromEntities": ["ingress"], "toPorts": [
            {"ports": [{"port": "8080", "protocol": "TCP"}]}]}])
        # 4348 stays the codex-agent metrics receiver; 4358 is the dedicated
        # Hermes traces receiver. No other gateway port is reachable.
        self.assertEqual({port["port"] for rule in policy["egress"] for group in rule["toPorts"]
                          for port in group["ports"]}, {"53", "4348", "4358"})
        codex_item, = resource(docs, "ExternalSecret", "telemetry-proxy-auth")["spec"]["data"]
        self.assertEqual((codex_item["secretKey"], codex_item["remoteRef"]["key"],
                          codex_item["remoteRef"]["property"]),
                         ("htpasswd", "Codex Agent OTLP Metrics", "htpasswd"))
        # VFO-15: the Hermes writer uses its own Lab item and its own target
        # Secret; only the bcrypt hash file is read, never a plaintext field.
        hermes = resource(docs, "ExternalSecret", "hermes-otlp-writer-auth")
        self.assertEqual(hermes["spec"]["target"]["name"], "hermes-otlp-writer-auth")
        self.assertEqual(hermes["spec"]["target"]["creationPolicy"], "Owner")
        hermes_item, = hermes["spec"]["data"]
        self.assertEqual((hermes_item["secretKey"], hermes_item["remoteRef"]["key"],
                          hermes_item["remoteRef"]["property"]),
                         ("htpasswd", "hermes-otlp-writer", "htpasswd"))
        self.assertNotIn("password", hermes_item["remoteRef"]["property"])
        # The proxy mounts both auth files and reloads on either Secret.
        patch = resource(docs, "Deployment", "telemetry-proxy")
        self.assertEqual(
            patch["metadata"]["annotations"]["secret.reloader.stakater.com/reload"],
            "telemetry-proxy-auth,hermes-otlp-writer-auth")
        container = patch["spec"]["template"]["spec"]["containers"][0]
        mount = next(m for m in container["volumeMounts"] if m["name"] == "hermes-auth")
        self.assertEqual(mount["mountPath"], "/etc/telemetry/hermes-auth")
        self.assertTrue(mount["readOnly"])
        volume = next(v for v in patch["spec"]["template"]["spec"]["volumes"]
                      if v["name"] == "hermes-auth")
        self.assertEqual(volume["secret"]["secretName"], "hermes-otlp-writer-auth")

    def test_all_component_and_staged_yaml_parses(self):
        files = list(COMPONENT.rglob("*.yaml")) + list((PROM / "staged").rglob("*.yaml"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path.relative_to(ROOT)):
                load_docs(path)


class WriteProxyContract(unittest.TestCase):
    expected = {
        "/v1/traces": "alloy-otlp-gateway.alloy.svc.cluster.local:4318",
        "/v1/metrics": "alloy-otlp-gateway.alloy.svc.cluster.local:4318",
        "/v1/logs": "alloy-otlp-gateway.alloy.svc.cluster.local:4318",
        "/api/v1/write": "kube-prometheus-stack-prometheus.prom.svc.cluster.local:9090",
        "/loki/api/v1/push": "loki.loki.svc.cluster.local:3100",
    }

    def setUp(self):
        self.conf = load_docs(COMPONENT / "base/configmap-proxy.yaml")[0]["data"]["nginx.conf"]

    def locations(self):
        return re.findall(r"location (?:= )?(\S+) \{(.*?)\n    \}", self.conf, re.S)

    def test_exact_allowlist_and_deny_default(self):
        paths = {path for path, _ in self.locations() if path not in ("=", "/", "/-/healthy")}
        self.assertEqual(paths, set(self.expected))
        self.assertRegex(self.conf, r"location / \{\s*return 403;")

    def test_only_authenticated_post_reaches_backends(self):
        for path, body in self.locations():
            if path in self.expected:
                with self.subTest(path=path):
                    self.assertIn('auth_basic "telemetry"', body)
                    self.assertIn("auth_basic_user_file", body)
                    self.assertIn("limit_except POST { deny all; }", body)
                    upstream = re.search(r"proxy_pass http://([^;]+);", body)
                    self.assertIsNotNone(upstream)
                    self.assertEqual(upstream.group(1), self.expected[path])

    def test_auth_logs_do_not_include_query_or_payload(self):
        self.assertIn("$remote_user", self.conf)
        self.assertIn("route=$telemetry_route", self.conf)
        self.assertIn("default rejected;", self.conf)
        self.assertIn("error_log /dev/null;", self.conf)
        self.assertIn('proxy_set_header Authorization "";', self.conf)
        for unsafe in ("$request ", "$request_uri", "$args", "$request_body"):
            self.assertNotIn(unsafe, self.conf)

    def test_backend_hosts_are_cluster_services(self):
        for host in self.expected.values():
            self.assertIn(".svc.cluster.local:", host)


class IngressContract(unittest.TestCase):
    def test_tailscale_ingresses_use_fallback_and_no_invented_tls_annotation(self):
        for filename, namespace, name, fallback in (
            ("ingress-telemetry.yaml", "observability-ingress", "telemetry-write", "observability-ingress-telemetry-write-ingress"),
            ("ingress-grafana-tailscale.yaml", "prom", "grafana-tailscale", "prom-grafana-tailscale-ingress"),
            ("ingress-prometheus-tailscale.yaml", "prom", "prometheus-tailscale", "prom-prometheus-tailscale-ingress"),
        ):
            ingress = load_docs(COMPONENT / "base" / filename)[0]
            self.assertEqual(ingress["metadata"]["namespace"], namespace)
            self.assertEqual(ingress["metadata"]["name"], name)
            self.assertEqual(ingress["spec"]["ingressClassName"], "tailscale")
            self.assertNotIn("tls", ingress["spec"])
            self.assertNotIn("tailscale.com/tls", ingress["metadata"].get("annotations", {}))
            self.assertIn(fallback, (COMPONENT / "RUNBOOK.md").read_text())

    def test_grafana_lan_and_normal_auth_remain(self):
        values = load_docs(PROM_VALUES)[0]
        ingress = values["grafana"]["ingress"]
        self.assertTrue(ingress["enabled"])
        self.assertEqual(ingress["ingressClassName"], "cilium")
        self.assertIn("grafana.prod.fondevilla.io", ingress["hosts"])
        self.assertNotIn("anonymous", json.dumps(values["grafana"]).lower())


class RuntimeSecurityAndMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.proxy_policies = load_docs(COMPONENT / "base/networkpolicy.yaml")
        cls.backend_policies = load_docs(COMPONENT / "staged/backend-networkpolicies/networkpolicy-backends.yaml")

    def named(self, docs, name):
        return resource(docs, "NetworkPolicy", name)

    def test_tailscale_proxy_selector_matches_pinned_operator_contract(self):
        ingress = self.named(self.proxy_policies, "telemetry-proxy-ingress")
        self.assertTrue(policy_peer(ingress, "ingress", "tailscale", {
            "tailscale.com/parent-resource-type": "ingress",
            "tailscale.com/parent-resource": "telemetry-write",
            "tailscale.com/parent-resource-ns": "observability-ingress",
        }, 8080))
        self.assertNotIn("tailscale.com/proxy", json.dumps(ingress))

    def test_required_backend_producer_query_admin_scrape_matrix(self):
        prom = self.named(self.backend_policies, "prometheus-ingress")
        loki = self.named(self.backend_policies, "loki-ingress")
        alloy = self.named(self.backend_policies, "alloy-otlp-ingress")
        checks = [
            ("Alloy OTLP metrics -> Prometheus", prom, "ingress", "alloy", {"app.kubernetes.io/instance": "alloy-otlp-gateway", "app.kubernetes.io/name": "alloy"}, 9090),
            ("Tailscale Prometheus admin -> Prometheus", prom, "ingress", "tailscale", {"tailscale.com/parent-resource-type": "ingress", "tailscale.com/parent-resource": "prometheus-tailscale", "tailscale.com/parent-resource-ns": "prom"}, 9090),
            ("write proxy -> Prometheus remote-write", prom, "ingress", "observability-ingress", {"app.kubernetes.io/name": "telemetry-proxy"}, 9090),
            ("Grafana -> Prometheus query", prom, "ingress", "prom", {"app.kubernetes.io/name": "grafana"}, 9090),
            ("Prometheus -> Loki scrape", loki, "ingress", "prom", {"app.kubernetes.io/name": "prometheus"}, 3100),
            ("Promtail -> Loki during VFO-69 transition", loki, "ingress", "promtail", {"app.kubernetes.io/name": "promtail", "app.kubernetes.io/component": "log-collector"}, 3100),
            ("Alloy -> Loki push/query", loki, "ingress", "alloy", {}, 3100),
            ("Grafana -> Loki query", loki, "ingress", "prom", {"app.kubernetes.io/name": "grafana"}, 3100),
            ("write proxy -> Loki push", loki, "ingress", "observability-ingress", {"app.kubernetes.io/name": "telemetry-proxy"}, 3100),
            ("write proxy -> Alloy OTLP gateway", alloy, "ingress", "observability-ingress", {"app.kubernetes.io/name": "telemetry-proxy"}, 4318),
            ("application OTLP client -> gateway", alloy, "ingress", "some-workload-namespace", {"observability.fondevilla.io/otlp-client": "true"}, 4317),
            ("Prometheus -> Alloy metrics scrape", alloy, "ingress", "prom", {"app.kubernetes.io/name": "prometheus"}, 12345),
            ("write proxy egress -> OTLP gateway", self.named(self.proxy_policies, "telemetry-proxy-egress"), "egress", "alloy", {"app.kubernetes.io/instance": "alloy-otlp-gateway", "app.kubernetes.io/name": "alloy"}, 4318),
        ]
        for label, policy, direction, namespace, labels, port in checks:
            with self.subTest(flow=label):
                self.assertTrue(policy_peer(policy, direction, namespace, labels, port))

    def test_management_gateway_uses_otlp_and_remote_write_remains_staged(self):
        values = load_docs(PROM_VALUES)[0]
        spec = values["prometheus"]["prometheusSpec"]
        self.assertFalse(spec.get("enableRemoteWriteReceiver", False))
        self.assertIs(spec["additionalConfig"]["enableOTLPReceiver"], True)
        self.assertFalse(any(arg["name"] == "web.enable-otlp-receiver"
                             for arg in spec.get("additionalArgs", [])))
        alloy = self.named(self.backend_policies, "alloy-otlp-ingress")
        self.assertEqual(alloy["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/instance"], "alloy-otlp-gateway")
        self.assertIn("alloy-otlp-gateway.alloy.svc.cluster.local", (COMPONENT / "base/configmap-proxy.yaml").read_text())

    def test_proxy_runtime_is_nonroot_and_readonly(self):
        deployment = load_docs(COMPONENT / "base/workload/deployment-proxy.yaml")[0]
        pod = deployment["spec"]["template"]["spec"]
        container = pod["containers"][0]
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod["securityContext"]["runAsUser"], 101)
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertRegex(container["image"], r"^nginxinc/nginx-unprivileged:\d+\.\d+\.\d+-alpine$")
        self.assertEqual(container["command"], ["/usr/sbin/nginx"])
        self.assertEqual(container["args"], ["-g", "daemon off;"])
        self.assertTrue(any(v["mountPath"] == "/tmp" for v in container["volumeMounts"]))


if __name__ == "__main__":
    unittest.main()
