# Promtail (retired)

Promtail formerly collected Kubernetes logs from each management-cluster node
and sent them to Loki. It is retired by the VFO-69 staged plan; see
[`../alloy/MIGRATION.md`](../alloy/MIGRATION.md).

## Current state after the staged retirement

- **Stage C**: `overlays/management/` renders only the existing shared
  `promtail` Namespace (checkpoint retained for rollback). The tracked
  legacy resources — DaemonSet, ConfigMap, RBAC (including the cluster-wide
  read permissions), Service — were pruned by Argo after an exact
  live-inventory preview. Node hostpaths, including `/var/lib/promtail`
  positions where they exist, were untouched.
- **Stage D**: the explicit `k8s/apps/platform/promtail/overlays/management`
  directory entry was removed from the management ApplicationSet. With
  `applicationsSync: create-update` the generated Application remains.
  The parked overlay applies restricted Pod Security to the empty Namespace.
  After verifying all three live PSA labels, the generator, Namespace-only inventory, and absence
  of finalizers, delete the named Application with orphan propagation.
  Confirm the Namespace retains its UID.

The container-log owner is the Alloy node collector
(`../alloy-node-logs/`, promoted `alloy-logs-canary`; see
`../alloy/MIGRATION.md` for the ownership matrix and gates).

## Render

Operate this command from the repository root:

```sh
kustomize build k8s/apps/platform/promtail/overlays/management
```

It renders exactly one resource: the `promtail` Namespace with its
restricted Pod Security labels. The legacy base retains its rollout labels for rollback.

## Migration constraint (historical)

The `in-cluster-promtail` Application name and the DaemonSet/pod UIDs were
preserved through the earlier source-path migration. Stage D intentionally
ends the Application's lifecycle; the Namespace is the only retained
checkpoint.
