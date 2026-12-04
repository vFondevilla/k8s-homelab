# Shared telemetry contract (VFO-68)

Source-side contract for the whole-lab OpenTelemetry rollout. It covers the management cluster, tenant/VPS clusters, standalone Linux hosts, applications, and LLM instrumentation. All actual source identities, rates, Kubernetes selectors, and capacity remain provisional until inventory and live verification. Nothing in this component activates Argo or public telemetry intake.

## Endpoints and backends

| Path | Endpoint | Contract |
| --- | --- | --- |
| Management OTLP | `alloy-otlp-gateway.alloy.svc:4317` gRPC; `:4318` HTTP/protobuf | Management-only route; staged internal reach policy |
| Remote OTLP | HTTPS write proxy, PR39/VFO-63 | Basic auth; exact POST `/v1/traces`, `/v1/metrics`, `/v1/logs`; auth removed before proxying; explicit credential-to-listener mapping required |
| Tenant fixture | proxy to gateway `:4328` HTTP | Synthetic `tenant-fixture-a` cluster fixture only |
| Host fixture | proxy to gateway `:4338` HTTP | Synthetic `linux-fixture` host fixture only; no cluster identity |
| Traces | `tempo.tempo.svc:4317` | Tempo 2.9.0 monolithic, 7 day retention, 5 MiB trace / 2048 byte attribute caps |
| Logs | `http://loki.loki.svc.cluster.local:3100/otlp/v1/logs` | Loki 3.6.7 native OTLP/HTTP, 14 day retention |
| Metrics | `http://kube-prometheus-stack-prometheus.prom.svc:9090/api/v1/otlp/v1/metrics` | Prometheus 3.1.0, chart 68.4.5, 30 day retention, cumulative OTLP, one hour out-of-order window; receiver staged |
| Native paths | Prometheus remote-write `/api/v1/write`; Loki push `/loki/api/v1/push` | Remain first-class. Scrape and stdout owners must not be duplicated through OTLP. |

Alloy v1.22.0 `otlphttp` appends `/v1/{signal}` to the base endpoint. The non-default Loki and Prometheus paths use their verified absolute endpoint overrides.

## Trusted source attribution

The authenticated proxy maps `$remote_user` from successful Basic authentication to a dedicated gateway receiver port. It does not forward the credential or accept sender-supplied identity headers. The gateway stamps the static identity attached to that receiver before any shared batching. Unknown mappings are denied at the proxy and have no reachable default receiver. In-cluster management traffic uses the standard ports under the staged namespace policy and receives `k8s.cluster.name=management`.

The fixture mappings are deliberately synthetic: `tenant_fixture_a → tenant-fixture-a` at `4328`; `linux_fixture → host.name=linux-fixture` at `4338`. Real mappings require the accepted inventory, real names, dedicated credentials, and source-specific rates. Kubernetes sources carry actual cluster identity; standalone hosts carry `host.name` and never invent a cluster. Gateway stamping overwrites spoofed `k8s.cluster.name`, `host.name`, and `deployment.environment.name`. `service.*` remains sender metadata and does not authorize or choose a source.

PR39 composition is staged under `staged/proxy-compat/`. Its per-credential route mapping, unmapped-source denial, 1 request/second plus burst-4 request limiter, and fixed-route 429/limiter logging must be integrated and tested with fake credentials before the proxy is activated. The limiter is per authenticated user, not per IP; body size is capped at 16 MiB. Rate denials are observable in proxy access logs by source, fixed route, status, and limiter result; no body, credential, query, or arbitrary path is logged. This is a request-rate bound, not a byte/event-rate guarantee.

## Identity and labels

