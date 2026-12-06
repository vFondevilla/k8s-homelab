# Loki Garage cutover

The active management overlay composes the Garage chart and uses the fresh
`garage-wal-loki-0` iSCSI claim. Before scaling the old StatefulSet, both PVC
retention settings were set to Retain and the old PVC controller reference
was confirmed absent. The stopped controller was recreated with the new claim
template. Both PVs have Retain policy. Keep `storage-loki-0`, the MinIO
credential and the old datasets for an isolated historical restore.
[Management acceptance record](../../observability-preflight/README.md)

## Runtime contract

- Keep the Application `in-cluster-loki`, namespace `loki`, Helm release
  `loki`, StatefulSet `loki`, and service `loki.loki.svc:3100`.
- Keep the current single-binary Loki chart `6.55.0` / Loki `3.6.7`, one
  replica, schema v13/TSDB, RF1, and a persistent local WAL/cache claim (the management overlay mounts `garage-wal-loki-0`). The staged claim requests 10Gi on `truenas-iscsi` (ext4, Retain), a
  provisional size pending the VFO-62 capacity and performance gates.
- Garage S3 is `http://garage.garage.svc:3900`, region `us-east-1`, path-style.
  Loki writes chunks/index objects to `loki-chunks`; ruler rules and compactor
  delete-request state use `loki-ruler`. Neither bucket may have a lifecycle
  expiry rule. Loki's compactor owns the 336h retention policy.
- The Garage-created runtime key is supplied through the `loki` namespace
  ExternalSecret `garage-key-loki`: 1Password item fields `username` and
  `password` map to Kubernetes keys `accessKeyId` and `secretAccessKey`. The
  runtime key is not the Garage owner/bootstrap key. Never copy credentials
  between namespaces or commit credential values.
- Keep the native push endpoint and service contract. OTLP/HTTP logs use
  `/otlp/v1/logs` (Alloy's future gateway contract:
  `alloy-otlp-gateway.alloy.svc:4318`). The resource index-label allowlist is
  `service.name`, `deployment.environment.name`, `k8s.cluster.name`, and
  `k8s.namespace.name`. Other resource attributes, including instance, trace,
  request, and payload identifiers, remain structured metadata or are omitted
  by Loki's OTLP defaults; they are not index labels. Do not send LLM content
  bodies to Loki as a second archive. Promtail remains in place until VFO-69.

## Before any activation or cutover

1. Complete VFO-62 live inventory. Verify the actual Argo Application,
   StatefulSet/pod, PVC/PV, storage class, reclaim policy, current Loki schema,
   MinIO object inventory, and runtime metrics. Confirm the Garage VFO-64
   service, buckets, key, S3 signing/path-style behavior, and no bucket lifecycle
   expiration. Confirm VFO-63 access controls. Verify the 1Password item and
   ESO target in-cluster without printing credential values.
2. Measure current log bytes/rate, Loki CPU/memory, WAL/cache pressure, iSCSI
   latency/fsync behavior and fencing, node resources, and volume capacity.
   The proposed 10Gi local volume and resource/ingestion limits are provisional;
   approve or revise them from measured data. Confirm the PV is `Retain` and
   that the existing `storage-loki-0` claim remains bound.
3. Inventory the current MinIO chunks, TSDB indexes, ruler state, and WAL before
   touching any endpoint or PVC. MinIO is reported stopped and its old files
   remain on `SSD/minio_data` and `flash/minio_data` with snapshots. Those raw
   files are not portable S3 objects; an endpoint swap does not make old
   queries work against Garage. Keep both data sets and snapshots unchanged.
4. Choose and rehearse a historical-access path before migration. Preferred
   safe options are to restore a copy of the old MinIO service and its logical
   buckets in an isolated legacy Loki, or to run a separately verified S3
   object-level copy that preserves exact object keys and metadata. Do not
   mount raw MinIO directories as Garage data or point the new Loki at an empty
   Garage bucket and claim historical access. Validate exact-time queries and
   trace-ID search against the old store. If no tested path is available, record
   the historical-query gap and do not cut over.
