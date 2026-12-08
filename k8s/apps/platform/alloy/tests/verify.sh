#!/usr/bin/env bash
# Local source validation for the staged VFO-69 log collectors.
# Renders the pinned chart, validates the embedded Alloy configs with the
# pinned Alloy executable, and runs the disposable Alloy+Loki runtime
# fixture. No cluster access, no live endpoints, no Argo activation.
#
# Required env:
#   ALLOY_BINARY  Grafana Alloy v1.22.0 executable
#   LOKI_BINARY   Grafana Loki 3.6.7 executable
# Optional env:
#   KUSTOMIZE (default kustomize), HELM (default helm), KUBECONFORM
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1
COMP=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
: "${KUSTOMIZE:=kustomize}"
: "${HELM:=helm}"
: "${ALLOY_BINARY:?Set ALLOY_BINARY to Grafana Alloy v1.22.0}"
: "${LOKI_BINARY:?Set LOKI_BINARY to Grafana Loki 3.6.7}"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" "$COMP/node-collector" >"$WORK/render-node.yaml"
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" "$COMP/cluster-collector" >"$WORK/render-events.yaml"
python3 "$COMP/canary/podlog-parity/compose.py" "$WORK/canary" >/dev/null
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" "$WORK/canary" >"$WORK/render-canary.yaml"
python3 "$COMP/cutover/compose.py" "$WORK/cutover" >/dev/null
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" "$WORK/cutover" >"$WORK/render-cutover.yaml"
"$KUSTOMIZE" build "$COMP/networkpolicies" >"$WORK/render-netpol.yaml"
# Stage-C retirement overlays: Namespace-only ownership of the shared
# `alloy` and `promtail` Namespaces (no Helm needed for this render).
"$KUSTOMIZE" build "$COMP/overlays/management" >"$WORK/render-retirement-alloy.yaml"
"$KUSTOMIZE" build "$COMP/../promtail/overlays/management" >"$WORK/render-retirement-promtail.yaml"
{ printf -- '---\n'
  cat "$WORK/render-retirement-alloy.yaml"
  printf -- '---\n'
  cat "$WORK/render-retirement-promtail.yaml"
} | python3 "$COMP/tests/check-retirement-render.py"

python3 "$COMP/tests/check-render.py" \
  "$WORK/render-node.yaml" "$WORK/render-events.yaml" "$ALLOY_BINARY" "$WORK"

if [[ -n ${KUBECONFORM:-} ]]; then
  "$KUBECONFORM" -strict -summary -ignore-missing-schemas \
    "$WORK/render-node.yaml" "$WORK/render-events.yaml" "$WORK/render-netpol.yaml"
else
  echo 'SKIP Kubernetes schema validation: set KUBECONFORM'
fi

ALLOY_BINARY="$ALLOY_BINARY" LOKI_BINARY="$LOKI_BINARY" \
  RENDER_NODE="$WORK/render-node.yaml" WORK="$WORK/runtime" \
  python3 "$COMP/tests/run-runtime.py"

ALLOY_BINARY="$ALLOY_BINARY" LOKI_BINARY="$LOKI_BINARY" \
  RENDER_NODE="$WORK/render-node.yaml" RENDER_EVENTS="$WORK/render-events.yaml" WORK="$WORK/events" \
  python3 "$COMP/tests/run-events.py"

if [[ ${VERIFY_STORAGE_PREPARATION:-0} == 1 ]]; then
  python3 "$COMP/tests/check-storage-preparation.py"
else
  echo 'SKIP CAP_CHOWN/UID fixture: set VERIFY_STORAGE_PREPARATION=1 with sudo -n or root'
fi

echo 'Source checks complete. Live gates remain open.'
