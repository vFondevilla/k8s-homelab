#!/usr/bin/env bash
# VFO-76 staged alerting validation. Source-only; uses pinned binaries and
# loopback sinks. Never contacts Slack, 1Password, a cluster or any lab host.
#
#   PROMTOOL=/path/to/promtool-3.1.0 AMTOOL=/path/to/amtool-0.28 \
#   HELM=/path/to/helm ALERTMANAGER_BINARY=/path/to/alertmanager-0.28 \
#     tests/run.sh
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
cd "$(dirname "$0")"

PROMTOOL=${PROMTOOL:-promtool}
AMTOOL=${AMTOOL:-amtool}
HELM=${HELM:-helm}
export PROMTOOL AMTOOL HELM

TOOLS="$(mktemp -d)"
trap 'rm -rf "$TOOLS"; rm -f rules.generated.yaml' EXIT

if [ -z "${CHART_TGZ:-}" ]; then
  "$HELM" pull prometheus-community/kube-prometheus-stack \
    --version 68.4.5 -d "$TOOLS" >/dev/null
  CHART_TGZ="$TOOLS/kube-prometheus-stack-68.4.5.tgz"
fi
export CHART_TGZ

if [ -z "${ESO_CRD_PATH:-}" ]; then
  "$HELM" repo add external-secrets https://charts.external-secrets.io >/dev/null 2>&1 || true
  "$HELM" pull external-secrets/external-secrets --version 2.4.1 -d "$TOOLS" >/dev/null
  mkdir -p "$TOOLS/eso"
  tar -xzf "$TOOLS/external-secrets-2.4.1.tgz" -C "$TOOLS/eso"
  "$HELM" template eso "$TOOLS/eso/external-secrets" --set installCRDs=true \
    --show-only templates/crds/externalsecret.yaml > "$TOOLS/eso-crd.yaml"
  ESO_CRD_PATH="$TOOLS/eso-crd.yaml"
fi
export ESO_CRD_PATH

if [ -z "${PROM_OPERATOR_CRD_DIR:-}" ]; then
  PROM_OPERATOR_CRD_DIR="${PROM_OPERATOR_CRD_DIR_FALLBACK:-/tmp/charts/kube-prometheus-stack/charts/crds/crds}"
fi
export PROM_OPERATOR_CRD_DIR

python3 - <<'EOF'
import glob
import yaml
groups = []
for path in sorted(glob.glob("../rules/*.yaml")):
    for doc in yaml.safe_load_all(open(path, encoding="utf-8")):
        groups.extend(doc["spec"]["groups"])
yaml.safe_dump({"groups": groups}, open("rules.generated.yaml", "w"))
EOF

"$PROMTOOL" check rules rules.generated.yaml
"$PROMTOOL" test rules rules_test.yaml
python3 render_check.py

if [ -n "${ALERTMANAGER_BINARY:-}" ]; then
  python3 alertmanager_e2e.py
else
  echo "SKIP alertmanager e2e (set ALERTMANAGER_BINARY to the pinned 0.28 binary)"
fi
