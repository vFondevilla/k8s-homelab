# Management OpenTelemetry rollout

The management canary sends one metric, one log and one trace through
`alloy-otlp-gateway.alloy.svc:4318`. Grafana queries Prometheus, Loki and Tempo
using its existing authenticated LAN ingress. The gateway admits the named
canary from this namespace. Its Service exposes the management intake and
scrape ports, plus the [codex-agent LAN metrics route](../observability-ingress/RUNBOOK.md#codex-agent-lan-metrics). Fleet intake and the dedicated Grafana Tailscale ingress are staged.

## Live evidence, December 5–6, 2026 UTC

| Check | Result |
| --- | --- |
| iSCSI handoff | A 1 GiB disposable claim was written on `worker01` and mounted read-only on cordoned `node07`. Both file checksums matched. The 256 fsyncs measured 4.899 ms median and 16.325 ms p99. Bulk write throughput was 43.35 MiB/s. The storage Jobs are retired. |
| Prometheus | Copied 17 immutable blocks, stopped the original writer, then compared the entire TSDB and WAL by SHA-256 before publishing the destination. The single writer mounts `iscsi-db-prometheus-kube-prometheus-stack-prometheus-0`, a 200 GiB iSCSI claim. The six-day historical `count(up)` returned 43 before and after the migration. |
| Capacity | The preflight observed 7.69 GB of logical data over about 10.5 days, 149k series and 5.45k samples/s. At this volume a 30-day projection is about 22 GB. The 130 GB retention cap leaves headroom on the 200 GiB claim. Alert rules watch size-triggered deletion and less than 30% free space. Re-measure when onboarding senders. |
| Garage | All eight ESO items synced from the Lab vault. The bootstrap verified scoped S3 credentials, bucket grants and the seven-day payload lifecycle. Garage holds Loki chunks and Tempo blocks on its 10 GiB metadata and 100 GiB data claims. Full LLM payload capture remains staged. |
| Loki | `loki-0` serves new logs using `garage-wal-loki-0` and the Garage `loki-chunks` bucket. The old `storage-loki-0` claim remains bound, with its StatefulSet owner reference removed. Historical MinIO datasets are reserved for a separate restore. Loki retention is 336 hours. |
| Correlation | At 23:54:31 UTC on December 5, Grafana returned `lab_otel_canary` with value `1796514871`, the Loki log carrying the matching span and trace IDs, and the Tempo span named `otel-core-canary`. Trace ID `8ae9694252705b26cb31f302e8bd660e` was also retrievable using Tempo's blocks-only query after a flush to Garage. Tempo retention is 168 hours. |
| Access | LAN HTTPS returned 401 for anonymous datasource access and 200 with an authenticated Grafana account. The dedicated Tailscale ingress is pending the tailnet tag policy. Fleet ingestion and a WAN reachability check remain separate. |

The old Prometheus NFS claim and its Retain PV `prometheus-pv` remain bound for
recovery. Grafana's existing volume and manually configured Loki datasource UID
remain available. The new `Loki (Garage)` and `Tempo` sources use stable UIDs
`loki` and `tempo`. Elapsed retention and storage failure recovery need longer
observation. The TrueNAS snapshot and replication exclusions for both Garage
volumes must be reconfirmed before enabling LLM payload capture.

## Repeat the canary

The CronJob is suspended. To send a fresh flow on demand, use a unique Job
name and read its trace ID and Unix timestamp from the completed pod.

```sh
namespace=observability-preflight
run=otel-canary-$(date -u +%s)
kubectl -n "$namespace" create job "$run" --from=cronjob/otel-core-canary
kubectl -n "$namespace" wait --for=condition=complete "job/$run" --timeout=120s
kubectl -n "$namespace" logs "job/$run"
```

Open Explore on Grafana with the canary's time range. Query
`lab_otel_canary{service_name="otel-core-canary",k8s_cluster_name="management"}`
in Prometheus. Filter `{service_name="otel-core-canary",k8s_cluster_name="management"}`
by the printed trace ID in Loki. Paste that ID into Tempo's trace-ID query.

## Operational handoff

The replacement Slack webhook belongs in the Lab item `Alertmanager Slack Webhook`,
field `webhook_url`. The current Alertmanager keeps the operator's existing
config Secret. Its live metadata protects it from pruning during this handoff.
Once the replacement is stored, apply the staged ExternalSecret, verify its
Ready condition and validate its config with amtool. Then apply the staged
`cutover-values.yaml` setting and verify delivery. Revoke the exposed webhook
at Slack and retire the old Secret after confirming the receiver transition.

The `jobs.yaml` storage worksheet is outside the active Kustomization. Its
node07 reader was approved for a single isolated run. Future preflights need
a new empty claim and a pair of suitable nodes. The current canary uses no PVC
and follows normal scheduling.
