#!/usr/bin/env python3
"""Validate pinned rendered VFO-70 compositions and activation ownership."""
import os
import pathlib
import subprocess
import sys

import yaml

ROOT = pathlib.Path(os.environ.get("ROOT", pathlib.Path(__file__).resolve().parents[1]))
FAILURES = []


class UniqueLoader(yaml.SafeLoader):
    pass


def construct_mapping(loader, node, deep=False):
    out = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in out:
            raise yaml.constructor.ConstructorError("while constructing mapping", node.start_mark,
                f"duplicate key {key!r}", key_node.start_mark)
        out[key] = loader.construct_object(value_node, deep=deep)
    return out


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping)


def check(cond, msg):
    if cond:
        print(f"  ok: {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL: {msg}")


def docs(path):
    return [d for d in yaml.load_all(pathlib.Path(path).read_text(), Loader=UniqueLoader) if d]


def by_kind(ds, kind, name=None):
    return [d for d in ds if d.get("kind") == kind and
            (name is None or d.get("metadata", {}).get("name") == name)]


def config_of(ds, release):
    cms = by_kind(ds, "ConfigMap", release)
    assert cms, f"no ConfigMap for {release}"
    return cms[0]["data"]["config.alloy"]


def strict_rendered_admission(ds, label):
    namespaces = {d["metadata"]["name"]: d for d in by_kind(ds, "Namespace")}
    for w in [d for d in ds if d.get("kind") in ("Deployment", "DaemonSet", "StatefulSet")]:
        ns = w["metadata"].get("namespace", "default")
        psa = namespaces.get(ns, {}).get("metadata", {}).get("labels", {}).get(
            "pod-security.kubernetes.io/enforce")
        pod = w["spec"].get("template", {}).get("spec", {})
        regular = pod.get("containers", [])
        init = pod.get("initContainers", [])
        for c in regular + init:
            sc = c.get("securityContext", {})
            pod_sc = pod.get("securityContext", {})
            if psa == "restricted":
                check(sc.get("allowPrivilegeEscalation") is False and
                      (sc.get("runAsNonRoot", pod_sc.get("runAsNonRoot")) is True) and
                      sc.get("readOnlyRootFilesystem") is True and
                      sc.get("seccompProfile", pod_sc.get("seccompProfile", {})).get("type") == "RuntimeDefault" and
                      "ALL" in sc.get("capabilities", {}).get("drop", []),
                      f"{label}/{w['metadata']['name']}/{c['name']}: restricted PSA shape")
            elif ns == "alloy-tenant-node":
                if c.get("name") == "prepare-alloy-data":
                    check(sc.get("runAsUser") == 0 and sc.get("allowPrivilegeEscalation") is False and
                          sc.get("readOnlyRootFilesystem") is True and
                          sc.get("capabilities") == {"drop": ["ALL"], "add": ["CHOWN"]},
                          f"{label}/{w['metadata']['name']}/{c['name']}: narrowly scoped init exception")
                else:
                    check(sc.get("allowPrivilegeEscalation") is False and
                          sc.get("runAsNonRoot") is True and sc.get("readOnlyRootFilesystem") is True and
                          sc.get("seccompProfile", pod_sc.get("seccompProfile", {})).get("type") == "RuntimeDefault" and
                          "ALL" in sc.get("capabilities", {}).get("drop", []),
                          f"{label}/{w['metadata']['name']}/{c['name']}: constrained node namespace shape")
        if ns == "alloy-tenant-node":
            check(psa == "privileged", f"{label}: node hostPath namespace has explicit PSS exception")
            dsx = w if w["kind"] == "DaemonSet" else None
            if dsx:
                vols = {v["name"]: v for v in pod.get("volumes", [])}
                check(vols.get("host-pods-log", {}).get("hostPath", {}).get("path") == "/var/log/pods",
                      f"{label}: node collector mounts only pod log hostPath")
                check(all(m.get("readOnly") for c in regular for m in c.get("volumeMounts", [])
                          if m.get("name") == "host-pods-log"),
                      f"{label}: pod log hostPath read-only")
                init = pod.get("initContainers", [])
                check(len(init) == 1 and init[0]["securityContext"].get("runAsUser") == 0 and
                      init[0]["securityContext"].get("capabilities") == {"drop": ["ALL"], "add": ["CHOWN"]},
                      f"{label}: only root init has CAP_CHOWN")


