"""Check the rendered management overlay without connecting to a cluster."""

import subprocess
import unittest
from pathlib import Path

import yaml


APP = Path(__file__).resolve().parents[1]
ROOT = APP.parents[3]
LAB = "10.2.0.0/24"
VIP = "10.253.0.50"
PORTS = {(69, "UDP"), (7080, "TCP"), (7443, "TCP"), (42113, "TCP")}


class ManagementOverlay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rendered = subprocess.check_output(
            ["kubectl", "kustomize", "--enable-helm", APP / "overlays/management"],
            text=True,
        )
        cls.resources = [obj for obj in yaml.safe_load_all(rendered) if obj]
        cls.config = cls.find("ConfigMap", "tinkerbell")["data"]
        cls.deployment = cls.find("Deployment", "tinkerbell")["spec"]

    @classmethod
    def find(cls, kind, name):
        obj, = [r for r in cls.resources if r["kind"] == kind and r["metadata"]["name"] == name]
        return obj

    def test_proxy_is_on_the_unnumbered_lab_vlan(self):
        node = ROOT / "talos/homelab/patches/nodes/worker/worker01.yaml"
        vlan, = [doc for doc in yaml.safe_load_all(node.read_text()) if doc.get("name") == "pxe0"]
        self.assertEqual(vlan["kind"], "VLANConfig")
        self.assertEqual((vlan["parent"], vlan["vlanID"], vlan["up"]), ("mgmt0", 5, True))
        self.assertFalse(vlan.get("addresses") or vlan.get("routes"))
        config = self.find("CiliumNodeConfig", "tinkerbell-kube-lab")["spec"]
        selector = {"kubernetes.io/hostname": "worker01"}
        self.assertEqual(config["nodeSelector"]["matchLabels"], selector)
        self.assertEqual(config["defaults"]["vlan-bpf-bypass"], str(vlan["vlanID"]))
        self.assertEqual(self.deployment["template"]["spec"]["nodeSelector"], selector)
        self.assertEqual(self.deployment["replicas"], 1)
        self.assertEqual(self.deployment["strategy"]["type"], "Recreate")
        self.assertEqual(self.config["TINKERBELL_DHCP_ENABLED_V4"], "true")
        self.assertEqual(self.config["TINKERBELL_DHCP_MODE_V4"], "proxy")
        self.assertEqual(self.config["TINKERBELL_DHCP_CONDUIT_INTERFACE"], vlan["name"])
        self.assertEqual(self.config["TINKERBELL_DHCP_CONDUIT_TYPE"], "ipvlan")
        self.assertEqual(self.config["TINKERBELL_DHCP_CONDUIT_ENABLED"], "true")

    def test_lab_only_boot_services(self):
        lb, = [r for r in self.resources if r["kind"] == "Service" and r["spec"]["type"] == "LoadBalancer"]
        spec = lb["spec"]
        self.assertEqual(spec["loadBalancerIP"], VIP)
        self.assertEqual(self.config["TINKERBELL_PUBLIC_IP_V4"], VIP)
        self.assertEqual(spec["externalTrafficPolicy"], "Local")
        self.assertFalse(spec["allocateLoadBalancerNodePorts"])
        self.assertEqual(spec["loadBalancerSourceRanges"], [LAB])
        self.assertEqual({(p["port"], p["protocol"]) for p in spec["ports"]}, PORTS)
        labels = self.deployment["template"]["metadata"]["labels"]
        policy = self.find("CiliumNetworkPolicy", "tinkerbell-ingress")["spec"]
        self.assertTrue(policy["endpointSelector"]["matchLabels"].items() <= labels.items())
        for rule in policy["ingress"]:
            if "fromCIDR" not in rule:
                self.assertTrue(rule["fromEntities"])
                self.assertTrue(set(rule["fromEntities"]) <= {"kube-apiserver", "host", "remote-node"})
        lab, = [rule for rule in policy["ingress"] if "fromCIDR" in rule]
        self.assertEqual(lab["fromCIDR"], [LAB])
        self.assertEqual({(int(p["port"]), p["protocol"]) for group in lab["toPorts"]
                          for p in group["ports"]}, PORTS)

    def test_tls_and_artifacts(self):
        service = self.find("Service", "tinkerbell")
        host = service["metadata"]["annotations"]["external-dns.alpha.kubernetes.io/hostname"]
        cert = self.find("Certificate", "tinkerbell-boot-tls")["spec"]
        self.assertEqual(cert["dnsNames"], [host])
        self.assertEqual(self.config["TINKERBELL_IPXE_SCRIPT_TINK_SERVER_ADDR_PORT_V4"], f"{host}:42113")
        self.assertEqual(self.config["TINKERBELL_IPXE_SCRIPT_TINK_SERVER_USE_TLS"], "true")
        self.assertEqual(self.config["TINKERBELL_IPXE_SCRIPT_TINK_SERVER_INSECURE_TLS"], "false")
        self.assertEqual(self.config["TINKERBELL_TOOTLES_INSTANCE_ENDPOINT"], "false")
        self.assertEqual(self.config["TINKERBELL_RUFIO_VERIFY_BMC_TLS"], "true")
        self.assertEqual(self.config["TINKERBELL_IPXE_HTTP_SCRIPT_OSIE_URL_V4"], f"http://{VIP}:7080/images")
        pod = self.deployment["template"]["spec"]
        volumes = {v["name"]: v for v in pod["volumes"]}
        self.assertEqual(volumes["boot-tls"]["secret"]["secretName"], cert["secretName"])
        for image in (pod["containers"][0]["image"], volumes["captain-artifacts"]["image"]["reference"],
                      self.config["TINKERBELL_IPXE_HTTP_SCRIPT_EXTRA_KERNEL_ARGS_V4"]):
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")

    def test_privilege_boundaries(self):
        pod = self.deployment["template"]["spec"]
        self.assertFalse(pod.get("hostNetwork") or any("hostPath" in v for v in pod["volumes"]))
        container, = pod["containers"]
        security = container["securityContext"]
        self.assertFalse(security.get("privileged") or security["allowPrivilegeEscalation"])
        self.assertEqual(security["capabilities"]["drop"], ["ALL"])
        self.assertEqual(set(security["capabilities"]["add"]), {"NET_ADMIN", "NET_RAW", "NET_BIND_SERVICE"})
        self.assertEqual(self.find("Role", "tinkerbell-credentials")["metadata"]["namespace"], "metal-01")
        binding = self.find("RoleBinding", "tinkerbell-credentials")
        self.assertEqual(binding["metadata"]["namespace"], "metal-01")
        self.assertEqual(binding["subjects"][0]["name"], pod["serviceAccountName"])
        for obj in self.resources:
            if obj["kind"] == "ClusterRole":
                for rule in obj["rules"]:
                    self.assertFalse({"*", "secrets"} & set(rule["resources"]))
                    if "customresourcedefinitions" in rule["resources"]:
                        self.assertFalse({"*", "delete", "deletecollection"} & set(rule["verbs"]))
                        if {"patch", "update"} & set(rule["verbs"]):
                            self.assertTrue(all(name.endswith(".tinkerbell.org") for name in rule["resourceNames"]))

    def test_no_automatic_provisioning(self):
        self.assertEqual(self.config["TINKERBELL_BACKEND_KUBE_NAMESPACE"], "metal-01")
        for action in ("ALLOW", "DENY"):
            self.assertEqual(self.config[f"TINKERBELL_BACKEND_KUBE_HARDWARE_REFERENCE_{action}_LIST_RULES"], "")
        for option in ("AUTO_DISCOVERY", "AUTO_ENROLLMENT", "AUTO_DISCOVERY_AUTO_ENROLLMENT"):
            self.assertEqual(self.config[f"TINKERBELL_TINK_SERVER_{option}_ENABLED"], "false")
        self.assertFalse(any(r["apiVersion"].split("/")[0].endswith("tinkerbell.org") for r in self.resources))
        example = ROOT / "k8s/fleet/examples/tinkerbell/kube-lab-hardware.yaml"
        hardware = yaml.safe_load(example.read_text())
        self.assertEqual(hardware["metadata"]["namespace"], "metal-01")
        self.assertTrue(hardware["spec"]["workflows"]["disabled"])
        nic = hardware["spec"]["networkInterfaces"][hardware["spec"]["agent"]["id"]]
        self.assertTrue(nic["netboot"]["disabled"])


if __name__ == "__main__":
    unittest.main()
