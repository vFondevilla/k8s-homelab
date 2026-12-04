# Network device telemetry (VFO-72)

Staged source-only integration of the lab's routers, switches and
storage-network equipment into the shared Prometheus/Loki pipeline
([VFO-12](https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment),
[VFO-72](https://linear.app/vfondevilla/issue/VFO-72/observability-integrate-network-devices-with-snmp-unpoller-and-syslog)).
Nothing in this component is registered in the management ApplicationSet.
LibreNMS is deliberately **not** deployed; the chosen pipeline is
Prometheus + Loki with Unpoller retained.

## Layout

- `overlays/management/` — staged overlay (not synced):
  - Alloy chart `0.12.0` (Alloy `v1.7.0`) syslog collector (Deployment).
  - `prometheus-blackbox-exporter` chart `12.0.0` (exporter `v0.29.1`).
  - `probes.yaml` — Prometheus Operator `Probe` resources.
  - `prometheusrule.yaml` — availability rules distinguishing
    exporter/collector failure from device-down.
  - `networkpolicy.yaml` — staged Cilium policies with concrete allowlists.
  - `syslog-service.yaml` — LAN LoadBalancer + staged IP pool.
- `tests/` — disposable validation (see below).

The SNMP half of VFO-72 lives in
[`../prometheus-snmp-exporter`](../prometheus-snmp-exporter/README.md)
(chart `6.0.0`, exporter `v0.27.0`), also staged.

## Device inventory, coverage and ownership map

Evidence legend: **measured** = read-only probe during VFO-72 staging
(2026-12-03, from a host on the management LAN); **documented** = repo
evidence; **gate** = unverified live unknown.

| Device | Address | Identity evidence | SNMP auth support (measured) | SNMP owner | Syslog | Probes |
| --- | --- | --- | --- | --- | --- | --- |
| UniFi gateway "Home" | `10.1.0.1` | sysName `Home`, TCP/443 open | v2c responds; v3 agent responds (USM unknown-user report) | snmp-exporter `if_mib` (60 s) | staged listener (format per device = gate) | ICMP, TCP 443 |
| UniFi core switch USW-Pro-Max-48 | `10.1.0.147` | sysName `USW-Pro-Max-48` | v2c responds; v3 agent responds | snmp-exporter `if_mib` (60 s) | staged listener (gate) | ICMP |
| MikroTik CRS305-1G-4S+ | `10.1.0.254` | sysName `MikroTik`, serial `HGW0A9T5001`, RouterOS 7.17.1 (matches `infra/stacks/mikrotik`) | v2c community `public` per repo OpenTofu state; v3 agent responds | snmp-exporter `mikrotik-switch` (60 s) | staged listener (gate) | ICMP, TCP 8728 (documented) |
| TrueNAS `truenas` | `10.1.0.3` | TCP/443 API open | **No SNMP response** — agent not enabled. Device limitation: enabling net-snmp on the NAS is a live change gate | none until enabled | staged listener (gate) | ICMP, TCP 443 |
| Unpoller (UniFi controller API) | `https://10.1.0.1` | active app | n/a (controller API, not SNMP) | unpoller (unchanged, active) | n/a | n/a |
| Lab dependencies (Grafana, ArgoCD, LiteLLM) | `*.fondevilla.io` | HTTP 200 measured in VFO-62 baseline | n/a | n/a | n/a | HTTP 2xx + DNS resolution via kube-dns |
| Disabled test target | `192.0.2.10` (RFC 5737) | reserved, unroutable | n/a | n/a | n/a | ICMP — expected permanent `probe_success == 0` |

One owner per device/poll:

- snmp-exporter owns every SNMP poll (interfaces throughput/errors/discards,
  oper/admin status, speed, sysUpTime; MikroTik CPU/memory/temperature).
- Unpoller owns UniFi controller-API polls (clients, devices, sites). No
  protocol overlap with SNMP.
- blackbox-exporter owns ICMP/TCP/HTTP/DNS availability probes.
- The Alloy syslog collector owns syslog ingestion. No other component may
  bind the syslog listeners.
- Vantage points: probes run from the management cluster network. WAN-path
  visibility is owned by the VPS watchdog (VFO-77), not this component.

## Contracts with dependency PRs

- Loki (VFO-66 PR47): native push `loki.loki.svc:3100/loki/api/v1/push`.
  Indexed stream labels are kept low-cardinality: `service`, `cluster`,
  `environment`, plus `device` (bounded enumeration from the allowlist plus
  `unknown`) and `severity` (8 syslog values). `device`/`severity` are a
  bounded extension of the VFO-66 label set and need VFO-66 review at
  activation. Per-message fields (`syslog_host`, `syslog_facility`,
  `syslog_appname`, `syslog_procid`, `syslog_msgid`) are unindexed
  structured metadata.
- VFO-68 OTLP gateway: **not used** by this component. Syslog goes straight
  to the Loki native push endpoint; no dependency on the still-unconfirmed
  `alloy-otlp-gateway` contract.
- VFO-63 access: no telemetry endpoint of this component is exposed through
  the write proxy or Tailscale. Syslog is LAN-only by design.
- VFO-65 Prometheus: scrape ownership only. The SNMP ServiceMonitors and
  Probe resources are consumed by the existing in-cluster Prometheus; no
  remote-write duplication.

## Normalization decisions

- Severity: syslog PRI is normalized by the collector to severity names
  (`critical`, `notice`, `error`, …) and indexed.
- Timestamps: RFC 5424 events keep the device event time
  (`use_incoming_timestamp`). RFC 3164 timestamps carry no year and the
  pinned Alloy 1.7 incoming-timestamp path yields year-zero entries that
  Loki rejects, so RFC 3164 events are stamped with collector receive time
  (trusted, monotonic). Revisit on Alloy upgrade
  (`rfc3164_default_to_current_year` exists upstream). Device NTP
  correctness is a rollout gate for trusting event times.
- Trusted device identity: the message hostname is mapped through the
  allowlisted enumeration; anything unmapped or spoofed becomes
  `device="unknown"` so spoofed hostnames cannot create unbounded Loki
  streams. Hostname mapping is **not** a security boundary:
  - TCP without TLS: identity is bound to a real TCP session but the
    hostname is still self-declared.
  - UDP fallback: source address and hostname are both spoofable and
    delivery is unacknowledged. UDP is staged only for legacy devices that
    verifiably cannot send TCP; prefer TCP/TLS per device once support is
    verified.
  - The actual transport control is the source-address allowlist
    (`10.1.0.0/24` in the staged NetworkPolicy + `externalTrafficPolicy:
    Local` source preservation). Unauthorized sources are rejected at the
    policy layer where transport permits.
- Listeners: TCP+UDP 60514 (RFC 3164), TCP 60614 (RFC 5424, TLS block
  staged commented). LAN service ports: 514/tcp+udp → 60514, 6514/tcp →
  60614.

## Validation performed (disposable, no live device changes)

`tests/run.sh` (requires `kustomize`, `helm`; optional `promtool`,
`ALLOY_BIN`):

- Both overlays render (`kustomize build --enable-helm`).
- `tests/check_rendered.py`: 40+ structural assertions — bounded scrape
  budgets, secret-backed SNMP config (community only as an ESO template
  placeholder, never in a ConfigMap), lookup/walk OID consistency, probe
  coverage and bounded intervals, alert pairing (exporter-down vs
  device-down), concrete NetworkPolicy allowlists, LB source preservation,
  secret hygiene.
- `promtool check rules`: 6 rules valid (Prometheus 3.1.0 promtool).
- `tests/synthetic_syslog.py`: runs the exact staged Alloy config against a
  local Loki-push capture with synthetic RFC 3164/5424 events of known
  severity/time/source and asserts normalization, unknown-source collapse,
  structured metadata, and absence of credentials. All pass.

Live read-only evidence (SNMP GETs/walks only; no device config changes):

- v2c `public` sysName/sysDescr GETs succeeded on `10.1.0.1`, `10.1.0.147`,
  `10.1.0.254`; v3-capable (USM unknown-user reports); `10.1.0.3` silent.
- `snmp_exporter` v0.27.0 run locally against the live devices with the
  staged `snmp.yml`: `if_mib` returned 235–469 PDUs/device with
  `ifName`/`ifDescr` lookups; `mikrotik-switch` returned interface metrics
  plus `mtxrCpuLoad`, `mtxrMemoryUsage`, `mtxrHealthValue{sensor="cpu-temperature"}=47`.
  Full walks completed in ~0.13–0.25 s (budget: 15 s timeout).

These fixtures prove pipeline behavior, **not** real-device coverage.
Coverage claims require the live gates below.

## Rollout gates (activation order)

Nothing here may be synced until every gate for that step is checked:

1. **Secrets**: create the 1Password item `Network SNMP lab community`
   (field `community`) in the Lab vault. Until then the ExternalSecret is
   not bound and the exporter has no config. Rotate the well-known
   `public` community on the devices (device change gate) and store the
   replacement in the item.
2. **Live cluster state** (VFO-62 gate): confirm Prometheus Operator CRDs,
   the `prom` Prometheus selection of ServiceMonitors/Probes, and free
   ports.
3. **SNMP activation**: register `prometheus-snmp-exporter/overlays/management`
   in the ApplicationSet (or apply), then verify per device:
   `snmp_scrape_pdus_returned > 0`, expected interface set, no
   `SnmpExporterDown`. Confirm interface-label stability over 24 h
   (`ifName` churn check) before trusting dashboards.
4. **Syslog transport**: verify how Cilium LB IPs are announced on the LAN
   (BGP advertisement vs ARP — existing pools: gateway 10.253.0.100-120,
   ingress 10.253.0.131-145, tinkerbell 10.253.0.50) and that
   `10.253.0.150-155` is free; adjust the staged pool if not. Verify
   NetworkPolicy enforcement actually rejects a source outside
   `10.1.0.0/24` (test from a disallowed host).
5. **Per-device syslog cutover**: for each device, verify its syslog format
   (RFC 3164 vs 5424) and TCP/TLS support, configure the device to send to
   the LB IP (device change gate), send one test event, and confirm it in
   Loki with the right `device` and `severity`. Prefer TCP; enable TLS
   listeners only where the device verifiably supports syslog-TLS. UDP
   stays disabled per device unless a documented legacy limitation exists.
6. **Probes**: enable and verify `probe_success == 1` for every real target
   except `test-disabled-target` (which must be 0). Remove or keep the
   `10.1.0.254:8728` TCP probe based on live RouterOS API verification.
7. **Alert routing**: rules are staged; routing waits for the VFO-63 Slack
   webhook replacement. Until then alerts are visible in Prometheus only.
8. **Capacity**: SNMP adds ~3 targets × ~500 series worst case; syslog and
   probe volume must be re-measured against the VFO-62 capacity budget
   before widening intervals down or adding devices.

## Rollback

- Every piece is staged: rollback before activation is `git revert`.
- After activation: remove the ApplicationSet entry / `kubectl delete`
  the component's Application (preserveResourcesOnDelete applies at the
  ApplicationSet level); devices keep sending to a dead listener until
  reconfigured — that is log loss only, no device impact.
- SNMP config changes are secret-only: rotating the 1Password item and
  letting the reloader restart the exporter is the only config path; no
  device-side rollback is needed because this component never writes to
  devices.
- Retain existing integrations (Unpoller, Promtail, current Prometheus/Loki
  scrape paths) unchanged until a measured cutover is agreed; this
  component duplicates none of them.

## Remaining live unknowns

- TrueNAS SNMP is not enabled (no response measured); enabling it is a NAS
  change outside this PR.
- Per-device syslog format/TLS support and hostname values (the mapping
  table uses the measured sysNames as placeholders: `udm.home`,
  `USW-Pro-Max-48`, `mikrotik-crs305`, `truenas` — confirm each device's
  actual syslog hostname at cutover and update the mapping).
- Whether the community `public` has already been rotated on the devices.
- LAN announcement mechanism and free addresses for the staged LB pool.
- Live NetworkPolicy enforcement posture (Cilium policy-enable mode).
- RouterOS API port 8728 live reachability (documented, not measured).
- Grafana dashboards for these metrics are out of scope here (follow-up
  once live series exist).

## Render

From the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/network-telemetry/overlays/management
kustomize build --enable-helm k8s/apps/platform/prometheus-snmp-exporter/overlays/management
```

Do not add either overlay to Argo discovery before the gates above pass.