5. Record a rollback plan with the actual Argo revision, old endpoint and
   credentials source, schema, Garage bucket/key identities, PV/PVC/PV reclaim
   data, and a tested way to restore the prior workload. Keep the old WAL/PVC/PV
   and MinIO datasets/snapshots intact through acceptance. Require an explicit
   operator gate before registering the new overlay in
   `k8s/argocd/applicationsets/management/apps-control-plane.yaml`.

## Retention and monitoring acceptance

The staged limit is 336h. Loki's minimum valid retention period is 24h; the
compactor must also complete its scan/deletion cycle and propagation delay.
Backdated synthetic records in an isolated bucket can test deletion mechanics
without waiting a full day, once the corresponding index/chunk objects have
been shipped and the compactor has processed them. That mechanism test is not
a 14-day elapsed-retention proof; production acceptance still needs an observed
full retention window plus compactor propagation. Do not shorten
the production policy or claim a 14-day proof from a brief fixture run.

After activation, confirm Prometheus scrapes Loki `/metrics` and review actual
series for request/ingestion failures, rejected or too-old samples, discarded
lines, WAL size/replay/failures, compactor runs/failures/retention-marked
objects, and S3 request/error/latency metrics. Metric names can change by Loki
version; identify them from the running `3.6.7` endpoint and add alerts through
VFO-76 rather than copying unverified names. A passing ServiceMonitor render is
not proof that Prometheus is scraping it.

## Source validation performed

Run the reproducible chart render and contract check from the repository root:

```sh
KUSTOMIZE=/path/to/kustomize HELM=/path/to/helm \
  k8s/apps/platform/loki/tests/render-management-garage.sh
```

The render helper uses a temporary copy and removes its chart cache afterward.
Set `CHART_TGZ` to a local `loki-6.55.0.tgz` for an offline render; otherwise Helm
downloads the pinned chart into that temporary copy. It honors the supplied
`HELM` executable and does not change repository files. `RENDER_OUTPUT` optionally
copies the checked manifest to a chosen path for the integration fixture.

`tests/integration-loki-garage.py` consumes the rendered ConfigMap and adapts
only service DNS, local filesystem paths, ports, and single-process ring
advertising for a loopback disposable Garage/Loki run. It leaves storage type,
bucket names, named delete store, schema, retention, labels, and OTLP policy
unchanged. With Python `boto3` and `PyYAML` installed, run:

```sh
KUSTOMIZE=/path/to/kustomize HELM=/path/to/helm \
  RENDER_OUTPUT=/tmp/loki-garage-render.yaml \
  k8s/apps/platform/loki/tests/render-management-garage.sh
CHECK_WAL=1 CHECK_RETENTION=1 \
LOKI_BINARY=/path/to/loki GARAGE_BINARY=/path/to/garage \
  RENDERED_MANIFEST=/tmp/loki-garage-render.yaml \
  python3 k8s/apps/platform/loki/tests/integration-loki-garage.py
```

The test verifies native push, original timestamps/content, OTLP resource
metadata, allowed index labels, structured-metadata trace lookup, rejection of
a too-old sample and an increase in its specific discard counter, a Loki
restart, Garage object writes, and selected request/WAL/compactor/S3 metric
families. It requires the pinned Loki 3.6.7 and Garage 2.6.0 binaries.

`CHECK_WAL=1` additionally uses a separate empty bucket and local WAL. It requires
observed WAL growth and an empty bucket before SIGKILL, then checks the exact
accepted record after restart. A graceful restart alone does not establish this.

`CHECK_RETENTION=1` adds a 15-day-old synthetic record in the disposable store.
Only the fixture's allowed ingestion age and compactor timing change; the
rendered 336h retention period remains intact. Retention is disabled during
staging so the test can first prove Garage retrieval from a fresh process with
an empty WAL/cache. It then enables retention, requires the expired chunk object
to disappear from S3, and uses another fresh reader to confirm the expired
record is gone while the unexpired control remains queryable. S3 deletion does
not establish disk-sector erasure or Garage garbage-collection completion.

These fixtures do not prove a full 14-day elapsed production retention window,
live Prometheus scraping, production iSCSI behavior, or historical MinIO data
availability. All of those remain live acceptance gates.
