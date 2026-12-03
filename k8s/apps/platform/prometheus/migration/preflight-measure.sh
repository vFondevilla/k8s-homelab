#!/usr/bin/env bash
# VFO-65 preflight measurement. Read-only. Run from a machine with kubectl
# access to the management cluster. Optional TrueNAS section needs
# TRUENAS_URL and TRUENAS_API_TOKEN in the environment (never committed).
#
# Purpose: replace the ZFS-accounting placeholders from the VFO-62 baseline
# with logical bytes and measured ingestion before capacity acceptance.
set -euo pipefail

NS=prom
PROM_POD=prometheus-kube-prometheus-stack-0
PROM_SVC=http://prometheus-operated.prom.svc.cluster.local:9090

echo "== 1. Storage identities (PV/PVC/binding) =="
kubectl -n "$NS" get pvc -o custom-columns='NAME:.metadata.name,VOLUME:.spec.volumeName,SC:.spec.storageClassName,REQ:.spec.resources.requests.storage,PHASE:.status.phase'
kubectl get pv -o custom-columns='NAME:.metadata.name,SC:.spec.storageClassName,CAP:.spec.capacity.storage,RECLAIM:.spec.persistentVolumeReclaimPolicy,CLAIM:.spec.claimRef.name' | sed -n '1p;/prometheus\|grafana/p'

echo "== 2. Mounted volumes of the running writer =="
kubectl -n "$NS" get "$PROM_POD" -o jsonpath='{range .spec.volumes[*]}{.name}{" -> pvc="}{.persistentVolumeClaim.claimName}{"\n"}{end}'
kubectl -n "$NS" get pod "$PROM_POD" -o jsonpath='{range .status.containerStatuses[*]}{.name}{": ready="}{.ready}{" restarts="}{.restartCount}{"\n"}{end}'

echo "== 3. Runtime TSDB state (via in-cluster API) =="
# Port-forward, query, tear down. Adjust if you reach the API another way.
kubectl -n "$NS" port-forward "pod/$PROM_POD" 19090:9090 >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT
sleep 3
q() { curl -fsS "http://127.0.0.1:19090/api/v1/query?query=$1" | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]["result"]; print(d[0]["value"][1] if d else "NO_DATA")'; }
echo "head_series=$(q prometheus_tsdb_head_series)"
echo "ingestion_samples_per_s_1h=$(q 'rate(prometheus_tsdb_head_samples_appended_total[1h])')"
echo "oldest_retained_age_days=$(q 'time() - prometheus_tsdb_lowest_timestamp_seconds' | awk '{printf "%.2f", $1/86400}')"
echo "wal_fsync_p99_s_10m=$(q 'histogram_quantile(0.99, sum by (le) (rate(prometheus_tsdb_wal_fsync_duration_seconds_bucket[10m])))')"
echo "storage_blocks_bytes=$(q prometheus_tsdb_storage_blocks_bytes)"
echo "wal_storage_bytes=$(q prometheus_tsdb_wal_storage_size_bytes)"
echo "config_reloads_failures=$(q 'increase(prometheus_tsdb_reloads_failures_total[24h])')"
echo "out_of_order_window_configured=$(q 'prometheus_tsdb_retention_limit_seconds')"
# Runtime CLI flags carry retention and receiver enablement; read them from
# the writer process instead of guessing.
kubectl -n "$NS" exec "$PROM_POD" -- sh -c 'tr "\0" "\n" < /proc/1/cmdline | grep -E "storage.tsdb.retention|web.enable-otlp|web.enable-remote-write" || echo "no matching flags"' || echo "exec failed (writer not running?)"

echo "== 4. Block meta.json sample-time bounds (logical history) =="
# Directory dates can reflect block creation; meta.json minTime/maxTime are
# the authoritative sample-time bounds.
kubectl -n "$NS" exec "$PROM_POD" -- sh -c '
for b in /prometheus/db/[0-9]*; do
  [ -f "$b/meta.json" ] || continue
  mt=$(sed -n "s/.*\"minTime\": *\([0-9]*\).*/\1/p" "$b/meta.json" | head -1)
  xt=$(sed -n "s/.*\"maxTime\": *\([0-9]*\).*/\1/p" "$b/meta.json" | head -1)
  awk -v b="$(basename "$b")" -v lo="$mt" -v hi="$xt" \
    "BEGIN{printf \"%s min=%s max=%s\n\", b, strftime(\"%FT%TZ\", lo/1000, 1), strftime(\"%FT%TZ\", hi/1000, 1)}"
done' 2>/dev/null || echo "block inspection requires a running writer pod"

echo "== 5. Logical bytes on the NFS dataset (run on the TrueNAS host or via API) =="
echo "zfs list -o name,referenced,used,usedbydataset,usedbysnapshots,quota,reservation \
  flash/k8s_static_volumes/prometheus"
echo "du -sb /mnt/flash/k8s_static_volumes/prometheus  # logical bytes of files"
echo "du -sb --apparent-size /mnt/flash/k8s_static_volumes/prometheus"

echo "== 6. Growth sampling =="
echo "Run section 5 twice at least 24h apart and diff. Do not derive growth"
echo "from ZFS 'used' (includes snapshots) or from block directory dates."

echo "== 7. Optional: TrueNAS aggregate commitments (needs TRUENAS_URL/TRUENAS_API_TOKEN) =="
if [ -n "${TRUENAS_URL:-}" ] && [ -n "${TRUENAS_API_TOKEN:-}" ]; then
  curl -fsS -X POST "$TRUENAS_URL/api/v2.0/pool.dataset.query" \
    -H "Authorization: Bearer $TRUENAS_API_TOKEN" -H 'Content-Type: application/json' \
    -d '[["pool", "=", "flash"]]' | python3 -c '
import json,sys
TiB=1024**4
for d in json.load(sys.stdin):
    props=d.get("properties",{})
    def v(k):
        p=props.get(k,{}).get("raw")
        return p
    print(d["data"]["name"], "available=" + str(v("available")), "referenced=" + str(v("referenced")), "quota=" + str(v("quota")), "reservation=" + str(v("reservation")))
'
else
  echo "skipped (no TRUENAS_URL/TRUENAS_API_TOKEN)"
fi

echo "== GATE OUTPUT =="
echo "Acceptance requires: logical bytes + (ingestion rate x 30d x projected"
echo "source multiplier) + WAL/compaction headroom <= 70% of the new volume,"
echo "plus the iSCSI fio/fsync benchmark from VFO-62 gate 5."
