# TrueNAS monitoring

A SCALE 25.10 Custom App runs Node Exporter v1.10.2 at `10.1.0.3:9100`. It
reads the NAS VM's Linux disk, CPU, memory, interface, sensor and ZFS ARC
counters through host networking and read-only mounts. A one-minute cron job
adds ZFS pool and dataset metrics to the same endpoint. The existing management
Prometheus scrapes it every 30 seconds. [Design and metric definitions](../../k8s/apps/platform/prometheus/TRUENAS-MONITORING.md)

## Install on SCALE

1. In **Datasets**, select `flash` and add a filesystem named
   `truenas-monitoring`, or use the existing dataset at that path. The default
   mount point is `/mnt/flash/truenas-monitoring`. Keep write access to this
   dataset and the cron script restricted to NAS administrators. The exporter
   runs as UID 65534 and needs read and traverse access to the textfile
   directory.

2. Copy the checked-out sampler to the appliance. In an administrative shell,
   run these commands from the directory containing the uploaded script. The
   sampler atomically publishes `truenas-zfs.prom` with mode 0644. [Sampler](collect-zfs.py)

   ```sh
   nas_metrics_dir=/mnt/flash/truenas-monitoring
   install -d -o root -g root -m 0755 "$nas_metrics_dir/textfile"
   install -o root -g root -m 0755 collect-zfs.py "$nas_metrics_dir/collect-zfs.py"
   /usr/bin/python3 "$nas_metrics_dir/collect-zfs.py" --output-dir "$nas_metrics_dir/textfile"
   sudo -u nobody test -r "$nas_metrics_dir/textfile/truenas-zfs.prom"
   ```

3. Open **Apps → Discover Apps → ⋮ → Install via YAML**, name the app
   `truenas-monitoring`, and paste the Compose file. It mounts `/proc`, `/sys`
   and the textfile directory read-only. Its listener binds the management IP.
   Access to that IP across routed networks follows the lab's existing ACLs.
   [Compose file](compose.yaml) · [SCALE Custom App screens](https://www.truenas.com/docs/scale/25.10/scaleuireference/apps/installcustomappscreens/)

4. Under **System → Advanced Settings → Cron Jobs**, add the following command
   as `root` with schedule `* * * * *`. The PATH includes the appliance's ZFS
   binaries. If using a different persistent path, update this command and the
   Compose bind mount together. [SCALE cron jobs](https://www.truenas.com/docs/scale/25.10/scaletutorials/systemsettings/advanced/managecronjobsscale/)

   ```sh
   PATH=/usr/sbin:/usr/bin:/sbin:/bin /usr/bin/python3 /mnt/flash/truenas-monitoring/collect-zfs.py --output-dir /mnt/flash/truenas-monitoring/textfile
   ```

## Commission the scrape

From the management LAN, check that the endpoint serves a successful collection
and the host counters before syncing the management Prometheus overlay through
Argo CD. Compare the sampler against the following commands on the NAS within
the same minute. Run the filesystem command for individual CSI parents as needed.

```sh
curl -fsS http://10.1.0.3:9100/metrics |
  grep -E '^(truenas_zfs_collection_success|truenas_dataset_available_bytes|node_boot_time_seconds|node_textfile_scrape_error)[ {]'
```

```sh
zpool list -Hp -o name,size,allocated,free,health flash SSD main_pool
zfs list -Hp -o name,used,available,usedbysnapshots,quota,refquota flash SSD main_pool
zfs list -Hp -o name,available flash/democratic-csi/control-plane/iscsi
```

The `truenas_pool_free_bytes` gauge matches pool `free`. The
`truenas_dataset_available_bytes` gauge matches each filesystem's `available`.
Confirm exactly one target with value 1 for
`up{job="truenas-node",host="truenas",instance="truenas"}`. The
`release=kube-prometheus-stack` label is on the ScrapeConfig resource in
namespace `prom`. [Management scrape](../../k8s/apps/platform/prometheus/overlays/management/scrapeconfig-truenas.yaml)

Open **TrueNAS Storage** and check the root and CSI dataset readings. In
**TrueNAS Performance**, compare a busy disk and an active interface to the
NAS Reporting screen during normal traffic. Temperature series depend on VM
sensor passthrough. In Prometheus, the following query should return no series
after the scrape's per-dataset kstat filter takes effect.

```promql
{job="truenas-node",__name__=~"node_zfs_zpool_dataset_.*"}
```

## Diagnose missing or stale space

| Observation | Check |
| --- | --- |
| Target absent or `up == 0` | Check Argo sync, endpoint reachability from management, the app logs and the listener on `10.1.0.3:9100`. |
| Target up, `node_textfile_scrape_error == 1` or no collection gauge | Check the read-only textfile mount, file mode and directory ACLs. Run the sampler once on the NAS and check its exit status. |
| `truenas_zfs_collection_success == 0` | The sampler published a failure and withdrew capacity. Check the cron output, command PATH and availability of the three expected pool roots. A last-success timestamp survives if an earlier run succeeded. |
| Collection succeeded but `time() - truenas_zfs_last_success_timestamp_seconds >= 180` | Check the cron schedule and output file's modification time. A stopped cron leaves the previous file in place. The storage panels filter those old readings. |
| Capacity present, scan details absent | Scan progress appears during an active scrub or resilver with a usable denominator. Inspect `zpool status -j --json-int` for current status and any read, write or checksum errors. |

## Rollback

Remove the TrueNAS scrape, rule and dashboard registrations from the management
overlay in Git and sync the change through Argo CD. Confirm that Prometheus
has retired the target and its associated rules. Disable the cron job and stop
the Custom App through the SCALE UI. The dedicated dataset can be kept for a
later reinstall.
