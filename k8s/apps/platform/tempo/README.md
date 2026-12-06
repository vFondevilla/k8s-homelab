# Tempo trace backend

The management cluster runs a single Tempo 2.9.0 process with Grafana chart
1.24.4 and Garage S3 blocks. Chart 1.24.4 is marked deprecated upstream; it
was selected because its pinned package renders the required single-binary
mode. Re-evaluate the chart in a separate compatibility change before changing
the pin. There is no Kafka, distributed topology, metrics generator, or
sampling override: initial trace capture remains 100%.

[Management acceptance record](../observability-preflight/README.md)

## Contracts

- Kustomize path: `overlays/management`. Argo registration is intentionally
  absent; `registration/applicationset-tempo.patch.json` is a review artifact
  only. Do not apply it until the live gates below pass. The management
  ApplicationSet uses create/update with `preserveResourcesOnDeletion`, so
  removing an already registered path would not remove a deployed workload.
- Namespace and workload: `tempo`; one StatefulSet and one ClusterIP Service
  named `tempo`. Service selectors are
  `app.kubernetes.io/name=tempo,app.kubernetes.io/instance=tempo`. The Service
  exposes exactly `tempo-prom-metrics:3200`, `grpc-tempo-otlp:4317`, and
  `tempo-otlp-http:4318`. OTLP receivers bind the pod interfaces for cluster
  traffic; there is no public receiver or ingress. Query/admin HTTP 3200 and
  internal gRPC 9095 are not routed through an ingress. NetworkPolicy remains
  disabled pending live pod/service identity verification.
- Future Alloy gateway source selector: `app.kubernetes.io/name=alloy` and
  `app.kubernetes.io/instance=alloy-otlp-gateway`, connecting to
  `tempo.tempo.svc:4317` or `tempo.tempo.svc:4318`. VFO-68/VFO-75 must verify
  actual labels and install narrowly scoped ingress policy before activation.
  Grafana keeps authenticated HTTPS on both trusted LAN and Tailscale paths;
  this backend adds neither route.
- Object storage: Garage `garage.garage.svc:3900`, HTTP, `us-east-1`,
  path-style bucket `tempo-blocks`. Tempo owns seven-day block retention and
  deletion; Garage bucket lifecycle TTL is intentionally absent. The native
  Garage key stored in 1Password as `garage-key-tempo` maps username/password
  to a namespace-local ExternalSecret `garage-key-tempo` with
  `accessKeyId`/`secretAccessKey`. No literal credential is committed and
  Garage namespace secrets are not cross-mounted.
- The persistent WAL is `/var/tempo/wal` on one `truenas-iscsi` ext4 RWO
  volume with Retain reclaim semantics; the 20Gi request and 500m/1Gi request,
  2 CPU/3Gi limit are provisional pending VFO-62 measurements. This is a
  single-instance design with the shared TrueNAS failure domain. No HA or
  guaranteed zero-loss behavior is claimed.
- Initial collection retains all traces. The explicit config sets 5 MiB max
  trace size, 2048-byte max attribute value, 15 MB/s ingestion rate and 20 MB
  burst. Rejections are surfaced by Tempo's emitted discard metrics (the
  local 2.9.0 fixture observed an exact increase in `tempo_discarded_spans_total` with reason
  `trace_too_large`, even when the OTLP response was HTTP 200). Previously accepted
  spans may leave a partial trace; successful export alone does not establish complete capture. LLM prompt/response/tool bodies are not span attributes;
  they belong in separately redacted, seven-day payload objects (VFO-73).
  Spans carry opaque references and status only. Plaintext at rest is accepted
  by the architecture; private access and redaction are required.
- New Garage metadata/data volumes may contain LLM payload bytes. Exclude both
  from automatic snapshots/backups in this initial disposable design. Preserve
  old unrelated data, snapshots, and MinIO data. Tempo's S3 key is a runtime
  key, not lifecycle owner. No current source change alters Garage.

## Source validation

From repository root, render and validate the actual chart output. Kustomize
will materialize the pinned chart under the overlay's generated `charts/`
cache; remove that cache after validation so it is not committed:

```sh
PATH=/tmp/linux-amd64:$PATH /tmp/kustomize build k8s/apps/platform/tempo/overlays/management --enable-helm > /tmp/tempo-render.yaml
RENDERED_MANIFEST=/tmp/tempo-render.yaml python3 k8s/apps/platform/tempo/tests/check-tempo.py
/tmp/kubeconform -strict -ignore-missing-schemas -summary /tmp/tempo-render.yaml
```

The local kubeconform bundle validates the five built-in resource schemas; its default bundle
skips ExternalSecret and ServiceMonitor. Parent review additionally validated
both rendered CRs using the available ExternalSecret v1 schema and pinned
Prometheus Operator ServiceMonitor CRD schema. The local integration harness
consumes the rendered `tempo` ConfigMap and exact Service identity, then
uses temporary loopback ports/directories and fixture-only Garage credentials.
Its permitted adaptations are local listener addresses/ports, a temporary
WAL and override file, Garage endpoint/bucket, and shorter block/retention
intervals. It checks multi-service trace-by-ID and TraceQL lookup, actual S3
block objects and a query through a separate empty-WAL reader, restart queries,
SIGKILL recovery in an isolated bucket with observed WAL growth and no prior S3
objects, asserted recovery of historical and outage-window traces,
specific oversized-trace discard counters, and compactor deletion using a shortened
one-minute window. It does not prove seven-day elapsed retention, production
rates, CSI fsync/fencing, Kubernetes policy enforcement, or live cluster
reachability. Run it with pinned local binaries and the same rendered file:

```sh
GARAGE_BINARY=/path/to/garage-v2.6.0 \
TEMPO_BINARY=/path/to/tempo-2.9.0 \
RENDERED_MANIFEST=/tmp/tempo-render.yaml \
python3 k8s/apps/platform/tempo/tests/integration-tempo.py
```

The fixture's metrics report includes observed ingestion discard, ingester
flush/WAL, query frontend, and block builder families. Alert/dashboard work
should use those exact observed names and labels, then recheck them against the
running pinned deployment before shipping rules.

## Open live gates and rollback

VFO-62's baseline cannot confirm the Kubernetes API (unreachable), Argo API
(token rejected), management CPU/memory, real trace rates, or TrueNAS
fsync/latency/fencing. The PVC size and resource envelope remain unaccepted.
Do not register or deploy this overlay until those measurements and the
Garage VFO-64 contract are accepted; then validate actual pod labels and
NetworkPolicy rules with VFO-68 before routing Alloy traffic. Production
acceptance also requires Grafana-to-Tempo auth/routing checks on LAN and
Tailscale, measured 100% capture load, and a real seven-day retention/deletion
observation. Source tests are not production acceptance.

For source-only rollback before registration, leave the ApplicationSet
untouched. If later activated, gate/disable the source and preserve the PVC
and retained PV for review; do not remove storage or delete old backend data
as part of a Tempo rollback. Since ApplicationSet resources are preserved on
path removal, explicitly inspect and handle any already-created Argo
Application/workload during a separately authorized rollback.
