# Prometheus

Prometheus and Grafana provide monitoring for the management cluster.

This component is a platform observability component.

## Overlay

The management overlay is `overlays/management/`.

The overlay installs the kube-prometheus-stack chart in the `prometheus` namespace.

## Dependencies

The chart needs the Prometheus Operator CRDs. The separate Prometheus CRD component manages those CRDs.

The ingress uses the Cilium ingress class and the `letsencrypt-prod` ClusterIssuer.

The Alertmanager configuration, including the Slack webhook, is rendered
by the `alertmanager-slack-config` ExternalSecret from 1Password. No
webhook URL may be committed. Rotation and verification steps are in
`k8s/apps/platform/observability-ingress/RUNBOOK.md`.

## Persistent resources

Grafana uses the static `grafana-pv` volume. Prometheus uses the static `prometheus-pv` volume.

Both PV reclaim policies are `Retain`. Preserve all PV and PVC identities during a source-path migration.

## Render

Operate this command from the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/prometheus/overlays/management
```

## Host hardware monitoring (LLM01 and GX10)

The `external-hosts` ScrapeConfig (`scrapeconfig-external.yaml`) scrapes one
node_exporter target per LLM host under the single job `external-node-exporter`:

| Host | Target | Labels |
| --- | --- | --- |
| LLM01 | `10.1.0.162:9100` | `instance=host-1` (kept for existing consumers), `host=llm01` |
| GX10 | `10.1.1.230:9100` | `instance=gx10`, `host=gx10` |

GX10 is pinned by IP because cluster DNS still resolves
`gx10.fondevilla.io` at the stale `10.1.0.112`. The stable `host` label drives
the "Management Host Hardware" Grafana dashboard
(`dashboards/host-hardware.json`, uid `management-host-hardware`), which is
provisioned through the normal management kustomization and stays separate
from the serving-performance dashboards.

### Dependency: ansible/llm-host-metrics.yml

The dashboard and scrape config assume the standalone `ansible/llm-host-metrics.yml`
rollout (managed outside this component) has provisioned node_exporter on both
hosts:

- LLM01 runs node_exporter with `--collector.drm` and the default hwmon
  collector, exposing `node_drm_gpu_busy_percent`,
  `node_drm_memory_gtt_{used,size}_bytes`,
  `node_drm_memory_vram_{used,size}_bytes` and `node_hwmon_temp_celsius`.
- GX10 runs a textfile collector publishing
  `node_nvidia_gpu_utilization_percent`, `node_nvidia_gpu_temperature_celsius`,
  `node_nvidia_gpu_power_watts` and `node_nvidia_gpu_sm_clock_hertz`, each with
  a `gpu=<index>` label.

On the GX10 GB10, `nvidia-smi` reports `[N/A]` for memory.used/total, so no
NVIDIA VRAM metric exists; shared GPU/system RAM is covered by the Linux
`MemTotal`/`MemAvailable` panels. Missing GPU series must never be read as
zero: gaps mean the collector or driver counters are unavailable.

### Verification

1. Prometheus UI, Status → Targets: two `external-node-exporter` targets are Up.
2. Query `up{job="external-node-exporter"}`: both series carry
   `host="llm01"` / `host="gx10"` and `instance="host-1"` / `instance="gx10"`.
3. Metric families per host:
   - LLM01: `node_drm_gpu_busy_percent`, `node_drm_memory_vram_used_bytes`,
     `node_hwmon_temp_celsius`.
   - GX10: `node_nvidia_gpu_utilization_percent{gpu!=""}`,
     `node_nvidia_gpu_power_watts`.
4. Grafana: open "Management Host Hardware", select each value of the `host`
   variable, and confirm host-specific panels populate while the other host's
   GPU panels stay empty (not zero).

## TrueNAS storage and performance

The `truenas-node` target exposes ZFS capacity and Linux host counters on
`10.1.0.3:9100`. Open **TrueNAS Storage** for writable space per dataset,
physical pool headroom and health. Open **TrueNAS Performance** for disk
latency, throughput, ARC and network traffic. The management overlay provisions
both dashboards and their alerts. [Design](TRUENAS-MONITORING.md) · [Install and verify the NAS collector](../../../../docker-compose/truenas-monitoring/README.md)

## Migration constraint

Preserve the `in-cluster-prometheus` Application name.

Do not switch the source while an old sync operation is active. Synchronize the component without pruning after the operation ends.

## VFO-65 staged migration

Source-only migration preparation and activation gates are documented in
[`migration/README.md`](migration/README.md). Nothing in that directory is
referenced by Argo. Current NFS storage, retention, receiver flags, Grafana
state and Alertmanager configuration remain unchanged until measured live
capacity, identity, fencing and access gates pass.
