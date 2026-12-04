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
  `alertmanager.config` and no second Secret.
- **PR44/VFO-77 heartbeat.** The `vps-watchdog` receiver implements the
  reviewed fragment verbatim (native webhook version 4, `send_resolved:
  false`, `max_alerts: 8`, `group_wait: 0s`, 1m group/repeat, redirects
  disabled, Bearer `credentials_file` from the ESO-mounted Secret). The
  Watchdog route is first and replaces the previous Watchdog-to-null
  routing; nothing may match Watchdog before it.
- **PR54/VFO-72 network rules** (`network-telemetry` PrometheusRule) are
  reused, not duplicated. This config only adds the Alertmanager-side
  inhibition that complements their expression-level exporter-health
  guards.
- **VFO-58 Home Assistant** keeps its own feature backlog (connectivity,
  backups, renewals, cost). This draft provides the shared severity
  labels, routing tree, maintenance/silence conventions and runbook
  annotation style that VFO-58 rules can route through; no HA-specific
  rule is duplicated here.

## Routing and severity model

| severity | receiver | group_wait | group_interval | repeat | muted by schedule |
| --- | --- | --- | --- | --- | --- |
| critical (root) | `slack-default` | 30s | 5m | 4h | only explicit silences |
| warning | `slack-warning` | 2m | 15m | 12h | `lab-maintenance` |
| info | `slack-info` | 2m | 1h | 24h | `lab-maintenance` |
| Watchdog | `vps-watchdog` | 0s | 1m | 1m | never |

Grouping is `alertname + cluster` (Watchdog: `alertname` only). All Slack
receivers send resolved notifications. Inhibition collapses one root
cause to one notification: critical suppresses same-`alertname`
warning/info; collector-down suppresses its downstream drop/age alerts;
`BlackboxExporterDown` suppresses `NetworkDeviceUnreachable`;
`VpsWatchdogScrapeDown` suppresses watchdog age/pending alerts; volume
critical suppresses its warning. **Watchdog is never inhibited or
muted**: silencing or inhibiting Watchdog intentionally makes the
independent VPS raise an outage alert, so coordinate any Watchdog
maintenance with the VPS operator.

Maintenance procedures (silence a single alert, window-wide muting,
post-change verification) are in [RUNBOOK.md](RUNBOOK.md).

## Rule inventory and basis labels

`rules/telemetry-pipeline.yaml` stages four groups. Every alert carries
`basis`:

- `invariant` — operational failure facts (collector self-scrape down,
  observed drops, integrity failures, notification failures).
- `contract` — bounds taken from a reviewed contract (5m OTLP queue
  freshness bound from PR52/PR56; watchdog tick staleness from PR44).
- `provisional` — baseline-dependent thresholds staged for separate
  review and retuning once VFO-78 baseline data exists (Hermes error
  ratio, payload-reader upstream error bound, volume forecast, expected
  host inventory).

Metric names come only from reviewed/pinned evidence: PR52 gateway
(`otelcol_exporter_queue_size/capacity`, `tempo_discarded_spans_total`,
`loki_discarded_samples_total`), PR57 (`loki_write_dropped_entries_total`
with the `alloy` namespace service identities), PR49
(`litellm_payload_capture_*`, `llm_payload_reader_*`), PR56
(`hermes_agent_operations_total{operation,outcome}`,
`lab_otel_*`, `hermes_telemetry_observer_failures_total`), PR44
(`vfo77_watchdog_*`), and Prometheus/kubelet core series.

Deliberately **not** staged, with reasons:

- Garage-internal metric names: PR41 requires recording actual series
  from the live `/metrics` at gate G6 first. Garage is covered via PVC
  capacity (RF1 full volume = write outage) and the runbook.
- Loki compactor/retention and Tempo block-retention metric names:
  PR47/PR45 require identifying them from the running pinned endpoints.
  Query-based retention checks are in the runbook until then.
- Tenant/VPS cluster absence rules: accepted cluster names and remote
  write label identity are pending VFO-62 inventory and VFO-70
  onboarding. Compose `absent(up{<accepted identity>})` per cluster
  afterwards; do not invent names.
- Inference (Halogen) availability/latency thresholds: no accepted
  baseline exists; inventing them would page on healthy zeros.
- GPU telemetry absence: unsupported on llm01 (AMD) per PR59 and not a
  failure. A missing unsupported metric is neither a healthy zero nor an
  incident.

Absence vs zero: `up == 0` alone misses deleted jobs, so every expected
target has an explicit `absent()` rule (gateway, log/events collectors,
VPS watchdog scrape, host inventory). Drop counters at a healthy zero
never fire; only increases do. Host absence rules activate per host only
when that host's PR59 onboarding is accepted.

## Expected detection and delivery delays

Central path: Prometheus evaluates every 30s, then the rule `for`
duration, then the route `group_wait`, then Slack delivery (seconds).
Examples: `TelemetryGatewayDown` ≈ 5m `for` + 30s group_wait + eval ≈
6m; a warning drop counter ≈ 10m window + 2m group_wait ≈ 12m worst
case. Silences take effect within about a minute of creation.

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
   `/etc/vps-watchdog/secrets.env` on the VPS (PR44 runbook). Replace
   the `vps-watchdog.tailnet-placeholder.ts.net` URL with the verified
   tailnet name and stage the trusted CA/certificate on both sides.
3. Apply `../alertmanager-secret-bootstrap/` (both ExternalSecrets) and
   wait for Ready. Do not sync the values cutover before the Secret
   exists (`useExistingSecret` will not tolerate a missing Secret).
4. Sync the `overlays/management` values change. Verify Alertmanager
   reload success and that the first Watchdog heartbeat returns 202 on
   the VPS.
5. Apply the `rules/` PrometheusRules. Enable each host absence rule
   only with that host's onboarding acceptance.
6. Watch `alertmanager_notifications_failed_total` and the VPS
   `vfo77_watchdog_*` series for the first 24h; retune provisional
   thresholds against measured behavior.

Rollback: revert the values change and delete the PrometheusRule CRs;
the ExternalSecret targets use `deletionPolicy: Retain`, so the previous
Secret material survives for inspection. Source gates passing does not
imply live alert acceptance; VFO-78 owns end-to-end acceptance.

## Validation performed (source-only)

`tests/run.sh` with pinned tools — promtool 3.1.0, Alertmanager/amtool
0.28.0, Helm + chart 68.4.5, ESO chart 2.4.1 CRD schema:

- `promtool check rules` and `promtool test rules` (firing, resolved,
  absence vs presence, healthy-zero vs drop, contract bounds).
- `amtool check-config` on the composed config with a fake webhook.
- Chart render proves the Alertmanager CR wires
  `configSecret: alertmanager-slack-config`, mounts
  `vps-watchdog-heartbeat`, renders no competing Alertmanager Secret,
  and still supplies the always-firing `Watchdog` rule.
- Both ExternalSecrets validate against the ESO 2.4.1 CRD schema.
- A real Alertmanager 0.28 run against a loopback mock Slack/heartbeat
  sink proves: Watchdog webhook version 4 shape with the zero `endsAt`,
  no Watchdog to Slack, grouping of two instances into one
  notification, inhibition, silence suppression, warning/info routing
  and resolved notifications. No real Slack, VPS or lab endpoint is
  contacted; the e2e rewrites only sink URLs, the token path and the
  root `group_interval` (30s) to keep the run bounded.

Known counter semantics (PR49): reader `expired`/410 counters count
retrieval attempts at/after the 7-day cutoff, not physical expiration or
Garage cleanup; physical deletion remains an independently monitored
Garage process (runbook).
