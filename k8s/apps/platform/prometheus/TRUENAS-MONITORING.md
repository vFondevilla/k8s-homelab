# TrueNAS monitoring design

The opening Grafana panel answers “how much can this dataset still write?”.
It reads the ZFS filesystem's `available` property in bytes. Pool physical
free space has its own graph. Datasets on the same pool can draw
from the same free space, so each appears individually.

## What the capacity figures mean

The December 3, 2026 inventory recorded the following values on TrueNAS SCALE
25.10.4. The CSI iSCSI parent on `flash` also had 1.480 TiB available at that
time. These figures are a historical comparison for commissioning. [Inventory](../observability-baseline.md)

| Pool | Layout | Pool size | Physical free | Root dataset available |
| --- | --- | ---: | ---: | ---: |
| `flash` | RAIDZ2 | 3.625 TiB | 3.169 TiB | 1.480 TiB |
| `SSD` | Single disk | 464.00 GiB | 305.64 GiB | 291.26 GiB |
| `main_pool` | RAIDZ1 | 49.094 TiB | 28.733 TiB | 19.011 TiB |

## Collection

Run the pinned Linux Node Exporter v1.10.2 as a TrueNAS SCALE Custom App
with Compose. Bind `10.1.0.3:9100` on the management LAN. Host networking
and read-only host procfs/sysfs mounts expose the NAS VM's interfaces, disks
and OpenZFS kernel statistics. Use the existing management Prometheus in
`prom` to pull every 30 seconds with a 10-second timeout. Set
`job="truenas-node"`, `host="truenas"`, `instance="truenas"` and label the
ScrapeConfig `release: kube-prometheus-stack`. Drop the unbounded
`node_zfs_zpool_dataset_.*` objset series at ingestion. The management iSCSI
portal uses `10.254.0.3:3260`. [CSI endpoints](../democratic-csi/README.md) · [Existing host collectors](../../../../ansible/llm-host-metrics.md)

Schedule a Python standard-library sampler once a minute through the
appliance's Cron Jobs UI. Store it and its textfile directory on a persistent
dataset. It runs the host's read-only `zpool list`, `zfs list` and
`zpool status` commands. The app only needs read access to the result. This
uses the appliance's installed ZFS tools and requires no API key. Use
`docker-compose/truenas-monitoring/collect-zfs.py --output-dir DIR` as the
sampler interface. Publish a complete .prom file by renaming it within that
directory, with bounded command timeouts and protection against overlapping runs.

Sample `flash`, `SSD` and `main_pool` and their root filesystems. Also sample
the existing filesystem parents under
`flash/democratic-csi/{control-plane,workload}/{iscsi,nfs}`. A parent that has
yet to be provisioned has no series. This bounds labels independently of PVC,
zvol and snapshot counts.

| Source | Prometheus gauges | Meaning |
| --- | --- | --- |
| `zpool list -Hp` | `truenas_pool_size_bytes`, `truenas_pool_allocated_bytes`, `truenas_pool_free_bytes`, `truenas_pool_healthy` with `pool` | Raw pool accounting. Healthy is 1 for ONLINE and 0 for a reported non-ONLINE state. |
| `zfs list -Hp` | `truenas_dataset_available_bytes`, `truenas_dataset_used_bytes`, `truenas_dataset_used_by_snapshots_bytes`, `truenas_dataset_quota_bytes`, `truenas_dataset_refquota_bytes` with `pool,dataset` | Native filesystem properties. Export finite quotas. `used` already includes the snapshot contribution. |
| `zpool status -j --json-int` | `truenas_vdev_errors{pool,vdev,kind}`, `truenas_pool_scan_progress_ratio{pool,function}` | Leaf-vdev read, write and checksum error counts. Publish active scrub/resilver progress when the response supplies a valid denominator. |
| Sampler | `truenas_zfs_collection_success`, `truenas_zfs_last_success_timestamp_seconds` | Report a failed core collection as 0 and withdraw its capacity values. An interrupted or stopped cron job is detectable from the age of its last successful file. |

An unavailable optional scan or hardware sensor leaves a gap. Preserve valid
pool and dataset observations when optional status detail is unavailable.
Capacity and health queries require a successful ZFS sample less than three
minutes old. Show exporter reachability, collection result and age together
so an old value cannot pass for current headroom.

## Dashboards and rules

| Grafana dashboard | Panels and behavior |
| --- | --- |
| **TrueNAS Storage** (`truenas-storage`) | Root and CSI dataset available bytes, available-space history, pool physical free/allocated/size and percent allocated, snapshot usage and finite quotas by dataset. Show pool health, leaf read/write/checksum counts and active scrub/resilver progress. Offer pool and dataset filters with binary byte units. |
| **TrueNAS Performance** (`truenas-performance`) | NAS CPU busy, load, uptime, available RAM, ARC size and hit ratio, per-disk read/write throughput, IOPS, mean read/write latency, busy time, and average queue depth. Show interface RX/TX, errors and drops on management and storage interfaces. Plot temperatures when the VM exposes sensors. Offer disk and interface filters. |

Rate the native `node_disk_*`, `node_network_*` and ARC hit/miss counters using
Grafana's `$__rate_interval`. Mean read latency is the rate of completed read time
divided by the rate of completed reads on the same device, plotted in seconds or
milliseconds. An idle device has no latency sample. Use the rate of weighted
I/O time for average queue depth. Keep device-level I/O separate from the
client view of NFS or iSCSI latency.

Provision both JSON dashboards through the active management overlay's
`grafana_dashboard: "1"` ConfigMaps with datasource UID `prometheus`. Use a
PrometheusRule for a missing/down target, a reachable exporter missing its
first successful ZFS sample, or a stale sampler (three minutes),
an unhealthy pool (two minutes), and low space (15 minutes). Initial warning
thresholds are physical free below 15% per data pool and dataset available
below 32 GiB per monitored CSI parent. Restrict storage alerts to fresh
samples. Prometheus stores its history on this NAS, so a complete storage
outage can also interrupt the dashboards and alert evaluation. [Management overlay](overlays/management/kustomization.yaml) · [Prometheus storage](overlays/management/values.yaml)

## Implementation handoff

| Owner | Files and completion check |
| --- | --- |
| ZFS sampler | Own `docker-compose/truenas-monitoring/collect-zfs.py` and its fixtures/tests. Check numeric byte parsing, missing parents, unlimited quotas, leaf-only errors, partial status data, failure and atomic replacement. |
| NAS app and scrape | Own `docker-compose/truenas-monitoring/compose.yaml`, the colocated operator README, and `overlays/management/scrapeconfig-truenas.yaml`. Validate Compose and the rendered target, include installation, verification and rollback, and establish the NAS endpoint before activating the scrape. |
| Grafana and alerts | Own the two dashboard JSON files, the rule, and their registrations plus the scrape registration in the active `overlays/management/kustomization.yaml`. Check the render, PromQL rules and absent/stale fixture cases. Verify units, filters, and support for an idle disk. |

At commissioning, compare each pool to `zpool list -Hp` and each filesystem to
`zfs list -Hp` from the same minute. Confirm one scrape target and one current
series per expected pool or dataset. Exercise stale data and failure with a
fixture or a paused sampler. Compare a busy disk and an active interface to
the native TrueNAS reporting view during ordinary I/O. Use actual samples for
the performance graphs.
