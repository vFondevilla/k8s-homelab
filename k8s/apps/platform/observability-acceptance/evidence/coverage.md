# Coverage and evidence index

Status vocabulary: **source-tested** means a cited repository test or static source review; **live-read-only** means an observation of deployed state without mutation; **accelerated** means a disposable clock/config fixture; **unexecuted/live** means required evidence is absent. None of the entries below is whole-lab acceptance.

| Source category | Intended owner | Signals / unsupported signals | Evidence and state |
|---|---|---|---|
| Management Kubernetes | Prometheus Operator owns cluster metrics; node-scoped Alloy owns container logs; one Alloy event collector owns Events | Metrics, logs, Events, OTLP traces. Unsupported: uninstrumented app internals | PR57 management EventsTLS informer/redaction and F1–F9; PR61 Grafana API/provisioning and backend query tests. Source-tested. Live duplicate-owner audit unexecuted/live. |
| Tenant Kubernetes | One cluster Alloy owns kubelet/cAdvisor/KSM scrapes and Events; node Alloy owns local pod logs and its own operational metrics | Metrics/logs/Events. OTLP forwarding candidate unselected pending a total-age bound | PR68 replaces rejected PR62: rendered admission/schema checks, actual discovery with CA/SAN positive/negative fixtures, central collector self-metrics and accepted native remote-write restart-gap evidence. Source-tested; live inventory, CSI/PSS/CNI and lifecycle gates open. |
| VPS Kubernetes | Same Kubernetes ownership model; PR59 owns host resources, and the independent watchdog observes failures | Metrics/logs/Events; watchdog heartbeat/alert independent | PR68 Kubernetes source fixtures plus PR44 watchdog and PR67 real AM receiver fixtures. Source-tested. Live independence and outage drill unexecuted/live. |
| Linux and inference hosts | Ansible-managed system or user Alloy; PR59 owns VPS host resources while VFO-70 owns its Kubernetes workloads/kubelet signals. Talos members remain with cluster collection | Host metrics and explicit journal/file allowlists. Unsupported: unspecified log paths, llm01 Halogen user journal until configured, local OTLP forwarding activation pending total age bound | PR59 root fixes, actual system/user install, idempotence, credential-removal restart, journal fixtures, loopback and preflight profiles source-tested. Single-owner handoff from existing central scrapes and live rollout unexecuted. |
| Network devices | Unpoller + configured SNMP exporter for metrics; restricted LAN syslog receiver for logs | SNMP metrics/syslog. Unsupported: device APIs/protocols without exporters and unverified vendor formats | PR54 staged source. Provisioning, policies, TLS, device reachability and real syslog formats unexecuted/live. |
| Applications and LLMs | PR56 deadline-aware app transport → authenticated private gateway; LiteLLM capture owns payload upload; reader owns authorized retrieval. PR59 local OTLP forwarding remains gated | Traces, metrics, logs, redacted full payload objects. Unsupported: uninstrumented calls and payloads rejected/redacted by policy | PR56 32 real Hermes loader/hooks/SDK/transport tests; completion means finalization, not success. PR49 56 tests plus Garage integration, CORE_ONLY isolation and actual body-free capture events. Source-tested. Live app acceptance unexecuted. |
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
| PR52 gateway | `202fe7ff2ad8abecb8d76b739e8d1bc0c011ca30`; `TELEMETRY_CONTRACT.md` authoritative; native restart-gap decision recorded | Fixture identities 4328/4338 not inventory; retry duration not total queue-age guarantee; five-minute source expiry/link-attribute sanitation mandatory |
| PR57 management | `1aafc3c5a238441a37ab5d06974ca885a77fd3c9`; actual EventsTLS informer/redaction, CHOWN init, per-release state, F1–F9 | Talos/PSS/policy/capacity/live parity open. GitGuardian incident 42689755: Generic Password, historical synthetic fixture in `alloy/tests/run-runtime.py:337`, commits `4ac7676`/`edf2747`; absent in current source, external failure not cleared |
| PR59 hosts | `413229df95c7c0989c6b3fd479f00c320ff53337`; source checks above; native restart-gap decision recorded | Hostmetrics/log allowlists staged; local OTLP forwarding activation rejected pending full age bound; persistent WAL does not promise restart replay |
| PR54 network | `38f077efa4fa` | Device provisioning/LB/policies/syslog formats/TLS live |
| PR49 payload | `4ae5494e2b18e15b5334d1545ed796038a479eea`; 56 tests and Garage integration; selected dual ingress 11 manifest checks pass | Still unregistered; reader metrics custom names without `_total`; writer native counters have `_total` |
| PR56 instrumentation | `485acadf0fad33f59429ca4f698cc46193538955`; 32 Hermes tests | Turn completed means finalization, not success; GitGuardian failure unresolved/no details |
| PR61 Grafana | `615d9c4c78cbabb957ca28dd16d16ccf15c72d60`; 23 tests incl actual Grafana API and PR49 events/backend queries; access docs static checks | Browser/live sidecars/actual UIDs/canonical reader hostname open |
| PR44 watchdog | `7cee3c5b3968`; 36 tests + real AM 0.28 receiver | Native webhook `vps-watchdog`, 4 KiB max, 8 alerts, zero `endsAt` normal, receive-age; remove watchdog -> null route |
| PR68/VFO-70 | `84c7199fe16082fb34deead6faf4a4de2cc6f579`; replacement for PR62; pinned render/schema/discovery/TLS/runtime checks; CSI filesystem group and a probe distinguishing running-process buffering from accepted restart gaps | Retained WAL did not deliver historical samples after recreation; no restart replay claim. Live PVC ownership/binding/sizing, Talos/PSS, CNI/credentials, kubelet trust and single-owner lifecycle remain gates; candidate OTLP unselected |
| PR67/VFO-76 | `c56082fcedb0a9a6da3e3b2cac2a8e26c250125a`; replacement for PR64; pinned rules/schema/render and real Alertmanager → PR44 receiver checks; same-source unrelated-warning protection | Secret readiness/mount order, private endpoint, Slack revocation/delivery, live labels, per-source inventory and provisional thresholds remain gates |

