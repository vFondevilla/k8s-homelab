# Migration, promotion, retirement, rollback

The management ApplicationSet selects the Events collector and the guarded
pod-log canary (`alloy-node-logs`, release `alloy-logs-canary`). This document
is the current staged plan. Each stage is a separately reviewed change and is
never combined with another stage in one merge. Live gates belong to the
operator; this repository only stages the Git side.

| Stage | Change | Entry gate |
|---|---|---|
| A (done, 2026-12-08) | Guarded canary tails `observability-canary` on worker01 and node09 | Parity and reboot evidence recorded (see below) |
| B (promotion, this change) | Canary allowlist becomes all namespaces on the explicit hostnames worker01, node09, node07, cp2; rollout `maxSurge: 0`, `maxUnavailable: 1` | Preconditions and gates below; legacy writers stay active |
| C (retirement) | Legacy `alloy` and `promtail` management overlays narrowed to their existing shared Namespace only; tracked legacy chart resources pruned after an exact live-inventory preview | Independent evidence on ALL reachable nodes first |
| D (cleanup) | Remove the explicit Promtail ApplicationSet directory entry | Promtail app verified empty/parked; non-cascading delete verified |

## Ownership matrix

| Source | Owner during promotion (stage B) | Owner after retirement (stages C/D) | Mechanism |
|---|---|---|---|
| Container stdout/stderr (all namespaces) | Legacy Promtail DaemonSet and legacy API-based Alloy remain the active writers; `alloy-logs-canary` dual-writes the same streams on the four allowlisted nodes with `collector="alloy-logs-canary"` | `alloy-logs-canary`, one pod per covered node | own-node CRI tailing |
| Kubernetes events | `alloy-events` Deployment, single cluster watcher (unchanged) | same | single watcher |
| Talos node service/kernel logs | gated (`talos-syslog/`) or formally deferred | same | separate tailer, not pod logs |
| Application SDK/OTLP logs and traces/spans | `alloy-otlp-gateway` (VFO-68), OTLP intake only, never files (unchanged) | same | OTLP path |

Duplicate-ownership rule: a stream has exactly one *authoritative* owner. The
sanctioned exception is the stage-B promotion window below, which is a
bounded, measured dual-write, not a second ownership claim.

Trace/span treatment, precisely: OTLP traces and spans belong to the gateway
path and are not touched here. For stdout JSON log lines that already carry
canonical top-level `trace_id`/`span_id` keys, the node collector copies them
into Loki **structured metadata** (line-filterable, attached per entry). The
original line body is preserved, IDs never become index (stream) labels, and
non-JSON or key-less lines pass through unchanged. Runtime fixtures F10/F11
prove this against the pinned Loki.

## Stage A evidence (recorded, do not redo)

- 2026-12-08 worker01 reboot during a numbered log test: the replacement file
  collector delivered all eight pre-reboot lines, including four still
  outstanding at shutdown; 57 of 57 lines older than the 60-second batching
  allowance matched their kubelet timestamps across the rebooting source and
  a fresh pod. The canary was Ready on both nodes after recovery.
- The retained node09 fixture contained 402 source lines. All 402 matched
  their kubelet timestamps in the legacy-compatible candidate stream. The
  same 402 were also present under the earlier label set. This comparison
  documents historical replay. Stage B requires fresh post-rollout evidence.
- Baseline: the rendered inventory in Git matches the live Argo inventory for
  all five apps (`promtail`, `alloy`, `alloy-events`, `alloy-node-logs`,
  `alloy-otlp-gateway`). Re-verify this immediately before stage B sync.

## Stage B — promotion (bounded dual-write window)

What changes in Git (this PR): the guarded `alloy-logs-canary` DaemonSet moves
from `^observability-canary$` on two nodes to `.*` on
`[worker01, node09, node07, cp2]`, with `updateStrategy.rollingUpdate`
`maxSurge: 0` / `maxUnavailable: 1`. Object names, the `collector` provenance
label, the canary state directory `/var/lib/alloy/data/alloy-logs-canary`,
UID 65534, RBAC, network policies, and the namespace Pod Security exception
are unchanged. The chart's tolerate-everything tolerations are preserved;
cordons do not exclude a node (the DaemonSet controller tolerates the
unschedulable taint). `maxSurge: 0` guarantees no second collector ever starts
on a node whose previous pod still holds the positions directory;
`maxUnavailable: 1` gives each node, including the full node09 replacement, a
clean stop-then-start.

