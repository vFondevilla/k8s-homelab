# Maintenance, onboarding and lifecycle

## Onboard/offboard

For each new source, assign one collection owner per signal, register an inventory identity, labels and expected cadence, validate network/auth path, then query for presence and duplicates before enabling broad collection. Keep high-cardinality IDs and payload refs out of metric labels and Loki index labels. For offboarding, remove scrape/log ownership and credentials, confirm no stale target, and document retained data expiry.

## Credentials and access

Provision through 1Password → External Secrets. Use separate Garage keys per bucket/service and least privilege. Rotation sequence: create replacement, update secret reference, verify client auth and bucket scope, revoke old key, verify old key rejection. Never print secrets in logs/reports. Grafana and payload reader use authenticated HTTPS on trusted LAN and Tailscale; no WAN. Test unauthorized access, certificate validation, Cilium allowance and ACL boundaries after routing changes.

## Routine maintenance/upgrades

Before upgrades record exact image/chart versions, config diff, PVC/PV identities, recent errors, free capacity and rollback point. Pin supported versions; validate schema compatibility and disposable integration checks first. Apply one backend at a time, confirm self-metrics and known queries, then proceed. Preserve old volumes and avoid pruning until rollback is no longer needed. Rehearse rollback and document data compatibility.

## Capacity and alerting

Track bytes/day by backend, Prometheus TSDB separate from snapshots, iSCSI latency, CPU/RAM, queue age, dropped/rejected telemetry and Garage GC. Forecast agreed retention and record the accepted capacity reserve. A 30% reserve is provisional until measurements and compaction peaks support it; raise an explicit capacity issue if the forecast fails. Use PR67's verified metric names for drops, stale sources, backend errors and watchdog heartbeat. Reader expiry attempts do not measure physical GC lag; obtain independent object-deletion evidence. Measure alert noise during soak.

Keep both Garage data and metadata PVCs excluded from automatic NAS snapshots, replication and backup jobs, including inherited TrueNAS schedules, and leave Garage metadata auto-snapshots disabled. Inline payloads can reside in metadata. Any future backup design needs a content-aware expiry/restore policy before activation; a seven-day backup TTL alone can extend payload retention.
