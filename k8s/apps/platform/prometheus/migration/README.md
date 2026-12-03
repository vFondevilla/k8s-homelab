# VFO-65: Prometheus storage migration and private OTLP runbook

Status: **staged, not executed**. Nothing in this directory is referenced by
any Argo Application or ApplicationSet path. Merging this directory does not
migrate anything. Cutover requires the live gates in section 9 to pass and an
explicit operator decision.

Scope: move the central Prometheus TSDB from the Git-configured NFS PV to a
new `truenas-iscsi`/ext4/`Retain` volume, enable the native OTLP/HTTP and
remote-write receivers, set the 30-day retention target with protective
size alerting, and record the Grafana database assessment.

## 1. Verified version facts (checked 2026-12-03 against real artifacts)

Verified by rendering/pulling the pinned chart and running the pinned
Prometheus binary (see `../tests/verify.sh`):

- kube-prometheus-stack `68.4.5` bundles operator appVersion **v0.79.2**,
  default Prometheus image **v3.1.0**, and Grafana chart **8.8.6**
  (app **11.4.1** — identical to the observed live Grafana 11.4.1, so no
  Grafana version change is needed for this work).
- Prometheus **v3.1.0** implements `--web.enable-otlp-receiver` and
  `--web.enable-remote-write-receiver` (verified with the released binary's
  `--help`; it is *not* `--enable-feature=otlp-write-receiver`).
- Operator **v0.79.2** implements `spec.enableOTLPReceiver` →
  `--web.enable-otlp-receiver`, `spec.otlp` →
  `promote_resource_attributes`/`translation_strategy`, and
  `spec.tsdb.outOfOrderTimeWindow` → `out_of_order_time_window`
  (verified against the operator v0.79.2 source and the chart-bundled CRDs).
- Chart `68.4.5` renders `enableRemoteWriteReceiver` and
  `tsdb.outOfOrderTimeWindow` natively. It does **not** render
  `enableOTLPReceiver`/`otlp`; the chart-supported
  `prometheus.prometheusSpec.additionalConfig` pass-through is used instead.
- The 68→94 chart jump (Prometheus 3.16, Grafana app 13.3.2) is **not**
  required for OTLP and is deliberately not bundled with this storage
  migration. It remains a separate compatibility review (VFO-62 gate).

Unresolved compatibility notes:

- `translationStrategy: UnderscoreEscapingWithSuffixes` is rejected by the
  operator if `nameValidationScheme` is ever set to the legacy scheme.
  Prometheus 3.1 defaults to UTF-8 name validation, so the current pin is
  safe; re-check before any Prometheus upgrade.
- Alloy `prometheus.remote_write` is the correct component name for the
  remote-write path used by remote clusters (VFO-68/VFO-70).

## 2. What this PR activates vs. stages

Active in `../overlays/management/values.yaml` (release
`kube-prometheus-stack`, namespace `prom`, Application
`in-cluster-prometheus` unchanged):

- `retention: 30d` (chart default was 10d; the observed ~9–10 days of blocks
  matches the old default).
- `prometheusrule-storage.yaml`: capacity/retention guardrails (section 8).

Storage is **unchanged** (`nfs-csi` volumeClaimTemplate). The Alertmanager
configuration is untouched (VFO-63 owns it via PR39's
`alertmanagerSpec.configSecret: alertmanager-slack-config` /
`useExistingSecret: true` with its own ESO bootstrap and pre-merge Secret
readiness gate; the committed webhook value is not reproduced anywhere in
this PR).

**Deliberately staged, not active:** receiver activation. Per coordination
with PR39 (which removed receiver fields from its active values), VFO-65
owns enabling the OTLP and remote-write receivers only after the VFO-63
private access layer is verified. The activation fragment is
`stage-c-receiver-activation.yaml` (OTLP receiver with deliberate
resource-attribute promotion — `service.name`, `service.namespace`,
`service.instance.id`, `service.version`, `deployment.environment.name`,
`k8s.cluster.name`, `host.name` — plus remote-write receiver and the 1h
out-of-order window). Do not move those fields into active values before the
gate passes; `tests/verify.sh` guards against it.

