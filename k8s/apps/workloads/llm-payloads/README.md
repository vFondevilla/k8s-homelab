# LLM payload capture and private retrieval (VFO-73)

Stores full **redacted** LLM prompts, responses and tool arguments/results as
immutable objects in the dedicated Garage `llm-payloads` bucket for seven
days, reachable from a trace through a private authenticated reader, and
writable by the off-cluster Hermes tool writer through a narrow signed-S3
write endpoint. Traces (Tempo) keep only opaque references and status.

**Status: registered.** `overlays/management` is registered exactly once in
the `apps-control-plane` management ApplicationSet. It applies the reader,
the writer-side LiteLLM namespace artifacts (ExternalSecret + ConfigMaps),
the Hermes writer proxy and both private LAN Ingresses. It deliberately
changes **no** active LiteLLM, Hermes or Grafana resource: the LiteLLM
deployment patch and callback snippet remain manual activation artifacts,
and writer capture ships disabled. The Tailscale ingress remains staged.

Owned by [VFO-73](https://linear.app/vfondevilla/issue/VFO-73/observability-store-full-llm-payloads-with-private-retrieval-and-seven)
under the [VFO-12 architecture](https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment)
and [VFO-15 LLM tracing](https://linear.app/vfondevilla/issue/VFO-15/opentelemetry-for-llms).

## Layout

```text
base/                        reader workload (namespace, ESO, Deployment, Service, NetworkPolicy)
writer/                      Hermes signed-S3 write allowlist proxy + LAN Ingress + ESO + policy
overlays/management/         registered management composition (no cross-resource namespace override)
staged/litellm-integration/  writer callback adapter + namespace-local writer Secret + ConfigMaps
                             (applied as artifacts) + MANUAL activation patch/snippet
staged/ingress/              Tailscale Ingress — staged, pending the verified ACL/DNS gate
examples/                    VFO-74 tool-runner capture contract
tests/                       offline contract tests + disposable Garage v2.6.0 integration
```

The management overlay carries **no top-level `namespace:`**: every resource
keeps its own explicit namespace (reader/writer in `llm-payloads`; the
writer-side LiteLLM artifacts in `litellm` via the
`staged/litellm-integration` child). A cross-resource namespace override
would silently relocate the namespace-local `litellm` artifacts.

## Access paths and hosts

| Path | Host | State | Enforcement |
| --- | --- | --- | --- |
| Reader LAN | `llm-payloads.prod.fondevilla.io` | registered | Cilium Ingress, forced HTTPS, Cloudflare-proxied disabled (unproxied), routes limited to `/login` + `/payloads`; `fromEntities: [ingress]` Cilium policy with L7 method/path rules (no `/metrics`, no health, nothing else) |
| Writer LAN | `llm-payload-writer.prod.fondevilla.io` | registered | Cilium Ingress, forced HTTPS, unproxied; nginx allowlist proxy: `PUT /llm-payloads/<32 lowercase hex>.json` only, no query, no list/get/delete/admin/multipart |
| Reader Tailscale | operator-derived `ts.net` hostname | **staged** | pending verified tailnet ACL/DNS/certificate; no new tailnet grants; routes match the LAN policy |

No public exposure exists on any path. Bearer/session application
authentication is unchanged on the reader; the writer path is authenticated
by per-request SigV4 with a write-only Garage key.

## LiteLLM callback compatibility

The [gateway and trace canary](../litellm/README.md) pin the unified
`ghcr.io/berriai/litellm:v1.115.1` image. Only the canary enables this
adapter. It sets `logs_every_failed_attempt = True` so retries still reach
the failure hooks on this version. The adapter deduplicates paired sync
and async notifications for the same attempt. The [upgrade rehearsal](../litellm/tests/rehearsal/README.md)
exercises both image versions. The following table records the original
VFO-73 source review of v1.96.2.

| Capability | Native in v1.96.2 | Meets the VFO-73 contract? |
| --- | --- | --- |
| S3 cold-storage callback (`s3` / `s3_v2`) | Yes: batches `StandardLoggingPayload` JSON to S3, custom `s3_endpoint_url`, path-style, `s3_use_ssl: false` for Garage HTTP | **No.** Keys are enumerable (`<path>/YYYY-MM-DD/time-<ts>_<id>.json`), no opaque-id contract, no trace/span/tool correlation, unbounded in-memory batch queue, no reader, no span status attributes |
| Streaming capture | Yes: the success handler fires once with the fully assembled streaming response (`complete_streaming_response`) | Yes — confirmed against the pinned runtime and a mock provider |
| Custom callback class | Yes, supported: a `CustomLogger` instance in a Python file next to `config.yaml`, referenced as `callbacks: <module>.<instance>` (resolved by `get_instance_fn` against the config directory) | Yes — this is the adapter's supported extension point |
| Credential redaction helpers | Partial: `SensitiveDataMasker`, `redact_secrets` for log strings | Not sufficient alone for payload fields/headers; the adapter redacts explicitly |
| Private payload reader with 7-day cutoff | No | Must be added |
| Opaque immutable keys, bounded queues, pending/available/failed status | No | Must be added |

Decision: **do not enable the native `s3`/`s3_v2` callback** (it would create a
second, enumerable, uncorrelated copy). The smallest adapter that supplies the
actual missing behavior is one `CustomLogger` (writer) plus one minimal
read-only service (reader). No second tracing platform was added.

## Architecture

```text
LiteLLM proxy ──(async bounded queue)──> Garage llm-payloads bucket <──(read-only key)── llm-payload-reader ──> authenticated users / Grafana span links
Hermes VM (off-cluster) ──(signed PUT, write-only key)──> llm-payload-writer allowlist proxy ──(TCP 3900)──┘
   sets llm.payload.ref / llm.payload.status on the active span
```

- Writer Secret `garage-key-payloads`, reader Secret
  `garage-key-payloads-reader` and Hermes tool-writer Secret
  `garage-key-hermes-tool-payloads` are namespace-local ExternalSecrets
  mapped from the 1Password items created by the Garage bootstrap (PR41
  contract: separate writer/reader/tool-writer/lifecycle identities; runtime
  never receives the lifecycle owner). No cross-namespace Secret mounting.
- S3 endpoint `http://garage.garage.svc:3900`, region `us-east-1`, path-style.
- Object keys are `<uuid4hex>.json`: opaque, unique, immutable (never
  overwritten; uuid4 collision is not a practical concern). No identifiers or
  content ever enter metric or Loki index labels; object keys and trace IDs
  stay out of labels by construction.
- Garage ingress NetworkPolicy (garage component) admits exactly the reader
  pod, the LiteLLM writer pod and the writer allowlist proxy on TCP 3900
  with exact namespace+pod labels. None of them receives the 3903 admin/RPC
  port; lifecycle ownership stays with the bootstrap owner key.

## Payload schema (version 1)

One JSON object per success or distinct failed attempt, canonical
serialization (sorted keys, compact separators):

```json
{
  "schema_version": 1,
  "payload_id": "<32 hex, equals the object key stem>",
  "captured_at": "<writer ISO-8601 UTC>",
  "source": {"service.name": "litellm", "service.namespace": "litellm",
             "service.instance.id": null, "service.version": null,
             "deployment.environment.name": "homelab",
             "k8s.cluster.name": "homelab", "host.name": "..."},
  "correlation": {"trace_id": "...", "span_id": "...", "request_id": "...",
                  "litellm_call_id": "...", "tool_call_ids": ["..."]},
  "request":  {"model": "...", "messages": [...], "stream": true,
               "tools": [...], "params": {...}, "received_headers": {...}},
  "response": { ...aggregated provider response, including tool_calls... },
  "error":    null,
  "status":   "success"
}
```

S3 object metadata: `x-amz-meta-schema-version`, `x-amz-meta-payload-id`,
`x-amz-meta-sha256` (hash of the whole body). Integrity is verified by the
reader before any byte is returned.

## Trace interface (contract for VFO-68/VFO-74/VFO-75)

- Spans carry only `llm.payload.ref` (the opaque id) and `llm.payload.status`.
  The adapter sets `pending` before it returns from the callback. It updates
  to `available` or `failed` only while the matching span is still recording;
  it does not claim that ended spans can be mutated. A W3C `traceparent` in
  LiteLLM metadata is used when the callback no longer has the active OTel
  context. If neither is available, the adapter exports a minimal root span
  with `llm.payload.ref`, `llm.payload.status`, and `litellm.trace_id`.
- A final `pending` attribute means only that the reference was admitted when
  the callback returned. Reader results are authoritative: 200 available,
  404 not-found, or 410 expired. Upload outcomes are also exported as
  Prometheus counters; there is no durable failure ledger when Garage is down.
  No payload bytes or credentials ever enter spans; Tempo's 2048 B attribute
  limit is never approached and nothing is truncated to fit.
- The staged LiteLLM environment sets
  `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false`. The canary
  also explicitly selects `NO_CONTENT` in its callback. This prevents a
  separate LiteLLM OTel callback from recording prompt/response bodies in
  Tempo while the payload adapter stores the redacted full bodies in Garage.
- Grafana 11.4.1 navigation (VFO-75/PR61): trace → correlated logs →
  authenticated `https://llm-payloads.prod.fondevilla.io/payloads/<opaque-ref>`.
  An unauthenticated browser navigation receives a 302 to the local `/login`
  page with a validated return path and is returned to the payload after
  sign-in (see Reader API). The shared `CaptureCore` emits a dedicated
  body-free JSON `payload_capture` event on admission and terminal upload
  outcome. Fields are `llm.payload.ref`, `llm.payload.status`, byte count and
  validated W3C `trace_id`/`span_id` when available. This works for both
  LiteLLM and PR56 tool capture; span attributes do not automatically become
  log fields. Events go to stdout through a private logger without changing
  application/root logging. The owning Kubernetes or host collector must
  explicitly collect that stream. These identifiers remain log fields, never
  indexed labels. Invalid/missing trace context cannot yield a correlated
  trace link. Reader results remain authoritative after outages or
  callback/span completion races.
- Tool executions outside the proxy (VFO-74) must upload the same schema and
  set the same attributes; see
  [vfo74_tool_capture_example.py](examples/vfo74_tool_capture_example.py).

## Reader API (`base/payload_reader.py`, stdlib-only)

| Route | Auth | Result |
| --- | --- | --- |
| `GET /healthz` | none | liveness |
| `GET /metrics` | none (NetworkPolicy-restricted, never routed by any Ingress) | Prometheus counters: served, expired, not_found, denied, malformed, integrity_failure, upstream_error, login_ok, login_denied, login_redirect, bytes |
| `GET /login`, `POST /login` | form token | sets `HttpOnly Secure SameSite=Lax` HMAC session cookie (default TTL 900 s). With a validated `next=/payloads/<id>` return path, `POST` answers `303` + cookie and the browser is returned to the payload; without it the JSON API behavior is unchanged |
| `GET`/`HEAD /payloads/<id>` | bearer token **or** session cookie; unauthenticated browser navigation (`Accept: text/html`) on a well-formed id gets `302 /login?next=...` | see statuses |

Statuses (explicit, never ambiguous): `200 available`, `404 not-found`,
`410 expired`, `401 unauthorized`, `400 malformed-request` (bad id/traversal),
`400 malformed-metadata` (bad schema meta, forged `captured_at`, unparseable
body, id mismatch), `400 integrity-failure`, `502 upstream-unavailable`
(Garage outage or reader key misconfiguration). Every `200` and `410`
carries explicit `X-Payload-Status` and `X-Payload-Expires-At` headers;
`410` is always answered before any payload byte is served (GET and HEAD).

Security properties (all covered by tests):

- `<id>` must match `^[0-9a-f]{32}$`; the key is built server-side, so
  traversal, encoded slashes, arbitrary bucket/prefix and path injection are
  structurally impossible. The bucket is fixed by configuration.
- Bearer comparison and session MAC use constant-time comparison. The reader
  key is read-only in Garage; writes and cross-bucket access are denied by
  Garage itself (integration-tested).
- The login return path accepts only `/payloads/<32 hex>`; anything else is
  dropped (no open redirect, nothing reflected). Tokens are only ever posted
  in the form body or sent as bearer headers — never placed in a URL. API
  clients that do not claim `text/html` keep the plain `401`, and browsers
  are not redirected for malformed ids (no validity oracle).
- Logs contain fixed safe fields only (`event/outcome/status/id/bytes`); no
  bodies, tokens or raw query strings (real HTTP log-hygiene test). The
  login cookie is `HttpOnly`, `Secure`, and `SameSite=Lax`.
- HTTP handlers and S3 readers have separate bounded worker limits. A wall
  deadline releases the HTTP handler even if DNS or a trickling S3 response
  defeats a socket timeout. Stalled S3 workers retain only their fixed slots;
  subsequent reads fail promptly while health/metrics remain responsive.
  Connections close after one request, including rejected request bodies.
- No anonymous payload access; no public exposure (see access paths above).

## Expiry and source-time semantics

- The seven-day access cutoff is enforced **server-side in the reader** from
  the **earlier** of two server-verified times: the object's S3
  `Last-Modified` (set by Garage at upload, not by the writer) and the
  integrity-verified document `captured_at`. A restored or backdated document
  therefore expires from its original capture time even when Garage reports a
  fresh upload time; a client-controlled `captured_at` can only **shorten**
  the access window, never extend it. A `captured_at` more than 300 s ahead
  of `Last-Modified` is rejected as forged metadata.
- Expiry is decided before serving: the `Last-Modified` fast path answers
  `410` without fetching the body; the `captured_at` cutoff answers `410`
  after integrity verification but before any payload byte is returned. Both
  carry `X-Payload-Status: expired` and `X-Payload-Expires-At`.
- Garage lifecycle (`payload-expiry`, 7-day expiration + 1-day multipart
  abort, owned by PR41 bootstrap with the dedicated lifecycle key) is
  asynchronous and may lag or be restored from snapshots. Access denial at 7
  days does not depend on physical deletion; the regression tests prove 410
  for restored/backdated documents while the bytes still exist.
- Per the storage review: Garage stores small objects inline in its metadata
  database, so **both** Garage PVCs can contain payload bytes and both are
  excluded from automatic NAS snapshots/replication/backups (PR41). A
  seven-day snapshot TTL is not a payload TTL; no backup may extend payload
  retention. Plaintext-at-rest on TrueNAS is an explicit accepted decision;
  this component adds no encryption-at-rest prerequisite and no object
  versioning.
- LiteLLM's separate spend-log policy (`store_prompts_in_spend_logs` in the
  Postgres database) is **unchanged** by this component and is not governed by
  this bucket's seven-day expiry.

## Hermes tool writer (VFO-74, off-cluster)

The off-cluster Hermes tool writer uploads the same schema through
`https://llm-payload-writer.prod.fondevilla.io` using the shared
`CaptureCore` (`LLM_PAYLOAD_S3_ENDPOINT` set to that origin, path-style).

- **Identity:** a distinct native Garage key `hermes-tool-payloads` with
  **write permission on `llm-payloads` only** (managed in the Garage
  bootstrap plan; no read, no owner, no other bucket). It is never the
  reader, owner or shared LiteLLM writer identity. The VM receives it
  through the VFO-74 protected handoff from the 1Password item
  `garage-key-hermes-tool-payloads`. Only Garage bootstrap mounts its ESO copy. The writer proxy is a signing-blind
  passthrough and deliberately does **not** mount that Secret.
- **Proxy contract (`writer/nginx.conf`):** SigV4 signs Host, path, the
  selected headers and the body, so all are forwarded verbatim — the client
  `Host` is preserved, no header/path/body byte is added, removed or
  rewritten, and the body streams to Garage with `proxy_request_buffering
  off` (no disk buffering). Only `PUT /llm-payloads/<32 lowercase
  hex>.json` without a query string is forwarded; every other method, query
  (multipart, list markers) and path is rejected with safe fixed-field logs
  (no URI, query, headers or body; `error_log /dev/null`). The body cap
  (8 MiB) matches the writer admission limit.
- **Client signing requirement:** sign the standard SigV4 headers (`host`,
  `x-amz-content-sha256`, `x-amz-date`) against the writer hostname; a
  dropped or rewritten signed header fails the signature closed at Garage.
- **Network role:** the proxy pod is reachable only from the Cilium ingress
  entity and may egress only to cluster DNS and Garage TCP 3900. Source
  restriction beyond the ingress entity is scoped where safely achievable;
  the narrow write-only S3 identity remains the authoritative authorization.
  Live reachability verification is performed by the operator.

## Writer behavior and failure model

Tool runners loading the shared core with `importlib` must set
`module.CORE_ONLY = True` before `spec.loader.exec_module(module)`, then pass an
explicit `CaptureConfig(env=profile_settings)` to `_build_core`. This skips
LiteLLM imports and creation of `proxy_handler_instance` from process-wide
environment settings. It is the supported VFO-74 profile-isolation contract;
normal LiteLLM proxy loading keeps the existing callback entry point.

- **Active writer capture is disabled by default.** The registered
  `litellm-payload-capture-config` ConfigMap ships
  `LLM_PAYLOAD_CAPTURE_ENABLED: "false"`; enabling it requires the
  coordinated synthetic + real admission verification with VFO-15 (gate G5).
  Override behavior is preserved: flipping the ConfigMap value (the LiteLLM
  reloader annotation restarts the proxy) or setting the variable directly on
  the deployment (container env takes precedence over `envFrom`) enables
  capture; the code default is also `false`.
- LiteLLM's async callback admits work to one bounded preparation thread and
  returns without redacting or serializing on the event loop. Preparation is
  limited to 100,000 nodes, depth 32, and 8 MiB of text. Captured JSON is
  limited to 8 MiB; the upload queue holds at most 32 objects and 32 MiB,
  with two upload workers. Thus worst-case serialized queue plus active
  worker bodies stays below 48 MiB, before transient serialization copies.
  Saturation rejects explicitly and never waits on the event loop.
- Upload workers (default 2 threads, boto3, already bundled with LiteLLM)
  retry up to 3 attempts with a 600 s age checked before every attempt and
  after upload returns. Boto connect/read timeouts limit socket inactivity;
  they do not prove a wall bound on DNS or a trickling response. The fixed
  worker count and byte budget keep such stalls from creating unbounded work.
  A late/lost acknowledgement may leave an available S3 object despite an
  `expired`/`failed` delivery counter; reader results remain authoritative.
  Normal shutdown drains admitted native-callback preparation as well as
  queued uploads up to its configured deadline; remaining memory work is lost.
- Oversize admission: payloads above `LLM_PAYLOAD_MAX_BYTES` (default 8 MiB,
  provisional) are **rejected whole** — never truncated — with
  `rejected_oversize` counter and `llm.payload.reject_reason=oversize`.
- Queue saturation drops with `dropped_queue_full`; if the request span is
  still recording its status becomes `failed` with an explicit reject reason.
  Otherwise the trace may retain `pending`; the Prometheus drop counter and
  reader result remain authoritative.
- Process restart or S3 outage can lose queued-but-unuploaded payloads. This
  is honest and accepted: no durable failure manifest is claimed while S3 is
  down, and no local spool exists (nothing to expire under the retention
  contract). A lost payload shows as `pending` in the trace and `404` at the
  reader.
- Write-side outcomes have bounded-cardinality Prometheus counters in the
  existing LiteLLM registry (`queued`, `uploaded`, `failed`, `expired`,
  `retries`, and admission rejections/drops), plus safe fixed-field log lines.
  No object refs or payload text are metric labels. Reader outcomes remain on
  `/metrics`.
  Cores share these counters within a process, including repeated callback
  construction and tool-adapter use; duplicate registration cannot silently
  disable the counters. Disabled native callbacks create no payload references.

## Redaction limits (honest)

Redacted before upload, at any nesting depth: fields named like
authorization/API key/password/secret access key/client secret/token/cookie/
signature/credential. JSON-encoded tool arguments/results are parsed and
redacted structurally, including leading whitespace, nested encoding and all
admitted sizes. Recognizable credential assignments in partial JSON from
failed streams are also scrubbed. Ordinary JSON formatting is retained when
redaction makes no change. Header and ordinary string scrubbing covers Basic and
Bearer authorization, API key/cookie headers, `sk-…`, AWS access key ids, and
inline secret field assignments. Ordinary prompt/response/tool content is
preserved verbatim up to the configured size limit. Deep, over-budget, or
unsupported structures are explicitly rejected with a counter; none are
replaced by placeholders.

Not detected: secrets embedded in free prose that match no field name or
pattern above (e.g. "my password is hunter2" typed into a prompt). This is a
deliberate trade-off: aggressive prose redaction would destroy the ordinary
content this bucket exists to preserve. Provider `api_key` kwargs are never
part of the captured schema at all.

## Integration contract: staged vs active

| Artifact | Where | State |
| --- | --- | --- |
| Reader workload, ESOs, Service, NetworkPolicy | `base/` | active via the registered overlay |
| Writer proxy, ESO, Ingress, Cilium policy | `writer/` | active via the registered overlay |
| Reader LAN Ingress + `fromEntities` Cilium policy | `overlays/management/` | active via the registered overlay |
| Writer ExternalSecret `garage-key-payloads`, ConfigMaps `litellm-payload-callback` (code) and `litellm-payload-capture-config` (env, capture **disabled**) | `staged/litellm-integration/` | applied as namespace-local **artifacts** in `litellm`; they create no behavior on their own |
| LiteLLM deployment patch + `litellm_settings.callbacks` snippet | `staged/litellm-integration/` | **manual only** (gate G5); never part of the registered render; VFO-15 owns the active LiteLLM |
| Tailscale Ingress | `staged/ingress/` | **staged** pending the verified ACL/DNS gate; no new tailnet grants |
| Grafana span links (VFO-75), Hermes VM adoption (VFO-74) | other components | untouched by this component |

## Secrets (1Password, via External Secrets)

| Item | Fields | Consumed by |
| --- | --- | --- |
| `garage-key-payloads` (from PR41) | username/password | writer, via namespace-local Secret in `litellm` |
| `garage-key-payloads-reader` (from PR41) | username/password | reader, via namespace-local Secret in `llm-payloads` |
| `garage-key-hermes-tool-payloads` (**new**) | username/password | Hermes tool writer: bootstrap verification in `garage` and direct protected handoff from 1Password to the canary process (write-only key) |
| `llm-payload-reader-auth` (**new**) | password → reader bearer token | reader; operator-generated long random value |

No secret values in Git. The reader token is the only human-facing credential;
browsers never see S3 keys.

## Validation performed (source-only; no live lab touched)

Offline, from the repository root:

```sh
python3 -m unittest discover -s k8s/apps/workloads/llm-payloads/tests -v
python3 k8s/apps/platform/garage/tests/check-garage.py
```

Offline tests cover redaction (including JSON-encoded tool values and nested
credential variants), explicit depth/size rejection, schema and correlation,
queue bytes and retry age, actual body-free capture-event correlation,
real loopback HTTP malformed/slow-client behavior,
trickling S3 responses, shared counter export and native preparation shutdown,
secure cookies, redirect rejection, expiry/skew/integrity — including the
restored/backdated earlier-cutoff regression (410 before serving with status
headers) — the browser login/return path (302/303 round trip, no token in
URLs, no open redirect, API 401 preserved), the staged LiteLLM activation
render, the registered management render (per-resource namespaces, capture
disabled, no LiteLLM workload changes), the LAN ingress/policy contracts and
the Hermes writer allowlist proxy contract. The optional runtime proof below
runs LiteLLM's actual callback hooks against a local provider; it does not
start a Kubernetes proxy or contact a live cluster.

Pinned LiteLLM 1.115.1 runtime proof (local disposable packages, mock provider,
in-memory OTel span exporter):

```sh
python3 -m pip install --target /tmp/litellm-test \
  'litellm==1.115.1' 'opentelemetry-sdk==1.45.2' 'prometheus-client>=0.21,<1'
PYTHONPATH=/tmp/litellm-test KUSTOMIZE_BINARY=/path/to/kustomize \
  python3 -m unittest discover -s k8s/apps/workloads/llm-payloads/tests -v
```

This exercises actual sync, async, assembled streaming, and failure callbacks,
retains LiteLLM's Prometheus logger beside the payload logger, checks one
payload per success or failed attempt, checks exported ref/status and W3C IDs, and proves
no-context fallback traces remain searchable by LiteLLM trace ID. Large
callback admission under a stalled uploader is tested without blocking the
asyncio event loop.

Disposable Garage v2.6.0 integration (loopback only, fake credentials,
synthetic content; `GARAGE_BINARY` = pinned v2.6.0 binary):

```sh
GARAGE_BINARY=/absolute/path/to/garage python3 k8s/apps/workloads/llm-payloads/tests/integration-garage-payloads.py
```

Proven against real Garage S3: writer upload with opaque key + integrity
metadata, 400 KB prompt round-trip, credential header/field redaction, tool
correlation, reader 200/401/400/404/410, expiry enforced while bytes still
exist, forged capture-time and integrity-mismatch rejection, reader key write
and cross-bucket denial.

Manifests render with kustomize v5 (`kustomize build` on
`overlays/management`, `staged/litellm-integration` and the garage overlay).

**Not proven here** (no live Kubernetes/Argo/Garage/TrueNAS access): mounted
proxy startup, live ESO sync, live network policies/ingress, production
throughput, elapsed seven-day physical lifecycle deletion (distinguished
from lifecycle-config acceptance, which PR41 tested), live DNS/certificate
issuance for the two registered hostnames, and live end-to-end writer
reachability through the proxy (operator-verified). GitGuardian passed on the
original draft; hosted checks must also pass on any subsequent push.

## Activation gates (registered; live verification still gated)

- G1: PR41 Garage is deployed and its gates G1–G6 passed; `llm-payloads`
  bucket and the key identities (including `hermes-tool-payloads`,
  write-only) exist.
- G2: 1Password items above exist (the Hermes item and native key are
  provisioned by the operator); namespace-local ExternalSecrets report
  `Ready` in `litellm` and `llm-payloads`.
- G3 (access decision resolved 2026-12-04; live checks open): the LAN paths
  are composed and registered. Verify DNS resolution (private), certificate
  issuance, Cilium ingress source identity, forced-HTTPS behavior and WAN
  denial for `llm-payloads.prod.fondevilla.io` and
  `llm-payload-writer.prod.fondevilla.io`. The Tailscale path stays staged
  until its ACL/DNS/certificate evidence passes; no public reader or writer
  on any path.
- G4: after apply, verify reader `/healthz`, `/metrics`, a real 200/401/410
  probe with a disposable object, Prometheus scraping, NetworkPolicy and
  Cilium policy denials (including `/metrics` unreachable via the ingress),
  and the writer proxy allowlist (PUT accepted, GET/DELETE/query/multipart
  rejected, SigV4 preserved end to end against Garage).
- G5: enable writer capture only after the coordinated synthetic + real
  admission verification with VFO-15: merge the staged LiteLLM activation
  (deployment patch + `litellm_settings.callbacks` snippet) manually, flip
  `LLM_PAYLOAD_CAPTURE_ENABLED` (or set it on the deployment), restart
  LiteLLM via reloader, then repeat the already-proven local
  sync/async/stream/failure contract in the mounted proxy and verify
  Garage-stall tolerance with a controlled request. The local pinned-runtime
  proof does not replace this live gate.
- G6: monitor that Garage lifecycle physically deletes objects within a
  bounded lag of 7 days; confirm no snapshot/backup path retains expired
  payloads (PR41 G5 evidence).
- G7: VFO-75 wires the Grafana span link (canonical hostname above) and
  VFO-74 adopts the tool-capture contract with the protected key handoff.

## Rollback

Coordinate capture shutdown with VFO-15 and VFO-74 first. Remove or disable
the callback on those consumers, then remove the registered LAN Ingresses and
writer proxy from the component overlay and let Argo reconcile. Verify the
private hostnames no longer serve payload routes. The management ApplicationSet
uses `applicationsSync: create-update` and `preserveResourcesOnDeletion: true`;
removing the discovery entry alone can leave the Application and workloads
running. Existing objects continue to age out under the Garage lifecycle rule.
