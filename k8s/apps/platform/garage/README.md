# Garage

Single-instance Garage S3 object store for the observability stack (VFO-64). It backs Loki
chunks/ruler, Tempo blocks and the LLM payload bucket. This is **not** HA: the TrueNAS
iSCSI backend is a deliberate shared failure dependency, agreed in VFO-12.

This component is a platform component in the management cluster and is **staged**: it is
not yet registered with Argo CD discovery. See "Activation" below.

## Pinned versions

- Helm chart: `garage 0.10.7` from the official repo `https://garagehq.deuxfleurs.fr/_helm`
  (also published as OCI `oci://git.deuxfleurs.fr/deuxfleurs/charts/garage`).
- Garage image: `dxflrs/amd64_garage:v2.6.0` (chart appVersion; Garage v1.x is EoL).
- Bootstrap Job image: `python:3.13-slim` (stdlib only; no third-party dependencies).
- Verified against the Garage v2.6.0 admin API v2 OpenAPI schema and the v2.6.0 S3
  compatibility matrix.

## Layout

```text
base/                     namespace + ExternalSecrets (no values in Git)
overlays/management/      Helm release values + idempotent bootstrap Job
registration/             Argo CD ApplicationSet patch (NOT applied yet)
tests/                    offline manifest/signer checks (no cluster needed)
```

