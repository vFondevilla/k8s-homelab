#!/usr/bin/env bash
# Read-only inventory and measurement helper. Requires an operator to supply
# identities from the live rendered/runtime inventory; it deliberately does
# not guess a StatefulSet, pod, PVC, mount path, or Prometheus CR name.
set -euo pipefail
: "${PROM_CR:?Set PROM_CR to the verified Prometheus CR name (chart render says kube-prometheus-stack-prometheus)}"
: "${PROM_POD:?Set PROM_POD to the verified running writer pod}"
: "${PROM_PVC:?Set PROM_PVC to the verified mounted TSDB PVC}"
: "${PROM_CONTAINER:?Set PROM_CONTAINER to the verified Prometheus container}"
: "${TSDB_DIR:?Set TSDB_DIR to the runtime-observed TSDB directory (known NAS path suffix: /prometheus/prometheus-db)}"
NS=prom
command -v python3 >/dev/null
kubectl -n "$NS" get prometheus "$PROM_CR" -o json >/dev/null
kubectl -n "$NS" get pod "$PROM_POD" -o json | python3 -c '
import json,sys,os
p=json.load(sys.stdin); pvc=os.environ["PROM_PVC"]
claims={v.get("persistentVolumeClaim",{}).get("claimName") for v in p["spec"].get("volumes",[])}
name=p["metadata"]["name"]
assert pvc in claims, f"selected PVC {pvc!r} is not mounted by {name}"
assert p["status"].get("phase")=="Running", "selected pod is not Running"
print("verified selected pod mounts selected PVC")'
echo '== Prometheus CR and matching workload inventory =='
kubectl -n "$NS" get prometheus "$PROM_CR" -o yaml
kubectl -n "$NS" get sts,pod,pvc -o wide
kubectl -n "$NS" get pod "$PROM_POD" -o jsonpath='{range .spec.containers[*]}{.name}{"\n"}{end}'
kubectl -n "$NS" get pod "$PROM_POD" -o jsonpath='{range .spec.volumes[*]}{.name}{" pvc="}{.persistentVolumeClaim.claimName}{"\n"}{end}'
echo '== Runtime arguments and mount verification =='
kubectl -n "$NS" exec "$PROM_POD" -c "$PROM_CONTAINER" -- sh -ec 'tr "\000" "\n" </proc/1/cmdline'
kubectl -n "$NS" exec "$PROM_POD" -c "$PROM_CONTAINER" -- sh -ec 'findmnt -T "$1"; test -d "$1"; test -f "$1/queries.active" || true; du -sb "$1"' sh "$TSDB_DIR"
echo '== Read-only metrics (URL-encoded by Python; no shell query interpolation) =='
kubectl -n "$NS" port-forward "pod/$PROM_POD" 19090:9090 >/dev/null 2>&1 & pf=$!
trap 'kill "$pf" 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do curl -fsS http://127.0.0.1:19090/-/ready >/dev/null && break; sleep 1; done
python3 - <<'PY'
import json, urllib.parse, urllib.request
queries={
 'head_series':'prometheus_tsdb_head_series',
 'samples_per_second_1h':'sum(rate(prometheus_tsdb_head_samples_appended_total[1h]))',
 'block_bytes':'prometheus_tsdb_storage_blocks_bytes',
 'wal_bytes':'prometheus_tsdb_wal_storage_size_bytes',
 'lowest_timestamp':'prometheus_tsdb_lowest_timestamp_seconds',
 'wal_fsync_metric':'prometheus_tsdb_wal_fsync_duration_seconds',
}
for label,q in queries.items():
 url='http://127.0.0.1:19090/api/v1/query?'+urllib.parse.urlencode({'query':q})
 with urllib.request.urlopen(url,timeout=10) as r: d=json.load(r)
 if d.get('status')!='success': raise SystemExit(f'{label}: query failed')
 values=d['data']['result']
 if not values: raise SystemExit(f'{label}: no series; cannot claim acceptance')
 print(label, json.dumps(values,separators=(',',':')))
PY
cat <<'EOF2'
OPEN GATES: repeat logical-byte and growth measurements >=24h apart; inspect
all block meta.json bounds; determine TSDB mount path and volume identity; measure
30d logical footprint + head/WAL/compaction + >=30% free; validate iSCSI fsync,
latency, detach/fencing and actual storage reservation. No result here authorizes
cutover.
EOF2
