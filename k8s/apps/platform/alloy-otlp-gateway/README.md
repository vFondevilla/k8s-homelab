# Alloy OTLP gateway

Source-only gateway component for VFO-68. It is a distinct, single-replica Alloy release (chart `1.16.0`, Alloy `v1.22.0`) in the existing `alloy` namespace. The existing node/cluster Alloy release is not changed. This role receives OTLP only; it does not scrape or tail files.

## Routing and identity

The normal receiver on `4317/4318` is reserved for the management-cluster route. Remote HTTP sources use separate listener ports selected by the authenticated PR39 proxy mapping. The checked-in `tenant_fixture_a` and `standalone_linux_fixture` identities and ports (`4328` and `4338`) are synthetic test values. A source must not be added until its real cluster or host identity is in the accepted inventory and its credential is explicitly mapped. Unknown credentials have no proxy mapping and are denied. Client headers, resource attributes, and service names cannot select an identity.

Identity is overwritten per receiver before records enter the shared limiter, redaction, or batch path. Cluster routes set `k8s.cluster.name`; standalone hosts remove that key and set `host.name`. The staged proxy compatibility snippet is in `staged/proxy-compat/nginx-source-routing.conf`; it composes with PR39's exact POST-only routes, Basic auth, stripped `Authorization`, and body/query-safe logs. It adds per-source request limits and denial status logging. It is not activated here.

## Safety and loss

Each signal exporter has one consumer, one queued batch, a 3 second request timeout, and a 10 second retry deadline. Conservatively, a batch can occupy one active request plus its retry period and final request timeout (at most 16 seconds); with one additional queued batch, total residence is at most 32 seconds. Queue overflow is immediate loss. Senders must cap in-memory replay at five minutes and drop older telemetry. The combined bound (5m32s) is well below Prometheus' one-hour too-old horizon, with substantial clock margin. Prometheus returns HTTP 500 for permanently too-old samples; the gateway retries only within the stated bound and then drops. There is no persistent OTLP queue. A process restart, overflow, or expiry can lose telemetry.

The proxy limits each authenticated source to 1 request/second with a burst of four and caps OTLP bodies at 16 MiB. Rate denials return 429 and are logged with a fixed route, authenticated source name, status, and limiter result. No credential, request body, query string, or arbitrary path is logged. This is a request admission limit, not a byte or event budget; the 16 MiB body cap bounds an individual request.

The transform removes known credential and body fields case-insensitively from resource, instrumentation-scope, span, span-event, metric resource/scope/datapoint, and log resource/scope/record attributes. Metric datapoint labels use an allowlist for bounded operation/model/token/error/method/status dimensions; request, trace, and payload IDs are excluded. Known GenAI message fields are dropped. Opaque `llm.payload.ref` and `llm.payload.status` remain available in trace/log metadata. The accepted PR49 contract keeps payload objects body-free at the telemetry interface; PR48 is not treated as accepted. Arbitrary secret detection in free-form prose is not promised. Span-link attributes cannot be filtered by the pinned Alloy transform contexts, so onboarding sources that emit link attributes is gated until their SDK strips them.

## Backends and contract

- Traces: Tempo `2.9.0`, `tempo.tempo.svc:4317`.
- Logs: Loki `3.6.7`, native OTLP/HTTP `/otlp/v1/logs`.
- Metrics: Prometheus `3.1.0`, native OTLP/HTTP `/api/v1/otlp/v1/metrics`.

The full sender, identity, ownership, retention, label, and rollout contract is in [TELEMETRY_CONTRACT.md](TELEMETRY_CONTRACT.md). Initial capture is 100% of traces. Metrics retention is 30 days, logs 14 days, traces 7 days, and payloads 7 days. Prometheus and Garage data use TrueNAS iSCSI/ext4 with Retain. Plaintext at rest is accepted. Grafana access is authenticated HTTPS over LAN and Tailscale; telemetry intake is private. Payload-reader LAN versus Tailscale-only access remains undecided and is a rollout gate.

## Validation and activation

Run `tests/verify.sh` with pinned Alloy and Kustomize/Helm binaries. Set `KUBECONFORM` for Kubernetes schema validation (the upstream ServiceMonitor schema is skipped when unavailable), `TEMPO_BINARY`, `LOKI_BINARY`, and `PROMETHEUS_BINARY` to run the disposable three-backend fixture, and `NGINX_BINARY` to exercise the proxy snippet with fake credentials. The fixtures use synthetic source mappings only. Runtime validation covers source identity, adversarial redaction contexts, metric label filtering, all three routes, queue outage/expiry/overflow, and backend recovery. Staged proxy config has its own optional loopback test when the pinned nginx binary is available.

Still gated: actual inventory and credential-to-source mapping; acceptance and composition of PR39/PR43 stage-c/PR45/PR47/PR49; live selectors and rates; production resource sizing; live cluster/API/PVC verification; real Garage outage and retention proof; payload-reader access scope; and Argo ApplicationSet registration. No live endpoint or Argo application is created by this component.
