# Tinkerbell provisioning

The [standalone Application](../../../argocd/applications/fleet/tinkerbell-provisioning.yaml)
tracks this directory on `main`. Its [AppProject](../../../argocd/projects/tinkerbell-provisioning.yaml)
allows only `tinkerbell.org` Hardware and Task objects in
`tinkerbell-provisioning` on the management cluster. The [platform](../../../apps/platform/tinkerbell/README.md)
owns the namespace, RBAC and controllers. Follow its cutover instructions
before the first sync.

## What goes where

| Resource | Owner and location |
| --- | --- |
| Hardware | Add `hardware/<hostname>.yaml` here and list it in [hardware/kustomization.yaml](hardware/kustomization.yaml). |
| Reusable Task | Add a versioned definition to [the Task catalog](../../classes/talos-tinkerbell/tasks/kustomization.yaml). Use a new name when changing behavior. |
| BMC credentials | Supply a same-namespace Secret outside this Application. Store only its name in `spec.bmc.credentialsSecretRef`. |
| Workflow or BMC Job | An approved operator or controller creates each run directly in `tinkerbell-provisioning`. Keep sample requests under [examples](../../examples/tinkerbell/), outside the inventory. |

Render from the repository root with `kubectl kustomize k8s/fleet/inventory/tinkerbell-provisioning`.
The initial inventory contains only [inspect-v1](../../classes/talos-tinkerbell/tasks/inspect-v1.yaml).
It runs only when a Workflow requests it. It reports architecture, memory and
partition sizes using a pinned BusyBox image from Docker Hub. Verify disk
identity separately by serial or WWID.

## Stage a machine

1. Copy the [disabled example](../../examples/tinkerbell/kube-lab-hardware.yaml)
   into `hardware/`. Replace the name, hostname, both MACs and IPAM values.
   Reserve the PXE address in UniFi. Keep netboot, Workflows and any BMC Jobs
   disabled. Keep the CAPT maintenance annotation in place. Add the file
   name to the hardware Kustomization's `resources` list.
2. Run `python3 -B k8s/apps/platform/tinkerbell/tests/test_manifests.py`.
   Review the rendered diff and manually sync the provisioning Application
   without pruning. Leave auto-sync off. Do not sync over an active operation
   or take ownership of controller-generated fields, including user data.
3. Follow the [boot-only checks](../../../apps/platform/tinkerbell/README.md#commissioning-and-verification)
   on a diskless client. Confirm firmware and CaptainOS use the reserved
   address before exposing metadata. Close PXE after the check.
4. **Stop for approval before any power action or disk write.** Confirm the
   chassis, MAC, IP, target disk, image digest and intended action. Check for
   existing claims and queued requests before opening any gate. Releasing
   a Workflow hold can start pending work.

For future Talos clusters, keep the CAPI machine and its TalosConfig in
`tinkerbell-provisioning` when using Workflow references. CAPT should claim
the Hardware and create the per-machine Workflow. Tinkerbell handles boot
Jobs. Keep generated objects out of Git and review retries before enabling
an installer. Recreating a failed Workflow can repeat a disk write.
