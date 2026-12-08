#!/usr/bin/env python3
"""Render checks for the staged VFO-69 collectors.

Usage: check-render.py NODE_RENDERED EVENTS_RENDERED ALLOY_BINARY [WORK_DIR]

Validates the embedded Alloy configs with the pinned executable and asserts
the ownership/RBAC/security invariants that text review alone cannot prove
cheaply:

  * the node config filters by NODE_NAME and tails files (no kubelet API
    log access, no cluster-wide `loki.source.kubernetes` tailing),
  * the node ClusterRole is exactly the minimal discovery set,
  * the events collector is a single replica with a Recreate strategy and an
    events-only ClusterRole,
  * host mounts are limited to the two required paths,
  * the composed canary and cutover overlays carry a byte-identical Alloy
    config to the staged node collector (drift guard).
"""
import subprocess
import os
import json
import sys
import tempfile
from pathlib import Path

import yaml

FAILURES = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(msg)


def load(path: str):
    return [d for d in yaml.safe_load_all(Path(path).read_text()) if d]


def config_of(docs, name):
    for d in docs:
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == name:
            return d["data"]["config.alloy"]
    raise SystemExit(f"ConfigMap {name} not found")


def validate(alloy: str, content: str, label: str) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".alloy", delete=False) as fh:
        fh.write(content)
        path = fh.name
    proc = subprocess.run([alloy, "validate", path], capture_output=True, text=True)
    Path(path).unlink(missing_ok=True)
    if proc.returncode != 0:
        FAILURES.append(f"{label}: alloy validate failed:\n{proc.stdout}{proc.stderr}")


