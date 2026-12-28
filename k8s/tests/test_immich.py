"""Check the Immich storage contract at the rendered Kubernetes boundary."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
OVERLAY = "k8s/apps/workloads/immich/overlays/management"


def render(path):
    command = ["kustomize", "build"] if shutil.which("kustomize") else ["kubectl", "kustomize"]
    output = subprocess.check_output([*command, path], cwd=ROOT, text=True)
    return [doc for doc in yaml.safe_load_all(output) if doc]


def management_appset():
    return next(doc for doc in render("k8s/argocd")
                if doc["metadata"]["name"] == "apps-control-plane")


class ImmichStorage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = {(doc["kind"], doc["metadata"]["name"]): doc for doc in render(OVERLAY)}

    def test_prebound_whole_media_export(self):
        pv = self.resources["PersistentVolume", "immich-media"]["spec"]
        pvc = self.resources["PersistentVolumeClaim", "immich-media"]["spec"]
        self.assertEqual(pv["claimRef"], {"name": "immich-media", "namespace": "immich"})
        self.assertEqual(pvc["volumeName"], "immich-media")
        self.assertEqual(pv["nfs"], {
            "server": "10.1.0.3", "path": "/mnt/main_pool/immich", "readOnly": False,
        })
        source = "{server}:{path}".format(**pv["nfs"])
        self.assertIn(source, (ROOT / OVERLAY / "check-media.sh").read_text())
        self.assertIn("nfsvers=4.1", pv["mountOptions"])
        self.assertIn("hard", pv["mountOptions"])
        self.assertNotIn("ro", pv["mountOptions"])
        self.assertEqual(pv["persistentVolumeReclaimPolicy"], "Retain")
        self.assertEqual(pv["capacity"]["storage"], "2Ti")
        self.assertEqual(pvc["resources"]["requests"]["storage"], "2Ti")
        for spec in (pv, pvc):
            self.assertEqual(spec["storageClassName"], "")
            self.assertEqual(spec["accessModes"], ["ReadWriteMany"])
            self.assertEqual(spec["volumeMode"], "Filesystem")

    def test_database_bootstraps_with_postgres_18_extensions_on_iscsi(self):
        db = self.resources["Cluster", "immich-db"]["spec"]
        self.assertEqual(db["instances"], 1)
        self.assertFalse(db["enableSuperuserAccess"])
        self.assertRegex(db["imageName"],
                         r"^ghcr\.io/cloudnative-pg/postgresql:18\.7-standard-trixie@sha256:[0-9a-f]{64}$")
        self.assertEqual(db["storage"]["storageClass"], "truenas-iscsi")
        self.assertEqual(db["storage"]["size"], "20Gi")
        self.assertTrue(db["storage"]["resizeInUseVolumes"])
        self.assertFalse(db.get("affinity", {}).get("nodeSelector"))
        pg = db["postgresql"]
        self.assertIn("vchord.so", pg["shared_preload_libraries"])
        extension = next(item for item in pg["extensions"] if item["name"] == "vchord")
        self.assertRegex(extension["image"]["reference"],
                         r"^ghcr\.io/pgsty/cnpg/vchord:1\.5\.0-18@sha256:[0-9a-f]{64}$")
        init = db["bootstrap"]["initdb"]
        self.assertEqual((init["database"], init["owner"]), ("immich", "immich"))
        self.assertNotIn("secret", init)
        self.assertTrue(init["dataChecksums"])
        statements = [" ".join(query.lower().split()) for query in init["postInitApplicationSQL"]]
        for dependency, extension in (("vector", "vchord"), ("cube", "earthdistance")):
            self.assertLess(statements.index(f"create extension if not exists {dependency};"),
                            statements.index(f"create extension if not exists {extension};"))

    def test_only_storage_and_internal_database_are_commissioned(self):
        self.assertEqual(set(self.resources), {
            ("Namespace", "immich"), ("PersistentVolume", "immich-media"),
            ("PersistentVolumeClaim", "immich-media"), ("Cluster", "immich-db"),
            ("NetworkPolicy", "immich-db"),
        })
        for (kind, _), doc in self.resources.items():
            meta = doc["metadata"]
            if kind not in ("Namespace", "PersistentVolume"):
                self.assertEqual(meta["namespace"], "immich")
            if kind != "NetworkPolicy":
                options = meta["annotations"]["argocd.argoproj.io/sync-options"].split(",")
                self.assertTrue({"Prune=false", "Delete=false"} <= set(options))
        policy = self.resources["NetworkPolicy", "immich-db"]["spec"]
        self.assertEqual(policy["podSelector"]["matchLabels"], {"cnpg.io/cluster": "immich-db"})
        self.assertEqual(policy["policyTypes"], ["Ingress"])
        self.assertIn({"from": [{"podSelector": {}}], "ports": [{"port": 5432, "protocol": "TCP"}]},
                      policy["ingress"])

    def test_management_discovers_only_one_immich_overlay(self):
        matrices = management_appset()["spec"]["generators"]
        generators = [child for item in matrices for child in item.get("matrix", {}).get("generators", [])]
        paths = [entry["path"] for generator in generators if "git" in generator
                 for entry in generator["git"]["directories"] if "/immich/" in entry["path"]]
        self.assertEqual(paths, [OVERLAY])

    def test_adoption_disables_automatic_pruning_for_immich(self):
        apps = management_appset()
        # Evaluate the actual Go template locally with the Git generator's path.
        output = subprocess.check_output([
            "kubectl", "patch", "--local", "--type=merge", "-f", "-",
            "-p", json.dumps({"path": {"path": OVERLAY}}),
            "-o", "go-template=" + apps["spec"]["templatePatch"],
        ], input=json.dumps(apps), text=True)
        patch = yaml.safe_load(output) or {}
        self.assertEqual(patch, {"spec": {"syncPolicy": {"automated": {"prune": False}}}})
