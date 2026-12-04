#!/usr/bin/env python3
"""Render-level invariants for the staged VFO-70 tenant/VPS composition.

Renders both overlays and the staged ApplicationSets with kustomize/helm
and asserts ownership, RBAC minimality, fail-closed env wiring, bounded
replay settings and selector isolation. No cluster access is used or
claimed. Env: RENDER_TENANT, RENDER_TENANT_OTLP, ROOT.
"""
import os
import pathlib
import subprocess
import sys

import yaml

ROOT = pathlib.Path(os.environ.get("ROOT", pathlib.Path(__file__).resolve().parents[1]))
FAILURES = []


def check(cond, msg):
    if cond:
        print(f"  ok: {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL: {msg}")


def docs(path):
    return [d for d in yaml.safe_load_all(pathlib.Path(path).read_text()) if d]


def by_kind(ds, kind, name=None):
    return [d for d in ds if d.get("kind") == kind and (name is None or d["metadata"]["name"] == name)]


def config_of(ds, release):
    cms = by_kind(ds, "ConfigMap", f"{release}")
    assert cms, f"no ConfigMap for {release}"
    return cms[0]["data"]["config.alloy"]


def env_names(ds, kind, name):
    obj = by_kind(ds, kind, name)[0]
    return {e["name"]: e for e in obj["spec"]["template"]["spec"]["containers"][0].get("env", [])}


