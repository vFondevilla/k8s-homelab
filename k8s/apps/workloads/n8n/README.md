# n8n

n8n provides workflow automation. The Kubernetes base is available for manual use.

## Structure

The `base/` directory contains the namespace, workloads, services, storage, IngressRoute, and ExternalSecret.

## Storage

The PersistentVolume uses `/opt/k8s-data/n8n` on the Kubernetes node. Its reclaim policy is `Retain`.

The workload also mounts `/opt/k8s-data/n8n-files` from the Kubernetes node.

## Render

Operate this command from the repository root:

```sh
kustomize build k8s/apps/workloads/n8n/base
```
