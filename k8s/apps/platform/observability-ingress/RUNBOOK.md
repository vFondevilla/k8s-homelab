# Access and secret runbook (VFO-63)

Never paste secret values into shells with history, issues, logs or
manifests. Keep secret input in the provider UI or a protected pipe; never
print values or hashes. Perform rotations from an operator machine with
`kubectl` configured.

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
existing broad accept. The VPS watchdog may itself be on Tailscale, so explicitly
use its public internet route for row 5.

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
