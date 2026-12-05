# Core OTel storage preflight

The first rollout covers Garage, Tempo, the Alloy OTLP gateway, Prometheus/Loki
storage and receivers, and Grafana correlation. Fleet/device onboarding remains
separate. This application checks a **new dedicated 1 GiB iSCSI PVC** before any
existing database volume is changed.

Argo runs the write hook on `worker01`, removes the completed writer pod, then
runs the readback Job on `node09`. Those are healthy management nodes in the
2026-12-05 inventory. Both jobs run as UID/GID 65534 with `fsGroup: 65534`, no
service-account token, and restricted pod security. They write about 66 MiB and
record 256 synchronous 4 KiB writes. The reader verifies both file sizes and
SHA-256 digests after the node handoff. Its JSON log contains the measured fsync
latencies and available filesystem space.

This verifies provisioning, ordinary detach/attach, unprivileged volume access,
and readback. It does **not** prove power-loss durability, forced-detach fencing,
production throughput, or Prometheus migration correctness. A failed Job blocks
the storage rollout. No existing Prometheus, Loki, MinIO or NAS data is mounted.

The claim is protected from Argo pruning and its StorageClass is `Retain`.
Record its actual PV and zvol identity before cleanup. Remove only this test
claim/volume after the rollout evidence is captured; preserve unrelated datasets.
The writer refuses to overwrite a previous test. For a repeat, use a fresh test
claim and explicitly recreate the Jobs after the earlier pods have terminated.

## Live baseline, 2026-12-05

- Prometheus/Grafana/Alertmanager are running. The Prometheus Application has
  automatic sync disabled and a running operation blocked by node-exporter on
  `node08`. Its Secret and Alertmanager resources are out of sync. Do not
  terminate the operation or change its reconciliation policy without resolving
  the workload and replacement-Secret prerequisites.
- Prometheus still uses a Bound 200 GiB `nfs-csi` claim and ten-day retention.
  Its NFS data must be copied with all writers stopped and retained for rollback.
- Loki's main container is running but unready. The old MinIO Secret and PVC
  remain present; historical MinIO files and snapshots must be preserved.
- Garage, Tempo, OTLP gateway, private telemetry ingress and payload reader have
  no registered Argo Applications yet.
- TrueNAS reports 1,621,599,010,624 bytes available in
  `flash/democratic-csi/control-plane/iscsi`; `truenas-iscsi` is ext4/RWO with
  `Retain`. The configured snapshot task covers `flash/couchdb`; the replication
  task covers `SSD`. Neither currently includes the Garage destination parent.
  Verify the actual new zvol paths again before payload capture starts.
- `10.1.0.11` is a reachable management API/Talos endpoint. The old VIP is
  unreachable from the operator environment. The available Argo account is
  read-only; both repository Talos bundles have CAs different from this node.
  Current Kubernetes deployment credentials are still required for the controlled
  database migration and direct in-cluster acceptance checks.
- The `argocd` and `in-cluster-argocd` root Applications also have automatic
  sync disabled. Merging the ApplicationSet registration alone will not apply
  it. A credential with the required write access is needed to reconcile this
  targeted change; do not enable broad root auto-sync as an access workaround.

Only storage preflight is registered by this change. Register Garage after this
test and its root/RPC ExternalSecrets succeed; create native Garage credentials
before starting dependent backends. Preserve the staged migration sequencing in
the existing Prometheus and Loki runbooks.
