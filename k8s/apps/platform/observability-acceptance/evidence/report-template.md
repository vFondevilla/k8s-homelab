# Observability acceptance report

- Run ID / operator / date (UTC):
- Commit and exact component image/chart versions:
- Environment and scope included/excluded:
- Evidence classification for each result: source-tested / live-read-only / accelerated / live mutating drill (authorized separately):

## Inventory and unique ownership

| Source ID/category | Signal | Configured owner | Active owner | Evidence of one owner | Unsupported/gap | Last seen |
|---|---|---|---|---|---|---|

## Correlation and visibility

| Synthetic ID/time | Metric + exemplar query | Log + trace metadata query | Trace query | Payload object/reader check | End-to-end delay | Duplicates |
|---|---|---|---|---|---|---|

Record OTLP transport, auth, TLS verification, route, target response and query HTTP/status. For negative assertions require successful query status and exact empty result; do not equate errors with absence. Fake secrets must be absent from indexed labels, structured metadata, bodies, attributes, events, status, logs and exported evidence.

## Capacity and soak

| Window | Input rate/bytes | Prometheus TSDB growth (exclude snapshots) | Loki/Garage growth | Tempo/Garage growth | CPU/RAM/iSCSI latency | Headroom | Alerts/noise |
|---|---|---|---|---|---|---|---|

Forecast against 30d metrics, 14d logs, 7d traces and 7d payloads. Record the capacity reserve and who accepted it; 30% is a provisional planning assumption until measured rates, compaction peaks and shared TrueNAS capacity are reviewed. State measured interval and assumptions; no monthly claim without a month of elapsed observation. Record if 200 GiB Prometheus starting size is adequate; never silently shorten retention.

## Failure and recovery

| Drill / dependency | Start/end UTC | Expected | Observed | Drop/gap/delay visibility | App usable? | Recovery time | Evidence |
|---|---|---|---|---|---|---|---|

Cover collector restart and queue overflow, Tailscale interruption, backend failures, Garage and TrueNAS failures, and management cluster outages. Retain checksums and fencing evidence. Distinguish retained-volume recovery from backup restore: both Garage PVCs are excluded from automatic snapshots/replication/backups. Record an actual approved backup method and measured RTO/RPO only where one exists. Velero staging alone is not backup evidence. Record irreversible Garage data loss if its retained volumes are lost; no backup recovery is promised.

## Retention and access

| Data class | Config/runtime value | Accelerated test result | Elapsed live age | Reader result | Physical deletion evidence |
|---|---|---|---|---|---|

Keep reader 410 (expired retrieval denial) distinct from physical object deletion. Test Grafana and reader independently over LAN and Tailscale; test unauthorized 401 and WAN denial; verify certificate names/chains, canonical DNS, Cilium source allowance and tailnet ACLs. Never include secrets or payload bodies in this report.

## Disposition

- Accepted criteria with evidence links:
- Failed / inconclusive criteria and owners:
- Remaining risks and unsupported signals:
- Explicit VFO-15, VFO-12 and VFO-78 status recommendation:
