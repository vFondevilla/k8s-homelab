# Application request and agent tool-execution instrumentation (VFO-74)

Reusable opt-in OpenTelemetry configuration for owned lab applications plus the
first real agent canary integration. **Staged**: nothing here is registered in
the management ApplicationSet, no live host was changed, and every integration
is explicitly opt-in at runtime. Owned by
[VFO-74](https://linear.app/vfondevilla/issue/VFO-74/observability-instrument-application-requests-and-agent-tool-execution)
under the [VFO-15 LLM umbrella](https://linear.app/vfondevilla/issue/VFO-15/opentelemetry-for-llms)
and the [VFO-12 architecture](https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment).

## Layout

```text
app_telemetry.py                 reusable library: identity, W3C, OTLP spans, log correlation, bounded metrics+exemplars, tool capture
canary_harness.py                reference contract harness (test infrastructure only — NOT a lab application)
staged/hermes-lab-telemetry/     Hermes plugin: the first real agent canary integration
staged/real-estate-monitor/      optional request-only example (inactive app; no tool path exists)
tests/                           20 offline tests incl. real pinned Hermes dispatch + pinned LiteLLM 1.96.2 runtime
```

## Verified pins and composed dependencies

| Dependency | Pin | Evidence |
| --- | --- | --- |
| hermes-agent (Hermes VM) | `17c691fd7b95c605639c41a37aeb86be576ac7a5` | read-only inspection of `ubuntu@hermes.fondevilla.io:/home/ubuntu/.hermes/hermes-agent`; scoped tracked source archived locally for tests; only tracked dirty file is `package-lock.json` (untouched) |
| LiteLLM SDK | `1.96.2` | runtime tests run the actual callbacks against the pinned package |
| VFO-73 payload adapter | PR49 head `f63d68fd03c177d7cf4961bb058573493a84e6eb` | composed by path (`LLM_PAYLOAD_ADAPTER_PATH`), never copied or forked; redaction/queues/counters come from `CaptureCore` unchanged |
| OTel SDK | `opentelemetry-sdk==1.45.3`, `opentelemetry-exporter-otlp-proto-http==1.45.0`, optional in-cluster `opentelemetry-exporter-otlp-proto-grpc==1.45.0`, `prometheus-client==0.26.0` | minimal install for tests and for opted-in apps |

**Deploy-version gate:** before enabling the Hermes plugin on the VM, verify the
deployed checkout still equals the pin above (`git rev-parse HEAD`); the hook
payloads were verified only against that commit. Hermes evolves quickly; a
mismatch requires re-verification, not blind enablement.

## Endpoint and credential contract

- Traces: OTLP/HTTP protobuf to the explicitly configured HTTPS gateway URL ending in `/v1/traces` (VFO-68
  stable in-cluster gateway). Host apps (Hermes VM, llm01) receive
  `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` as a deployment-time setting pointing at
  the private LAN/Tailscale gateway; remote ingress uses the exact
  authenticated OTLP paths from VFO-68.
- Remote Hermes requires an explicit HTTPS endpoint ending in `/v1/traces`;
  it refuses gRPC, HTTP, and unset/malformed endpoint configuration. Owned apps
  must set an endpoint too; the generic library has no guessed default.
- Standard OTLP headers are read from `OTEL_EXPORTER_OTLP_TRACES_HEADERS`
  (percent-encoded values are decoded); TLS certificate environment settings
  are left to the pinned OTLP exporter. **No secret is committed here.**
- Sampler: explicit `always_on` (100 % initial capture; no sampling reduction).
  Propagator: W3C `tracecontext` (+baggage default).
- Metrics stay on existing scrape ownership (node ScrapeConfig /
  ServiceMonitor, native Prometheus text). Logs stay on stdout into the
  existing Loki pipeline. No OTLP logs/metrics duplication; if OTLP metrics are
  ever added they must use cumulative temporality.
- Prometheus must run with exemplar storage enabled for the `trace_id`
  exemplars to be queryable (VFO-65/VFO-75 gate).

## `app_telemetry.py` (reusable library)

Explicit opt-in: everything is inert unless `LAB_OTEL_ENABLED=true`. Provides:

- `configure(service_name, service_version)` — stable resource identity,
  `always_on`, bounded `BatchSpanProcessor` (drops on full queue, never blocks),
  OTLP exporter whose failures cannot surface into the application.
- `TracingWSGIMiddleware` / `TracingASGIMiddleware` / `http_server_span` —
  server spans with a caller-supplied bounded route template (unmatched paths
  collapse to `unmatched`; raw paths never become labels) and
  `http_requests_total{route,method,status}` + duration histogram with
  `trace_id` exemplars (OpenMetrics).
- `http_client_span` / `traced_urlopen` / `inject_trace_headers` — W3C
  propagation on outbound calls; `llm_call_span` + `record_llm_usage` for
  client-observed LLM timings/tokens (never invented inference internals).
- `TraceContextJsonFormatter` / `correlate_logs` — structured log lines with
  `trace_id`/`span_id`; application message text is omitted because generic
  messages cannot be safely redacted. Exception records carry type only.
- `tool_execution(name, arguments, tool_call_id=...)` — parent-child span per
  actual tool execution; span attributes are only `tool.name`, `tool.status`,
  `error.type`, `llm.payload.ref`, `llm.payload.status`. Full redacted
  arguments/results go through the VFO-73 `CaptureCore` (bounded queues,
  retry age, opaque schema-v1 objects). Cancellation is recorded as
  `tool.status=cancelled` + `error.type=CancelledError` and re-raised.
- `ToolCapture` composes the PR49 adapter by path
  (`LLM_PAYLOAD_ADAPTER_PATH`); a missing adapter or unset
  `LLM_PAYLOAD_CAPTURE_*` configuration is an explicit `disabled` state, never
  a silent fork.

## Hermes canary (`staged/hermes-lab-telemetry`) — first real agent integration

Hermes policy (`AGENTS.md`, `plugins/AGENTS.md`) forbids core patches for
plugin-shaped capability and ships observability backends as plugins
(Langfuse precedent). The integration therefore uses only the supported plugin
surface, verified against the pinned source:

| Surface | Payload used (exact kwargs from the pinned call sites) |
| --- | --- |
| `llm_request` middleware | starts `llm.call` span per `api_request_id`; injects W3C `traceparent`/`tracestate` into `extra_headers` so an upstream LiteLLM proxy joins the trace |
| `post_api_request` | ends the span: client-observed `api_duration`, TTFB from `first_chunk_at`, `finish_reason`, token usage, response model |
| `api_request_error` | ends the span with `error.type` + status code only; provider error messages (which can embed request bodies) are never stored |
| `post_tool_call` | the core's every-tool terminal observer: creates the `tool.execute` child span with the core's own `status`/`error_type`/`duration_ms`, preserving cancellation/error semantics, and submits full redacted `args`/`result` through the shared `CaptureCore` |
| `on_session_end` | closes the per-turn root span |

Span graph: `hermes.turn` → `llm.call` → `tool.execute` (tool spans parent to
the API request that produced them via `api_request_id`). Registries are
bounded (64 turns / 256 open LLM spans, TTL sweep; evicted spans are ended).
Every callback is fail-open and performs no network I/O (payload submission is
the adapter's bounded off-thread queue). Disabled unless `LAB_OTEL_ENABLED=true`.

Install (gated, see gates): copy the plugin directory to
`~/.hermes/plugins/lab-telemetry/`, provide `LAB_APP_TELEMETRY_PATH` and
`LLM_PAYLOAD_ADAPTER_PATH` plus the `LLM_PAYLOAD_*`/`OTEL_*` environment via
the Hermes service environment, then restart Hermes (user-approved action).
Rollback: `hermes plugins disable lab-telemetry` (or remove the directory) —
capture stops, agent behavior is untouched.

## `real_estate_monitor` — honest status (request-only example, not the canary)

Verified read-only on llm01: source at `/home/victor/real-estate-monitor`
(HEAD `53112456470f0b4a6abc0464aba1e8cb0712e89e` **with uncommitted user
edits**), deps `bs4/httpx/playwright/pyyaml`, stdlib `http.server` dashboard,
Telegram alerts. **It has no LLM call and no tool-execution path** (grep for
litellm/openai/llm/tool is empty), and per `ansible/llm01.md` the dashboard is
currently disabled/stopped and its source is outside Ansible management. It
therefore cannot satisfy the tool-execution acceptance and is not claimed as
the canary; `staged/real-estate-monitor/` documents the request-only opt-in
should the app be reactivated and its source brought under management.
`hwpo-flex` (identity verified: `cloud-viking-io/hwpo-sniffer` builds the
`hwpo-flex` image) is in the same category: real owned stdlib app, no LLM/tool
path.

## Coverage and rollback per service

| Service | Path | Opt-in | Rollback |
| --- | --- | --- | --- |
| Hermes agent (canary) | plugin hooks above | `LAB_OTEL_ENABLED=true` env | disable/remove plugin; no core change |
| LiteLLM proxy | owned by VFO-15/PR49 (payload callback + native OTel decision there) | PR49 staged integration | PR49 rollback note |
| LiteLLM-SDK applications | `app_telemetry` + `canary_harness` pattern | `LAB_OTEL_ENABLED=true` | unset env |
| real_estate_monitor | request-only example (inactive app) | systemd drop-in example | remove drop-in, `daemon-reload` |
| hwpo-flex | candidate request-only (stdlib handler; `http_server_span` + `traced_urlopen` fit) | not staged | n/a |
| Third-party workloads (home-assistant, n8n, actual, meshcentral…) | not blindly auto-instrumented; per-app opt-in documented when owned or supported | per app | per app |

## Validation performed (source-only; no live lab touched)

From the repository root with the pinned deps installed
(`python3 -m pip install --target /tmp/vfo74-test 'litellm==1.96.2'
'opentelemetry-sdk>=1.32,<2' 'opentelemetry-exporter-otlp-proto-grpc>=1.32,<2'
'prometheus-client>=0.21,<1' ruamel.yaml`):

```sh
LAB_HERMES_SOURCE=/path/to/hermes-agent-17c691f \
LLM_PAYLOAD_ADAPTER_PATH=/path/to/llm_payload_capture.py \
PYTHONPATH=/tmp/vfo74-test python3 -m unittest discover \
  -s k8s/apps/workloads/app-instrumentation/tests -v
```

19 tests, all passing, covering the acceptance list:

- **Connected trace**: Hermes — turn→llm→tool through the *real pinned
  `hermes_cli` dispatch* with the exact kwargs the pinned call sites emit;
  LiteLLM — turn→llm→tool with the actual pinned 1.96.2 callbacks and a
  loopback mock provider.
- **W3C propagation**: across a real loopback HTTP hop and across `asyncio`
  task boundaries; `traceparent` injected into provider `extra_headers` and
  into LiteLLM metadata per the VFO-73 contract.
- **Correlated logs**: JSON lines carry `trace_id`/`span_id`; exception
  messages (adversarial fake secrets) never reach log or span attributes.
- **Exemplars**: bounded `{route,method,status}` series with `trace_id`
  exemplars proven in OpenMetrics exposition; unmatched paths collapse to one
  `unmatched` route label.
- **Payload ref/retrieval contract**: schema-v1 tool payloads with redacted
  credentials (`[REDACTED]`), ordinary content preserved, correlation to the
  tool span and `tool_call_ids`; `llm.payload.ref`/`status` on spans; reader
  remains authoritative (PR49 owns retrieval).
- **Exporter outage**: closed OTLP endpoint changes no application result and
  does not stall requests; stalled payload uploader does not slow the
  `post_tool_call` hook (bounded off-thread submission).
- **Streaming / retries / cancellation / errors**: assembled-stream capture,
  SDK retry success, `CancelledError` recorded and re-raised, provider error
  captured as type-only.
- **Fail-open**: a broken telemetry path cannot block tool delivery or alter
  the request payload.

**Not proven here** (live gates): plugin loaded in the running Hermes process,
live Alloy gateway/Tempo/Tempo-exemplar queries, Grafana correlation, mounted
LiteLLM proxy (PR49 gate G5), and the seven-day payload lifecycle (PR41/PR49).

## Activation gates (nothing is applied by this PR)

- G1: PR49 merged; `llm_payload_capture.py` available at a stable path for
  `LLM_PAYLOAD_ADAPTER_PATH`.
- G2: VFO-68 Alloy OTLP gateway live at the stable endpoint with its
  authenticated paths; Prometheus exemplar storage enabled (VFO-65).
- G3: Hermes deploy-version gate (deployed HEAD == pin), plugin installed,
  opt-in environment injected from secrets, Hermes restarted with user
  approval; then verify one real turn yields a connected trace in Tempo, a
  correlated Loki log, a working exemplar, and a retrievable redacted tool
  payload (404/410 semantics per PR49).
- G4: real_estate_monitor only after reactivation + a source-ownership
  decision; request-only coverage explicitly does not substitute for the
  tool-execution acceptance.