def main() -> int:
    node_path, events_path, alloy = sys.argv[1:4]
    work = Path(sys.argv[4]) if len(sys.argv) > 4 else None

    node = load(node_path)
    events = load(events_path)
    node_cfg = config_of(node, "alloy-logs")
    events_cfg = config_of(events, "alloy-events")

    validate(alloy, node_cfg, "node-collector config")
    validate(alloy, events_cfg, "cluster-collector config")

    # Node collector: file tailing with node filter, no kubelet log API.
    check('sys.env("NODE_NAME")' in node_cfg, "node filter env missing")
    check('action        = "keep"' in node_cfg, "keep action missing")
    check("loki.source.file" in node_cfg, "file tailing missing")
    check("loki.source.kubernetes " not in node_cfg,
          "kubelet-API tailing must not be configured")
    check("stage.cri" in node_cfg, "CRI parser missing")
    check("stage.multiline" in node_cfg, "multiline stage missing")
    check("max_backoff_retries" in node_cfg, "finite retry budget missing")
    check("loki.source.kubernetes_events" not in node_cfg,
          "node collector must not own events")
    check("ALLOY_LOGS_NAMESPACE_KEEP" in node_cfg, "ownership allowlist missing")

    # Static (mirror) pod CRI path: the directory UID must come from the
    # kubelet-published hex annotations first, with the plain API UID as the
    # fallback for every other pod.
    check("__meta_kubernetes_pod_annotation_kubernetes_io_config_hash" in node_cfg,
          "static-pod config.hash annotation rule missing")
    check("__meta_kubernetes_pod_annotation_kubernetes_io_config_mirror" in node_cfg,
          "static-pod config.mirror annotation rule missing")
    check(node_cfg.count('"^([0-9a-f]+)$"') == 2,
          "static-pod annotation rules must both be restricted to hexadecimal")
    check('__meta_kubernetes_pod_name", "__tmp_pod_dir_uid"' in node_cfg,
          "CRI path rule must consume the resolved __tmp_pod_dir_uid")
    check('__meta_kubernetes_pod_uid", "__meta_kubernetes_pod_container_name"' not in node_cfg,
          "CRI path rule must not use the raw API UID directly")

    # Trace/span correlation goes to structured metadata, never index labels.
    check("stage.json" in node_cfg, "JSON extraction stage missing")
    check("stage.structured_metadata" in node_cfg, "structured metadata stage missing")
    check("drop_malformed" not in node_cfg,
          "JSON stage must never drop malformed lines (default false)")
    check("stage.labels" not in node_cfg,
          "trace/span IDs must not be promoted to stream (index) labels")
    sm = node_cfg.split("stage.structured_metadata", 1)[1][:400]
    check("trace_id" in sm and "span_id" in sm,
          "structured metadata stage must carry trace_id and span_id")

    # Events collector: singleton, events-only.
    check("loki.source.kubernetes_events" in events_cfg, "events source missing")
    check("loki.source.file" not in events_cfg,
          "events collector must not tail files")

    for docs, name in ((node, "alloy-logs"), (events, "alloy-events")):
        for d in docs:
            if d["kind"] == "ClusterRole" and d["metadata"]["name"] == name:
                rules = d["rules"]
                verbs = {tuple(sorted(r.get("verbs", []))) for r in rules}
                check(verbs == {("get", "list", "watch")},
                      f"{name}: non read-only verbs {verbs}")
                check(all("nodes/proxy" not in r.get("resources", []) for r in rules),
                      f"{name}: nodes/proxy must not be granted")
                check(not any(r.get("nonResourceURLs") for r in rules),
                      f"{name}: nonResourceURL rules must not be granted")
        if name == "alloy-logs":
            check(
                {tuple(sorted(r.get("resources", []))) for r in
                 next(d for d in docs if d["kind"] == "ClusterRole")["rules"]}
                == {("namespaces", "nodes", "pods")},
                "alloy-logs: ClusterRole resources are not the minimal set",
            )
        else:
            check(
                {tuple(sorted(r.get("resources", []))) for r in
                 next(d for d in docs if d["kind"] == "ClusterRole")["rules"]}
                == {("events",)},
                "alloy-events: ClusterRole resources are not events-only",
            )

    for docs, kind in ((node, "DaemonSet"), (events, "Deployment")):
        ctrl = next(d for d in docs if d["kind"] == kind)
        spec = ctrl["spec"]["template"]["spec"]
        container = spec["containers"][0]
        mounts = {m["mountPath"] for m in container["volumeMounts"]}
        allowed = {"/etc/alloy", "/tmp/alloy-state"}
        if kind == "DaemonSet":
            allowed.add("/var/log/pods")
            check(any(t.get("operator") == "Exists" for t in spec.get("tolerations", [])),
                  "DaemonSet must tolerate control-plane taints")
        check(mounts <= allowed, f"{kind}: unexpected host mounts {mounts - allowed}")
        sc = container.get("securityContext", {})
        check(sc.get("privileged") is not True, f"{kind}: privileged container")
        check("--storage.path=/tmp/alloy-state" in container.get("args", []),
              f"{kind}: persistent storage path arg missing")
        if kind == "Deployment":
            check(ctrl["spec"].get("replicas") == 1, "events collector must be 1 replica")
            check(ctrl["spec"].get("strategy", {}).get("type") == "Recreate",
                  "events collector must use Recreate (no overlapping watchers)")

    # Drift guards for composed overlays (verify.sh passes WORK_DIR).
    if work:
        for label, cm_name in (("canary", "alloy-logs-canary"), ("cutover", "alloy")):
            rendered = work / f"render-{label}.yaml"
            if rendered.exists():
                variant = load(str(rendered))
                cfg = config_of(variant, cm_name)
                check(cfg == node_cfg, f"{label} overlay config drifted from node-collector")
                role = next((d for d in variant if d["kind"] == "ClusterRole"), None)
                check(role is not None, f"{label}: ClusterRole missing")
                if role:
                    resources = {r for rule in role["rules"] for r in rule.get("resources", [])}
                    check(resources == {"nodes", "namespaces", "pods"},
                          f"{label}: unexpected ClusterRole resources {resources}")
                    check("nodes/proxy" not in resources, f"{label}: nodes/proxy granted")
                controller = next((d for d in variant if d["kind"] in ("DaemonSet", "Deployment")), None)
                if controller:
                    podspec = controller["spec"].get("template", {}).get("spec", {})
                    args = podspec["containers"][0].get("args", [])
                    check("--storage.path=/tmp/alloy-state" in args, f"{label}: nested/unexpected container state path")
                    volumes = [v for v in podspec.get("volumes", []) if v["name"] == "alloy-data"]
                    check(bool(volumes), f"{label}: data volume missing")
                    expected = "/var/lib/alloy/data/alloy-logs-canary" if label == "canary" else "/var/lib/alloy/data/alloy"
                    check(volumes and volumes[0].get("hostPath", {}).get("path") == expected,
                          f"{label}: state path is not isolated at {expected}")
            else:
                FAILURES.append(f"{label} overlay was not rendered for drift check")

        # Rendered allow rules must include DNS and Loki, and the Cilium
        # API rule must select every release identity including cutover/canary.
        policies = load(str(work / "render-netpol.yaml"))
        cnp = next((d for d in policies if d.get("kind") == "CiliumNetworkPolicy"), None)
        check(cnp is not None, "Cilium API egress policy missing")
        if cnp:
            vals = next((e.get("values", []) for e in cnp["spec"]["endpointSelector"].get("matchExpressions", [])
                         if e.get("key") == "app.kubernetes.io/instance"), [])
            check(set(vals) >= {"alloy-logs", "alloy-logs-canary", "alloy", "alloy-events"},
                  f"API egress selector incomplete: {vals}")
            check(any("kube-apiserver" in e.get("toEntities", []) for e in cnp["spec"].get("egress", [])),
                  "API egress entity missing")

    # Use locally supplied schemas extracted from pinned CRDs; never invent
    # schemas or treat kubeconform's missing-schema skip as validation.
    for kind, setting in (("CiliumNetworkPolicy", "CILIUM_SCHEMA"), ("ServiceMonitor", "SERVICEMONITOR_SCHEMA")):
        schema_path = os.environ.get(setting)
        if schema_path and work:
            import jsonschema
            schema = json.loads(Path(schema_path).read_text())
            resources = [doc for path in work.glob("render-*.yaml") for doc in load(str(path)) if doc.get("kind") == kind]
            for doc in resources:
                jsonschema.validate(doc, schema)
            print(f"{kind}: {len(resources)} resources validated with supplied pinned schema")
        else:
            print(f"SKIP {kind} schema: supply {setting}")

    if FAILURES:
        print("FAILURES:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("check-render: all assertions passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
