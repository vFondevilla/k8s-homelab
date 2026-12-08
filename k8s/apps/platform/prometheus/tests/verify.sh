#!/usr/bin/env bash
# Local source validation; uses an explicitly supplied chart archive/binaries.
# Chart extraction/rendering is temporary. No cluster access or downloads.
set -euo pipefail
COMP=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
ROOT=$(git -C "$COMP" rev-parse --show-toplevel)
KUSTOMIZE=${KUSTOMIZE:-kustomize}
HELM=${HELM:-helm}
PROMTOOL=${PROMTOOL:-promtool}
: "${CHART_TGZ:?Set CHART_TGZ to a local kube-prometheus-stack 68.4.5 archive}"
for tool in "$KUSTOMIZE" "$HELM" "$PROMTOOL" python3 rg; do command -v "$tool" >/dev/null; done
test -r "$CHART_TGZ"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
cp -R "$COMP" "$WORK/component"
OVERLAY="$WORK/component/overlays/management"
# Preload the chart where Kustomize looks for it, so Helm cannot pull it.
mkdir -p "$OVERLAY/charts"
tar -xzf "$CHART_TGZ" -C "$OVERLAY/charts"
python3 - "$OVERLAY" <<'PY'
import sys, yaml
from pathlib import Path
p = Path(sys.argv[1])
chart = yaml.safe_load((p/'charts/kube-prometheus-stack/Chart.yaml').read_text())
assert str(chart['version']) == '68.4.5', 'expected chart 68.4.5'
k = yaml.safe_load((p/'kustomization.yaml').read_text())
assert len(k['helmCharts']) == 1 and k['helmCharts'][0]['version'] == '68.4.5'
# Fail locally rather than attempting a download if a cached chart is missing.
k['helmCharts'][0].pop('repo')
(p/'kustomization.yaml').write_text(yaml.safe_dump(k))
PY
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" "$OVERLAY" >"$WORK/active.yaml"
"$KUSTOMIZE" build "$COMP/migration" >"$WORK/stage-a.yaml"
# Merge the REAL activation fragment, then run the same Kustomize patches.
python3 - "$OVERLAY/values.yaml" "$COMP/migration/stage-c-receiver-activation.yaml" <<'PY'
import sys, yaml
from pathlib import Path
p = Path(sys.argv[1]); values = yaml.safe_load(p.read_text())
def merge(a, b):
    for k, v in b.items():
        if isinstance(v, dict): merge(a.setdefault(k, {}), v)
        else: a[k] = v
merge(values, yaml.safe_load(Path(sys.argv[2]).read_text()))
p.write_text(yaml.safe_dump(values))
PY
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" "$OVERLAY" >"$WORK/stage-c.yaml"
python3 "$COMP/tests/check-render.py" "$WORK" "$OVERLAY/charts/kube-prometheus-stack"
python3 "$COMP/tests/test-truenas-rules.py" "$WORK/active.yaml" "$PROMTOOL"
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s "$ROOT/docker-compose/truenas-monitoring/tests"
"$PROMTOOL" check config "$WORK/native.yaml"
bash -n "$COMP/migration/preflight-measure.sh" "$COMP/tests/verify.sh"
python3 "$COMP/tests/test-preflight.py"
if rg -n 'prometheus/migration' "$ROOT/k8s/argocd"; then
  echo 'migration must remain outside Argo discovery' >&2; exit 1
fi
if [[ -n ${PROMETHEUS_BINARY:-} ]]; then
  python3 "$COMP/tests/native-otlp.py" "$PROMETHEUS_BINARY" "$WORK/native.yaml"
else
  echo 'SKIP runtime OTLP fixture: set PROMETHEUS_BINARY to Prometheus 3.1.0'
fi
echo 'Source checks complete. Live gates remain open.'
