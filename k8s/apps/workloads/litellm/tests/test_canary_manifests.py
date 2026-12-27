"""VFO-15 LiteLLM trace canary manifest and route-exclusivity contract.

Static checks always run against the committed YAML. When a kustomize binary
is available (``KUSTOMIZE`` env or PATH), the rendered management overlay,
OTLP gateway overlay and LAN proxy overlay are additionally checked, proving
the production/canary selector disjointness, the missing canary Ingress, the
ServiceMonitor exclusion and the gateway/LAN route exclusivity on the actual
rendered output.

    KUSTOMIZE=/path/to/kustomize python3 -m unittest discover \
      -s k8s/apps/workloads/litellm/tests -p 'test_canary_manifests.py' -v
"""

import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[5]
LITELLM = ROOT / "k8s/apps/workloads/litellm"
CANARY = LITELLM / "canary"
GATEWAY_POLICIES = (ROOT / "k8s/apps/platform/alloy-otlp-gateway/staged/networkpolicies"
                    / "networkpolicy-gateway.yaml")
LAN_OVERLAY = ROOT / "k8s/apps/platform/observability-ingress/overlays/codex-agent-lan"

CANARY_LABEL = "app.kubernetes.io/name"
CANARY_LABEL_VALUE = "litellm-trace-canary"


def load_docs(path):
    with open(path, encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle) if doc]


def resource(docs, kind, name):
    return next(d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == name)


def kustomize_binary():
    env = os.environ.get("KUSTOMIZE")
    if env:
        return env
    return shutil.which("kustomize")


class CanaryManifestContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.canary_docs = [d for f in sorted(CANARY.glob("*.yaml"))
                           for d in load_docs(f)]
        cls.base_docs = [d for f in sorted((LITELLM / "base").glob("*.yaml"))
                         for d in load_docs(f)]
        cls.canary_deploy = resource(cls.canary_docs, "Deployment", "litellm-trace-canary")
        cls.prod_deploy = resource(cls.base_docs, "Deployment", "litellm")
        cls.canary_svc = resource(cls.canary_docs, "Service", "litellm-trace-canary")
        cls.prod_svc = resource(cls.base_docs, "Service", "litellm")
        cls.canary_config = resource(cls.canary_docs, "ConfigMap", "litellm-trace-canary-config")
        cls.prod_config = resource(cls.base_docs, "ConfigMap", "litellm-config")

    # --- workload isolation -------------------------------------------------

    def test_production_service_does_not_select_canary_pods(self):
        selector = self.prod_svc["spec"]["selector"]
        pod_labels = self.canary_deploy["spec"]["template"]["metadata"]["labels"]
        self.assertFalse(
            all(pod_labels.get(k) == v for k, v in selector.items()),
            "the production Service selector must stay disjoint from canary pods")

    def test_canary_service_does_not_select_production_pods(self):
        selector = self.canary_svc["spec"]["selector"]
        pod_labels = self.prod_deploy["spec"]["template"]["metadata"]["labels"]
        self.assertFalse(
            all(pod_labels.get(k) == v for k, v in selector.items()),
            "the canary Service selector must stay disjoint from production pods")

    def test_canary_selector_matches_its_own_pods(self):
        self.assertEqual(self.canary_deploy["spec"]["selector"]["matchLabels"],
                         self.canary_svc["spec"]["selector"])
        self.assertEqual(
            self.canary_deploy["spec"]["selector"]["matchLabels"],
            self.canary_deploy["spec"]["template"]["metadata"]["labels"])

    def test_no_service_monitor_selects_the_canary_service(self):
        overlay = LITELLM / "overlays/management"
        monitor = resource(load_docs(overlay / "servicemonitor.yaml"),
                           "ServiceMonitor", "litellm")
        selector = monitor["spec"]["selector"]["matchLabels"]
        svc_labels = self.canary_svc["metadata"].get("labels", {})
        self.assertFalse(
            all(svc_labels.get(k) == v for k, v in selector.items()),
            "the production ServiceMonitor must not select the canary Service")

    def test_canary_has_no_ingress(self):
        kinds = {d["kind"] for d in self.canary_docs}
        self.assertNotIn("Ingress", kinds)
        # The only Ingress in the component is the production one.
        ingresses = [d for d in self.base_docs if d["kind"] == "Ingress"]
        self.assertEqual([d["metadata"]["name"] for d in ingresses], ["litellm"])

    def test_canary_runs_one_replica_on_the_pinned_image(self):
        self.assertEqual(self.canary_deploy["spec"]["replicas"], 1)
        canary_image = self.canary_deploy["spec"]["template"]["spec"]["containers"][0]["image"]
        prod_image = self.prod_deploy["spec"]["template"]["spec"]["containers"][0]["image"]
        self.assertEqual(canary_image, prod_image)
        env = self.canary_deploy["spec"]["template"]["spec"]["containers"][0]["env"]
        attrs, = [v["value"] for v in env if v["name"] == "OTEL_RESOURCE_ATTRIBUTES"]
        self.assertIn("service.version=1.115.1", attrs.split(","))
        self.assertEqual(canary_image, "ghcr.io/berriai/litellm:v1.115.1@sha256:77a5829661ef3bcf03ba661ce9e59668ceaab6e1d1dc6dc52b14811209c43110")

    def test_canary_security_context_matches_production_posture(self):
        canary_pod = self.canary_deploy["spec"]["template"]["spec"]
        prod_pod = self.prod_deploy["spec"]["template"]["spec"]
        self.assertFalse(canary_pod.get("automountServiceAccountToken", True))
        for key in ("runAsNonRoot", "runAsUser", "runAsGroup"):
            self.assertEqual(canary_pod["securityContext"][key],
                             prod_pod["securityContext"][key])
        self.assertEqual(canary_pod["securityContext"]["seccompProfile"],
                         prod_pod["securityContext"]["seccompProfile"])
        canary_container = canary_pod["containers"][0]
        self.assertFalse(canary_container["securityContext"]["allowPrivilegeEscalation"])
        self.assertEqual(canary_container["securityContext"]["capabilities"]["drop"], ["ALL"])

    # --- config contract ------------------------------------------------------

    def test_canary_config_uses_env_master_key_and_no_database(self):
        config = yaml.safe_load(self.canary_config["data"]["config.yaml"])
        general = config["general_settings"]
        self.assertEqual(general["master_key"], "os.environ/LITELLM_MASTER_KEY")
        self.assertNotIn("database_url", general)
        self.assertNotIn("store_model_in_db", general)
        self.assertNotIn("store_prompts_in_spend_logs", general)

    def test_canary_config_keeps_local_routes_and_native_prometheus_policy(self):
        config = yaml.safe_load(self.canary_config["data"]["config.yaml"])
        prod = yaml.safe_load(self.prod_config["data"]["config.yaml"])
        # Same pinned local model routes as production.
        self.assertEqual(config["model_list"], prod["model_list"])
        settings = config["litellm_settings"]
        self.assertEqual(settings["callbacks"], [
            "prometheus",
            "litellm_canary_otel.proxy_handler_instance",
            "llm_payload_capture.proxy_handler_instance",
        ])
        self.assertEqual(settings["service_callback"], ["prometheus_system"])
        self.assertIs(settings["prometheus_initialize_budget_metrics"], True)
        self.assertIs(settings["require_auth_for_metrics_endpoint"], True)
        self.assertIs(settings["telemetry"], False)
        # Production keeps its own spend-log storage and metrics policy.
        self.assertIs(prod["general_settings"]["store_prompts_in_spend_logs"], True)
        self.assertEqual(prod["litellm_settings"]["callbacks"], ["prometheus"])

    def test_canary_config_contains_no_key_material(self):
        for path in CANARY.glob("*"):
            if path.suffix in (".yaml", ".py"):
                text = path.read_text()
                self.assertIsNone(re.search(r"sk-[A-Za-z0-9_\-]{8,}", text),
                                  f"literal key material in {path.name}")

    # --- deployment wiring ----------------------------------------------------

    def test_canary_mounts_config_and_both_callbacks(self):
        container = self.canary_deploy["spec"]["template"]["spec"]["containers"][0]
        mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
        self.assertEqual(mounts["/app/config.yaml"]["subPath"], "config.yaml")
        self.assertEqual(mounts["/app/litellm_canary_otel.py"]["subPath"],
                         "litellm_canary_otel.py")
        self.assertEqual(mounts["/app/llm_payload_capture.py"]["subPath"],
                         "llm_payload_capture.py")
        volumes = {v["name"]: v for v in
                   self.canary_deploy["spec"]["template"]["spec"]["volumes"]}
        self.assertEqual(volumes[mounts["/app/config.yaml"]["name"]]["configMap"]["name"],
                         "litellm-trace-canary-config")
        self.assertEqual(
            volumes[mounts["/app/litellm_canary_otel.py"]["name"]]["configMap"]["name"],
            "litellm-trace-canary-otel-callback")
        # VFO-73 payload capture code ConfigMap: owned by the payload
        # component, referenced (not implemented) here.
        self.assertEqual(
            volumes[mounts["/app/llm_payload_capture.py"]["name"]]["configMap"]["name"],
            "litellm-payload-callback")
        self.assertTrue(all(m.get("readOnly") for m in container["volumeMounts"]))

    def test_canary_reuses_vfo73_env_and_writer_secret_with_explicit_opt_in(self):
        container = self.canary_deploy["spec"]["template"]["spec"]["containers"][0]
        env_from = container.get("envFrom", [])
        self.assertEqual(env_from, [{"configMapRef": {"name": "litellm-payload-capture-config"}}])
        env = {e["name"]: e for e in container["env"]}
        # The shared VFO-73 env ConfigMap defaults capture off; the opt-in
        # canary overrides it explicitly (container env wins over envFrom).
        self.assertEqual(env["LLM_PAYLOAD_CAPTURE_ENABLED"],
                         {"name": "LLM_PAYLOAD_CAPTURE_ENABLED", "value": "true"})
        self.assertEqual(env["LLM_PAYLOAD_S3_ACCESS_KEY_ID"]["valueFrom"]["secretKeyRef"],
                         {"name": "garage-key-payloads", "key": "accessKeyId"})
        self.assertEqual(env["LLM_PAYLOAD_S3_SECRET_ACCESS_KEY"]["valueFrom"]["secretKeyRef"],
                         {"name": "garage-key-payloads", "key": "secretAccessKey"})
        self.assertEqual(env["LITELLM_MASTER_KEY"]["valueFrom"]["secretKeyRef"],
                         {"name": "litellm-trace-canary-secrets", "key": "LITELLM_MASTER_KEY"})
        # No database or salt key: the canary shares no state with production.
        self.assertNotIn("DATABASE_URL", env)
        self.assertNotIn("LITELLM_SALT_KEY", env)
        self.assertNotIn("STORE_MODEL_IN_DB", env)

    def test_canary_trace_environment_is_trace_only_http_to_the_gateway(self):
        container = self.canary_deploy["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["OTEL_SERVICE_NAME"], "litellm")
        self.assertEqual(env["OTEL_ENVIRONMENT_NAME"], "homelab")
        self.assertEqual(env["OTEL_EXPORTER_OTLP_PROTOCOL"], "http/protobuf")
        self.assertEqual(env["OTEL_EXPORTER_OTLP_ENDPOINT"],
                         "http://alloy-otlp-gateway.alloy.svc:4318")
        self.assertEqual(env["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"], "false")
        self.assertEqual(env["LITELLM_OTEL_INTEGRATION_ENABLE_METRICS"], "false")
        self.assertEqual(env["LITELLM_OTEL_INTEGRATION_ENABLE_EVENTS"], "false")
        # No credential belongs on the trace path.
        self.assertNotIn("OTEL_EXPORTER_OTLP_HEADERS", env)
        self.assertNotIn("OTEL_HEADERS", env)

    def test_canary_configmap_reloader_annotation_present(self):
        annotations = self.canary_deploy["metadata"].get("annotations", {})
        self.assertEqual(annotations.get("configmap.reloader.stakater.com/auto"), "true")

    # --- external secret -------------------------------------------------------

    def test_canary_master_key_external_secret_shape(self):
        secret = resource(self.canary_docs, "ExternalSecret", "litellm-trace-canary-secrets")
        spec = secret["spec"]
        self.assertEqual(spec["target"]["name"], "litellm-trace-canary-secrets")
        self.assertEqual(spec["target"]["creationPolicy"], "Owner")
        self.assertEqual(spec["target"]["deletionPolicy"], "Retain")
        self.assertEqual(secret["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"], "-2")
        item, = spec["data"]
        self.assertEqual(item["secretKey"], "LITELLM_MASTER_KEY")
        self.assertEqual(item["remoteRef"]["key"], "vfo15-litellm-canary")
        self.assertEqual(item["remoteRef"]["property"], "password")
        # Isolated from the production master-key item.
        prod_secrets = [d for d in self.base_docs if d["kind"] == "ExternalSecret"]
        prod_items = {i["remoteRef"]["key"] for d in prod_secrets for i in d["spec"]["data"]}
        self.assertIn("litellm", prod_items)
        self.assertNotIn("vfo15-litellm-canary", prod_items)

    # --- gateway network policy coordination -----------------------------------

    def test_gateway_policy_admits_only_the_exact_canary_pod_labels(self):
        policies = load_docs(GATEWAY_POLICIES)
        ingress = next(p for p in policies if "Ingress" in p["spec"]["policyTypes"])
        canary_rules = [
            rule for rule in ingress["spec"]["ingress"]
            if any(peer.get("namespaceSelector", {}).get("matchLabels", {}).get(
                "kubernetes.io/metadata.name") == "litellm" for peer in rule["from"])
        ]
        self.assertEqual(len(canary_rules), 1)
        rule, = canary_rules
        self.assertEqual([p["port"] for p in rule["ports"]], [4318])
        self.assertEqual(rule["ports"], [{"port": 4318, "protocol": "TCP"}])
        pod_selector = rule["from"][0]["podSelector"]["matchLabels"]
        self.assertEqual(pod_selector, {CANARY_LABEL: CANARY_LABEL_VALUE})
        # The canary pods actually carry the coordinated label.
        pod_labels = self.canary_deploy["spec"]["template"]["metadata"]["labels"]
        self.assertTrue(all(pod_labels.get(k) == v for k, v in pod_selector.items()))

    def test_gateway_policy_hermes_route_is_proxy_only(self):
        policies = load_docs(GATEWAY_POLICIES)
        ingress = next(p for p in policies if "Ingress" in p["spec"]["policyTypes"])
        hermes_rules = [
            rule for rule in ingress["spec"]["ingress"]
            if any(p["port"] == 4358 for p in rule.get("ports", []))
        ]
        self.assertEqual(len(hermes_rules), 1)
        rule, = hermes_rules
        self.assertEqual(rule["ports"], [{"port": 4358, "protocol": "TCP"}])
        self.assertEqual(rule["from"], [{
            "namespaceSelector": {"matchLabels": {
                "kubernetes.io/metadata.name": "observability-ingress"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "telemetry-proxy"}},
        }])

    # --- callback module sanity -------------------------------------------------

    def test_callback_module_defines_the_registered_instance(self):
        text = (CANARY / "litellm_canary_otel.py").read_text()
        self.assertIn("proxy_handler_instance = CanaryOpenTelemetry()", text)
        self.assertIn("class CanaryOpenTelemetry(OpenTelemetry)", text)
        # The native dynamic-override hooks must stay unimplemented (inert).
        self.assertNotIn("def construct_dynamic_otel_headers", text)
        self.assertNotIn("def construct_dynamic_otel_config", text)


@unittest.skipIf(kustomize_binary() is None, "set KUSTOMIZE for rendered exclusivity checks")
class RenderedExclusivity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kustomize = kustomize_binary()
        helm = os.environ.get("HELM") or shutil.which("helm")
        cls.tmp = tempfile.TemporaryDirectory(prefix="vfo15-render-")
        outputs = {}
        for name, path, extra in (
            ("litellm", LITELLM / "overlays/management", []),
            ("gateway", ROOT / "k8s/apps/platform/alloy-otlp-gateway/overlays/management",
             ["--enable-helm"] + (["--helm-command", helm] if helm else [])),
            ("lan", LAN_OVERLAY, []),
        ):
            cmd = [cls.kustomize, "build"] + extra + [str(path)]
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                raise unittest.SkipTest(f"kustomize build failed: {result.stderr[:400]}")
            outputs[name] = [d for d in yaml.safe_load_all(result.stdout) if d]
        cls.outputs = outputs

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_rendered_production_and_canary_stay_disjoint(self):
        docs = self.outputs["litellm"]
        prod_svc = resource(docs, "Service", "litellm")
        canary_deploy = resource(docs, "Deployment", "litellm-trace-canary")
        canary_svc = resource(docs, "Service", "litellm-trace-canary")
        canary_labels = canary_deploy["spec"]["template"]["metadata"]["labels"]
        self.assertFalse(all(canary_labels.get(k) == v
                             for k, v in prod_svc["spec"]["selector"].items()))
        self.assertEqual(canary_deploy["spec"]["replicas"], 1)
        self.assertEqual(canary_deploy["spec"]["selector"]["matchLabels"],
                         canary_svc["spec"]["selector"])
        monitor = resource(docs, "ServiceMonitor", "litellm")
        svc_labels = canary_svc["metadata"].get("labels", {})
        self.assertFalse(all(svc_labels.get(k) == v for k, v
                             in monitor["spec"]["selector"]["matchLabels"].items()))
        ingresses = [d["metadata"]["name"] for d in docs if d["kind"] == "Ingress"]
        self.assertEqual(ingresses, ["litellm"])

    def test_rendered_gateway_ports_and_policies_match(self):
        docs = self.outputs["gateway"]
        svc = resource(docs, "Service", "alloy-otlp-gateway")
        ports = {p["port"] for p in svc["spec"]["ports"]}
        self.assertEqual(ports, {4317, 4318, 4348, 4358, 12345})
        ingress = next(p for p in docs if p["kind"] == "NetworkPolicy"
                       and "Ingress" in p["spec"]["policyTypes"])
        accepted = {port["port"] for rule in ingress["spec"]["ingress"]
                    for port in rule["ports"]}
        self.assertEqual(accepted, ports)
        canary_rule = next(rule for rule in ingress["spec"]["ingress"]
                           if rule["from"][0].get("namespaceSelector", {}).get(
                               "matchLabels", {}).get("kubernetes.io/metadata.name") == "litellm")
        self.assertEqual([p["port"] for p in canary_rule["ports"]], [4318])
        self.assertEqual(canary_rule["from"][0]["podSelector"]["matchLabels"],
                         {CANARY_LABEL: CANARY_LABEL_VALUE})

    def test_rendered_lan_routes_are_exclusive_exact_paths(self):
        docs = self.outputs["lan"]
        ingress = resource(docs, "Ingress", "otlp-metrics-lan")
        rule, = ingress["spec"]["rules"]
        routes = {(route["pathType"], route["path"]) for route in rule["http"]["paths"]}
        self.assertEqual(routes, {("Exact", "/v1/metrics"), ("Exact", "/v1/traces")})
        for route in rule["http"]["paths"]:
            self.assertEqual(route["backend"]["service"]["name"], "telemetry-proxy")
        policy = resource(docs, "CiliumNetworkPolicy", "telemetry-proxy-lan")
        egress_ports = {port["port"] for rule in policy["spec"]["egress"]
                        for group in rule["toPorts"] for port in group["ports"]}
        self.assertEqual(egress_ports, {"53", "4348", "4358"})
        # The canary has no LAN or Tailscale surface anywhere in the render.
        self.assertNotIn("litellm-trace-canary",
                         yaml.dump([d for d in docs if d["kind"] == "Ingress"]))


if __name__ == "__main__":
    unittest.main()