Render from the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/garage/overlays/management
```

## Architecture decisions

- Single node via the chart's `garage.singleNode: true`: StatefulSet replica 1,
  `garage server --single-node`, `replication_factor = 1`.
- Metadata and data on separate PVCs (`meta-garage-0`, `data-garage-0`) from the
  `truenas-iscsi` StorageClass (democratic-csi, ext4, `reclaimPolicy: Retain`).
- `dbEngine: sqlite` — durability-first metadata engine; on one iSCSI zvol behind a
  shared NAS, surviving unclean detach beats lmdb throughput.
- `consistency_mode: consistent` — read-after-write, required by Loki/Tempo.
- `metadata_auto_snapshot_interval: 1h` — in-volume metadata snapshots for recovery.
- S3 region `us-east-1` to match the existing pinned Loki values and the default of the
  minio-go/AWS SDK clients used by Loki, Tempo and aws-cli.
- Path-style S3 (`s3ForcePathStyle: true` in clients). vhost-style is not used; the
  `root_domain` values in `values.yaml` are inert placeholders.
- No ingress and no public buckets. Private HTTPS is terminated by the VFO-63 private
  proxy; Garage itself only serves plaintext HTTP on the pod network.
- Node identity: Garage writes its node ID into the meta volume on first start. With the
  Retain PV the identity, cluster layout, keys and bucket metadata all persist across
  pod restarts, reschedules and node moves. `--single-node` refuses to start against a
  pre-existing multi-node layout, which is the desired guard here.

## Buckets and credentials

Buckets are created as global aliases; every bucket is private (website access off).

| Bucket         | Purpose                    | Key (Secret name)             | Permissions |
|----------------|----------------------------|-------------------------------|-------------|
| `loki-chunks`  | Loki chunk objects         | `garage-key-loki`             | read, write |
| `loki-ruler`   | Loki ruler (pinned chart)  | `garage-key-loki`             | read, write |
| `tempo-blocks` | Tempo block/compact store  | `garage-key-tempo`            | read, write |
| `llm-payloads` | Full redacted LLM payloads | `garage-key-payloads`         | read, write |
| `llm-payloads` | Payload retrieval UI       | `garage-key-payloads-reader`  | read only   |

No key has `owner` or global `createBucket` rights beyond what the table shows. There is
no default or public bucket.

### Secret contracts (1Password, via External Secrets)

The ExternalSecrets in `base/external-secrets.yaml` reference these 1Password items.
They must be created by the operator before activation (VFO-63 owns the secrets
foundation). Values are never stored in Git.

| 1Password item             | Fields            | Consumed as                    |
|----------------------------|-------------------|--------------------------------|
| `garage-rpc`               | password → RPC secret (64 hex chars, e.g. `openssl rand -hex 32`) | `garage-rpc-secret/rpcSecret` |
| `garage-admin-token`       | password → scoped admin API token | `garage-admin-token/adminToken` |
| `garage-key-loki`          | username → access key ID, password → secret access key | `garage-key-loki` |
| `garage-key-tempo`         | same shape        | `garage-key-tempo`             |
| `garage-key-payloads`      | same shape        | `garage-key-payloads`          |
| `garage-key-payloads-reader` | same shape      | `garage-key-payloads-reader`   |

S3 key pairs are generated once outside the cluster (for example `openssl rand -hex 32`
for the secret and a `GK`-prefixed 24-hex ID) and imported idempotently by the bootstrap
Job through the admin API `ImportKey` call. Rotation = update 1Password, re-run bootstrap
with the new pair, then revoke the old key (`garage key delete` / admin `DeleteKey`).

The admin token must be created once against the running node
(`garage admin-token create --scope ListBuckets,GetBucketInfo,ListKeys,GetKeyInfo,CreateBucket,CreateKey,ImportKey,AllowBucketKey,DenyBucketKey garage-bootstrap`)
and stored in 1Password. This is a live provisioning step (gate G4).

## Bootstrap idempotency

`overlays/management/bootstrap.py` (mounted into the `garage-bootstrap` Job) reads
current state first and applies only deltas:

1. waits for admin API `/health`;
2. creates missing buckets (`GetBucketInfo` → `CreateBucket`);
3. imports missing keys (`ListKeys` → `ImportKey` with the pre-generated pair);
4. grants missing bucket permissions (`GetBucketInfo` → `AllowBucketKey`);
5. applies and verifies the payload lifecycle rule through the S3 API
   (`PutBucketLifecycleConfiguration`, SigV4, path-style).

Re-running is a no-op. The Job carries `argocd.argoproj.io/sync-options: Replace=true`
because Job templates are immutable.

## Retention and lifecycle

- `llm-payloads`: S3 lifecycle rule `payload-expiry` — `Expiration: 7 days` plus
  `AbortIncompleteMultipartUpload: 1 day`. This is the only bucket with a generic TTL.
- `loki-*` and `tempo-blocks`: **no bucket lifecycle.** Loki owns 14-day deletion via
  its compactor; Tempo owns 7-day block deletion. An earlier generic TTL would silently
  shorten agreed retention (VFO-12 rule).
- Garage expiration is asynchronous. The payload reader (VFO-73) must enforce the 7-day
  access cutoff server-side even when physical deletion is still pending, and must not
  copy expiring payloads into long-lived backups.
- Garage lifecycle support is partial by design: only `Expiration` (without
  `ExpiredObjectDeleteMarker`) and `AbortIncompleteMultipartUpload` are accepted, and
  prefixes must be inside `Filter`. The bootstrap XML respects this; the offline test
  enforces it.
- Admin API `CleanupIncompleteUploads {bucketId, olderThanSecs}` is the manual recovery
  tool if the lifecycle engine ever lags.

## S3 compatibility (measured against the v2.6.0 matrix, not assumed)

Supported and relied on: SigV4, path-style and vhost-style URLs, PUT/GET/HEAD/DELETE
object, range GETs, ListObjects/V2, DeleteObjects, full multipart (create/upload/
list/complete/abort), presigned URLs, SSE-C, bucket lifecycle (subset above).

**Not available — do not build on it:** bucket versioning, bucket policies/ACLs
(Garage uses per-key per-bucket grants instead), SSE-S3/SSE-KMS, bucket tagging,
notifications, object locking, cross-cluster replication API, Select.

### At-rest protection (honest statement)

Garage 2.6.0 does **not** encrypt objects at rest by itself and has no SSE-S3/SSE-KMS.
Options, in order of fit for this lab:

1. TrueNAS dataset-level encryption: the democratic-csi iSCSI zvols live under
   `flash/democratic-csi/control-plane/iscsi`. Whether that parent dataset is
   encryption-enabled is **unverified** — gate G5. If it is not, the operator must
   decide between creating an encryption-enabled dataset for the Garage volumes
   (recovery keys then live in the TrueNAS passphrase + 1Password, procedure below) or
   accepting plaintext-at-rest on the NAS with the agreed trust model (home LAN, single
   admin).
2. SSE-C is implemented by Garage but the pinned Loki and Tempo object-store clients do
   not send SSE-C headers, so it is not applicable to the backend buckets.
3. Client-side encryption is available to the payload writer (VFO-73) if redaction plus
   private access is judged insufficient; that is a VFO-73 decision, not a Garage one.

No claim of AWS-style encryption is made anywhere in this component.

## Monitoring

- `ServiceMonitor` (chart-rendered) scrapes `/metrics` on the admin port 3903 every 30s;
  the management Prometheus selects all ServiceMonitors.
- `/health` on 3903 is the pod liveness/readiness probe (quorum check; trivially healthy
  at RF1, so also alert on the pod and PVC conditions).
- Metrics exposed by Garage include S3 request/error counters and duration
  (`api_s3_request_counter`, `api_s3_error_counter`, `api_s3_request_duration`), table
  and replication queue state, and per-node disk statistics. Exact series names must be
  recorded from the live `/metrics` output during gate G6 before dashboards/alerts are
  written (VFO-75/76); do not guess them.
- Capacity: `GetClusterStatistics` (admin API) and the disk metrics are the sources for
  the "full disk" alert. At RF1, data volume full = write outage.

## Failure model and recovery (not HA)

- TrueNAS or the iSCSI portal down → Garage unavailable; Loki/Tempo/payload writers
  buffer or drop per their own contracts. Accepted in VFO-12.
- Pod restart/reschedule: kubelet detaches/attaches the iSCSI zvol; node ID, layout,
  keys, buckets and objects survive. Verify with the live checklist below.
- Meta volume corruption: stop Garage (scale StatefulSet to 0), restore the newest
  `metadata_auto_snapshot` file over the meta DB inside the meta volume, start again.
- Data volume loss at RF1: objects are unrecoverable (no second copy). Restore is
  "recreate empty store; telemetry regrows; payloads are disposable per VFO-12".
- Full rebuild after total loss: fresh PVCs, Garage re-initializes with the same
  `garage-rpc` secret; re-run the bootstrap Job to recreate buckets/keys/grants from
  1Password. Object data is not restored by this component.
- Preserve unrelated storage: this component never touches PVs outside the `garage`
  namespace and must not be synced with pruning against other namespaces.

## Configuration contracts (coordination, not assumptions)

- **VFO-62 (inventory/capacity):** must deliver measured TrueNAS free space, iSCSI
  latency and the final `persistence.meta.size` / `persistence.data.size` values.
  Current values are planning-envelope placeholders marked `DEPLOYMENT GATE`.
- **VFO-63 (access/secrets/proxy):** must deliver (a) the 1Password items above,
  (b) a private HTTPS reverse proxy in front of `garage.garage.svc:3900` that preserves
  the `Host` and `Authorization` headers, allows `PUT/GET/HEAD/DELETE/POST`, permits
  request bodies of at least 5 GiB (multipart parts), and never exposes port 3903,
  (c) Tailscale ACLs/NetworkPolicies keeping 3900/3903 private.
- **VFO-66 (Loki):** endpoint contract `http://garage.garage.svc:3900` (in-cluster) or
  the VFO-63 HTTPS URL, `s3ForcePathStyle: true`, `region: us-east-1`,
  buckets `loki-chunks`/`loki-ruler`, credentials from Secret `garage-key-loki`
  (keys `accessKeyId`/`secretAccessKey`, same shape as the current `loki-minio-secret`).
