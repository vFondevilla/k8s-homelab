# LLM host metrics

`llm-host-metrics.yml` deploys a checksum-pinned Prometheus node_exporter on
each LLM host as an unprivileged systemd user service. Management Prometheus
scrapes the two endpoints through its `external-hosts` ScrapeConfig. Run this
playbook directly for collectors, or use the shared entry point to reconcile
inference and metrics together. [Reconcile the LLM hosts](llm-hosts.md)

## Scrape contract

Each host serves metrics on its LAN IPv4 address. The management Prometheus
connects directly to port 9100 over the LAN.

| Host | Target | Prometheus labels |
| --- | --- | --- |
| LLM01 (Fedora 43, x86_64) | `10.1.0.162:9100` | `instance=host-1`, `host=llm01` |
| GX10 (Ubuntu 24.04, aarch64) | `10.1.1.230:9100` | `instance=gx10`, `host=gx10` |

Both targets run under the single job `external-node-exporter`. GX10 is pinned
by IP because cluster DNS still resolves `gx10.fondevilla.io` at the stale
`10.1.0.112`; `host_vars/gx10.yml` keeps the address in sync with
`ansible_host`. If a host's LAN address changes, update its
`node_exporter_listen_address` and the ScrapeConfig together.

The management Prometheus selects ScrapeConfigs labeled
`release=kube-prometheus-stack`. Both targets appeared in its live target
list on 2026-12-07. The manifest change that persists the selector label is
tracked in [PR #92](https://github.com/vFondevilla/k8s-homelab/pull/92).

## Managed state

- node_exporter v1.10.2 (single pinned version for both hosts) extracted under
  `~/.local/lib/node_exporter-1.10.2/` from the release archive cached in
  `~/.cache/node-exporter/`. The checksums in the playbook match the
  `sha256sums.txt` asset published with the v1.10.2 release.
- The `node-exporter.service` user unit rendered from
  `templates/node-exporter-user-service.j2`, enabled and started, with
  `Restart=always` and a five-second retry interval. Ansible restarts the
  exporter when the unit or installed release changes.
- Persistent user services: the playbook verifies `/var/lib/systemd/linger/`
  and enables lingering when missing. GX10 already runs with `Linger=yes`, and
  `llm01.yml` enables lingering for llm01, so the elevated task is normally
  skipped. It needs the victor sudo password (`--ask-become-pass`) only on a
  host where lingering is not yet enabled; GX10's victor has no sudo and
  relies on the existing prerequisite.
- LLM01 collector flags: `--collector.drm` plus the default Linux collectors
  (hwmon is default-enabled). Exports `node_drm_gpu_busy_percent`,
  `node_drm_memory_gtt_{used,size}_bytes`,
  `node_drm_memory_vram_{used,size}_bytes` and `node_hwmon_temp_celsius`.
  The SSH user was verified to read the amdgpu DRM busy/GTT/VRAM counters.
- GX10 collector flags: `--collector.textfile` pointing at
  `~/.local/share/node-exporter/textfile`, plus the default collectors. The
  shared GB10 RAM is visible through the default Linux memory metrics
  (`node_memory_MemTotal_bytes`, `node_memory_MemAvailable_bytes`) because
  `nvidia-smi` reports `[N/A]` for memory.used/total on this unified-memory
  system, so no NVIDIA VRAM metric is invented.
- GX10 NVIDIA sampler: `~/.local/bin/node-exporter-nvidia-textfile`, run by
  the `node-exporter-nvidia-textfile.timer` user timer every 15 s (first run
  one second after the timer starts). Each run queries
  `nvidia-smi --query-gpu=index,utilization.gpu,temperature.gpu,power.draw,clocks.current.sm
  --format=csv,noheader,nounits` under a 10 s timeout, omits `[N/A]` or
  non-numeric values, labels each series with `gpu=<index>`, converts the SM
  clock from MHz to hertz, and renames a temporary file into
  `node_nvidia_gpu.prom` atomically. Metric contract:
  `node_nvidia_gpu_utilization_percent`, `node_nvidia_gpu_temperature_celsius`,
  `node_nvidia_gpu_power_watts`, `node_nvidia_gpu_sm_clock_hertz`.
- Staleness protection: when a collection fails, returns no usable values, or
  the driver counters disappear, the sampler removes `node_nvidia_gpu.prom` so
  missing series read as gaps instead of stale or zero-filled values. The
  failed oneshot is visible in `systemctl --user --failed` and the user journal.

Check mode compares the cached archive to its pinned SHA-256 checksum and
checks for a nonempty executable in the versioned install directory. It reports
required downloads and binary repairs alongside directory and unit changes.
Apply downloads and extracts the release, starts the services, and verifies
the exported samples.

## Run

From the repository root, with Ansible Core available and an authenticated
1Password CLI (including a service account configured outside this repository):

```bash
: "${HOST_METRICS_SSH_KEY_REF:?Set this to the 1Password reference for the SSH private key field}"
key_dir=$(mktemp -d)
chmod 700 "$key_dir"
trap 'rm -rf "$key_dir"' EXIT
op read "$HOST_METRICS_SSH_KEY_REF" > "$key_dir/key" || exit 1
chmod 600 "$key_dir/key"
ansible-playbook -i ansible/inventory.yml ansible/llm-host-metrics.yml \
  --private-key "$key_dir/key" --check --diff
```

Remove `--check --diff` to apply. To run one host or use separate keys, set
the corresponding key reference and use `--limit llm01` or `--limit gx10`.
Add `--ask-become-pass` if Ansible needs to enable lingering on LLM01.
If Task is installed, the equivalents are
`task -d ansible host-metrics:check -- --private-key "$key_dir/key"` and
`task -d ansible host-metrics -- --private-key "$key_dir/key"`.

SSH host-key verification stays enabled. The known host key must be established
before running unattended.

## Validation

Before any deployment:

- The playbook passes syntax validation and a live `--check --diff` on both
  hosts. The inventory exposes the `host_metrics` group.
- The unit template renders the expected `ExecStart` for both hosts' variable
  sets, and the release archive extracts with `--strip-components=1` to the
  expected layout.
- The sampler was exercised against representative `nvidia-smi` output with a
  stub binary: normal single-GPU and multi-GPU rows, partial and full `[N/A]`
  rows, empty output, a failing `nvidia-smi` exit, and a missing `nvidia-smi`.
  Each failed collection clears the previous sample and temporary output.
  node_exporter v1.10.2 parsed the resulting `node_nvidia_gpu.prom`.

After applying, check `systemctl --user status node-exporter.service` on each
host. From a management-network client, check the Linux and GPU samples.

```bash
curl --fail --silent http://10.1.0.162:9100/metrics | grep -E '^node_cpu_seconds_total|^node_drm_gpu_busy_percent'
curl --fail --silent http://10.1.1.230:9100/metrics | grep -E '^node_memory_MemAvailable_bytes|^node_nvidia_gpu_utilization_percent'
```

On GX10 also confirm the sampler timer and freshness:

```bash
systemctl --user list-timers node-exporter-nvidia-textfile.timer
cat ~/.local/share/node-exporter/textfile/node_nvidia_gpu.prom
curl --fail --silent http://10.1.1.230:9100/metrics | grep node_textfile_mtime_seconds
```

`node_textfile_mtime_seconds` must advance roughly every 15 s while the driver
is healthy. The Prometheus-side checks (two `external-node-exporter` targets
Up, per-host metric families, Grafana "Management Host Hardware") are
documented in `k8s/apps/platform/prometheus/README.md`.

## Single host metrics owner

The `external-hosts` ScrapeConfig is the ingestion path for both hosts.
If the opt-in Alloy role in draft PR #59 (VFO-71) takes over a host, update
the dashboard queries for the new labels and remove the host from
`external-hosts` when switching ingestion to Alloy.

- If Alloy scrapes node_exporter, keep the exporter and point Alloy to its
  LAN address, or coordinate a listener and scrape-target change.
- If Alloy collects host metrics itself, verify coverage for the Linux and GPU
  panels before stopping `node-exporter.service`. On GX10, keep the sampler
  timer if Alloy reads its textfiles.

To stop collection on a host, run
`systemctl --user disable --now node-exporter.service`. On GX10, also disable
`node-exporter-nvidia-textfile.timer` if it has no active reader.

## Limitations

- No live apply has been run from this change; deployment, SELinux behavior of
  the user service on llm01 (enforcing), and reboot/linger behavior are
  validated on first apply.
- The listen addresses are pinned. A changed LAN IP breaks both the bind and
  the scrape target until `host_vars` and the ScrapeConfig are updated.
- Version upgrades require bumping `node_exporter_version` and its checksum in
  the playbook; the old versioned install directory is then unused and can be
  removed manually.
- The playbook does not manage firewalls, DNS, credentials, inference
  services, or the GPU drivers themselves.
