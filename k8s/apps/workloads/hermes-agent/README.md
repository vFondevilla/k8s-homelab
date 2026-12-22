# Hermes Agent VM (retired)

The management cluster no longer runs the Hermes VM. Its Argo CD Application,
LoadBalancer Service, DNS records and SSH public-key Secret were removed.

The `kubevirt/hermes-agent-rootdisk` DataVolume, PVC and backing PV were
deleted. The disk image that `nfs-client` archived on deletion was also removed.
The [Hindsight database](../hindsight/README.md) remains independently managed.

The [canary collector](canary-collection/README.md) is historical test tooling.
It has no cluster deployment.