- **VFO-67 (Tempo):** same endpoint/region/path-style contract, bucket
  `tempo-blocks`, Secret `garage-key-tempo`.
- **VFO-73 (payloads):** writer Secret `garage-key-payloads`, read-only retrieval
  Secret `garage-key-payloads-reader`; server-side 7-day cutoff required because Garage
  expiration is asynchronous; never mint presigned URLs that outlive 7 days.

## Deployment gates (all must pass before activation)

- G1 (VFO-62): measured capacity recorded; placeholder PVC sizes replaced; TrueNAS free
  space and iSCSI latency verified. A PVC request reserves nothing on the NAS.
- G2: confirm no historical MinIO/Loki object data needs preserving before any volume
  is created or reused (VFO-12 warning).
- G3 (VFO-63): all six 1Password items exist; ESO `ClusterSecretStore 1password` healthy
  in the management cluster; ExternalSecrets report `Ready`.
- G4: admin token created and stored (procedure in "Secret contracts").
- G5: at-rest protection decision recorded (TrueNAS dataset encryption on/off) and, if
  on, recovery keys escrowed in 1Password with the passphrase rotation procedure.
- G6: live validation checklist below executed and recorded on VFO-64.
- G7: VFO-63 private HTTPS endpoint live and used by off-cluster clients before any
  payload reader is exposed.

