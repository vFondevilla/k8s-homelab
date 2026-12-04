#!/usr/bin/env python3
"""Composition validator for the staged VFO-75 Grafana wiring.

Run against the *composed* overlay render (kustomize build output on stdin or
a file). Fails when:
  * any REPLACE_ placeholder survived (e.g. the pending payload-reader host
    decision was never applied),
  * a new dashboard/datasource ConfigMap is absent,
  * an existing dashboard ConfigMap was removed or renamed,
  * datasource cross-references (tempo -> loki) are broken.

Exit 0 = safe to sync. This is the render-time non-placeholder gate.
"""
import re
import sys

import yaml

REQUIRED_CONFIGMAPS = {
    "grafana-datasource-lab",
    "grafana-dashboard-lab-overview",
    "grafana-dashboard-lab-fleet-kubernetes",
    "grafana-dashboard-lab-linux-inference",
    "grafana-dashboard-lab-network",
    "grafana-dashboard-lab-app-llm",
    "grafana-dashboard-lab-pipeline-storage",
}
PRESERVED_CONFIGMAPS = {
    "grafana-dashboard-litellm-gateway",
    "grafana-dashboard-local-llm",
}


def main(path, staged=False):
    text = open(path).read() if path != "-" else sys.stdin.read()
    errors = []
    if staged:
        # Staged source: the reader-host gate must still be explicit.
        if "REPLACE_PAYLOAD_READER_HOST" not in text:
            errors.append("staged source lost the REPLACE_PAYLOAD_READER_HOST gate")
    elif "REPLACE_" in text:
        for i, line in enumerate(text.splitlines(), 1):
            if "REPLACE_" in line:
                errors.append(f"line {i}: unresolved placeholder: {line.strip()[:120]}")
    docs = []
    for doc in yaml.safe_load_all(text):
        if doc:
            docs.append(doc)
    cms = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "ConfigMap"}
    required = REQUIRED_CONFIGMAPS if staged else (REQUIRED_CONFIGMAPS | PRESERVED_CONFIGMAPS)
    for name in sorted(required):
        if name not in cms:
            errors.append(f"missing ConfigMap {name}")
    ds_cm = cms.get("grafana-datasource-lab", {})
    body = ds_cm.get("data", {}).get("lab-datasources.yaml", "")
    if body:
        prov = yaml.safe_load(body)
        uids = {d["uid"] for d in prov.get("datasources", [])}
        if uids != {"loki", "tempo"}:
            errors.append(f"unexpected datasource uids: {uids}")
        for d in prov.get("datasources", []):
            jd = d.get("jsonData", {})
            if d["uid"] == "tempo":
                if jd.get("tracesToLogsV2", {}).get("datasourceUid") != "loki":
                    errors.append("tempo tracesToLogsV2 does not point at loki")
                if jd.get("lokiSearch", {}).get("datasourceUid") != "loki":
                    errors.append("tempo lokiSearch does not point at loki")
            for f in jd.get("derivedFields", []):
                if "url" in f and re.search(r"[?&](token|key|sig)=", f["url"], re.I):
                    errors.append(f"auth token in derived field link: {f['name']}")
    for name in PRESERVED_CONFIGMAPS:
        cm = cms.get(name)
        if cm is not None and not cm.get("metadata", {}).get("labels", {}).get("grafana_dashboard"):
            errors.append(f"{name} lost its grafana_dashboard label")
    if errors:
        print("COMPOSITION INVALID:")
        for e in errors:
            print(" -", e)
        return 1
    print("composition valid: no placeholders, all ConfigMaps present, links resolve")
    return 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--staged"]
    sys.exit(main(args[0] if args else "-", staged="--staged" in sys.argv))
