# Access and secret runbook (VFO-63)

Never paste secret values into shells with history, issues, logs or
manifests. Keep secret input in the provider UI or a protected pipe; never
print values or hashes. Perform rotations from an operator machine with
`kubectl` configured.

## codex-agent LAN metrics

The management ApplicationSet deploys `overlays/codex-agent-lan`. Cilium terminates
HTTPS for `otel-metrics.prod.fondevilla.io` and routes the exact path
`/v1/metrics` to the write proxy. The proxy authenticates the `codex-agent`
user and forwards metrics to its dedicated Alloy receiver on port 4348.
Prometheus stores the authoritative `host_name="codex-agent"` label.

1. Before merging, prepare the **Lab / Codex Agent OTLP Metrics** 1Password
   item. Store a generated password in `password`. Run
   `htpasswd -nBC 10 codex-agent` interactively with that password and store its complete
   one-line bcrypt output in `htpasswd`. External Secrets reads only the hash
   field into `observability-ingress/telemetry-proxy-auth`. Keep the plaintext
   and the Basic header in the private T3 service environment.
2. After Argo syncs the gateway and ingress, check the following resources.
   From `codex-agent`, resolve the new hostname to the Cilium LAN VIP
   (currently `10.253.0.131`). ExternalDNS watches the Ingress host.
   An explicit private DNS record may be needed on resolvers with a local
   wildcard override. Verify HTTPS certificate trust and confirm that the VIP
   has no WAN port-forward. This host uses the management LAN and KubeVirt
   pod network. The proxy accepts the rightmost peer appended by Cilium on
   those networks, with Envoy configured for zero trusted forwarded hops.
   Recheck that setting when changing the ingress topology.

   ```sh
   ns=observability-ingress
   kubectl -n "$ns" get externalsecret telemetry-proxy-auth
   kubectl -n "$ns" rollout status deployment/telemetry-proxy
   kubectl -n "$ns" get ingress otlp-metrics-lan
   kubectl -n "$ns" get certificate otel-metrics-lan-tls
   curl -sS -o /dev/null -w '%{http_code}\n' -X POST https://otel-metrics.prod.fondevilla.io/v1/metrics
   ```

   The unauthenticated POST from the VM should return 401. A 403 warrants
   checking the source network and the Cilium ingress configuration.
3. Configure the **T3 server process** on `codex-agent` with these
   signal-specific variables. Inject the header from the service's secret
   store. Its value has the form `Authorization=Basic%20<base64>`, where
   `<base64>` encodes `codex-agent:password` as one line.

   ```text
   OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=https://otel-metrics.prod.fondevilla.io/v1/metrics
   OTEL_EXPORTER_OTLP_METRICS_PROTOCOL=http/protobuf
   OTEL_EXPORTER_OTLP_METRICS_HEADERS=<secret-backed header>
   ```

   A pre-existing `T3CODE_OTLP_METRICS_URL` takes precedence over the standard
   endpoint. Use one configuration source. Restart the server when idle and
   run a turn. In Grafana Explore, query Prometheus for a fresh sample:

   ```promql
   {service_name="t3code-server",host_name="codex-agent"}
   ```

   Check the sample timestamp against the run and confirm the series has no
   `k8s_cluster_name` label. The gateway rejects stale data by dropping
   datapoints over five minutes old; a successful HTTP response alone
   cannot establish delivery. T3 exporter settings apply to new activity.
4. For rotation update the vault password and hash together, reconcile the
   ExternalSecret, refresh the T3 service credential and repeat the query.
   To roll back, disable the sender, revert this change and verify the
   management canary. The ApplicationSet uses `create-update` and preserves
   resources when applications are removed. During a cluster rollback also
   retire the LAN Ingress and the LAN Argo Application and its owned proxy
   resources deliberately. Retain the shared Alloy gateway.

## Hermes agent LAN traces (VFO-15)

The same `overlays/codex-agent-lan` Application routes the exact path
`POST /v1/traces` on `otel-metrics.prod.fondevilla.io` to the write proxy.
The proxy authenticates the dedicated `hermes` user against its own
htpasswd file and forwards traces to the Alloy gateway's dedicated
traces-only receiver on port `4358`. The gateway forces
`host.name=hermes-agent`, `service.name=hermes-agent` and
`deployment.environment.name=homelab`, and removes all `k8s.*` keys, so the
VM cannot spoof a cluster identity. The codex-agent metrics route and port
`4348` are unchanged; no metric or log pipeline is added for Hermes.

1. Before merging, prepare the **Lab / `hermes-otlp-writer`** 1Password
   item. Store the complete one-line bcrypt output of
   `htpasswd -nBC 10 hermes` (interactive prompt for the generated
   password) in property `htpasswd`. The item carries no plaintext password
   field; keep the plaintext and the Basic header only in the Hermes
   service's private secret store. External Secrets reads only the hash
   into `observability-ingress/hermes-otlp-writer-auth`, which the proxy
   mounts at `/etc/telemetry/hermes-auth/htpasswd`.
