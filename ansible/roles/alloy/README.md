# alloy — Ansible-managed host telemetry agent (VFO-71)

Opt-in Grafana Alloy agent for standalone Linux hosts, managed through
this repository's Ansible. It implements the host row of the
[VFO-12](https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment)
architecture under the
[VFO-68 telemetry contract](../../../k8s/apps/platform/alloy-otlp-gateway/TELEMETRY_CONTRACT.md)
(PR52). Everything is source-only and inert until the gates below pass:
no endpoint, credential, DNS, Tailnet or live-host change is part of this
role.

## Scope and ownership

One owner per source. This role owns only standalone-Linux host
collection. It deliberately does not touch:

| Source | Owner | Path |
| --- | --- | --- |
| Management cluster metrics | Prometheus Operator (ServiceMonitors/ScrapeConfigs) | native scrape |
| Management cluster logs | Promtail now, management Alloy later (VFO-69) | native Loki push |
| Tenant/VPS Kubernetes cluster metrics | one Alloy cluster collector per cluster (VFO-70) | native remote-write WAL |
| VPS host resources (the machine itself) | this role | native remote-write WAL |
| VPS Kubernetes workloads | VFO-70 cluster collector | separate pipeline |
| VPS watchdog | PR44/VFO-77, separate owner | untouched here |
| Network devices | Unpoller/SNMP exporter/syslog receiver (VFO-72) | native paths |
| llm01/gx10 inference `/metrics` | this role after cutover; central ScrapeConfigs until then | see cutover rule |
| Hermes plugin metrics (PR56/VFO-74) | plugin owns the endpoint; this role may scrape loopback `127.0.0.1:9465/metrics` only where the plugin is activated | native scrape |

Cutover rule: the existing central ScrapeConfigs
(`k8s/apps/platform/prometheus/overlays/management/scrapeconfig-external.yaml`
and `scrapeconfig-local-llm.yaml`) remain authoritative placeholders.
Remove or retire a central target only after the host agent's replacement
series are verified live on the same host with the same `instance` and
`served_model` labels. Until then both scrape paths may exist; the role
never enables two collectors for the same source on one host
(`alloy_node_collection` is `builtin` XOR `scrape`, never both).

Per-host decisions:

- `llm01` (Fedora 43, x86_64): a standalone node_exporter already owns
  `:9100`, so the agent uses `alloy_node_collection: scrape` against
  `127.0.0.1:9100` instead of enabling Alloy's embedded unix exporter.
  Halogen `127.0.0.1:8731/metrics` is scraped locally with the existing
  `served_model` label. Halogen runs as a `victor` user service; its
  user journal is not readable by the system-scope `alloy` user, so only
  the system journal allowlist is collected by default.
- `gx10` (Ubuntu 24.04, aarch64, no sudo for `victor`): the agent runs
  as a `systemd --user` service with lingering (already enabled by
  `gx10.yml`). That gives it the DS4 user journal
  (`ds4-server.service`) and needs no privilege escalation. The embedded
  unix exporter runs unprivileged: some collectors (e.g. certain
  hardware/pressure metrics) degrade without root; verify the accepted
  metric set during onboarding. The inventory uses the actual address
  `10.1.1.230`; the stale `gx10.fondevilla.io → 10.1.0.112` DNS record
  is a separate live gate and is deliberately not modified here.
- `vps` (Tailscale host): host-resource owner is this role; VPS
  Kubernetes metrics belong to VFO-70. The independent watchdog
  (PR44/VFO-77) is untouched.
- `node07`–`node09` (Proxmox, Debian): in `observability_hosts` as
  supported Linux targets, inert until individually enabled.
- `mini`/`minim4` are macOS and `node05`/`node06` are Talos members
  collected through the cluster pipeline; neither is in scope.

## Pinning and architecture

`vars/main.yml` pins Alloy 1.22.0 (same release as the VFO-68 gateway,
chart 1.16.0) with upstream SHA256SUMS per architecture:

