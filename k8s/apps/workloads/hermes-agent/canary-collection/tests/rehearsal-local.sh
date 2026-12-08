#!/usr/bin/env bash
# Local runtime rehearsal for the VFO-71 scoped Hermes canary collector.
#
# Phase 1 exercises the real runner and artifacts end to end (multi-cycle
# scrape with separate llm/tool histogram label sets, JSONL tail, Loki and
# Prometheus assertions). Phase 2 freezes the fixture to a single 0.125 s
# llm observation on a fresh Prometheus interval and asserts exact bucket
# cumulative counts, +Inf == count and histogram_quantile(0.95) == 0.2425 s
# (textbook interpolation inside (.1, .25]).
#
# Prerequisites (absolute paths; missing binaries skip with exit 2):
#   ALLOY_BINARY       Grafana Alloy v1.22.0 (amd64/arm64)
#   PROMETHEUS_BINARY  Prometheus 3.1.0
#   LOKI_BINARY        Loki 3.6.7
#
# A zero exit means every rehearsal check passed locally. It is not live
# acceptance: no cluster service, host or credential is touched here.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMP="$(dirname "$HERE")"

for var in ALLOY_BINARY PROMETHEUS_BINARY LOKI_BINARY; do
  if [[ -z "${!var:-}" ]]; then
    echo "SKIP runtime rehearsal: set $var to the pinned binary path" >&2
    exit 2
  fi
  if [[ ! -x "${!var}" ]]; then
    echo "SKIP runtime rehearsal: $var=${!var} is not executable" >&2
    exit 2
  fi
done

alloy_version="$("$ALLOY_BINARY" --version 2>/dev/null | head -1)"
prom_version="$("$PROMETHEUS_BINARY" --version 2>/dev/null | head -1 | awk '{print $3}')"
loki_version="$("$LOKI_BINARY" --version 2>/dev/null | head -1 | awk '{print $3}')"
[[ "$alloy_version" == *"1.22.0"* ]] || { echo "SKIP: need Alloy v1.22.0, got: $alloy_version" >&2; exit 2; }
[[ "$prom_version" == "3.1.0," || "$prom_version" == "3.1.0" ]] || { echo "SKIP: need Prometheus 3.1.0, got: $prom_version" >&2; exit 2; }
[[ "$loki_version" == "3.6.7," || "$loki_version" == "3.6.7" ]] || { echo "SKIP: need Loki 3.6.7, got: $loki_version" >&2; exit 2; }

MARKER_TRACE="deadbeefdeadbeefdeadbeefdeadbeef"
MARKER_REF="feedfacefeedfacefeedfacefeedface"
MARKER_TOOL_TRACE="cafebabecafebabecafebabecafebabe"
RUN_DIR="$(mktemp -d /tmp/vfo71-rehearsal.XXXXXXXX)"
chmod 700 "$RUN_DIR"
PROM_PID=""
LOKI_PID=""
EXP_PID=""

free_port() {
  python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'
}

cleanup() {
  trap - EXIT INT TERM
  for pid in "$PROM_PID" "$LOKI_PID" "$EXP_PID"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
  if [[ "${KEEP_REHEARSAL_DIR:-0}" == "1" && -d "$RUN_DIR" ]]; then
    echo "rehearsal state retained at: $RUN_DIR" >&2
    exit
  fi
  rm -rf "$RUN_DIR"
}
trap cleanup EXIT INT TERM

PROM_PORT="$(free_port)"
LOKI_PORT="$(free_port)"
EXP_PORT="$(free_port)"

echo "== start disposable backends (loopback only) =="
"$PROMETHEUS_BINARY" \
  --config.file="$HERE/fixtures/prometheus.yml" \
  --web.listen-address="127.0.0.1:${PROM_PORT}" \
  --storage.tsdb.path="$RUN_DIR/prom-data" \
  --web.enable-otlp-receiver \
  --enable-feature=exemplar-storage \
  >"$RUN_DIR/prom.log" 2>&1 &
PROM_PID=$!

