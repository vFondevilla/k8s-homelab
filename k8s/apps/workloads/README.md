# Workload components

User services belong under this directory.

Each component uses one `base/`. A deployment selects a role overlay.

The standard roles are `management` and `tenant`.

Argo CD `Application` wrappers remain under `k8s/argocd/`.