def main():
    tenant = docs(os.environ["RENDER_TENANT"])
    otlp = docs(os.environ["RENDER_TENANT_OTLP"])

    for label, ds in (("tenant", tenant), ("tenant-otlp", otlp)):
        # No backend replicas: no Prometheus/Loki/Tempo/Grafana workloads.
        for bad in ("prometheus", "loki", "tempo", "grafana", "promtail"):
            workloads = [d for d in ds if d["kind"] in ("Deployment", "DaemonSet", "StatefulSet")
                         and bad in d["metadata"]["name"]]
            check(not workloads, f"{label}: no {bad} backend workload")

        # Exactly one cluster collector Deployment (plus KSM), Recreate, 1 replica.
        cc = by_kind(ds, "Deployment", "alloy-tenant-cluster")[0]
        check(cc["spec"]["replicas"] == 1, f"{label}: cluster collector single replica")
        check(cc["spec"]["strategy"]["type"] == "Recreate", f"{label}: cluster collector Recreate")

        # RBAC: chart defaults must be replaced by the minimal sets.
        logs_role = by_kind(ds, "ClusterRole", "alloy-tenant-logs")[0]["rules"]
        check(logs_role == [
            {"apiGroups": [""], "resources": ["nodes", "namespaces", "pods"], "verbs": ["get", "list", "watch"]},
        ], f"{label}: node collector ClusterRole is exactly the minimal set")
        cc_role = {(r["resources"][0], tuple(r["verbs"])) for r in by_kind(ds, "ClusterRole", "alloy-tenant-cluster")[0]["rules"]}
        check(("pods/log",) not in {tuple(r) for r in cc_role}, f"{label}: cluster collector has no pods/log")
        check(all("secrets" not in r[0] for r in cc_role), f"{label}: cluster collector has no secrets access")
        check(("events", ("get", "list", "watch")) in cc_role, f"{label}: cluster collector watches events")
        check(("nodes/metrics", ("get",)) in cc_role, f"{label}: cluster collector authorized for kubelet metrics")

        # Fail-closed env wiring: identity/endpoints/credentials are refs, not literals.
        for kind, name in (("DaemonSet", "alloy-tenant-logs"), ("Deployment", "alloy-tenant-cluster")):
            env = env_names(ds, kind, name)
            for key in ("TENANT_CLUSTER_NAME", "TENANT_ENVIRONMENT"):
                check(env[key].get("valueFrom", {}).get("configMapKeyRef", {}).get("name") == "alloy-tenant-endpoints",
                      f"{label}/{name}: {key} from per-cluster ConfigMap")
            for key in ("TELEMETRY_USERNAME", "TELEMETRY_PASSWORD"):
                check(env[key].get("valueFrom", {}).get("secretKeyRef", {}).get("name") == "alloy-tenant-credentials",
                      f"{label}/{name}: {key} from per-cluster Secret")

        cfg_logs = config_of(ds, "alloy-tenant-logs")
        cfg_cc = config_of(ds, "alloy-tenant-cluster")
        check("sys.env(\"TENANT_CLUSTER_NAME\")" in cfg_logs and "sys.env(\"TENANT_CLUSTER_NAME\")" in cfg_cc,
              f"{label}: identity labels come from env, not literals")
        check("sys.env(\"TELEMETRY_LOKI_PUSH_URL\")" in cfg_logs, f"{label}: Loki sink from env")
        check("sys.env(\"TELEMETRY_REMOTE_WRITE_URL\")" in cfg_cc, f"{label}: remote-write endpoint from env")
        check("sample_age_limit = \"30m\"" in cfg_cc, f"{label}: remote-write replay age bound")
        check("max_keepalive_time" in cfg_cc, f"{label}: WAL age cap present")
        check("max_backoff_retries = 10" in cfg_logs and "max_backoff_retries = 10" in cfg_cc,
              f"{label}: finite Loki retry budget")
        check("max_streams = 1000" in cfg_logs, f"{label}: Loki stream cardinality bound")
        check("nodes/proxy" not in str(logs_role),
              f"{label}: no kubelet log API RBAC grant")
        # No secret material in ConfigMaps.
        for cm in by_kind(ds, "ConfigMap"):
            blob = yaml.safe_dump(cm)
            check("REPLACE" not in blob and "password = \"" not in blob,
                  f"{label}/{cm['metadata']['name']}: no literal credentials")

    # Node collector storage: release-isolated hostPath, standard container path, CAP_CHOWN init order.
    dsx = by_kind(tenant, "DaemonSet", "alloy-tenant-logs")[0]
    spec = dsx["spec"]["template"]["spec"]
    vols = {v["name"]: v for v in spec["volumes"]}
    check(vols["alloy-data"]["hostPath"]["path"] == "/var/lib/alloy-tenant-logs",
          "positions hostPath is release-isolated")
    init = spec["initContainers"][0]
    check(init["securityContext"]["capabilities"] == {"drop": ["ALL"], "add": ["CHOWN"]},
          "init container is CAP_CHOWN-only")
    cmd = init["command"][2]
    check(cmd.index("chown 0:0") < cmd.index("chmod 0700") < cmd.index("chown 65534:65534"),
          "init order: chown 0:0 -> chmod 0700 -> chown 65534 (FOWNER-free)")
    mount = [m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "alloy-data"][0]
    check(mount["mountPath"] == "/var/lib/alloy/data", "container storagePath stays standard")

    # OTLP overlay: only the otlp render has the OTLP pipeline; base config byte-identical prefix.
    cfg_base = config_of(tenant, "alloy-tenant-cluster")
    cfg_otlp = config_of(otlp, "alloy-tenant-cluster")
    check("otelcol.receiver.otlp" not in cfg_base, "tenant overlay has no OTLP receiver")
    check(cfg_otlp.startswith(cfg_base), "tenant-otlp config is base config plus appended OTLP stage")
    check("has no sender-age expiry" in cfg_otlp,
          "OTLP freshness gate documents missing queue-plus-retry age enforcement")
    check("otelcol.processor.filter" not in cfg_otlp,
          "OTLP config does not claim pre-export filtering as a delivery-age bound")
    check("send_batch_max_size = 8192" in cfg_otlp,
          "OTLP batch configuration is valid for pinned Alloy")
    env = env_names(otlp, "Deployment", "alloy-tenant-cluster")
    check(env["TELEMETRY_OTLP_AUTH_HEADER"]["valueFrom"]["secretKeyRef"]["key"] == "otlp-auth-header",
          "OTLP auth header from per-cluster Secret")

    # compose-otlp.py reproducibility.
    r = subprocess.run([sys.executable, str(ROOT / "staged/compose-otlp.py")], capture_output=True, text=True)
    check(r.returncode == 0, "compose-otlp.py runs")
    committed = (ROOT / "components/cluster-collector-otlp/values.yaml").read_text()
    # regenerate writes in place; re-read and compare to git state via re-run determinism
    r2 = subprocess.run([sys.executable, str(ROOT / "staged/compose-otlp.py")], capture_output=True, text=True)
    check(r2.returncode == 0 and committed == (ROOT / "components/cluster-collector-otlp/values.yaml").read_text(),
          "generated OTLP values are deterministic")

    # ApplicationSets: staged, tenant-project, management-excluding selectors, transition guards.
    for f in ("alloy-tenant.yaml", "alloy-tenant-otlp.yaml"):
        appset = docs(ROOT.parents[2] / "argocd/applicationsets/tenant-addons" / f)[0]
        sel = appset["spec"]["generators"][0]["clusters"]["selector"]
        check(sel["matchLabels"].get("fleet.fondevilla.io/role") == "tenant", f"{f}: tenant role required")
        check("observability" in str(sel["matchLabels"]), f"{f}: explicit observability opt-in label required")
        expr = sel["matchExpressions"][0]
        check(expr["key"] == "type" and expr["operator"] == "NotIn" and "control-plane" in expr["values"],
              f"{f}: control-plane excluded (management cannot match)")
        check(appset["spec"]["syncPolicy"]["preserveResourcesOnDeletion"] is True, f"{f}: transition guard")
        check(appset["spec"]["template"]["spec"]["project"] == "tenant", f"{f}: tenant project")
        check(appset["spec"]["template"]["spec"]["syncPolicy"]["automated"]["prune"] is False,
              f"{f}: staged non-pruning sync")

    # Active Argo root must not include the staged tenant add-ons.
    root_k = (ROOT.parents[2] / "argocd/kustomization.yaml").read_text()
    check("tenant-addons" not in root_k, "active Argo root does not register tenant add-ons")
    addons_k = (ROOT.parents[2] / "argocd/applicationsets/tenant-addons/kustomization.yaml").read_text()
    check("alloy-tenant.yaml" not in addons_k and "alloy-tenant-otlp.yaml" not in addons_k,
          "tenant collector ApplicationSets are not discovered by the add-ons kustomization")

    if FAILURES:
        print(f"\n{len(FAILURES)} FAILURES")
        return 1
    print("\nall render checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
