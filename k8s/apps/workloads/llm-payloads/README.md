# LLM payload capture and private retrieval (VFO-73)

Stores full **redacted** LLM prompts, responses and tool arguments/results as
immutable objects in the dedicated Garage `llm-payloads` bucket for seven
days, reachable from a trace through a private authenticated reader. Traces
(Tempo) keep only opaque references and status. This component is **staged**:
nothing here is registered in the management ApplicationSet and nothing was
deployed.

Owned by [VFO-73](https://linear.app/vfondevilla/issue/VFO-73/observability-store-full-llm-payloads-with-private-retrieval-and-seven)
under the [VFO-12 architecture](https://linear.app/vfondevilla/issue/VFO-12/monitoring-stack-deployment)
and [VFO-15 LLM tracing](https://linear.app/vfondevilla/issue/VFO-15/opentelemetry-for-llms).

## Layout

```text
base/                        reader workload (namespace, ESO, Deployment, Service, NetworkPolicy)
overlays/management/         management role — NOT registered in the ApplicationSet
staged/litellm-integration/  writer callback adapter + namespace-local writer Secret + patches
staged/ingress/              selected LAN + Tailscale ingress — staged, not applied
examples/                    VFO-74 tool-runner capture contract
tests/                       offline contract tests + disposable Garage v2.6.0 integration
```

## LiteLLM v1.96.2 capability findings (checked against pinned upstream source)

The proxy is pinned to `ghcr.io/berriai/litellm-non_root:v1.96.2`.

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
   sets llm.payload.ref / llm.payload.status on the active span
```

- Writer Secret `garage-key-payloads` and reader Secret `garage-key-payloads-reader`
  are namespace-local ExternalSecrets mapped from the 1Password items created
  by the Garage bootstrap (PR41 contract: separate writer/reader/lifecycle
  identities; runtime never receives the lifecycle owner). No cross-namespace
  Secret mounting.
- S3 endpoint `http://garage.garage.svc:3900`, region `us-east-1`, path-style.
- Object keys are `<uuid4hex>.json`: opaque, unique, immutable (never
  overwritten; uuid4 collision is not a practical concern). No identifiers or
  content ever enter metric or Loki index labels; object keys and trace IDs
  stay out of labels by construction.

## Payload schema (version 1)

One JSON object per logical request (success or failure), canonical
serialization (sorted keys, compact separators):

```json
{
  "schema_version": 1,
  "payload_id": "<32 hex, equals the object key stem>",
  "captured_at": "<writer ISO-8601 UTC, informational only>",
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
  `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false`, the pinned
  1.96.2 OTel integration's supported no-content mode. This prevents a
  separate LiteLLM OTel callback from recording prompt/response bodies in
  Tempo while the payload adapter stores the redacted full bodies in Garage.
- Grafana 11.4.1 navigation (VFO-75/PR61): trace → correlated logs →
  authenticated `https://<reader-host>/payloads/<opaque-ref>`. The shared
  `CaptureCore` emits a dedicated body-free JSON `payload_capture` event on
  admission and terminal upload outcome. Fields are `llm.payload.ref`,
  `llm.payload.status`, byte count and validated W3C `trace_id`/`span_id` when
  available. This works for both LiteLLM and PR56 tool capture; span attributes
  do not automatically become log fields. Events go to stdout through a
  private logger without changing application/root logging. The owning
  Kubernetes or host collector must explicitly collect that stream. These
  identifiers remain log fields, never indexed labels. Invalid/missing trace
  context cannot yield a correlated trace link. Reader results remain
  authoritative after outages or callback/span completion races.
- Tool executions outside the proxy (VFO-74) must upload the same schema and
  set the same attributes; see
  [vfo74_tool_capture_example.py](examples/vfo74_tool_capture_example.py).

## Reader API (`base/payload_reader.py`, stdlib-only)

| Route | Auth | Result |
| --- | --- | --- |
| `GET /healthz` | none | liveness |
| `GET /metrics` | none (NetworkPolicy-restricted) | Prometheus counters: served, expired, not_found, denied, malformed, integrity_failure, upstream_error, bytes |
| `GET /login`, `POST /login` | form token | sets `HttpOnly Secure SameSite=Lax` HMAC session cookie (default TTL 900 s) |
| `GET`/`HEAD /payloads/<id>` | bearer token **or** session cookie | see statuses |

Statuses (explicit, never ambiguous): `200 available`, `404 not-found`,
`410 expired`, `401 unauthorized`, `400 malformed-request` (bad id/traversal),
`400 malformed-metadata` (bad schema meta, forged `captured_at`, unparseable
body, id mismatch), `400 integrity-failure`, `502 upstream-unavailable`
(Garage outage or reader key misconfiguration).

Security properties (all covered by tests):

- `<id>` must match `^[0-9a-f]{32}$`; the key is built server-side, so
  traversal, encoded slashes, arbitrary bucket/prefix and path injection are
  structurally impossible. The bucket is fixed by configuration.
- Bearer comparison and session MAC use constant-time comparison. The reader
  key is read-only in Garage; writes and cross-bucket access are denied by
  Garage itself (integration-tested).
- Logs contain fixed safe fields only (`event/outcome/status/id/bytes`); no
  bodies, tokens or raw query strings (real HTTP log-hygiene test). The
  login cookie is `HttpOnly`, `Secure`, and `SameSite=Lax`.
- HTTP handlers and S3 readers have separate bounded worker limits. A wall
  deadline releases the HTTP handler even if DNS or a trickling S3 response
  defeats a socket timeout. Stalled S3 workers retain only their fixed slots;
  subsequent reads fail promptly while health/metrics remain responsive.
  Connections close after one request, including rejected request bodies.
- No anonymous payload access; no public exposure (see ingress gate).

## Expiry and source-time semantics

- The seven-day access cutoff is enforced **server-side in the reader** from
  the object's S3 `Last-Modified`, which Garage (not the writer) sets at
  upload. Client-controlled `captured_at` cannot extend the window; a
  `captured_at` more than 300 s ahead of `Last-Modified` is rejected as forged
  metadata.
- Garage lifecycle (`payload-expiry`, 7-day expiration + 1-day multipart
  abort, owned by PR41 bootstrap with the dedicated lifecycle key) is
  asynchronous and may lag or be restored from snapshots. Access denial at 7
  days does not depend on physical deletion; the integration test proves 410
  while the bytes still exist.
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

## Writer behavior and failure model

Tool runners loading the shared core with `importlib` must set
`module.CORE_ONLY = True` before `spec.loader.exec_module(module)`, then pass an
explicit `CaptureConfig(env=profile_settings)` to `_build_core`. This skips
LiteLLM imports and creation of `proxy_handler_instance` from process-wide
environment settings. It is the supported VFO-74 profile-isolation contract;
normal LiteLLM proxy loading keeps the existing callback entry point.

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

## Secrets (1Password, via External Secrets)

| Item | Fields | Consumed by |
| --- | --- | --- |
| `garage-key-payloads` (from PR41) | username/password | writer, via namespace-local Secret in `litellm` |
| `garage-key-payloads-reader` (from PR41) | username/password | reader, via namespace-local Secret in `llm-payloads` |
| `llm-payload-reader-auth` (**new**) | password → reader bearer token | reader; operator-generated long random value |

No secret values in Git. The reader token is the only human-facing credential;
browsers never see S3 keys.

## Validation performed (source-only; no live lab touched)

Offline, from the repository root:

```sh
python3 -m unittest discover -s k8s/apps/workloads/llm-payloads/tests -v
```

Offline tests cover redaction (including JSON-encoded tool values and nested
credential variants), explicit depth/size rejection, schema and correlation,
queue bytes and retry age, actual body-free capture-event correlation,
real loopback HTTP malformed/slow-client behavior,
trickling S3 responses, shared counter export and native preparation shutdown,
secure cookies, redirect rejection, expiry/skew/integrity, and the staged
LiteLLM activation render. The optional runtime proof below runs LiteLLM's
actual callback hooks against a local provider; it does not start a Kubernetes
proxy or contact a live cluster.

Pinned LiteLLM 1.96.2 runtime proof (local disposable packages, mock provider,
in-memory OTel span exporter):

```sh
python3 -m pip install --target /tmp/litellm-test \
  'litellm==1.96.2' 'opentelemetry-sdk>=1.32,<2' 'prometheus-client>=0.21,<1'
PYTHONPATH=/tmp/litellm-test KUSTOMIZE_BINARY=/path/to/kustomize \
  python3 -m unittest discover -s k8s/apps/workloads/llm-payloads/tests -v
```

This exercises actual sync, async, assembled streaming, and failure callbacks,
retains LiteLLM's Prometheus logger beside the payload logger, checks one
payload per request, checks exported ref/status and W3C IDs, and proves
no-context fallback traces remain searchable by LiteLLM trace ID. Large
callback admission under a stalled uploader is tested without blocking the
asyncio event loop. GitHub-hosted and external checks run when the replacement
draft is opened.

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
`overlays/management` and `staged/litellm-integration`).

**Not proven here** (no live Kubernetes/Argo/Garage/TrueNAS access): mounted
proxy startup, live ESO sync, live network policies/ingress, production
throughput and elapsed seven-day physical lifecycle deletion (distinguished
from lifecycle-config acceptance, which PR41 tested). GitGuardian passed on
the replacement draft; hosted checks must also pass on any subsequent push.

## Activation gates (all must pass; nothing is applied by this PR)

- G1: PR41 Garage is deployed and its gates G1–G6 passed; `llm-payloads`
  bucket and the three key identities exist.
- G2: 1Password items above exist; namespace-local ExternalSecrets report
  `Ready` in `litellm` and `llm-payloads`.
- G3 (**access decision resolved 2026-12-04; live checks open**): authenticated
  HTTPS on **both LAN and Tailscale**, matching Grafana. `staged/ingress/`
  selects both paths. Verify DNS, certificates, Cilium source identity,
  tailnet ACLs and WAN denial before composition. The canonical Grafana
  payload link must work from both networks; no public reader on any path.
- G4: apply `overlays/management` (register in the ApplicationSet in a
  reviewed change), verify reader `/healthz`, `/metrics`, a real 200/401/410
  probe with a disposable object, Prometheus scraping, and NetworkPolicy
  denials. Add the selected ingress only after verifying and composing the
  LAN Cilium source allowance; that source identity is not guessed here.
- G5: merge the staged LiteLLM integration (callback ConfigMap + deployment
  patch + `litellm_settings.callbacks` snippet), restart LiteLLM via reloader,
  then repeat the already-proven local sync/async/stream/failure contract in
  the mounted proxy, and verify Garage-stall tolerance with a controlled
  request. The local pinned-runtime proof does not replace this live gate.
- G6: monitor that Garage lifecycle physically deletes objects within a
  bounded lag of 7 days; confirm no snapshot/backup path retains expired
  payloads (PR41 G5 evidence).
- G7: VFO-75 wires the Grafana span link and VFO-74 adopts the tool-capture
  contract.

## Rollback

Remove the callback entry and mounted file from LiteLLM (capture stops;
inference unaffected), and delete the `llm-payloads` namespace resources.
Existing objects age out via the PR41 lifecycle rule; the reader is stateless.
