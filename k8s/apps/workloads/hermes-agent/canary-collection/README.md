# Hermes canary scoped collection (VFO-71 temporary collector)

Bounded, explicitly enabled collection for the **real Hermes foreground
canary only**: the canary run's sanitized operational JSONL log and the
lab-telemetry plugin's loopback OpenMetrics endpoint. This is the
temporary collection VFO-71 owns for the VFO-74/VFO-15 canary rollout; it
is not the fleet host role (PR59 stays draft) and it never enrolls
journals, installs daemons or widens scrape ownership.

| Component | Role |
| --- | --- |
| `hermes_canary_metrics.py` | stdlib-only bridge: scrapes the plugin's loopback OpenMetrics endpoint with `application/openmetrics-text` negotiation, converts the bounded PR56 families to OTLP/JSON and POSTs them to an explicitly provided Prometheus native OTLP receiver URL |
| `collector-logs.alloy` | pinned Alloy v1.22.0 pipeline: tails ONLY the canary JSONL, preserves source timestamps, moves trace/span IDs to structured metadata and pushes to an explicitly provided Loki push URL |
| `run-canary-collector.sh` | the single enable gate: refuses to run without `VFO71_HERMES_CANARY_ENABLED=true`, starts exactly the two children above for a bounded duration, fails loudly on child startup errors, removes temporary state and retains only sanitized diagnostics |

## Why this shape

- The live management Prometheus enables the **native OTLP receiver**
  (the gateway transport) but **not** the remote-write receiver (staged
  under VFO-65). No live receiver, proxy or credential change is made or
  needed here.
- Verified against pinned Prometheus 3.1.0: the OTLP receiver stores
  exemplars for **Sum** and **Histogram** datapoints but not Gauges, and
  Alloy 1.22's `otelcol.receiver.prometheus` bridge emits Gauges. The
  bridge therefore emits OTLP/JSON itself: counters become cumulative
  monotonic Sums, histograms become Histograms (explicit bounds,
  cumulative bucket counts, exemplars), gauges stay Gauges. Metric names
  pass through exactly as scraped; the receiver applies the configured
  `UnderscoreEscapingWithSuffixes` strategy.
- Native remote write with the same pinned Alloy **was** verified to
  carry exemplars locally, but it would require enabling the live
  remote-write receiver (VFO-65 gate); it is documented here only as a
  rejected alternative for this bounded test.
- Loki keeps the PR59-pattern native push through pinned Alloy:
  `stage.json` allowlist extraction, `stage.timestamp`
  (`RFC3339Nano`, fudge on failure), `stage.structured_metadata`,
  `stage.label_drop` of the source `filename` label and bounded static
  labels. The original JSON line is preserved unchanged so log-derived
  fields keep working from the line text.

## Privacy and boundedness contract

- The scrape target must be loopback (enforced); the plugin listener
  never leaves the host. No network-exposed scrape listener, no
  host-wide Alloy daemon, no journal enrollment.
- Only the canary JSONL is tailed; no prompts, tool bodies, existing
  journals or unrelated traffic. The exposition and the JSONL are
  body-free by source contract (PR56 `TraceContextJsonFormatter`); this
  tool adds no content and logs no bodies.
- Trace/span IDs ride as **exemplar attributes** (metrics) and **Loki
  structured metadata** (logs) and never as series/stream labels.
- Identity is explicit and required: `host.name`, `service.name`,
  `deployment.environment.name` (defaults per the VFO-15 contract:
  `hermes-agent`, `hermes-agent`, `homelab`; no cluster identity is
  invented for this standalone host).
- Finite in-memory retries only (3 attempts, 1s/2s/4s), far below the
  five-minute freshness bound; no persistent queue or WAL for telemetry.
  The run is bounded by `CANARY_DURATION_SECONDS` (default 600, cap
  3600) and a datapoint guard; both children exit on their own and the
  runner removes temporary state, keeping only the sanitized
  diagnostics file whose path it prints.

## Delivery paths (coordinate before the real run)

Preferred: **direct pod-network delivery** from the Hermes VM (precedent:
the Hindsight CNPG ClusterIP service is reachable from Hermes):

```text
PROMETHEUS_OTLP_URL=http://kube-prometheus-stack-prometheus.prom.svc:9090/api/v1/otlp/v1/metrics
LOKI_PUSH_URL=http://loki.loki.svc:3100/loki/api/v1/push
```

Reachability probe from hermes (both must answer 200):

```sh
curl -sS -o /dev/null -w '%{http_code}\n' http://kube-prometheus-stack-prometheus.prom.svc:9090/-/ready
curl -sS -o /dev/null -w '%{http_code}\n' http://loki.loki.svc:3100/ready
```

Fallback when DNS/route/policy blocks direct delivery: the existing
authenticated SSH/kubectl **localhost-only** tunnel arrangement — run
`kubectl port-forward --address 127.0.0.1` for both services on a
kubeconfig host and bridge loopback ports to hermes with `ssh -L`; point
the two URLs at the hermes-side loopback endpoints. No public receiver
and no shared proxy/credential changes in either path.

