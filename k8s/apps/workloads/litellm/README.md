# LiteLLM

LiteLLM provides an OpenAI-compatible AI gateway and stores its runtime state in
a CloudNativePG PostgreSQL database.

The gateway and trace canary use the same digest of the unified
`ghcr.io/berriai/litellm:v1.115.1` image. The gateway still stores prompts
and responses by default. **Keep real investigations off both services.**
The [isolated upgrade rehearsal](tests/rehearsal/README.md) found that even
with a per-key opt-out, provider errors can put tool results into spend
metadata and process logs. The canary also captures payloads in Garage.
The image upgrade leaves key provisioning and investigation access separate.

## Structure

The `base/` directory contains the namespace, LiteLLM configuration with
authenticated metrics, External Secrets, Deployment, Service, and Ingress.

The `overlays/management/` directory adds a single-instance CloudNativePG
database, a dedicated ChatGPT OAuth token volume, and Prometheus scraping with
a dedicated credential. Both persistent volumes use the `truenas-iscsi` StorageClass.

The database requests one expandable 10 Gi volume. ChatGPT OAuth requests a
separate 1 Gi volume mounted at `/var/lib/litellm/chatgpt`. The StorageClass
uses the `Retain` reclaim policy, but that does not replace backups.

## ChatGPT subscription OAuth

The proxy exposes the documented `chatgpt/*` models. The first request starts
the ChatGPT device-code flow and prints the verification URL and code in the
LiteLLM logs. Tokens and refreshed credentials are stored in
`auth.json` on the dedicated PVC.

Keep the LiteLLM Deployment at one replica. LiteLLM uses one process-wide
ChatGPT token directory and auth file, so this configuration supports one
ChatGPT subscription account.

The overlay sets `strategy: Recreate` because the OAuth PVC is ReadWriteOnce
on `truenas-iscsi`. The default rolling update starts the replacement before
stopping the current pod. If the replacement lands on another node, it cannot
attach the disk and stays in `ContainerCreating` while the old pod keeps
running. Recreate releases the volume first. Each config or image rollout is
a short outage.

## Database upgrade and recovery

