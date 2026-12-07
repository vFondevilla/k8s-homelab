"""Verify collector admission with server dry-runs in the dedicated namespace."""

import copy
import json
import os
import subprocess

NAMESPACE = "alloy-node-logs"
NAME = "alloy-logs-canary"
CONTROLLER = "system:serviceaccount:kube-system:daemon-set-controller"
KUBECTL = [os.getenv("KUBECTL", "kubectl"), "-n", NAMESPACE]


def check(candidate, description, allowed=False, as_controller=True):
    args = [*KUBECTL, "create", "--dry-run=server", "-f", "-", "-o", "name"]
    if as_controller:
        args.append("--as=" + CONTROLLER)
    result = subprocess.run(args, input=json.dumps(candidate), capture_output=True, text=True)
    if allowed and result.returncode:
        raise RuntimeError(f"{description}: {result.stderr.strip()}")
    if not allowed and (result.returncode == 0 or "alloy-node-logs-pods" not in result.stderr):
        raise RuntimeError(f"{description}: expected a denial from the collector admission policy")
    print(description, "allowed" if allowed else "denied")


def main():
    daemonset = json.loads(subprocess.check_output([*KUBECTL, "get", "daemonset", NAME, "-o", "json"]))
    template = daemonset["spec"]["template"]
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "generateName": "collector-admission-test-",
            "namespace": NAMESPACE,
            "labels": template["metadata"]["labels"],
            "ownerReferences": [{
                "apiVersion": "apps/v1", "kind": "DaemonSet", "name": NAME,
                "uid": daemonset["metadata"]["uid"], "controller": True,
            }],
        },
        "spec": template["spec"],
    }
    check(pod, "Reviewed template from DaemonSet controller", allowed=True)
    check(pod, "Direct pod creation", as_controller=False)
    other = copy.deepcopy(pod)
    other["metadata"]["ownerReferences"][0]["uid"] = "00000000-0000-0000-0000-000000000000"
    check(other, "Forged owner")
    other = copy.deepcopy(pod)
    next(v for v in other["spec"]["volumes"] if v["name"] == "host-pods-log")["hostPath"]["path"] = "/"
    check(other, "Different host directory")
    other = copy.deepcopy(pod)
    agent = next(c for c in other["spec"]["containers"] if c["name"] == "alloy")
    next(m for m in agent["volumeMounts"] if m["name"] == "host-pods-log")["readOnly"] = False
    check(other, "Writable log mount")
    other = copy.deepcopy(pod)
    other["spec"]["initContainers"][0]["command"] = ["true"]
    check(other, "Modified init command")
    other = copy.deepcopy(pod)
    agent = next(c for c in other["spec"]["containers"] if c["name"] == "alloy")
    # API schema rejects privileged=true while allowPrivilegeEscalation is false,
    # which would never reach the collector policy.
    agent["securityContext"]["allowPrivilegeEscalation"] = True
    agent["securityContext"]["privileged"] = True
    check(other, "Privileged container")


if __name__ == "__main__":
    main()
