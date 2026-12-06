#!/usr/bin/env bash
# Disposable validation for VFO-72 staged network telemetry. No cluster,
# device, or credential access required (live evidence is documented in the
# README; ALLOY_BIN/SNMP live checks are optional extras).
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
component=$(cd "$here/.." && pwd)
snmp_component="$component/../prometheus-snmp-exporter"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

: "${KUSTOMIZE:=kustomize}"
: "${HELM:=helm}"

"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" \
  "$component/overlays/management" >"$work/nt.yaml"
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" \
  "$snmp_component/overlays/management" >"$work/snmp.yaml"
echo "PASS: both overlays render"

python3 "$here/check_rendered.py" "$work/nt.yaml" "$work/snmp.yaml"

if [[ -n "${PROMETHEUS_BIN:-}" ]]; then
  python3 "$here/snmp_series_runtime.py" "$work/snmp.yaml"
else
  echo "SKIP: set PROMETHEUS_BIN to test device up/scrape identity on real Prometheus"
fi

if command -v promtool >/dev/null; then
  python3 - "$work/nt.yaml" "$work/rule.yaml" <<'PY'
import sys, yaml
docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]
rule = next(d for d in docs if d['kind'] == 'PrometheusRule')
yaml.dump(rule['spec'], open(sys.argv[2], 'w'))
PY
  promtool check rules "$work/rule.yaml"
  cp "$here/rules_test.yaml" "$work/rules_test.yaml"
  promtool test rules "$work/rules_test.yaml"
else
  echo "SKIP: promtool not on PATH (PrometheusRule checked structurally only)"
fi

if [[ -n "${ALLOY_BIN:-}" && -n "${LOKI_BIN:-}" ]]; then
  python3 "$here/synthetic_syslog.py"
else
  echo "SKIP: set ALLOY_BIN and LOKI_BIN to run pinned Alloy and Loki acceptance tests"
fi

if [[ -n "${BLACKBOX_BIN:-}" ]]; then
  python3 "$here/blackbox_runtime.py"
else
  echo "SKIP: set BLACKBOX_BIN to run pinned Blackbox runtime tests"
fi

if [[ -n "${SNMP_EXPORTER_BIN:-}" ]]; then
  python3 "$here/snmp_config_runtime.py"
else
  echo "SKIP: set SNMP_EXPORTER_BIN to run pinned SNMP exporter config validation"
fi

echo "PASS: VFO-72 staged network telemetry checks complete"
