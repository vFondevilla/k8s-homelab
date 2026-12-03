# Observability baseline: live inventory, capacity and versions

Status evidence for [VFO-62] under the [VFO-12] architecture. Inspected 2026-12-03.
Git baseline `e9adcbc47cc78c776d31a518af74aab58708a862` plus live read-only probes.
No live workload was changed. No credential, kubeconfig or webhook value belongs in
this file; secrets are referenced by 1Password item title only.

## 1. Verification method and access

Live evidence was gathered read-only from this environment:

| Channel | Result |
| --- | --- |
| TrueNAS REST API v2.0 (`10.1.0.3`, `truenas democratic csi api token` item) | Working. Pools, datasets, iSCSI, apps, filesystem listings. |
| DNS + HTTPS probes (`*.fondevilla.io`) | Working. |
| Zot registry API (`zot.apps.fondevilla.io`) | Working. |
| 1Password Connect (`OP_CONNECT_HOST`) | Working (item discovery only; no secret committed here). |
| Kubernetes API (`k8s.fondevilla.io:6443` → 10.1.0.90, `10.1.0.10:6443`) | Unreachable from this environment (TCP connect fails). |
| Argo CD API (`argo.cp.fondevilla.io`) | Server reachable (`/healthz` ok). Stored `Argo CD mcp-user read-only API key` is rejected (invalid signature; rotated or expired). `ARC Argo plugin` token is not an Argo API token. |
| `kubectl`/`kustomize`/`helm` | Not installed in this environment. |
| Tailscale API (homelab OAuth item) | Token issues, but the OAuth app returns no devices (missing device read scope). |
| SSH to lab hosts | No private key available in this environment. |

Consequence: Argo Applications, running pod/image state, Grafana data-source UIDs,
Prometheus targets/series counts and Loki runtime state could not be verified live
and remain rollout gates (section 8). Sections marked **measured** report the
read-only probe results; inferences and planning assumptions are identified
separately. **Git** describes desired configuration, not running state. The missing
local render tools can be installed; that is separate from missing cluster access.

## 2. Lab inventory and collector ownership

One owner per source. "Current" is Git baseline state (live unverified); "Target" is
the VFO-12 design.

### Clusters

| Source | Address / endpoint | Notes | Current collector | Target collector |
| --- | --- | --- | --- | --- |
| Management cluster (Talos) | `k8s.fondevilla.io:6443` (VIP 10.1.0.90) | Argo root `in-cluster-*` apps; namespace `prom` authoritative | Prometheus Operator + ServiceMonitors/ScrapeConfigs; Alloy DaemonSet **and** Promtail DaemonSet (duplicate log ownership) | Same Prometheus; Alloy node-scoped log pipeline; Promtail retired (VFO-69) |
| Tenant clusters (CAPI/Kamaji) | live registration unverified; fleet claims directory holds README only | tenant ApplicationSets staged, not in active root | none in inspected Git | one Alloy cluster collector + node collectors (VFO-70) |
| VPS cluster | `vps` host `100.108.125.31` (Tailscale) | state unverified here | none | Alloy cluster collector (VFO-70) |

### Non-Kubernetes Linux hosts

| Host | Address | Role / signal source | Current collector | Target |
| --- | --- | --- | --- | --- |
| `llm01` (Fedora 43, Halogen inference) | `llm01.fondevilla.io` (10.1.0.162) | node metrics `:9100` (scraped), Halogen metrics `:8731` (scraped) | Prometheus ScrapeConfig `external-hosts` + `local-llm` | Ansible-managed Alloy service (VFO-71) |
| `gx10` (ASUS GX10 ARM64, DS4 inference) | actual `10.1.1.230:8000`; DNS `gx10.fondevilla.io` → **10.1.0.112 (stale)** | DS4 OpenAI API + `/metrics` | ScrapeConfig `local-llm` pins the IP | Alloy host agent (VFO-71); fix DNS (gate) |
| `mini`/`minim4` | 10.1.0.107 | Ansible target | none | Alloy host agent (VFO-71) |
| `node05`, `node06` | `node0X.fondevilla.io` | Talos members / Ansible targets | kubelet via cluster pipeline | keep cluster pipeline only (no double collection) |
| `node07`–`node09` (Proxmox) | 10.1.0.17–19 | hypervisor hosts | none | Alloy host agent (VFO-71) |
| `vps` | 100.108.125.31 | VPS host + watchdog home (VFO-77) | none | Alloy + independent watchdog |

