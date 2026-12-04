# alloy — Ansible-managed host telemetry agent (VFO-71)

Opt-in Grafana Alloy agent for standalone Linux hosts, managed through
this repository's Ansible. It implements the host row of the
[VFO-12](https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment)
architecture under the
[VFO-68 telemetry contract](../../../../k8s/apps/platform/alloy-otlp-gateway/TELEMETRY_CONTRACT.md)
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
Before enabling production remote-write for a source, verify it in an
isolated canary, then pause its central target and switch the owner. Never
forward both copies into production as an acceptance test. Inference retains
`job=local-llm`, `instance` and `served_model`; host resources use
`job=host-node`, a stable host `instance` and `host_name`. The central external
host placeholders are not verified llm01 mappings: reconcile them from live
inventory before any retirement. `alloy_node_collection` is `builtin` XOR
`scrape`, never both.

Per-host decisions:

- `llm01` (Fedora 43, x86_64): a standalone node_exporter already owns
  `:9100`, so the agent uses `alloy_node_collection: scrape` against
  `127.0.0.1:9100` instead of enabling Alloy's embedded unix exporter.
  Halogen `127.0.0.1:8731/metrics` is scraped locally with the existing
  `served_model` label. Halogen runs as a `victor` user service; its
  journal is outside the configured system-unit allowlist. Add a verified
  `_SYSTEMD_USER_UNIT`/UID source before claiming Halogen log coverage.
