# Whole-lab observability acceptance

This directory contains a bounded disposable composition and the evidence model for VFO-78. It is an acceptance aid, not a deployment package. It does not register with Argo, address cluster services, or make live changes. The harness binds listeners to loopback, uses a temporary directory, creates fixture-only Garage credentials, pins expected binary versions, and terminates children on startup or assertion failure. It exports only a sanitized check summary when `KEEP_DIR` is set.

## Run the disposable composition

Provide absolute paths via `GARAGE_BINARY`, `ALLOY_BINARY`, `LOKI_BINARY`, `TEMPO_BINARY`, and `PROMETHEUS_BINARY`. Use Garage 2.6.0, Alloy 1.22.0, Loki 3.6.7, Tempo 2.9.0, and Prometheus 3.1.0. The runner verifies reported versions before launching. Python needs PyYAML. The gateway source is read from `k8s/apps/platform/alloy-otlp-gateway/base/values.yaml`; for review against the staged PR52 source only, `GATEWAY_VALUES_OVERRIDE` may point to that reviewed file. No other component suite is rebuilt.

```sh
python3 k8s/apps/platform/observability-acceptance/tests/compose-correlation.py
```

A zero exit means all checks in this local fixture passed. It does not mean VFO-78 acceptance. Exit 1 means an assertion failed; exit 2 means a prerequisite or runtime error. `KEEP_DIR=/path` writes only `summary.json`, including completion state, check names/booleans, pinned versions and the gateway source SHA-256. No backend response bodies or diagnostic values are exported, even on failure. Never copy temporary configuration files, logs, or process arguments into evidence because Garage fixture credentials appear there. No fixed sleep counts as evidence: checks require successful backend queries and expected data. Failures distinguish HTTP errors from successful empty queries; an expected missing trace is specifically HTTP 404. Loki `/series` establishes indexed labels because log query responses also include structured metadata.

The fixture feeds OTLP/JSON directly to loopback endpoints. Production remote senders use authenticated HTTPS/protobuf through the PR39 proxy. The test bypasses that transport, authentication, Tailscale, network policy and real applications. Only gateway Alloy content is adapted from reviewed production source; backend settings are handwritten disposable adapters, so their assertions demonstrate local runtime behavior, not production config parity. Synthetic `llm.payload.ref` is a preservation probe only: it points to no object and proves neither capture nor reader retrieval. Use the actual PR49 capture/reader tests listed in `evidence/coverage.md`. Retention checks assert configured values only; no accelerated or elapsed deletion is claimed here.

## Acceptance status

The 2026-12-04 parent verification passed **32/32 composition checks** with the pinned binaries and reviewed PR52 gateway source; the sanitized result is [recorded here](evidence/local-composition-2026-12-04.json). Seven additional regression tests cover exact version pins, failed version commands, HTTP/query errors, the index endpoint and failure-summary data exclusion:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s k8s/apps/platform/observability-acceptance/tests -p 'test_*.py'
```

Source-only draft, pending review. No live acceptance has been run. Outstanding gates include inventory and unique ownership, representative load/visibility measurements, queue and dependency failure drills, true authenticated ingress tests, retention and physical object cleanup, backup/restore and retained-volume fencing, LAN/Tailscale/WAN access checks, and operational soak. See [coverage and evidence index](evidence/coverage.md), [dependency order](evidence/dependencies.md), [report template](evidence/report-template.md), and [runbooks](runbooks/).
