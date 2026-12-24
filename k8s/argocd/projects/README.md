# Argo CD projects

This directory owns Argo CD `AppProject` resources only.

The active root includes [tinkerbell-provisioning.yaml](tinkerbell-provisioning.yaml)
directly. It permits only Hardware and Task resources in the management
cluster's `tinkerbell-provisioning` namespace.

The directory Kustomization stages the `tenant` project separately. Activate
it with the protected tenant ApplicationSets when tenant rollout is ready.

Component manifests and tenant claims belong elsewhere in `k8s/`.
