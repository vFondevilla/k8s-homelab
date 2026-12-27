# VFO-112 · LiteLLM upgrade rehearsal

**The v1.115.1 gateway upgrade proceeds with a known privacy failure.**
The [VFO-112](https://linear.app/vfondevilla/issue/VFO-112) rehearsal on 2026-12-27
found investigation content in free-text provider errors on both routes.
The gateway stored the echoed content in PostgreSQL and its container log.
The risk was accepted for the image upgrade. The restricted key and real
investigation traffic remain outside this change. An opted-out key alone
would expose incident data. Keep the payload-capturing canary out of this test.

## Reproduce locally

Use Linux Docker on `/var/run/docker.sock`, Python 3.10+ and PyYAML.
Run from the repository root. Add `--sudo` to each Python command if Docker needs
passwordless `sudo -n`. The two commands are independent.

```sh
lab=k8s/apps/workloads/litellm/tests/rehearsal
python3 "$lab/run.py" --contracts
python3 "$lab/run.py"
```

The second command exits **2** after a verified rollback if the stock build leaks.
An assertion or process failure means the run is incomplete or a check failed.
The experimental guard runs separately. Its result cannot turn a stock
privacy failure into a pass.

[run.py](run.py) pins the old image, candidate and PostgreSQL 18.4 Alpine by OCI
index digest. The tested unified image was
`ghcr.io/berriai/litellm:v1.115.1@sha256:77a5829661ef3bcf03ba661ce9e59668ceaab6e1d1dc6dc52b14811209c43110`
on linux/amd64. Docker needs registry access for uncached images. PostgreSQL
uses tmpfs for data and backups. Each gateway shares the database's loopback-only
network namespace. No ports are published. The runner creates
dummy credentials and a fresh OAuth volume, then removes the containers,
local container logs and volume. Never supply real keys or telemetry.

[traffic.py](traffic.py) sends requests to the real proxy. A temporary copy of
the [gateway configuration](../../base/configmap.yaml) keeps prompt storage on,
restricts callbacks to native Prometheus, replaces upstreams with two loopback
OpenAI fixtures and disables retries and fallbacks. The fixtures check the
destination, model and number of attempts. The privacy run never loads the
trace or payload callbacks.

## What reached storage

The old proxy issued both virtual keys and a separate metrics key. Both
inference keys had exactly the two local models. Only the investigation key
had `metadata.store_prompts_in_spend_logs: false`. Each phase checked the
authenticated `GET /key/info` and `/v1/models` responses. Each candidate
pass used fresh markers for each key and route. The final run verified 74
spend rows across four phases, including both unlisted-model probes.

| Observation | Investigation key | Ordinary control |
| --- | --- | --- |
| v1.96.2 before and after rollback | Stored request and answer markers | Stored request and answer markers |
| v1.115.1 tool call, result, follow-up, complete stream and interrupted stream | Empty messages, proxy request and response. No marker in those spend rows | Stored the sent history and returned content |
| HTTP 400 echo of a structured `messages` object | No marker in the spend row. Gateway output contained the echo | Stored request markers |
| HTTP 400 echo of a tool result in free text | **Marker in `metadata.error_information.error_message` and gateway output** | Stored request and error markers |
| Experimental guard on the same image | No new marker in the database dump, metrics or either container log | Retained request, response and free-text error markers |

The [upstream sanitizer](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/proxy/spend_tracking/spend_tracking_utils.py#L1173-L1227)
recognizes structured keys and validation strings. A provider can quote an
excerpt without that structure. The comparison scans all spend columns, the
logical data dump and process logs after the proxy stops. Existing rows survive
migration. The extra pass checks its own new markers, leaving earlier evidence intact.

The [experimental trigger](error_metadata.sql) removes error text and
tracebacks on writes for keys whose database metadata opts out. The experiment
also sets `LITELLM_LOG=CRITICAL` on the proxy. **Keep both changes in the lab.**
The trigger depends on LiteLLM internals and the key still existing at flush
time. SQL parameters can already have reached the database. The higher log
threshold hides diagnostics for every client. Prefer a verified fix that
removes untrusted error text before persistence and bounds process output.
Retest both error shapes and disconnects before enabling real investigations.

## Routing, permissions and accounting

- The Flash alias reached `halogen-qwen3.8-flash-next`. The FP8 alias reached
  `qwen4-35b-a3b-fp8`. Requests made exactly one upstream call each. Follow-ups
  that supplied contradictory client metadata left both key policies intact.
- Each candidate pass checked 28 routed requests, seven per key per model.
  The proxy call ID matched one spend row per request with the correct key
  hash, route, timestamps, status, spend and token counts. Completed calls
  counted 17 input and 6 output tokens. These local models have no price
  configured. Zero spend does not establish billing accuracy.
- A client closed the stream after the first content chunk while the provider
  withheld completion. LiteLLM recorded `status=success` with error code **499**.
  Check the code when counting disconnects. Treat failure and partial-stream
  token counts as estimates. The separate unlisted-model probe returned 403
  with no provider call or response call ID. Its failure row had zero tokens
  and the investigation key hash.
- Anonymous requests to both metrics paths returned 401. The migrated
  `allowed_routes: ["/metrics"]` key got 200 with Prometheus output, following
  a same-origin 307 from `/metrics` to `/metrics/`. Both inference and key
  listing returned explicit route-denied 403s for this key. Request, failure,
  token, latency and time-to-first-token samples populated on both models.

## Migration and rollback

Both images started with the deployment's arguments, two CPUs, 2 GiB and
UID/GID 1000 with all capabilities dropped. The unified image defaults to
65532. The proxy ran with a read-only config, unwritable `/app` and
`/app/.cache`, and writable `/tmp`. A group-writable volume at
`/var/lib/litellm/chatgpt` retained a dummy `auth.json` through each restart.
The process could read and atomically replace it.

1. Boot v1.96.2 using a non-superuser database owner. Verify 141 migrations,
   three keys and eight spend rows. Stop the proxy and take a custom-format
   `pg_dump` with writes quiesced.
2. Start the unified proxy on the same database with the same master and salt.
   Startup brought the total to 286 migrations with no unresolved failures.
   Both candidate starts matched the image's migration list. All 11 request-log
   indexes became valid. Some build concurrently after readiness.
3. Stop the candidate. Restore the dump with `pg_restore --exit-on-error`
   into a clean database. Verify the original migration list and all eight
   original rows, then start the old image against that database. Reuse the
   keys, verify eight further rows and confirm the old logging behavior.
   **Disable investigations on rollback.** A restore loses post-backup writes.
   Keep the old image away from the upgraded schema.

The management overlay's single replica uses `Recreate` to release the RWO
OAuth volume first. Expect an outage. The PostgreSQL 18.4 run measured 17.0 s
from stop through backup, migration and readiness, and 18.8 s through restore
and old-image readiness. An earlier PostgreSQL 16 run measured 18.1 s and
19.7 s respectively. Cached images and eight initial rows make these timings
illustrative. Allow for draining, image pulls, scheduling, PVC reattachment,
database size, locks, storage latency and probe intervals. Verify a fresh
backup, available space, database version and recovery target before rollout.

## Callback compatibility and coverage

The deployed trace canary has no key database and writes payloads to Garage.
Keep investigations off it. The `--contracts` command mounts the repository
callbacks read-only and tests them in separate network-disabled containers.
The gateway suites default to 1.115.1. Application instrumentation retains
its own 1.96.2 pin outside this runner.

- The original callback failed all 15 tests against the candidate. OpenTelemetry
  1.45.2 makes `BatchSpanProcessor.span_exporter` read-only. The updated
  [callback](../../canary/litellm_canary_otel.py)
  wraps the HTTP exporter before constructing the processor. This preserves the
  allowlist, fixed destination and W3C propagation in the loopback tests.
- The original adapter missed a second failed stream attempt. The updated
  [adapter](../../../llm-payloads/staged/litellm-integration/llm_payload_capture.py)
  opts into `logs_every_failed_attempt`. The fixture now calls `pre_call` on each
  attempt so the SDK can distinguish retries from paired callbacks.
- A separate offline boot check used the rendered canary command, log filter
  and callback mounts with dummy credentials, capture disabled and loopback
  destinations. Readiness returned 200. No inference was sent to the canary.

### Observed test results

| Scope | Passed | Skipped |
| --- | ---: | ---: |
| Updated callback and payload runtime tests on v1.96.2 | 23 | 0 |
| Same two suites on v1.115.1 | 23 | 0 |
| Candidate payload contract tests | 47 | 0 |
| Candidate LiteLLM application instrumentation, telemetry and trace delivery | 25 | 0 |
| LiteLLM and payload manifest tests including rendered overlays | 45 | 0 |
| Separate application environment with v1.96.2 and the application's pinned dependencies | 25 | 0 |

An initial attempt to run application instrumentation inside the old proxy
image failed because its OpenTelemetry 1.28 lacks the newer HTTP transport.
The separate application check used Python 3.12, LiteLLM 1.96.2 and
[the application requirements](../../../app-instrumentation/requirements.txt).
The three focused suites were `test_litellm_runtime.py`, `test_app_telemetry.py`
and `test_trace_delivery.py`, with `LLM_PAYLOAD_ADAPTER_PATH` pointing to the
repository adapter. The application environment and pins remain unchanged.

To repeat the manifest checks, put Kustomize v5 and Helm v3 on PATH. Check for
skips when the tools or charts are missing. Remove generated chart caches
after validation.

```sh
python3 -m unittest discover -s k8s/apps/workloads/litellm/tests -p test_canary_manifests.py -v
python3 -m unittest discover -s k8s/apps/workloads/llm-payloads/tests -p test_manifests.py -v
```

**Outside this rehearsal** were live endpoints and data, real inference hosts,
actual OAuth exchange and PVC attachment, Ingress, ServiceMonitor discovery,
production-scale migrations, other architectures, the trace canary, external
OTLP and Garage delivery, and Hermes-specific tests. Repeat synthetic privacy
checks on approved destinations and inspect all logging paths before using
any real investigation data.