2. After Argo syncs, verify the route and authentication from the Hermes
   VM (management LAN or KubeVirt masquerade range):

    ```sh
    ns=observability-ingress
    kubectl -n "$ns" get externalsecret hermes-otlp-writer-auth
    kubectl -n "$ns" rollout status deployment/telemetry-proxy
    kubectl -n "$ns" get ingress otlp-metrics-lan
    curl -sS -o /dev/null -w '%{http_code}\n' -X POST https://otel-metrics.prod.fondevilla.io/v1/traces
    ```

    The unauthenticated POST returns 401; a 403 warrants checking the
    source network and Cilium ingress configuration as for the metrics
    route. A wrong-credential POST must also return 401 even while the
    source is rate-limited: authentication finishes on the front listener
    before rate accounting, and failed passwords never consume the quota.
3. Configure the **Hermes agent exporter** with signal-specific variables.
   Inject the header from the service's secret store; its value has the
   form `Authorization=Basic%20<base64>`, where `<base64>` encodes
   `hermes:password` as one line.

    ```text
    OTEL_TRACES_EXPORTER=otlp
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://otel-metrics.prod.fondevilla.io/v1/traces
    OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf
    OTEL_EXPORTER_OTLP_TRACES_HEADERS=<secret-backed header>
    OTEL_SERVICE_NAME=hermes-agent
    ```

    Do not enable OTLP metrics or logs from this sender: the Hermes
    receiver connects the traces pipeline only, and the VM's existing
    native metric/log owners must not be duplicated through OTLP. The
    sender enforces the contract's five-minute freshness bound and bounded
    in-memory replay; a successful HTTP response alone cannot establish
    delivery. In Grafana Explore (Tempo), confirm a fresh trace with
    `service.name=hermes-agent` and `host.name=hermes-agent` and no
    `k8s_cluster_name` label.
4. For rotation update the vault hash, force-sync the ExternalSecret, let
   the reloader restart the proxy, and refresh the Hermes credential. To
   roll back, disable the Hermes sender, revert this change (or remove the
   `/v1/traces` Ingress path, the proxy traces locations and the `4358`
   receiver/policy rules together) and verify the codex-agent metrics route
   still works. Retain the shared Alloy gateway.

## 1. Rotate the Alertmanager Slack webhook

The webhook previously committed in Git is compromised until revoked.

1. In the Slack app administration page, revoke/delete the previously
   committed webhook through the approved path. Removing the value from
   Git does not revoke it; this runbook does not claim it has been
   revoked.
2. Create the replacement Slack webhook and enter it directly into the
   1Password item `Alertmanager Slack Webhook`, field `webhook_url`
   (vault `lab`). Do not place it in a shell, clipboard command, issue,
   log or manifest.
3. Before merging/activating the chart cutover, apply only the staged
   ExternalSecret from this branch. The current Alertmanager remains on
   its existing configuration while this separate Secret is prepared:
   ```sh
   kubectl apply -k k8s/apps/platform/prometheus/staged/alertmanager-secret-bootstrap
   kubectl -n prom wait --for=condition=Ready externalsecret/alertmanager-slack-config --timeout=5m
   kubectl -n prom get secret alertmanager-slack-config
   ```
   Confirm it contains `alertmanager.yaml` without printing Secret data.
   Validate the live config without displaying or persisting it:
   ```sh
   set -o pipefail
   kubectl -n prom get secret alertmanager-slack-config \
     -o 'go-template={{index .data "alertmanager.yaml"}}' | base64 -d | amtool check-config /dev/stdin >/dev/null 2>&1
   ```
   Check the exit status. Parser diagnostics can include configuration values;
   investigate failures only in a protected operator session without publishing
   the raw diagnostic or configuration.
   Only after that succeeds may this change be merged and the chart
   values referencing this Secret be synced. The bootstrap is separate so
   a missing replacement Secret cannot be raced by the chart cutover.
4. Verify the Alertmanager CR points to
   `alertmanager-slack-config`, then force an ESO refresh if needed:
   ```sh
   kubectl -n prom annotate externalsecret alertmanager-slack-config \
     external-secrets.io/force-sync=$(date +%s) --overwrite
   kubectl -n prom get externalsecret alertmanager-slack-config
   ```
5. Verify the Alertmanager operator reloads the Secret without printing
   the config:
   ```sh
   kubectl -n prom logs statefulset/alertmanager-kube-prometheus-stack-alertmanager \
     -c config-reloader --tail=20
   ```
   Expect a successful reload line and no `error` entries.
6. End-to-end check: fire a test alert through Alertmanager's API via
   port-forward and confirm delivery in Slack.

Rollback: fix forward with the replacement item and repeat the config
validation. Do not restore or reuse the committed webhook.

