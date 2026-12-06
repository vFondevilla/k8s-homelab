# Prometheus iSCSI cutover

The management rollout uses a distinct claim template named `iscsi-db`. Both
the original NFS claim and the new iSCSI claim retain their own bound PVs.
The live cutover did not delete or rebind either claim. See the [management
acceptance record](../../observability-preflight/README.md).

For this method, copy immutable blocks with `copy-tsdb.py precopy` while the
original writer is running. Stop the Prometheus CR at zero replicas and verify
all writer pods terminated. Mount the original claim read-only and the new claim
read-write in the copy Job. Run `copy-tsdb.py finish SOURCE VOLUME IDENTITY`,
using the same source/destination paths and PVC UID pair for both phases.
The final pass verifies the full tree and WAL before publishing the database.
At zero replicas, change the CR's storage class and template name, wait for
the Operator to recreate the StatefulSet with that exact template, then restore
one replica. Verify the pod mount and a fixed-time historical query.

Rollback requires stopping the new writer first and retaining its data.
Switch the stopped CR back to its original template, verify the expected NFS
claim, then start one replica. Samples accepted only on iSCSI after cutover
require a separate recovery decision before reverting. The original Stage A/B
files below are historical worksheets for a different binding method.

## Fixed identities and constraints

The existing component remains `in-cluster-prometheus`, namespace `prom`, Helm release `kube-prometheus-stack`, chart `kube-prometheus-stack` 68.4.5, operator 0.79.2, Prometheus 3.1.0, Grafana 11.4.1. Preserve existing Grafana PV/claim, SQLite/WAL, encryption configuration, data-source UIDs, dashboards and Alertmanager ownership. Keep authenticated HTTPS to Grafana on LAN and Tailscale. No public telemetry receiver. Plaintext at rest on the accepted iSCSI volume is allowed.

The chart-rendered Prometheus resource name is `kube-prometheus-stack-prometheus`; this does not prove the live pod, StatefulSet, claim, container or mount identity. The observed NAS TSDB path ends `/prometheus/prometheus-db`. Preflight requires explicit runtime inventory and fails if selected objects do not match. Never infer a live claim from a chart template.

## Capacity gate

Do not treat the baseline's 23.15GiB ZFS `used` as logical data or a rate: it included 18.12GiB of snapshots. Likewise, 5.02GiB `usedbydataset` is compressed and excludes shared snapshot blocks. These figures do not establish growth or an allocation guarantee. The 200Gi starting request is provisional.

Collect logical bytes and `meta.json` time bounds from the actual mounted TSDB; collect runtime samples/sec, active series, WAL/head, and repeat logical-byte measurements at least 24h apart. Project 30 days using measured growth plus approved onboarding growth, then add WAL/head/compaction peak and require at least 30% free. Confirm current TrueNAS dataset availability/reservations and CSI allocation at cutover. Measure iSCSI fsync latency, detach/fencing and failure behavior with a disposable test PVC. Until all pass, neither 200Gi nor a retention cap is approved.

Retention activation is staged. Set a 30d target and `retentionSize` at no more than 70% of measured destination capacity after the capacity proof. The cap can delete history before 30d: activate an early-deletion alert and explicitly report if measured projected data does not fit. Do not silently substitute time-only retention or claim 30d availability without proof.

## Ordered migration protocol (operator worksheet; not automated)

1. Run `preflight-measure.sh` with the live read-only access. Export `PROM_CR`, `PROM_STS`, `PROM_POD`, `PROM_CONTAINER`, `PROM_PVC` and `TSDB_DIR` from the observed runtime inventory. The helper requires Python 3.9+, kubectl exec and pod-proxy RBAC; it checks controller UIDs, PV claim UID/Retain, the selected container's deepest mount and actual process TSDB path. It reads logical file lengths and block time bounds using BusyBox-compatible commands, and queries the selected pod via the authenticated Kubernetes API. Running-TSDB measurements are approximate, can race compaction, and must be repeated. Confirm Argo Application identity, sync status, rendered controller, immutable claim template and all other possible writers/attachments separately. If any identity or access is unavailable, stop.
2. Approve capacity and iSCSI fencing gates. Preserve the old NFS PV (`prometheus-pv`, Retain), all old Prometheus copies, old SSD/flash MinIO data and snapshots, and candidate unattached zvols. No deletion or reuse of these assets.
3. Pause `in-cluster-prometheus` reconciliation and verify no operation is active. Prevent controller recreation using the verified owner/controller path. Stop the Prometheus CR through its verified identity, then prove all writer pods terminated and no pod, node, mount, attachment or external process can write either TSDB. A `queries.active` file is not evidence of an active writer and its absence is not evidence of quiescence. Never remove it as a guard.
4. Copy the observed TSDB directory read-only to the new volume with a reviewed one-off copy method. Do not use the former draft Job: its guessed source PVC/path and `queries.active` check were invalid. Verify logical byte bounds, every block's `meta.json` min/max, block IDs, checksums/content and WAL state. Delete copy pods/job before detaching either volume. Confirm CSI detach/fencing.
5. Capture and review PV/PVC names, UIDs, `claimRef` UIDs and reclaim policies. The Stage A claim owns its dynamically provisioned PV; it cannot simultaneously bind the final claim. With writer and reconciliation stopped, delete the staging claim only after confirming the destination PV is Retain and the copy pod is gone. Observe the PV become Released, clear only the stale `claimRef` under an explicitly reviewed recovery procedure, and bind the final claim to that exact PV. Do not apply a rendered Kustomization containing both mutually exclusive claims.
6. Handle the StatefulSet's immutable `volumeClaimTemplates` deliberately: confirm the Prometheus Operator's resulting StatefulSet and claim behavior from the pinned version and live objects. Keep the writer stopped; do not force-edit immutable template fields or let Argo/Operator recreate the old claim. Apply a reviewed cutover source change, reconcile only after exact PVC/PV binding is verified, then start exactly one writer.
7. Validate readiness, oldest historical query, ingestion, WAL replay, capacity and alerts. Record evidence. Rollback uses the same serialized process: stop writer, delete final claim after verifying Retain, release and clear the new PV claimRef, bind the original preserved NFS PV to the verified original claim identity, restore original storage source, and start one writer. Never let the NFS PV and copied iSCSI PV be writable simultaneously. Test this rebinding sequence on disposable copies first.