## 3. Endpoint and ownership contracts

| Path | Endpoint | Owner / notes |
| --- | --- | --- |
| OTLP to the gateway | `alloy-otlp-gateway.alloy.svc` :4317 (gRPC) / :4318 (HTTP), selector `app.kubernetes.io/name=alloy`, `instance=alloy-otlp-gateway` | PR39 gateway contract; senders (VFO-68/VFO-70) target the gateway, never Prometheus directly. |
| OTLP/HTTP metrics gateway→Prometheus (after Stage C) | `http://prometheus-operated.prom.svc.cluster.local:9090/api/v1/otlp/v1/metrics` | The central Alloy gateway is the only sender. |
| Remote-write (remote clusters, after Stage C) | `POST /api/v1/write` on the private reverse proxy (VFO-63), backed by the same Prometheus | Tenant/VPS Alloy collectors (VFO-70) only. |
| Prometheus query/UI | in-cluster `prometheus-operated:9090`; LAN/Tailscale route per VFO-63 | Query/admin never on the public proxy. |

Receiver endpoints do not exist until Stage C runs. Private access hardening
(NetworkPolicies, reverse proxy write-path allowlist, Tailscale ACLs) is
VFO-63's deliverable (PR39); Grafana keeps authenticated HTTPS on LAN and
Tailscale per that coordination.

Rules:

- Exactly one owner per source. Management-cluster metrics keep the existing
  ServiceMonitor/PodMonitor/ScrapeConfig ownership. A source must never
  arrive via both scrape and OTLP/remote-write; the VFO-68 gateway registry
  is the dedupe authority. Validation query after onboarding: series that
  carry both a scrape `job`/`instance` identity and a promoted
  `service_name`+`k8s_cluster_name` pair from the same source indicate a
  duplicate.
- Temporality: collectors must send **cumulative** metrics (VFO-68
  contract). Prometheus 3.1 can convert delta, but the contract forbids
  relying on it initially.
- Out-of-order: the 1h window bounds replay. Collector WAL/queue replay
  retention must stay ≤ 1h or older replayed samples are rejected; this is
  an accepted gap in the single-instance reliability model. Test in section
  7 includes a replay case.
- Exemplars/scrape integrity: existing scrape config, rules and
  `ScrapeConfig` resources are untouched by this PR; exemplars from OTLP are
  accepted as delivered (no relabel drop configured).

## 4. Preflight measurement gates (before any copy)

Run `./preflight-measure.sh` from a machine with cluster access, twice ≥24h
apart, plus the TrueNAS checks. Acceptance requires, as **measured** values
(not the discarded ZFS-accounting projections from the VFO-62 baseline):

1. Logical TSDB bytes (`du -sb` of the NFS dataset / `prometheus_tsdb_storage_blocks_bytes` + WAL) — the 23.15 GiB ZFS `used` figure includes 18.12 GiB of snapshots and is not the copy size.
2. Block `meta.json` min/max sample-time bounds — authoritative retained history.
3. Ingestion rate (`rate(prometheus_tsdb_head_samples_appended_total[1h])`) and active series, projected over 30 days with the agreed source-onboarding multiplier.
4. `fio` 4k randwrite fsync latency + multipath/fencing behavior on a `truenas-iscsi` test PVC from a cluster node (VFO-62 gate 5). Prometheus WAL fsync p99 on the current NFS mount is the comparison baseline (`PrometheusWALFsyncSlow` series).
5. TrueNAS aggregate commitments: CSI parent dataset available bytes, quotas/reservations, and the new zvol's provisioning — recheck at cutover time.
6. Capacity acceptance: measured 30-day footprint + WAL/compaction headroom ≤ 70% of the new 200 Gi volume. If not, resize before Stage B (the SC allows expansion).