- `gx10` (Ubuntu 24.04, aarch64, no sudo for `victor`): the agent runs
  as a `systemd --user` service with lingering (verify the existing
  `gx10.yml` configuration live). That gives it the DS4 user journal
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
  `SupplementaryGroups=systemd-journal` for journal access, `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`,
  `PrivateTmp`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`,
  `SystemCallArchitectures=native`. Only the state directory is writable.
  File allowlists need their own read permissions/ACLs; `adm` is optional
  and must exist on that distro. Fedora SELinux behavior remains a live gate.
- User scope (`gx10`): runs as the existing `victor` user via
  `systemd --user` + lingering; no sudo, no setuid, reads only its own
  user journal and loopback endpoints.
- Alloy's HTTP/status endpoint binds loopback (`127.0.0.1`), enforced
  by role preflight. Local OTLP forwarding cannot be activated by this role
  yet; its candidate template is retained for isolated fixtures. The Hermes plugin endpoint (PR56) must likewise stay on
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
deletes the stale env file and restarts the service to clear its environment. The real per-host credential/listener
mapping is part of the PR39 proxy onboarding (VFO-63/VFO-68 gates);
until then the endpoints stay unset and the agent performs no outbound
traffic.

## Endpoints and trust boundary

All remote destinations are variables, empty by default:

- `alloy_remote_write_url` → PR39 proxy `/api/v1/write` (Prometheus
  native remote-write over authenticated HTTPS).
- `alloy_loki_push_url` → PR39 proxy `/loki/api/v1/push` (Loki native
  push over authenticated HTTPS).
The role rejects HTTP remote endpoints, missing/multiline credentials,
non-loopback scrapes/listeners and local OTLP forwarding before changing a
host. PR56 applications send OTLP directly to the private gateway using their
deadline-aware transport. The candidate `alloy_otlp_endpoint` template remains
for tests; it is not an accepted deployment path.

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
  `queue_config.sample_age_limit=30m`. Disk use depends on scrape
  rate, series count and periodic/segment-based truncation; these are not
  hard physical age or byte limits. Samples older than the dequeue age
  limit are dropped. Prometheus' one-hour out-of-order window remains
  the receiver-side bound.
- **Restart gaps are accepted for the initial rollout (user decision,
  2026-12-04).** The PR68 fixture for the same Alloy 1.22.0 native component
  found outage samples in the retained WAL but no delivery after process
  recreation; fresh collection resumed. Do not promise restart replay for
  these hosts. Keep persistent state and age limits, test running-process
  outage buffering separately, and check restart/absence and synthetic
  sample continuity in addition to queue/drop counters. The tenant fixture
  does not establish live host behavior or count every skipped sample.
- Log file positions persist under the state directory; the journal
  source reads journald directly. Redaction runs before the network
  push.
- Candidate local OTLP forwarding has bounded in-memory queues and finite
  exporter retry. **Retry duration starts after dequeue, so it does not bound
  total queue residence or prove the five-minute sender-age contract.** Role
  preflight rejects activation until age-aware delivery is implemented and
  verified. The loopback fixture proves routing/outage behavior only.
- Collector health: `alloy_self_scrape` sends the agent's own
  operational metrics through the same authenticated remote-write path.

## Log selection and redaction

Journals are collected only from the explicit `alloy_journal_units`
allowlist (`_SYSTEMD_UNIT` for system services; `_SYSTEMD_USER_UNIT` plus
`_UID` for user services). Empty journal path discovers `/var/log/journal`
and `/run/log/journal` using the caller's permissions. There is no assumed
`/run/user/<uid>/journal` directory. Container/application files
only from explicit `alloy_container_log_targets` paths. There is no
broad journal or filesystem scrape. Before the native Loki push,
`loki.process` applies bounded known-shape redaction (authorization
headers including `Bearer <token>`, bearer tokens, and
`password|secret|api_key|access_token|auth_token` assignments). Pinned Alloy replaces only the captured credential value; JSON keys and
quoting remain valid, including one-character and escaped values. This is not a general secret
scanner: sources must still not log secrets, matching the contract.

## Enabling a host (after gates)

1. Accept the PR39 proxy inventory and create the host's dedicated
   1Password telemetry credential item.
2. Set the private native endpoints and `alloy_telemetry_auth_header`, then
   explicitly set `alloy_enabled: true` for that host. Inventory membership
   means eligibility; `group_vars/observability_hosts/alloy.yml` leaves all
   hosts disabled. No local OTLP receiver may be enabled.
3. `task -d ansible observability:check -- --limit <host>` then apply
   with `task -d ansible observability`.
4. Perform the single-owner handoff above, then verify series/logs end to
   end. A first-install `--check` may need the pinned validation binary staged
   locally; it cannot prove remote permissions or start a service.

## Validation performed (source-only)

- Native Ansible syntax check and five template profiles pass pinned Alloy
  1.22.0 validation. OTLP-enabled template profiles are candidate fixtures;
  role preflight rejects them for deployment.
- `tests/test-installation.py --run-local`: fresh disposable system and user
  accounts/paths/units, actual binary installation and service readiness,
  second apply `changed=0`, credential removal and process restart. Local
  fixture units/accounts are removed afterwards; no lab host is contacted.
- `tests/test-preflight.py`: accepts inert/authenticated native settings;
  rejects plaintext endpoints, missing/multiline credentials, remote listeners
  and scrapes, and the unproven local OTLP path before mutation.
- `tests/test-journal.py`: actual local system/user journals through Alloy to
  a mock Loki endpoint; selected unit arrives and unrelated unit is excluded.
  The system fixture uses a temporary supplementary journal group in its
  process; it does not change the invoking user's account membership.
- `tests/loopback-e2e.py`: 19 runtime checks cover native authentication,
  identity, JSON-preserving short/escaped credential redaction, candidate OTLP
  routing, finite retry losses and recovery. No five-minute OTLP age proof is
  claimed. Test paths, ports and credentials are generated per run.

Use `ANSIBLE` / `ANSIBLE_PLAYBOOK` to select the local Ansible installation,
`ALLOY_BIN` for the pinned binary. Installation/journal fixtures require a
local user manager and passwordless sudo and only create disposable units.

## Rollback and live gates

`alloy_enabled: false` skips management; it does **not** stop an installed
agent. To roll back a deployed host, stop/disable its managed unit in the
correct system or user scope, verify that it has stopped forwarding, and
restore the previous source owner. Preserve the state directory and existing
exporter's state; avoid deleting positions/WAL while diagnosing gaps. A
version rollback also requires a matching architecture checksum.

Nothing has been applied to llm01, gx10, the VPS or any lab host. Gates remain:
per-host private credential mapping; real single-owner cutover; resource and
WAL growth measurement (time bounds are not a hard disk-byte quota); llm01
SELinux and file permissions; gx10 unprivileged exporter coverage, lingering,
journal persistence/ACLs and reboot recovery; DNS correction; AMD/GB10 GPU
support; and OTLP freshness if a host forwarder is later introduced. Native
remote-write/Loki labels remain sender-trusted. The accepted failure model
allows observable gaps during backend outages.
