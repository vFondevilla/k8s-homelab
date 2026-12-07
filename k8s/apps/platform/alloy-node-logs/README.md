# Management pod-log canary

The `alloy-logs-canary` DaemonSet tails the `observability-canary` namespace on
`worker01` and `node09`. Its source configuration comes from the staged node
collector. Loki records `collector="alloy-logs-canary"`. Compare the numbered
source logs and their CRI timestamps with the canary stream, including after a
collector restart. Positions stay in the release-specific directory on each
node.

The host log mount requires an exception to the management cluster's baseline
Pod Security policy. Argo installs and binds the two validating admission
policies before enabling that exception in `alloy-node-logs`. The pod policy
fails closed if the named DaemonSet is missing. A pod create has no
`request.subResource` field, so the policy treats a missing subresource as the
pod itself and still rejects ephemeral-container updates. It checks the owning
UID, the controller creating each pod, images, command lines, security contexts
and mounts. Only the Alloy process reads `/var/log/pods`, mounted read-only. Kubelet
creates those files as root:root mode 0640, so the pod adds supplemental
group 0. The process still runs as UID 65534. The
init container prepares only the collector's positions directory. The workload
policy reserves the DaemonSet and its configuration for Argo. The namespace
has default-deny networking with explicit API, DNS, Loki and Prometheus flows.

At retirement, stop the DaemonSet, remove the namespace's Pod Security
exception and then remove its bindings and policies. Record parity evidence
and preserve the node-local positions for rollback. See the [migration
runbook](../alloy/MIGRATION.md).