sed -e "s|__LOKI_PORT__|${LOKI_PORT}|" -e "s|__LOKI_DATA__|${RUN_DIR}/loki-data|" \
  "$HERE/fixtures/loki-config.yaml" >"$RUN_DIR/loki-config.yaml"
"$LOKI_BINARY" -config.file="$RUN_DIR/loki-config.yaml" >"$RUN_DIR/loki.log" 2>&1 &
LOKI_PID=$!

FIXTURE_NEG_LOG="$RUN_DIR/negotiation.log"
FIXTURE_NEG_LOG="$FIXTURE_NEG_LOG" \
FIXTURE_TRACE_ID="$MARKER_TRACE" \
python3 "$HERE/fixture_exporter.py" "$EXP_PORT" >"$RUN_DIR/exporter.log" 2>&1 &
EXP_PID=$!

wait_ready() {
  local url="$1" name="$2"
  for _ in $(seq 1 60); do
    if curl -sf -o /dev/null "$url"; then echo "$name ready"; return 0; fi
    sleep 0.5
  done
  echo "$name FAILED to start; logs:" >&2
  tail -5 "$RUN_DIR/${name}.log" >&2 || true
  return 1
}
wait_ready "http://127.0.0.1:${PROM_PORT}/-/ready" prom
wait_ready "http://127.0.0.1:${LOKI_PORT}/ready" loki
wait_ready "http://127.0.0.1:${EXP_PORT}/metrics" exporter

echo "== rehearsal JSONL (marker trace_id ${MARKER_TRACE}, dotted ref ${MARKER_REF}) =="
JSONL="$RUN_DIR/canary-events.jsonl"
python3 - "$JSONL" "$MARKER_TRACE" "$MARKER_REF" <<'EOF'
import json, sys
from datetime import datetime, timezone, timedelta
path, marker, marker_ref = sys.argv[1], sys.argv[2], sys.argv[3]
now = datetime.now(timezone.utc)
events = [
    ("llm_completed", None),
    ("tool_completed", marker_ref),
    ("turn_completed", None),
]
with open(path, "w", encoding="utf-8") as fh:
    for i, (event, ref) in enumerate(events):
        entry = {
            "timestamp": (now + timedelta(milliseconds=i)).isoformat(timespec="milliseconds"),
            "level": "INFO",
            "logger": "hermes.lab_telemetry",
            "event": event,
            "trace_id": marker,
            "span_id": "deadbeefdeadbeef",
        }
        if ref:
            # Deployed contract: literal dotted key, lowercase 32-hex value.
            entry["llm.payload.ref"] = ref
        fh.write(json.dumps(entry) + "\n")
EOF

echo "== run the collector under rehearsal =="
mkdir -p "$RUN_DIR/state"
RUNNER_STATUS=0
VFO71_HERMES_CANARY_ENABLED=true \
PROMETHEUS_OTLP_URL="http://127.0.0.1:${PROM_PORT}/api/v1/otlp/v1/metrics" \
LOKI_PUSH_URL="http://127.0.0.1:${LOKI_PORT}/loki/api/v1/push" \
CANARY_JSONL_PATH="$JSONL" \
CANARY_SCRAPE_TARGET="http://127.0.0.1:${EXP_PORT}/metrics" \
CANARY_DURATION_SECONDS=25 \
CANARY_SCRAPE_INTERVAL=5 \
CANARY_STATE_DIR="$RUN_DIR/state" \
CANARY_DIAGNOSTICS_PATH="$RUN_DIR/diagnostics.jsonl" \
ALLOY_BINARY="$ALLOY_BINARY" \
  bash "$COMP/run-canary-collector.sh" >"$RUN_DIR/runner.log" 2>&1 || RUNNER_STATUS=$?
echo "runner exit status: $RUNNER_STATUS"
if [[ "$RUNNER_STATUS" != "0" ]]; then
  echo "--- runner.log ---" >&2
  cat "$RUN_DIR/runner.log" >&2 || true
  exit 1
fi

