# Management pod-log canary

The `alloy-logs-canary` DaemonSet tails the `observability-canary` namespace on
`worker01` and `node09`. Its source configuration comes from the staged node
collector. Loki records `collector="alloy-logs-canary"`. Compare the numbered
source logs and their CRI timestamps with the canary stream, including after a
collector restart. Positions stay in the release-specific directory on each
node.

On 2026-12-08, `worker01` rebooted during a numbered log test. Garage
reattached its iSCSI volumes on `node09`. The replacement file collector
delivered all eight pre-reboot lines, including four still outstanding at
shutdown. Across the rebooting source and a fresh pod, 57 of 57 lines older
than the 60-second batching allowance matched their kubelet timestamps. The
canary was Ready on both nodes after recovery.

Before retiring the legacy collectors, query a fresh canary line using
`{collector="alloy-logs-canary",job="loki.source.kubernetes.pods",instance="<namespace>/<pod>:<container>"}`.
The reboot test found that the old API collector supplied these labels for
pods without a release label. For a release-labelled pod, use the release
name as the instance. Check coverage on the reachable management nodes
before pruning. `node08` was unreachable during the reboot test.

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
