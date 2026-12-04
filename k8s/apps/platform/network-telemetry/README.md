# Network device telemetry (VFO-72)

Source-only staged integration for the management Prometheus/Loki pipeline.
Neither overlay is registered for Argo discovery. No device, NAS, secret store,
or running cluster has been changed. LibreNMS is not deployed; the existing
Unpoller remains the only owner of UniFi controller API polls.

## Components and ownership

| Component | Owner and behavior |
| --- | --- |
| SNMP | `prometheus-snmp-exporter` chart 6.0.0 / exporter v0.27.0, one SNMP poll owner per device, 60s interval / 15s timeout. ExternalSecret provides a JSON/YAML encoded community and an optional separately composed authPriv profile. |
| Syslog | Alloy chart 0.12.0 / Alloy v1.7.0. TCP RFC3164 on LAN port 514 and TLS RFC5424 on 6514. True TCP peer IP maps to a bounded device enum; declared hostname never establishes identity. |
| Probes | Blackbox chart 12.0.0 / exporter v0.29.1 from the management cluster network. ICMP, TCP, direct HTTP health endpoints and in-cluster DNS. |
| Rules | PrometheusRule monitors blackbox, Alloy and SNMP exporter self-scrapes separately from target failures, and detects each expected probe series disappearing. |

SNMP exporter owns SNMP polls. Unpoller remains unchanged and owns UniFi API
polls. The Alloy syslog listener is the sole syslog ingestion owner. The
blackbox exporter owns availability probes. No automatic application
registration is included.

## Inventory evidence and limits

Evidence labels distinguish measured observations from assumptions and gates.
Measured observations were read-only probes from the management LAN on
2026-12-03; they do not prove future reachability or configuration.

| Device/service | Address | Measured facts | Staged owner / current limit |
| --- | --- | --- | --- |
| UniFi gateway (`Home`) | `10.1.0.1` | v2c GET responds; v3 agent responds with an unknown-user discovery result; TCP/443 open. | SNMP exporter `if_mib`; syslog source-IP map; ICMP and TCP/443. Authenticated v3 is unproven. |
| UniFi core switch (`USW-Pro-Max-48`) | `10.1.0.147` | v2c GET responds; v3 agent responds. | SNMP exporter `if_mib`; syslog source-IP map; ICMP. Authenticated v3 is unproven. |
| MikroTik CRS305 | `10.1.0.254` | sysName `MikroTik`, serial `HGW0A9T5001`, RouterOS 7.17.1 match repository inventory; v2c responds; v3 agent responds. Read-only exporter walk previously returned interfaces, CPU/memory and CPU temperature. | SNMP exporter `mikrotik-switch`; syslog source-IP map; ICMP and documented RouterOS API TCP/8728 (live reachability remains a gate). Authenticated v3 is unproven. |
| TrueNAS | `10.1.0.3` | TCP/443 open; no SNMP response observed. | No SNMP poll until agent enablement is explicitly approved. ICMP/TCP/443 probes. Not in syslog source allowlist until confirmed as a sender. |
| Grafana, LiteLLM, Argo CD | private FQDNs in probe resources | Direct endpoint behavior must be confirmed at activation. | HTTP 2xx, login body rejection and DNS A-answer probes from the cluster. |

**Measured v3 agent discovery is not authenticated SNMPv3 authPriv proof.**
No authenticated v3 scrape is claimed. The optional composer adds explicit version-3 SHA/AES authPriv fields only
when requested, and leaves all ServiceMonitors unchanged. The regular overlay
requires no v3 item. Each device must be tested with approved credentials
before selecting the profile. The v2c profile is an explicit fallback and remains
gated on rotating the well-known community and storing it in 1Password. No
community or authPriv credential is committed here.

## Syslog trust, TLS and Loki contract

- TCP peer addresses are mapped to `unifi-gateway`, `unifi-core-switch`, or
  `mikrotik-storage-switch`; every other source maps to `unknown`. A known
  hostname sent by a different TCP peer remains `unknown`.
- The Cilium ingress allowlist contains only `10.1.0.1/32`, `10.1.0.147/32`
  and `10.1.0.254/32`. The LAN LoadBalancer uses
  `externalTrafficPolicy: Local` to preserve the peer address. Real Cilium
  enforcement and source preservation still need live verification.
- Port 6514 terminates actual TLS for RFC5424 using `/etc/syslog-tls/tls.crt`
  and `tls.key`, mounted from the `syslog-tls` ExternalSecret. The `Network
  syslog TLS` 1Password item must contain those properties before the Alloy
  deployment is applied. The TLS listener is not plaintext mislabeled as TLS.
  Server-side TLS encrypts transport; source-IP policy remains the identity
  control. Client certificate authentication is not configured.
- UDP is disabled. If an inventoried legacy device proves it can only send
  UDP, add that specific sender's `/32` and document the limitation before
  enabling it. UDP source IP and declared hostname can be spoofed, and delivery
  is unacknowledged; hostname-based trust must never be used for UDP.
- Common credential assignments, quoted values and bearer tokens in message
  bodies are redacted, including short values; quoted JSON remains parseable.
  Credential-shaped hostname/appname/procid/msgid metadata is replaced as a
  whole. This is best-effort pattern matching, not protection for arbitrary
  secrets in free text; devices must not intentionally log secret material. Device, severity, hostname, source IP and per-message fields
  are Loki structured metadata, not indexed stream labels. Indexed labels stay
  within the existing native contract: `service`, `cluster`, and
  `environment` (Loki may add bounded built-in labels such as `service_name`
  and `detected_level`).