echo "== assertions (phase 1) =="
REHEARSAL_PROM_URL="http://127.0.0.1:${PROM_PORT}" \
REHEARSAL_LOKI_URL="http://127.0.0.1:${LOKI_PORT}" \
REHEARSAL_JSONL="$JSONL" \
REHEARSAL_NEG_LOG="$FIXTURE_NEG_LOG" \
REHEARSAL_DIAGNOSTICS="$RUN_DIR/diagnostics.jsonl" \
REHEARSAL_MARKER_TRACE="$MARKER_TRACE" \
REHEARSAL_TOOL_MARKER_TRACE="$MARKER_TOOL_TRACE" \
  python3 "$HERE/assert_rehearsal.py"
ASSERT_STATUS=$?

if [[ "$ASSERT_STATUS" != "0" ]]; then
  echo "--- diagnostics tail ---" >&2
  tail -5 "$RUN_DIR/diagnostics.jsonl" >&2 || true
  exit 1
fi

echo "== phase 2: frozen single-observation quantile precision =="
FROZEN_SECONDS="0.125"
kill "$PROM_PID" 2>/dev/null || true; wait "$PROM_PID" 2>/dev/null || true
rm -rf "$RUN_DIR/prom-data"; mkdir -p "$RUN_DIR/prom-data"
"$PROMETHEUS_BINARY" \
  --config.file="$HERE/fixtures/prometheus.yml" \
  --web.listen-address="127.0.0.1:${PROM_PORT}" \
  --storage.tsdb.path="$RUN_DIR/prom-data" \
  --web.enable-otlp-receiver \
  --enable-feature=exemplar-storage \
  >>"$RUN_DIR/prom.log" 2>&1 &
PROM_PID=$!
wait_ready "http://127.0.0.1:${PROM_PORT}/-/ready" prom

kill "$EXP_PID" 2>/dev/null || true; wait "$EXP_PID" 2>/dev/null || true
FIXTURE_NEG_LOG="$RUN_DIR/negotiation.log" \
FIXTURE_TRACE_ID="$MARKER_TRACE" \
FIXTURE_TOOL_TRACE_ID="$MARKER_TOOL_TRACE" \
FIXTURE_FROZEN_SECONDS="$FROZEN_SECONDS" \
python3 "$HERE/fixture_exporter.py" "$EXP_PORT" >>"$RUN_DIR/exporter.log" 2>&1 &
EXP_PID=$!
wait_ready "http://127.0.0.1:${EXP_PORT}/metrics" exporter

python3 "$COMP/hermes_canary_metrics.py" \
  --metrics-target "http://127.0.0.1:${EXP_PORT}/metrics" \
  --otlp-url "http://127.0.0.1:${PROM_PORT}/api/v1/otlp/v1/metrics" \
  --duration 6 --interval 2 \
  --host-name hermes-agent --service-name hermes-agent \
  --deployment-environment homelab \
  --diagnostics-file "$RUN_DIR/diagnostics-phase2.jsonl" \
  >>"$RUN_DIR/metrics-phase2.log" 2>&1
PHASE2_BRIDGE_STATUS=$?
echo "phase 2 bridge exit status: $PHASE2_BRIDGE_STATUS"
if [[ "$PHASE2_BRIDGE_STATUS" != "0" ]]; then
  tail -5 "$RUN_DIR/metrics-phase2.log" >&2 || true
  exit 1
fi

REHEARSAL_PHASE=2 \
REHEARSAL_PROM_URL="http://127.0.0.1:${PROM_PORT}" \
REHEARSAL_MARKER_TRACE="$MARKER_TRACE" \
REHEARSAL_FROZEN_SECONDS="$FROZEN_SECONDS" \
REHEARSAL_EXPECTED_P95="0.2425" \
  python3 "$HERE/assert_rehearsal.py"
PHASE2_ASSERT_STATUS=$?

if [[ "$PHASE2_ASSERT_STATUS" != "0" ]]; then
  tail -5 "$RUN_DIR/diagnostics-phase2.jsonl" >&2 || true
  exit 1
fi

echo "== rehearsal passed =="