## Activation (staged; do not run until gates pass)

Apply the prepared JSON6902 patch to the management ApplicationSet, which adds the
overlay to the explicit directory list:

```sh
kubectl patch applicationset apps-control-plane -n argocd --type json \
  --patch-file k8s/apps/platform/garage/registration/applicationset-garage.patch.json
```

This creates the `<control-plane-cluster>-garage` Application (generator matches clusters
labelled `type: control-plane`).
Review the rendered diff and keep pruning scoped to the `garage` namespace.

## Validation

### Offline (disposable, runs anywhere)

```sh
python3 k8s/apps/platform/garage/tests/check-garage.py
```

Validates: manifest parsing, ExternalSecret hygiene (no literal values), pinned chart
and image, single-node/RF1/region/storage-class settings, bucket+key plan (reader is
read-only, no owner grants), lifecycle XML against the Garage-supported subset, SigV4
signer determinism/golden signatures/canonical query sorting, Job security hygiene, and
that the component is still unregistered in Argo discovery. These tests do **not** prove
live Garage behaviour.

### Live (gate G6 — requires the deployed instance; never against unrelated storage)

Use disposable objects only; prefix everything with `garage-vfo64-`.

1. Path-style CRUD with the pinned clients:
   `aws --endpoint-url <S3_URL> --region us-east-1 s3 cp` PUT, `s3api head-object`,
   `s3api get-object --range bytes=0-99`, `s3api list-objects-v2`, `s3api delete-object`.
2. Multipart: `aws s3api create-multipart-upload` / `upload-part` (>=2 parts) /
   `list-parts` / `complete-multipart-upload`; then an abandoned upload must disappear
   after the abort rule.
3. Cross-bucket denial: `garage-key-payloads-reader` must get 403 on `loki-chunks` and
   on any write to `llm-payloads`.
4. Persistence: record checksums of test objects, `kubectl delete pod garage-0`,
   reschedule to another node with a safe iSCSI detach/attach, re-verify checksums,
   keys, bucket list and node ID (`garage status` shows the same node ID).
5. Lifecycle: upload a test object, confirm it is gone (and denied) after the 7-day
   rule window (or temporarily verify rule acceptance via
   `s3api get-bucket-lifecycle-configuration` and monitor eventual deletion).
6. Full-disk behavior: fill the data volume with disposable objects until Garage
   rejects writes; confirm Loki/Tempo writers degrade per their contracts and the
   capacity alert fires; clean up.
7. Client proof: Loki and Tempo must ingest/query end-to-end against these buckets
   (executed in VFO-66/VFO-67; results recorded here).

## Out of scope

Prometheus/Loki/Tempo component changes, private ingress/proxy code, secret rotation
runbooks, and any live provisioning are owned by VFO-62/63/65/66/67/73.