Resource identity is authoritative. Prometheus promotes `service.name`, `service.namespace`, `service.instance.id`, `service.version`, `deployment.environment.name`, `k8s.cluster.name`, and `host.name` to labels (`service_name`, `service_namespace`, `service_instance_id`, `service_version`, `deployment_environment_name`, `k8s_cluster_name`, `host_name`). Counters gain `_total`; units follow `UnderscoreEscapingWithSuffixes`. Exemplars may contain trace/span IDs; they are not labels.

Metric datapoint attributes are allowlisted to bounded operational dimensions: HTTP method/status, `error.type`, GenAI operation/provider/request model/response model/token type, and `llm.token.type`. Model dimensions must remain from a bounded deployment-owned list. Request IDs, trace IDs, span IDs, payload refs, prompts, arbitrary URLs, and arbitrary user values do not become metric datapoint labels. Latency and token quantities belong in metric values, not high-cardinality labels. Loki indexes only `service_name`, `deployment_environment_name`, `k8s_cluster_name`, and `k8s_namespace_name`; other permitted metadata stays structured. Native Loki label names remain unchanged until VFO-69 consolidates log pipelines.

Tempo may return success while discarding an oversized trace. Watch `tempo_discarded_spans_total{reason="trace_too_large"}`. Loki drops such as over-age samples appear in `loki_discarded_samples_total`. Exporter 2xx alone is not delivery proof.

## Redaction and payloads

Pinned Alloy OTTL filters known credential keys case-insensitively from resource, scope, span, span event, metric resource/scope/datapoint, and log resource/scope/record attributes. Known HTTP body/header and GenAI prompt/completion/message/tool fields are removed; the log text path additionally masks common bearer and key/password token forms. Metric datapoint attributes are allowlisted as above. `llm.payload.ref` and `llm.payload.status` are deliberately retained for traces/log metadata. No unconstrained prose scanner is claimed: senders must not log arbitrary prompts, credentials, or payload bodies, and source review remains required.

The transform component in pinned Alloy 1.22.0 does not expose span-link attributes. Source onboarding that emits link attributes is gated until the SDK removes those attributes or a verified sanitizer is added. Tempo's size cap bounds storage but does not make an unsanitized link safe. PR49's body-free `llm.payload.ref/status` interface is the accepted payload contract; PR48 is not accepted. The payload-reader LAN-versus-Tailscale access scope is unanswered and must remain a gate. Plaintext at rest is explicitly accepted; no encryption-at-rest requirement is introduced here.

## Propagation, ownership, and SDKs

W3C tracecontext (`traceparent`, `tracestate`) is required. Baggage is allowlisted to `llm.request.id`, `llm.payload.ref`, `llm.payload.status`, and `deployment.environment.name`; it is never promoted to metric labels. Initial sampling is explicit 100% for traces. Metrics use cumulative temporality only. Applications use asynchronous batch export and a five-minute maximum in-memory replay age.

Configure only signals owned by that application. This remote example uses the proxy's exact HTTP `/v1/traces` route, per-source Basic credential, and 100% trace sampling:

```bash
# TELEMETRY_BASIC_AUTH_B64 is injected from the source's secret manager.
# It contains base64(username:password), unique to the inventoried source.
OTEL_TRACES_EXPORTER=otlp
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_ENDPOINT=https://telemetry.<tailnet-domain>
OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic ${TELEMETRY_BASIC_AUTH_B64}"
OTEL_TRACES_SAMPLER=always_on
OTEL_BSP_SCHEDULE_DELAY=5000
OTEL_BSP_MAX_QUEUE_SIZE=2048
OTEL_BSP_MAX_EXPORT_BATCH_SIZE=512
OTEL_BSP_EXPORT_TIMEOUT=10000
```

The Basic credential is sent only to the authenticated HTTPS proxy; PR39 removes it before forwarding. Do not copy it into configuration files, Git, logs, or another sender's environment. The bounded in-memory span queue has four maximum-sized batches and a 10 second export timeout; at one exporter worker and a 5 second schedule delay, fresh spans leave or drop within at most 45 seconds. Persistent sender queues are prohibited. The 5 minute sender replay allowance is a conservative upper bound for independently buffered sources, not permission to persist OTLP at this gateway.

