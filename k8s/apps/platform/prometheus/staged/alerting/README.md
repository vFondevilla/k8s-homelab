# VFO-76 staged alerting and Slack delivery

Source-only staged composition for [VFO-76](https://linear.app/vfondevilla/issue/VFO-76/observability-configure-actionable-alerts-and-slack-delivery)
under the [VFO-12](https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment)
umbrella. Nothing here is deployed, registered with Argo, or sent to Slack.
No live gate (Slack replacement/revocation, 1Password provisioning, VPS
tailnet identity, cluster sync) is claimed as passed by this draft.

## Composition with reviewed drafts

- **One Alertmanager config.** `../alertmanager-secret-bootstrap/external-secret.yaml`
  is the complete composed `alertmanager.yaml` template delivered through
  the PR39/VFO-63 mechanism (`configSecret: alertmanager-slack-config` +
  `useExistingSecret: true` in `overlays/management/values.yaml`). It
  supersedes PR39's minimal bootstrap template at the same path; compose
  by taking this version. There is no competing chart-managed
  `alertmanager.config` and no second Alertmanager config Secret.
- **PR44/VFO-77 heartbeat.** The `vps-watchdog` receiver implements the
  reviewed behavioral contract (native webhook version 4, `send_resolved:
  false`, `max_alerts: 8`, `group_wait: 0s`, 1m group/repeat, redirects
  disabled, Bearer `credentials_file` from the gated ESO-mounted Secret). The
  Watchdog route is first and replaces the previous Watchdog-to-null
  routing; nothing may match Watchdog before it.
- **PR54/VFO-72 network rules** (`network-telemetry` PrometheusRule) are
  reused, not duplicated. This config only adds the Alertmanager-side
  inhibition that complements their expression-level exporter-health
  guards.
- **VFO-58 Home Assistant** keeps its own feature backlog (connectivity,
  backups, renewals, cost). This draft provides the shared severity
  labels, routing tree, silence procedures and runbook
  annotation style that VFO-58 rules can route through; no HA-specific
  rule is duplicated here.

## Routing and severity model

| severity | receiver | group_wait | group_interval | repeat | mute policy |
| --- | --- | --- | --- | --- | --- |
| critical (root) | `slack-default` | 30s | 5m | 4h | explicit silences only |
| warning | `slack-warning` | 2m | 15m | 12h | none by default |
| info | `slack-info` | 2m | 1h | 24h | none by default |
| Watchdog | `vps-watchdog` | 0s | 1m | 1m | never |

Grouping is `alertname + cluster` (Watchdog: `alertname` only). All Slack
receivers send resolved notifications. Inhibition collapses one root
cause to one notification: critical suppresses same-`alertname`
warning/info only on the same source (cluster, host, instance and namespace);
an unrelated warning on that source stays visible. Collector-down suppresses its downstream drop/age alerts;
`BlackboxExporterDown` suppresses `NetworkDeviceUnreachable`;
`VpsWatchdogScrapeDown` suppresses watchdog age/pending alerts; volume
critical suppresses its warning. **Watchdog is never inhibited or
muted**: silencing or inhibiting Watchdog intentionally makes the
independent VPS raise an outage alert, so coordinate any Watchdog
maintenance with the VPS operator.

Maintenance procedures (silence one alert and verify after planned work)
are in [RUNBOOK.md](RUNBOOK.md).

## Rule inventory and basis labels

`rules/telemetry-pipeline.yaml` stages five groups. Every alert carries
`basis`:

- `invariant` — operational failure observations (collector scrape down,
  observed drops, integrity failures, notification failures).
- `contract` — bounds taken from a reviewed contract (Hermes queue age;
  watchdog tick staleness).
- `provisional` — selected thresholds without an accepted measurement
  baseline: queue occupancy 80%, volume free-space 10%/5%, Hermes error
  ratio, payload-reader upstream error bound, host inventory timing, and
  rule hold (`for`) durations.

Metric names come only from reviewed/pinned evidence: PR52 gateway
(`otelcol_exporter_queue_size/capacity`,
`http_client_request_body_size_bytes_count{error_type!=""}`,
`tempo_discarded_spans_total`, `loki_discarded_samples_total`), PR57 (`loki_write_dropped_entries_total`
with the `alloy` namespace service identities), PR49
(`litellm_payload_capture_*_total`, `llm_payload_reader_integrity_failure`,
`llm_payload_reader_upstream_error`; the reader names have no `_total` suffix),
PR56 (`hermes_agent_operations_total{operation,outcome}`,
`lab_otel_*`, `hermes_telemetry_observer_failures_total`), PR44
(`vfo77_watchdog_*`, including the 300s PR44 heartbeat receive-age bound), and Prometheus/kubelet core series.

Deliberately **not** staged, with reasons:

- Garage-internal metric names: PR41 requires recording actual series
  from the live `/metrics` at gate G6 first. Garage is covered via PVC
  capacity (RF1 full volume = write outage) and the runbook.
- Loki compactor/retention and Tempo block-retention metric names:
  PR47/PR45 require identifying them from the running pinned endpoints.
  Query-based retention checks are in the runbook until then.
- Tenant/VPS Kubernetes cluster absence rules: accepted cluster names
  and remote-write label identity are pending VFO-62 inventory and VFO-70
  onboarding. Add a per-cluster `absent(up{...})` rule only after those
  accepted identities are supplied.
- Inference (Halogen) availability/latency thresholds: no accepted
  baseline exists; inventing them would page on healthy zeros.
- GPU telemetry absence: unsupported on llm01 (AMD) per PR59 and not a
  failure. A missing unsupported metric is neither a healthy zero nor an
  incident.

Absence vs zero: `up == 0` means a known scrape target failed; `absent(up{...})`
means no matching target series exists. Both semantics are staged for the
management gateway, log/events collectors and VPS watchdog. The per-host
rule is a copyable, non-active template outside `rules/`, with unresolved
host and node placeholders. Copy one target into a host-specific overlay
only after inventory acceptance; add a per-node Alloy DaemonSet rule only
if PR57's scraped `up` labels expose a verified node identity. Never infer
one from an IP or activate a list of unaccepted hosts. Missing samples are
not assumed to be zero, and unsupported sources such as GPU
metrics on llm01 have no alert.

## Expected detection and delivery delays

Central path: Prometheus evaluates every 30s, then the rule `for`
duration, then the route `group_wait`, then Slack delivery (seconds).
Examples: `TelemetryGatewayDown` ≈ 5m `for` + 30s group_wait + eval ≈
6m. A 10m `increase()` window is a lookback, not a 10m detection delay:
a counter increase can become visible on the next evaluation. Route group
wait adds its configured delay. Silences take effect within about a minute
of creation.

Heartbeat path: Watchdog reaches the VPS within ~1m of firing
(`group_wait: 0s`, 1m repeat). Loss of the heartbeat is detected by the
VPS receive-age timeout after Alertmanager stops refreshing the alert
(Alertmanager's upstream expiry contributes after Prometheus stops;
firing alerts carry the zero `endsAt` that Alertmanager 0.28 emits).
The combined expiry + receiver delay must be measured live per the PR44
contract; this draft does not claim a number.

Central Alertmanager cannot report its own total management-cluster
failure. That gap is covered only by the independent VPS watchdog
(PR44/VFO-77); no rule here claims otherwise.

## Rollout and rollback (all live gates, none executed here)

1. VFO-63 gate: provision the replacement Slack webhook in 1Password
   (`Alertmanager Slack Webhook` / `webhook_url`) and revoke the
   previously committed webhook. Removing it from Git does not revoke it.
2. Provision the heartbeat bearer token to 1Password and to
   `/etc/vps-watchdog/secrets.env` on the VPS (PR44 runbook). Verify the
   tailnet hostname and server certificate chain. The Alertmanager route
   verifies the public Tailscale certificate against system roots; use a
   mounted reviewed CA if private PKI is selected. Reject the hostname
   placeholder. The ScrapeConfig maps PR44 metrics to `job="vps-watchdog"`
   and `host_name="vps"`; verify those labels against `/metrics`.
3. Preserve the PR39 single secret-backed config and rollback to the
   last-known-good Secret-backed config; never restore the revoked
   hardcoded webhook. Keep the token mount patch
   (`alertmanager-token-mount.gated.yaml`) and
   `scrapeconfig-vps-watchdog.gated.yaml` out of active composition until
   both token Secret and endpoint prerequisites pass.
4. After endpoint and trust verification, reconcile the heartbeat token
   ExternalSecret, wait for Ready and enable its gated mount. Verify the
   mounted token file exists without printing its value. Then apply the
   composed Slack config ExternalSecret after the replacement webhook is
   provisioned; wait for Ready before syncing the config values cutover.
   This remains one complete config. Do not select the watchdog config
   before its token mount and private HTTPS endpoint are ready.
5. Enable the gated ScrapeConfig. Verify `/metrics` labels, scrape health and heartbeat age;
   test synthetic delivery against the actual PR44 receiver locally.
6. Apply the `rules/` PrometheusRules after staged schema checks pass. Add
   only host-specific absence rules for accepted inventory entries.
7. Watch `alertmanager_notifications_failed_total` and the VPS
   `vfo77_watchdog_*` series for the first 24h; retune provisional
   thresholds against measured behavior.

Rollback: keep `configSecret: alertmanager-slack-config` and
`useExistingSecret: true`. Restore the last-known-good PR39 ExternalSecret
template from its source revision, reconcile it, and verify
`alertmanager_config_last_reload_successful == 1`; delete the staged
PrometheusRule CRs if needed. `deletionPolicy: Retain` retains the Secret
when its ExternalSecret is removed. Never restore the revoked hardcoded
webhook. Source gates passing does not imply live alert acceptance; VFO-78
owns end-to-end acceptance.

## Validation performed (source-only)

`tests/run.sh` with pinned tools — promtool 3.1.0, Alertmanager/amtool
0.28.0, Helm + chart 68.4.5, Prometheus Operator chart CRDs and ESO chart
2.4.1 CRD schema. Set `WATCHDOG_SOURCE_PATH` to the reviewed PR44
`watchdog.py` when enabling the local receiver e2e:

- `promtool check rules` and `promtool test rules` (firing, resolved,
  absence vs presence, healthy zero vs drops, completed Hermes turns,
  errors, zero/absent samples, and independent source labels).
- `amtool check-config` on the composed config with a fake webhook.
- Chart render is validated against the pinned Alertmanager and
  PrometheusRule CRD schemas; the base render wires `configSecret:
  alertmanager-slack-config` and has no gated token mount. A second render
  applies the gated token mount patch and validates its string-list Secret
  field against the CRD. No competing Alertmanager Secret is rendered, and
  the chart's always-firing `Watchdog` rule remains present. The staged
  ScrapeConfig is validated against its pinned schema; a test confirms it
  remains unreferenced by the active overlay while its endpoint placeholder
  is present.
- Both ExternalSecrets validate against the ESO 2.4.1 CRD schema.
- A real Alertmanager 0.28 run against a loopback Slack sink and the actual
  PR44 receiver source bound to loopback proves direct HTTP 202 and
  Alertmanager failure/recovery delivery. It checks webhook version 4 and
  zero `endsAt`, no Watchdog to Slack, <=4 KiB heartbeat body,
  source- and alert-specific inhibition (including an unrelated warning
  on the same source), warning/info routing and resolved
  delivery. After a deliberately failed synthetic delivery, the test
  scrapes Alertmanager's actual `/metrics` response to confirm the
  `integration` label and failure count. Alertmanager timing is shortened
  only in the temporary test config. No real Slack, VPS or lab endpoint is
  contacted.

Thresholds are provisional unless labeled contract or invariant: free
space below 10%/5%, queue occupancy above 80%, and Hermes rates are chosen
review points, not measured properties. Garage free space below 5% is a
pressure signal, not proof writes stopped; PR41 identifies a full RF1
volume as the outage condition. The generic PVC alert covers Garage once,
so there is no duplicate Garage critical rule. Physical deletion remains
separate from reader 410 attempts. A failed queue send must be correlated
with backend discard metrics and safe operational logs; queue occupancy
alone does not prove loss or delivery. No full-lab detection delay has
been measured.

Payload reader access has been selected as authenticated HTTPS on both
LAN and Tailscale. DNS, certificate/TLS identity, Cilium ACL and WAN
denial remain live gates owned by the payload reader work; this alerting
draft does not assert those checks passed.
