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
  `exemplarTraceIdDestinations: trace_id → tempo`, so exemplar points open
  traces. Prometheus exemplar **storage** is the PR43 stage-c activation gate;
  without it panels still work, just without exemplar buttons.
- `loki` (new) — `http://loki.loki.svc.cluster.local:3100` (PR47 contract).
  Derived fields: `trace_id` → Tempo (log→trace) and `llm.payload.ref` →
  authenticated payload reader (opaque reference only).
- `tempo` (new) — `http://tempo.tempo.svc.cluster.local:3200` (PR45 query
  API). `tracesToLogsV2` (filter by trace ID) and `lokiSearch` point at
  `loki`. `serviceMap`/`tracesToMetrics` are deliberately absent: Tempo's
  metrics-generator is not assumed enabled, so no span-derived service
  metrics exist.

Dashboards (folder `Whole Lab`, UIDs `lab-overview`,
`lab-fleet-kubernetes`, `lab-linux-inference`, `lab-network`, `lab-app-llm`,
`lab-pipeline-storage`): concise overview plus focused fleet/K8s,
Linux/GPU/inference, network, application RED + LLM timing/tokens/errors,
and telemetry-pipeline/storage/expiry views. Existing dashboards are
retained and unmodified; new UIDs do not collide.

Payload link (pinned-version finding): Grafana 11.4.1 has **no** provisioned
Tempo `spanLinks` and correlation file provisioning supports only the
`query` type (verified against grafana/grafana `v11.4.1` source: no
`spanLinks` in the tempo plugin types; `public/app/features/correlations/
types.ts` and the provisioning docs). The accepted PR49/PR52 contract keeps
`llm.payload.ref` in log metadata, so the link is wired as a Loki derived
field: **trace → trace-to-logs → payload link on the log line**. The link
is `https://<reader>/payloads/<opaque-ref>` — path-only, no token, no
signed URL, no query string. Revisit span-level links on a Grafana upgrade.

Honest gaps (visible text panels, never zero-filled): tenant/VPS fleet
(VFO-70 running), standalone Linux + GPU (VFO-71 running), syslog coverage
(PR54 staged), Garage internal metrics (not scraped), reader scrape/ingress
(PR49 G4), management Alloy log pipeline (PR57/VFO-69 under review).

## Validation performed (source-only; no live lab touched)

`tests/run.sh` (all passing on 2026-12-04):

- Static: dashboard JSON structure; UID uniqueness against the two existing
  dashboards; every panel datasource resolves to a provisioned UID; no
  high-cardinality request/session/trace/payload template variables; no
  secret-like strings; every PromQL metric name is on the contract-derived
  allowlist; unsupported telemetry is explicitly annotated.
- Datasource provisioning: cross-references (`tempo→loki`, derived field →
  `tempo`), HTTPS path-only payload link, and the derived-field regexes
  proven against the actual PR56 body-free JSON event-log shape (and
  refusing to match prompt bodies).
- Kustomize render of the staged composition (7 ConfigMaps, sidecar labels)
  plus the composition validator: rejects unresolved `REPLACE_` placeholders
  and missing preserved dashboards at render time.
- Real pinned runtimes: **every** dashboard PromQL executes against
  Prometheus 3.1.0 (PR43 pin) scraping a contract-shaped fixture, with core
  contract series returning data and dashboard template variables resolving;
  the LogQL and derived-field matchers execute against Loki 3.6.7 (PR47 pin)
  with pushed fixture streams, including a trace-ID log lookup.

**Not proven here** (no container runtime or live access): Grafana
restart/reload behavior of the provisioned files (the sidecar pattern is the
same one the two existing dashboards already survive restarts with, but the
live reload must be observed), live datasource UID discovery, live
Service DNS/ports, real exemplar rendering, and the end-to-end
error→exemplar→trace→logs→payload walkthrough.

## Composition / activation procedure (only after prerequisite acceptance)

1. Prereqs accepted and deployed: PR43 (Prometheus stage-c: OTLP receiver +
   exemplar storage), PR47 (Loki), PR45 (Tempo), PR49 (payload store),
   PR52 (gateway), plus the relevant collector/instrumentation PRs for the
   panels you expect filled.
2. **Live UID discovery gate** (no fabricated UIDs): query the running
   Grafana API (`GET /api/datasources`) and confirm the existing Prometheus
   datasource UID is `prometheus` and that no `loki`/`tempo` UID is taken.
   If the live UID differs, stop and reconcile the mapping in review —
   provisioning must adopt the discovered UID, never shadow or delete the
   existing datasource.
3. Resolve the pending payload-reader ingress decision (LAN+Tailscale vs
   Tailscale-only; PR49 G3). Replace `REPLACE_PAYLOAD_READER_HOST` in
   `datasources/lab-datasources.yaml` with the chosen authenticated HTTPS
   host. This is the only placeholder in the staged content.
4. Merge `values-fragment.yaml` into `../../values.yaml` and append the
   `configMapGenerator` entries from `kustomization-fragment.yaml` into
   `../../kustomization.yaml`. Do not remove or rename the two existing
   dashboard generators.
5. Render-time gate: `kustomize build --enable-helm <overlay> |
   tests/validate_composition.py -` must exit 0.
6. Sync via the existing `in-cluster-prometheus` Application (no new Argo
   Application). Verify: datasource UIDs in the API match provisioning;
   existing dashboards still open; restart the Grafana pod and re-verify
   UIDs and links survive; exemplar click opens a Tempo trace; a trace
   reaches Loki logs and a payload link returns 200/401/410 as expected.
7. Acceptance per VFO-75: from an application error or latency exemplar,
   navigate trace → logs → full redacted payload; repeat for a remote
   cluster and host once VFO-70/71 deliver them. Verify LAN and Tailscale
   access and denial from unauthorized sources separately.

## Rollback

Revert the overlay merge (values + generators). Provisioned `loki`/`tempo`
datasources and the new dashboard ConfigMaps disappear on next sync; the
chart-owned `prometheus` datasource and existing dashboards were never
modified. No data migration is involved.
