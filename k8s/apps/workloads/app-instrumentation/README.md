# Application and agent instrumentation (VFO-74)

Staged opt-in source for owned Python applications and the Hermes agent. No
ApplicationSet registration, host installation or runtime configuration is
activated by this component. [VFO-74](https://linear.app/vfondevilla/issue/VFO-74)
remains open until the live gates below pass. PR53 is superseded by PR56.

## Components and verified dependencies

| Component | Purpose |
| --- | --- |
| `app_telemetry.py` | Private SDK provider, W3C propagation, HTTP wrappers, bounded Prometheus metrics, body-free correlated logs and shared payload-core composition |
| `trace_delivery.py` | Bounded completion-age queue and deadline-aware HTTP transport around the pinned upstream OTLP encoder/exporter |
| `staged/hermes-lab-telemetry/` | Supported external Hermes plugin, turn/LLM/tool observers, profile settings, loopback metrics and unload cleanup |
| `hermes_canary.py` | One-shot VFO-74 canary: one real `AIAgent.run_conversation` turn in an isolated home against an explicit endpoint |
| `canary_harness.py` | Reference LiteLLM contract fixture; not a deployed lab application |
| `staged/real-estate-monitor/` | Request-only example for an inactive scraper/dashboard; no LLM or tool runner exists in that application |

Hermes source pin: `17c691fd7b95c605639c41a37aeb86be576ac7a5`, inspected
read-only on the Hermes VM and archived for disposable tests. Its dirty
`package-lock.json` was untouched. Only the supported plugin API is used;
there are no Hermes core patches. Recheck the deployed pin before activation.

Runtime pins are in `requirements.txt`: OTel API/SDK 1.45.3, HTTP exporter
1.45.0, prometheus-client 0.26.0 and boto3 1.40.76. The reference LiteLLM
runtime test uses 1.96.2; the one-shot Hermes canary does not require the
LiteLLM Python package at all — the agent drives its own OpenAI-compatible
client. The payload adapter is composed from PR49, including
its `CORE_ONLY` loader capability at `f2718f93fbd1e34cb41879cb057e96cb978ff747`,
without a second redactor or uploader.
`module.CORE_ONLY = True` before `exec_module()` prevents proxy callback
creation from process-wide credentials. Each Hermes instance constructs its
own core with an explicit profile-settings snapshot.

## Delivery and privacy contract

- Initial sampling is `ALWAYS_ON` (100%). Identity contains only configured
  `service.name`, `service.version`, `deployment.environment.name`. The
  library owns its provider and registry; it does not replace a global SDK or
  consume environment resource detectors. W3C tracecontext is explicit;
  baggage is not propagated by this integration.
- Remote Hermes requires an authenticated OTLP/HTTP protobuf endpoint ending
  exactly in `/v1/traces`; plaintext HTTP credential endpoints are refused
  everywhere except loopback hosts (local collector fixtures). Generic
  applications may use the internal HTTP gateway. No remote gRPC, URL
  credentials, query strings, fragments, redirects or proxy-environment
  forwarding. TLS trust uses the system CA or the explicit CA file;
  certificate verification cannot be disabled.
- Export uses one daemon worker, queue capacity 2,048 completed spans, batches
  of 128 and a 4 MiB serialized request cap. Completion age starts at SDK
  `on_end`, so a long-running span is fresh when it finishes. Queue entries
  expire at 300 seconds. Every HTTP retry, including reconnects, checks the
  oldest span deadline before connection and again before writing the body.
  Each socket attempt is capped at three seconds; upstream export/retry
  budget is ten seconds. No durable replay spool exists.
- These are sender admission checks, not a hard delivery-time guarantee
  during OS suspension, uninterruptible DNS or a broken network. Shutdown
  closes admission, drops queued spans observably and interrupts exporter
  retry waits; caller waiting is bounded. An already-running socket operation
  may finish before its timeout. A remote 2xx is HTTP acceptance, not proof
  that Tempo retained every span. Monitor gateway/backend discard metrics.
- Exception events, status descriptions and **all span-link attributes** are
  removed before OTLP serialization. Link trace/span IDs remain. SDK limits
  additionally cap attributes and links. Helpers emit only operational
  metadata; never pass payloads in span names or arbitrary attributes.
  Gateway redaction remains a separate boundary.
- Full redacted tool arguments/results go to PR49 CaptureCore, with opaque
  `llm.payload.ref` and status on spans. An ended span can retain `pending`;
  the private reader is authoritative for availability/expiry. No payload
  bodies, credentials, query strings or arbitrary application messages enter
  integration logs. This is not a replacement for the application's own
  logging/redaction policy.
- Traces and payloads retain the approved seven-day backend policy. Plaintext
  TrueNAS storage is accepted. Garage data **and metadata** snapshot exclusion
  and physical expiry are PR41/PR49 live gates. This SDK adds no backup.

## Generic Python applications

Set `LAB_OTEL_ENABLED=true` and an explicit endpoint; absent opt-in starts no
telemetry workers, metrics or payload capture, even if another provider or
payload flag exists in the process. Use signal-specific
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (full path), or
`OTEL_EXPORTER_OTLP_ENDPOINT` (origin; `/v1/traces` is appended). Signal header,
timeout and CA settings take precedence over standard `OTEL_EXPORTER_OTLP_*`
fallbacks. Percent-encoded header values are decoded; control characters are
rejected. Only `http/protobuf` is supported by this implementation.

Call `configure(service_name, service_version)`, then declare up to 64 fixed
route templates with `configure_routes([...])`. WSGI/ASGI wrappers emit
`<namespace>_http_requests_total{route,method,status}` and
`<namespace>_http_request_duration_seconds{route,method}`. Undeclared routes,
unknown methods and invalid statuses collapse to bounded values. Trace IDs
are exemplars, not labels. Mount `metrics_wsgi_app()` at the app's private
scrape path; OpenMetrics content negotiation exposes exemplars. WSGI lazy
iteration/close and ASGI cancellation preserve the original result/error.

Use `http_client_span`/`inject_trace_headers` for client context and
`llm_call_span`/`record_llm_usage` for client-observed model timings/tokens.
`tool_execution` delegates full redacted payload capture to PR49. A failed
adapter cannot replace tool results or exceptions. Attach `correlate_logs`
only to a dedicated integration logger: its fixed events omit arbitrary
message and exception text. Shut down the handle on application exit.

## Hermes plugin lifecycle and configuration

The real loader reads `$HERMES_HOME/plugins/lab-telemetry/plugin.yaml` and
`__init__.py`. `python_runtime: external` means dependencies are provisioned
by the operator, **not** that the plugin runs in a subprocess. The verified
mode is `plugins.isolation: in_process`. Do not change a managed host-isolation
policy to enable this plugin; `isolation: host` needs a separate compatibility
check. Use the same provisioned Python environment as Hermes.

Configuration belongs to `plugins.entries.lab-telemetry.settings`, read via
`ctx.get_config`. Credentials are resolved with `agent.secret_scope.get_secret`
and snapshotted for the instance. No plugin code changes `os.environ`.
Telemetry and cleanup workers preserve the originating context; shared-core
workers use only the explicit snapshot and require no later profile lookup.

An **example to compose only after approval** (paths/endpoints are placeholders,
not deployable configuration):

```yaml
plugins:
  enabled: [lab-telemetry] # append; preserve existing enabled plugins
  entries:
    lab-telemetry:
      settings:
        enabled: true
        service_version: 17c691fd7b95c605639c41a37aeb86be576ac7a5
        telemetry_path: /opt/lab-telemetry/app_telemetry.py # trace_delivery.py adjacent
        payload_adapter_path: /opt/lab-payloads/llm_payload_capture.py
        traces:
          endpoint: https://REPLACE_PRIVATE_GATEWAY/v1/traces
          headers_secret: LAB_OTEL_TRACES_HEADERS
          timeout_seconds: 10
        metrics: {host: 127.0.0.1, port: 9465}
        payload:
          enabled: true
          endpoint: https://REPLACE_PRIVATE_GARAGE
          bucket: llm-payloads
          region: us-east-1
          access_key_id_secret: LLM_PAYLOAD_S3_ACCESS_KEY_ID
          secret_access_key_secret: LLM_PAYLOAD_S3_SECRET_ACCESS_KEY
          retry_age_seconds: 300
```

Inject referenced secrets through the existing private secret workflow; none
belong in this configuration, URLs or dashboard links. Each concurrently
loaded profile needs a distinct loopback port. Host Alloy owns scraping
`http://127.0.0.1:9465/metrics` and forwarding it. The listener rejects
non-loopback binds, non-GET requests and other paths. No public metrics
listener, second scrape owner or OTLP metrics/logs pipeline is added.

| Supported Hermes surface | Behavior |
| --- | --- |
| `llm_request` middleware | Root `hermes.turn` at first provider request; one `llm.call` client span per request; replace W3C headers without baggage |
| `post_api_request` / `api_request_error` | End LLM span with measured timing/TTFB/tokens or type-only error; keep ended context for subsequent tools |
| Actual runner `post_tool_call` | Child `tool.execute <name>` with core duration/status and redacted payload reference; request identity must match the turn |
| `post_llm_call` | End root at actual turn finalization after the tool loop and remove request contexts |
| `on_session_end` / `ctx.on_unload` | Close incomplete roots; unload removes registrations, metrics listener, logger handler and workers |

Bookkeeping is bounded to 64 turns/256 request contexts; a background sweeper
expires idle contexts after five minutes, even with no later traffic. A long
idle tool or API call can therefore outlive its context; eviction/expiry is
explicit on spans. There is no claim of perfect attribution after eviction.
Turn duration begins at the first LLM request, not at initial user input.

| Metric | Bounded dimensions / meaning |
| --- | --- |
| `hermes_agent_operations_total` | `operation=llm/tool/turn`, `outcome`; LLM `ok/error`, tool actual core `ok/error/blocked/cancelled/unknown`, turn `completed/abandoned` |
| `hermes_agent_operation_duration_seconds` | Histogram by `operation`, with `trace_id` exemplars |
| `hermes_telemetry_observer_failures_total` | Failed observational callbacks |
| `hermes_tool_payload_capture_total` | Per-instance shared-core counters by fixed `outcome` |
| `lab_otel_spans_dropped_total` | `reason=expired/queue_full/export_failed/shutdown/invalid` |
| `lab_otel_export_batches_total`, `lab_otel_export_attempts_total` | HTTP acceptance/failure and actual attempt counts |
| `lab_otel_queue_spans`, `lab_otel_queue_oldest_age_seconds` | Waiting completed spans; excludes in-flight export |

Turn `completed` means finalization occurred: the hook does not expose overall
turn success. LLM/tool operations are not fabricated HTTP requests. Model,
request, session and tool-call IDs are never metric dimensions. Correlated JSON
events `llm_completed`, `tool_completed`, `turn_completed` carry trace/span
IDs; a `tool_completed` record additionally carries the opaque
`llm.payload.ref` dotted key when payload capture is enabled. The SDK
resource never stores `host.name`: the gateway stamps the authoritative
hostname.

## One-shot canary entry point

`hermes_canary.py` is the VFO-74 acceptance entry point. It instantiates the
real `run_agent.AIAgent` from the pinned source and calls
`run_conversation` exactly once in an isolated `HOME`/`HERMES_HOME`; Hermes
handles every provider request, tool dispatch and finalization itself. The
runner never calls telemetry middleware, observer hooks, the tool runner, a
turn finalizer or any SDK completion directly, and never fabricates a final
marker. Supported `AIAgent` parameters bound the run: `max_iterations`,
`run_budget_seconds`, `enabled_toolsets` (one registered read-only canary
tool), `skip_context_files`, `skip_memory`, `skip_background_review`,
`quiet_mode`, an explicit provider/base_url/api_key and no fallback model.
Before the conversation the runner verifies the loaded tool surface is
exactly that one tool with the expected schema; a supported `pre_tool_call`
plugin guard blocks any extra tool execution with a fixed message.

Collector contract (host scrape ownership, VFO71):

- The events file is a private JSONL stream (0600, never through a symlink,
  parent directories never chmod'ed) of allowlisted records only: the
  plugin's fixed events plus `canary_started`/`canary_finished`. Every other
  stdout/stderr byte is discarded at the file-descriptor level; nothing is
  captured and no leak scan runs.
- After plugin load the runner probes the loopback metrics listener, then
  holds a bounded pre-turn startup window (`--pre-turn-wait-file` for an
  explicit operator file, or `--pre-turn-seconds`, default 10) so the host
  collector can make its first scrape before the turn; a controlled
  foreground start passes `--pre-turn-seconds 0`.
- The turn is followed by bounded trace flush (sender admission: HTTP 2xx
  acceptance with no drops only — backend retention is verified
  independently), span-topology validation and a bounded post-turn listener
  hold (`--hold-seconds`, default 120, maximum 900) that keeps
  `127.0.0.1:9465/metrics` serving after the flush succeeded, long enough
  for the collector to scrape the completed turn.
- Credentials come from explicitly named environment variables only, are
  removed from the process environment before any Hermes import, and the
  ephemeral home is always deleted. `HERMES_DISABLE_LAZY_INSTALLS=1` is set
  before any Hermes import. Source pin verification checks the git HEAD
  commit and tolerates the operator's dirty package-lock edit on the real
  host; an archive without `.git` is reported unverified.

### Running one foreground turn

Use the Python interpreter from the pinned Hermes checkout and provision the
telemetry requirements in a private dependency directory. The pinned tool
dispatcher also imports `snowballstemmer==3.1.1`; include it in that directory
if the checkout interpreter lacks it. Keep the existing gateway running.

Set `LAB_CANARY_LLM_BASE_URL` to the isolated OpenAI-compatible endpoint,
`LAB_CANARY_LLM_MODEL` to its exact model alias, and inject
`LAB_CANARY_LLM_API_KEY` and `LAB_OTEL_TRACES_HEADERS` into the one-shot
process. For tool capture, also inject `LLM_PAYLOAD_S3_ACCESS_KEY_ID` and
`LLM_PAYLOAD_S3_SECRET_ACCESS_KEY` from the dedicated VM writer and set
`LAB_CANARY_PAYLOAD_ENDPOINT=https://llm-payload-writer.prod.fondevilla.io`.
The reader token stays on the operator machine.

```sh
"$HERMES_SOURCE/venv/bin/python" hermes_canary.py \
  --hermes-source "$HERMES_SOURCE" --deps-dir "$CANARY_DEPS" \
  --payload-adapter "$CAPTURE_ADAPTER" --events-file "$RUN_DIR/events.jsonl" \
  --pre-turn-wait-file "$RUN_DIR/begin" --hold-seconds 900
```

Use a new private run directory. Once port 9465 is serving, start the scoped
collector on the new event file. After the first successful scrape and
ingestion, create `begin` to release one turn. Check the two provider spans,
the requesting span's tool child, its log and exemplar, and authenticated
retrieval of the same captured object. The runner unloads the plugin and
removes its temporary profile at exit. Stop the scoped transports after
verification. The default profile and service require no reconfiguration.

## Verification and activation gates

`tests/run.sh` requires a pinned Hermes source archive and the reviewed PR49
adapter path; it fails if tests skip. Use a disposable venv with
`requirements.txt`, LiteLLM 1.96.2 and the dependencies required to import the
pinned Hermes source; set `LAB_HERMES_DEPS` to a disposable dependency overlay
for source imports the venv lacks (the canary e2e uses it). Tests exercise:

- The one-shot canary end to end through the real `AIAgent` dispatch against
  a loopback mock OpenAI-compatible provider (SSE: one tool call, then one
  final completion) and a loopback OTLP collector: completion, a single tool
  result, W3C IDs on both client requests, span parentage (both `llm.call`
  client spans under the turn root, the tool span under its requesting
  span), the allowlisted JSONL stream, the bounded pre-turn window and
  post-turn hold, and the refusal gates (missing secret, plaintext remote
  endpoint, dotenv source, no-tool-call model, foreign tool, wait-file
  timeout). Fixtures are not live acceptance.
- Actual external plugin discovery in temporary profiles, supported dispatch,
  the real `model_tools.handle_function_call` with a safe registered echo
  tool, and the real turn-finalizer hook path; unload, force reload, disabled
  configuration, profile credential/registry isolation and idle cleanup.
- Loopback metrics/real OpenMetrics exemplars, correlated logs, redacted tool
  payloads and preserved results under errors/stalled upload. Mock LLM/S3
  responses; no production provider or live Garage calls in these tests.
- Pinned LiteLLM callbacks with a loopback mock provider: sync/streaming/retry,
  connected turn→LLM→tool, payload refs, provider failures and cancellation.
- Actual upstream HTTP exporter and protobuf decoding, queue saturation and
  expiry, completion-age semantics, expiry between retry/connect/body,
  outage recovery, bounded shutdown, redirects, TLS verification and removal
  of link attributes/events/status text on the wire.
- WSGI/ASGI propagation and failure semantics, route cardinality, log privacy,
  explicit opt-out and no global-provider replacement.

Parent verification on 2026-12-04 passed 32 tests with no skips. The PR49
core-import addition also passed its 55-test suite. No live acceptance is
implied. Remaining rollout gates:

1. Merge accepted dependencies; pin and provision this library plus the
   `CORE_ONLY` PR49 adapter in the Hermes runtime. Confirm the deployed Hermes
   pin, runtime dependencies/isolation mode and per-profile settings/secrets.
2. Activate private gateway/source mapping (VFO63/68), payload store (VFO64/73),
   host scrape ownership (VFO71), Prometheus exemplars (VFO65) and dashboards
   (VFO75). Validate resource envelope, payload/trace byte rates and loss
   budgets with a canary; synthetic tests are not capacity measurements.
3. With separately authorized deployment, run a real Hermes turn and verify
   connected Tempo trace, Loki log, exemplar and redacted payload retrieval;
   then outage/recovery/unload behavior. Check missing/expired reader objects
   and seven-day physical cleanup. The reader LAN/Tailscale scope remains an
   independent pending decision; Grafana remains LAN **and** Tailscale.
4. Extend request-only instrumentation to real-estate-monitor only after its
   ownership/reactivation decision. Its read-only inspected pin is
   `53112456470f0b4a6abc0464aba1e8cb0712e89e`, with user edits preserved; it
   cannot substitute for an agent tool canary. Do not blindly instrument
   unrelated third-party workloads.

Rollback: disable the profile setting/plugin and use Hermes's supported reload
(or an authorized restart). `ctx.on_unload` tears down the instance. Remove
its host scrape target only after confirming ownership; never remove existing
application telemetry or data to roll back this plugin.
