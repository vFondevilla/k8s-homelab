# TrueNAS node_exporter Custom App

Operator runbook for the TrueNAS SCALE half of the TrueNAS monitoring design.
It deploys upstream Prometheus **node_exporter v1.10.2** as a SCALE 25.10 Docker
Custom App and wires the appliance's ZFS textfile sampler into the management
Prometheus scrape. Design and metric contract:
[TRUENAS-MONITORING.md](../../k8s/apps/platform/prometheus/TRUENAS-MONITORING.md).
Scrape definition:
[scrapeconfig-truenas.yaml](../../k8s/apps/platform/prometheus/overlays/management/scrapeconfig-truenas.yaml).

This directory owns the Compose file and this runbook. The ZFS sampler
(`collect-zfs.py`) is owned by a separate task and is **not** part of this
commit; the install steps below place it on the appliance from the repository
path `docker-compose/truenas-monitoring/collect-zfs.py`.

## What runs on the NAS

One container, `truenas-node-exporter`, from `prom/node-exporter:v1.10.2`
(mirrored upstream at `quay.io/prometheus/node-exporter:v1.10.2`; the LLM hosts
pin the same version in `ansible/llm-host-metrics.yml`).

- **Host networking** (`network_mode: host`) so the exporter observes the NAS
  VM's real interfaces, block devices and OpenZFS kernel counters, and can bind
  the management address directly.
- **Read-only host procfs/sysfs** mounted at `/host/proc` and `/host/sys`, with
  `--path.procfs=/host/proc` and `--path.sysfs=/host/sys`. Every selected
  collector reads the NAS kernel through these paths, never the container's own
  namespaces. This is how the container "sees host counters": `node_disk_*`,
  `node_network_*`, `node_cpu_*`, `node_boot_time_seconds` and the ZFS kstats
  (`/proc/spl/kstat/zfs/...`, including ARC) all come from the mounted host
  procfs/sysfs.
- **Read-only textfile mount** of the sampler's output directory at
  `/host/textfile`, exposed with `--collector.textfile.directory=/host/textfile`.
  The per-minute Cron Job writes atomic `*.prom` files there; the exporter only
  reads them. The sampler publishes by renaming a temporary file into the
  directory, so the textfile collector never observes a partial file.

### Exposure contract (do not widen)

The listener binds **`10.1.0.3:9100` only** — the management-LAN address. It
never binds `0.0.0.0`, so the storage VLAN that carries the iSCSI portal
(`10.254.0.3:3260`, see
[democratic-csi/README.md](../../k8s/apps/platform/democratic-csi/README.md))
cannot reach the metrics endpoint. Do not change `--web.listen-address` to a
wildcard or to any `10.254.0.0/24` address, and do not add a published port
mapping that would bypass the host-network bind.

### Collectors selected for the dashboards

| Collector | Why (design dashboard need) | Key series |
| --- | --- | --- |
| `stat` | uptime, forks, interrupts | `node_boot_time_seconds` |
| `cpu`, `loadavg`, `meminfo` | CPU busy, load, available RAM | `node_cpu_seconds_total`, `node_load*`, `node_memory_MemAvailable_bytes` |
| `diskstats` | per-disk throughput, IOPS, latency, busy, queue depth | `node_disk_*` |
| `netdev` | interface RX/TX, errors, drops | `node_network_*` |
| `hwmon` | temperatures when the VM exposes sensors | `node_hwmon_temp_celsius` |
| `zfs` | ARC size / hit ratio, pool I/O and state | `node_zfs_arc_*`, `node_zfs_zpool_*` |
| `textfile` | the ZFS sampler's `truenas_*` gauges | `truenas_pool_*`, `truenas_dataset_*`, `truenas_zfs_*` |

The `filesystem` collector is disabled (`--no-collector.filesystem`): capacity
is served by the sampler's bounded `truenas_dataset_*` gauges, and the
filesystem collector would need the host root bind-mounted (`--path.rootfs`),
which this app deliberately does not do. The unbounded `node_zfs_zpool_dataset_*`
objset series are **not** filtered here; they are dropped at ingestion by the
ScrapeConfig `metricRelabelings` (see below).

