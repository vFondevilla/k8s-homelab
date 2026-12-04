# Recovery and restore drill

This runbook is a procedure, not evidence that recovery has been rehearsed. Schedule a controlled drill and record it in the report. Never restore over a live writer.

1. Declare the affected service and accepted telemetry gap. Stop or fence writers before restoring; verify the retained-volume/PV identity and that no other node can mount it read-write.
2. Restore configuration from the reviewed Git revision and secret references from the authorized secret manager. Do not copy secret values into evidence.
3. Restore Prometheus TSDB to its retained volume or a fenced replacement. Verify filesystem/PVC identity, WAL replay, readiness, series range and sample continuity; record checksums before/after. Do not infer TSDB growth from snapshot-inclusive filesystem totals.
4. Restore Garage metadata and data PVCs as a matched recovery set. Preserve both volumes, verify checksums and Garage node identity, then validate bucket/key permissions and signed list/read/write/delete against disposable objects. Do not apply a generic lifecycle to Loki/Tempo buckets. Payload backup copies must not extend the seven-day lifetime; restore expired payloads only as inaccessible quarantined evidence and remove them under the approved procedure.
5. Recover Loki/Tempo local WAL/cache and Garage objects in dependency order. Confirm query readiness and known fixture IDs. A missing query result counts as absence only after successful HTTP/query status.
6. Restore Grafana database/config and verify dashboard/data-source UIDs without exposing credentials. Verify the payload reader returns 200 for a valid available object and denies expired objects with 410.
7. Record recovery time, data loss window, checksums, fencing proof, actual backup mechanism, failures and follow-up work. A staged Velero chart is not backup evidence.