What does **not** change: Promtail and the legacy API-based Alloy stay active
on all nodes. During this window the same stdout streams are written by the
legacy writers and, on the four allowlisted nodes, by the canary. That
duplication is the measurement; it is bounded to four nodes and must end at
stage C. No OTLP/gateway/metrics/Events path is touched.

### node08 gap

node08 is unreachable and deliberately absent from the allowlist. Its absence
is a coverage gap, not a parity failure, and must be reported as such. Adding
node08 requires a separate recovery gate: sustained reachability, kubelet and
CRI health evidence, then its own pre/post snapshots and fresh-line parity
before any allowlist change.

### No reboots

The promotion window excludes node reboots. Reboot resilience was already
demonstrated in stage A (worker01) and must not be re-run as a promotion
gate. A reboot during the window invalidates the window's evidence.

### Preconditions (record per node, before the first sync)

1. Rendered-vs-live inventory still matches Argo for all five apps.
2. Per-node pre-snapshot: `alloy-node-logs` DaemonSet/pod status, legacy
   writer pod status on that node, and the host log/state directories that
   **actually exist** on the node. The legacy API-based Alloy has **no
   persistent position volume**; do not promise or fabricate position
   checkpoints for it. Retire/cleanup steps may only retain hostpaths that
   the pre-snapshot proves exist (for example `/var/lib/promtail` where
   present). Never delete a state directory as part of rollback or cleanup.
3. Old-worktree checkpoint: record the Git SHA and exported live manifests of
   the legacy `alloy` and `promtail` overlays before stage C touches them.
4. Events/gateway single-owner check: `alloy-events` is 1/1 with one watcher
   and the gateway release is untouched; record current counters as the
   baseline for the duration of the window.

### Rollout and per-node gates

Sync `alloy-node-logs` and watch the rollout: one node at a time
(`maxUnavailable: 1`, no surge). For each node, in order:

1. **Readiness and target inventory**: the canary pod is Ready; its
   `loki.source.file` target inventory matches the pods actually scheduled on
   that node (including the control-plane static pods on cp2, whose CRI
   directories resolve through the `kubernetes.io/config.hash`/`config.mirror`
   annotations with API-UID fallback).
2. **Expected historical backfill**: on first start against a node, the file
   reader has no prior positions for the retained CRI files, so it re-reads
   them. Expect a one-time historical replay bounded by kubelet log rotation
   (`containerLogMaxFiles`/`containerLogMaxSize`) — the node09 window showed
   this at 402 historical copies. Report backfill volume **separately** from
   fresh parity; it is expected and is not a duplication defect.
3. **Fresh-source parity**: write fresh numbered lines at the source and match
   timestamp+body in labeled Loki using the legacy selector shape
   `{collector="alloy-logs-canary",job="loki.source.kubernetes.pods",instance="<namespace>/<pod>:<container>"}`
   (for a release-labelled pod the instance is the release name). Every fresh
   line must match within the documented rotation/restart loss budget.
4. **Stable per-pod counter deltas**: the node's promotion is only accepted
   when its per-pod counters are stable over a quiet 15-minute window:
   `loki_write_dropped_entries_total` delta 0, zero restarts, steady file
   target count. Record the post-snapshot (same fields as the pre-snapshot).

The Loki dashboard `liz0yRCZz` selects `namespace/app/instance` and
`namespace/instance`; the emitted label set keeps those selectors resolving —
`cluster` and `collector` are additive. No dashboard migration is part of
this stage.

### Quantitative rollback thresholds

Roll the promotion back (revert the Git change; the DaemonSet returns to the
stage-A scope on the next sync) when any of these is observed:

- **Restarts**: any canary pod restarts ≥ 3 times in 15 minutes, or enters
  `CrashLoopBackOff`/OOMKill.
