# Argo CD bootstrap

This directory contains only the manually applied resources that establish
Argo CD GitOps management for the management cluster.

The bootstrap root points at `k8s/argocd/` after the orchestration tree has been
rendered and compared with the live Argo inventory. Normal component manifests
do not belong here.

The root sync is manual and non-pruning. It manages the protected
`apps-control-plane` ApplicationSet. Review live diffs before adding
management or tenant orchestration or removing resources from the cluster.
