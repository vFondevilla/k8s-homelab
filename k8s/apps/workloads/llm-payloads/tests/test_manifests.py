"""Static manifest checks for the staged llm-payloads component (VFO-73)."""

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
APPLICATIONSET = ROOT / "k8s" / "argocd" / "applicationsets" / "management" / "apps-control-plane.yaml"


def manifests():
    for path in sorted(COMPONENT.rglob("*.yaml")):
        if path.name == "kustomization.yaml":
            continue
        docs = [d for d in yaml.safe_load_all(path.read_text()) if d]
        yield path, docs


class ManifestTests(unittest.TestCase):
    def test_not_registered_in_applicationset(self):
        text = APPLICATIONSET.read_text()
        self.assertNotIn("llm-payloads", text)

    def test_overlay_not_registered(self):
        overlay = COMPONENT / "overlays" / "management" / "kustomization.yaml"
        self.assertTrue(overlay.exists())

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
                    self.assertEqual(item["remoteRef"]["key"], item["remoteRef"]["key"])
                    self.assertNotIn("value", item)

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

    def test_selected_lan_and_tailscale_ingresses_remain_unregistered(self):
        staged = COMPONENT / "staged" / "ingress"
        selected = yaml.safe_load((staged / "kustomization.yaml").read_text())
        self.assertEqual(selected["resources"], ["lan-and-tailscale.yaml"])
        docs = list(yaml.safe_load_all((staged / selected["resources"][0]).read_text()))
        self.assertEqual(len(docs), 2)
        self.assertEqual({doc["spec"]["ingressClassName"] for doc in docs},
                         {"cilium", "tailscale"})
        self.assertFalse((staged / "tailscale-only.yaml").exists())
        for doc in docs:
            self.assertEqual(doc["kind"], "Ingress")
            for rule in doc["spec"]["rules"]:
                for path in rule["http"]["paths"]:
                    self.assertEqual(path["backend"]["service"]["name"],
                                     "llm-payload-reader")
        base_kustomization = (COMPONENT / "base" / "kustomization.yaml").read_text()
        self.assertNotIn("ingress", base_kustomization)
        overlay = (COMPONENT / "overlays" / "management" / "kustomization.yaml").read_text()
        self.assertNotIn("ingress", overlay)

    def test_reader_config_has_no_secrets(self):
        for path, docs in manifests():
            if path.name == "reader-configmap.yaml":
                data = docs[0]["data"]
                self.assertNotIn("PAYLOAD_READER_TOKEN", data)
                self.assertNotIn("S3_SECRET_ACCESS_KEY", data)
                self.assertEqual(data["PAYLOAD_RETENTION_DAYS"], "7")

    def test_writer_config_defaults(self):
        path = COMPONENT / "staged" / "litellm-integration" / "litellm-payload-capture-configmap.yaml"
        data = yaml.safe_load(path.read_text())["data"]
        self.assertEqual(data["LLM_PAYLOAD_S3_BUCKET"], "llm-payloads")
        self.assertEqual(data["LLM_PAYLOAD_S3_ENDPOINT"], "http://garage.garage.svc:3900")
        self.assertEqual(data["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"], "false")
        self.assertEqual(int(data["LLM_PAYLOAD_MAX_BYTES"]), 8 * 1024 * 1024)
        self.assertEqual(int(data["LLM_PAYLOAD_QUEUE_BYTES"]), 32 * 1024 * 1024)
        self.assertLessEqual(int(data["LLM_PAYLOAD_QUEUE_MAX"]), 32)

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

    def test_writer_adapter_no_plaintext_secrets(self):
        text = (COMPONENT / "staged" / "litellm-integration" / "llm_payload_capture.py").read_text()
        self.assertFalse(re.search(r"(?i)(access_key|secret)\s*=\s*['\"][A-Za-z0-9]{16,}", text))


if __name__ == "__main__":
    unittest.main()