## Scrape contract

| Field | Value |
| --- | --- |
| Target | `10.1.0.3:9100` |
| `job` | `truenas-node` |
| `host` | `truenas` |
| `instance` | `truenas` |
| Interval / timeout | 30s / 10s |
| Selector label | `release: kube-prometheus-stack` |
| Dropped at ingestion | `node_zfs_zpool_dataset_.*` |

The management Prometheus (namespace `prom`) selects ScrapeConfigs labeled
`release=kube-prometheus-stack`. The ScrapeConfig is registered in the active
overlay by the Grafana/alerts task; **establish and verify the NAS endpoint
before that registration activates the scrape** (design handoff gate).

## Persistent dataset and paths

The sampler script and its textfile output live on one persistent dataset so
they survive reboot and the exporter can always read the result.

| Item | Path |
| --- | --- |
| Dataset (create at commissioning) | `flash/truenas-monitoring` |
| Dataset mount point | `/mnt/flash/truenas-monitoring` |
| Sampler script | `/mnt/flash/truenas-monitoring/collect-zfs.py` |
| Textfile output dir | `/mnt/flash/truenas-monitoring/textfile` |
| Container mount of the output dir | `/host/textfile` (read-only) |

`flash` is the infrastructure pool (it already carries the Kubernetes static
volumes and the Prometheus TSDB over iSCSI). A dedicated child dataset keeps the
monitoring output isolated and persistent. If commissioning relocates the
dataset, change the Compose volume source and the Cron `--output-dir` together;
they must name the same directory.

## Permissions

The image runs as `nobody` (uid/gid `65534`); the Compose pins
`user: "65534:65534"` so this contract is explicit. For the exporter to read the
sampler's output:

- The dataset, `/mnt/flash/truenas-monitoring` and its `textfile/` subdirectory
  must be traversable and listable by uid 65534 (mode `755`, or an equivalent
  ACL that grants other read/execute).
- Published `*.prom` files must be other-readable (mode `644`). A Cron Job that
  runs as root with the default umask produces `644` files, which satisfy this.
  If the umask is tightened or the job runs as a non-root user that cannot
  create other-readable files, widen the dataset ACL or the sampler's output
  mode instead of running the exporter as root.

Verify from the NAS shell that the exporter user can read a published file:

```sh
sudo -u nobody cat /mnt/flash/truenas-monitoring/textfile/*.prom >/dev/null \
  && echo "exporter user can read textfile output"
```

(If `nobody` has no shell login on the build, check the mode bits instead:
`namei -l /mnt/flash/truenas-monitoring/textfile/<file>` and confirm every
component is `o+rx` and the file is `o+r`.)

## Install

Exact menu labels and the Custom App workflow depend on the TrueNAS SCALE
25.10.x build; commissioning confirms them. The Compose file and the Cron
command below are the source of truth.

### 1. Create the persistent dataset

Create dataset `flash/truenas-monitoring` (Datasets UI or `zfs create
flash/truenas-monitoring`). Confirm it is mounted at
`/mnt/flash/truenas-monitoring` and set the directory modes per **Permissions**.

### 2. Place the sampler and create the output directory

Copy `docker-compose/truenas-monitoring/collect-zfs.py` (owned by the sampler
task) to `/mnt/flash/truenas-monitoring/collect-zfs.py`, then create the output
directory:

```sh
mkdir -p /mnt/flash/truenas-monitoring/textfile
chmod 755 /mnt/flash/truenas-monitoring /mnt/flash/truenas-monitoring/textfile
```

Run the sampler once by hand to confirm it publishes a complete file before
wiring the Cron Job:

```sh
python3 /mnt/flash/truenas-monitoring/collect-zfs.py \
  --output-dir /mnt/flash/truenas-monitoring/textfile
ls -l /mnt/flash/truenas-monitoring/textfile/
```

### 3. Deploy the Custom App