### Network devices

| Source | Address | Signal | Current | Target |
| --- | --- | --- | --- | --- |
| UniFi gateway | 10.1.0.1 | SNMP/syslog | Unpoller app Git-selected (live unverified); SNMP exporter chart 6.0.0 staged under `argocd/applications/management/` | Unpoller + completed SNMP exporter + restricted syslog receiver (VFO-72) |
| UniFi devices / Mikrotik | via `infra/stacks` (unifi, mikrotik) | SNMP | Unpoller | VFO-72 |

### Applications and LLM endpoints

| Source | Endpoint | Evidence | Target |
| --- | --- | --- | --- |
| LiteLLM proxy | `litellm.apps.fondevilla.io` | liveliness 200 **measured**; image `ghcr.io/berriai/litellm-non_root:v1.96.2` (Git); Zot cache `ghcr/berriai/litellm-database:1.92.0` | native OTel + S3 payload callback (VFO-73, VFO-15) |
| gx10 DS4 | `http://10.1.1.230:8000/v1` | Git + scrape config; not reachable from this environment | OTLP via host Alloy |
| llm01 Halogen | `:8731` | scraped by Git ScrapeConfig | OTLP/metrics via host Alloy |
| Workloads (home-assistant, n8n, actual, meshcentral, mosquitto, zigbee2mqtt, hindsight, hermes-agent, hwpo-flex, zot) | `*.apps.fondevilla.io` | Git ApplicationSet | SDK/instrumentation → Alloy (VFO-74) |

## 3. Live state verification

### TrueNAS (`truenas`, TrueNAS-25.10.4, QEMU VM on AMD EPYC 7D12 host) — measured

- VM allocation: **8 vCPU, 32 GiB ECC RAM**, load avg ~0.94, uptime ~46 days.
  TrueNAS itself is a VM, so the NAS failure domain includes its hypervisor.
- Pool and dataset figures from the saved TrueNAS responses, converted from raw
  byte fields (binary units; these are different ZFS accounting layers):

| Pool | Topology | Pool size | Pool physical free | Root dataset available |
| --- | --- | --- | --- | --- |
| `flash` | RAIDZ2 | 3.625 TiB | 3.169 TiB | **1.480 TiB** |
| `SSD` | single disk | 464.00 GiB | 305.64 GiB | 291.26 GiB |
| `main_pool` | RAIDZ1 | 49.094 TiB | 28.733 TiB | 19.011 TiB |

  For `flash`, pool `size` = 3,985,729,650,688 B, `allocated` = 501,552,807,936 B,
  and `free` = 3,484,176,842,752 B (12.58% allocated). The root and CSI parent
  dataset `available` = 1,627,588,246,336 B. Pool physical free space is not the
  dataset's usable capacity. The previously reported 3.48 TiB mixed decimal
  and binary units. At the probe, the CSI parent had `quota`, `refquota`,
  `reservation` and `refreservation` of zero; all three current child zvols
  also had zero reservation/refreservation. Recheck aggregate commitments and
  other consumers before accepting a new PVC budget.

