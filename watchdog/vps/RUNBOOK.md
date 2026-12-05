# VFO-77 staging and acceptance runbook

## Inputs and rollout gates

These values must be confirmed by an operator; this change does not claim live acceptance:

- The repository inventory names the VPS as vps at 100.108.125.31 (ansible/inventory.yml). This is the configured tailnet address, but it was not probed from the current environment; the staged playbook keeps the bind address as a placeholder until the host interface and firewall are verified.
- The VFO-63 access contract reviewed for this work is PR #39 at head 2582312f3d6efb6b1299f169df2c6ad5a5089e7b. Its allowlisted routes and secret item names are the source for this watchdog config. Its overlay and the endpoint identity remain unverified live.
- The supplied VFO-62 baseline records a rejected Argo token and unavailable cluster API. No cluster or lab endpoint validation is claimed here. Repository source search found no separate VPS watchdog/uptime service to reuse; installed services on the live VPS were not inspected.

- Private VFO-63 telemetry write-proxy HTTPS hostname and route. The route must be one of the allowlisted paths in the [VFO-63 ingress contract](../../k8s/apps/platform/observability-ingress/README.md). The overlay is staged and endpoint identity was not live-verified.
- A private HTTPS management URL with a stable success response.
- VPS Tailscale interface IP, stable tailnet DNS identity, host firewall rule and tailnet ACL allowing the central sender/scraper only. Verify route and TLS from the actual VPS and central cluster.
- TLS certificate/key for the receiver, trusted by the central sender and Prometheus. Stage key mode `0640` owned `root:vps-watchdog`, certificate mode `0644` owned `root:root` under `/etc/vps-watchdog/tls/`.
- Slack destination and separately provisioned credentials. Create a new 1Password item `VPS Watchdog Slack Webhook` in vault `lab`, field `webhook_url`. Do not reuse the committed Alertmanager webhook. The operator must revoke the old committed webhook separately; removing it from Git does not revoke it.
- A random heartbeat bearer token provisioned independently to `/etc/vps-watchdog/secrets.env` on VPS and the VFO-76 sender's protected secret mount. Secret service outages must not prevent the VPS copy from being read locally.
- A separate 1Password item for the heartbeat token is optional if it fits the operator's secret workflow; the runtime must still use its local file and not query 1Password or Kubernetes.

No secret values belong in this repository, command arguments, output, or issue comments. Create `/etc/vps-watchdog/secrets.env` through the operator's protected secret workflow with mode `0600` and these keys:

```text
VPS_WATCHDOG_SLACK_WEBHOOK_URL=...
VPS_WATCHDOG_HEARTBEAT_TOKEN=...
VPS_WATCHDOG_TELEMETRY_USER=...
VPS_WATCHDOG_TELEMETRY_PASSWORD=...
```

The telemetry client username/password come from the VFO-63 `Telemetry Ingress Client` item (`username`/`password`). The webhook is a separate new credential. Never print the file or values.

## Stage (does not start the service)

Review and fill `ansible/vps-watchdog.yml` inputs after live network checks. Stage only with the explicit opt-in:

```sh
ansible-playbook -i ansible/inventory.yml ansible/vps-watchdog.yml \
  -e vps_watchdog_enabled=true \
  -e vps_watchdog_endpoint_url=https://<verified-private-write-proxy>/loki/api/v1/push \
  -e vps_watchdog_management_url=https://<verified-private-management-target>/ \
  -e vps_watchdog_tailnet_ip=<verified-vps-tailnet-ip>
```

The playbook installs source/config/unit but does not start, enable, or stop `vps-watchdog.service`. Confirm that the secrets file exists with mode `0600`, values are valid, the service binds only the tailnet interface, and private routes/ACL/firewall rules are approved before a separate change enables it. The service uses a local state file under `/var/lib/vps-watchdog`; the file and directory are mode-restricted and the state is atomically replaced.

Create `/etc/vps-watchdog/maintenance` to suppress notifications during planned work; remove it afterward. The watchdog will alert on any check still failing when maintenance ends.

## Central heartbeat and scrape (VFO-76)