The v1.96.2 to v1.115.1 upgrade runs Prisma migrations at startup. The
[rehearsal](tests/rehearsal/README.md#migration-and-rollback) went from 141
to 286 completed migrations on PostgreSQL 18.4. Allow time for concurrent
index builds after the gateway becomes ready. Both deployments override
the image's UID 65532 with UID/GID 1000. Check that the OAuth mount and
`auth.json` remain accessible without printing their contents.

Before syncing, verify database health, free space and a fresh, private
custom-format `pg_dump`. Verify its checksum and process the full archive
with `pg_restore --exit-on-error --file=/dev/null`. A copy on the database
volume protects only against logical upgrade failures. Keep it private
because it includes credentials and historical spend data. Account for
any writes after the dump snapshot when deciding whether to restore.

If recovery is necessary, stop gateway writes and keep the gateway at
zero replicas through GitOps. Preserve the upgraded database for recovery.
Restore the pre-upgrade dump into a clean database owned by `litellm` with
`pg_restore --exit-on-error`. Verify the original migration history and
the database connection target before bringing back the
[previous image digest](tests/rehearsal/run.py) and matching configuration.
Keep the original master and salt keys and the OAuth PVC. Never start the
old gateway against the upgraded schema. Check readiness, authenticated
metrics and both local routes with synthetic requests after recovery.

## 1Password prerequisites

Create these items before the first Argo CD sync:

- `litellm`: custom fields `master-key` and `salt-key`. Keep `salt-key`
  permanent after LiteLLM writes encrypted data.
- `litellm-database`: login fields `username` and `password`.

Set the database username to `litellm`. External Secrets constructs the
PostgreSQL URI and URL-encodes the password.

Both LiteLLM keys should be long random values beginning with `sk-`.

Metrics additionally need a `litellm-metrics` item with a concealed `api-key`
field in a vault accessible to the `1password` ClusterSecretStore. This must
contain a **LiteLLM-generated virtual key**, not the master key or an arbitrary
random string. Follow the provisioning procedure below. Its own ExternalSecret
creates `litellm/litellm-metrics`; a missing item cannot prevent
`litellm-secrets` from refreshing or become a missing Deployment dependency.

## Prometheus metrics

The base ConfigMap enables the following metrics settings on v1.115.1.

```yaml
litellm_settings:
  callbacks: [prometheus]
  service_callback: [prometheus_system]
  prometheus_initialize_budget_metrics: true
  require_auth_for_metrics_endpoint: true
```

Application settings remain in `base/configmap.yaml`. The management overlay
adds the ServiceMonitor and its dedicated ExternalSecret.

The `litellm` ServiceMonitor selects the existing gateway Service in namespace
`litellm`, using named port `http` (4000), path `/metrics`, interval `30s`, and
timeout `10s`. `authorization.credentials` reads `api-key` from the
`litellm-metrics` Secret in the ServiceMonitor's namespace. The credential is
never mounted into LiteLLM and is never the master key. The `/` Ingress also
routes `/metrics`, so authentication must stay enabled.

The existing kube-prometheus-stack 68.4.5 in `prom` renders
`serviceMonitorSelector: {}` and `serviceMonitorNamespaceSelector: {}` because
`serviceMonitorSelectorNilUsesHelmValues` is false. No release label or global
monitoring change is required. The existing `prometheus-stack-crds` Argo
Application owns the ServiceMonitor CRD. It must be installed before syncing
the monitor; `SkipDryRunOnMissingResource` handles dry-run ordering only and
does not install the CRD. Prometheus Operator must be able to read the
ServiceMonitor and its referenced Secret in `litellm`.

LiteLLM mounts its config using `subPath`. The existing Stakater reloader
annotation triggers a rollout on ConfigMap changes. Because the strategy is
`Recreate`, the serving pod stops before the replacement starts; check that
the new pod becomes Ready. Keep one replica for the OAuth PVC/account. v1.115.1 defaults
to one worker and this Deployment does not override `--num_workers`,
`NUM_WORKERS`, or `DEFAULT_NUM_WORKERS_LITELLM_PROXY`. No multiprocess directory
or volume is needed. Before changing worker count, recheck upstream
multiprocess aggregation and cleanup, writable-directory ownership for UID/GID
1000, and completeness across workers; do not share such files across pods.

### Coverage and conditional series

The Grafana dashboard shows scrape health, client and provider traffic,
latency, token usage, and spend. The requested model selector filters
request-level panels. Expand **Metric inventory** to see every LiteLLM sample
name currently being scraped. [Open LiteLLM Gateway](https://grafana.prod.fondevilla.io/d/litellm-gateway/litellm-gateway)

The coverage contract is **all available metrics for currently configured
features**. There are no LiteLLM metric/label inclusion or exclusion filters,
ServiceMonitor metric relabel drops, or sample limits. All exposed counters,
gauges, histogram buckets/sums/counts, and runtime collectors are scraped.
Upstream defaults still determine which labels and series exist; some series
appear only after a corresponding event or database refresh.

| Family | When samples are available |
| --- | --- |
| Proxy requests/failures, deployment attempts, latency and overhead | Requests reaching the relevant LiteLLM callbacks; proxy requests and provider attempts have different semantics. |
| Input/output/total tokens and spend | Provider usage and model pricing must be available. The local OpenAI-compatible model may report usage without known pricing; missing/zero cost is not proof of missing scrapes. |
| Time to first token and per-output-token latency | TTFT requires streaming responses with timing data. Per-output-token latency requires a positive output-token count and timing data. |
| Key, team, user and organization budgets | Corresponding database objects and budgets. Initialization refreshes every five minutes by default, including objects without fresh traffic. Unlimited budgets may report `+Inf`; max-budget/reset series require those fields. |
| Postgres, Redis, cache, queues and other service metrics | `prometheus_system` instruments services actually used. This overlay uses Postgres; Redis and response-cache series need those features and traffic. |
| Fallbacks, cooldowns, guardrails, cache hits, provider quota headers, managed batches/files, MCP and other integrations | Matching configuration and events, or provider response headers. A single local model does not exercise every integration; no new inference features are enabled for metrics. |
| Python/process collectors | Exposed by the default single-process Prometheus registry. Reassess when changing worker/registry configuration. |

Metrics can contain key hashes, aliases, user identifiers and model/provider
labels. Treat endpoint access and Prometheus access accordingly; inspect
family names/counts instead of copying raw exposition into tickets or logs.

The [upgrade rehearsal](tests/rehearsal/README.md#routing-permissions-and-accounting)
checks authentication and core metric families against both images. The
original source review used v1.96.2, including its
[defaults](https://github.com/BerriAI/litellm/blob/v1.96.2/litellm/__init__.py),
[metrics and budget initialization](https://github.com/BerriAI/litellm/blob/v1.96.2/litellm/integrations/prometheus.py),
[service callbacks](https://github.com/BerriAI/litellm/blob/v1.96.2/litellm/_service_logger.py),
[metrics auth middleware](https://github.com/BerriAI/litellm/blob/v1.96.2/litellm/proxy/middleware/prometheus_auth_middleware.py),
[route restrictions](https://github.com/BerriAI/litellm/blob/v1.96.2/litellm/proxy/auth/route_checks.py),
[key type handling](https://github.com/BerriAI/litellm/blob/v1.96.2/litellm/proxy/management_endpoints/key_management_endpoints.py),
and [worker setup](https://github.com/BerriAI/litellm/blob/v1.96.2/litellm/proxy/proxy_cli.py).

### Provision a metrics-only credential

This is a manual live prerequisite, not something Git or External Secrets
creates in the LiteLLM database. Use an authorized operator workstation with
Python 3, `kubectl`, and an authenticated 1Password CLI. Generate the virtual
key using the existing proxy before rollout, or after a fresh deployment is
ready. If the item is absent, metrics discovery/scraping will fail until it is
provisioned. Never disable metrics authentication to work around that failure.

The rehearsal generated a key with `allowed_routes: ["/metrics"]` as a proxy
admin on v1.96.2 and verified it after migration to v1.115.1. The matcher
allows that exact path and paths below it, including `/metrics/` after the
ASGI redirect; there is no need for `/*`, an info/management route group, or a
second slash entry. The restriction applies to all virtual-key roles. Omit
`key_type`: presets such as `read_only` replace `allowed_routes`. An empty
`models` list does not deny inference; route restriction is the boundary here.

In a separate terminal, keep this loopback-only port-forward running:

```sh
kubectl -n litellm port-forward --address 127.0.0.1 service/litellm 4000:4000
```

Run the following in a dedicated Bash shell. Choose the vault exposed through
the ClusterSecretStore. The master key is entered through a hidden prompt,
sent only to the loopback proxy, and never written to disk. The new key is
written to a private temporary 1Password template; no API response or secret
is printed or passed as a command argument. Do not enable tracing/debug logs.

```bash
set +x
set -euo pipefail
umask 077
litellm_metrics_dir="$(mktemp -d)"
export LITELLM_METRICS_DIR="$litellm_metrics_dir"
trap 'rm -rf -- "$litellm_metrics_dir"' EXIT
read -r -p '1Password vault: ' litellm_metrics_vault
op item template get 'API Credential' > "$litellm_metrics_dir/item.json"

python3 - <<'PY'
import getpass
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

opener = build_opener(ProxyHandler({}))
alias = 'prometheus-metrics-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
payload = {'key_alias': alias, 'duration': '90d', 'allowed_routes': ['/metrics']}
master_key = getpass.getpass('LiteLLM master key (hidden): ')
request = Request('http://127.0.0.1:4000/key/generate',
                  data=json.dumps(payload).encode(), method='POST',
                  headers={'Authorization': 'Bearer ' + master_key,
                           'Content-Type': 'application/json'})
try:
    with opener.open(request, timeout=30) as response:
        result = json.load(response)
except HTTPError as exc:
    raise SystemExit(f'Key generation failed: HTTP {exc.code}; response suppressed.')
except URLError:
    raise SystemExit('Key generation failed: connection error; check port-forward.')
key = result.get('key')
if not isinstance(key, str) or not key.startswith('sk-'):
    raise SystemExit('No virtual key returned; response suppressed.')
path = Path(os.environ['LITELLM_METRICS_DIR']) / 'item.json'
item = json.loads(path.read_text())
item['title'] = 'litellm-metrics'
item['fields'] = [field for field in item.get('fields', [])
                  if field.get('label') != 'api-key']
item['fields'].append({'id': 'api-key', 'label': 'api-key',
                       'type': 'CONCEALED', 'value': key})
path.write_text(json.dumps(item))
print(f'Created restricted virtual key {alias}; expires in 90 days.')
PY

op item create --vault "$litellm_metrics_vault" \
  --template "$litellm_metrics_dir/item.json" > /dev/null
rm -rf -- "$litellm_metrics_dir"
trap - EXIT
unset LITELLM_METRICS_DIR
```

Record the non-secret key alias and expiry in the operational record. If the
1Password write fails after key creation, revoke that alias in the LiteLLM
admin UI before retrying. Do not create duplicate items named
`litellm-metrics` in the Connect vault.

For rotation, create a new key with the same route restriction while keeping
the old key valid. Rerun the procedure with these substitutions: use
`op item get litellm-metrics --vault "$litellm_metrics_vault" --format json`
instead of `op item template get` (keep the redirection into `item.json`), and
`op item edit litellm-metrics --vault "$litellm_metrics_vault" --template "$litellm_metrics_dir/item.json" > /dev/null`
instead of `op item create`. Verify the new key below, request External Secrets
refresh, and wait for Prometheus to reload the credential and complete
successful scrapes. Then revoke the **old** alias in LiteLLM and confirm it
gets HTTP 401 on `/metrics`; recheck `up` after revocation. Deleting a
Kubernetes Secret or changing 1Password does not revoke a database key. Rotate
before the 90-day expiry and retain the new key only in 1Password.

### Rollout and authorization verification

These commands are operator checks after an approved rollout, not evidence
that the credential has already been provisioned or the cluster changed:

```sh
kubectl get crd servicemonitors.monitoring.coreos.com
kubectl -n litellm rollout status deployment/litellm --timeout=180s
kubectl -n litellm annotate externalsecret litellm-metrics \
  force-sync="$(date +%s)" --overwrite
kubectl -n litellm wait --for=condition=Ready externalsecret/litellm-metrics --timeout=120s
kubectl -n litellm get externalsecret litellm-metrics \
  -o jsonpath='{.status.refreshTime}{"\n"}'
kubectl -n litellm get servicemonitor litellm
kubectl -n litellm get endpointslice -l kubernetes.io/service-name=litellm
kubectl -n prom get prometheus \
  -o custom-columns=NAME:.metadata.name,MONITORS:.spec.serviceMonitorSelector,NAMESPACES:.spec.serviceMonitorNamespaceSelector
```

For rotation, confirm `refreshTime` advances after the requested refresh;
`Ready=True` alone may still describe the previous successful synchronization.
Do not dump Secret data. An absent CRD or unavailable ClusterSecretStore must
be fixed before scraping can work.

With the port-forward still running, use this non-mutating authorization
probe. It reads the metrics key from a hidden prompt, checks both mount paths,
and reports only statuses. The deliberately invalid inference body prevents
an inference request from succeeding even if route restriction is broken.
An inference/admin HTTP 400 or 422 is **not** a successful permission test:
require the explicit route-denied HTTP 403. No admin write route is invoked.

```sh
python3 - <<'PY'
import getpass
import json
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

opener = build_opener(ProxyHandler({}))
key = getpass.getpass('Metrics virtual key (hidden): ')

def probe(path, token=None, payload=None):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    data = None if payload is None else json.dumps(payload).encode()
    if data is not None:
        headers['Content-Type'] = 'application/json'
    request = Request('http://127.0.0.1:4000' + path, headers=headers, data=data)
    try:
        with opener.open(request, timeout=15) as response:
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()

for path in ('/metrics', '/metrics/'):
    code, _ = probe(path)
    if code != 401:
        raise SystemExit(f'{path}: anonymous access returned HTTP {code}')
    code, body = probe(path, key)
    if code != 200 or b'# HELP ' not in body:
        raise SystemExit(f'{path}: scrape failed, HTTP {code}')
    print(f'{path}: anonymous 401, metrics credential 200')
for path, payload in (
    ('/v1/chat/completions', {'model': 'metrics-permission-probe', 'messages': []}),
    ('/key/list', None),
):
    code, body = probe(path, key, payload)
    if code != 403 or b'Virtual key is not allowed to call this route' not in body:
        raise SystemExit(f'{path}: expected route-denied 403, got HTTP {code}; '
                         'revoke this key and investigate')
    print(f'{path}: route-denied 403')
PY
```

Also confirm anonymous access to both public Ingress paths returns 401, using
`curl --silent --show-error --location --output /dev/null --write-out '%{http_code}\n' https://litellm.apps.fondevilla.io/metrics`
and the same URL with a trailing slash. Never use `curl -v` with credentials.

In Prometheus Targets, locate `serviceMonitor/litellm/litellm/0`, check that
exactly one target per pod on port 4000 is discovered and `UP`, and inspect scrape
errors without copying credentials. A missing target points to discovery,
CRD, selector or Secret-read problems; 401 points to the key/expiry/auth;
timeouts point to routing or application health. Wait at least two 30-second
scrapes, and up to five minutes for budget initialization. With a separate
inference key, send a normal request, a streaming request, and an invalid-model
request that returns 4xx; confirm the corresponding counters/histograms
populate. Check scrape duration stays below the timeout and LiteLLM CPU/memory
remain healthy under normal traffic. No live checks are implied by a successful
local render.

### PromQL checks

Use the target labels added by the ServiceMonitor. Counter samples have the
Prometheus `_total` suffix; latency histograms use seconds. Empty conditional
series are expected until exercised, and rates need multiple scrapes.

```promql
# Scrape health and retained sample count; both sample counts should agree.
up{namespace="litellm", service="litellm", endpoint="http"}
count(up{namespace="litellm", service="litellm", endpoint="http"})
scrape_duration_seconds{namespace="litellm", service="litellm"}
scrape_samples_scraped{namespace="litellm", service="litellm"}
scrape_samples_post_metric_relabeling{namespace="litellm", service="litellm"}

# Inventory every scraped family/sample name without exposing label values.
count by (__name__) ({namespace="litellm", service="litellm"})

# Client requests per second and failures per second by requested model.
sum by (requested_model) (rate(litellm_proxy_total_requests_metric_total{namespace="litellm", service="litellm"}[5m]))
sum by (requested_model) (rate(litellm_proxy_failed_requests_metric_total{namespace="litellm", service="litellm"}[5m]))

# p95 total latency and streaming time to first token in seconds.
histogram_quantile(0.95, sum by (le, requested_model) (rate(litellm_request_total_latency_metric_bucket{namespace="litellm", service="litellm"}[5m])))
histogram_quantile(0.95, sum by (le, requested_model) (rate(litellm_llm_api_time_to_first_token_metric_bucket{namespace="litellm", service="litellm"}[5m])))

# Token throughput and cost over the last hour (requires known pricing).
sum by (requested_model) (rate(litellm_total_tokens_metric_total{namespace="litellm", service="litellm"}[5m]))
sum by (requested_model) (increase(litellm_spend_metric_total{namespace="litellm", service="litellm"}[1h]))

# Budget gauges and system-service activity, when populated.
litellm_remaining_api_key_budget_metric{namespace="litellm", service="litellm"}
sum(rate(litellm_postgres_total_requests_total{namespace="litellm", service="litellm"}[5m]))
```

### Rollback

Revert the metrics settings in `base/configmap.yaml` and remove the
ServiceMonitor and metrics ExternalSecret from the management Kustomization.
Sync the reviewed revert and verify reloader restarts LiteLLM
with the previous config. Leave the database, OAuth PVC, replica count, main
Secret and image version intact. Revoke the dedicated metrics key in LiteLLM
and remove its 1Password item after the scrape is removed. `creationPolicy:
Owner` permits garbage collection of the generated Secret when its
ExternalSecret is deleted; `deletionPolicy: Retain` only retains it when the
upstream value disappears and is not key revocation. For a credential-only
failure, rotate the restricted key instead of opening the endpoint.

## OTel trace canary (VFO-15)

The management overlay runs one isolated LiteLLM replica for opt-in trace acceptance.

### Isolation from production

- The canary Deployment/Service are `litellm-trace-canary` with pod label
  `app.kubernetes.io/name=litellm-trace-canary` (the coordinated identity
  the VFO-73 Garage writer policy also uses). The production Service and
  ServiceMonitor select `app.kubernetes.io/name=litellm` with
  `component=gateway`; the two selector sets are disjoint in both
  directions, and no ServiceMonitor selects the canary Service.
- There is no Ingress for the canary. Its ClusterIP API is reachable only
  through an authenticated temporary port-forward used for acceptance.
- The canary has no database, no `STORE_MODEL_IN_DB` and no salt key: it
  shares no state with production. Production keeps its spend-log storage
  (`store_prompts_in_spend_logs`) and native Prometheus policy unchanged;
  the canary repeats the same native Prometheus settings
  (`require_auth_for_metrics_endpoint`, `prometheus` callback,
  `prometheus_system` service callback) but is not scraped, so it adds no
  metric owner or duplication.
- The canary master key is isolated: ExternalSecret `litellm-trace-canary-
  secrets` reads 1Password item `vfo15-litellm-canary`, property `password`,
  into `LITELLM_MASTER_KEY`. The production `litellm` item and master key
  are never mounted into the canary, and no key material appears in the
  config file or Git.

### Mounts and environment

Exact container mounts (all read-only):

| Mount path | Source |
| --- | --- |
| `/app/config.yaml` | ConfigMap `litellm-trace-canary-config` (`config.yaml` subPath) |
| `/app/canary_log_filter.py` | generated ConfigMap `litellm-trace-canary-otel-callback` |
| `/app/litellm_canary_otel.py` | generated ConfigMap `litellm-trace-canary-otel-callback` |
| `/app/llm_payload_capture.py` | ConfigMap `litellm-payload-callback` (VFO-73, owned elsewhere) |

Environment:

- `LITELLM_MASTER_KEY` from Secret `litellm-trace-canary-secrets`.
- VFO-73 reuse: `envFrom` ConfigMap `litellm-payload-capture-config` plus
  container env `LLM_PAYLOAD_CAPTURE_ENABLED=true` (the shared env
  ConfigMap defaults capture off; only this opt-in canary enables it), and
  `LLM_PAYLOAD_S3_ACCESS_KEY_ID`/`LLM_PAYLOAD_S3_SECRET_ACCESS_KEY` from
  Secret `garage-key-payloads` (the namespaced VFO-73 writer ESO output,
  owned elsewhere and not implemented here).
- Trace path (trace-only, no credential on the path):
  `OTEL_SERVICE_NAME=litellm`, `OTEL_ENVIRONMENT_NAME=homelab`,
  `OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf`,
  `OTEL_EXPORTER_OTLP_ENDPOINT=http://alloy-otlp-gateway.alloy.svc:4318`,
  `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false`,
  `LITELLM_OTEL_INTEGRATION_ENABLE_METRICS=false`,
  `LITELLM_OTEL_INTEGRATION_ENABLE_EVENTS=false`.

The canary config registers `prometheus`,
`litellm_canary_otel.proxy_handler_instance` and
`llm_payload_capture.proxy_handler_instance` (dotted paths resolved against
`/app`, the config directory). The OTel callback subclasses LiteLLM
1.115.1's native OpenTelemetry logger. The image ships OpenTelemetry
SDK/exporter 1.45.2 and semantic conventions 0.66b2. The callback wraps
the HTTP exporter before creating the batch processor because the SDK's
exporter property is read-only. The canary maintains the VFO-15 contract.

- the traced parent follows the real incoming `traceparent` **and**
  `tracestate` (the native path extracts `traceparent` only; both native
  extraction points are overridden);
- no body, event or exception leakage: `NO_CONTENT` capture is pinned, OTel
  log events and OTel metrics are off, exception events, exception
  messages, stack traces, service error strings and content-shaped
  attributes are dropped, and the native per-request dynamic
  destination/credential override hooks stay inert (unimplemented);
- console/gRPC/missing-endpoint export configurations are rejected at
  construction, and an unavailable gateway or payload store degrades
  telemetry only — inference keeps serving (bounded batch queue, finite
  retries, then observable drops);
- status-only logging at normal level; raw request/response data is never
  logged or debug-logged, including on failure paths. Never set
  `DEBUG_OTEL` or LiteLLM debug logging on this workload.

### Trace destination and network policy

Traces go only over in-cluster OTLP/HTTP to the management gateway
receiver (`alloy-otlp-gateway.alloy.svc:4318`, exported at `/v1/traces`).
The staged gateway NetworkPolicy admits only namespace `litellm` pods with
label `app.kubernetes.io/name=litellm-trace-canary` on port 4318 — exact
namespace plus label, no wildcard. The gateway stamps
`k8s.cluster.name=management` on this route.

### Prerequisites and activation

1. 1Password item `vfo15-litellm-canary` with the isolated canary master
   key in property `password` (long random value beginning with `sk-`).
2. The VFO-73 assets referenced above (ConfigMaps `litellm-payload-callback`
   and `litellm-payload-capture-config`, Secret `garage-key-payloads`) must
   exist; the hard references keep activation fail-fast if they disappear.
3. The gateway and canary NetworkPolicies applied (staged with the gateway
   component; the management overlay patches them by index, so keep new
   rules appended).
4. The management overlay runs one isolated replica.

The VFO-73 payload adapter and the namespaced writer ESO are owned by the
payload component and are deliberately not implemented here; the canary
only mounts and reuses them.

### Acceptance

With the canary running, forward its API temporarily and authenticated:

```sh
kubectl -n litellm port-forward --address 127.0.0.1 service/litellm-trace-canary 4000:4000
```

Use the canary master key from a hidden prompt only. Exercise the normal
path (a local model completion), an error path (an invalid model or a
provider failure) and a negative content path (a prompt containing a fake
secret marker), each once with an inbound `traceparent`/`tracestate` and
once without. In Tempo, confirm: the traced parent continues the inbound
context when headers were sent; spans carry
`service.name=litellm` and no prompt/response content,
exception events or error messages; the negative-path marker appears
nowhere. Exporter 2xx is not delivery proof; watch the gateway/Tempo
discard diagnostics as per the telemetry contract.

### Rollback

Set `canary/deployment.yaml` back to `replicas: 0` (or remove `../../canary`
from the management overlay) and sync. Production is unaffected at every
step: no production selector, config, Secret, ServiceMonitor or policy was
changed by this component. Then revoke the canary master key in its own
LiteLLM instance context (the canary database has none — the key lives only
in the canary process memory and the 1Password item) and remove the
`vfo15-litellm-canary` item after the canary is gone. `creationPolicy:
Owner` garbage-collects the generated Secret when the ExternalSecret is
deleted; `deletionPolicy: Retain` only retains it when the upstream value
disappears and is not key revocation. Removing the gateway NetworkPolicy
rules is a separate, reviewed change.

### Supported fields and unknown inference internals

The canary exposes the standard LiteLLM proxy surfaces on port 4000
(chat/completions with the two configured local routes, health endpoints,
authenticated `/metrics`). It does not enable databases, teams, virtual
keys, guardrails, caching, queues, MCP or passthrough endpoints; those
surfaces are untested here and their tracing behavior is unknown. The
callback pins the documented native logging-callback contract of
LiteLLM 1.115.1 (standard logging payload, service hooks, proxy request
span); any future LiteLLM upgrade must re-verify the override anchors —
the module fails fast at import if the native base moves them. Before export, the canary copies only approved operational fields into a new SDK span
and removes events, links, status text and arbitrary span names. The stdout/stderr
filter admits only the payload adapter's fixed JSON event schema, so upstream
error messages cannot reach the collector. The canary's ingress policy permits
operator and VM loopback port-forward access through the Kubernetes API.

## Render

Operate this command from the repository root:

```sh
kustomize build k8s/apps/workloads/litellm/overlays/management
```

The management overlay is already included explicitly in the control-plane
ApplicationSet. Review the rendered resources before the normal LiteLLM
Application sync; this metrics change needs no ApplicationSet discovery
edit. The rendered output includes the isolated canary
(`litellm-trace-canary`); a successful local render implies no live change.

Focused contract tests (no cluster needed):

```sh
python3 -m unittest discover -s k8s/apps/workloads/litellm/tests -v
```

The manifest suite proves production/canary selector disjointness, the
missing canary Ingress, ServiceMonitor exclusion, the ESO shape, the exact
mounts/environment and the gateway policy label coordination; with
`KUSTOMIZE` (and `HELM` for the gateway chart) set it re-proves the same
exclusivity on the rendered overlays. The callback suite requires the
pinned runtime documented in its module docstring and exercises the
traceparent/tracestate parent contract and the normal, error and negative
content paths against loopback fixtures only.
