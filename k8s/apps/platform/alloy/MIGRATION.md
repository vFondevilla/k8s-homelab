# Migration, canary, cutover, rollback

The management ApplicationSet selects the Phase 1 Events collector. Follow the
live checks below before advancing the pod-log canary and cutover.

## Ownership matrix after cutover

| Source | Owner | Mechanism |
|---|---|---|
| Container stdout/stderr (all namespaces, all nodes incl. control plane) | `alloy` DaemonSet (node-collector config) | own-node CRI tailing |
| Kubernetes events | `alloy-events` Deployment | single cluster watcher |
| Talos node service/kernel logs | gated (`talos-syslog/`) or formally deferred | separate tailer, not pod logs |
| Application SDK/OTLP logs | `alloy-otlp-gateway` (VFO-68) | OTLP intake, never files |
| Promtail | none — removed at cutover | `cutover/applicationset-remove-promtail.patch` |

Duplicate-ownership rule: a stream has exactly one owner. The only sanctioned
exception is the time-boxed pod-log canary below.

## Phase 0 — live baseline (read-only)

Record, without changing anything:

- which collectors actually run and their pod sets:
  `kubectl -n promtail get ds,pods -o wide`, `kubectl -n alloy get ds,pods -o wide`;
- the Argo Applications generated from the management ApplicationSet for
  `promtail` and `alloy`, their sync health, and whether pruning is enabled;
- a Grafana screenshot/export of the log dashboards and saved queries that
  will be used as the compatibility checklist;
- current Loki label values for `node` and `cluster` so the new
  `cluster="management"` label can be reconciled with existing queries.

If the observed set differs from the configured set in Git, resolve that
first: the cutover assumes Promtail and the old Alloy are the things being
retired.

## Phase 1 — disjoint-source canary (no pod-log duplication)

Enable only sources Promtail does not collect:

1. `cluster-collector/` (events) — new source, zero overlap.
2. `talos-syslog/` if its gates pass — new source, zero overlap.

Acceptance: prove a single watcher through live Deployment/pod ownership;
Event updates legitimately produce multiple records and Loki deduplication
cannot establish watcher count. `alloy-events` stays 1/1 through a rollout, and
`loki_write_dropped_entries_total` stays 0 in steady state.

## Phase 2 — pod-log parity canary (deliberate, bounded duplication)

`canary/podlog-parity/compose.py` generates an `alloy-logs-canary` release
whose Alloy config is byte-identical to the node collector (enforced by
`tests/check-render.py`) and which differs only in the namespace allowlist
and identifying labels.

```sh
python3 canary/podlog-parity/compose.py /tmp/canary '^(observability-canary)$'
kustomize build --enable-helm /tmp/canary | kubectl apply -f -
```

Choose one or two low-volume namespaces. During this window those namespaces may be collected by active Promtail, active Alloy, and the canary. Loki deduplication and equal timestamps cannot establish independent parity.

New Alloy writes carry the external `collector` label (`alloy-logs-canary`, `alloy-logs`, or `alloy` after cutover), allowing canary queries to isolate candidate writes. The existing Promtail and active Alloy provenance must be independently established from their actual configured labels/counters before parity; Loki stream/timestamp pairs may be deduplicated and are not independent evidence. No source-only filter proves live single-writer ownership. Measure for at least one hour including a node restart:

- per-stream line counts match within the documented loss budget (rotation
  and restart gaps only);
- label sets equal except the added `cluster` and `collector` labels;
- entry timestamps equal (both use CRI source timestamps);
- no CRI partial-line corruption and no duplicated stack-trace entries;
- canary `loki_write_dropped_entries_total` is 0 in steady state and rises
  only during an injected Loki outage, with recovery afterwards.

Canary state is isolated at `/var/lib/alloy/data/alloy-logs-canary`; production state uses `/var/lib/alloy/data/alloy-logs` and cutover state uses `/var/lib/alloy/data/alloy`. Never delete a state directory as part of rollback or cleanup. Preserve each directory as a rollback checkpoint; any later garbage collection requires a separate reviewed retention decision after no release references it.

## Phase 3 — cutover (one change window)

1. Checkpoint: record the exact Git SHA being deployed from, the live
   `alloy` and `promtail` Argo Application manifests, and the rendered
   pre-cutover output. This is the rollback point.
2. Apply `cutover/applicationset-remove-promtail.patch` and the
   `cutover/alloy-release-swap` overlay content to the `alloy` Application
   source path (chart `1.16.0`, node-collector values). The Application name
   and namespace stay `alloy`, satisfying the component migration
   constraint.
3. Sync `alloy` first, confirm every node has a ready `alloy` pod and that
   streams continue, then sync the ApplicationSet so Promtail is pruned.
4. Pruning review before deleting Promtail resources: confirm the Promtail
   Argo Application has pruning enabled or delete its resources explicitly;
   remove the retired Promtail namespace and RBAC only after ownership is
   confirmed. Preserve `/var/lib/promtail` positions on each node as a
   rollback checkpoint; removal is a separate later retention decision. Confirm
   no other consumer used the Promtail metrics endpoint.
5. Retire the Phase 2 canary workload; preserve its isolated state directory as a rollback checkpoint.
6. Confirm in Grafana that every Phase 0 query still returns data and that
   only the intended writer remains: inspect live DaemonSets/pods, their
   target sets and per-writer counters/provenance. Loki line counts alone
   cannot prove this because identical writes can be deduplicated.

Mutually exclusive ownership is restored at step 3/4: Promtail stops and the
DaemonSet is the only pod-log owner.

## Rollback

Any step failing acceptance:

1. Revert the Git change (restore the Promtail ApplicationSet path and the
   previous `alloy` source path) and sync both Applications from the
   checkpoint SHA.
2. Re-create the Promtail Application if it was pruned; reuse its preserved positions
   directory. Files rotated away during the change can still produce gaps;
   a positions checkpoint is not a delivery WAL.
3. Delete `alloy-logs`/`alloy-events` releases if they were introduced
   separately, while retaining their isolated state directories as rollback checkpoints.
4. Re-run the Phase 0 checks. Loki data written by the new collectors during
   the failed attempt is retained (14-day retention) and is additive; it does
   not need deletion, but note the `cluster` label now appears in some
   historical streams.

## Pruning review checklist

- Promtail: retire Argo Application, namespace, RBAC and DaemonSet after
  ownership checks; preserve `/var/lib/promtail` positions for rollback.
- Old Alloy release resources that the chart swap removes (for example the
  0.12.0 ConfigMap shape) — verify nothing else referenced them.
- Canary releases and their isolated positions paths; retain state as a checkpoint and do not delete as cleanup.
- Stale Loki streams from retired pods: left to expire naturally under the
  14-day retention policy rather than hand-deleted.
