# Loki

Loki stores logs from the management cluster. Alloy and other log clients send data to this service.

This component is a platform observability component.

## Source

The management overlay uses the Grafana Loki Helm chart at version `6.55.0`.

Kustomize gets the chart from `https://grafana.github.io/helm-charts` during the render.

## Overlay

The management overlay is `overlays/management/`.

The overlay creates resources in the `loki` namespace. It uses a single-binary StatefulSet.

## Dependencies

The discovered management overlay currently consumes the MinIO credential
item. The staged Garage design is in `overlays/management-garage/`; it has a
namespace-local ExternalSecret and is intentionally not registered in Argo.
The migration/recovery plan and live activation gates are in `migration/README.md`.

## Persistent resources

The PersistentVolumeClaim is `storage-loki-0` in the `loki` namespace.

Preserve the StatefulSet, pod, PV, and PVC identities during a source-path migration.

## Render

Operate this command from the repository root:

```sh
kustomize build --enable-helm k8s/apps/platform/loki/overlays/management
```

## Migration constraint

Preserve the `in-cluster-loki` Application, StatefulSet, service, and
`storage-loki-0` PVC identities. Do not register the staged Garage overlay or
change the active endpoint until the inventory, historical-access, capacity,
credential, rollback, and runtime validation gates in the migration plan pass.
