# Shared telemetry contract (VFO-68)

Normative contract for the whole-lab OpenTelemetry rollout under [VFO-12].
VFO-69 (management logs / Promtail retirement), VFO-70 (tenant/VPS clusters),
VFO-71 (Linux hosts), VFO-72 (network devices), VFO-73 (LLM payloads) and
VFO-74 (application instrumentation) must conform to this file. Changes here
require updating this document in the same PR series.

Status: source-side only. Live cluster endpoints, Argo state, rates and
resource sizing remain unverified rollout gates (see the VFO-62 baseline and
the VFO-68 issue evidence). Nothing in this repo activates a live endpoint.

## 1. Endpoints

| Path | Endpoint | Protocol | Notes |
| --- | --- | --- | --- |
| Gateway intake (in-cluster) | `alloy-otlp-gateway.alloy.svc:4317` | OTLP/gRPC | pod labels `app.kubernetes.io/name=alloy`, `app.kubernetes.io/instance=alloy-otlp-gateway` |
| Gateway intake (in-cluster) | `alloy-otlp-gateway.alloy.svc:4318` | OTLP/HTTP (protobuf; JSON accepted) | same pods |
| Remote intake (tenant/VPS/hosts) | HTTPS write proxy `observability-ingress` (PR39/VFO-63) | OTLP/HTTP POST `/v1/traces`, `/v1/metrics`, `/v1/logs` only | per-source Basic auth; `Authorization` stripped upstream; no query/admin paths routed |
| Traces route | `tempo.tempo.svc:4317` (HTTP `:4318`) | OTLP/gRPC preferred | Tempo 2.9.0 monolithic (PR45), 7d retention, 5 MiB/trace, 2048 B attribute cap |
| Logs route | `http://loki.loki.svc.cluster.local:3100/otlp/v1/logs` | OTLP/HTTP | Loki 3.6.7 native OTLP (PR47), 336 h retention |
| Metrics route | `http://kube-prometheus-stack-prometheus.prom.svc:9090/api/v1/otlp/v1/metrics` | OTLP/HTTP | Prometheus 3.1.0 (chart 68.4.5, release `kube-prometheus-stack`, ns `prom`), `UnderscoreEscapingWithSuffixes`, 1 h out-of-order window, receiver activation staged (PR43 stage-c) |
| Native paths (first-class, unchanged) | Prometheus remote-write `/api/v1/write`, Loki push `/loki/api/v1/push` | as today | scrape-owning roles keep native remote-write WAL; do not route scrapes through this gateway |

Verified against the pinned binaries in `tests/integration-gateway.py`:
Alloy v1.22.0 `otlphttp` exporter appends `/v1/{signal}` to `client.endpoint`
by default; the non-default backend paths above are set with the absolute
`logs_endpoint` / `metrics_endpoint` full-URL overrides.

## 2. Identity and attribution

Authoritative (stamped or overwritten by the gateway at the trusted boundary):

- `k8s.cluster.name` = `management` (per-cluster value on tenant/VPS gateways)
- `deployment.environment.name` = `homelab`

Client-supplied metadata (trusted only as far as the sender's own discipline;
never used for authorization): `service.name`, `service.namespace`,
`service.instance.id`, `service.version`.

Host sources use `host.name` instead of cluster identity.

Remote per-source attribution: the PR39 write proxy authenticates each source
(Basic credential) but does not forward an identity header to the gateway.
Precise per-source attribution for remote senders is a **VFO-63 follow-up**
(proxy injects an authenticated source header, or per-source listener ports).
Until then the gateway must not trust any client-supplied identity header;
OTLP receivers never propagate request headers to backends, so header
spoofing cannot reach Tempo/Loki/Prometheus through this path.

## 3. Label mapping

Prometheus (OTLP translation `UnderscoreEscapingWithSuffixes`): promoted
resource attributes `service.name`, `service.namespace`,
`service.instance.id`, `service.version`, `deployment.environment.name`,
`k8s.cluster.name`, `host.name` → `service_name`, `service_namespace`,
`service_instance_id`, `service_version`, `deployment_environment_name`,
`k8s_cluster_name`, `host_name`. Counter names gain `_total`; units are
appended per the suffix strategy. Exemplars carry `trace_id`/`span_id`
(storage 100000).

Loki (PR47 `otlp_config` allowlist): index labels only `service_name`,
`deployment_environment_name`, `k8s_cluster_name`, `k8s_namespace_name`.
Instance, trace, request and payload identifiers are structured metadata,
never index labels. Native-push streams keep their existing label names
(`app`, `namespace`, `pod`, `container` from Promtail/Alloy file tailing);
queries that must span native and OTLP streams should match both label sets
(e.g. `{service_name="x"} or {app="x"}`) until VFO-69 consolidates the log
pipelines. Do not silently rewrite existing native label names.

Tempo: resource attributes preserved; span attribute values capped at
2048 B, trace at 5 MiB. Oversized traces are discarded with HTTP/gRPC success
— watch `tempo_discarded_spans_total{reason="trace_too_large"}`; backend
2xx is not delivery proof. Loki drops surface as
`loki_discarded_samples_total` (e.g. `greater_than_max_sample_age`).

## 4. Propagation and metric semantics

- W3C `traceparent`/`tracestate` propagation is mandatory for all SDKs and
  instrumented services.
- Baggage allowlist (propagated, never used as labels): `llm.request.id`,
  `llm.payload.ref`, `llm.payload.status`, `deployment.environment.name`.
  Everything else is stripped at SDK configuration where possible.
- Metrics temporality: **cumulative** only for the initial rollout. Delta
  requires a separate decision and Prometheus-side work; reject ambiguous
  duplicate metric paths (do not export the same series via both native
  scrape and OTLP).