- iSCSI: portal listens on **10.254.0.3:3260** (storage VLAN, "Kubernetes
  democratic-csi"). Enabled extents are the three control-plane zvols on `flash`
  (`csi-cp-pvc-*`, 20/10/1 GiB). Zvols use `volblocksize=16K`, `sync=STANDARD`
  (no dedicated SLOG observed). `truenas-iscsi` StorageClass (Git): democratic-csi
  `v1.9.5`, `freenas-api-iscsi`, `fsType: ext4`, `reclaimPolicy: Retain`,
  expansion enabled.
- At-rest state: `flash/democratic-csi/control-plane/iscsi` and its three current
  zvols report `encrypted: false`, `encryption_root: null`. The user explicitly
  accepted plaintext at rest on TrueNAS on 2026-12-03, with redaction and private
  access. Additional dataset or payload encryption is not required for this
  rollout. Check snapshot/backup policies separately so they do not defeat the
  seven-day LLM payload retention policy.
- **Candidate unattached iSCSI volumes**: workload zvols `pvc-a5debbf9…`, `pvc-68d291c5…`,
  `pvc-a366eab5…` exist on **both** `SSD` and `flash` with no matching iSCSI
  extent or target in the probe. Their ownership is unverified without the live
  Kubernetes PV inventory; they may be leftovers from an earlier CSI configuration.
  Preserve until a deliberate cleanup review; do not delete blindly.
- Old telemetry data on disk (preserve per VFO-12):
  - `SSD/minio_data` 4.59 GiB and `flash/minio_data` 5.01 GiB of ZFS `used`
    **including snapshots** — historical MinIO roots
    with buckets `loki-chunks`, `loki`, `loki-ruler`, `loki-admin`,
    `thanos-metrics`, `velero`, `terraform`. These may be overlapping copies;
    their combined allocation is not a unique logical object-data size.
  - `SSD/k8s_static_volumes/prometheus` 18.36 GiB of ZFS `used`, including
    16.61 GiB attributed to snapshots — an older `prometheus-db`
    copy (the Git-referenced PV path is on `flash`).
  - `SSD|flash/monitoring/{tempo,mimir,grafana,loki}` — empty leftover dirs.
- The directory referenced by the Git Prometheus NFS PV
  (`flash/k8s_static_volumes/prometheus`) is a dataset with **23.15 GiB ZFS `used`**:
  24,854,986,560 B = 5,393,672,640 B `usedbydataset` (~5.02 GiB) +
  19,461,313,920 B `usedbysnapshots` (~18.12 GiB). This is not a directory's
  logical byte size. `usedbydataset` is also not a complete copy-size estimate
  because blocks can be shared with snapshots and ZFS compression is enabled.
  Measure logical/referenced bytes and actual TSDB files before migration.
  `wal`, `chunks_head`
  and `queries.active` are present; their presence alone does not establish an
  active writer or the current mounted PVC. The probe reported 18 block
  directories with dates **2026-11-24 → 2026-12-03 (~9–10 days)**. Verify the
  blocks' `meta.json` sample-time bounds (directory/ULID dates can reflect block
  creation), runtime retention and restore history before inferring retained
  history or daily growth. These checks belong to VFO-65.

### MinIO — measured

- TrueNAS community app `minio` exists and is **STOPPED**.
- Configured S3 endpoints `10.1.0.4:9000` (Loki overlay) and `10.254.0.4:9000`
  (Loki base) both refuse TCP connections.
- Conclusion: the user's report is confirmed — no running object store. Old data
  is on disk (above). Loki's configured endpoints are dead; current Loki write
  state is unverified (section 8).

### HTTP endpoints — measured

| Endpoint | Result |
| --- | --- |
| `grafana.prod.fondevilla.io/api/health` | 200, **Grafana 11.4.1**, DB ok |
| `argo.cp.fondevilla.io/healthz` | 200 |
| `litellm.apps.fondevilla.io/health/liveliness` | 200 |
| `zot.apps.fondevilla.io/v2/_catalog` | 200 (`litellm-database`, `cloudnative-pg`, `hwpo-flex`) |
| `prometheus.prod.fondevilla.io` | 302 → `/query`, then **404 on tested standard Prometheus API/UI paths** (Envoy). Investigate ingress/backend routing in VFO-65; this does not establish Prometheus process health or WAN exposure. |
| `loki.apps.fondevilla.io` | no connection (not exposed / not running) |

### Git-baseline findings confirmed (live where noted)

