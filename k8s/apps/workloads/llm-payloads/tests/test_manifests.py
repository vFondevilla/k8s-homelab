"""Static manifest checks for the llm-payloads component (VFO-73).

The component is registered once in the management ApplicationSet. These
tests pin the registration, the per-resource namespaces (no cross-resource
namespace override), the staged-vs-active composition, the LAN ingress and
policy contracts, and the Hermes tool-writer signed-S3 allowlist proxy.
"""

import pathlib
import re
import os
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[5]
COMPONENT = ROOT / "k8s" / "apps" / "workloads" / "llm-payloads"
GARAGE = ROOT / "k8s" / "apps" / "platform" / "garage"
APPLICATIONSET = ROOT / "k8s" / "argocd" / "applicationsets" / "management" / "apps-control-plane.yaml"
MANAGEMENT_OVERLAY = COMPONENT / "overlays" / "management" / "kustomization.yaml"


def manifests():
    for path in sorted(COMPONENT.rglob("*.yaml")):
        if path.name == "kustomization.yaml":
            continue
        docs = [d for d in yaml.safe_load_all(path.read_text()) if d]
        yield path, docs


def load(path):
    return yaml.safe_load(path.read_text())


def resource(docs, kind, name):
    return next(d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == name)


class RegistrationTests(unittest.TestCase):
    def test_management_overlay_registered_exactly_once(self):
        text = APPLICATIONSET.read_text()
        registered = "k8s/apps/workloads/llm-payloads/overlays/management"
        self.assertEqual(text.count(registered), 1)

    def test_staged_paths_are_not_registered(self):
        text = APPLICATIONSET.read_text()
        for staged in ("llm-payloads/staged", "llm-payloads/writer"):
            self.assertNotIn(staged, text)

    def test_overlay_has_no_cross_resource_namespace_override(self):
        overlay = load(MANAGEMENT_OVERLAY)
        self.assertNotIn("namespace", overlay)
        self.assertIn("../../base", overlay["resources"])
        self.assertIn("../../staged/litellm-integration", overlay["resources"])
        self.assertIn("../../writer", overlay["resources"])
        self.assertIn("reader-lan-ingress.yaml", overlay["resources"])
        self.assertIn("reader-lan-networkpolicy.yaml", overlay["resources"])


