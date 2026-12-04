<a id="managementlogcollectornodetargetmissing"></a>
<a id="vpswatchdogheartbeatstale"></a>
<!-- Stable anchors used by PrometheusRule annotations. -->
<a id="alertmanagerconfigreloadfailed"></a>
<a id="alertmanagernotificationfailures"></a>
<a id="alloylogwritedrops"></a>
<a id="expectedhostnodeabsent"></a>
<a id="hermesagentoperationerrorrate"></a>
<a id="hermesotelqueueaged"></a>
<a id="hermesotelspansdropped"></a>
<a id="hermestelemetryobserverfailures"></a>
<a id="lokidiscardedsamples"></a>
<a id="managementeventcollectortargetmissing"></a>
<a id="managementeventscollectordown"></a>
<a id="managementlogcollectordown"></a>
<a id="managementlogcollectortargetmissing"></a>
<a id="payloadcapturefailures"></a>
<a id="payloadcapturequeuedrops"></a>
<a id="payloadreaderintegrityfailure"></a>
<a id="payloadreaderupstreamerrors"></a>
<a id="telemetrygatewaydown"></a>
<a id="telemetrygatewayexportfailures"></a>
<a id="telemetrygatewayqueuesaturated"></a>
<a id="telemetrygatewaytargetmissing"></a>
<a id="telemetryvolumeforecastfull"></a>
<a id="telemetryvolumespacecritical"></a>
<a id="telemetryvolumespacelow"></a>
<a id="tempotracedrops"></a>
<a id="vpswatchdogpendingnotifications"></a>
<a id="vpswatchdogscrapedown"></a>
<a id="vpswatchdogtargetmissing"></a>
<a id="vpswatchdogtickstale"></a>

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

No scheduled mute is active. If the operator later chooses a recurring
maintenance window, add it only as an explicitly reviewed optional config
example. Silence each planned event explicitly; critical alerts are not
muted by schedule.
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

## TelemetryGatewayExportFailures

`http_client_request_body_size_bytes_count{error_type!=""}` increased on
the pinned gateway. Correlate with Tempo/Loki backend discards and Alloy's
safe operational logs for `sending queue is full` or retry-exhaustion
diagnostics. No unsupported `send_failed` metric is assumed.

## TelemetryGatewayQueueSaturated

Exporter queue above the provisional 80% threshold for 10m. Check which
backend is slow (Tempo/Loki/Prometheus), then correlate failed HTTP request
counts, backend discard counters and safe Alloy operational logs. Queue
occupancy alone does not detect drops: the queue can drain after loss.
`increase(...[10m])` is a lookback window, not a guaranteed 10m detection
delay.

## ManagementLogCollectorDown / ManagementEventsCollectorDown / ManagementLogCollectorTargetMissing / ManagementEventsCollectorTargetMissing

The PR57 Alloy node/cluster collectors are down or their scrape is gone.
`up == 0` means a known target failed; `absent(up{...})` means no samples
exist for the expected target, including a missing events collector job.
Distinguish scrape failure from absent job before changing collection.
Management logs or Kubernetes events are not reaching Loki. Check the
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
first (`kubectl -n garage get pods,pvc`).

## AlertmanagerNotificationFailures

Alertmanager 0.28 exports `integration` on this counter; `receiver_name`
is conditional on its feature flag, and there is no `receiver` label.
Identify the failed integration from the observed `integration` value.
Slack → webhook revoked/expired (VFO-63 rotation path); webhook → endpoint,
certificate or token. Until fixed, the VPS watchdog is the independent
outage signal.

## AlertmanagerConfigReloadFailed

The rendered Secret config was rejected; Alertmanager runs the last good
config. Diff the ESO-rendered Secret against the staged template (do not
print secret values) and fix the template, not the live Secret.

## VpsWatchdogScrapeDown / VpsWatchdogTargetMissing

Central Prometheus cannot scrape the VPS watchdog. The VPS keeps working
independently; this only means central visibility of it is lost. Check
tailnet reachability, the receiver certificate and the scrape config
from the PR44 runbook.

## VpsWatchdogHeartbeatStale

`vfo77_watchdog_last_heartbeat_timestamp_seconds` is older than the PR44
receive-age limit of 300s. Check whether Alertmanager notifications are
reaching the receiver and whether the gated central scrape is healthy.
The VPS receive-age timeout is independent and its full central-loss delay
is still a live measurement gate.

## VpsWatchdogTickStale

`vfo77_watchdog_last_tick_timestamp_seconds` older than 3m: the process
is up but observation cycles are not completing. Check the systemd unit
and its local state on the VPS (PR44 runbook).

## VpsWatchdogPendingNotifications

The VPS has queued its own Slack notifications for over 10m: its
independent Slack path is failing. Fix the VPS webhook before the
heartbeat path is ever needed as the last-resort signal.

## ExpectedHostNodeAbsent / ManagementLogCollectorNodeTargetMissing

These are copyable per-target templates, not active rules. Add a host or
node only after the inventory entry is accepted. For the Alloy DaemonSet,
confirm the Prometheus `up` series actually carries the selected node label
before instantiating the alert; do not infer node identity from an IP.

## ExpectedHostNodeAbsent

This rule is a per-host opt-in template. Replace its placeholder with an
accepted inventory hostname only after PR59 onboarding is accepted. `up ==
0` is a known scrape failure; absent `up` is a missing job/target and has a
separate diagnostic. Check Alloy and remote-write path. Unsupported source
metrics (such as GPU metrics on llm01) have no alert.

## TelemetryVolumeSpaceLow / TelemetryVolumeSpaceCritical

PVC free space below the provisional 10%/5% thresholds in
`prom|garage|loki|tempo`. These are chosen pressure thresholds, not
measured invariants. Garage below 5% is pressure and does not prove writes
have stopped; PR41 identifies a FULL RF1 volume as the outage condition.
There is one PVC alert for Garage. Expand the volume or delete telemetry
deliberately — never silently shorten agreed retention. Check TrueNAS free space; a PVC request does not reserve
physical capacity.

## TelemetryVolumeForecastFull

Provisional `predict_linear` forecast (24h). Verify the growth is real
(not a compaction burst) before acting; retune once baseline data
exists.

## HermesAgentOperationErrorRate

Provisional: over 50% error-like tool/LLM operations for 30m. Healthy
`operation="turn", outcome="completed"` finalization is excluded; turn
completed/abandoned is distinct from LLM ok/error and tool ok/error,
blocked/cancelled/unknown. Aggregation retains `cluster`, `host_name`,
`instance` and `job` so one source cannot hide another. Check Hermes logs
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