- Logs use the native endpoint `http://loki.loki.svc:3100/loki/api/v1/push`.
  A minimal staged NetworkPolicy in the Loki namespace adds only the
  `network-telemetry` Alloy sender on TCP/3100 to the existing VFO-63/VFO-66
  backend policy. It does not import or replace that policy.
- The Alloy process has bounded CPU/memory; Loki writes use a 1 MiB batch,
  1-second batch wait, 10-second remote timeout and five bounded retries.
  There is no durable local queue, so Loki outages can lose logs after retry
  exhaustion. The Alloy `/metrics` ServiceMonitor and self-scrape alerts expose
  collector health. The policy explicitly permits Prometheus on TCP/12345.

RFC5424 event timestamps are retained. Alloy v1.7's RFC3164 parser cannot
reliably infer the year; RFC3164 entries use collector receive time. Device NTP
and per-device RFC format remain rollout checks.

## Validation

`tests/run.sh` renders both staged overlays, checks generated ServiceMonitor
job labels and Probe series identity, verifies SNMP template escaping, and
runs `promtool check rules` plus rule-unit cases. Optional runtime variables
run the exact pinned components:

```sh
ALLOY_BIN=/path/to/alloy-v1.7.0 \
LOKI_BIN=/path/to/loki-v3.6.7 \
BLACKBOX_BIN=/path/to/blackbox_exporter-v0.29.1 \
SNMP_EXPORTER_BIN=/path/to/snmp_exporter-v0.27.0 \
PROMETHEUS_BIN=/path/to/prometheus-v3.1.0 \
  k8s/apps/platform/network-telemetry/tests/run.sh
```

Runtime coverage includes:

- Blackbox v0.29.1 `--config.check`, plus disposable DNS answers: valid A,
  empty NOERROR, CNAME instead of A and NXDOMAIN. HTTP checks cover a direct
  health response, 302 login redirect and a 200 login body.
- Alloy v1.7.0 with a real ephemeral TLS certificate and Loki v3.6.7 receiving
  the actual native push format. Tests exercise TCP source mapping, known-host
  impersonation from the wrong peer, unknown-source collapse, body and hostname
  secret redaction, indexed-label cardinality, structured metadata queries and
  RFC5424 timestamps.
- Real Go-template/Sprig evaluation via Helm and SNMP exporter v0.27.0 loading
  the resulting configuration with quoted/backslash credentials. CR/LF input
  is rejected by the template itself. The base config succeeds without any v3
  fields; optional authPriv composition is tested separately. Live ESO and
  authenticated v3 against a device remain unverified.
- Prometheus 3.1.0 against a loopback exporter fixture proves three independent
  device `up`/`scrape_*` identities plus exporter self-health. Target relabels,
  rather than metric-only relabels, establish those identities.
- `promtool test rules` exercises collector self-scrape failure, target
  failure, one missing expected probe target, the sysUpTime threshold, and
  SNMP target failures separated from (and suppressed during) exporter failure.
  ServiceMonitor job labels are checked against the actual pinned chart render.

Live SNMP observations recorded above came from read-only evidence during the
prior staging review; the disposable runtime suite makes no device requests.
No synthetic test proves real device syslog, Cilium enforcement, or cluster
synchronization.

## Activation gates

Keep both overlays unregistered until the relevant gates pass:

1. Confirm VFO-62 Prometheus Operator selection, namespaces, capacity and
   current cluster state. Keep every ServiceMonitor job name aligned with the
   rendered chart labels.
2. In 1Password, create/verify the SNMP community item and rotate the known
   community on devices through the separately approved device-change process.
   Create the v3 authPriv item only after per-device support and credentials are
   verified. Do not select `lab-v3-authpriv` before that evidence exists.
3. Confirm expected SNMP interface/resource metrics and stable interface labels
   for 24 hours. TrueNAS requires a separate approved SNMP-agent change.
4. Confirm the syslog TLS certificate item, device format/TLS capability and
   expected sender IPs. Create the staged LoadBalancer only after checking
   `10.253.0.150-155` is free and the pool's LAN announcement mode. Test that an
   unlisted LAN source is rejected by Cilium.
5. Send one synthetic device event per configured sender and query Loki for
   correct source-derived device metadata, severity, timestamp, and redaction.
   Keep UDP disabled unless its specific device gate is approved.
6. Confirm every blackbox target and DNS name from the management vantage. The
   RFC5737 disabled target is excluded from production; add it manually only
   for a short acceptance exercise and remove it afterward.
7. Confirm VFO-63 alert routing before relying on notifications. Alerts are
   visible in Prometheus while routing remains unconfigured.
8. Re-measure scrape/log volume against the VFO-62 capacity budget before
   adding devices or increasing collection frequency.

The VFO-63 Loki NetworkPolicy compatibility resource and all other objects stay
staged with this component. Source preservation and Cilium enforcement remain
live gates. Existing Unpoller and SNMP ownership boundaries remain unchanged.

## Rollback

Before activation, revert the source change. After activation, remove the
component registration and reconfigure any device already pointed at the syslog
LoadBalancer; a removed receiver otherwise causes log loss. The SNMP exporter
reads only its ESO-managed Secret and does not write to devices.
