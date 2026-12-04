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

if command -v promtool >/dev/null; then
  python3 - "$work/nt.yaml" "$work/rule.yaml" <<'PY'
import sys, yaml
docs = [d for d in yaml.safe_load_all(open(sys.argv[1])) if d]
rule = next(d for d in docs if d['kind'] == 'PrometheusRule')
yaml.dump(rule['spec'], open(sys.argv[2], 'w'))
PY
  promtool check rules "$work/rule.yaml"
else
  echo "SKIP: promtool not on PATH (PrometheusRule checked structurally only)"
fi

if [[ -n "${ALLOY_BIN:-}" ]]; then
  python3 "$here/synthetic_syslog.py"
else
  echo "SKIP: set ALLOY_BIN to run the synthetic syslog pipeline test"
fi

echo "PASS: VFO-72 staged network telemetry checks complete"