| Architecture | Asset | SHA256 |
| --- | --- | --- |
| x86_64 | `alloy-linux-amd64.zip` | `62d177feb18c9b6ffd636c8273aa82a6afc75a507d096ff951749df23c3176f9` |
| aarch64 | `alloy-linux-arm64.zip` | `cc2c4d7bc25d3ef7df8c95395759879ba4eb0d016db068c07dcb7aa88f436ad3` |

Verified against
`https://github.com/grafana/alloy/releases/download/v1.22.0/SHA256SUMS`.
Any other architecture fails the role assertion instead of running an
unpinned binary. The binary is unpacked versioned
(`<prefix>/alloy-<version>`) with a PATH symlink, so rollback is a
variable change.

GPU telemetry is deliberately not enabled. Honest constraints:

- `llm01` is AMD (amdgpu). There is no supported Alloy/vendor exporter
  enabled here; AMD metrics remain an explicit future gate.
- `gx10` is NVIDIA GB10 (aarch64). DCGM-style exporters are proprietary
  images with their own support matrix; none is verified for this host,
  so no unsupported image is deployed. GPU metrics stay a documented
  gap, not a silent assumption.
- Inference framework metrics come only from the actual `/metrics`
  endpoints already evidenced in this repo (Halogen `:8731`, DS4 `:8000`,
  Hermes plugin `:9465` per PR56). No framework-specific metric names
  are assumed or rewritten by this role.

## Least-required permissions

