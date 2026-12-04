#!/usr/bin/env bash
set -euo pipefail

component=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

: "${KUSTOMIZE:=kustomize}"
: "${HELM:=helm}"
python3 - "$component" "$work" "${CHART_TGZ:-}" <<'PY'
from pathlib import Path
import shutil, sys, tarfile, yaml
src, work = map(Path, sys.argv[1:3])
shutil.copytree(src, work/'loki', ignore=shutil.ignore_patterns('charts', '__pycache__'))
overlay = work/'loki/overlays/management-garage'
if sys.argv[3]:
    (overlay/'charts').mkdir()
    with tarfile.open(sys.argv[3]) as archive:
        archive.extractall(overlay/'charts', filter='data')
    chart = yaml.safe_load((overlay/'charts/loki/Chart.yaml').read_text())
    assert str(chart['version']) == '6.55.0', 'expected Loki chart 6.55.0'
    path = overlay/'kustomization.yaml'
    k = yaml.safe_load(path.read_text()); k['helmCharts'][0].pop('repo')
    path.write_text(yaml.safe_dump(k))
PY
"$KUSTOMIZE" build --enable-helm --helm-command "$HELM" \
  "$work/loki/overlays/management-garage" >"$work/rendered.yaml"
python3 "$component/tests/check-rendered-config.py" "$work/rendered.yaml"
if [[ -n "${RENDER_OUTPUT:-}" ]]; then
  cp -- "$work/rendered.yaml" "$RENDER_OUTPUT"
fi
echo "PASS: Garage overlay rendered and Loki storage/retention/OTLP contract checked"