Preservation list (never delete during this work): `SSD/minio_data`,
`flash/minio_data`, `SSD/k8s_static_volumes/prometheus`, candidate
unattached iSCSI zvols, `prometheus-pv` (NFS, Retain), `grafana-pv`, and all
`Retain` PVs.

## 5. Stage A — new volume + stopped-writer copy

Preconditions: section 4 passed; Argo auto-sync on `in-cluster-prometheus`
paused for the window; no sync operation active (component README rule).

```sh
# 1. Stop the writer (single writer rule).
kubectl -n argocd patch app in-cluster-prometheus --type merge \
  -p '{"spec":{"syncPolicy":{"automated":null}}}'
kubectl -n prom patch prometheus kube-prometheus-stack \
  --type merge -p '{"spec":{"replicas":0}}'
kubectl -n prom wait pod/prometheus-kube-prometheus-stack-0 --for delete \
  --timeout=5m

# 2. Provision the new volume and verify it is a distinct, attached-elsewhere-free volume.
kubectl apply -f stage-a-new-volume.yaml
kubectl -n prom get pvc prometheus-db-iscsi-new -o wide
NEW_PV=$(kubectl -n prom get pvc prometheus-db-iscsi-new -o jsonpath='{.spec.volumeName}')
kubectl get pv "$NEW_PV" -o yaml   # record: SC truenas-iscsi, ext4, Retain

# 3. Copy. stage-a-new-volume.yaml contains both the PVC and the Job; the
# Job refuses to run if queries.active exists or the destination is non-empty.
kubectl -n prom apply -f stage-a-new-volume.yaml   # PVC already applied: idempotent
kubectl -n prom wait --for=condition=complete job/prometheus-tsdb-copy --timeout=2h
kubectl -n prom logs job/prometheus-tsdb-copy | tee vfo65-copy-record.txt
```

4. Verify the copy: block count and each block's `meta.json` min/max match
   the pre-cutover preflight output; `vfo65-copy-provenance.txt` exists on
   the new volume; byte counts within expected delta.

The old NFS PV keeps the original data untouched throughout (Retain). The
old PVC is **not** deleted until Stage B.

## 6. Stage B — cutover and rollback

Cutover (never two writers; writer stays stopped until the claim is rebound):

```sh
# 1. Point the template at iSCSI for future PVCs: in
#    overlays/management/values.yaml set
#    prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.storageClassName: truenas-iscsi
#    (this PR keeps nfs-csi; the change is part of the cutover commit).

# 2. Delete the old claim (PV data survives: Retain) and pre-bind the StatefulSet claim.
kubectl -n prom delete pvc prometheus-db-prometheus-kube-prometheus-stack-0
sed "s/<NEW_PV_NAME>/$NEW_PV/" stage-b-cutover-pvc.yaml | kubectl apply -f -
# The pre-bound PVC consumes the Stage A volume; delete the Stage A claim so
# the volume has exactly one claim:
kubectl -n prom delete pvc prometheus-db-iscsi-new

# 3. Restart the writer and sync Argo (single sync, no prune surprises).
kubectl -n prom patch prometheus kube-prometheus-stack \
  --type merge -p '{"spec":{"replicas":1}}'
kubectl -n prom get pod prometheus-kube-prometheus-stack-0 -w
# restore Argo auto-sync after the values commit is synced
```

Post-cutover checks (all must pass before closing the window):

- Pod `Running`, volume mounted from the new PV (`kubectl get pod -o jsonpath` volumes section).
- `/-/ready` 200; startup log shows no WAL replay errors.
- Historical query at the oldest `meta.json` bound returns data.
- `prometheus_tsdb_lowest_timestamp_seconds` matches the pre-cutover value.
- New samples arriving (`prometheus_tsdb_head_samples_appended_total` increasing); OTLP fixture from section 7 lands once.
- WAL fsync p99 within the accepted budget and better than the NFS baseline.

Rollback (any failed check):

