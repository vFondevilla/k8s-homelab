import ipaddress
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT.parent.parent


class ManifestRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rendered = subprocess.run(["kustomize", "build", "--enable-helm", str(ROOT)], check=True, capture_output=True, text=True).stdout
        cls.resources = [item for item in yaml.safe_load_all(rendered) if isinstance(item, dict)]

    def find(self, kind, name):
        return next(item for item in self.resources if item.get("kind") == kind and item.get("metadata", {}).get("name") == name)

    def test_component_base_selected_by_management_overlay(self):
        overlay = (ROOT / "kustomization.yaml").read_text()
        self.assertIn("../../base", overlay)
        self.assertTrue((COMPONENT / "base" / "kustomization.yaml").is_file())

    def test_only_organization_runners_and_credentials_are_rendered(self):
        def resources(kind):
            return [item for item in self.resources if item["kind"] == kind]

        self.assertEqual({item["metadata"]["name"] for item in resources("Namespace")},
                         {"arc-system", "arc-runners-cloud-viking"})
        runner_set, = resources("AutoscalingRunnerSet")
        self.assertEqual(runner_set["metadata"]["namespace"], "arc-runners-cloud-viking")
        spec = runner_set["spec"]
        self.assertEqual(spec["githubConfigUrl"], "https://github.com/cloud-viking-io")
        self.assertEqual(spec["runnerGroup"], "cloud-viking-io")
        self.assertEqual((spec["minRunners"], spec["maxRunners"]), (0, 5))
        secret, = resources("ExternalSecret")
        self.assertEqual(secret["metadata"]["namespace"], runner_set["metadata"]["namespace"])
        self.assertEqual(secret["spec"]["target"]["name"], spec["githubConfigSecret"])
        self.assertEqual({entry["remoteRef"]["key"] for entry in secret["spec"]["data"]},
                         {"GitHub ARC cloud-viking-io"})

    def test_network_policies_have_valid_cidrs_dns_and_private_denials(self):
        policy = self.find("NetworkPolicy", "runner-public-egress-only")
        self.assertEqual(policy["metadata"]["namespace"], "arc-runners-cloud-viking")
        egress = policy["spec"]["egress"]
        blocks = [peer["ipBlock"] for rule in egress for peer in rule.get("to", []) if "ipBlock" in peer]
        self.assertTrue(blocks, policy["metadata"])
        for block in blocks:
            network = ipaddress.ip_network(block["cidr"])
            public_probe = ipaddress.ip_address("8.8.8.8" if network.version == 4 else "2606:4700:4700::1111")
            if public_probe in network:
                self.assertFalse(any(public_probe in ipaddress.ip_network(cidr) for cidr in block.get("except", [])))
            for excluded in block.get("except", []):
                self.assertTrue(ipaddress.ip_network(excluded).subnet_of(network), (block, excluded))
            probes = (["10.1.2.3", "10.20.0.4", "172.20.1.1", "172.20.0.5", "192.168.1.2", "192.168.1.7",
                       "127.0.0.1", "169.254.169.254", "100.64.1.1", "100.64.1.2"] if network.version == 4 else ["fc00::1", "fe80::1"])
            for address in probes:
                candidate = ipaddress.ip_address(address)
                if candidate in network:
                    self.assertTrue(any(candidate in ipaddress.ip_network(cidr) for cidr in block.get("except", [])), (block, address))
        dns = [rule for rule in egress if any(port.get("port") == 53 for port in rule.get("ports", []))]
        self.assertEqual({(port["protocol"], port["port"]) for rule in dns for port in rule["ports"]}, {("UDP", 53), ("TCP", 53)})
        public = [rule for rule in egress if any("ipBlock" in peer for peer in rule.get("to", []))]
        self.assertEqual(len(public), 1)
        self.assertEqual(public[0]["ports"], [{"protocol": "TCP", "port": 443}])
        self.assertTrue(any(ipaddress.ip_address("8.8.8.8") in ipaddress.ip_network(block["cidr"])
                            for block in blocks))
        cilium = [item for item in self.resources if item.get("kind") == "CiliumNetworkPolicy"]
        self.assertEqual(cilium, [])

    def test_org_runner_and_listener_pods_are_compliant(self):
        runner_set = self.find("AutoscalingRunnerSet", "cloud-viking-io")
        for spec in (runner_set["spec"]["template"]["spec"], runner_set["spec"]["listenerTemplate"]["spec"]):
            self.assertEqual(spec["securityContext"]["runAsUser"], 1001)
            self.assertEqual(spec["securityContext"]["runAsGroup"], 1001)
            self.assertEqual(spec["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")
        runner = runner_set["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(runner["image"], "ghcr.io/actions/actions-runner:2.338.2")
        self.assertEqual(runner["securityContext"]["capabilities"]["drop"], ["ALL"])
        for pod_spec in (runner_set["spec"]["template"]["spec"], runner_set["spec"]["listenerTemplate"]["spec"]):
            self.assertTrue(pod_spec["securityContext"]["runAsNonRoot"])
            for container in pod_spec["containers"]:
                self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
                self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])

    def test_org_docker_daemon_is_ephemeral_and_runner_uses_shared_socket(self):
        runner_set = self.find("AutoscalingRunnerSet", "cloud-viking-io")
        self.assertIn("hwpo-flex-publisher", runner_set["spec"]["runnerScaleSetLabels"])
        pod = runner_set["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        daemon = next(c for c in pod["initContainers"] if c["name"] == "dind")
        self.assertEqual(daemon["restartPolicy"], "Always")
        self.assertTrue(daemon["securityContext"]["privileged"])
        self.assertFalse(daemon["securityContext"]["runAsNonRoot"])
        self.assertEqual(daemon["securityContext"]["runAsUser"], 0)
        self.assertNotIn("--host=tcp", " ".join(daemon["args"]))
        runner = pod["containers"][0]
        self.assertEqual(next(e["value"] for e in runner["env"] if e["name"] == "DOCKER_HOST"), "unix:///var/run/docker.sock")
        for container in (runner, daemon):
            self.assertEqual(next(v["mountPath"] for v in container["volumeMounts"] if v["name"] == "dind-sock"), "/var/run")
        self.assertEqual(pod["securityContext"]["fsGroup"], 123)
        self.assertTrue(all("emptyDir" in v and "hostPath" not in v for v in pod["volumes"]))

    def test_zot_access_is_limited_to_organization_runners(self):
        policy = self.find("NetworkPolicy", "runner-zot-egress")
        self.assertEqual(policy["metadata"]["namespace"], "arc-runners-cloud-viking")
        self.assertEqual(policy["spec"]["egress"], [
            {"to": [{"ipBlock": {"cidr": "10.253.0.131/32"}}], "ports": [{"protocol": "TCP", "port": 443}]},
            {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "zot"}},
                      "podSelector": {"matchLabels": {"app.kubernetes.io/instance": "zot", "app.kubernetes.io/name": "zot"}}}],
             "ports": [{"protocol": "TCP", "port": 5000}]},
        ])
        namespaces = {x["metadata"]["name"]: x["metadata"].get("labels", {}) for x in self.resources if x.get("kind") == "Namespace"}
        self.assertEqual(namespaces["arc-runners-cloud-viking"]["pod-security.kubernetes.io/enforce"], "privileged")
        self.assertEqual(namespaces["arc-system"]["pod-security.kubernetes.io/enforce"], "restricted")


if __name__ == "__main__":
    unittest.main()
