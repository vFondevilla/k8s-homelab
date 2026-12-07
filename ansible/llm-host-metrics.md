# LLM host metrics

`llm-host-metrics.yml` is the standalone Ansible host-collector half of the
LLM01 and GX10 hardware monitoring. It deploys one pinned, checksum-verified
upstream Prometheus node_exporter per host as an unprivileged systemd user
service and does not modify the inference playbooks (`llm01.yml`, `gx10.yml`)
or any live service beyond the new exporter. The management Prometheus side
(`k8s/apps/platform/prometheus/overlays/management/scrapeconfig-external.yaml`)
scrapes the hosts through the `external-hosts` ScrapeConfig.

## Scrape contract

Each host serves `http://<explicit LAN IPv4>:9100/metrics` and binds only to
that address, so the endpoint is never exposed on other interfaces. There is
no public exposure and no firewall change; the bind address is the enforcement.

| Host | Target | Prometheus labels |
| --- | --- | --- |
| LLM01 (Fedora 43, x86_64) | `10.1.0.162:9100` | `instance=host-1`, `host=llm01` |
| GX10 (Ubuntu 24.04, aarch64) | `10.1.1.230:9100` | `instance=gx10`, `host=gx10` |

Both targets run under the single job `external-node-exporter`. GX10 is pinned
by IP because cluster DNS still resolves `gx10.fondevilla.io` at the stale
`10.1.0.112`; `host_vars/gx10.yml` keeps the address in sync with
`ansible_host`. If a host's LAN address changes, update its
`node_exporter_listen_address` and the ScrapeConfig together.

## Managed state

- node_exporter v1.10.2 (single pinned version for both hosts) extracted under
  `~/.local/lib/node_exporter-1.10.2/` from the release archive cached in
  `~/.cache/node-exporter/`. The checksums in the playbook match the
  `sha256sums.txt` asset published with the v1.10.2 release.
- The `node-exporter.service` user unit rendered from
  `templates/node-exporter-user-service.j2`, enabled and started, with
  `Restart=always`. A user manager that starts before the network is up simply
  retries until the bind address exists.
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
  at boot or immediately on enable). Each run queries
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

The playbook is idempotent and check-mode usable. `daemon_reload` runs before
enable/start, first-install check runs skip enable/start until the unit files
exist, and the endpoint verification tasks are skipped in check mode.

## Run

From the repository root, with Ansible Core available and an authenticated
1Password CLI (including a service account configured outside this repository):

```bash
: "${LLM01_SSH_KEY_REF:?Set this to the 1Password reference for the SSH private key field}"
key_dir=$(mktemp -d)
chmod 700 "$key_dir"
trap 'rm -rf "$key_dir"' EXIT
op read "$LLM01_SSH_KEY_REF" > "$key_dir/key" || exit 1
chmod 600 "$key_dir/key"
ansible-playbook -i ansible/inventory.yml ansible/llm-host-metrics.yml \
  --private-key "$key_dir/key" --check --diff
```

Remove `--check --diff` to apply. GX10 uses its own key and inventory entry
(see `gx10.md`); the playbook needs no `--ask-become-pass` unless lingering is
missing on a host. Run a single host with `-e`-free limits such as
`-l llm01` or `-l gx10`. If Task is installed, the equivalents are
`task -d ansible host-metrics:check -- --private-key "$key_dir/key"` and
`task -d ansible host-metrics -- --private-key "$key_dir/key"`.

SSH host-key verification stays enabled. The known host key must be established
before running unattended.

## Validation

Before any deployment:

- `ansible-playbook --syntax-check` passes and the inventory exposes the new
  `host_metrics` group with the existing per-host variables intact.
- The unit template renders the expected `ExecStart` for both hosts' variable
  sets, and the release archive extracts with `--strip-components=1` to the
  expected layout.
- The sampler was exercised against representative `nvidia-smi` output with a
  stub binary: normal single-GPU and multi-GPU rows, partial and full `[N/A]`
  rows, empty output, a failing `nvidia-smi` exit, and a missing `nvidia-smi`.
  In every failure case the previous sample file is removed and no `.tmp`
  file remains; the produced `node_nvidia_gpu.prom` was parsed successfully by
  the real node_exporter v1.10.2 binary with the textfile collector enabled.

After applying, on each host:

```bash
systemctl --user status node-exporter.service
curl --fail --silent http://<host LAN address>:9100/metrics | grep -E 'node_exporter_build_info|<contract metric>'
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

This playbook is the interim owner of host metrics for llm01 and gx10. The
future opt-in Alloy role staged in draft PR #59 (`t3/alloy-host-observability`,
VFO-71) is designed to take over native host telemetry per host. Keep exactly
one owner per host:

- While node_exporter owns a host, do not enable the Alloy role for it.
- When the Alloy role is enabled for a host, hand over in one change window:
  enable Alloy, confirm its metrics arrive, then disable and remove
  `node-exporter.service` (and the GX10 textfile timer if its series move to
  Alloy) for that host and drop the host's target from the
  `external-hosts` ScrapeConfig. Never run both owners publishing the same
  host series simultaneously.
- The playbook supports per-host rollout and rollback via `-l <host>`; the
  GX10 sampler files are inert once `node-exporter.service` is removed.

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