```sh
# Scale to zero, delete the rebound claim, rebind to the untouched NFS PV.
kubectl -n prom patch prometheus kube-prometheus-stack --type merge -p '{"spec":{"replicas":0}}'
kubectl -n prom delete pvc prometheus-db-prometheus-kube-prometheus-stack-0
# apply the commented rollback PVC block in stage-b-cutover-pvc.yaml
# revert the values.yaml storageClassName change, sync, scale back to 1.
```

Rollback restores the exact pre-cutover state because the NFS PV was never
written after the writer stopped. Rehearse this on the copy before the real
cutover: boot a throwaway Prometheus (or the same one after rollback)
against a snapshot copy and confirm queries.

### Stage C — receiver activation (independent of the storage stages)

Gate: VFO-63 private access layer verified (PR39: gateway
`alloy-otlp-gateway.alloy.svc:4317/4318`, write-path allowlist,
NetworkPolicies, Grafana LAN+Tailscale HTTPS confirmed). Then merge the
values fragment in `stage-c-receiver-activation.yaml` into
`../overlays/management/values.yaml`, sync `in-cluster-prometheus`, and run
the section 7 fixtures. Rollback: revert the fragment commit (the receivers
simply stop listening; no data migration is involved).

## 7. Functional fixtures (acceptance)

1. Counter/histogram fixture: send a known OTLP counter (e.g. 100 events)
   and histogram via the gateway; query Prometheus and assert exact totals
   and bucket counts, with promoted labels (`service_name`, `k8s_cluster_name`).
2. Duplicate check: the fixture series must appear exactly once; scrape-side
   series for the same source (if any) must not double-count.
3. Replay/out-of-order: stop Prometheus 20 minutes while the collector WAL
   buffers, restart, and confirm replayed samples within the 1h window are
   accepted (no gaps in the fixture counter rate) and samples older than the
   window are rejected without corrupting blocks (`prometheus_tsdb_wal_corruptions_total` stays 0).
4. Restart durability: delete the Prometheus pod; after restart, fixture
   values are unchanged and no duplicate samples exist (cumulative counters
   make replays idempotent).

## 8. Alerting contract

Defined in `../overlays/management/prometheusrule-storage.yaml`:

- Retention target is **30 days, time-based only**. `retentionSize` is
  deliberately unset so Prometheus never silently deletes in-window data.
- `PrometheusVolumeSpaceWarning` (>75%, 2h) and `PrometheusVolumeSpaceCritical`
  (>85%, 30m) are the protective size thresholds; the remaining ≥15% of the
  200 Gi volume covers WAL, head chunks and a full compaction cycle.
- `PrometheusSizeRetentionTriggered` fires if size-based deletion ever
  happens (`prometheus_tsdb_size_retentions_total`), distinguishing it from
  normal time retention.
- `PrometheusRetentionShortened` fires when the oldest retained sample is
  newer than 25 days — the early-deletion detector. Silence it during a
  deliberate fresh-TSDB warm-up (first 30 days after a rollback to empty).
- `PrometheusWALCorruption` (critical) is also the two-writer canary.
- `PrometheusWALFsyncSlow` tracks the storage-move acceptance signal.
- Delivery follows the existing Alertmanager route (grouped by `job`);
  Slack routing/credentials are VFO-63/VFO-76 scope. No webhook value
  appears in this repository change.

## 9. Remaining live gates (block cutover, not merge)

1. Live Argo/PVC/PV inventory (kubectl or valid read-only Argo token).
2. Preflight measurements of section 4 (logical bytes, meta.json bounds,
   ingestion rate, growth samples).
3. iSCSI `fio`/fsync/fencing benchmark from a cluster node (VFO-62 gate 5).
4. VFO-63 private access layer in place (PR39) before Stage C receiver
   activation; Grafana must keep authenticated HTTPS on **both** LAN
   (existing Cilium ingress `grafana.prod.fondevilla.io`) and Tailscale
   (VFO-63 route). No public telemetry endpoints; validate denial from
   unauthorized sources.
