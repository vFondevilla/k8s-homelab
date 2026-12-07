# Staged Grafana correlation and whole-lab dashboards (VFO-75)

Source-only draft. Nothing here is applied: the live overlay
(`../../kustomization.yaml`, `../../values.yaml`) is untouched by this
directory. Composition is an explicit, gated merge performed after the
prerequisite PRs are accepted. [VFO-75](https://linear.app/vfondevilla/issue/VFO-75/observability-provision-grafana-correlation-and-whole-lab-dashboards)
remains open until the live gates below pass.

Grafana stays exactly where it is: the kube-prometheus-stack 68.4.5 subchart
(Grafana 11.4.1) in namespace `prom`, authenticated HTTPS on **both** the
LAN ingress (`grafana.prod.fondevilla.io`) and the authorized Tailscale
route. No ingress, auth, persistence or datasource change in this directory
alters that, and no public exposure is introduced.

## Layout

```text
datasources/lab-datasources.yaml   Loki + Tempo datasource provisioning (sidecar ConfigMap payload)
values-fragment.yaml               only addition to the chart-owned Prometheus datasource: exemplar trace nav
kustomization-fragment.yaml        configMapGenerator entries to append to the overlay
dashboards/*.json                  six new dashboards (stable new UIDs)
tools/build_dashboards.py          regenerates the dashboards; enforces the metric allowlist
tests/run.sh                       full validation (static + render + pinned runtimes)
tests/validate_composition.py      render-time placeholder/preservation gate for the composed overlay
tests/render/                      isolated kustomize render used by the tests
```

## What is provided

Datasources (stable UIDs):

- `prometheus` — **unchanged** chart-provisioned datasource (uid `prometheus`,
  the one existing `litellm-gateway` and `local-llm-inference` dashboards
  already resolve). The values fragment only adds
  chart `exemplarTraceIdDestinations.traceIdLabelName: trace_id` and its
  destination UID `tempo`, so exemplar points open
  traces. Prometheus exemplar **storage** is the PR43 stage-c activation gate;
  without it panels still work, just without exemplar buttons.
- `loki` (new) — `http://loki.loki.svc.cluster.local:3100` (PR47 contract).
  Derived fields use Grafana's `matcherRegex`: `trace_id` → Tempo and
  `llm.payload.ref` → authenticated reader. Provisioning escapes client-side
  dollar variables (`$${__value.raw}`) so Grafana does not expand them as env.
- `tempo` (new) — `http://tempo.tempo.svc.cluster.local:3200` (PR45 query
  API). `tracesToLogsV2` uses an explicit cross-service trace-ID query and
  `lokiSearch` points at
  `loki`. `serviceMap`/`tracesToMetrics` are deliberately absent: Tempo's
  metrics-generator is not assumed enabled, so no span-derived service
  metrics exist.

Dashboards (folder `Whole Lab`, UIDs `lab-overview`,
`lab-fleet-kubernetes`, `lab-linux-inference`, `lab-network`, `lab-app-llm`,
`lab-pipeline-storage`): concise overview plus focused fleet/K8s,
Linux/GPU/inference, network, application RED + LLM timing/tokens/errors,
and telemetry-pipeline/storage/expiry views. Existing dashboards are
retained and unmodified; new UIDs do not collide.

Payload navigation uses **trace → correlated logs → payload link** in pinned
Grafana 11.4.1. Tempo has no provisioned `spanLinks` option in this version.
PR49's shared `CaptureCore` now emits a real body-free JSON `payload_capture`
event containing the opaque ref/status and validated W3C IDs. PR56 uses that
same core for tools; its separate `tool_completed` event does not carry the
payload reference. Span attributes alone do not create log fields.

The trace-to-logs query searches `{service_name=~".+"}` for the selected trace
ID over the bounded span-time window, including other services on that trace.
Loki 3.6.7 derives `service_name` from native `app`/`service` labels; the
runtime fixture verifies both cluster and host stream forms. Native collectors
must collect the payload event stream without indexing IDs or refs. The reader
link has only `https://<reader>/payloads/<opaque-ref>`; authentication remains
at the reader. A delayed or failed upload can still yield 404; the reader
response is authoritative. The user selected authenticated reader access on
both LAN and Tailscale on 2026-12-04, matching Grafana. The canonical link
hostname still requires private DNS/routing and certificate verification from
both networks; access to Grafana alone does not establish reader access.

Each Prometheus time-series target explicitly enables `exemplar: true`.
The sidecar folder annotation and `foldersFromFilesStructure` configuration
place only the new dashboards in `Whole Lab`; existing dashboards retain their
root folder. New sources have `prune: true`; chart-owned sources do not inherit
this flag.

Visible gaps remain: tenant cluster fleet (VFO-70), host activation and unsupported
AMD/GB10 GPU metrics (VFO-71/PR59), syslog activation (PR54), Garage internal
metrics, payload-reader scrape/ingress (PR49), and management Alloy cutover
(PR57). These are staged dependencies, not assertions about live data.

## Validation performed (source-only; no live lab touched)

`tests/run.sh` (all passing on 2026-12-04):

- Static: dashboard JSON structure; UID uniqueness against the two existing
  dashboards; every panel datasource resolves to a provisioned UID; no
  high-cardinality request/session/trace/payload template variables; no
  secret-like strings; every PromQL metric name is on the contract-derived
  allowlist; unsupported telemetry is explicitly annotated.
- Datasource provisioning: cross-references (`tempo→loki`, derived field →
  `tempo`), HTTPS path-only payload link, and the derived-field regexes
  tested using events produced by the actual PR49 CaptureCore, without
  inventing a payload field on a PR56 completion event.
- Kustomize render of the staged composition (7 ConfigMaps, sidecar labels)
  plus the composition validator: rejects unresolved `REPLACE_` placeholders
  and missing preserved dashboards at render time.
- Real pinned runtimes: **every** dashboard PromQL executes against
  Prometheus 3.1.0 (PR43 pin) scraping a contract-shaped fixture, with core
  contract series returning data and dashboard template variables resolving;
  the LogQL and derived-field matchers execute against Loki 3.6.7 (PR47 pin)
  with actual capture-event output and the provisioned cross-service query.
- Native Grafana 11.4.1 with a disposable SQLite DB: render the real
  kube-prometheus-stack 68.4.5 datasource/provider templates; confirm the
  API retains regexes, literal client-side variables and correct exemplar
  labels; verify both old dashboards and all six new dashboards/folders;
  reload, restart, then remove the staged files and verify scoped pruning.

The full suite needs the pinned Prometheus/Loki binaries, Helm/chart,
Kustomize, and a native Grafana 11.4.1 distribution (`GRAFANA_HOME`). The
Grafana archive used here had SHA256
`ad9b4ed62d015a56482df6dbf9cf9383fd825bd9c8e11043417db219c454f6c1`.
Set `PAYLOAD_CAPTURE_ADAPTER` to the reviewed PR49 adapter when testing these
unmerged component PRs separately; after composition its repo path is used.

**Not proven here:** Kubernetes sidecar deletion/reload behavior, live UID and
Service discovery, real collector forwarding of capture events, or the browser
error→exemplar→trace→logs→reader walkthrough. The native API test proves file
provisioning; it does not claim a browser click or deployed acceptance.

## Composition / activation procedure (only after prerequisite acceptance)

1. Prereqs accepted and deployed: PR43 (Prometheus stage-c: OTLP receiver +
   exemplar storage), PR47 (Loki), PR45 (Tempo), PR49 (payload store),
   PR52 (gateway), plus the relevant collector/instrumentation PRs for the
   panels you expect filled.
2. **Live UID discovery gate** (no fabricated UIDs): query the running
   Grafana API (`GET /api/datasources`) and confirm the existing Prometheus
   datasource UID is `prometheus` and that no `loki`/`tempo` UID is taken.
   Check datasource names as well as UIDs: Grafana also reconciles by name.
   If any live name or UID differs/collides, stop and reconcile in review —
   provisioning must adopt the discovered UID, never shadow or delete the
   existing datasource.
3. Compose the selected LAN + Tailscale reader ingress from PR49 G3 after
   its DNS/TLS, Cilium policy and tailnet ACL checks pass. Replace
   `REPLACE_PAYLOAD_READER_HOST` in `datasources/lab-datasources.yaml` with
   the canonical authenticated HTTPS host, verified from a LAN browser
   without Tailscale and a remote authorized tailnet client. The link opens
   in the user's browser, so both private routes must work. This is the only
   placeholder in the staged content; no public fallback is permitted.
4. Merge `values-fragment.yaml` into `../../values.yaml` and append the
   `configMapGenerator` entries from `kustomization-fragment.yaml` into
   `../../kustomization.yaml`. Do not remove or rename the two existing
   dashboard generators.
5. Render-time gate: `kustomize build --enable-helm <overlay> |
   tests/validate_composition.py -` must exit 0.
6. Sync via the existing `in-cluster-prometheus` Application (no new Argo
   Application). Verify: datasource UIDs in the API match provisioning;
   existing dashboards and folder assignments still open; restart the Grafana pod and re-verify
   UIDs and links survive; exemplar click opens a Tempo trace; a trace
   reaches Loki logs and a payload link returns 200/401/410 as expected.
7. Acceptance per VFO-75: from an application error or latency exemplar,
   navigate trace → logs → full redacted payload; repeat for a remote
   cluster and host once VFO-70/71 deliver them. Verify LAN and Tailscale
   access and denial from unauthorized sources separately.

## Rollback

Revert the overlay merge (values + generators), including the Prometheus
exemplar setting. Ensure the sidecar removes the deleted files, then reload
provisioning or restart Grafana. `prune: true` on the new datasource file
removes only `loki`/`tempo`; dashboard provider `disableDeletion: false` removes
the deleted dashboard files. Confirm the API retains the chart-owned
`prometheus` datasource and both existing dashboards, then remove the now-empty
`Whole Lab` folder if desired. ConfigMap deletion alone is not proof that the
sidecar removed its files; native file-removal behavior is tested, live sidecar
behavior remains a gate. No backend telemetry is deleted by this rollback.
