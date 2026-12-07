# Platform components

Reusable controllers and cluster capabilities belong under this directory.
Each component should expose a singular `base/` and role-oriented overlays,
such as `overlays/management/` and `overlays/tenant/`.

Argo CD `Application` wrappers do not belong in component directories; they
belong under `k8s/argocd/`.

## Observability

The [OpenTelemetry architecture diagram](observability-architecture.html)
shows the management cluster's telemetry routes, collectors, storage, and
Grafana queries. Its **Evidence** view records the live inventory date and Git
revision, and its **Rollout** view tracks canary and staged paths.
