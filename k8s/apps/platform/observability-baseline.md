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
and remain rollout gates (section 8). Everything marked **measured** below was read
from live systems; everything marked **Git** comes from the inspected baseline.

## 2. Lab inventory and collector ownership

One owner per source. "Current" is Git baseline state (live unverified); "Target" is
the VFO-12 design.

### Clusters

| Source | Address / endpoint | Notes | Current collector | Target collector |
| --- | --- | --- | --- | --- |
| Management cluster (Talos) | `k8s.fondevilla.io:6443` (VIP 10.1.0.90) | Argo root `in-cluster-*` apps; namespace `prom` authoritative | Prometheus Operator + ServiceMonitors/ScrapeConfigs; Alloy DaemonSet **and** Promtail DaemonSet (duplicate log ownership) | Same Prometheus; Alloy node-scoped log pipeline; Promtail retired (VFO-69) |
| Tenant clusters (CAPI/Kamaji) | not registered live; fleet claims directory holds README only | tenant ApplicationSets staged, not in active root | none | one Alloy cluster collector + node collectors (VFO-70) |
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
- Pools:

| Pool | Topology | Size | Allocated | Free |
| --- | --- | --- | --- | --- |
| `flash` | RAIDZ2 | 3.63 TiB | 12% | **3.48 TiB** |
| `SSD` | single disk | 498 GiB | 34% | **328 GiB** |
| `main_pool` | RAIDZ1 | 54 TiB | 41% | 31.6 TiB |

