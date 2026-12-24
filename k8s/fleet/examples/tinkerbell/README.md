# Tinkerbell examples

Argo CD excludes this directory. The [provisioning Application](../../inventory/tinkerbell-provisioning/)
uses the `tinkerbell-provisioning` namespace on the management cluster.

## Staging a kube-lab machine

Copy only [kube-lab-hardware.yaml](kube-lab-hardware.yaml). It uses the
`v1alpha2` API, documentation addresses and a locally administered MAC.
Replace the name, hostname, both MACs and IPAM fields with the verified
UniFi fixed lease and network settings. Leave netboot and workflows disabled.
The `approved` label is informational. The two `disabled` fields control
boot and Workflow execution. The `tinkerbell.org/disabled` annotation excludes
the machine from new CAPT claims. Keep credentials and user data out of Git.

Check a prepared copy with `kubectl apply --dry-run=server -f <file>`.
A dry run does not enroll the machine. Follow the deployment guide before
allowing a boot.

## Historical Ubuntu example

The numbered files use the legacy API, the old namespace and another subnet.
`01-hardware.yaml` enables PXE, `02-template-ubuntu.yaml` defines a disk writer
and `03-workflow.yaml` requests its execution. **The workflow overwrites a disk.**
Keep these as reference only. Never apply this directory as a bundle or point
the legacy workflow at a kube-lab machine.
