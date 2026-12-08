# Management-cluster log collection in Alloy

The management ApplicationSet selects the singleton Events collector through
`k8s/apps/platform/alloy-events/overlays/management`. Its network policies
select only the `alloy-events` release. Pod-log migration is tracked in
[VFO-69](https://linear.app/vfondevilla/issue/VFO-69/observability-consolidate-management-cluster-logs-in-alloy-and-retire).

The management `alloy` overlay (this stack's stage-C retirement PR) owns only
the existing shared `alloy` Namespace: the ApplicationSet path, the Argo
application and the Namespace checkpoint are kept, and the tracked legacy
0.12.0 chart resources are pruned by Argo after an exact live-inventory
preview. The same narrowing applies to the `promtail` overlay (entry kept,
tracked resources pruned, Namespace retained). Historical baseline: on
December 7, 2026, Alloy had three ready pods, Promtail had zero of five
ready, and node08 was unreachable. The guarded canary
(`alloy-node-logs`, `alloy-logs-canary`) is promoted to all namespaces on
worker01, node09, node07 and cp2 as the current staged window; the legacy
writers stay active until their gated retirement (bounded dual-write — see
`MIGRATION.md`).

## Components

| Directory | Release name | Shape | Owns |
|---|---|---|---|
| `node-collector/` | `alloy-logs` | DaemonSet, tolerates all taints (control-plane included intentionally) | Container stdout/stderr CRI files on each node |
| `cluster-collector/` | `alloy-events` | Deployment, 1 replica, `Recreate` | Kubernetes events, cluster-wide, exactly one watcher |
| `talos-syslog/` | (snippet) | gated stage inside `alloy-logs` | Talos node service/kernel logs — **not enabled**, see its README |
| `canary/podlog-parity/` | `alloy-logs-canary` | generated overlay | Parity measurement on an allowlisted namespace set only |
| `../alloy-node-logs/` | `alloy-logs-canary` (guarded) | Argo-managed overlay | Promotion stage: all namespaces on worker01, node09, node07, cp2 |
| `cutover/` | `alloy` (swap) | generated overlay | The reviewed replacement of the active release (the Promtail ApplicationSet removal patch is superseded by the direct stage-D removal) |
| `networkpolicies/` | — | additive policies | Scrape/egress allows for the new collectors (PR39 label conventions) |

Chart pin: Alloy Helm chart `1.16.0` (Alloy `v1.22.0`), the same reviewed pin
as the VFO-68 OTLP gateway. The gateway release is separate and does not
collect logs; this composition does not duplicate it.

## Ownership model (no silent duplicates)

- One Alloy DaemonSet pod per node tails only `/var/log/pods/<ns>_<pod>_<uid>/<container>/*.log`
  for pods scheduled on that node (downward-API `NODE_NAME` keep rule). There
  is no kubelet-API log access (`nodes/proxy` is explicitly not granted).
- `alloy-events` is the only events owner (singleton Deployment, Recreate).
- The namespace allowlist (`ALLOY_LOGS_NAMESPACE_KEEP`) makes collector
  ownership explicit: production is `.*`, the canary is a narrow allowlist,
  and an unset value matches nothing (fails closed).
- Application SDK/OTLP logs (VFO-68/VFO-74 path) must not also print the same
  lines to stdout; that is an onboarding rule recorded in the migration doc.
- Promtail and the legacy API-based Alloy stay active through the promotion
  window; the promoted guarded canary deliberately dual-collects all
  namespaces on its four-node hostname allowlist for measurement, with the
  quantitative rollback thresholds in `MIGRATION.md`. The legacy writers are
  retired only in the separately gated stages C/D.
- Trace/span handling: OTLP traces/spans stay on the gateway path (VFO-68).
  For stdout JSON lines carrying canonical top-level `trace_id`/`span_id`,
  the collector copies them into Loki structured metadata (line-filterable,
  never index labels, body preserved); fixture F11 proves it.

## Talos specifics (measured vs gated)

- Talos has no journald; nothing here assumes it. Container streams come from
  kubelet CRI files. Node service logs (`/var/log/messages`,
  `/var/log/kmsg.log`) are a separate gated stage and are **not** claimed to
  be covered by pod logs or events.
- Measured here (runtime fixtures): CRI parsing, partial-line reassembly,
  multiline folding, rotation, restart resume, redaction, drops on outage.
- Gated (needs live nodes): `/var/log/pods` presence and layout on the actual
  Talos version; the release-scoped root init-container write preparation on Talos; fsGroup is
  not relied on to chown hostPath. A local capability fixture proves the
  init command can prepare fresh/existing state with only CAP_CHOWN and
  UID 65534 can resume writes. It chowns to root before chmod, then hands
  ownership to the runtime UID; no FOWNER/DAC_OVERRIDE capability is needed. Validate UID 65534 write access against a
  root-owned DirectoryOrCreate path and confirm PSA permits this narrowly
  scoped init container and hostPath volumes in the `alloy` namespace;
  Talos syslog rotation/permissions for the gated stage.
- No privileged containers, no host network, no broad host mounts: host
  mounts are `/var/log/pods` (read-only) and the release-specific
  `/var/lib/alloy/data/<release>` (read-write positions), mounted at the
  common container path `/tmp/alloy-state` without a nested suffix. RBAC is read-only discovery (`pods`, `namespaces`,
  `nodes`) for the DaemonSet and `events` only for the singleton.

## Resource budgets (initial proposal, live-tune gate)

- `alloy-logs`: requests 50m/128Mi, limits 500m/512Mi per node.
- `alloy-events`: requests 25m/96Mi, limits 250m/256Mi.
- `loki.write` bounds: 1 MiB batches, 1 s batch wait, 10 s request timeout,
  finite retry budget (10 retries, 500 ms–5 min backoff), `max_streams=1000`.

## Durability semantics (honest)

- `loki.source.file` positions persist under `--storage.path` on the node
  hostPath. That is a resume hint, **not a delivery WAL**: lines appended
  while Alloy is down are recovered only while the file still exists and has
  not been rotated away; rotation-completed files are pruned by kubelet.
- `loki.write` queues are in memory. After the finite retry budget the batch
  is dropped permanently; the observable proof is
  `loki_write_dropped_entries_total` (fixture F7 shows drops > 0 and the
  exact gap, then recovery). Queue capacity alone is never treated as proof
  of no loss.
- `alloy-events` positions are ephemeral (emptyDir); a restart can
  re-deliver at most the API-retained event window (default 1 h TTL).

## Grafana query compatibility

The node collector emits the same label set the retired Promtail emitted
(`namespace`, `pod`, `container`, `app`, `instance`, `component`, `node`)
plus constant `cluster="management"` and `collector` labels. Existing LogQL
queries that select known labels keep resolving; strict label-set comparisons
need the new fields accounted for. The `collector` label enables parity queries
to distinguish new Alloy releases. Loki keeps
14-day retention (VFO-66). No query migration is required; the one
behavioral difference is that entry timestamps are the CRI source timestamps
(fixture F1), which is what Promtail also did.

## Log hygiene

Best-effort credential redaction runs on pod logs before push (generic
credential key/value, `Bearer`, and `sk-` patterns). F8 verifies one-character/quoted
JSON values, bearer tokens, valid JSON, trace ID preservation, and generated
fixture-secret absence. Events use JSON output, decode/redact their `msg`
field, and re-encode the whole event through the pinned Loki template stage
so nested quoted credentials cannot break JSON. The local TLS Kubernetes API
fixture exercises the actual Alloy initial list/watch and watch updates;
Kubernetes RBAC and Cilium enforcement remain live gates. Limitations are
explicit: regex-based, not semantic; it does not prove absence of secrets in
free-form text and does not redact full LLM payloads — applications must not
log credentials or full payloads to stdout; payload capture belongs to the
OTLP path with its own contract (VFO-68/VFO-74).

## Validation performed here (source-level)

`tests/verify.sh` with pinned binaries (Alloy `v1.22.0`, Loki `3.6.7`,
kustomize, helm, kubeconform):

1. Renders `node-collector`, `cluster-collector`, generated canary and
   cutover overlays, and the network policies; validates every embedded
   Alloy config with the pinned executable; kubeconform on rendered
   manifests (ServiceMonitor schema skipped when unavailable upstream).
2. `tests/check-render.py` asserts ownership/RBAC/security invariants and
   byte-identical config between node-collector, canary, and cutover.
3. `tests/run-runtime.py` runs the pinned Alloy against the pinned Loki
    using the rendered config (only discovery, sink URL, path prefix, and
    retry/poll timings rewritten) through numbered fixtures F1–F11: own-node
    filtering with stable labels and source timestamps, CRI partial-line
    reassembly, JSON integrity, multiline folding, rotation without
    duplicates, restart resume from persisted positions, observable
    retry-exhaustion drops during a Loki outage with recovery, synthetic
    secret redaction, namespace allowlist filtering (not live writer
    exclusivity), control-plane static-pod CRI path selection through the
    kubelet hex annotations with API-UID fallback, and trace/span structured
    metadata (index-label exclusion, body preservation, undropped
    non-JSON lines).

4. `tests/run-events.py` uses a local TLS/authenticated Kubernetes API fixture
   with the real pinned Events informer (including watch-list initial bookmark),
   actual event serialization/redaction and Loki queries. Only API/sink/storage
   coordinates differ from the render.
5. `VERIFY_STORAGE_PREPARATION=1` runs the init command with CAP_CHOWN alone,
   then verifies UID 65534 writes and reruns preserve checkpoints.

Use `CILIUM_SCHEMA` and `SERVICEMONITOR_SCHEMA` for local schemas extracted
from Cilium 1.19.3 and kube-prometheus-stack 68.4.5 CRDs. Standard resources
use kubeconform; its missing-schema messages are not CRD validation. These
CRDs were separately validated in the parent review.

Measured pinned-binary quirks encoded in the config (each found by runtime
testing, not docs): relabel `replacement` requires `${n}` capture notation;
`stage.replace` replaces the capture-group region and does not expand `$n`;
`stage.output { source = "content" }` would clobber CRI-merged partial lines
and is therefore not used.

## Collector activation checks

1. Verify live state read-only: which collectors actually run today
   (`kubectl -n promtail get ds`, `kubectl -n alloy get ds,deploy`), current
   Argo app health, and existing Grafana queries in use.
2. Verify Talos paths/permissions and PSA acceptance for the scoped root init
   container; prove the non-root writer can persist positions on a root-owned
   DirectoryOrCreate hostPath before enabling the DaemonSet cluster-wide.
3. Accept PR39/PR47/PR52 dependencies; verify Cilium `kube-apiserver` entity,
   actual API port, Loki ingress selector, and Prometheus scrape path. Network
   policies are enforced even without default-deny and must be reviewed as a
   complete traffic matrix before application.
4. Run the canary (see `MIGRATION.md`), measure parity, then execute the
   cutover with its rollback checkpoint.
5. Decide the Talos syslog stage gates and either enable or formally defer
   node-service-log coverage.
