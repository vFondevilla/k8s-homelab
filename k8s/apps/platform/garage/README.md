# Garage

Single-instance Garage S3 object store for the observability stack (VFO-64). It backs Loki
chunks/ruler, Tempo blocks and the LLM payload bucket. This is **not** HA: the TrueNAS
iSCSI backend is a deliberate shared failure dependency, agreed in VFO-12.

The management ApplicationSet registers this component. Loki and Tempo use its
cluster-private S3 endpoint. [Management acceptance record](../observability-preflight/README.md)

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
registration/             Original management registration patch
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
- Automatic metadata snapshots are disabled for the initial rollout: small object
  bodies can be stored inline in the metadata database. Both PVCs still persist
  ordinary pod restarts; corruption or volume loss may require an empty rebuild.
- S3 region `us-east-1` to match the existing pinned Loki values and the default of the
  minio-go/AWS SDK clients used by Loki, Tempo and aws-cli.
- Path-style S3 (`s3ForcePathStyle: true` in clients). vhost-style is not used; the
  `root_domain` values in `values.yaml` are inert placeholders.
- No ingress and no public buckets. In-cluster S3 is
  `garage.garage.svc:3900` (plaintext HTTP). The chart also creates private ClusterIP
  service port 3902 for the Garage web endpoint; do not route it externally. The admin
  API, `/health` and `/metrics` use `garage-admin.garage.svc:3903` (plaintext HTTP,
  cluster-private, bearer-token authenticated for admin operations, never proxied
  outside the cluster). RPC listens on pod port 3901. Private HTTPS for S3 is
  coordinated with VFO-63, must preserve Host and Authorization for SigV4, and must
  route only S3 port 3900.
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
| `llm-payloads` | Hermes tool writer (VFO-74, off-cluster VM via the VFO-73 signed-S3 write proxy) | `garage-key-hermes-tool-payloads` | write only |
| `llm-payloads` | Bootstrap lifecycle only   | `garage-key-lifecycle`        | owner       |

Only the separate bootstrap lifecycle key has bucket owner permission; it is not mounted
in any runtime writer or reader. No key has global `createBucket` rights. There is no
default or public bucket.

### Secret contracts (1Password, via External Secrets)

The ExternalSecrets in `base/external-secrets.yaml` reference these 1Password items.
They must be created by the operator before activation (VFO-63 owns the secrets
foundation). ExternalSecrets and target Secrets are in namespace `garage`; the
`1password` ClusterSecretStore is cluster-scoped. No Secret is read across namespaces.
Values are never stored in Git.

| 1Password item             | Fields            | Consumed as                    |
|----------------------------|-------------------|--------------------------------|
| `garage-rpc`               | password → RPC secret (64 hex chars, e.g. `openssl rand -hex 32`) | `garage-rpc-secret/rpcSecret` |
| `garage-root-admin-token`  | password → Garage root admin bearer token | `garage-root-admin-token/adminToken` (Garage process) |
| `garage-admin-token`       | password → scoped bootstrap admin API token | `garage-admin-token/adminToken` (bootstrap Job) |
| `garage-key-loki`          | username → access key ID, password → secret access key | `garage-key-loki` |
| `garage-key-tempo`         | same shape        | `garage-key-tempo`             |
| `garage-key-payloads`      | same shape        | `garage-key-payloads`          |
| `garage-key-payloads-reader` | same shape      | `garage-key-payloads-reader`   |
| `garage-key-hermes-tool-payloads` | same shape | `garage-key-hermes-tool-payloads` (bootstrap verification; runtime copy is namespace-local in `llm-payloads` for the VFO-74 protected handoff) |
| `garage-key-lifecycle` | same shape | `garage-key-lifecycle` (bootstrap only; owner on `llm-payloads`) |

