#!/usr/bin/env python3
"""Stage-C retirement render check.

Reads the rendered `alloy` and `promtail` management overlays on stdin
(concatenated YAML documents) and verifies the retirement narrowing: each
overlay owns exactly its existing shared Namespace and nothing else, so
Argo can prune the tracked legacy resources while the Application, the
application path and the Namespace checkpoint stay. The Namespace objects
retain their identities. The empty Promtail namespace closes its historic
hostPath exception before the Application is removed.
"""
import sys

import yaml

docs = [d for d in yaml.safe_load_all(sys.stdin.read()) if d]
kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
assert kinds == {("Namespace", "alloy"), ("Namespace", "promtail")}, \
    f"retirement overlays must own only the two shared Namespaces, got {sorted(kinds)}"

promtail = next(d for d in docs if d["metadata"]["name"] == "promtail")
labels = promtail["metadata"].get("labels", {})
assert labels.get("app.kubernetes.io/part-of") == "promtail", labels
assert labels.get("pod-security.kubernetes.io/enforce") == "restricted", labels
assert labels.get("pod-security.kubernetes.io/audit") == "restricted", labels
assert labels.get("pod-security.kubernetes.io/warn") == "restricted", labels

alloy = next(d for d in docs if d["kind"] == "Namespace" and d["metadata"]["name"] == "alloy")
assert "labels" not in alloy["metadata"], \
    f"the shared alloy Namespace checkpoint must stay label-free: {alloy['metadata']}"

print("Retirement renders verified: Namespace-only ownership, checkpoints preserved")
