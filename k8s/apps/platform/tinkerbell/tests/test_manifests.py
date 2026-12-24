"""Check Tinkerbell, its fleet inventory and Argo ownership without a cluster."""

import subprocess
import unittest
from fnmatch import fnmatchcase
from pathlib import Path

import yaml


APP = Path(__file__).resolve().parents[1]
ROOT = APP.parents[3]
LAB = "10.2.0.0/24"
VIP = "10.253.0.50"
PORTS = {(69, "UDP"), (7080, "TCP"), (7443, "TCP"), (42113, "TCP")}
PROVISIONING = "tinkerbell-provisioning"
INVENTORY = "k8s/fleet/inventory/tinkerbell-provisioning"


def render(path, *options):
    output = subprocess.check_output(["kubectl", "kustomize", *options, path], text=True)
    return [obj for obj in yaml.safe_load_all(output) if obj]


class Manifests(unittest.TestCase):
    @classmethod
    def find(cls, kind, name):
        obj, = [r for r in cls.resources if r["kind"] == kind and r["metadata"]["name"] == name]
        return obj


class ManagementOverlay(Manifests):
    @classmethod
    def setUpClass(cls):
        cls.resources = render(APP / "overlays/management", "--enable-helm")
        cls.config = cls.find("ConfigMap", "tinkerbell")["data"]
        cls.deployment = cls.find("Deployment", "tinkerbell")["spec"]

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
        role = self.find("Role", "tinkerbell-credentials")
        self.assertEqual(role["metadata"]["namespace"], PROVISIONING)
        self.assertEqual(role["rules"], [
            {"apiGroups": [""], "resources": ["secrets"], "verbs": ["get", "list", "watch"]},
            {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get"]},
        ])
        binding = self.find("RoleBinding", "tinkerbell-credentials")
        self.assertEqual(binding["metadata"]["namespace"], PROVISIONING)
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        self.assertEqual(binding["subjects"], [
            {"kind": "ServiceAccount", "name": pod["serviceAccountName"], "namespace": "tinkerbell"}
        ])
        for obj in self.resources:
            if obj["kind"] == "ClusterRole":
                for rule in obj["rules"]:
                    self.assertFalse({"*", "secrets"} & set(rule["resources"]))
                    if "customresourcedefinitions" in rule["resources"]:
                        self.assertFalse({"*", "delete", "deletecollection"} & set(rule["verbs"]))
                        if {"patch", "update"} & set(rule["verbs"]):
                            self.assertTrue(all(name.endswith(".tinkerbell.org") for name in rule["resourceNames"]))

    def test_backend_cutover_preserves_namespaces(self):
        self.assertEqual(self.config["TINKERBELL_BACKEND_KUBE_NAMESPACE"], PROVISIONING)
        self.assertFalse(any(r["metadata"].get("namespace") == "metal-01" for r in self.resources))
        for name in (PROVISIONING, "metal-01"):
            metadata = self.find("Namespace", name)["metadata"]
            self.assertEqual(metadata["labels"]["pod-security.kubernetes.io/enforce"], "restricted")
            options = metadata["annotations"]["argocd.argoproj.io/sync-options"].split(",")
            self.assertTrue({"Prune=false", "Delete=false"} <= set(options))

    def test_no_automatic_provisioning(self):
        for action in ("ALLOW", "DENY"):
            self.assertEqual(self.config[f"TINKERBELL_BACKEND_KUBE_HARDWARE_REFERENCE_{action}_LIST_RULES"], "")
        for option in ("AUTO_DISCOVERY", "AUTO_ENROLLMENT", "AUTO_DISCOVERY_AUTO_ENROLLMENT"):
            self.assertEqual(self.config[f"TINKERBELL_TINK_SERVER_{option}_ENABLED"], "false")
        self.assertFalse(any(r["apiVersion"].split("/")[0].endswith("tinkerbell.org") for r in self.resources))


class Provisioning(Manifests):
    @classmethod
    def setUpClass(cls):
        cls.resources = render(ROOT / "k8s/argocd")
        cls.fleet = render(ROOT / INVENTORY)

    def test_standalone_application(self):
        app = self.find("Application", PROVISIONING)
        self.assertEqual(app["metadata"]["namespace"], "argocd")
        spec = app["spec"]
        self.assertEqual(spec["project"], PROVISIONING)
        self.assertEqual(spec["source"]["path"], INVENTORY)
        self.assertEqual(spec["source"]["targetRevision"], "main")
        self.assertEqual(spec["destination"], {
            "server": "https://kubernetes.default.svc", "namespace": PROVISIONING,
        })
        self.assertNotIn("automated", spec["syncPolicy"])
        self.assertIn("FailOnSharedResource=true", spec["syncPolicy"]["syncOptions"])
        management = self.find("ApplicationSet", "apps-control-plane")
        generators = management["spec"]["generators"][0]["matrix"]["generators"]
        paths = [d["path"] for g in generators if "git" in g for d in g["git"]["directories"]]
        self.assertIn("k8s/apps/platform/tinkerbell/overlays/management", paths)
        self.assertFalse(any(fnmatchcase(INVENTORY, path) for path in paths))

    def test_project_permits_only_definitions(self):
        project = self.find("AppProject", PROVISIONING)["spec"]
        app = self.find("Application", PROVISIONING)["spec"]
        self.assertEqual(project["sourceRepos"], [app["source"]["repoURL"]])
        self.assertEqual(project["destinations"], [app["destination"]])
        self.assertFalse(project.get("clusterResourceWhitelist"))
        allowed = {(r["group"], r["kind"]) for r in project["namespaceResourceWhitelist"]}
        self.assertEqual(allowed, {("tinkerbell.org", "Task"), ("tinkerbell.org", "Hardware")})
        for obj in self.fleet:
            self.assertEqual(obj["metadata"]["namespace"], PROVISIONING)
            self.assertEqual(obj["apiVersion"], "tinkerbell.org/v1alpha2")
            self.assertIn(("tinkerbell.org", obj["kind"]), allowed)
            if obj["kind"] == "Hardware":
                self.assertNotEqual(obj["metadata"]["name"], "example-kube-lab")
                self.assert_staged(obj)

    def test_inspection_has_no_host_mounts_or_privileges(self):
        task, = [obj for obj in self.fleet if obj["metadata"]["name"] == "inspect-v1"]
        self.assertEqual(task["kind"], "Task")
        self.assertFalse(task["spec"].get("volumes"))
        action, = task["spec"]["actions"]
        self.assertTrue(action["privilegedModeDisabled"])
        self.assertFalse(action.get("volumes"))
        self.assertFalse(action.get("namespaces"))
        self.assertRegex(action["image"], r"@sha256:[0-9a-f]{64}$")

    def test_example_stays_disabled(self):
        example = ROOT / "k8s/fleet/examples/tinkerbell/kube-lab-hardware.yaml"
        self.assert_staged(yaml.safe_load(example.read_text()))

    def assert_staged(self, hardware):
        self.assertEqual(hardware["metadata"]["namespace"], PROVISIONING)
        self.assertIn("tinkerbell.org/disabled", hardware["metadata"]["annotations"])
        spec = hardware["spec"]
        self.assertIs(spec["workflows"]["disabled"], True)
        self.assertFalse(spec["workflows"].get("enrollmentEnabled"))
        self.assertNotIn("userData", spec.get("instance", {}))
        self.assertIn(spec["agent"]["id"], spec["networkInterfaces"])
        for nic in spec["networkInterfaces"].values():
            self.assertIs(nic["netboot"]["disabled"], True)
        if "bmc" in spec:
            self.assertIs(spec["bmc"]["jobs"]["disabled"], True)


if __name__ == "__main__":
    unittest.main()
