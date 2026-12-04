#!/usr/bin/env bash
# Local source validation for alloy-otlp-gateway (VFO-68).
# Renders the pinned chart and, when pinned backend binaries are supplied,
# runs the disposable loopback integration fixture. No cluster access, no
# live endpoints, no Argo activation.
set -euo pipefail
COMP=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
: "${KUSTOMIZE:=kustomize}"
: "${HELM:=helm}"
: "${ALLOY_BINARY:?Set ALLOY_BINARY to Grafana Alloy v1.22.0}"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" \
  "$COMP/overlays/management" >"$WORK/rendered.yaml"
"$KUSTOMIZE" build "$COMP/staged/networkpolicies" >"$WORK/gateway-policies.yaml"
"$KUSTOMIZE" build "$COMP/staged/proxy-compat" >"$WORK/proxy-policy.yaml"
python3 "$COMP/tests/check-render.py" "$WORK/rendered.yaml" "$ALLOY_BINARY"
if [[ -n ${KUBECONFORM:-} ]]; then
  "$KUBECONFORM" -strict -summary -ignore-missing-schemas "$WORK/rendered.yaml" "$WORK/gateway-policies.yaml" "$WORK/proxy-policy.yaml"
else
  echo 'SKIP Kubernetes schema validation: set KUBECONFORM'
fi
if [[ -n ${TEMPO_BINARY:-} && -n ${LOKI_BINARY:-} && -n ${PROMETHEUS_BINARY:-} ]]; then
  RENDERED_MANIFEST="$WORK/rendered.yaml" python3 "$COMP/tests/integration-gateway.py"
else
  echo 'SKIP runtime fixture: set TEMPO_BINARY, LOKI_BINARY, PROMETHEUS_BINARY'
fi
if [[ -n ${NGINX_BINARY:-} ]]; then
  NGINX_BINARY="$NGINX_BINARY" python3 "$COMP/tests/test_proxy_source_routing.py"
else
  echo 'SKIP proxy auth/rate fixture: set NGINX_BINARY to the PR39 nginx build'
fi
echo 'Source checks complete. Live gates remain open.'
