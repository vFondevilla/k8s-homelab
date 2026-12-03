#!/usr/bin/env bash
# Read-only inventory and measurement helper. Requires an operator to supply
# identities from the live rendered/runtime inventory; it deliberately does
# not guess a StatefulSet, pod, PVC, mount path, or Prometheus CR name.
set -euo pipefail
: "${PROM_CR:?Set PROM_CR to the verified Prometheus CR name (chart render says kube-prometheus-stack-prometheus)}"
: "${PROM_STS:?Set PROM_STS to the verified StatefulSet owned by PROM_CR}"
: "${PROM_POD:?Set PROM_POD to the verified running writer pod}"
: "${PROM_PVC:?Set PROM_PVC to the verified mounted TSDB PVC}"
: "${PROM_CONTAINER:?Set PROM_CONTAINER to the verified Prometheus container}"
: "${TSDB_DIR:?Set TSDB_DIR to the runtime-observed TSDB directory (known NAS path suffix: /prometheus/prometheus-db)}"
exec python3 "$(dirname "${BASH_SOURCE[0]}")/preflight-measure.py"