Keys must be created by Garage itself. `ImportKey` is reserved for migration/restore and
must not be used to invent identifiers. First boot is staged: (1) create the `garage-rpc`
and `garage-root-admin-token` items in 1Password; (2) deploy Garage and wait for its
health endpoint; (3) create the scoped bootstrap admin token with the command below and
store it as `garage-admin-token`; (4) create each named S3 key using
`garage key create <name>` against the running node; (5) copy the returned ID and
one-time secret directly into the matching 1Password item's `username` and `password`
fields using a protected operator session; never put output in shell history, CI logs or
Git; (6) let ESO sync the six S3 key items, then run bootstrap. Bootstrap compares the
supplied ID and name with `GetKeyInfo` and then performs a signed bucket-list request
with each read-capable handed-off secret; Garage does not expose a stored secret for
comparison. Invalid or mismatched credentials fail closed.

The bootstrap admin token is a dedicated non-root token scoped to `GetBucketInfo`,
`CreateBucket`, `GetKeyInfo`, `AllowBucketKey` and `DenyBucketKey`; it has no token
management or arbitrary admin access. Create it from Garage's supported CLI and store
the token in 1Password (live setup gate), using
`garage admin-token create --scope GetBucketInfo,CreateBucket,GetKeyInfo,AllowBucketKey,DenyBucketKey garage-bootstrap`.
The root token is injected as `GARAGE_ADMIN_TOKEN` from `garage-root-admin-token`; the
scoped token is mounted only in the bootstrap Job. Never leave Garage's admin API
unauthenticated.
The separate `garage-key-lifecycle` identity
is owner only on `llm-payloads`; it exists solely because Garage v2.6.0 classifies S3
lifecycle read/write as Owner. Runtime payload writer and reader never receive owner.

## Bootstrap idempotency

`overlays/management/bootstrap.py` (mounted into the `garage-bootstrap` Job) reads
current state first and applies only deltas:

1. waits for admin API `/health`;
2. creates missing buckets (`GetBucketInfo` → `CreateBucket`);
3. verifies the named native keys and exact 1Password handoff (`GetKeyInfo`);
4. reconciles only managed-key permissions across all four buckets, using
   `DenyBucketKey` for excess grants and `AllowBucketKey` for missing grants;
5. applies and verifies the payload lifecycle rule using the dedicated lifecycle
   identity via S3 `Put/GetBucketLifecycleConfiguration`.
6. verifies every supplied secret against Garage using a signed `ListObjectsV2` request.

Repeated runs converge and do not touch unrelated keys. ConfigMap content is hashed
into mounted names, so script/plan changes alter the immutable Job template and
`Force=true,Replace=true` explicitly deletes/recreates this Job on sync;
`Replace=true` alone cannot update an immutable Job template. An explicit application
sync may therefore rerun the convergent bootstrap. Secret data changes do not alter a Job template:
after rotating any key/token, wait for ESO `Ready`, then explicitly delete
`garage-bootstrap` and let Argo recreate it (or use the documented one-shot manual
Job sync). For root-token rotation, also restart StatefulSet `garage` so its environment
reloads the ExternalSecret before proceeding. After consumers have adopted a new S3 key,
explicitly delete the retired key with Garage's CLI; bootstrap never deletes keys it does
not own. A missing or mismatched Garage key stops bootstrap before grants change.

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
The user explicitly accepted plaintext-at-rest on TrueNAS, protected by redaction and
private access. The current CSI parent and zvols report `encrypted=false`; this is an
accepted decision, not a gate to create a new encrypted dataset or escrow a new key.
No claim of AWS-style encryption is made.

SSE-C is implemented by Garage but the pinned Loki and Tempo object-store clients do
   not send SSE-C headers, so it is not applicable to the backend buckets.
Both the metadata and data PVCs can contain payload bytes: Garage stores small objects
inline in its metadata database ([v2.6.0 object representation][inline-objects]).
Snapshots/backups cannot exclude only the payload bucket. For this initial rollout,
exclude **both Garage PVCs** from automatic NAS snapshots, replication and backup
jobs, and keep Garage's automatic metadata snapshots disabled. A seven-day snapshot
TTL is not a seven-day payload TTL: a snapshot taken just before object expiry can
retain the bytes for almost another seven days. Any future backup scheme needs a
content-aware expiry and restore policy before it is enabled. Recheck recursive
TrueNAS snapshot tasks at the actual CSI zvol paths; do not change unrelated datasets.
The VFO-73 reader must enforce the seven-day access cutoff regardless of asynchronous
physical object deletion, including after any approved restore.