## Running the collector

On the canary host (Hermes), with the pinned binaries reachable:

```sh
VFO71_HERMES_CANARY_ENABLED=true \
PROMETHEUS_OTLP_URL=<probe-verified URL> \
LOKI_PUSH_URL=<probe-verified URL> \
CANARY_JSONL_PATH=/tmp/vfo74-live.<rand>/canary-events.jsonl \
CANARY_SCRAPE_TARGET=http://127.0.0.1:9465/metrics \
CANARY_DURATION_SECONDS=900 \
CANARY_SCRAPE_INTERVAL=10 \
ALLOY_BINARY=/path/to/verified/alloy-1.22.0 \
  bash run-canary-collector.sh
```

`ALLOY_BINARY` may be omitted to download and checksum-verify the pinned
v1.22.0 release (amd64/arm64 SHA256 from the VFO-71 role pins). Start the
collector **before** the real turn and keep it alive through the turn plus
the verification window; end the run only after a post-turn scrape's
exemplar (the turn's real trace ID) is confirmed in `query_exemplars` and
the turn's JSONL events are confirmed in Loki.

### JSONL source contract (VFO-74)

One JSON object per line, PR56 formatter schema:
`timestamp` (ISO-8601 UTC, millisecond precision, with offset), `level`,
`logger`, `event` ∈ {`llm_completed`, `tool_completed`,
`turn_completed`, `telemetry_registered`, `telemetry_event`}, optional
`trace_id` (32 hex), `span_id` (16 hex), `exception_type`. An opaque
`llm_payload_ref` on tool events (if the harness allowlists it) is
preserved in the line text for Grafana derived fields. Use a **separate
file/directory for rehearsal and for the real run**: each collector run
tails its file from the start, so one-shot files avoid re-tail
duplicates. Rehearsal marker (distinguishable from the real run):
`trace_id=deadbeefdeadbeefdeadbeefdeadbeef`,
`span_id=deadbeefdeadbeef`, plus the rehearsal time window.

## Selectors and evidence (VFO-75)

Metrics (Prometheus, after promotion of the resource identity):

```promql
hermes_agent_operation_duration_seconds_bucket{operation="llm"}
hermes_agent_operation_duration_seconds_count{operation="llm"}
hermes_agent_operations_total{operation="llm",outcome="ok"}
```

Series labels: `operation`, `outcome`/`le` as scraped, plus
`host_name="hermes-agent"`, `service_name="hermes-agent"`,
`deployment_environment_name="homelab"`, `job="hermes-agent"` (the
receiver maps `service.name` to `job`). No trace/span labels. Exemplars
carry `trace_id` (and `span_id` when present):

```text
GET /api/v1/query_exemplars?query=hermes_agent_operation_duration_seconds_bucket{operation="llm"}&start=<utc>&end=<utc>
```

Logs (Loki): indexed stream labels are exactly
`{collector="hermes-canary", service_name="hermes-agent",
deployment_environment_name="homelab"}`; `trace_id`, `span_id`, `event`
(and Loki's `detected_level`) are structured metadata, not indexed:

```logql
{collector="hermes-canary"} |= "<trace_id>"
{collector="hermes-canary"} | json | trace_id = "<trace_id>"
```

Entry timestamps equal the source event timestamps; the line text keeps
the full body-free JSON.

## Local verification

Static tests (no binaries needed):

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s k8s/apps/workloads/hermes-agent/canary-collection/tests -v
```

Runtime rehearsal (disposable loopback backends; pins enforced; exit 2
means prerequisites were missing, not a pass):

```sh
ALLOY_BINARY=<alloy-1.22.0> PROMETHEUS_BINARY=<prometheus-3.1.0> \
LOKI_BINARY=<loki-3.6.7> bash \
  k8s/apps/workloads/hermes-agent/canary-collection/tests/rehearsal-local.sh
```

The rehearsal drives the real runner and artifacts end to end and asserts:
OpenMetrics negotiation, exemplar storage and `query_exemplars`
trace-ID match (histogram and counter series), promoted identity labels
without trace/span labels, histogram reconstruction and a working
`histogram_quantile` panel pattern, bounded Loki indexed labels, source
timestamp preservation, structured-metadata trace IDs, unchanged JSON
lines, sanitized diagnostics and clean shutdown.

**Recorded rehearsal, 2026-12-08 (UTC):** all 27 checks passed with
Alloy v1.22.0 (amd64, upstream checksum-verified), Prometheus 3.1.0 and
Loki 3.6.7 on loopback fixtures. This is local runtime evidence only; it
is not live acceptance. Live gates: the VFO-74 reachability probe above,
the rehearsal-then-real-run sequence on hermes, and post-turn
`query_exemplars`/Loki confirmation of the real turn's trace ID.

## Rollback

Stop the runner (or let the duration expire); both children exit by
design. Nothing is installed: no unit, no daemon, no listener remains,
temporary state is removed and only the sanitized diagnostics file is
kept. Rolling back the canary itself is the plugin disable path owned by
VFO-74; this component never removes existing telemetry or data.