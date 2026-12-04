# VFO-76 alert runbooks

Private Grafana is `https://grafana.prod.fondevilla.io` (LAN and
Tailscale, authenticated). Verified dashboard UIDs: `litellm-gateway`,
`local-llm-inference`. Whole-lab dashboard UIDs from PR61 are staged but
not yet accepted; links to them are added only after that review. Never
paste prompts, payload bodies or credentials into alerts, tickets or
Slack threads.

## Maintenance and silences

Silence one alert (takes effect within ~1m):

```sh
amtool --alertmanager.url=<private-alertmanager-url> silence add \
  alertname=<AlertName> instance=<instance> \
  --author=<you> --duration=2h --comment='<ticket ref>'
```

List/remove: `amtool silence query` / `amtool silence expire <id>`.

The scheduled `lab-maintenance` window mutes warning/info only. Critical
alerts are never window-muted; silence them explicitly per event.
**Never silence or inhibit Watchdog** without coordinating the VPS: the
independent watchdog deliberately raises an outage when the heartbeat
stops. After any maintenance, verify: Alertmanager config reload
succeeded, no stale silences (`amtool silence query`), and the VPS
heartbeat is fresh again.

## TelemetryGatewayDown / TelemetryGatewayTargetMissing

The OTLP gateway self-scrape is failing or its series vanished; OTLP
ingestion from apps/LLM is degraded or stopped.

1. `kubectl -n alloy get pods,svc -l app.kubernetes.io/instance=alloy-otlp-gateway`.
2. Check gateway logs for exporter/backend errors and queue diagnostics
   (`sending queue is full`, `Exporting failed. Dropping data.` variants).
3. If the ServiceMonitor disappeared, restore the PR52 base render.
4. Downstream drops (`TempoTraceDrops`, `LokiDiscardedSamples`) are
   expected while this fires; do not chase them separately.

## TelemetryGatewayQueueSaturated

Exporter queue above 80% for 10m; drops are imminent. Check which
backend is slow (Tempo/Loki/Prometheus), then reduce sender admission
or scale the backend. Queue occupancy alone is not delivery proof —
confirm the queue drains and failed-request counters stabilize.

## ManagementLogCollectorDown / ManagementEventsCollectorDown / ManagementLogCollectorTargetMissing

The PR57 Alloy node/cluster collectors are down or their scrape is gone;
management logs or Kubernetes events are not reaching Loki. Check the
`alloy-logs` DaemonSet and `alloy-events` singleton (Recreate — a stuck
rollout blocks the events writer), then Loki ingest health. Positions
are not a delivery WAL: expect a gap for anything dropped during the
outage.

## AlloyLogWriteDrops

`loki_write_dropped_entries_total` increased. Usually a Loki ingest
limit or Garage outage. Check Loki distributor/ingester errors and
`LokiDiscardedSamples`. A healthy zero is normal; only increases page.

## TempoTraceDrops

`tempo_discarded_spans_total{reason="trace_too_large"}` increased: a
sender produced traces over the 5 MiB cap. A 200 from the gateway hides
this. Identify the sender from recent spans and fix at the source
(payloads belong in PR49 storage, not span attributes).

## LokiDiscardedSamples

Loki rejected samples (typically over-age against the ingest limit).
Correlate with collector outages and replayed backlog; check the
sender's freshness enforcement rather than raising Loki limits.

## PayloadCaptureFailures / PayloadCaptureQueueDrops

`litellm_payload_capture_failed_total` / `..._dropped_queue_full_total`
increased. Payload upload failed or the bounded queue overflowed;
traces may show `llm.payload.status=pending` forever. Check Garage
reachability and LiteLLM proxy load. Inference must not be blocked by
this — do not "fix" by growing the queue past its contract bound.

## PayloadReaderIntegrityFailure

The reader found a stored object failing integrity checks. Treat as a
Garage/data issue: identify the object ref from reader logs (no bodies
in logs), verify the bucket, and check for concurrent writers or
truncation. Physical deletion/expiry is separate: the reader's
`expired`/410 counters count retrieval attempts at the 7-day cutoff,
not Garage cleanup.

## PayloadReaderUpstreamErrors

Provisional bound on reader→Garage errors. Check Garage pod/PVC state
first (`GarageDataVolumeFull`, `kubectl -n garage`).

## AlertmanagerNotificationFailures

Alertmanager could not deliver to Slack or the VPS heartbeat. Check the
failing `receiver` label: Slack → webhook revoked/expired (VFO-63
rotation path); `vps-watchdog` → VPS tailnet reachability, certificate
or token. Until fixed, the VPS watchdog is the only outage signal.

## AlertmanagerConfigReloadFailed

The rendered Secret config was rejected; Alertmanager runs the last good
config. Diff the ESO-rendered Secret against the staged template (do not
print secret values) and fix the template, not the live Secret.

## VpsWatchdogScrapeDown / VpsWatchdogTargetMissing

Central Prometheus cannot scrape the VPS watchdog. The VPS keeps working
independently; this only means central visibility of it is lost. Check
tailnet reachability, the receiver certificate and the scrape config
from the PR44 runbook.

## VpsWatchdogTickStale

`vfo77_watchdog_last_tick_timestamp_seconds` older than 3m: the process
is up but observation cycles are not completing. Check the systemd unit
and its local state on the VPS (PR44 runbook).

## VpsWatchdogPendingNotifications

The VPS has queued its own Slack notifications for over 10m: its
independent Slack path is failing. Fix the VPS webhook before the
heartbeat path is ever needed as the last-resort signal.

## ExpectedHostNodeAbsent

An onboarded host stopped reporting `host-node` metrics for 30m. Only
enabled per accepted onboarding (PR59). Check the host's Alloy service
and remote-write path; a deleted scrape job looks identical to a dead
host, which is why absence (not just `up == 0`) is used.

## TelemetryVolumeSpaceLow / TelemetryVolumeSpaceCritical / GarageDataVolumeFull

PVC free space below 10%/5% in `prom|garage|loki|tempo`. Garage below
5% is a write outage at RF1 for Loki, Tempo and payloads: expand the
volume or delete telemetry deliberately — never silently shorten agreed
retention. Check TrueNAS free space; a PVC request does not reserve
physical capacity.

## TelemetryVolumeForecastFull

Provisional `predict_linear` forecast (24h). Verify the growth is real
(not a compaction burst) before acting; retune once baseline data
exists.

## HermesAgentOperationErrorRate

Provisional: over 50% non-ok operations for 30m. `outcome` covers
`ok|error|blocked|cancelled|unknown`; a completed turn means
finalization, not success. Check Hermes logs and LiteLLM gateway health
(`litellm-gateway` dashboard). Retune against the VFO-78 baseline.

## HermesOtelQueueAged / HermesOtelSpansDropped / HermesTelemetryObserverFailures

The Hermes OTLP queue holds spans beyond the 5m freshness bound, spans
were dropped, or the telemetry observer itself failed (it must never
change application outcomes). Check the gateway path and the plugin's
direct transport; retry duration alone is not a freshness proof (PR59
preflight finding).

## Retention checks (gated metric alerts)

Until PR47/PR45 accept the live compactor/block-retention series names,
verify retention by query, not by metric guesses:

- Loki: confirm the compactor marks and deletes beyond 336h in the
  `loki-chunks` bucket listing.
- Tempo: confirm block deletion beyond 7d in its bucket.
- Payloads: confirm the reader denies access at 7d and Garage
  eventually deletes objects (bucket listing over time).