## Monitoring

- `ServiceMonitor` (chart-rendered) scrapes `/metrics` on the admin port 3903 every 30s;
  the management Prometheus selects all ServiceMonitors.
- `/health` on 3903 is the pod liveness/readiness probe (quorum check; trivially healthy
  at RF1, so also alert on the pod and PVC conditions).
- Grafana shows Garage health, S3 traffic, errors, request latency, free space on the
  data and metadata volumes, and block I/O and resync activity. Use the S3 operation
  filter to inspect individual calls such as `GetObject` and `PutObject`.
  [Garage S3 dashboard](https://grafana.prod.fondevilla.io/d/garage-s3/garage-s3)
- Capacity: `GetClusterStatistics` (admin API) and the disk metrics are the sources for
  the "full disk" alert. At RF1, data volume full = write outage.

## Failure model and recovery (not HA)

- TrueNAS or the iSCSI portal down → Garage unavailable; Loki/Tempo/payload writers
  buffer or drop per their own contracts. Accepted in VFO-12.
- Pod restart/reschedule: kubelet detaches/attaches the iSCSI zvol; node ID, layout,
  keys, buckets and objects survive. Verify with the live checklist below.
- Metadata corruption: stop Garage and isolate the damaged volume. This rollout
  creates no automatic metadata backup because it can contain inline payloads.
  Rebuild an empty store using the full-rebuild procedure below unless a separately
  approved, consistent and retention-compliant recovery copy exists. Do not copy a
  database snapshot blindly over a running instance.
- Data volume loss at RF1: objects are unrecoverable (no second copy). Restore is
  "recreate empty store; telemetry regrows; payloads are disposable per VFO-12".
- Full rebuild after total loss: fresh PVCs, Garage re-initializes with the same
  `garage-rpc` and root admin secrets. Create new Garage-native S3 keys and update their
  1Password items through the protected handoff, create a new scoped bootstrap token,
  then run bootstrap. Do not use `ImportKey` to recreate old identifiers. Object data is
  not restored by this component.
- Preserve unrelated storage: this component never touches PVs outside the `garage`
  namespace and must not be synced with pruning against other namespaces.

## Configuration contracts (coordination, not assumptions)

- **VFO-62 (inventory/capacity):** must deliver measured TrueNAS free space, iSCSI
  latency and the final `persistence.meta.size` / `persistence.data.size` values.
  Current values are planning-envelope placeholders marked `DEPLOYMENT GATE`.
- **VFO-63 (access/secrets/proxy):** must deliver (a) the 1Password items above,
  (b) a private HTTPS reverse proxy in front of `garage.garage.svc:3900` that preserves
  the `Host` and `Authorization` headers, allows required S3 verbs and tested client
  upload sizes, and never exposes port 3903,
  (c) Tailscale ACLs/NetworkPolicies keeping 3900/3903 private.
- **VFO-66 (Loki):** endpoint contract `http://garage.garage.svc:3900` (in-cluster) or
  the VFO-63 HTTPS URL, `s3ForcePathStyle: true`, `region: us-east-1`,
  buckets `loki-chunks`/`loki-ruler`, credentials from Secret `garage-key-loki`
  (keys `accessKeyId`/`secretAccessKey`, same shape as the current `loki-minio-secret`).
- **VFO-67 (Tempo):** same endpoint/region/path-style contract, bucket
  `tempo-blocks`, Secret `garage-key-tempo`.
- **VFO-73 (payloads):** writer Secret `garage-key-payloads`, read-only retrieval
  Secret `garage-key-payloads-reader`, and the write-only Hermes tool-writer key
  `garage-key-hermes-tool-payloads` (delivered to the off-cluster VM through the VFO-74
  protected handoff; in-cluster it is only used by bootstrap verification and the
  namespace-local handoff provisioning in `llm-payloads`). Server-side 7-day cutoff
  required because Garage expiration is asynchronous; never mint presigned URLs that
  outlive 7 days.

## Deployment gates (all must pass before activation)

- G1 (VFO-62): measured capacity recorded; placeholder PVC sizes replaced; TrueNAS free
  space and iSCSI latency verified. A PVC request reserves nothing on the NAS.
- G2: preserve the historical MinIO/Loki datasets and snapshots already found by
  VFO-62; verify new volume identities and never reuse those datasets blindly.
- G3 (VFO-63): all nine 1Password items exist; ESO `ClusterSecretStore 1password` healthy
  in the management cluster; ExternalSecrets report `Ready`.
- G4: admin token created and stored (procedure in "Secret contracts").
- G5: plaintext-at-rest acceptance recorded; both Garage PVCs excluded from automatic
  snapshots/replication/backups and metadata auto-snapshots disabled. Verify the actual
  zvols do not inherit recursive TrueNAS jobs that retain expired payload copies.
- G6: live validation checklist below executed and recorded on VFO-64.
- G7: VFO-63 private HTTPS endpoint live and used by off-cluster clients before any
  payload reader is exposed.

Baseline to preserve while sizing: MinIO is stopped, but `SSD/minio_data` (~4.59 GiB
including snapshots), `flash/minio_data` (~5.01 GiB including snapshots), the old
Prometheus copy and unattached candidate iSCSI zvols remain untouched. The initial
23.15 GiB Prometheus figure includes 18.12 GiB of snapshots and is not an ingestion
rate. Saved TrueNAS values show 3,484,176,842,752 B free in the flash pool (~3.169 TiB)
and 1,627,588,246,336 B available in the CSI parent dataset (~1.480 TiB). Logical
stored-byte rates, CPU/RAM, mounted PV inventory, iSCSI fsync latency and fencing are
unknown. The 10 GiB metadata and 100 GiB data PVC requests in `values.yaml` are clearly
provisional placeholders, not approved capacities. Do not register this overlay until
VFO-62 replaces them with measured sizes and confirms no data migration is needed.

## Management registration

The management ApplicationSet includes the Garage overlay once. Bootstrap
verifies the existing native keys against the ESO records on each run.
Use the secret handoff procedure above when rebuilding a fresh store.

## Validation

### Offline (disposable, runs anywhere)

```sh
python3 k8s/apps/platform/garage/tests/check-garage.py
```

For reproducible disposable integration checks, obtain and verify the pinned
Garage v2.6.0 binary, then run:

```sh
GARAGE_BINARY=/absolute/path/to/garage python3 k8s/apps/platform/garage/tests/integration-garage.py
```

The harness binds only loopback, creates temporary native keys and buckets,
checks fresh/repeated bootstrap and actual reader denials, then removes its
temporary files and process. It never uses the lab's Garage or storage.

Validates: manifest parsing, ExternalSecret hygiene (no literal values), pinned chart
and image, single-node/RF1/region/storage-class settings, bucket+key plan (reader is
read-only, only the bootstrap lifecycle identity has owner), lifecycle XML against the
Garage-supported subset, SigV4 signer determinism/golden signatures, deny-based
permission-drift reconciliation, Job security hygiene, and that the component is still
registered once in management Argo discovery. These tests do **not** prove live Garage behaviour.

### Disposable Garage v2.6.0 integration (performed for this draft)

The official pinned `dxflrs/amd64_garage:v2.6.0` image's static binary was run locally
against temporary directories under `/tmp` (no Kubernetes or TrueNAS mounts). Fresh and
repeated bootstrap passed with Garage-native CLI-created keys; the real Admin API
accepted the scoped token and bucket grants; Garage accepted and returned the payload
lifecycle rule using the dedicated owner key. Permission drift injected through the real
`AllowBucketKey` API was removed through `DenyBucketKey`; an unrelated key was untouched.
Real S3 requests confirmed the payload reader receives 403 for cross-bucket listing and
payload writes. This does not test seven-day physical cleanup or validate CSI/fsync,
fencing, pod rescheduling, actual Loki/Tempo clients, HTTPS proxying, or historical data.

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

[inline-objects]: https://git.deuxfleurs.fr/Deuxfleurs/garage/src/tag/v2.6.0/src/model/s3/object_table.rs
