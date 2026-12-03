# Access and secret runbook (VFO-63)

Never paste secret values into shells with history, issues, logs or
manifests. Prefer piping between tools so values never appear in
arguments. Perform rotations from an operator machine with `op` and
`kubectl` configured.

## 1. Rotate the Alertmanager Slack webhook

The webhook previously committed in Git is compromised until revoked.

1. In the Slack app administration page for the incoming webhook,
   **revoke/delete** the old webhook (approved Slack administration
   path). Deletion in Git history is not required once revoked; the old
   value stops working.
2. Create the replacement webhook and store it immediately in the
   1Password item `Alertmanager Slack Webhook`, field `webhook_url`
   (vault `lab`), e.g.:
   ```sh
   op item edit 'Alertmanager Slack Webhook' \
     "webhook_url[hidden]=$(pbpaste)" --vault lab
   ```
   (Paste into the tool, never into the visible command line.)
3. Force the ExternalSecret sync:
   ```sh
   kubectl -n prom annotate externalsecret alertmanager-slack-config \
     external-secrets.io/force-sync=$(date +%s) --overwrite
   kubectl -n prom get externalsecret alertmanager-slack-config
   ```
4. The Alertmanager config-reloader sidecar picks up the mounted
   `alertmanager.yaml` automatically. Verify without printing the config:
   ```sh
   kubectl -n prom logs statefulset/alertmanager-kube-prometheus-stack-alertmanager \
     -c config-reloader --tail=20
   ```
   Expect a successful reload line and no `error` entries.
5. End-to-end check: fire a test alert through Alertmanager's API via
   port-forward and confirm delivery in Slack.

Rollback: restore the previous 1Password item version and repeat step 3.

## 2. Rotate write-proxy credentials

1. Generate a new bcrypt entry offline (`htpasswd -B -n <user>`), edit
   the `Telemetry Ingress Credentials` item `credential` field (full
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

Tailscale Ingress TLS is issued and renewed automatically by the
Tailscale operator (tailnet CA). Check:
```sh
kubectl -n observability-ingress get ingress telemetry-write -o yaml | grep -A2 annotations
```
LAN paths keep their cert-manager `letsencrypt-prod` certificates;
verify with `cert-manager` Certificate status, not by printing keys.

## 4. Verification matrix

Run each row and record the result. Do not retire any existing ingress
until rows 1–4 pass and row 5 shows the old path is not WAN-reachable
(or is intentionally retained).

| # | Test | Expected |
| --- | --- | --- |
| 1 | Grafana from a LAN client **without** Tailscale: `curl -sI https://grafana.prod.fondevilla.io` | HTTP 200/302 to login; normal Grafana auth, no anonymous access |
| 2 | Grafana from an authorized Tailscale client via the `grafana-tailscale` hostname | same login page over tailnet TLS |
| 3 | Authorized collector write: `curl -u <user> -X POST -H 'Content-Type: application/json' -d '{"streams":[]}' https://<write-proxy-host>/loki/api/v1/push` | 204/200 |
| 4 | Same write path with a bad credential | 401 |
| 5 | Public internet probe (from a VPS) to the LAN hostnames | connection refused/timeout; if it answers, the path is genuinely public and stays until replacement is verified |
| 6 | Unauthorized tailnet identity → write proxy / Grafana tailscale host | TCP connect fails (ACL deny) |
| 7 | `GET /api/v1/write` or `GET /graph` via the write proxy | 403/405 |
| 8 | Prometheus admin via `prometheus-tailscale` host as operator | reachable; as non-operator, ACL deny |
| 9 | Secret reload: rotate per §1/§2 and confirm reload without pod loss | config-reloader/reloader logs clean |
| 10 | TLS renewal: trigger or inspect cert expiry on both paths | renewed, no manual action |

## 5. Rollback during cutover

- Tailscale path misbehaves: delete the affected Tailscale Ingress; the
  LAN/cilium ingress is untouched and remains the access path.
- Write proxy misbehaves: collectors keep their last-good config;
  delete/rollback the `observability-ingress` overlay; no backend
  configuration changed to depend on the proxy.
- Gated NetworkPolicies cut a path: `kubectl delete networkpolicy
  -n <ns> <name>` (they are additive-only over the current permissive
  state); no other resource depends on them.
- Slack rotation failed mid-way: restore the previous 1Password item
  version and force-sync; the old webhook is already revoked, so fix
  forward rather than reusing it.
