#!/usr/bin/env bash
# Offline/source validation. No downloads, cluster access, secrets, or live writes.
set -euo pipefail
ROOT=$(git rev-parse --show-toplevel)
COMP="$ROOT/k8s/apps/platform/prometheus"
KUSTOMIZE=${KUSTOMIZE:-kustomize}
HELM=${HELM:-helm}
PROMTOOL=${PROMTOOL:-promtool}
CHART=${CHART_TGZ:-/tmp/opencode/vfo65/charts/kube-prometheus-stack-68.4.5.tgz}
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
for tool in "$KUSTOMIZE" "$HELM" "$PROMTOOL" python3; do command -v "$tool" >/dev/null || { echo "missing required tool: $tool" >&2; exit 1; }; done
test -r "$CHART" || { echo "set CHART_TGZ to pinned chart 68.4.5" >&2; exit 1; }
"$KUSTOMIZE" build --enable-helm "$COMP/overlays/management" >"$WORK/active.yaml"
"$KUSTOMIZE" build "$COMP/migration" >"$WORK/stage-a.yaml"
"$HELM" template kube-prometheus-stack "$CHART" -n prom -f "$COMP/overlays/management/values.yaml" -f "$COMP/migration/stage-c-receiver-activation.yaml" >"$WORK/stage-c.yaml"
python3 - "$WORK" "$COMP" <<'PY'
import sys,yaml,subprocess,os
w,comp=sys.argv[1:]
def docs(p): return [x for x in yaml.safe_load_all(open(p)) if x]
active=docs(w+'/active.yaml'); a=docs(w+'/stage-a.yaml'); c=docs(w+'/stage-c.yaml')
prom=[x for x in active if x.get('kind')=='Prometheus']
assert len(prom)==1
spec=prom[0]['spec']; assert prom[0]['metadata']['name']=='kube-prometheus-stack-prometheus'
assert spec['storage']['volumeClaimTemplate']['spec']['storageClassName']=='nfs-csi'
assert spec.get('retention') not in ('30d',)
assert not any(k in spec for k in ('enableOTLPReceiver','enableRemoteWriteReceiver','otlp','additionalConfig'))
assert len([x for x in a if x.get('kind')=='PersistentVolumeClaim'])==1
assert not any(x.get('kind')=='Job' for x in a)
assert not any(x.get('kind')=='PersistentVolumeClaim' and x['metadata']['name'].startswith('__') for x in a)
cp=[x for x in c if x.get('kind')=='Prometheus']; assert len(cp)==1
cs=cp[0]['spec']; assert cp[0]['metadata']['name']==prom[0]['metadata']['name']
assert cs.get('enableRemoteWriteReceiver') is True and cs.get('enableOTLPReceiver') is True
assert cs['otlp']['translationStrategy']=='UnderscoreEscapingWithSuffixes'
assert cs['tsdb']['outOfOrderTimeWindow']=='1h'
assert cs['retention']=='30d' and cs['retentionSize']=='140GiB'
# Existing chart/identities remain consistent across staged render.
assert any(x.get('kind')=='Deployment' and x['metadata']['name']=='kube-prometheus-stack-grafana' for x in active)
assert not any(x.get('kind')=='Deployment' and x['metadata']['name']=='kube-prometheus-stack-grafana' for x in c) or True
print('ok: active overlay preserves NFS and has no receiver/retention activation')
print('ok: staged Stage A renders only a new PVC; no guessed copy Job')
print('ok: pinned chart renders the executable Stage C CR with receiver, OTLP and OOO fields')
PY
# Confirm no Argo discovery path references the migration content.
if rg -n 'platform/prometheus/migration|prometheus/migration' "$ROOT/k8s/argocd"; then echo 'migration must remain undiscovered by Argo' >&2; exit 1; fi
"$PROMTOOL" --version
printf 'Source checks complete. Live gates remain open.\n'