- Non-blocking export is mandatory for applications: batch processors,
  bounded queues, short timeouts. Example (env-driven, works for HTTP and
  gRPC):

```bash
OTEL_TRACES_EXPORTER=otlp            # or otlp with OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_ENDPOINT=https://telemetry.<tailnet-domain>   # remote; in-cluster: http://alloy-otlp-gateway.alloy.svc:4318
OTEL_BSP_SCHEDULE_DELAY=5000 OTEL_BSP_MAX_QUEUE_SIZE=2048 OTEL_BSP_MAX_EXPORT_BATCH_SIZE=512
OTEL_BSP_EXPORT_TIMEOUT=10000
OTEL_METRICS_EXPORTER=otlp OTEL_METRIC_EXPORT_INTERVAL=30000
OTEL_LOGS_EXPORTER=otlp
```

  gRPC senders use port 4317 with `grpc` protocol. Export must never block a
  user request path; SDK queues drop on overflow by design.

## 5. Collection ownership (one owner per source)

| Source | Owner | Signal path |
| --- | --- | --- |
| Management cluster metrics | Prometheus Operator (ServiceMonitors/ScrapeConfigs) | native scrape → Prometheus |
| Management cluster container logs | Promtail today; Alloy node DaemonSet at VFO-69 cutover | Loki native push |
| Tenant/VPS cluster metrics | one Alloy cluster collector per cluster (VFO-70) | native remote-write WAL → write proxy `/api/v1/write` |
| Tenant/VPS node logs | node-scoped Alloy DaemonSet (VFO-70) | Loki native push |
| Linux hosts | Ansible-managed Alloy (VFO-71) | OTLP → write proxy; never double-collect cluster nodes |
| Network devices | Unpoller + SNMP exporter + syslog receiver (VFO-72) | native |
| Applications / LLM | SDK/instrumentation → OTLP gateway (this component) | OTLP routes above |

The gateway role performs **no** scraping and **no** log tailing. Promtail is
retired in VFO-69, not here.

## 6. Queues, loss and durability

- Gateway OTLP queues are bounded **in memory** (256 batches/exporter,
  4 consumers, retry ≤ 20 m with backoff). Process restart, queue overflow
  and retry expiry lose telemetry. This is accepted; no durable OTLP promise
  exists and no preview/experimental persistence (e.g. a file storage
  extension) may be enabled to imply one.
- Retry expiry is finite and comfortably below Prometheus' 1 h too-old
  window, so permanently stale batches are dropped, not retried forever.
- Scrape-owning roles (VFO-70 cluster collectors) use the native
  `prometheus.remote_write` persistent WAL — separate from this gateway.
  Log file positions persist; positions alone do not guarantee delivery.
- Observable loss/error signals (Alloy self-telemetry, `debug_metrics`
  enabled on exporters): `otelcol_exporter_queue_size` vs
  `otelcol_exporter_queue_capacity`, `otelcol_receiver_refused_*`,
  `http_client_request_*{error_type=...}` on the OTLP/HTTP exporters, plus
  backend discard counters (`tempo_discarded_spans_total`,
  `loki_discarded_samples_total`).

## 7. Redaction and LLM payload references

The gateway strips (attribute-key regex, span/event/resource/log contexts):
credential-like keys (`authorization`, `cookie`, `password`, `secret`,
`api_key`/`api.key`/`apikey`/`api-key`, `access_key*`, `access_token`,
`refresh_token`, `token`, `credential(s)`, `private_key`, HTTP header/body
mirrors) and full LLM content keys (`gen_ai.prompt*`, `gen_ai.completion*`,
`gen_ai.system.instructions`, `gen_ai.tool.call.arguments`,
`gen_ai.tool.call.result`, `gen_ai.tool.definitions`, `llm.prompt*`,
`llm.completion*`, `llm.request.functions*`, `llm.response*`, `prompt(s)`,
`completion(s)`, `messages`). Log bodies are pattern-redacted for
`Bearer`/`api_key`/`password`-style secrets.

Preserved opaque references: `llm.payload.ref` and `llm.payload.status`
(values `pending|available|failed|expired`) survive redaction on all signals.
Full (redacted) LLM bodies live only in the dedicated payload objects
(VFO-73, Garage `llm-payloads`, 7 d reader-enforced expiry). PR48's
callback/reader implementation is not yet an accepted contract; the
opaque-reference semantics above remain the interface.

No literal credentials in Git: backend access needs none in-cluster; remote
source credentials live in the write-proxy ExternalSecret (PR39). Namespace-
local ESO references only.

## 8. Retention

metrics 30 d (Prometheus) · logs 14 d (Loki compactor, 336 h) · traces 7 d
(Tempo blocks) · redacted LLM payload objects 7 d (reader-enforced expiry;
Garage expiration is asynchronous).

## 9. Activation gates (all remain open)

1. PR39 proxy accepted and deployed (remote intake + auth).
2. PR43 stage-c Prometheus OTLP receiver activation accepted.
3. PR47 Loki Garage overlay accepted (OTLP logs path live).
4. PR45 Tempo deployed.
5. Live NetworkPolicies applied per `staged/networkpolicies/` after namespace
   selector verification.
6. Argo registration of `k8s/apps/platform/alloy-otlp-gateway/overlays/management`
   into the management ApplicationSet — deliberately **not** included in this
   PR; add only after gates 1–5.

[VFO-12]: https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment
[VFO-68]: https://linear.app/vfondevilla/issue/VFO-68/observability-deploy-alloy-otlp-gateways-and-the-shared-telemetry
