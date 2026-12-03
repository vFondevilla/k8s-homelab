# Prometheus

Prometheus and Grafana provide monitoring for the management cluster.

This component is a platform observability component.

## Overlay

The management overlay is `overlays/management/`.

The overlay installs the kube-prometheus-stack chart in the `prom` namespace
(the actual namespace; older notes referencing `prometheus` are stale).

## Dependencies

The chart needs the Prometheus Operator CRDs. The separate Prometheus CRD
component manages those CRDs.

The ingress uses the Cilium ingress class and the `letsencrypt-prod`
ClusterIssuer.

## Ingestion contract (VFO-65)

- Retention target: 30 days, time-based only. Size protection is alerting,
  never silent deletion (`prometheusrule-storage.yaml`).
- OTLP and remote-write receivers are **not active**. They are activated
  deliberately via `migration/stage-c-receiver-activation.yaml` only after
  the VFO-63 private access layer is verified (PR39 coordination: gateway
  `alloy-otlp-gateway.alloy.svc:4317/4318`, selector
  `app.kubernetes.io/name=alloy`, `instance=alloy-otlp-gateway`). Senders
  target the gateway, never Prometheus directly. No public telemetry
  endpoints.
- One owner per source: management-cluster metrics stay on ServiceMonitors/
  ScrapeConfigs; a source must never arrive via both scrape and OTLP or
  remote-write.
- OTLP requires cumulative temporality and promotes only the approved
  low-cardinality resource attributes listed in the staged fragment.

## Persistent resources

Grafana uses the static `grafana-pv` volume. Prometheus uses the static
`prometheus-pv` volume (NFS). Both PV reclaim policies are `Retain`.
Preserve all PV and PVC identities during a source-path migration.

The NFS-to-iSCSI TSDB migration is staged but **not active**: see
`migration/` for the runbook, staged manifests and preflight measurements.
Nothing under `migration/` is discovered by Argo; cutover is a deliberate,
gated operation.

## Render

Operate this command from the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/prometheus/overlays/management
```

## Verify

Operate this command from the repository root (renders the pinned chart and
validates the rendered CR against the pinned CRD and promtool 3.1.0):

```sh
KUSTOMIZE=/path/to/kustomize HELM=/path/to/helm \
  ./k8s/apps/platform/prometheus/tests/verify.sh
```

## Migration constraint

Preserve the `in-cluster-prometheus` Application name.

Do not switch the source while an old sync operation is active. Synchronize
the component without pruning after the operation ends.