- iSCSI: portal listens on **10.254.0.3:3260** (storage VLAN, "Kubernetes
  democratic-csi"). Enabled extents are the three control-plane zvols on `flash`
  (`csi-cp-pvc-*`, 20/10/1 GiB). Zvols use `volblocksize=16K`, `sync=STANDARD`
  (no dedicated SLOG observed). `truenas-iscsi` StorageClass (Git): democratic-csi
  `v1.9.5`, `freenas-api-iscsi`, `fsType: ext4`, `reclaimPolicy: Retain`,
  expansion enabled.
- **Orphaned iSCSI volumes**: workload zvols `pvc-a5debbf9…`, `pvc-68d291c5…`,
  `pvc-a366eab5…` exist on **both** `SSD` and `flash` with no matching iSCSI
  extent or target. Leftovers from an earlier workload CSI configuration.
  Preserve until a deliberate cleanup review; do not delete blindly.
- Old telemetry data on disk (preserve per VFO-12):
  - `SSD/minio_data` 4.59 GiB and `flash/minio_data` 5.01 GiB — old MinIO root
    with buckets `loki-chunks`, `loki`, `loki-ruler`, `loki-admin`,
    `thanos-metrics`, `velero`, `terraform`. This is the old Loki/thanos data.
  - `SSD/k8s_static_volumes/prometheus` 18.36 GiB — an older `prometheus-db`
    copy (the live PV path is on `flash`).
  - `SSD|flash/monitoring/{tempo,mimir,grafana,loki}` — empty leftover dirs.
- Live Prometheus data (NFS static PV `flash/k8s_static_volumes/prometheus`,
  23.15 GiB used): `wal`, `chunks_head` and `queries.active` present → the DB is
  in active use. 18 compacted blocks span **2026-11-24 → 2026-12-03 (~9–10 days)**,
  so effective retention today is well below the 30-day target (or the DB was
  restored/migrated around 2026-11-24; confirm during VFO-65).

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
| `prometheus.prod.fondevilla.io` | 302 → `/query`, then **404 on every standard Prometheus API/UI path** (Envoy). The public Prometheus route is misrouted or the UI is disabled. Verify during VFO-65; do not assume Prometheus is down — the NFS DB is live. |
| `loki.apps.fondevilla.io` | no connection (not exposed / not running) |

### Git-baseline findings confirmed (live where noted)

- Prometheus storage is NFS (`nfs-csi` PV `prometheus-pv`,
  `10.254.0.3:/mnt/flash/k8s_static_volumes/prometheus`, 200 Gi, `Retain`);
  README namespace `prometheus` differs from overlay `prom` (overlay is
  authoritative).
- **Committed Slack webhook** in
  `k8s/apps/platform/prometheus/overlays/management/values.yaml`
  (`alertmanager.config.global.slack_api_url`). Value intentionally not
  reproduced here. Replace via External Secrets in VFO-63; scrub from history.
- **Stale VictoriaMetrics reference**: the management ApplicationSet lists
  `k8s/apps/platform/victoria-metrics/overlays/management`, which does not exist
  in Git. No VictoriaMetrics remote-write is configured anywhere. Do not remove
  the generator entry until the live Application list is inspected: if a live
  `in-cluster-victoria-metrics` Application exists, removing the path would
  delete it (prune). Cleanup is a rollout gate.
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

Measured anchor: Prometheus TSDB grows ≈ **2.3 GiB/day compressed** (23.15 GiB /
~10 days) at the current management-only scrape set.

| Signal | Retention | Basis | Estimate | With compaction + ≥30% headroom |
| --- | --- | --- | --- | --- |
| Metrics | 30 d | 2.3 GiB/d measured | ~69 GiB + ~5 GiB WAL/head | **~100–110 GiB** → existing 200 Gi volume is sufficient for today's scrape set |
| Metrics after onboarding | 30 d | tenant/VPS/host/network growth unmeasured | assume 2–3× series | **200–330 GiB** → plan expansion to 400 Gi; re-measure after canary (gate) |
| Logs | 14 d | no live data; old MinIO held ~9.6 GiB total (period unknown) | planning placeholder 1 GiB/d ingested | **~25–40 GiB** stored; re-measure after VFO-66 |
| Traces | 7 d | no data | placeholder 100k spans/d × ~500 B, ~4× Parquet compression | **~2–5 GiB** at homelab volume |
| LLM payloads | 7 d | no data | placeholder 100 req/d × 20 KB redacted | **~2–5 GiB**; measure real payload sizes in VFO-73 |

Object-store sizing (Garage on `flash` via `truenas-iscsi`):
Loki ~40 Gi + Tempo ~10 Gi + payloads ~20 Gi + metadata/WAL + 30% ⇒
**provision ~150–200 GiB thin-provisioned data volume + ~20 Gi metadata**.
`flash` has 3.48 TiB free (12% allocated) — capacity is not the constraint;
`SSD` (328 Gi free, 34% allocated) is the tighter pool and should not host the
new object data. A PVC request does not reserve physical space; ZFS thin zvols
must be monitored against pool growth.

Planning envelope (4 vCPU / 8–12 Gi central + 100–250m/128–256 Mi per agent):
cannot be validated against the management cluster from this environment
(no kubectl/Argo access) — **gate**. TrueNAS VM headroom (8 vCPU/32 Gi, load
~0.94) is adequate for a single Garage instance plus current apps.

iSCSI latency, fsync behavior under ext4 on 16K zvols with `sync=STANDARD`, and
multipath/fencing behavior are **not measured** — benchmark from a cluster node
(`fio`, 4k randwrite fsync) during VFO-64 before Prometheus cutover.

## 5. Version baseline and proposed pins

Current Git pins: kube-prometheus-stack `68.4.5`, prometheus-snmp-exporter
`6.0.0`, Loki chart `6.55.0`, Alloy chart `0.12.0`, democratic-csi `v1.9.5`,
LiteLLM `v1.96.2` (non_root). Live Grafana: 11.4.1.

Proposed pins (latest stable as of 2026-12-03, from the live Helm indexes and
GitHub tags):

| Component | Pin | App version | Compatibility evidence |
| --- | --- | --- | --- |
| kube-prometheus-stack | `94.4.1` | Prometheus v3.16.0 / operator v0.95.2 | native OTLP/HTTP receiver via `--enable-feature=otlp-write-receiver` (Prometheus 3.x docs) |
| Loki chart | `7.7.0` | Loki 3.6.20 | TSDB + schema v13, native OTLP endpoint, structured metadata, compactor retention (Loki 3.x docs) |
| Alloy chart | `1.16.0` | Alloy v1.22.0 | OTLP receivers/exporters, `prometheus.write`/remote-write, `loki.write` (Alloy docs) |
| Tempo chart | `1.24.4` | Tempo 2.9.0 | monolithic `-target=all` default, **no Kafka required** (verified in current Tempo configuration docs); S3 block backend + local WAL |
| Garage | `v2.6.0` (stable; v3.0.0-beta1 not adopted) | 2.6.0 | S3 compatibility incl. path-style, multipart, ListObjectsV2, async lifecycle expiration (Garage s3-compatibility reference) |
| LiteLLM | `v1.112.1` | 1.112.1 | native OTel + S3 logging/cold-storage callbacks (LiteLLM docs) |

Notes:

- The kube-prometheus-stack jump 68→94 is major (Prometheus 2.x→3.x, Grafana
  subchart → 12.x). Treat the upgrade as its own change with dashboard and
  data-source regression review, separate from the storage cutover (VFO-65).
- Grafana 11.4.1 → 12.x migration must preserve data-source UIDs and dashboards.
- Loki chart 6.55→7.7 upgrade in place; keep schema v13/TSDB unchanged.
- Validate Garage against the pinned Loki 3.6.20 and Tempo 2.9.0 S3 clients
  (path-style, signed requests, range reads, multipart, list, delete) before
  any data cutover — VFO-64 acceptance.

## 6. Backups and rollback references

- Old MinIO roots (`SSD|min flash/minio_data`), old Prometheus copy
  (`SSD/k8s_static_volumes/prometheus`), orphaned workload zvols and all
  `Retain` PVs are the pre-cutover rollback corpus. Preserve until VFO-78.
- Grafana DB state lives on `grafana-pv` (static, `Retain`).
- Velero is staged only; no evidence of current volume backups.

## 7. Tenant bootstrap prerequisites

- Fleet claims/profiles directories contain README only; no tenant registered.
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
3. Prometheus runtime metrics (targets, series, ingestion rate) — public route
   returns 404; query in-cluster during VFO-65 and re-measure growth.
4. Loki runtime state and WAL contents (object endpoints dead).
5. TrueNAS iSCSI latency/fsync/fencing benchmark from a cluster node.
6. Management-cluster allocatable CPU/RAM vs the 4 vCPU / 8–12 Gi envelope.
7. Log/trace/payload byte measurements to replace the placeholders in section 4.
8. gx10 DNS correction (10.1.0.112 → 10.1.1.230) and removal of the
   `PLACEHOLDER_HOST2_IP` scrape target.
9. Slack webhook replacement (VFO-63) before alerting work.

[VFO-62]: https://linear.app/vfondevilla/issue/VFO-62/observability-verify-the-live-lab-inventory-capacity-and-version
[VFO-12]: https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment
