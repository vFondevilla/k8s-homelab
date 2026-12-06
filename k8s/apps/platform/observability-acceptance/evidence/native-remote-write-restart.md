# Native remote-write restart evidence

**Disposition:** the user accepted documented restart gaps for the lightweight first rollout on 2026-12-04. This is a known limitation, not successful historical replay or live deployment acceptance.

The parent ran the corrected F5 fixture in [PR68](https://github.com/vFondevilla/k8s-homelab/pull/68) at `84c7199fe16082fb34deead6faf4a4de2cc6f579`, using Alloy 1.22.0 and Prometheus/promtool 3.1.0 on loopback. The fixture uses the rendered native remote-write component with shortened scrape timing, temporary storage and synthetic data; it bypasses production proxy authentication and Kubernetes storage.

1. With Alloy continuously running, stop Prometheus and serve a uniquely labeled metric only during the outage. Stop emitting that metric, restore Prometheus, and query historical data. The samples arrived with their original outage timestamps.
2. Stop Prometheus again and emit a different unique series only during this outage. Close the scrape server, then abruptly terminate Alloy. `promtool tsdb dump` confirms the outage-only series exists in Alloy's retained WAL while the process is stopped.
3. Recreate Alloy using the same storage directory and restore Prometheus. A successful historical range-vector query still finds no outage-only samples during a 30-second observation window. Fresh queue-state metrics with post-restart timestamps arrive at Prometheus. Old receiver data and new source scrapes cannot satisfy the outage-only probe.

The earlier fixture queried any existing metric after restart and could pass using pre-outage receiver data. That result does not prove WAL replay and is superseded by this probe.

The observed gap is consistent with the pinned dependency: [Alloy's go.mod](https://github.com/grafana/alloy/blob/v1.22.0/go.mod) selects Grafana's Prometheus fork at `6ac45be9754c`, whose [WAL watcher](https://github.com/grafana/prometheus/blob/6ac45be9754c/tsdb/wlog/watcher.go) sets its start time to the current time and filters earlier samples. This source inspection supports the local result; it is not a guarantee of every future version's behavior.

Keep the existing PVC/state directories and sample-age limits. Do not introduce custom replay, change versions or promise restart durability as part of this acceptance. The same pinned component in host collectors carries this limitation until a role/version-specific test proves otherwise. Check source absence, restarts and synthetic sample continuity; queue/drop counters may not enumerate skipped historical samples. PVC scheduling, rescheduling, volume loss, NAS behavior, production load and actual gap duration remain live gates.
