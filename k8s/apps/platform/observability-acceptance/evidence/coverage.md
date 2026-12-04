# Coverage and evidence index

Status vocabulary: **source-tested** means a cited repository test or static source review; **live-read-only** means an observation of deployed state without mutation; **accelerated** means a disposable clock/config fixture; **unexecuted/live** means required evidence is absent. None of the entries below is whole-lab acceptance.

| Source category | Intended owner | Signals / unsupported signals | Evidence and state |
|---|---|---|---|
| Management Kubernetes | Prometheus Operator owns cluster metrics; node-scoped Alloy owns container logs; one Alloy event collector owns Events | Metrics, logs, Events, OTLP traces. Unsupported: uninstrumented app internals | PR57 management EventsTLS informer/redaction and F1–F9; PR61 Grafana API/provisioning and backend query tests. Source-tested. Live duplicate-owner audit unexecuted/live. |
| Tenant Kubernetes | One cluster Alloy discovery/scrape owner; node Alloy owns assigned node targets and logs | Metrics/logs/Events/OTLP where enabled. Unsupported: host-level signals not installed | VFO-70 draft PR62 rejected, not accepted; replacement source gates unresolved. No accepted evidence. |
| VPS Kubernetes | Same ownership model; watchdog is independent and not a telemetry collector | Metrics/logs/Events; watchdog heartbeat/alert independent | PR44 watchdog source/tests and AM receiver fixtures source-tested. VFO-70 remains unaccepted. Live independence and outage drill unexecuted/live. |
| Linux and inference hosts | Ansible-managed system Alloy; Kubernetes nodes excluded to avoid duplicate host collection | Host metrics, journal/container allowlists, local OTLP. Unsupported: unspecified log paths and local OTLP activation pending age bound | PR59 root fixes, actual system/user install, idempotence, credential-removal restart, journal fixtures, loopback and preflight profiles source-tested. Hostmetrics and explicit log allowlists staged; live rollout unexecuted. |
| Network devices | Unpoller + configured SNMP exporter for metrics; restricted LAN syslog receiver for logs | SNMP metrics/syslog. Unsupported: device APIs/protocols without exporters and unverified vendor formats | PR54 staged source. Provisioning, policies, TLS, device reachability and real syslog formats unexecuted/live. |
| Applications and LLMs | App SDK/instrumentation → local Alloy → central gateway; LiteLLM capture owns payload upload; reader owns authorized retrieval | Traces, metrics, logs, redacted full payload objects. Unsupported: uninstrumented calls and payloads rejected/redacted by policy | PR56 32 real Hermes loader/hooks/SDK/transport tests; completion means finalization, not success. PR49 56 tests plus Garage integration, CORE_ONLY isolation and actual body-free capture events. Source-tested. Live app acceptance unexecuted. |
| Central observability | Prometheus, Loki, Tempo, Garage; Grafana queries; Alertmanager; VPS watchdog | Backend self metrics and alerts. Unsupported: availability during single-instance/shared TrueNAS failure is accepted gap | PR43 staged Prometheus 3.1/kps68.4.5; PR47 Loki 3.6.7/chart6.55; PR45 Tempo 2.9/chart1.24.4; PR41 Garage 2.6/chart0.10.7; PR61 Grafana 11.4.1 API/provision/restart/prune. Source-tested only. |

## One-owner audit required

Before acceptance, inventory every cluster, node, host, device, application and signal. Record source identifier, configured owner, active owner, collection path, labels, last-seen timestamp, duplicate check and evidence link. Require exactly one active scrape owner and one active log reader per source. For each unsupported signal, record why, impact, owner and an explicit acceptance or remediation decision. A configured target alone is not proof of collection.

## Reviewed dependency source index (2026-12-04)

| Draft | Reviewed source and bounded result | Open evidence |
|---|---|---|
| PR37 baseline | `01cdebe63ecf`; 23.15 GiB Prometheus includes 18.12 GiB snapshots; not TSDB growth | Live API/Argo/resources/rates/fsync unverified |
| PR39 access | `2582312f3d6e` | Secret rotation/revocation, live policies/access open |
| PR41 Garage | `86fac69ad595`; disposable bootstrap/lifecycle/key tests | Physical 7-day GC, fsync, rescheduling live gates |
| PR43 Prometheus | `e7c2f6870b64`; staged migration/30d/exemplars/receivers | Capacity/fencing/history/rollback open |
| PR47 Loki | `4ae298511a15`; raw MinIO disks are not portable Garage object sets | Live migration and 14-day deletion open |
| PR45 Tempo | `f4a069bc4509`; 5 MiB cap can hide rejection | Seven-day elapsed deletion open |
| PR52 gateway | `7717fb81f1bb38b0d28701ab0f2a231ea960aace`; `TELEMETRY_CONTRACT.md` authoritative | Fixture identities 4328/4338 not inventory; retry duration not total queue-age guarantee; five-minute source expiry/link-attribute sanitation mandatory |
| PR57 management | `1aafc3c5a238441a37ab5d06974ca885a77fd3c9`; actual EventsTLS informer/redaction, CHOWN init, per-release state, F1–F9 | Talos/PSS/policy/capacity/live parity open; GitGuardian failure has no details, not classified |
| PR59 hosts | `5e1ba50790c4b7cce6b8a42c447bf1a0fb9167c2`; source checks above | Hostmetrics/log allowlists staged; local OTLP forwarding activation rejected pending full age bound |
| PR54 network | `38f077efa4fa` | Device provisioning/LB/policies/syslog formats/TLS live |
| PR49 payload | `4ae5494e2b18e15b5334d1545ed796038a479eea`; 56 tests and Garage integration; selected dual ingress 11 manifest checks pass | Still unregistered; reader metrics custom names without `_total`; writer native counters have `_total` |
| PR56 instrumentation | `485acadf0fad33f59429ca4f698cc46193538955`; 32 Hermes tests | Turn completed means finalization, not success; GitGuardian failure unresolved/no details |
| PR61 Grafana | `615d9c4c78cbabb957ca28dd16d16ccf15c72d60`; 23 tests incl actual Grafana API and PR49 events/backend queries; access docs static checks | Browser/live sidecars/actual UIDs/canonical reader hostname open |
| PR44 watchdog | `7cee3c5b3968`; 36 tests + real AM 0.28 receiver | Native webhook `vps-watchdog`, 4 KiB max, 8 alerts, zero `endsAt` normal, receive-age; remove watchdog -> null route |
| PR62/VFO-70 | Rejected; not accepted | Discovery/PSS/WAL/TLS/selfmetrics/AppSet issues; replacement pending, no inferred URL |
| PR64/VFO-76 | Rejected; not accepted | OperatorSecret schema, healthy Hermes false positives, cross-source inhibition, incorrect reader/AM metric names, missing scrape/inventory; replacement pending |

All refs identify reviewed source snapshots, not merged or live behavior. The configured retention targets are metrics 30d, logs 14d, traces and payload access 7d; initial trace sampling 100%. TrueNAS is a shared failure dependency; single instances and observable gaps/downtime are accepted architecture limits. Both Grafana and payload reader require authenticated HTTPS on LAN and Tailscale, without public/WAN exposure. Canonical DNS/TLS/browser routing, Cilium source allowance (absent in reader base policy), tailnet ACLs, 200/401/410 and WAN-denial checks remain live gates. Reader 410 means expired retrieval attempt, not physical deletion. Capture spans can retain pending/failed refs; reader result is authoritative.
