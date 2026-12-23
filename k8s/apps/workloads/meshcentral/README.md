# MeshCentral

MeshCentral is a user service on the management cluster. It provides remote device management.

This component is a workload component.

## Overlay

The management overlay is `overlays/management/`.

The overlay creates resources in the `meshcentral` namespace.

## Server-side Intel AMT disk redirection (SIDER)

The management overlay pins MeshCentral 1.1.53 by digest. The `prepare-sider`
init container checks the original module checksum, enables five-second pings
and fixes ISO size and offset calculations at 2 GiB and above. It writes one
module to an ephemeral volume. The server mounts that file read-only.
Browser-side IDER is unchanged.

Before upgrading the image, check whether upstream still needs both fixes.
Review the module before updating the checksum in `overlays/management/sider.yaml`.
A checksum mismatch stops startup. Run the offline regression test from the
repository root with Docker, Kustomize and yq v4. It uses the linux/amd64 image.

```sh
k8s/apps/workloads/meshcentral/tests/sider.sh
```

Rollouts interrupt active sessions. The single pod has to release host port
443 on worker01 before its replacement starts. To restore the stock module,
remove the `sider.yaml` patch entry from the management overlay and sync.
Keep the image pin and `Recreate` strategy during rollback.

## Dependencies

The service uses two static NFS volumes. The NFS server is `10.254.0.3`.

These server directories must exist:

- `/mnt/flash/k8s_static_pv/meshcentral/data`
- `/mnt/flash/k8s_static_pv/meshcentral/files`

## Persistent resources

The PVs and PVCs are named `meshcentral-data` and `meshcentral-files`. Both PV reclaim policies are `Retain`.

The PVCs set `volumeName` explicitly. This value prevents a change to an immutable field after binding.

Preserve the PV, PVC, Deployment, and Application UIDs during a source-path migration.

## Render

Operate this command from the repository root:

```sh
kustomize build k8s/apps/workloads/meshcentral/overlays/management
```

## Migration constraint

Preserve the `in-cluster-meshcentral` Application name.

Synchronize this component without pruning. Then make sure that both PVs and PVCs remain Bound.