class ManifestBasics(unittest.TestCase):
    def test_all_manifests_parse(self):
        count = 0
        for path, docs in manifests():
            for doc in docs:
                self.assertIn("kind", doc, str(path))
                count += 1
        self.assertGreater(count, 5)

    def test_reader_deployment_hygiene(self):
        docs = dict()
        for path, docs_list in manifests():
            if path.name == "reader-deployment.yaml":
                docs = docs_list[0]
        container = docs["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["image"], "python:3.13.2-slim-bookworm")
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        pod = docs["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual(pod["securityContext"]["runAsNonRoot"], True)
        env_names = {e["name"] for e in container["env"]}
        self.assertEqual(env_names, {"PAYLOAD_READER_TOKEN", "S3_ACCESS_KEY_ID",
                                     "S3_SECRET_ACCESS_KEY"})
        for env in container["env"]:
            self.assertIn("valueFrom", env)

    def test_external_secrets_have_no_literals(self):
        for path, docs in manifests():
            for doc in docs:
                if doc.get("kind") != "ExternalSecret":
                    continue
                text = path.read_text()
                self.assertNotIn("value:", text)
                for item in doc["spec"]["data"]:
                    self.assertNotIn("value", item)
                    self.assertIn("remoteRef", item)

    def test_networkpolicy_restricts_sources(self):
        for path, docs in manifests():
            if path.name != "reader-networkpolicy.yaml":
                continue
            policy = docs[0]
            sources = [entry["from"][0] for entry in policy["spec"]["ingress"]]
            namespaces = {s["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
                          for s in sources}
            self.assertEqual(namespaces, {"tailscale", "prom", "llm-payloads"})
            tailscale = next(s for s in sources if s["namespaceSelector"]["matchLabels"][
                "kubernetes.io/metadata.name"] == "tailscale")
            self.assertEqual(tailscale["podSelector"]["matchLabels"][
                "tailscale.com/parent-resource-type"], "ingress")
            self.assertEqual(tailscale["podSelector"]["matchLabels"][
                "tailscale.com/parent-resource"], "llm-payload-reader-tailscale")
            prom = next(s for s in sources if s["namespaceSelector"]["matchLabels"][
                "kubernetes.io/metadata.name"] == "prom")
            self.assertEqual(prom["podSelector"]["matchLabels"]["app.kubernetes.io/name"], "prometheus")

    def test_reader_config_has_no_secrets(self):
        for path, docs in manifests():
            if path.name == "reader-configmap.yaml":
                data = docs[0]["data"]
                self.assertNotIn("PAYLOAD_READER_TOKEN", data)
                self.assertNotIn("S3_SECRET_ACCESS_KEY", data)
                self.assertEqual(data["PAYLOAD_RETENTION_DAYS"], "7")

    def test_writer_adapter_no_plaintext_secrets(self):
        text = (COMPONENT / "staged" / "litellm-integration" / "llm_payload_capture.py").read_text()
        self.assertFalse(re.search(r"(?i)(access_key|secret)\s*=\s*['\"][A-Za-z0-9]{16,}", text))


class LanIngressContract(unittest.TestCase):
    def test_reader_lan_ingress_is_private_forced_https_and_route_limited(self):
        docs = [d for d in yaml.safe_load_all(
            (MANAGEMENT_OVERLAY.parent / "reader-lan-ingress.yaml").read_text()) if d]
        ingress = docs[0]
        self.assertEqual(ingress["kind"], "Ingress")
        self.assertEqual(ingress["metadata"]["namespace"], "llm-payloads")
        annotations = ingress["metadata"]["annotations"]
        self.assertEqual(annotations["ingress.cilium.io/force-https"], "enabled")
        self.assertEqual(annotations["external-dns.alpha.kubernetes.io/cloudflare-proxied"], "false")
        self.assertEqual(annotations["cert-manager.io/cluster-issuer"], "letsencrypt-prod")
        spec = ingress["spec"]
        self.assertEqual(spec["ingressClassName"], "cilium")
        rule, = spec["rules"]
        self.assertEqual(rule["host"], "llm-payloads.prod.fondevilla.io")
        self.assertEqual(spec["tls"][0]["hosts"], [rule["host"]])
        routes = {(p["path"], p["pathType"]) for p in rule["http"]["paths"]}
        self.assertEqual(routes, {("/login", "Exact"), ("/payloads", "Prefix")})
        for path in rule["http"]["paths"]:
            self.assertEqual(path["backend"]["service"],
                             {"name": "llm-payload-reader", "port": {"name": "http"}})

    def test_reader_lan_policy_uses_from_entities_ingress_only(self):
        policy = load(MANAGEMENT_OVERLAY.parent / "reader-lan-networkpolicy.yaml")
        self.assertEqual(policy["kind"], "CiliumNetworkPolicy")
        self.assertEqual(policy["metadata"]["namespace"], "llm-payloads")
        self.assertEqual(policy["spec"]["endpointSelector"]["matchLabels"], {
            "app.kubernetes.io/name": "llm-payload-reader",
            "app.kubernetes.io/component": "payload-reader",
        })
        rule, = policy["spec"]["ingress"]
        self.assertEqual(rule["fromEntities"], ["ingress"])
        port_rule, = rule["toPorts"]
        self.assertEqual(port_rule["ports"], [{"port": "8080", "protocol": "TCP"}])
        methods = {(entry["method"], entry["path"]) for entry in port_rule["rules"]["http"]}
        self.assertEqual(methods, {
            ("GET", "/login([?].*)?"),
            ("POST", "/login([?].*)?"),
            ("GET", "/payloads/[0-9a-f]{32}([?].*)?"),
            ("HEAD", "/payloads/[0-9a-f]{32}([?].*)?"),
        })
        # No metrics, health or any other route is reachable via the ingress.
        self.assertNotIn("metrics", yaml.safe_dump(port_rule))
        self.assertNotIn("health", yaml.safe_dump(port_rule))


class StagedComposition(unittest.TestCase):
    def test_tailscale_ingress_stays_staged_and_route_limited(self):
        staged = COMPONENT / "staged" / "ingress"
        selected = load(staged / "kustomization.yaml")
        self.assertEqual(selected["resources"], ["tailscale.yaml"])
        docs = [d for d in yaml.safe_load_all((staged / "tailscale.yaml").read_text()) if d]
        self.assertEqual(len(docs), 1)
        ingress = docs[0]
        self.assertEqual(ingress["spec"]["ingressClassName"], "tailscale")
        self.assertEqual(ingress["metadata"]["name"], "llm-payload-reader-tailscale")
        self.assertNotIn("tls", ingress["spec"])
        rule, = ingress["spec"]["rules"]
        routes = {(p["path"], p["pathType"]) for p in rule["http"]["paths"]}
        self.assertEqual(routes, {("/login", "Exact"), ("/payloads", "Prefix")})
        self.assertFalse((staged / "lan-and-tailscale.yaml").exists())

    def test_litellm_integration_artifacts_exclude_activation_patches(self):
        kustomization = load(COMPONENT / "staged" / "litellm-integration" / "kustomization.yaml")
        self.assertEqual(kustomization["namespace"], "litellm")
        self.assertEqual(kustomization["resources"], [
            "litellm-payloads-external-secret.yaml",
            "litellm-payload-capture-configmap.yaml",
        ])
        # The deployment patch and callback snippet stay manual activation
        # artifacts; they are never part of the registered render.
        self.assertNotIn("litellm-deployment-callback-patch.yaml",
                         yaml.safe_dump(kustomization))
        self.assertNotIn("litellm-config-callback.snippet.yaml",
                         yaml.safe_dump(kustomization))

    def test_writer_config_defaults_capture_disabled(self):
        path = COMPONENT / "staged" / "litellm-integration" / "litellm-payload-capture-configmap.yaml"
        data = load(path)["data"]
        self.assertEqual(data["LLM_PAYLOAD_CAPTURE_ENABLED"], "false")
        self.assertEqual(data["LLM_PAYLOAD_S3_BUCKET"], "llm-payloads")
        self.assertEqual(data["LLM_PAYLOAD_S3_ENDPOINT"], "http://garage.garage.svc:3900")
        self.assertEqual(data["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"], "false")
        self.assertEqual(int(data["LLM_PAYLOAD_MAX_BYTES"]), 8 * 1024 * 1024)
        self.assertEqual(int(data["LLM_PAYLOAD_QUEUE_BYTES"]), 32 * 1024 * 1024)
        self.assertLessEqual(int(data["LLM_PAYLOAD_QUEUE_MAX"]), 32)


class HermesWriterProxyContract(unittest.TestCase):
    def setUp(self):
        self.writer = COMPONENT / "writer"
        self.conf = (self.writer / "nginx.conf").read_text()

    def test_allowlist_is_single_signed_put_only(self):
        self.assertIn("location ~ ^/llm-payloads/[0-9a-f]{32}\\.json$ {", self.conf)
        self.assertIn("if ($request_method != PUT) { return 405; }", self.conf)
        self.assertIn("if ($is_args) { return 403; }", self.conf)
        self.assertRegex(self.conf, r"location / \{\s*return 403;")
        self.assertIn("proxy_pass http://garage.garage.svc:3900;", self.conf)
        # No list/multipart/delete/admin routing exists anywhere in the config.
        for forbidden in ("DELETE", "list-type", "uploads", "uploadId", "3903"):
            self.assertNotIn(forbidden, self.conf)

    def test_sigv4_host_path_headers_body_are_preserved(self):
        self.assertIn("proxy_set_header Host $http_host;", self.conf)
        self.assertIn("proxy_request_buffering off;", self.conf)
        self.assertIn("underscores_in_headers on;", self.conf)
        self.assertIn("client_max_body_size 8m;", self.conf)
        # The body is streamed, never spooled to disk.
        self.assertNotIn("proxy_request_buffering on", self.conf)

    def test_logs_and_errors_exclude_uri_query_and_body(self):
        self.assertIn("error_log /dev/null;", self.conf)
        self.assertIn("route=$payload_route", self.conf)
        self.assertIn("status=$status", self.conf)
        self.assertIn("bytes=$body_bytes_sent", self.conf)
        for unsafe in ("$request_uri", "$args", "$request_body", "$http_authorization"):
            self.assertNotIn(unsafe, self.conf)

    def test_policy_reaches_only_ingress_and_garage_s3(self):
        policy = load(self.writer / "networkpolicy.yaml")
        self.assertEqual(policy["kind"], "CiliumNetworkPolicy")
        self.assertEqual(policy["metadata"]["namespace"], "llm-payloads")
        ingress, = policy["spec"]["ingress"]
        self.assertEqual(ingress["fromEntities"], ["ingress"])
        port_rule, = ingress["toPorts"]
        self.assertEqual(port_rule["ports"], [{"port": "8080", "protocol": "TCP"}])
        rules, = port_rule["rules"]["http"]
        self.assertEqual(rules["method"], "PUT")
        egress_ports = {p["port"] for rule in policy["spec"]["egress"]
                        for group in rule["toPorts"] for p in group["ports"]}
        self.assertEqual(egress_ports, {"53", "3900"})
        targets = [tuple(sorted(ep["matchLabels"].items()))
                   for rule in policy["spec"]["egress"] for ep in rule["toEndpoints"]]
        self.assertTrue(any("k8s:io.kubernetes.pod.namespace" in dict(t)
                            and dict(t)["k8s:io.kubernetes.pod.namespace"] == "garage"
                            for t in targets))

    def test_writer_ingress_is_private_forced_https(self):
        ingress = load(self.writer / "ingress.yaml")
        annotations = ingress["metadata"]["annotations"]
        self.assertEqual(annotations["ingress.cilium.io/force-https"], "enabled")
        self.assertEqual(annotations["external-dns.alpha.kubernetes.io/cloudflare-proxied"], "false")
        spec = ingress["spec"]
        self.assertEqual(spec["ingressClassName"], "cilium")
        rule, = spec["rules"]
        self.assertEqual(rule["host"], "llm-payload-writer.prod.fondevilla.io")
        self.assertEqual(spec["tls"][0]["hosts"], [rule["host"]])

    def test_writer_deployment_never_mounts_credentials(self):
        deployment = load(self.writer / "deployment.yaml")
        pod = deployment["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        container = pod["containers"][0]
        self.assertRegex(container["image"], r"^nginxinc/nginx-unprivileged:\d+\.\d+\.\d+-alpine$")
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        volume_names = {v["name"] for v in pod["volumes"]}
        self.assertEqual(volume_names, {"config", "tmp"})
        for volume in pod["volumes"]:
            self.assertNotIn("secret", volume)

    def test_hermes_secret_is_namespace_local_for_handoff(self):
        secret = resource([d for d in yaml.safe_load_all(
            (self.writer / "external-secret.yaml").read_text()) if d],
            "ExternalSecret", "garage-key-hermes-tool-payloads")
        self.assertEqual(secret["metadata"]["namespace"], "llm-payloads")
        items = {item["secretKey"]: item["remoteRef"] for item in secret["spec"]["data"]}
        self.assertEqual(set(items), {"accessKeyId", "secretAccessKey"})
        for remote in items.values():
            self.assertEqual(remote["key"], "garage-key-hermes-tool-payloads")
        self.assertEqual(items["accessKeyId"]["property"], "username")
        self.assertEqual(items["secretAccessKey"]["property"], "password")


class GarageIntegrationContract(unittest.TestCase):
    def test_hermes_key_is_write_only_and_matches_eso_source(self):
        import json
        config = json.loads((GARAGE / "overlays" / "management" / "bootstrap-config.json").read_text())
        keys = {key["name"]: key for key in config["keys"]}
        self.assertIn("hermes-tool-payloads", keys)
        self.assertEqual(keys["hermes-tool-payloads"]["buckets"], {"llm-payloads": ["write"]})
        # Secret name, 1Password item and bootstrap secretDir all derive from
        # the native key name with the garage-key- prefix.
        eso_item = "garage-key-" + keys["hermes-tool-payloads"]["name"]
        self.assertEqual(keys["hermes-tool-payloads"]["secretDir"], "/secrets/" + eso_item)
        secret = resource([d for d in yaml.safe_load_all(
            (COMPONENT / "writer" / "external-secret.yaml").read_text()) if d],
            "ExternalSecret", eso_item)
        for item in secret["spec"]["data"]:
            self.assertEqual(item["remoteRef"]["key"], eso_item)

    def test_garage_policy_admits_payload_clients_on_s3_port_only(self):
        policies = [d for d in yaml.safe_load_all(
            (GARAGE / "overlays" / "management" / "networkpolicy.yaml").read_text()) if d]
        policy = resource(policies, "NetworkPolicy", "garage-core")
        expected = {
            ("llm-payloads", "llm-payload-reader"),
            ("litellm", "litellm"),
            ("llm-payloads", "llm-payload-writer"),
        }
        found = set()
        for rule in policy["spec"]["ingress"]:
            ports = {p["port"] for p in rule.get("ports", [])}
            for peer in rule.get("from", []):
                namespace = peer.get("namespaceSelector", {}).get("matchLabels", {}).get(
                    "kubernetes.io/metadata.name")
                name = peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/name")
                if (namespace, name) in expected:
                    found.add((namespace, name))
                    self.assertEqual(ports, {3900}, f"admin port leaked to {namespace}/{name}")
        self.assertEqual(found, expected)


class RenderedComposition(unittest.TestCase):
    def test_rendered_litellm_activation_composition(self):
        binary = os.environ.get("KUSTOMIZE_BINARY") or shutil.which("kustomize")
        if not binary:
            self.skipTest("set KUSTOMIZE_BINARY to kustomize v5 to run staged activation render")
        repo = COMPONENT.parents[3]
        with tempfile.TemporaryDirectory(prefix="vfo73-render-") as temp:
            root = pathlib.Path(temp)
            shutil.copytree(repo / "k8s/apps/workloads/litellm", root / "litellm")
            shutil.copytree(COMPONENT / "staged/litellm-integration",
                            root / "llm-payloads/staged/litellm-integration")

            base_config = yaml.safe_load((root / "litellm/base/configmap.yaml").read_text())
            config = yaml.safe_load(base_config["data"]["config.yaml"])
            callbacks = config["litellm_settings"]["callbacks"]
            self.assertEqual(callbacks, ["prometheus"])
            snippet = (root / "llm-payloads/staged/litellm-integration/litellm-config-callback.snippet.yaml").read_text()
            self.assertIn("llm_payload_capture.proxy_handler_instance", snippet)
            config["litellm_settings"]["callbacks"] = callbacks + ["llm_payload_capture.proxy_handler_instance"]
            generated_config = root / "config.yaml"
            generated_config.write_text(yaml.safe_dump(config, sort_keys=False))

            (root / "kustomization.yaml").write_text("""apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: litellm
resources:
  - litellm/overlays/management
  - llm-payloads/staged/litellm-integration
patches:
  - path: llm-payloads/staged/litellm-integration/litellm-deployment-callback-patch.yaml
configMapGenerator:
  - name: litellm-config
    namespace: litellm
    behavior: replace
    files:
      - config.yaml
generatorOptions:
  disableNameSuffixHash: true
""")
            result = subprocess.run([binary, "build", str(root)], check=False,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            rendered = result.stdout
            docs = [doc for doc in yaml.safe_load_all(rendered) if isinstance(doc, dict)]
            by_key = {(doc.get("kind"), doc.get("metadata", {}).get("name")): doc for doc in docs}
            deployment = by_key[("Deployment", "litellm")]
            container = next(c for c in deployment["spec"]["template"]["spec"]["containers"]
                             if c["name"] == "litellm")
            self.assertTrue(any(x.get("name") == "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY"
                                for x in container["env"]))
            self.assertTrue(any(x.get("configMapRef", {}).get("name") == "litellm-payload-capture-config"
                                for x in container["envFrom"]))
            self.assertTrue(any(x.get("name") == "payload-callback"
                                for x in deployment["spec"]["template"]["spec"]["volumes"]))
            capture_config = yaml.safe_load(by_key[("ConfigMap", "litellm-config")]["data"]["config.yaml"])
            self.assertEqual(capture_config["litellm_settings"]["callbacks"],
                             ["prometheus", "llm_payload_capture.proxy_handler_instance"])
            self.assertIn(("ExternalSecret", "garage-key-payloads"), by_key)
            self.assertIn(("ConfigMap", "litellm-payload-callback"), by_key)

    def test_management_overlay_render_keeps_resource_namespaces(self):
        binary = os.environ.get("KUSTOMIZE_BINARY") or shutil.which("kustomize")
        if not binary:
            self.skipTest("set KUSTOMIZE_BINARY to kustomize v5 to run the management render")
        result = subprocess.run([binary, "build", str(MANAGEMENT_OVERLAY.parent)],
                                check=False, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        docs = [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]
        by_key = {(doc.get("kind"), doc.get("metadata", {}).get("name")): doc for doc in docs}
        # The component namespace exists (cluster-scoped, no namespace field).
        self.assertIn(("Namespace", "llm-payloads"), by_key)
        # Reader, writer and ingress resources stay in llm-payloads...
        for key in (("ExternalSecret", "garage-key-payloads-reader"),
                    ("ExternalSecret", "llm-payload-reader-auth"),
                    ("ExternalSecret", "garage-key-hermes-tool-payloads"),
                    ("ConfigMap", "llm-payload-reader-code"),
                    ("ConfigMap", "llm-payload-writer-config"),
                    ("Deployment", "llm-payload-reader"),
                    ("Deployment", "llm-payload-writer"),
                    ("Ingress", "llm-payload-reader-lan"),
                    ("Ingress", "llm-payload-writer-lan")):
            self.assertIn(key, by_key, str(key))
            self.assertEqual(by_key[key]["metadata"].get("namespace"), "llm-payloads", str(key))
        # ...while the writer-side LiteLLM artifacts stay namespace-local.
        for key in (("ExternalSecret", "garage-key-payloads"),
                    ("ConfigMap", "litellm-payload-callback"),
                    ("ConfigMap", "litellm-payload-capture-config")):
            self.assertIn(key, by_key, str(key))
            self.assertEqual(by_key[key]["metadata"].get("namespace"), "litellm", str(key))
        capture = by_key[("ConfigMap", "litellm-payload-capture-config")]
        self.assertEqual(capture["data"]["LLM_PAYLOAD_CAPTURE_ENABLED"], "false")
        # No LiteLLM workload resource is created or patched by this overlay.
        self.assertNotIn(("Deployment", "litellm"), by_key)
        self.assertNotIn(("ConfigMap", "litellm-config"), by_key)


if __name__ == "__main__":
    unittest.main()
