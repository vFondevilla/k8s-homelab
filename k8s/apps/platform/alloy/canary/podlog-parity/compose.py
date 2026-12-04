#!/usr/bin/env python3
"""Compose the VFO-69 pod-log parity canary overlay from the node-collector.

The canary runs the *same* collector config as the staged node collector and
differs only in:

  * release name (`alloy-logs-canary`),
  * the `ALLOY_LOGS_NAMESPACE_KEEP` allowlist (default: a dedicated canary
    namespace set), so the canary and the active collectors own disjoint
    namespace sets,
  * identifying pod labels for parity queries and pruning review.

Generating the overlay at render time (instead of copying values.yaml) makes
config drift between canary and production impossible: the Alloy config text
is byte-identical to `../../node-collector/values.yaml` by construction.

Usage: compose.py OUTPUT_DIR [NAMESPACE_REGEX]

The canary intentionally duplicates collection for its allowlisted
namespaces while Promtail is still active: that duplication is the parity
measurement, is bounded to the allowlist, and must be pruned at cutover
(see ../MIGRATION.md). It is never enabled cluster-wide.
"""
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent.parent / "node-collector" / "values.yaml"
KUSTOMIZATION = """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: alloy
helmCharts:
  - name: alloy
    repo: https://grafana.github.io/helm-charts
    version: 1.16.0
    releaseName: alloy-logs-canary
    namespace: alloy
    valuesFile: values.yaml
patches:
  - target:
      kind: ClusterRole
      name: alloy-logs-canary
    patch: |-
      - op: replace
        path: /rules
        value:
          - apiGroups: [""]
            resources: ["nodes", "namespaces", "pods"]
            verbs: ["get", "list", "watch"]
"""


def main() -> int:
    if len(sys.argv) not in (2, 3):
        print(__doc__, file=sys.stderr)
        return 2
    out = Path(sys.argv[1])
    allowlist = sys.argv[2] if len(sys.argv) == 3 else "^observability-canary$"
    values = yaml.safe_load(SOURCE.read_text())

    for entry in values["alloy"]["extraEnv"]:
        if entry.get("name") == "ALLOY_LOGS_NAMESPACE_KEEP":
            entry["value"] = allowlist
            break
    else:
        raise SystemExit("ALLOY_LOGS_NAMESPACE_KEEP not found in source values")

    for entry in values["alloy"]["extraEnv"]:
        if entry.get("name") == "ALLOY_COLLECTOR_ID":
            entry["value"] = "alloy-logs-canary"
    values["alloy"]["storagePath"] = "/var/lib/alloy/data/alloy-logs-canary"
    for volume in values["controller"]["volumes"]["extra"]:
        if volume.get("name") == "alloy-data":
            volume["hostPath"]["path"] = "/var/lib/alloy/data/alloy-logs-canary"

    values["controller"]["extraLabels"] = {
        "app.kubernetes.io/component": "log-collector-canary",
        "vfo69.grafana/canary": "true",
    }

    out.mkdir(parents=True, exist_ok=True)
    (out / "values.yaml").write_text(yaml.safe_dump(values, sort_keys=False))
    (out / "kustomization.yaml").write_text(KUSTOMIZATION)
    print(f"composed canary overlay in {out} (allowlist {allowlist})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
