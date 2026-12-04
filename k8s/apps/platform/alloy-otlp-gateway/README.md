# Alloy OTLP gateway

Central OTLP intake and routing role for the management cluster (VFO-68).
This is a **distinct Alloy release** (`alloy-otlp-gateway`) separate from the
existing node/cluster-wide `alloy` DaemonSet release. It receives OTLP only:
it never scrapes, never tails files, and owns no log or metric collection
source. The shared contract for senders and the remaining VFO-69..VFO-74
tasks is [TELEMETRY_CONTRACT.md](TELEMETRY_CONTRACT.md).

## Source

The management overlay uses the Grafana Alloy Helm chart at version `1.16.0`
(Alloy app version `v1.22.0`). The existing `alloy` component stays pinned at
chart `0.12.0`; this PR deliberately does not upgrade it.

Kustomize gets the chart from `https://grafana.github.io/helm-charts` during
the render. The repository ignore rules exclude the local Helm chart cache.

## Overlay

The management overlay is `overlays/management/`. It deploys into the existing
`alloy` namespace (owned by the `alloy` component; this component does not
create the Namespace). One Deployment replica, single instance; downtime and
telemetry loss during failures are accepted for this homelab design.

Routing: traces → Tempo OTLP/gRPC `tempo.tempo.svc:4317`; logs → Loki native
OTLP/HTTP `http://loki.loki.svc.cluster.local:3100/otlp/v1/logs`; metrics →
Prometheus native OTLP/HTTP
`http://kube-prometheus-stack-prometheus.prom.svc:9090/api/v1/otlp/v1/metrics`.

## Durability and loss

All exporter queues are bounded in memory (256 batches, finite retry ≤ 20 m).
A process restart, queue overflow, or retry expiry **loses telemetry**. No
persistent OTLP queue is promised and no preview/experimental persistence
component is enabled. Scrape-owning roles keep their separate native
remote-write WAL (VFO-70). Loss and error signals are listed in
TELEMETRY_CONTRACT.md section 6.

## Secrets

This role needs no credentials: backends are in-cluster and unauthenticated
at the network layer (private reach only). Remote-source credentials live in
the observability-ingress write proxy (PR39) via a namespace-local
ExternalSecret. No literal credentials and no ESO objects belong here.

## Activation (staged — nothing in this component is live)

1. Accept the dependency gates: PR39 proxy, PR43 stage-c Prometheus OTLP
   receiver, PR47 Loki Garage overlay, PR45 Tempo.
2. Review and apply `staged/networkpolicies/` after live namespace/selector
   verification.
3. Add `k8s/apps/platform/alloy-otlp-gateway/overlays/management` to the
   `apps-control-plane` ApplicationSet (generates `in-cluster-alloy-otlp-gateway`).
   This registration is intentionally **not** part of this PR.

## Render

Operate this command from the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/alloy-otlp-gateway/overlays/management
```

## Validation

`tests/verify.sh` renders the pinned chart, validates the embedded Alloy
configuration with the pinned Alloy v1.22.0 executable (including negative
malformed/unsupported-component checks), and — when the pinned Tempo 2.9.0,
Loki 3.6.7 and Prometheus 3.1.0 binaries are supplied — runs a disposable
loopback fixture proving: all three routing paths with matching identity,
authoritative identity stamping over spoofed client values, credential and
LLM-body redaction with opaque `llm.payload.ref`/`status` preserved,
cumulative counter/histogram/exemplar semantics, backend outage with
nonblocking intake and visible queue/error metrics, recovery after restart,
finite retry expiry, observable queue overflow, and clean gateway restart.
It does not prove live cluster wiring, proxy Basic-auth denial (PR39's own
fixtures), real Garage-backed backends, or the production timings.
