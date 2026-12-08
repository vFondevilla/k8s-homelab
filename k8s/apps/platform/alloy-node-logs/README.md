# Management pod-log collector (guarded canary, promotion stage)

The `alloy-logs-canary` DaemonSet tails container logs on an explicit
hostname allowlist — `worker01`, `node09`, `node07`, `cp2` — and, at the
promotion stage, **all namespaces** (`ALLOY_LOGS_NAMESPACE_KEEP=".*"`). Its
source configuration comes from the staged node collector and is byte-identical
to it. Loki records `collector="alloy-logs-canary"`. Compare the numbered
source logs and their CRI timestamps with the canary stream, including after a
collector restart. Positions stay in the release-specific directory on each
node. `node08` is unreachable and deliberately not allowlisted; adding it
requires its own recovery gate and per-node evidence (see the [migration
runbook](../alloy/MIGRATION.md)).

The rollout is `maxSurge: 0` / `maxUnavailable: 1`: one node at a time, never
a second collector on a node whose previous pod still holds the positions
directory. The chart's tolerate-everything tolerations are preserved, so
cordoned nodes and control-plane taints (cp2) do not exclude a node. Control-
plane static pods resolve their CRI directory through the kubelet-published
`kubernetes.io/config.hash`/`config.mirror` annotations (hex only) with the
normal API UID as fallback; cp2 runs three mirror pods.

During the promotion window the legacy Promtail DaemonSet and the legacy
API-based Alloy stay active: the canary is a bounded, measured dual-write on
the four allowlisted nodes, not a second ownership claim. Quantitative
rollback thresholds (restarts, drops, Loki 429/5xx, resource pressure) and
the per-node gates are in the migration runbook. The promotion window
excludes node reboots.

## Recorded evidence (stage A, 2026-12-08)

On 2026-12-08, `worker01` rebooted during a numbered log test. Garage
reattached its iSCSI volumes on `node09`. The replacement file collector
delivered all eight pre-reboot lines, including four still outstanding at
shutdown. Across the rebooting source and a fresh pod, 57 of 57 lines older
than the 60-second batching allowance matched their kubelet timestamps. The
canary was Ready on both nodes after recovery. The node09 fixture matched
402/402 fresh timestamp+body pairs in the new label set; a further 402
historical copies under the earlier label set are reported separately as the
expected retained-file backfill, not as fresh parity.

Before retiring the legacy collectors, query a fresh canary line using
`{collector="alloy-logs-canary",job="loki.source.kubernetes.pods",instance="<namespace>/<pod>:<container>"}`.
The reboot test found that the old API collector supplied these labels for
pods without a release label. For a release-labelled pod, use the release
name as the instance. Check coverage on the reachable management nodes
before pruning.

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

At retirement (stages C/D, separate PRs), narrow the legacy overlays to their
Namespaces, then remove the Promtail ApplicationSet directory entry only
after the application is verified empty/parked. Stop the DaemonSet last,
remove the namespace's Pod Security exception and then remove its bindings and
policies. Record parity evidence and preserve the node-local positions for
rollback. See the [migration runbook](../alloy/MIGRATION.md).