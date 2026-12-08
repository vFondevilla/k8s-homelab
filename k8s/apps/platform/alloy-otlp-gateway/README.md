# Alloy OTLP gateway

The management cluster runs the VFO-68 gateway. It is a distinct, single-replica Alloy release (chart `1.16.0`, Alloy `v1.22.0`) in the existing `alloy` namespace. The existing node/cluster Alloy release is not changed. This role receives OTLP only; it does not scrape or tail files.

## Routing and identity

The normal receiver on `4317/4318` is reserved for the management-cluster route. The LAN proxy maps authenticated `codex-agent` writes to the metrics-only HTTP receiver on `4348` and authenticated `hermes` writes to the traces-only HTTP receiver on `4358` (VFO-15). Fleet HTTP sources use separate listener ports selected by the staged proxy mapping. The checked-in `tenant_fixture_a` and `standalone_linux_fixture` identities and ports (`4328` and `4338`) are synthetic test values. A source must not be added until its real cluster or host identity is in the accepted inventory and its credential is explicitly mapped. Unknown credentials have no proxy mapping and are denied. Client headers, resource attributes, and service names cannot select an identity.

Identity is overwritten per receiver before records enter the shared limiter, redaction, or batch path. Cluster routes set `k8s.cluster.name`; standalone hosts remove that key and set `host.name`. The Hermes agent receiver (VFO-15) removes all `k8s.*` keys and forces `host.name=hermes-agent`, `service.name=hermes-agent` and `deployment.environment.name=homelab` — the authenticated LAN receiver is the only path to that identity and a sender cannot spoof it. The LiteLLM OTel trace canary (VFO-15) sends to the management `4318` receiver over in-cluster HTTP; the staged policy admits only namespace `litellm` pods labeled `app.kubernetes.io/name=litellm-trace-canary`, on `4318` only. The staged source-routing config and `compose.py` renderer are in `staged/proxy-compat/`; the renderer reads the actual PR39 ConfigMap and composes with PR39's exact POST-only routes, Basic auth, stripped `Authorization`, and body/query-safe logs. Basic authentication completes on the front server before a private Unix-socket listener applies per-source request limits. Invalid passwords cannot consume a valid source quota. The sender header is overwritten and stripped before the gateway. The additive proxy egress policy permits the new source ports; gateway policy also allows its Prometheus self-scrape. It is not activated here.

## Safety and loss

Each signal exporter has one consumer, one queued batch, a 3 second request timeout, and a 10 second retry deadline. Conservatively, a batch can occupy one active request plus its retry period and final request timeout (at most 16 seconds); with one additional queued batch, the configured exporter budget is 32 seconds, plus the 1 second batch timeout. Scheduling/processing delay is additional; this is not a wall-clock guarantee under arbitrary overload. Queue overflow is immediate loss. Senders must cap in-memory replay at five minutes and drop older telemetry. A sender that enforces the five-minute freshness requirement has a nominal 5m33s sender/batch/export budget versus Prometheus' one-hour window. Sender enforcement and clock accuracy are onboarding gates; generic SDK environment variables alone do not prove an age bound. Prometheus returns HTTP 500 for permanently too-old samples; the pinned OTLP/HTTP exporter treats that HTTP 500 as permanent and drops immediately. Retryable transport/availability failures use the finite retry budget; native remote-write behavior is a separate contract. There is no persistent OTLP queue. A process restart, overflow, or expiry can lose telemetry.

The proxy limits each authenticated source to 1 request/second with a burst of four and caps OTLP bodies at 16 MiB. Rate denials return 429 and are logged with a fixed route, authenticated source name, status, and limiter result. No credential, request body, query string, or arbitrary path is logged. This is a request admission limit, not a byte or event budget; the 16 MiB body cap bounds an individual request.

The transform removes known credential and body fields case-insensitively from resource, instrumentation-scope, span, span-event, metric resource/scope/datapoint, and log resource/scope/record attributes. Metric resources and scopes are also allowlisted to avoid arbitrary target-info/scope series; datapoint labels use an allowlist for bounded operation/model/token/error/method/status dimensions; request, trace, and payload IDs are excluded. Known GenAI message fields are dropped. Opaque `llm.payload.ref` and `llm.payload.status` remain available in trace/log metadata. The accepted PR49 contract keeps payload objects body-free at the telemetry interface; PR48 is not treated as accepted. Arbitrary secret detection in free-form prose is not promised. Span-link attributes cannot be filtered by the pinned Alloy transform contexts, so onboarding sources that emit link attributes is gated until their SDK strips them.

## Backends and contract

- Traces: Tempo `2.9.0`, `tempo.tempo.svc:4317`.
- Logs: Loki `3.6.7`, native OTLP/HTTP `/otlp/v1/logs`.
- Metrics: Prometheus `3.1.0`, native OTLP/HTTP `/api/v1/otlp/v1/metrics`.

The full sender, identity, ownership, retention, label, and rollout contract is in [TELEMETRY_CONTRACT.md](TELEMETRY_CONTRACT.md). Initial capture is 100% of traces. Metrics retention is 30 days, logs 14 days, traces 7 days, and payloads 7 days. Prometheus and Garage data use TrueNAS iSCSI/ext4 with Retain. Plaintext at rest is accepted. Grafana access is authenticated HTTPS over LAN and Tailscale; telemetry intake is private. Payload-reader LAN versus Tailscale-only access remains undecided and is a rollout gate.

## Validation and activation

To inspect the staged PR39 composition, run `python3 staged/proxy-compat/compose.py /path/to/observability-ingress > /tmp/proxy-composed.yaml` from this component directory; this only renders YAML. Apply neither this output nor `networkpolicy-proxy-egress.yaml` until the inventory and access gates pass.

Run `tests/verify.sh` with pinned Alloy and Kustomize/Helm binaries. Set `KUBECONFORM` for Kubernetes schema validation (the default registry skips ServiceMonitor; parent validation also checked it directly against the CRD shipped in kube-prometheus-stack 68.4.5), `TEMPO_BINARY`, `LOKI_BINARY`, and `PROMETHEUS_BINARY` to run the disposable three-backend fixture, and `NGINX_BINARY` plus `ACCESS_COMPONENT=/path/to/observability-ingress` to exercise the composed proxy with fake credentials. The fixtures use synthetic source mappings only. Runtime validation covers source identity, adversarial redaction contexts, real metric datapoint/resource/scope label filtering, all three routes, actual queue-full loss and retry expiry with unchanged production timings, and backend recovery. A SIGKILL with queued metrics proves the documented loss; a fresh trace ID proves delivery after restart. Staged proxy config has its own optional loopback test when the pinned nginx binary is available.

The management Service admits the canary on 4317/4318, the LAN metrics
proxy on 4348, and the LAN Hermes traces proxy on 4358. Prometheus scrapes
12345. The LAN receiver stamps `host.name=codex-agent`, clears Kubernetes
resource attributes and filters datapoints older than five minutes before
batching; the Hermes traces receiver stamps
`host.name=service.name=hermes-agent` with `deployment.environment.name=
homelab` and connects the traces pipeline only (no metric or log owner is
added). See the [LAN metrics
runbook](../observability-ingress/RUNBOOK.md#codex-agent-lan-metrics).
Fleet write routes and payload capture remain staged. The pod
mounts a bounded disposable directory at `/tmp/alloy`. Queued telemetry may
be lost on restart. [Management acceptance record](../observability-preflight/README.md)