5. VFO-64 Garage health is **not** a prerequisite for this task (Prometheus
   uses a block volume, not object storage); cross-check only the shared
   `truenas-iscsi` SC behavior.
6. VFO-68 gateway contract (cumulative temporality, promoted attribute list,
   replay retention ≤ 1h) confirmed before OTLP traffic is trusted.
7. Rollback rehearsal recorded.

## 10. Grafana database assessment

- Live Grafana 11.4.1 matches the chart-bundled 8.8.6/app 11.4.1; no version
  change is introduced here.
- State: 10 Gi static NFS PV `grafana-pv` (`/mnt/flash/k8s_static_pv/grafana`,
  `manual` SC, Retain), SQLite DB. SQLite over NFS with `hard` mounts is a
  known corruption risk (NFS lacks local fsync/flock guarantees); the risk is
  acceptable only because Grafana is single-replica and low-write, but a
  consistent move to `truenas-iscsi` is recommended and prepared below.
- Identity to preserve: the SQLite DB (users, dashboards, data-source UIDs)
  and the chart secret holding `admin` credentials plus `GF_SECURITY_SECRET_KEY`
  (`kube-prometheus-stack-grafana` secret) — the secret key is what decrypts
  stored data-source credentials. Never recreate it silently.
- Consistent move procedure (same single-writer discipline):
  1. Scale Grafana to 0 (`grafana.deployment` replicas 0 via values or manual patch during a window).
  2. Back up consistently: `sqlite3 grafana.db "VACUUM INTO '/backup/grafana.db'"` (or stop-then-`cp -a` including `-wal`/`-shm` after clean shutdown), plus `kubectl get secret kube-prometheus-stack-grafana -o yaml` archived outside Git.
  3. Create a `truenas-iscsi` PVC, restore the DB files, rebind the chart PVC `kube-prometheus-stack-grafana` to it (same pre-bind pattern as section 6), keep the secret object untouched.
  4. Start Grafana; verify login, dashboards and data-source UIDs unchanged (`/api/health`, `/api/datasources`).
- Data-source UIDs and dashboards must be exported and diffed before/after
  any change (needs Grafana admin credential — open gate).

## 11. `prometheus.prod.fondevilla.io` 404 investigation

Source-side review: the chart renders a Cilium-class Ingress for
`prometheus.prod.fondevilla.io` with path `/` Prefix → service port `web`
(9090), TLS secret `prometheus-tls`. A 404 from Envoy on standard API/UI
paths means the request is not reaching the Prometheus backend as expected;
this does **not** establish that Prometheus itself is down. Diagnostic
sequence for the cutover window (read-only):

1. `kubectl -n prom get ingress,secret prometheus-tls,svc prometheus-operated` — confirm the Ingress exists, has an address, and the TLS secret is issued.
2. `kubectl -n prom describe ingress` and check the Cilium ingress/Gateway API status for accepted/programmed conditions and host conflicts (another Ingress owning the same host/path wins).
3. In-cluster: `kubectl -n prom exec ... -- wget -qO- http://prometheus-operated:9090/-/ready` and `/api/v1/status/config` to confirm backend health independent of routing.
4. From the LAN: `curl -kv https://prometheus.prod.fondevilla.io/-/ready`; compare with a known-good host on the same Envoy (e.g. Grafana) to isolate per-host routing vs global data-plane issues.
5. Check whether the intended exposure is LAN/Tailscale-only (VFO-63); if the public route is being retired, the 404 may be the retirement in progress — confirm with VFO-63 before "fixing" it.

## 12. Cross-task verification left open

- VFO-63: private OTLP/remote-write ingress, NetworkPolicies, Grafana
  Tailscale route, Slack webhook replacement (their draft #36 is not a
  dependency of this PR).
- VFO-64: Garage (separate concern; no object storage used here; draft #38
  is not a dependency).
- VFO-68: gateway temporality/promotion/replay contract alignment with
  section 3.
- VFO-70: remote-write senders must target the private proxy, never the
  public hostname.