- **Drops**: `loki_write_dropped_entries_total` (canary) increases by more
  than 0 in any 10-minute window after the node's backfill has settled
  (60 minutes after that node's rollout), or keeps increasing for 30 minutes.
- **Loki pressure**: 429/5xx responses to canary push requests exceed 5% of
  pushes over any 10-minute window, or any continuous 5xx period ≥ 2 minutes
  attributable to the canary.
- **Resource pressure**: canary RSS above 80% of its 512Mi limit (≈410Mi)
  sustained 30 minutes, or a node MemoryPressure/DiskPressure condition
  during the window that evicts or destabilizes the canary **or any legacy
  writer**.
- **Parity regression**: any fresh-source timestamp+body mismatch on a node
  beyond the documented rotation/restart budget.
- **Ownership violation**: any second-writer appearance on Events or gateway
  streams, or a legacy writer becoming unready attributable to the canary.

Rollback restores the previous Git state and re-runs the stage-A scope checks.
Positions are retained in every case; a positions checkpoint is a resume
hint, not a delivery WAL, and no rollback may claim recovery of lines whose
files were rotated away.

## Stage C — retirement (separate PR, stacked on promotion)

Never start stage C before independent per-writer evidence on **ALL**
reachable nodes (node08 included once its recovery gate passes): fresh-line
parity per node, stable counters, and the legacy writers' own provenance
counters. Then, in separate reviewed steps:

1. Narrow the legacy `alloy` management overlay to its existing shared
   `alloy` Namespace only. The ApplicationSet path, the Argo application, and
   the shared Namespace stay; pruning removes the tracked legacy chart
   resources only, after an exact preview of the live inventory. Never touch
   the gateway or events applications.
2. Narrow the `promtail` management overlay to its Namespace only and keep
   its ApplicationSet entry: the application remains, its tracked resources
   are pruned, and the Namespace checkpoint is retained for rollback.
3. Preserve every hostpath that the pre-snapshots proved exists
   (`/var/lib/promtail` positions where present, all
   `/var/lib/alloy/data/*` directories). Hostpaths are untouched by this
   stage; retention GC is a separate later decision.

Post-retirement one-writer checks: inspect live DaemonSets/pods, target sets,
and per-writer counters/provenance — the `collector` label must appear only
on the intended writer and legacy provenance must be gone. Loki line counts
or deduplication cannot prove writer count. Only then confirm every stage-0
Grafana query (including `liz0yRCZz`) still returns data.

## Stage D — Promtail ApplicationSet cleanup (separate gated PR)

Remove **only** the explicit `k8s/apps/platform/promtail/overlays/management`
directory entry from the management ApplicationSet, and only after the
Promtail application is verified empty or parked (stage C has pruned its
tracked resources; the Namespace checkpoint is all that remains). The
previously staged `cutover/applicationset-remove-promtail.patch` is
superseded by this direct removal and kept only as history.

The management ApplicationSet uses `applicationsSync: create-update`.
Removing the directory stops generation and leaves the existing Application
in place. With `preserveResourcesOnDeletion: true`, the generator creates
Applications without the Argo resource-deletion finalizer. Inspect the live
object before deleting it.

1. First let the parked Promtail Application reconcile the cleanup revision.
   Verify the retained Namespace now enforces, audits and warns at the
   `restricted` Pod Security level. This closes the retired hostPath exception
   while its Application still manages the Namespace.
2. Sync the ApplicationSet owner and confirm the live generator list omits
   Promtail. Confirm the ApplicationSet has reconciled that change.
3. Check that `in-cluster-promtail` still tracks only the `promtail`
   Namespace, both legacy DaemonSets are gone, and the Application has no
   finalizers. Stop if the inventory or finalizers differ.
4. Delete that named Application with orphan propagation. Check that the
   Application stays absent and the retained Namespace keeps its UID.

## Rollback (any stage)

1. Revert the individual Git stages in reverse order (D, then C, then B) and
   sync the affected Applications from the recorded checkpoint SHAs.
2. When restoring Promtail, verify that its legacy Namespace manifest has
   reconciled the hostPath admission labels before checking the DaemonSet.
   Restore the legacy writers first and confirm their evidence (ready pods,
   flowing streams, provenance counters) before narrowing any candidate for
   removal again.
3. Re-create a pruned Promtail Application if stage C/D went too far; reuse
   preserved positions directories **that actually exist**. Files rotated away
   during the window can still produce gaps; a positions checkpoint is not a
   delivery WAL, and no fake recovery guarantees are made.
4. Retain all positions and state directories throughout; retain isolated
   canary/cutover state as rollback checkpoints.
5. Re-run the preconditions. Loki data written during a failed attempt is
   retained (14-day retention) and additive; note the `cluster`/`collector`
   labels now appear in some historical streams.

## Pruning review checklist

- Promtail: only after stage C evidence; namespace retained; positions
  retained where they exist; confirm no other consumer used the Promtail
  metrics endpoint.
- Legacy Alloy chart resources that the narrowing prunes (for example the
  0.12.0 ConfigMap shape): verify nothing else referenced them; the legacy
  release has no persistent position volume, so no position checkpoint is
  claimed for it.
- Canary and cutover state directories: retain as checkpoints; never delete
  as cleanup.
- Stale Loki streams from retired pods: left to expire naturally under the
  14-day retention policy rather than hand-deleted.
