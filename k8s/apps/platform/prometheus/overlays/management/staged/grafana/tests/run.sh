#!/usr/bin/env bash
# VFO-75 staged Grafana validation. No live lab access; disposable runtimes
# only. Binaries: $PROMETHEUS_BIN (pinned 3.1.0), $LOKI_BIN (pinned 3.6.7),
# $KUSTOMIZE_BINARY.
set -euo pipefail
cd "$(dirname "$0")"
KUSTOMIZE="${KUSTOMIZE_BINARY:-/tmp/kustomize}"
PROMETHEUS_BIN="${PROMETHEUS_BIN:-/tmp/vfo68-tools/prometheus-3.1.0.linux-amd64/prometheus}"
LOKI_BIN="${LOKI_BIN:-/tmp/vfo68-tools/loki/loki-linux-amd64}"
export PROMETHEUS_BIN LOKI_BIN

echo "== static validation =="
python3 -m unittest discover -s . -p 'test_static.py'

echo "== kustomize render of the staged composition =="
TMP=$(mktemp -d)
"$KUSTOMIZE" build --load-restrictor=LoadRestrictionsNone render > "$TMP/render.yaml"
grep -c 'kind: ConfigMap' "$TMP/render.yaml" | grep -q '^7$'

echo "-- staged render must keep the reader-host gate explicit"
python3 validate_composition.py --staged "$TMP/render.yaml"

echo "-- composed render (reader host substituted) must be placeholder-free"
sed 's/REPLACE_PAYLOAD_READER_HOST/payloads.prod.fondevilla.io/' \
  "$TMP/render.yaml" > "$TMP/composed.yaml"
python3 validate_composition.py "$TMP/composed.yaml" > "$TMP/out.txt" && rc=0 || rc=1
# This isolated render lacks the two pre-existing dashboard ConfigMaps; the
# validator must flag exactly that and nothing else.
[ "$rc" = 1 ] || { echo "validator should require preserved dashboards"; exit 1; }
grep -q 'grafana-dashboard-litellm-gateway' "$TMP/out.txt" || { cat "$TMP/out.txt"; exit 1; }
grep -q 'unresolved placeholder' "$TMP/out.txt" && { echo "placeholder leaked"; exit 1; }
echo "validator: substituted render is placeholder-free; preserved dashboards required"

echo "-- placeholder detection works on an un-substituted composed render"
if python3 validate_composition.py "$TMP/render.yaml" > /dev/null 2>&1; then
  echo "FAIL: validator accepted an unresolved placeholder"; exit 1
fi
echo "validator correctly rejects unresolved REPLACE_ placeholders"

echo "== runtime PromQL against pinned Prometheus 3.1.0 =="
python3 -m unittest discover -s . -p 'test_runtime_prometheus.py'

echo "== runtime LogQL + derived-field matchers against pinned Loki 3.6.7 =="
python3 -m unittest discover -s . -p 'test_runtime_loki.py'

echo "== native Grafana provisioning/reload/restart/rollback =="
python3 -m unittest discover -s . -p 'test_runtime_grafana.py'

rm -rf "$TMP"
echo "ALL VFO-75 STAGED CHECKS PASSED"