Only an application that owns metrics should add `OTEL_METRICS_EXPORTER=otlp`, `OTEL_METRIC_EXPORT_INTERVAL=30000`, and `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=cumulative`; its periodic reader creates fresh cumulative points, has no disk spool, and has a 10 second exporter timeout. Native-scraped Prometheus targets must not enable an OTLP duplicate. Only an application that owns logs should add `OTEL_LOGS_EXPORTER=otlp`; stdout/file logs remain under the native log collector. Remote senders use the source's dedicated credential and HTTPS; the proxy exposes OTLP/HTTP only. gRPC uses port 4317 for in-cluster senders with `OTEL_EXPORTER_OTLP_PROTOCOL=grpc`; do not point remote gRPC senders at the HTTP-only PR39 proxy. Any independently buffered sender must discard datapoints older than five minutes before retry or replay.

| Source | Owner | Path |
| --- | --- | --- |
| Management metrics | Prometheus Operator | native scrape |
| Management container logs | Promtail now; VFO-69 migration owner later | native Loki push |
| Tenant/VPS metrics | one cluster Alloy collector per cluster | native remote-write WAL via authenticated proxy |
| Tenant/VPS node logs | node Alloy DaemonSet | native Loki push |
| Standalone Linux | Ansible-managed Alloy | source-specific OTLP listener only for app/host OTLP; native paths remain preferred for existing scrape/log sources |
| Network devices | Unpoller, SNMP exporter, syslog receiver | native paths |
| Apps/LLM | SDK/instrumentation | OTLP only for app-owned signals |

No collector should own the same source twice. Scrape owners keep their own native remote-write WAL; this gateway has no scraping or log tailing.

## Queue, loss, and durability

Each gateway exporter has one consumer, one queued batch, a 3 second per-request timeout, and 10 second finite retry. Conservatively allow 16 seconds per batch (request plus retry window and last attempt); one active plus one queued batch bounds gateway residence to 32 seconds. Queue overflow drops immediately. With the sender's maximum 5 minute replay window, total sender-to-last-attempt exposure is at most 5m32s, comfortably under Prometheus' one-hour stale-sample horizon. The documented SDK trace-only example is tighter (at most 45 seconds in its bounded in-memory queue); app-owned cumulative metric points are created on the 30 second periodic reader and have a 10 second export deadline. Clock skew has more than 54 minutes of margin. Prometheus' too-old response is HTTP 500; Alloy retries only within the bounded budget and reports exporter errors/queue changes before dropping. The disposable fixture must exercise the permanent 500 behavior and verify queue drain and stable failed-request counters. No persistence extension is enabled. Restart, overflow, or retry expiry can lose OTLP telemetry. Scrape-owning roles' native WAL is separate.

## Access, storage, and remaining rollout gates

The approved architecture is lightweight single-instance Prometheus/Grafana/Loki/Alloy with monolithic Tempo and no Kafka. Gaps and downtime are accepted. Prometheus and Garage use TrueNAS iSCSI/ext4 with Retain. Grafana is authenticated HTTPS over both LAN and Tailscale; telemetry endpoints are private. Retention is 30 days metrics, 14 days logs, 7 days traces/payloads. Live rates, inventory, resource envelopes, labels/selectors, and API/PVC state remain unverified and provisional pending measurement. The gateway component does not register with Argo or deploy itself.

Before activation: accept the PR39 proxy integration and source inventory; accept Prometheus PR43 stage-c, Loki PR47, Tempo PR45, and payload contract PR49; render and verify actual selectors; measure production rates/resources; verify real Garage retention/outage behavior; decide the payload-reader access scope; and add the ApplicationSet path only after those gates pass. No NAS, credential, Tailnet, merge, or live cluster changes are part of this source-only draft.