- Prometheus storage is NFS (`nfs-csi` PV `prometheus-pv`,
  `10.254.0.3:/mnt/flash/k8s_static_volumes/prometheus`, 200 Gi, `Retain`);
  README namespace `prometheus` differs from overlay `prom` (overlay is
  authoritative).
- **Committed Slack webhook** in
  `k8s/apps/platform/prometheus/overlays/management/values.yaml`
  (`alertmanager.config.global.slack_api_url`). Value intentionally not
  reproduced here. Revoke/rotate it and replace active plaintext via External
  Secrets in VFO-63. Git history rewriting is outside this rollout's scope.
- **Stale VictoriaMetrics reference**: the management ApplicationSet lists
  `k8s/apps/platform/victoria-metrics/overlays/management`, which does not exist
  in Git. No VictoriaMetrics remote-write is configured anywhere. Do not remove
  the generator entry until the live Application list is inspected. Git sets
  `applicationsSync: create-update` and `preserveResourcesOnDeletion: true`;
  removing a generator entry does not itself imply Application or workload
  deletion under that policy. Verify effective controller policy, Application
  finalizers and ownership before explicit cleanup. Cleanup is a rollout gate.
- **Duplicate log ownership**: both Alloy (chart 0.12.0, cluster-wide pod
  discovery, not node-scoped) and Promtail are in the active ApplicationSet and
  both push to `loki.loki.svc.cluster.local:3100`.
- Loki base vs overlay object-store endpoints differ (10.254.0.4 vs 10.1.0.4);
  neither is running.
- Scrape placeholders: `scrapeconfig-external.yaml` contains
  `PLACEHOLDER_HOST2_IP:PLACEHOLDER_HOST2_PORT`.
- gx10 discrepancy confirmed live: DNS returns 10.1.0.112 while the metrics
  target is pinned to 10.1.1.230:8000.
- Staged (not active): prometheus-snmp-exporter, velero (MinIO bucket `velero`),
  rook-ceph, librenms, tenant ApplicationSets, `applications/management`
  wrappers. Velero is not evidence that volumes are backed up.

## 4. Capacity calculation (30/14/7/7 + headroom)

The Prometheus dataset's **23.15 GiB ZFS `used` includes 18.12 GiB attributed to
snapshots**. Neither that total nor `usedbydataset` establishes the logical
TSDB copy size or a daily ingestion rate. Do not divide either by block-directory
dates to project retention. Measure logical block bytes, `meta.json` sample-time
bounds, WAL/head requirements and repeated size samples alongside runtime series
and ingestion metrics. Ext4 target sizing must not assume source ZFS compression
or snapshot accounting matches TSDB bytes.

| Signal | Retention | Basis | Illustrative estimate | Provisional budget, not capacity acceptance |
| --- | --- | --- | --- | --- |
| Metrics | 30 d | logical TSDB bytes and ingestion rate unmeasured | no defensible retained-size estimate yet | **200 GiB starting proposal**; validate 30 days plus WAL/head/compaction and ≥30% headroom |
| Metrics after onboarding | 30 d | tenant/VPS/host/network growth unmeasured | measure canary workload and project agreed source inventory | expansion requires measured growth and a pool budget |
| Logs | 14 d | no live data; old MinIO held ~9.6 GiB total (period unknown) | planning placeholder 1 GiB/d ingested | **~25–40 GiB** stored; re-measure after VFO-66 |
| Traces | 7 d | no data | 100k spans/d × 500 B × 7 / assumed 4× compression ≈ 84 MiB | **2–5 GiB** provisional reserve, not predicted usage; measure actual traces in VFO-67 |
| LLM payloads | 7 d | no data | 100 req/d × 20,000 B × 7 ≈ 13 MiB | **2–5 GiB** provisional reserve; full prompts/tool payloads may be much larger, measure in VFO-73 |

