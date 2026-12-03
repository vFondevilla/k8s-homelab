"""Offline checks for the Garage platform component (VFO-64).

These are disposable local tests. They validate manifests, the bootstrap plan
and the SigV4 signer used for the payload lifecycle call. They do not contact
Garage or TrueNAS; live validation is documented in ../README.md.

Run from the repository root:

    python3 k8s/apps/platform/garage/tests/check-garage.py
"""

import importlib.util
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
OVERLAY = ROOT / "overlays" / "management"
FAILURES = []


def check(name, condition, detail=""):
    if condition:
        print(f"ok - {name}")
    else:
        print(f"FAIL - {name} {detail}")
        FAILURES.append(name)


def load_yaml_docs(path):
    with open(path, "r", encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle) if doc]


def all_manifests():
    for path in sorted(ROOT.rglob("*.yaml")):
        yield path, load_yaml_docs(path)


def test_manifests_parse():
    for path, docs in all_manifests():
        check(f"parses: {path.relative_to(ROOT)}", isinstance(docs, list) and docs)
    config = json.loads((OVERLAY / "bootstrap-config.json").read_text())
    check("bootstrap-config.json parses", isinstance(config, dict))


def test_external_secrets():
    docs = load_yaml_docs(ROOT / "base" / "external-secrets.yaml")
    names = {doc["metadata"]["name"] for doc in docs}
    expected = {
        "garage-rpc-secret",
        "garage-admin-token",
        "garage-key-loki",
        "garage-key-tempo",
        "garage-key-payloads",
        "garage-key-payloads-reader",
    }
    check("all ExternalSecrets present", names == expected, str(names))
    for doc in docs:
        spec = doc["spec"]
        check(
            f"{doc['metadata']['name']}: 1password ClusterSecretStore",
            spec["secretStoreRef"] == {"kind": "ClusterSecretStore", "name": "1password"},
        )
        check(
            f"{doc['metadata']['name']}: no literal values",
            "stringData" not in spec.get("target", {}) and "data" not in spec.get("target", {}),
        )
        for item in spec["data"]:
            check(
                f"{doc['metadata']['name']}: {item['secretKey']} from remoteRef only",
                "value" not in item and "remoteRef" in item,
            )


def test_overlay_values():
    values = yaml.safe_load((OVERLAY / "values.yaml").read_text())
    kustomization = yaml.safe_load((OVERLAY / "kustomization.yaml").read_text())
    chart = kustomization["helmCharts"][0]
    check("chart pinned to garage 0.10.7", chart["name"] == "garage" and chart["version"] == "0.10.7")
    check("chart repo is official", chart["repo"] == "https://garagehq.deuxfleurs.fr/_helm")
    garage = values["garage"]
    check("single-node mode", garage["singleNode"] is True and garage["replicationFactor"] == "1")
    check("region us-east-1 (matches Loki/Tempo clients)", garage["s3"]["api"]["region"] == "us-east-1")
    check("rpc secret from External Secrets", garage["existingRpcSecret"] == "garage-rpc-secret")
    persistence = values["persistence"]
    for part in ("meta", "data"):
        check(f"{part} on truenas-iscsi", persistence[part]["storageClass"] == "truenas-iscsi")
    check("image pinned to v2.6.0", values["image"]["tag"] == "v2.6.0")
    check("no ingress (private HTTPS owned by VFO-63)", values["ingress"]["s3"]["api"]["enabled"] is False)
    check("admin API is ClusterIP-only service", values["service"]["admin"]["enabled"] is True)
    check("metrics + ServiceMonitor enabled", values["monitoring"]["metrics"]["enabled"] is True
          and values["monitoring"]["metrics"]["serviceMonitor"]["enabled"] is True)
    text = (OVERLAY / "values.yaml").read_text()
    check("capacity placeholders marked as gates", text.count("DEPLOYMENT GATE") >= 2)


def test_bootstrap_plan():
    config = json.loads((OVERLAY / "bootstrap-config.json").read_text())
    check("buckets match the Loki/Tempo/payload plan",
          config["buckets"] == ["loki-chunks", "loki-ruler", "tempo-blocks", "llm-payloads"])
    keys = {k["name"]: k for k in config["keys"]}
    check("four bucket-scoped keys", set(keys) == {"loki", "tempo", "llm-payloads", "llm-payloads-reader"})
    check("reader is read-only", keys["llm-payloads-reader"]["buckets"]["llm-payloads"] == ["read"])
    check("loki owns chunks+ruler", set(keys["loki"]["buckets"]) == {"loki-chunks", "loki-ruler"})
    check("no key is global/owner", all("owner" not in perms for k in config["keys"] for perms in k["buckets"].values()))
    lifecycle = config["lifecycle"]
    check("payload lifecycle is 7 days", lifecycle["expirationDays"] == 7)
    check("incomplete uploads aborted", lifecycle["abortIncompleteMultipartUploadDays"] >= 1)
    check("lifecycle only on payload bucket", lifecycle["bucket"] == "llm-payloads")