def main():
    tenant = docs(os.environ["RENDER_TENANT"])
    otlp = docs(os.environ["RENDER_TENANT_OTLP"])
    for values in ROOT.glob("components/*/values.yaml"):
        try:
            yaml.load(values.read_text(), Loader=UniqueLoader)
        except yaml.YAMLError as e:
            check(False, f"{values.relative_to(ROOT)} has strict valid YAML: {e}")
    strict_rendered_admission(tenant, "tenant")
    strict_rendered_admission(otlp, "tenant-otlp")

    for label, ds in (("tenant", tenant), ("tenant-otlp", otlp)):
        for bad in ("prometheus", "loki", "tempo", "grafana", "promtail"):
            workloads = [d for d in ds if d.get("kind") in ("Deployment", "DaemonSet", "StatefulSet")
                         and bad in d.get("metadata", {}).get("name", "")]
            check(not workloads, f"{label}: no {bad} backend workload")
        cc = by_kind(ds, "Deployment", "alloy-tenant-cluster")[0]
        check(cc["spec"]["replicas"] == 1 and cc["spec"]["strategy"]["type"] == "Recreate",
              f"{label}: singleton cluster collector uses Recreate")
        cluster_role = by_kind(ds, "ClusterRole", "alloy-tenant-cluster")[0]["rules"]
        check({r["resources"][0] for r in cluster_role} == {"events", "nodes", "nodes/metrics", "services"},
              f"{label}: cluster RBAC limited to events, node scrape/discovery and services")
        check(all(r.get("apiGroups") == [""] for r in cluster_role),
              f"{label}: no mistaken discovery API groups")
        check(all("endpointslices" not in r.get("resources", []) for r in cluster_role),
              f"{label}: service discovery does not grant unused EndpointSlice access")
        ksm = by_kind(ds, "Deployment", "kube-state-metrics")[0]
        ksm_container = ksm["spec"]["template"]["spec"]["containers"][0]
        ports = {p["name"]: p["containerPort"] for p in ksm_container["ports"]}
        check(ksm_container["image"].endswith(":v2.15.0") and
              ports.get("http") == 8080 and ports.get("metrics") == 8081,
              f"{label}: pinned KSM image renders distinct HTTP and telemetry ports")

        cfg_cc = config_of(ds, "alloy-tenant-cluster")
        cfg_node = config_of(ds, "alloy-tenant-logs")
        check('targets = discovery.kubernetes.nodes.targets' in cfg_cc,
              f"{label}: actual role=node discovery feeds both kubelet jobs")
        check('${1}:10250' not in cfg_cc and 'replacement   = "${1}:10250"' not in cfg_cc,
              f"{label}: discovered kubelet port is not appended a second time")
        check('ca_file = "/etc/kubelet-serving-ca/ca.crt"' in cfg_cc and
              "insecure_skip_verify" not in cfg_cc,
              f"{label}: kubelet TLS requires mounted serving CA and verification")
        check('"__meta_kubernetes_service_port_name"' in cfg_cc and
              'alloy;kube-state-metrics;kube-state-metrics;http' in cfg_cc,
              f"{label}: KSM discovery pins namespace, service, release and port")
        check("prometheus.exporter.self \"alloy\"" in cfg_cc and
              "prometheus.exporter.self \"alloy\"" in cfg_node,
              f"{label}: both collector types export their own health metrics")
        check('"collector_role" = "cluster"' in cfg_cc and
              '"collector_role" = "node"' in cfg_node,
              f"{label}: self metrics carry bounded collector identity")
        check('prometheus.scrape "alloy_self"' in cfg_cc and
              'prometheus.scrape "alloy_self"' in cfg_node,
              f"{label}: self metrics reach native remote-write")

        # All collectors use per-cluster ConfigMap/Secret refs; endpoints and
        # credentials are never baked into ConfigMaps or Alloy source.
        for kind, name in (("DaemonSet", "alloy-tenant-logs"),
                           ("Deployment", "alloy-tenant-cluster")):
            obj = by_kind(ds, kind, name)[0]
            envs = {v["name"]: v for v in obj["spec"]["template"]["spec"]["containers"][0].get("env", [])}
            for key in ("TENANT_CLUSTER_NAME", "TENANT_ENVIRONMENT", "TELEMETRY_REMOTE_WRITE_URL"):
                check(envs[key].get("valueFrom", {}).get("configMapKeyRef", {}).get("name") == "alloy-tenant-endpoints",
                      f"{label}/{name}: {key} comes from per-cluster ConfigMap")
            for key in ("TELEMETRY_USERNAME", "TELEMETRY_PASSWORD"):
                check(envs[key].get("valueFrom", {}).get("secretKeyRef", {}).get("name") == "alloy-tenant-credentials",
                      f"{label}/{name}: {key} comes from per-cluster Secret")

        node_ds = by_kind(ds, "DaemonSet", "alloy-tenant-logs")[0]
        node_pod = node_ds["spec"]["template"]["spec"]
        node_vols = {v["name"]: v for v in node_pod["volumes"]}
        check(node_vols["alloy-data"]["hostPath"]["path"] == "/var/lib/alloy-tenant-logs",
              f"{label}: node positions use release-isolated per-node hostPath")
        cc_pod = cc["spec"]["template"]["spec"]
        check(cc_pod.get("securityContext", {}).get("fsGroup") == 65534 and
              cc_pod.get("securityContext", {}).get("fsGroupChangePolicy") == "OnRootMismatch",
              f"{label}: non-root cluster writer requests CSI filesystem group ownership")
        cc_vols = {v["name"]: v for v in cc_pod["volumes"]}
        check(cc_vols["alloy-data"].get("persistentVolumeClaim", {}).get("claimName") == "alloy-tenant-wal",
              f"{label}: cluster WAL requires inventory-provisioned existing PVC")
        check(cc_vols["kubelet-serving-ca"].get("configMap", {}).get("name") == "kubelet-serving-ca",
              f"{label}: CA ConfigMap is a fail-closed prerequisite")
        for cm in by_kind(ds, "ConfigMap"):
            check("REPLACE" not in yaml.safe_dump(cm), f"{label}/{cm['metadata']['name']}: no placeholder secrets")

    base = config_of(tenant, "alloy-tenant-cluster")
    candidate = config_of(otlp, "alloy-tenant-cluster")
    check("otelcol.receiver.otlp" not in base, "base overlay has no OTLP receiver")
    check(candidate.startswith(base), "candidate OTLP values preserve base config")
    check('sending_queue { enabled = false }' in candidate and
          'retry_on_failure { enabled = false }' in candidate and
          'timeout = "5s"' in candidate,
          "candidate forwarding disables queues/retries and has short client timeout")
    check("otelcol.processor.filter" not in candidate and
          "identity stamping" not in candidate,
          "candidate makes no pre-queue age or sender identity-stamping claim")
    generated = ROOT / "components/cluster-collector-otlp/values.yaml"
    before = (generated.stat().st_mtime_ns, generated.read_bytes())
    result = subprocess.run([sys.executable, str(ROOT / "staged/compose-otlp.py"), "--check"],
                            capture_output=True, text=True)
    after = (generated.stat().st_mtime_ns, generated.read_bytes())
    check(result.returncode == 0 and before == after,
          "OTLP generated output is current and stale check does not rewrite files")
    appset_path = ROOT.parents[2] / "argocd/applicationsets/tenant-addons"
    appsets = [p for p in appset_path.glob("alloy-tenant*.yaml")]
    check([p.name for p in appsets] == ["alloy-tenant.yaml"],
          "one staged ApplicationSet owns the generated tenant Application name")
    app = docs(appset_path / "alloy-tenant.yaml")[0]
    selector = app["spec"]["generators"][0]["clusters"]["selector"]
    labels = selector["matchLabels"]
    check(labels.get("type") == "tenant" and labels.get("fleet.fondevilla.io/role") == "tenant" and
          labels.get("fleet.fondevilla.io/cni") == "cilium" and
          labels.get("fleet.fondevilla.io/observability") == "enabled" and
          {x["key"] for x in selector["matchExpressions"]} >= {"type", "fleet.fondevilla.io/profile"},
          "single owner preserves type/role/profile/CNI and management-exclusion selector contract")
    check(app["spec"]["syncPolicy"]["applicationsSync"] == "create-update" and
          app["spec"]["syncPolicy"]["preserveResourcesOnDeletion"] is True and
          app["spec"]["template"]["spec"]["syncPolicy"]["automated"]["prune"] is False,
          "create/update is automatic; disable/delete requires explicit safe teardown")
    check(app["spec"]["template"]["metadata"]["name"] == "alloy-tenant-{{.name}}" and
          app["spec"]["template"]["spec"]["source"]["path"].endswith("/overlays/tenant"),
          "stable Application identity has one immutable standard source path")
    # Model the declared create-update behavior; no live Argo API is called.
    app_name = "alloy-tenant-fixture"
    source = app["spec"]["template"]["spec"]["source"].copy()
    fixture_labels = {"type": "tenant", "fleet.fondevilla.io/role": "tenant",
        "fleet.fondevilla.io/cni": "cilium", "fleet.fondevilla.io/profile": "ephemeral",
        "fleet.fondevilla.io/observability": "enabled"}
    def selected(labels):
        if any(labels.get(k) != v for k, v in selector["matchLabels"].items()):
            return False
        for expr in selector["matchExpressions"]:
            if expr["operator"] == "Exists" and expr["key"] not in labels:
                return False
            if expr["operator"] == "NotIn" and labels.get(expr["key"]) in expr["values"]:
                return False
        return True
    applications = {}
    if selected(fixture_labels):
        applications[app_name] = source
    created = app_name in applications
    desired_update = {**source, "path": source["path"] + "/reviewed-change"}
    applications[app_name] = desired_update
    updated = applications[app_name]["path"] == desired_update["path"]
    fixture_labels.pop("fleet.fondevilla.io/observability")
    if not selected(fixture_labels) and app["spec"]["syncPolicy"]["applicationsSync"] == "sync":
        applications.pop(app_name, None)
    retained_on_disable = app_name in applications
    applications.pop(app_name, None)  # explicit operator-approved teardown
    explicitly_deleted = app_name not in applications
    check(created and updated and retained_on_disable and explicitly_deleted,
          "modeled create/update/disable-retain/explicit-delete lifecycle for one stable source owner")
    root_k = (ROOT.parents[2] / "argocd/kustomization.yaml").read_text()
    addons_k = (appset_path / "kustomization.yaml").read_text()
    check("tenant-addons" not in root_k and "alloy-tenant.yaml" not in addons_k,
          "the sole candidate owner remains unregistered in live Argo roots")

    if FAILURES:
        print(f"\n{len(FAILURES)} FAILURES")
        return 1
    print("\nall rendered composition checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
