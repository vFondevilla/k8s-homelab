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
print("Collector namespace, policy parameter and workload references verified")