Object-store sizing (Garage on `flash` via `truenas-iscsi`):
Loki ~40 Gi + Tempo ~10 Gi + payloads ~20 Gi + metadata/WAL + 30% ⇒
**candidate 150–200 GiB data volume + ~20 Gi metadata**, subject to measurement
and at least 30% headroom including WAL/compaction and lifecycle deletion lag.
`flash` is the proposed pool; the CSI parent's **1.480 TiB available** is a useful
starting capacity observation, not a reservation for observability. Current zvols
have zero reservations (section 3). Recheck the new CSI zvol settings and aggregate
commitments: a thin-provisioned PVC need not reserve physical space. Monitor both
dataset available space and pool growth.

Planning envelope (4 vCPU / 8–12 Gi central + 100–250m/128–256 Mi per agent):
cannot be validated against the management cluster from this environment
(no kubectl/Argo access) — **gate**. Garage will run in Kubernetes; the TrueNAS
VM's 8 vCPU/32 Gi allocation and a single load sample do not establish Garage
compute capacity or sustained storage performance.

iSCSI latency, fsync behavior under ext4 on 16K zvols with `sync=STANDARD`, and
multipath/fencing behavior are **not measured** — benchmark from a cluster node
(`fio`, 4k randwrite fsync) during VFO-64 before Prometheus cutover.

## 5. Version baseline and proposed pins

Current Git pins: kube-prometheus-stack `68.4.5`, prometheus-snmp-exporter
`6.0.0`, Loki chart `6.55.0`, Alloy chart `0.12.0`, democratic-csi `v1.9.5`,
LiteLLM `v1.96.2` (non_root). Live Grafana: 11.4.1.

Candidate versions observed in Helm indexes/GitHub on 2026-12-03. Metadata and
documented features are not an integration-validated compatible version set;
do not adopt the latest versions solely to perform the storage migration.

| Component | Candidate pin | App version | Documented capability; integration validation pending |
| --- | --- | --- | --- |
| kube-prometheus-stack | `94.4.1` | Prometheus v3.16.0-distroless / operator v0.95.2 | native OTLP/HTTP receiver via `--web.enable-otlp-receiver`; chart exposes `prometheus.prometheusSpec.enableOTLPReceiver` |
| Loki chart | `7.7.0` | Loki 3.6.20 | TSDB + schema v13, native OTLP endpoint, structured metadata, compactor retention (Loki 3.x docs) |
| Alloy chart | `1.16.0` | Alloy v1.22.0 | OTLP receivers/exporters, `prometheus.remote_write`, `loki.write` (Alloy docs) |
| Tempo chart | `1.24.4` | Tempo 2.9.0 | monolithic `-target=all` default, **no Kafka required** (verified in current Tempo configuration docs); S3 block backend + local WAL |
| Garage | `v2.6.0` (stable; v3.0.0-beta1 not adopted) | 2.6.0 | S3 compatibility incl. path-style, multipart, ListObjectsV2, async lifecycle expiration (Garage s3-compatibility reference) |
| LiteLLM | `v1.112.1` | 1.112.1 | native OTel + S3 logging/cold-storage callbacks (LiteLLM docs) |

Notes:

- kube-prometheus-stack `68.4.5` already defaults to Prometheus **v3.1.0** and
  operator **v0.79.2**. Prometheus v3.1.0 already implements
  `--web.enable-otlp-receiver`; check the pinned chart/operator's supported
  configuration path and rendered resources before choosing any upgrade.
- The 68→94 chart jump includes substantial changes: `94.4.1` selects Grafana
  chart `14.7.1` / application **13.3.2**, compared with observed live 11.4.1.
  Any necessary upgrade requires a separate compatibility/CRD review and
  migration plan preserving Grafana's database, encryption key, data-source UIDs
  and dashboards. Do not bundle this jump with storage cutover (VFO-65).
- A Loki chart 6.55→7.7 upgrade needs its own values/render/migration checks;
  preserve schema v13/TSDB and existing data if that upgrade is selected.
- Validate Garage against the pinned Loki 3.6.20 and Tempo 2.9.0 S3 clients
  (path-style, signed requests, range reads, multipart, list, delete) before
  any data cutover — VFO-64 acceptance.

