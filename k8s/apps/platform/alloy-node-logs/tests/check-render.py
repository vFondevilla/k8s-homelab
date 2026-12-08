"""Read a Kustomize/Helm render on stdin and verify the hostPath trust boundary."""
import sys
import yaml

resources = {(obj["kind"], obj["metadata"]["name"]): obj for obj in yaml.safe_load_all(sys.stdin)}
name = "alloy-logs-canary"
namespace = "alloy-node-logs"
for kind in ("ConfigMap", "Service", "ServiceAccount", "DaemonSet", "ServiceMonitor"):
    assert resources[kind, name]["metadata"]["namespace"] == namespace, kind
binding = resources["ClusterRoleBinding", name]
assert binding["subjects"] == [{"kind": "ServiceAccount", "name": name, "namespace": namespace}]
assert binding["roleRef"]["name"] == name
pod = resources["DaemonSet", name]["spec"]["template"]["spec"]
assert pod["serviceAccountName"] == name
assert pod["securityContext"]["supplementalGroups"] == [0]
assert next(v for v in pod["volumes"] if v["name"] == "config")["configMap"]["name"] == name
assert resources["NetworkPolicy", "loki-alloy-node-logs"]["metadata"]["namespace"] == "loki"
pod_binding = resources["ValidatingAdmissionPolicyBinding", "alloy-node-logs-pods"]
assert pod_binding["spec"]["paramRef"] == {"name": name, "namespace": namespace, "parameterNotFoundAction": "Deny"}
identity = resources["ValidatingAdmissionPolicy", "alloy-node-logs-pods"]["spec"]["validations"][0]["expression"]
assert "(!has(request.subResource) || request.subResource == \"\")" in identity, identity

# Promotion scope: the explicit hostname allowlist, the all-namespaces
# allowlist value, the provenance label, the isolated state directory, the
# preserved tolerate-everything tolerations, and the no-overlap rollout.
strategy = resources["DaemonSet", name]["spec"]["updateStrategy"]
assert strategy["type"] == "RollingUpdate", strategy
rolling = strategy["rollingUpdate"]
assert rolling["maxSurge"] == 0 and rolling["maxUnavailable"] == 1, rolling
terms = pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
expressions = terms[0]["matchExpressions"]
assert len(terms) == 1 and len(expressions) == 1, expressions
assert expressions[0]["key"] == "kubernetes.io/hostname", expressions
assert expressions[0]["operator"] == "In", expressions
assert expressions[0]["values"] == ["worker01", "node09", "node07", "cp2"], expressions
assert any(t.get("operator") == "Exists" for t in pod.get("tolerations", [])), pod.get("tolerations")
env = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
assert env["ALLOY_LOGS_NAMESPACE_KEEP"] == ".*", env
assert env["ALLOY_COLLECTOR_ID"] == name, env
node_name = next(e for e in pod["containers"][0]["env"] if e["name"] == "NODE_NAME")
assert "value" not in node_name and node_name["valueFrom"]["fieldRef"]["fieldPath"] == "spec.nodeName", node_name
data = next(v for v in pod["volumes"] if v["name"] == "alloy-data")["hostPath"]
assert data["path"] == "/var/lib/alloy/data/alloy-logs-canary", data
assert data["type"] == "DirectoryOrCreate", data

# Pinned Alloy config: the static-pod CRI path resolution and the
# trace/span structured-metadata stages shipped in the node collector.
config = resources["ConfigMap", name]["data"]["config.alloy"]
assert "__meta_kubernetes_pod_annotation_kubernetes_io_config_hash" in config
assert "__meta_kubernetes_pod_annotation_kubernetes_io_config_mirror" in config
assert config.count('"^([0-9a-f]+)$"') == 2, config
assert '__meta_kubernetes_pod_name", "__tmp_pod_dir_uid"' in config
assert "stage.structured_metadata" in config and "stage.json" in config
assert "stage.labels" not in config
assert "drop_malformed" not in config
print("Collector namespace, policy parameter, promotion scope and workload references verified")