# Hermes Agent VM (retired)

The management cluster no longer runs the Hermes VM. Its Argo CD Application,
LoadBalancer Service, DNS records and SSH public-key Secret were removed.

The standalone DataVolume and bound PVC named `kubevirt/hermes-agent-rootdisk`
remain on `nfs-client` for recovery. The DataVolume has no VM owner and retains
its `Prune=false,Delete=false` annotation. Deleting it can delete the PVC.
The [Hindsight database](../hindsight/README.md) remains independently managed.

The [canary collector](canary-collection/README.md) is historical test tooling.
It has no cluster deployment.