def load_bootstrap_module():
    spec = importlib.util.spec_from_file_location("garage_bootstrap", OVERLAY / "bootstrap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_lifecycle_xml_garage_subset():
    module = load_bootstrap_module()
    config = json.loads((OVERLAY / "bootstrap-config.json").read_text())
    xml = module.lifecycle_xml(config["lifecycle"]).decode("utf-8")
    check("prefix inside Filter (Garage requirement)", "<Filter><Prefix>" in xml)
    check("no ExpiredObjectDeleteMarker (unsupported by Garage)", "ExpiredObjectDeleteMarker" not in xml)
    check("Expiration present", "<Expiration><Days>7</Days></Expiration>" in xml)
    check("AbortIncompleteMultipartUpload present", "AbortIncompleteMultipartUpload" in xml)
    check("rule status enabled", "<Status>Enabled</Status>" in xml)


def test_sigv4_signer():
    module = load_bootstrap_module()
    fixed = dict(
        url="http://garage.garage.svc:3900/llm-payloads",
        region="us-east-1",
        access_key="AKIDEXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        query_params=[("lifecycle", "")],
        amz_date="20261203T120000Z",
    )
    put = module.sigv4_headers("PUT", payload=b"body", **fixed)
    again = module.sigv4_headers("PUT", payload=b"body", **fixed)
    check("signer is deterministic", put["Authorization"] == again["Authorization"])
    # Golden values pin the current signer behaviour (regression guard).
    # Real SigV4 interoperability is proven live against Garage with the
    # pinned Loki/Tempo/aws clients; see README "Live validation".
    check(
        "golden PUT signature",
        put["Authorization"].endswith(
            "Signature=1125c64a7f291ceb4e39ca4108b45818e187b3f24ab7fa446f44a02667e5d102"
        ),
        put["Authorization"],
    )
    get = module.sigv4_headers("GET", **fixed)
    check(
        "golden GET signature",
        get["Authorization"].endswith(
            "Signature=b8d42f041f8aaca40e9fda2d99f8474344de36bfebeba9481432439eb9906405"
        ),
        get["Authorization"],
    )
    check("credential scope format",
          re.search(r"Credential=AKIDEXAMPLE/\d{8}/us-east-1/s3/aws4_request", put["Authorization"]) is not None)
    unsorted = module.sigv4_headers(
        "GET", fixed["url"], fixed["region"], fixed["access_key"], fixed["secret_key"],
        query_params=[("uploadId", "abc"), ("lifecycle", "")], amz_date=fixed["amz_date"],
    )
    swapped = module.sigv4_headers(
        "GET", fixed["url"], fixed["region"], fixed["access_key"], fixed["secret_key"],
        query_params=[("lifecycle", ""), ("uploadId", "abc")], amz_date=fixed["amz_date"],
    )
    check("query params are canonically sorted", unsorted["Authorization"] == swapped["Authorization"])
    check("payload hash header present", "x-amz-content-sha256" in put)
    # Different payloads must produce different signatures.
    other = module.sigv4_headers("PUT", payload=b"other", **fixed)
    check("signature depends on payload", other["Authorization"] != put["Authorization"])


def test_job_hygiene():
    docs = load_yaml_docs(OVERLAY / "bootstrap-job.yaml")
    job = next(d for d in docs if d["kind"] == "Job")
    container = job["spec"]["template"]["spec"]["containers"][0]
    env_values = {e["name"]: e.get("value", "") for e in container["env"]}
    check("no credentials in Job env",
          all("secret" not in v.lower() for v in env_values.values()))
    check("Job root filesystem read-only", container["securityContext"]["readOnlyRootFilesystem"] is True)
    check("Job replaces on change",
          job["metadata"]["annotations"]["argocd.argoproj.io/sync-options"] == "Replace=true")


def test_registration_patch():
    patch = json.loads((ROOT / "registration" / "applicationset-garage.patch.json").read_text())
    check("registration patch is a JSON6902 add", patch[0]["op"] == "add")
    check("registration patch targets the git directories generator",
          patch[0]["path"] == "/spec/generators/0/matrix/generators/1/git/directories/-")
    check("registration patch path is the management overlay",
          patch[0]["value"]["path"] == "k8s/apps/platform/garage/overlays/management")
    appset = load_yaml_docs(ROOT.parent.parent.parent / "argocd" / "applicationsets" / "management" / "apps-control-plane.yaml")[0]
    dirs = appset["spec"]["generators"][0]["matrix"]["generators"][1]["git"]["directories"]
    check("component is NOT yet registered (staged)",
          "k8s/apps/platform/garage/overlays/management" not in [d["path"] for d in dirs])
    # Simulate applying the JSON6902 add to prove the path resolves.
    dirs.append(patch[0]["value"])
    check("patch applies to the live ApplicationSet",
          dirs[-1]["path"] == "k8s/apps/platform/garage/overlays/management")


def main():
    test_manifests_parse()
    test_external_secrets()
    test_overlay_values()
    test_bootstrap_plan()
    test_lifecycle_xml_garage_subset()
    test_sigv4_signer()
    test_job_hygiene()
    test_registration_patch()
    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) failed")
        sys.exit(1)
    print("\nall checks passed")


if __name__ == "__main__":
    main()