`stage-b-cutover-pvc.yaml` and `stage-b-rollback-pvc.yaml` are non-rendered worksheets with deliberately invalid tokens. They are not safe to apply until each token is replaced from recorded live inventory and a separate review confirms PV claimRef lifecycle. Stage A is only the new claim, no copy Job.

## Stage C: OTLP and remote write

`stage-c-receiver-activation.yaml` is executable Helm values, but inert unless explicitly passed to a chart render/deployment. It only configures receivers, bounded exemplar storage (100,000 entries), resource promotion and the 1h out-of-order window. It does not change storage or retention: those require the separately completed Stage B worksheet and measured size cap. Before activation, verify VFO-63's private write route, NetworkPolicies, authorized Tailscale access and Grafana HTTPS on LAN and Tailscale; confirm no public path. Coordinate Alloy gateway `alloy-otlp-gateway.alloy.svc:4317/4318`, selector `app.kubernetes.io/name=alloy`, `app.kubernetes.io/instance=alloy-otlp-gateway` with VFO-68. Require cumulative temporality, one owner per source, deliberate promoted labels, bounded queues and replay comfortably below 1h including queue residence/retries/clock skew. Prometheus 3.1.0 returns **HTTP 500 `too old sample`** for samples outside its window; finite exporter retry expiry is required to avoid prolonged retry of a permanently rejected batch. Prometheus 3.1 supports these fields via operator 0.79.2; the actual Operator-generated config remains a live check.

## Grafana and alerts

This source change leaves Grafana's existing 10Gi NFS claim, DB, WAL and encryption environment untouched. Before any later Grafana storage work, inventory actual pod volume, config/env references and secret identities; preserve SQLite consistently after stopping Grafana and verify login, dashboards and data-source UIDs. Do not assume the chart admin Secret contains `GF_SECURITY_SECRET_KEY`.

Capacity and history alert rules are still required before Stage B activation (coordinate VFO-76); this draft does not contain them. Test actual PVC metric labels, absent-series behavior, threshold crossings, early-history warmup, and pinned Prometheus metric types. Do not infer two writers from WAL corruption or assume a fixed compaction percentage always suffices. Prometheus 3.1.0 exposes WAL fsync duration as a **summary**, so histogram quantiles over a nonexistent `_bucket` series are invalid.

## Reproducible local validation

Supply a local chart archive and the desired executable paths; the script does not download tools/charts or contact the lab. Python requires PyYAML and jsonschema. Rendering occurs in a temporary directory, with the supplied chart preloaded and the remote chart URL removed there.

```bash
CHART_TGZ=/path/to/kube-prometheus-stack-68.4.5.tgz \
KUSTOMIZE=/path/to/kustomize HELM=/path/to/helm \
PROMTOOL=/path/to/promtool \
PROMETHEUS_BINARY=/path/to/prometheus-3.1.0 \
bash k8s/apps/platform/prometheus/tests/verify.sh
```

The check compares active/staged Kustomize output, validates Prometheus CRs against the pinned chart CRD, verifies Grafana Deployment/PVC/LAN Ingress preservation and runs `promtool check config` on the native fixture mapped from the rendered CR. With `PROMETHEUS_BINARY`, a disposable loopback process verifies cumulative counter/rate, histogram buckets/count/sum, promoted labels, exemplar trace IDs, duplicate replay, accepted out-of-order samples, too-old rejection and WAL replay after restart. The optional binary must be 3.1.0. No Operator, remote-write producer, private ingress, live database copy, CSI operation, NAS or production Secret is involved. End-to-end gateway/remote-write and storage acceptance remain open.

## Open acceptance gates

Live Kubernetes/Argo identity and capacity inventory; repeated logical growth; 30-day projection; measured iSCSI latency/fsync/fencing; safe Retain rebinding and rollback rehearsal; Grafana DB/key/UID inventory; VFO-63 private access evidence; VFO-68 OTLP contract and functional fixtures. No live acceptance is claimed by this draft.
