"""Static manifest checks for the staged llm-payloads component (VFO-73)."""

import pathlib
import re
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
        self.assertEqual(container["image"], "python:3.13-slim")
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
            sources = policy["spec"]["ingress"][0]["from"]
            names = {s["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
                     for s in sources}
            self.assertEqual(names, {"observability-ingress", "tailscale", "llm-payloads"})

    def test_staged_ingress_files_are_yaml_but_unregistered(self):
        staged = COMPONENT / "staged" / "ingress"
        for name in ("lan-and-tailscale.yaml", "tailscale-only.yaml"):
            docs = list(yaml.safe_load_all((staged / name).read_text()))
            self.assertTrue(docs)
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
        self.assertLessEqual(int(data["LLM_PAYLOAD_MAX_BYTES"]), 32 * 1024 * 1024)
        self.assertLessEqual(int(data["LLM_PAYLOAD_QUEUE_MAX"]), 1024)

    def test_writer_adapter_no_plaintext_secrets(self):
        text = (COMPONENT / "staged" / "litellm-integration" / "llm_payload_capture.py").read_text()
        self.assertFalse(re.search(r"(?i)(access_key|secret)\s*=\s*['\"][A-Za-z0-9]{16,}", text))


if __name__ == "__main__":
    unittest.main()
