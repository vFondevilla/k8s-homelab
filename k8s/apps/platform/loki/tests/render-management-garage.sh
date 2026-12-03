#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"
rendered=$(mktemp)
trap 'rm -f "$rendered"' EXIT

: "${KUSTOMIZE:=kustomize}"
"$KUSTOMIZE" build --enable-helm \
  k8s/apps/platform/loki/overlays/management-garage >"$rendered"
python3 k8s/apps/platform/loki/tests/check-rendered-config.py "$rendered"
echo "PASS: Garage overlay rendered and Loki storage/retention/OTLP contract checked"
