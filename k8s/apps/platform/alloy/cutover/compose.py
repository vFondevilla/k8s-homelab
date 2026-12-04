#!/usr/bin/env python3
"""Compose the VFO-69 cutover overlay that swaps the active `alloy` release.

At cutover the active `alloy` Argo Application (chart 0.12.0, cluster-wide
non-node-scoped discovery) is replaced in place by the node-scoped collector
config from `../../node-collector/values.yaml`. The release name, namespace,
and Argo Application name stay `alloy` (migration constraint in the component
README), so this is a chart+values swap on the same identity, not a new app.

Generating at render time keeps the cutover config byte-identical to the
staged node collector by construction; drift is impossible.

Usage: compose.py OUTPUT_DIR
"""
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "node-collector" / "values.yaml"
KUSTOMIZATION = """apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
namespace: alloy
helmCharts:
  - name: alloy
    repo: https://grafana.github.io/helm-charts
    version: 1.16.0
    releaseName: alloy
    namespace: alloy
    valuesFile: values.yaml
patches:
  # Same minimal RBAC replacement as the staged node collector.
  - target:
      kind: ClusterRole
      name: alloy
    patch: |-
      - op: replace
        path: /rules
        value:
          - apiGroups: [""]
            resources: ["nodes", "namespaces", "pods"]
            verbs: ["get", "list", "watch"]
"""


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    out = Path(sys.argv[1])
    values = yaml.safe_load(SOURCE.read_text())
    for entry in values["alloy"]["extraEnv"]:
        if entry.get("name") == "ALLOY_COLLECTOR_ID":
            entry["value"] = "alloy"
    values["alloy"]["storagePath"] = "/var/lib/alloy/data/alloy"
    for volume in values["controller"]["volumes"]["extra"]:
        if volume.get("name") == "alloy-data":
            volume["hostPath"]["path"] = "/var/lib/alloy/data/alloy"
    out.mkdir(parents=True, exist_ok=True)
    (out / "values.yaml").write_text(yaml.safe_dump(values, sort_keys=False))
    (out / "kustomization.yaml").write_text(KUSTOMIZATION)
    print(f"composed cutover overlay in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