Create a Docker Custom App from [`compose.yaml`](compose.yaml) in the Apps UI,
pointing it at this directory (or pasting the Compose content). Confirm:

- The image is `prom/node-exporter:v1.10.2` (pinned; do not float to `latest`).
- Host networking is enabled and no port mapping is published.
- The three read-only bind mounts resolve on the NAS: `/proc`, `/sys`, and
  `/mnt/flash/truenas-monitoring/textfile`.

Start the app, then check the container log for collector errors and confirm
the listener bound the management address:

```sh
# On the NAS:
docker logs truenas-node-exporter 2>&1 | tail -n 40
docker exec truenas-node-exporter netstat -ltnp 2>/dev/null | grep 9100 \
  || ss -ltnp | grep 10.1.0.3:9100
```

The endpoint is healthy when `10.1.0.3:9100` is listening and `curl` from a
management-LAN client returns metrics (see **Verify**).

### 4. Create the Cron Job

Create a Cron Job (Tasks/Cron Jobs UI) that runs the sampler once a minute.
Command:

```sh
python3 /mnt/flash/truenas-monitoring/collect-zfs.py --output-dir /mnt/flash/truenas-monitoring/textfile
```

Schedule: every minute (`* * * * *`; the UI may express this as a preset).
Confirm the absolute `python3` path for the Cron environment — Cron's `PATH`
differs from an interactive shell, so run `command -v python3` and use that
absolute path if needed. The sampler enforces bounded command timeouts and
protection against overlapping runs, so a one-minute schedule is safe; a run
that overruns simply skips its next overlap rather than corrupting output.

## Verify

Run these from a management-LAN client and from the NAS. Do not run the
endpoint check from the storage VLAN — it must fail there.

### Endpoint and host counters

```sh
curl --fail --silent http://10.1.0.3:9100/metrics \
  | grep -E '^(node_boot_time_seconds|node_cpu_seconds_total|node_load1|node_memory_MemAvailable_bytes|node_disk_read_bytes_total|node_network_receive_bytes_total|node_hwmon_temp_celsius|node_zfs_arc_)' \
  | head -n 20
```

Expect `node_boot_time_seconds` (uptime), CPU/load/memory, `node_disk_*`,
`node_network_*`, `node_hwmon_temp_celsius` when sensors exist, and
`node_zfs_arc_*`. If a family is missing, check the matching mount and the
container log; `node_zfs_arc_*` missing usually means `/proc/spl/kstat/zfs` is
not visible through `/host/proc`.

### Prometheus target and labels

In the management Prometheus (Status → Targets; the external
`prometheus.prod.fondevilla.io` route had a known 404, so query in-cluster or
via the UI), confirm exactly one target:

- Job `truenas-node`, endpoint `10.1.0.3:9100`, state **UP**.
- Labels `host="truenas"`, `instance="truenas"`, and the ScrapeConfig selector
  label `release="kube-prometheus-stack"`.

Query the ingested series and the drop:

```promql
# Present: capacity from the sampler, one series per pool/dataset.
truenas_pool_size_bytes
truenas_dataset_available_bytes

# Present: ARC (node_zfs_arc_*) and pool-level ZFS from the exporter.
{__name__=~"node_zfs_arc_.*"}
node_zfs_zpool_state

# Must be EMPTY: the unbounded objset series are dropped at ingestion.
{__name__=~"node_zfs_zpool_dataset_.*"}
```

If `node_zfs_zpool_dataset_*` returns series, the ScrapeConfig
`metricRelabelings` drop is not applied — check that the registered ScrapeConfig
matches `scrapeconfig-truenas.yaml`.

### Compare the ZFS values (commissioning)

From the NAS, in the same minute as a scrape, compare the sampler's gauges to
the native tools:

```sh
zpool list -Hp
zfs list -Hp
```

- Each pool's `truenas_pool_size_bytes` / `truenas_pool_free_bytes` /
  `truenas_pool_allocated_bytes` matches the `size` / `free` columns of
  `zpool list -Hp` for that pool (binary bytes).