Alertmanager delivers the always-firing Watchdog alert using the native version-4 webhook contract in [README.md](README.md), repeating every 60 seconds with a `Bearer` token over TLS. The receiver accepts only `POST /heartbeat`, a maximum 4 KiB JSON object, receiver `vps-watchdog`, and firing Watchdog alerts with Alertmanager's zero expiry or an explicit future expiry. Replace the existing null route rather than appending behind a route that already consumes Watchdog. Confirm the selected Prometheus rule stays firing and remains refreshed at Alertmanager. Native firing notifications have a zero `endsAt`; Alertmanager owns the upstream alert expiry. `GET /status` requires the same bearer token. `GET /metrics` is only for Prometheus and is private by interface binding and network policy/ACL.

Example central scrape configuration (adapt labels and namespace to the live Prometheus deployment; do not activate until tailnet reachability is proven):

```yaml
scrape_configs:
  - job_name: vps-watchdog
    scrape_interval: 30s
    metrics_path: /metrics
    scheme: https
    tls_config:
      ca_file: /path/to/approved/private-ca.pem
    static_configs:
      - targets: ["<verified-vps-tailnet-ip>:9787"]
```

VFO-76 should monitor webhook delivery failures and watchdog heartbeat/tick timestamps. Do not use a separate readiness-check cron as the heartbeat source. No central database is needed by the sender or VPS. Ensure the central scraper's network path itself is over the tailnet and cannot route publicly.

## Detection and recovery behavior

Defaults are 60-second checks, 5-second HTTP timeout, three consecutive failures before telemetry/management firing, two before a stale-heartbeat firing, and two consecutive healthy checks before recovery. First startup gives the central heartbeat up to 300 seconds to arrive. A persisted firing or previously received heartbeat does not get a fresh healthy grace period after restart. A heartbeat expires after 300 seconds or an explicit nonzero `endsAt`, whichever is earlier. Native firing webhooks use receive age because their `endsAt` is zero. With defaults, endpoint/management detection is roughly 2–3 minutes after failure; heartbeat detection is at most roughly 5–7 minutes from the last accepted heartbeat, and may be earlier for an explicit near expiry. Detection from loss of Prometheus also includes Alertmanager's upstream alert-expiry delay; measure that end-to-end delay live. These are configuration-derived estimates, not live measurements.

Firing/recovery state, pending notifications and rate-limit timestamps persist across restart. All outbound requests have a total deadline including DNS and reject redirects. Each of the telemetry, management and Slack lanes permits only one outstanding daemon worker; a stalled resolver blocks only its own lane, without accumulating threads. Restart the service after resolving a persistently stuck resolver. Network operations do not hold the receiver/state lock, so incoming heartbeats and metrics remain responsive. Slack delivery is bounded per request; failed alerts remain queued with exponential backoff and are not marked delivered until a successful 2xx. Ordinary restarts do not re-fire an already delivered firing alert. A crash after Slack accepts a request but before local state is saved can cause one duplicate on restart (webhooks do not provide an idempotency key); notification delivery is at-least-once in that narrow window. Loss of the VPS itself or Slack remains unreported by this single observer.

## Validation evidence and remaining gates

Local evidence: the unit tests use disposable loopback HTTP/Slack sinks, fake credentials and fake time. They cover thresholds/recovery, denied auth and paths, timeout/DNS classification, heartbeat auth/size/schema, startup behavior, retry/rate limit, maintenance, atomic state, restart deduplication and secret-free logs. No live URL, Slack workspace, secret service, cluster, VPS unit or tailnet was contacted. No detection time was measured against the lab.

Before calling rollout accepted, record from the VPS/central cluster:

1. Existing monitor/service inventory and actual process/OS/runtime identity.
2. Private endpoint and management routes, certificates, auth success and failing status behavior.
3. Tailnet listener binding plus firewall/ACL denial from WAN and unrelated LAN devices.
4. Native Alertmanager Watchdog webhook accepted at `/heartbeat` (`202`), zero and explicit alert-expiry handling, expired/resolved notification denial, and central Prometheus scrape success on `/metrics`. Stop rule evaluation and verify Alertmanager eventually stops firing delivery and the VPS times out; record the combined expiry and receiver delay.
5. A simulated central outage with central Prometheus/Alertmanager unavailable, Slack firing and recovery delivery.
6. Restart while firing and with a pending failed Slack delivery; confirm no normal re-fire storm and eventual retry.
7. The actual elapsed detection and recovery times, plus the operator who verified the legacy webhook revocation.

Do not enable the systemd unit or claim acceptance until these gates pass. This source-only PR does not deploy, start a service, send Slack messages, change tailnet/NAS/firewall state, create/rotate secrets, or revoke credentials.