All refs identify reviewed source snapshots, not merged or live behavior. The configured retention targets are metrics 30d, logs 14d, traces and payload access 7d; initial trace sampling 100%. TrueNAS is a shared failure dependency; single instances and observable gaps/downtime are accepted architecture limits. Both Grafana and payload reader require authenticated HTTPS on LAN and Tailscale, without public/WAN exposure. Canonical DNS/TLS/browser routing, Cilium source allowance (absent in reader base policy), tailnet ACLs, 200/401/410 and WAN-denial checks remain live gates. Reader 410 means expired retrieval attempt, not physical deletion. Capture spans can retain pending/failed refs; reader result is authoritative.

GitGuardian screenshots identify both historical PR57 occurrences and show zero files requiring code fixes. They do not identify PR56's external failure. Neither check is treated as cleared, and no secret values belong in this index.

On 2026-12-04 the user explicitly accepted native Alloy remote-write restart gaps for the first rollout. The pinned 1.22.0 fixture retained outage samples in the WAL but did not deliver them after recreation. A passing fixture now reproduces this documented limitation and verifies fresh collection resumes; it does not establish replay durability. See [the bounded reproduction and decision](native-remote-write-restart.md). Preserve storage and age controls, and measure gaps through source absence/restart and synthetic continuity checks. Do not infer the number of skipped historical samples from an empty queue or zero drop counter.

## Component procedures

Use the reviewed draft's procedure and record its exact revision in each live report. These links identify reviewable source; no procedure has been executed in the lab by VFO-78.

| Area | Source and procedure |
|---|---|
| Private ingress, credentials and WAN denial | [PR39](https://github.com/vFondevilla/k8s-homelab/pull/39), `observability-ingress/RUNBOOK.md` |
| Garage volumes, expiry and recovery limits | [PR41](https://github.com/vFondevilla/k8s-homelab/pull/41), `garage/README.md` |
| Prometheus storage migration/fencing | [PR43](https://github.com/vFondevilla/k8s-homelab/pull/43), `prometheus/migration/` |
| Loki history and object-store cutover | [PR47](https://github.com/vFondevilla/k8s-homelab/pull/47), `loki/migration/README.md` |
| Tempo WAL, oversized traces and retention | [PR45](https://github.com/vFondevilla/k8s-homelab/pull/45), `tempo/README.md` |
| Source identity, freshness and redaction | [PR52](https://github.com/vFondevilla/k8s-homelab/pull/52), `alloy-otlp-gateway/TELEMETRY_CONTRACT.md` |
| Collector ownership and rollback | [PR57](https://github.com/vFondevilla/k8s-homelab/pull/57), `alloy/staged/`; [PR59](https://github.com/vFondevilla/k8s-homelab/pull/59), `ansible/roles/alloy/README.md` |
| Tenant/VPS Kubernetes onboarding and ownership | [PR68](https://github.com/vFondevilla/k8s-homelab/pull/68), `alloy-tenant/README.md` |
| Payload access and application transport | [PR49](https://github.com/vFondevilla/k8s-homelab/pull/49), `workloads/llm-payloads/README.md`; [PR56](https://github.com/vFondevilla/k8s-homelab/pull/56), `workloads/app-instrumentation/README.md` |
| Alert delivery and independent outage detection | [PR67](https://github.com/vFondevilla/k8s-homelab/pull/67), `prometheus/staged/alerting/RUNBOOK.md`; [PR44](https://github.com/vFondevilla/k8s-homelab/pull/44), `watchdog/vps/RUNBOOK.md` |