Version-specific cross-checks: [kps 68.4.5 chart][kps68-chart] and
[defaults][kps68-values], [kps 94.4.1 chart][kps94-chart] and
[defaults][kps94-values], [Grafana chart 14.7.1][grafana147-chart],
[Prometheus v3.1.0 receiver flag][prom310-main],
[Prometheus v3.16.0 receiver flag][prom316-main], and the
[Grafana Helm index][grafana-index] (Loki/Alloy/Tempo version mappings).

## 6. Backups and rollback references

- Old MinIO roots (`SSD/minio_data`, `flash/minio_data`), old Prometheus copy
  (`SSD/k8s_static_volumes/prometheus`), candidate unattached workload zvols and
  all `Retain` PVs must be preserved through VFO-78. Their consistency and
  restorability have not been tested; they are preservation targets, not proof
  of a usable backup. Obtain a consistent backup and rehearse rollback first.
- Git places Grafana DB state on `grafana-pv` (static, `Retain`); confirm live.
- Velero is staged only; no evidence of current volume backups.

## 7. Tenant bootstrap prerequisites

- Fleet claims/profiles directories contain README only in Git; live tenant
  registration remains unverified.
- Tenant ApplicationSets and AppProject are staged and must stay inactive until
  VFO-70 reachability gates pass; apply only approved telemetry add-ons.
- VPS cluster state unverified from this environment; watchdog (VFO-77) must not
  depend on management stack, Garage or home storage.

## 8. Remaining rollout gates (not accepted by this baseline)

1. Live Argo Application/workload/PVC inventory: needs working kubectl or a
   valid read-only Argo API token (stored one is rejected). Inspect before any
   source-path change; confirm whether a live VictoriaMetrics Application exists
   before removing the stale ApplicationSet path.
2. Grafana data-source UIDs/dashboards export (needs admin credential; not in
   the accessible vault).
3. Prometheus runtime metrics (targets, series, ingestion rate) — tested route
   returns 404; query in-cluster during VFO-65 and re-measure growth.
4. Loki runtime state and WAL contents (object endpoints dead).
5. TrueNAS iSCSI latency/fsync/fencing benchmark from a cluster node.
6. Management-cluster allocatable CPU/RAM vs the 4 vCPU / 8–12 Gi envelope.
7. Log/trace/payload byte measurements to replace the placeholders in section 4.
8. gx10 DNS correction (10.1.0.112 → 10.1.1.230) and removal of the
   `PLACEHOLDER_HOST2_IP` scrape target.
9. Slack webhook replacement (VFO-63) before alerting work.
10. Refresh TrueNAS dataset available space, quotas, zvol reservations and aggregate
    commitments before approving PVC budgets; use the corrected accounting in
    section 3. Check recursive snapshot/backup retention before storing payloads.

[VFO-62]: https://linear.app/vfondevilla/issue/VFO-62/observability-verify-the-live-lab-inventory-capacity-and-version
[VFO-12]: https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment
[kps68-chart]: https://github.com/prometheus-community/helm-charts/blob/kube-prometheus-stack-68.4.5/charts/kube-prometheus-stack/Chart.yaml
[kps68-values]: https://github.com/prometheus-community/helm-charts/blob/kube-prometheus-stack-68.4.5/charts/kube-prometheus-stack/values.yaml
[kps94-chart]: https://github.com/prometheus-community/helm-charts/blob/kube-prometheus-stack-94.4.1/charts/kube-prometheus-stack/Chart.yaml
[kps94-values]: https://github.com/prometheus-community/helm-charts/blob/kube-prometheus-stack-94.4.1/charts/kube-prometheus-stack/values.yaml
[grafana147-chart]: https://github.com/grafana-community/helm-charts/blob/grafana-14.7.1/charts/grafana/Chart.yaml
[prom310-main]: https://github.com/prometheus/prometheus/blob/v3.1.0/cmd/prometheus/main.go
[prom316-main]: https://github.com/prometheus/prometheus/blob/v3.16.0/cmd/prometheus/main.go
[grafana-index]: https://grafana.github.io/helm-charts/index.yaml