- System scope (`llm01`, `vps`, Proxmox): dedicated `alloy` system user,
  `SupplementaryGroups=systemd-journal adm` for journal and classic log
  access, `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`,
  `PrivateTmp`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`,
  `SystemCallArchitectures=native`. Only the state directory is writable.
  On SELinux-enforcing Fedora (llm01) the binary runs as
  `unconfined_service_t`; if a targeted policy is later required, journal
  reads must be re-verified.
- User scope (`gx10`): runs as the existing `victor` user via
  `systemd --user` + lingering; no sudo, no setuid, reads only its own
  user journal and loopback endpoints.
- Alloy's own HTTP/status endpoint and the OTLP receiver bind loopback
  only (`127.0.0.1`). Nothing in this role opens a host listener to the
  network. The Hermes plugin endpoint (PR56) must likewise stay on
  loopback.

## Secrets

Per-host credentials follow the existing 1Password convention
(`group_vars/all/secrets.yml`): one dedicated item per host, looked up
at render time, never stored in Git. The full `Authorization` header
value is written only to `telemetry.env` (`0640 root:alloy`, task
`no_log: true`) and consumed by the config through
`sys.env("ALLOY_TELEMETRY_AUTH_HEADER")`. The world-readable
`config.alloy` contains no credential material (asserted by the test
fixtures), Ansible output never prints it, and removing the variable
deletes the stale env file. The real per-host credential/listener
mapping is part of the PR39 proxy onboarding (VFO-63/VFO-68 gates);
until then the endpoints stay unset and the agent performs no outbound
traffic.

## Endpoints and trust boundary

All remote destinations are variables, empty by default:

- `alloy_remote_write_url` → PR39 proxy `/api/v1/write` (Prometheus
  native remote-write over authenticated HTTPS).
- `alloy_loki_push_url` → PR39 proxy `/loki/api/v1/push` (Loki native
  push over authenticated HTTPS).
- `alloy_otlp_endpoint` → PR39 proxy base; Alloy 1.22 appends
  `/v1/{traces,metrics,logs}`. No remote gRPC.

Trust boundary, stated honestly: the PR39 proxy authenticates the source
but does not stamp or validate labels inside native remote-write or Loki
push payloads. This agent therefore stamps `host_name` itself
(remote-write `external_labels`, Loki `stage.static_labels`) and trusts
its own loopback scrape sources. Local application OTLP is stamped with
`host.name` and has any `k8s.cluster.name` attribute deleted before
export — standalone hosts never fabricate cluster identity; the gateway
additionally overwrites spoofed identity on its per-source listener.
`service.*` remains sender metadata and authorizes nothing.

## Bounded state, replay and loss

- Native remote-write uses the persistent WAL under
  `alloy_state_dir`, with `truncate_frequency=15m`,
  `min_keepalive_time=5m`, `max_keepalive_time=60m` and
  `queue_config.sample_age_limit=30m`. Disk use is bounded by scrape
  rate × keepalive window; samples older than the age limit are dropped
  rather than replayed. Prometheus' one-hour out-of-order window remains
  the receiver-side bound.
- Log file positions persist under the state directory; the journal
  source reads journald directly. Redaction runs before the network
  push.
- Local OTLP uses a bounded in-memory sending queue (default 256) and
  finite retry (`max_interval=30s`, `max_elapsed_time=240s`, below the
  contract's five-minute replay age). Overflow and retry exhaustion are
  observable via `sending queue is full` / `Exporting failed. Dropping
  data.` diagnostics and `otelcol_exporter_queue_size`/`queue_capacity`
  gauges on the loopback metrics endpoint. Crash/restart can lose
  in-memory OTLP batches; that is accepted under the agreed failure
  model. No persistent OTLP spool is enabled.
- Collector health: `alloy_self_scrape` sends the agent's own
  operational metrics through the same authenticated remote-write path.

## Log selection and redaction

Journals are collected only from the explicit `alloy_journal_units`
allowlist (one journald match per unit); container/application files
only from explicit `alloy_container_log_targets` paths. There is no
broad journal or filesystem scrape. Before the native Loki push,
`loki.process` applies bounded known-shape redaction (authorization
headers including `Bearer <token>`, bearer tokens, and
`password|secret|api_key|access_token|auth_token` assignments). Pinned
Alloy replaces the capture group with a literal value, so each pattern
wraps the full key-and-secret span. This is not a general secret
scanner: sources must still not log secrets, matching the contract.

## Enabling a host (after gates)

1. Accept the PR39 proxy inventory and create the host's dedicated
   1Password telemetry credential item.
2. Set `alloy_remote_write_url`, `alloy_loki_push_url`,
   `alloy_otlp_endpoint` and `alloy_telemetry_auth_header` for the host
   (group_vars/host_vars).
3. `task -d ansible observability:check -- --limit <host>` then apply
   with `task -d ansible observability`.
4. Verify replacement series/logs/OTLP end to end before retiring any
   central placeholder target.

## Validation performed (source-only)

- `ansible-playbook --syntax-check` clean; role runs against a local
  disposable host: first apply `changed=11`, second apply `changed=0`
  with the user-scope service `active`/`enabled` (real idempotence for
  the gx10-style path; system-scope paths validated by check mode and
  the same task graph).
- All five profiles (llm01, gx10, vps, disabled, loopback) render
  through the role template and pass `alloy fmt` + `alloy validate`
  with the pinned v1.22.0 binary (`tests/validate-profiles.sh`),
  including the inert no-endpoint config.
- `tests/loopback-e2e.py` (18 fixtures, all passing) runs the pinned
  binary against a local mock and proves: authenticated native
  remote-write and Loki push, credential redaction before the Loki
  push (bearer and password forms), `host_name` stamping on both native
  paths, OTLP receiver forwarding with `host.name` stamped and spoofed
  `k8s.cluster.name` deleted, queue gauges exported, log tail draining
  after an outage with redaction preserved, observable OTLP loss after
  the finite retry window, and resumption after recovery.
- Secret hygiene: rendered configs contain only `sys.env(...)`
  references; the credential fixture value is grep-asserted absent.

## Not validated / live gates

Nothing has been applied to llm01, gx10, the VPS or any lab host. Open
gates: real per-host credentials and proxy listener mapping (PR39);
measured host resource envelope for the agent; SELinux behavior on
llm01; unprivileged unix-exporter metric coverage on gx10; user-journal
persistence on gx10 (volatile `/run/user/1000/journal` loses history
across reboot unless persistent journal storage is enabled); reboot
recovery; the stale gx10 DNS record; GPU metric coverage (AMD and
GB10); and live OTLP receipt at the gateway per host. Live rates and
capacity remain unverified.