## 2. Rotate write-proxy credentials

1. Generate a new bcrypt entry in a protected local temp file using
   interactive `htpasswd -B -n <user>` input; keep mode 0600 and do not
   print or log the result. Enter it directly into the
   `Telemetry Ingress Credentials` item `credential` field (full
   htpasswd file; one line per source).
2. Force sync and let reloader restart the proxy:
   ```sh
   kubectl -n observability-ingress annotate externalsecret telemetry-proxy-auth \
     external-secrets.io/force-sync=$(date +%s) --overwrite
   kubectl -n observability-ingress rollout status deployment/telemetry-proxy
   ```
3. Update each collector's basic-auth config (Ansible for hosts,
   tenant cluster Alloy configs) and confirm writes resume. Remove the
   old user line from the item and repeat.

## 3. Certificate renewal

Tailscale Ingress uses the operator's namespace-derived fallback hostname
when `spec.tls.hosts` is empty. The pinned v1.102.2 implementation derives
`<namespace>-<ingress-name>-ingress`; for example,
`observability-ingress-telemetry-write-ingress.<tailnet>.ts.net`,
`prom-grafana-tailscale-ingress.<tailnet>.ts.net`, and
`prom-prometheus-tailscale-ingress.<tailnet>.ts.net`. The operator obtains a
publicly trusted HTTPS certificate for the tailnet hostname; this is not
a private tailnet CA. There is no `tailscale.com/tls` Ingress annotation.
Check:
```sh
kubectl -n observability-ingress get ingress telemetry-write -o yaml
```
LAN paths keep their cert-manager `letsencrypt-prod` certificates;
verify with `cert-manager` Certificate status, not by printing keys.

## 4. Verification matrix

Run each row and record the result. Check Prometheus directly through its
in-cluster Service: the current external Prometheus hostname returns Envoy
404, which does not establish backend health. Grafana's LAN ingress remains
in place. Prove the private Prometheus admin path before deliberately retiring
its old Cilium route and applying the staged Prometheus policy; that policy
does not allow Cilium ingress traffic to Prometheus. Backend receiver activation
is staged in VFO-65 until the authenticated writer path is ready.

| # | Test | Expected |
| --- | --- | --- |
| 1 | Grafana from a LAN client **without** Tailscale: `curl -sI https://grafana.prod.fondevilla.io` | HTTP 200/302 to login; normal Grafana auth, no anonymous access |
| 2 | Grafana from an authorized Tailscale client via `prom-grafana-tailscale-ingress.<tailnet>.ts.net` | same login page over HTTPS |
| 3 | Authorized collector write: `curl -u <user> -X POST -H 'Content-Type: application/json' -d '{"streams":[]}' https://<write-proxy-host>/loki/api/v1/push` | 204/200 |
| 4 | Same write path with a bad credential | 401 |
| 5 | Public internet probe from a source outside both LAN and tailnet, against hostnames and ingress IPs with correct Host/SNI | connection refused/timeout; a response fails acceptance and requires WAN routing/firewall restriction while preserving Grafana LAN access |
| 6 | Unauthorized tailnet identity → write proxy / Grafana tailscale host | TCP connect fails (ACL deny) |
| 7 | `GET /api/v1/write` or `GET /graph` via the write proxy | 403/405 |
| 8 | Prometheus admin via `prom-prometheus-tailscale-ingress.<tailnet>.ts.net` as operator | reachable; as non-operator, ACL deny |
| 9 | Secret reload: rotate per §1/§2 and confirm reload without pod loss | config-reloader/reloader logs clean |
| 10 | TLS renewal: trigger or inspect cert expiry on both paths | renewed, no manual action |
| 11 | From an authorized in-cluster diagnostic pod, query `kube-prometheus-stack-prometheus.prom.svc:9090/-/ready` and `/api/v1/status/runtimeinfo` | ready response and expected v3.1.0 runtime; record the actual Service/endpoints first |
| 12 | After backend policy activation, existing Promtail still pushes to Loki | success until VFO-69 retires Promtail and removes its transitional allowance |

Tailnet ACLs and grants are additive. Audit broad existing rules before using
these results as evidence of isolation; a narrow new rule cannot override an
existing broad accept. For row 5, use a public internet connection such as
cellular data with Tailscale disconnected.

## 5. Rollback during cutover

- Tailscale path misbehaves: delete the affected Tailscale Ingress; the
  LAN/cilium ingress is untouched and remains the access path.
- Write proxy misbehaves: collectors keep their last-good config;
  delete/rollback the `observability-ingress` overlay; no backend
  configuration changed to depend on the proxy.
- Staged backend NetworkPolicies cut a path: `kubectl delete networkpolicy
  -n <ns> <name>` (they are additive-only over the current permissive
  state); no other resource depends on them.
- Slack rotation failed mid-way: correct the replacement 1Password item
  and force-sync; do not restore or reuse the committed webhook.