- Each filesystem's `truenas_dataset_available_bytes` /
  `truenas_dataset_used_bytes` matches the `avail` / `used` columns of
  `zfs list -Hp` for that dataset.
- Confirm one current series per expected pool and dataset, and that the
  historical inventory figures in the design (pool `flash`, `SSD`, `main_pool`)
  are in the right ballpark. Pool physical free and dataset `available` are
  different accounting layers; do not expect them to be equal.

### Confirm the storage VLAN cannot reach it

From a storage-VLAN client (or a host routed via `10.254.0.0/24`):

```sh
curl --max-time 5 http://10.254.0.3:9100/metrics   # must fail / time out
```

A connection that succeeds means the listener is bound more widely than
`10.1.0.3`; fix `--web.listen-address` and redeploy.

## Diagnose stale data

Symptom: `truenas_*` capacity series go missing or stop advancing, or a storage
alert fires for a stale sampler. The design requires a successful ZFS sample
less than three minutes old for capacity/health queries, and an interrupted or
stopped Cron Job is detectable from the age of the last successful file.

1. **Exporter reachable?** Confirm the `truenas-node` target is UP. If the
   target is down, the problem is the container/network, not the sampler.
2. **Collection result.** Query the sampler's own health gauges:
   - `truenas_zfs_collection_success` — `0` means the core collection failed and
     the sampler withdrew its capacity values (series become gaps, not stale).
   - `truenas_zfs_last_success_timestamp_seconds` — if `time() -
     truenas_zfs_last_success_timestamp_seconds` exceeds ~180s, the sampler has
     stopped publishing.
3. **Published file age.** On the NAS, `ls -l
   /mnt/flash/truenas-monitoring/textfile/` and check the `*.prom` mtime. A
   missing file means the sampler removed it on failure (staleness protection);
   an old mtime means Cron stopped running.
4. **Cron Job state.** Check the Cron Job's last run status and output in the
   TrueNAS UI for errors (non-zero exit, Python traceback, ZFS command failure).
5. **Permissions.** If the file is published but the exporter cannot read it,
   re-check **Permissions** (uid 65534 readability). A read failure shows as
   missing `truenas_*` series while the target stays UP.
6. **Exercise the failure path.** With a fixture or by pausing the sampler,
   confirm the capacity series go stale/absent rather than freezing at an old
   value, and that the stale-sampler rule (three minutes) fires. This is part of
   the design's commissioning checks.

## Rollback

The scrape is additive; removing it does not disturb cluster state.

1. **Stop the scrape.** Remove or disable the `truenas-node` ScrapeConfig
   registration in the active overlay (owned by the Grafana/alerts task), or
   delete the `ScrapeConfig/truenas-node` object from namespace `prom`. Prometheus
   stops scraping `10.1.0.3:9100` on the next config reload.
2. **Stop the Cron Job.** Disable and delete the sampler Cron Job in the
   TrueNAS UI so it stops writing.
3. **Stop the app.** Stop and remove the `truenas-node-exporter` Custom App in
   the Apps UI (or `docker compose down` / `docker rm -f truenas-node-exporter`
   from the NAS). The `10.1.0.3:9100` listener goes away.
4. **Data.** The persistent dataset and its `textfile/` output are regenerable
   and can be kept or removed; removing them is safe. Do not remove the
   Prometheus TSDB or CSI datasets.
5. **Confirm.** After rollback, the `truenas-node` target is gone from
   Prometheus and `curl http://10.1.0.3:9100/metrics` from the management LAN
   fails.

## Limitations

- `node_os_info` reflects the exporter container's base image, not the NAS
  host, because the host root is not bind-mounted; no dashboard depends on it.
- The exact SCALE 25.10.x Custom App and Cron Jobs menu labels, and the
  `python3` absolute path for Cron, are confirmed at commissioning.
- Appliance-side changes (dataset creation, app and Cron deployment, permission
  ACLs) belong to commissioning; this commit is the declarative source of truth
  validated in the repository.
