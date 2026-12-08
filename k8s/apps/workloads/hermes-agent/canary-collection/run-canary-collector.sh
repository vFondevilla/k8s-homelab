#!/usr/bin/env bash
# VFO-71 scoped Hermes canary collector runner (bounded, single run).
#
# Starts exactly two foreground children and nothing else:
#   1. pinned Grafana Alloy v1.22.0 running collector-logs.alloy, which
#      tails ONLY the canary JSONL into the provided Loki push URL;
#   2. hermes_canary_metrics.py, which scrapes ONLY the plugin's loopback
#      OpenMetrics endpoint into the provided Prometheus OTLP receiver URL.
#
# No daemon, no systemd unit, no listener is installed or bound beyond the
# children's own bounded runtime. On exit (signal, duration, or child
# failure) both children are stopped and the temporary state directory is
# removed except the sanitized diagnostics file, whose path is printed.
#
# Required environment:
#   VFO71_HERMES_CANARY_ENABLED=true  explicit enable gate; anything else refuses
#   PROMETHEUS_OTLP_URL   full OTLP receiver URL incl. /api/v1/otlp/v1/metrics
#   LOKI_PUSH_URL         full Loki push URL incl. /loki/api/v1/push
#   CANARY_JSONL_PATH     absolute path of an existing readable canary JSONL
# Optional environment (defaults shown):
#   CANARY_SCRAPE_TARGET=http://127.0.0.1:9465/metrics
#   CANARY_DURATION_SECONDS=600 (cap 3600)
#   CANARY_SCRAPE_INTERVAL=10
#   CANARY_HOST_NAME=hermes-agent
#   CANARY_SERVICE_NAME=hermes-agent
#   CANARY_DEPLOYMENT_ENVIRONMENT=homelab
#   CANARY_STATE_DIR=/tmp (0700 runtime directory is created inside)
#   CANARY_DIAGNOSTICS_PATH  (default: <state dir>/diagnostics.jsonl, kept)
#   ALLOY_BINARY             path to a verified Alloy v1.22.0 binary; when
#                            unset the runner downloads and checksum-verifies
#                            the pinned release into the state directory
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

: "${VFO71_HERMES_CANARY_ENABLED:?refusing to run: set VFO71_HERMES_CANARY_ENABLED=true to enable the scoped canary collector}"
if [[ "$VFO71_HERMES_CANARY_ENABLED" != "true" ]]; then
  echo "VFO71_HERMES_CANARY_ENABLED must be exactly 'true'" >&2
  exit 2
fi
: "${PROMETHEUS_OTLP_URL:?refusing to run: PROMETHEUS_OTLP_URL is required}"
: "${LOKI_PUSH_URL:?refusing to run: LOKI_PUSH_URL is required}"
: "${CANARY_JSONL_PATH:?refusing to run: CANARY_JSONL_PATH is required}"

SCRAPE_TARGET="${CANARY_SCRAPE_TARGET:-http://127.0.0.1:9465/metrics}"
DURATION="${CANARY_DURATION_SECONDS:-600}"
INTERVAL="${CANARY_SCRAPE_INTERVAL:-10}"
HOST_NAME="${CANARY_HOST_NAME:-hermes-agent}"
SERVICE_NAME="${CANARY_SERVICE_NAME:-hermes-agent}"
DEPLOYMENT_ENVIRONMENT="${CANARY_DEPLOYMENT_ENVIRONMENT:-homelab}"
STATE_BASE="${CANARY_STATE_DIR:-/tmp}"

if [[ ! -f "$CANARY_JSONL_PATH" || ! -r "$CANARY_JSONL_PATH" ]]; then
  echo "CANARY_JSONL_PATH must be an existing readable file" >&2
  exit 2
fi
if ! python3 -c 'import sys; sys.exit(0 if 0 < float(sys.argv[1]) <= 3600 else 1)' "$DURATION"; then
  echo "CANARY_DURATION_SECONDS must be in (0, 3600]" >&2
  exit 2
fi

ALLOY_VERSION="1.22.0"
case "$(uname -m)" in
  x86_64)  ALLOY_ASSET="alloy-linux-amd64.zip";  ALLOY_BIN="alloy-linux-amd64"
           ALLOY_SHA256="62d177feb18c9b6ffd636c8273aa82a6afc75a507d096ff951749df23c3176f9" ;;
  aarch64|arm64)
           ALLOY_ASSET="alloy-linux-arm64.zip";  ALLOY_BIN="alloy-linux-arm64"
           ALLOY_SHA256="cc2c4d7bc25d3ef7df8c95395759879ba4eb0d016db068c07dcb7aa88f436ad3" ;;
  *) echo "unsupported architecture for the pinned Alloy binary: $(uname -m)" >&2; exit 2 ;;
esac

RUN_DIR="$(mktemp -d "$STATE_BASE/vfo71-hermes-canary.XXXXXXXX")"
chmod 700 "$RUN_DIR"
DIAGNOSTICS="${CANARY_DIAGNOSTICS_PATH:-$RUN_DIR/diagnostics.jsonl}"
ALLOY_STATE="$RUN_DIR/alloy-state"
mkdir -p "$ALLOY_STATE"

ALLOY="$RUN_DIR/$ALLOY_BIN"
DOWNLOADED=0
if [[ -n "${ALLOY_BINARY:-}" ]]; then
  "$ALLOY_BINARY" --version >/dev/null 2>&1 || { echo "ALLOY_BINARY is not runnable" >&2; exit 2; }
  ALLOY="$ALLOY_BINARY"
else
  echo "downloading pinned Alloy v${ALLOY_VERSION} into ${RUN_DIR}" >&2
  curl -fsSL -o "$RUN_DIR/$ALLOY_ASSET" \
    "https://github.com/grafana/alloy/releases/download/v${ALLOY_VERSION}/${ALLOY_ASSET}"
  echo "${ALLOY_SHA256}  ${RUN_DIR}/${ALLOY_ASSET}" | sha256sum -c - >/dev/null \
    || { echo "Alloy checksum verification failed" >&2; exit 2; }
  unzip -o -q "$RUN_DIR/$ALLOY_ASSET" -d "$RUN_DIR"
  chmod +x "$ALLOY"
  DOWNLOADED=1
fi

ALLOY_PID=""
METRICS_PID=""
cleanup() {
  local status=$?
  trap - EXIT INT TERM
  for pid in "$ALLOY_PID" "$METRICS_PID"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill -INT "$pid" 2>/dev/null || true
    fi
  done
  for pid in "$ALLOY_PID" "$METRICS_PID"; do
    if [[ -n "$pid" ]]; then
      wait "$pid" 2>/dev/null || true
    fi
  done
  rm -rf "$ALLOY_STATE" 2>/dev/null || true
  if [[ "$DOWNLOADED" == "1" ]]; then
    rm -rf "$RUN_DIR/$ALLOY_ASSET" "$RUN_DIR/$ALLOY_BIN" 2>/dev/null || true
  fi
  if [[ -f "$DIAGNOSTICS" ]]; then
    echo "sanitized diagnostics retained at: $DIAGNOSTICS" >&2
  fi
  exit "$status"
}
trap cleanup EXIT INT TERM

export LOKI_PUSH_URL CANARY_JSONL_PATH

ALLOY_HTTP_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"

"$ALLOY" run \
  --storage.path="$ALLOY_STATE" \
  --server.http.listen-addr="127.0.0.1:${ALLOY_HTTP_PORT}" \
  "$SCRIPT_DIR/collector-logs.alloy" >"$RUN_DIR/alloy.log" 2>&1 &
ALLOY_PID=$!

python3 "$SCRIPT_DIR/hermes_canary_metrics.py" \
  --metrics-target "$SCRAPE_TARGET" \
  --otlp-url "$PROMETHEUS_OTLP_URL" \
  --duration "$DURATION" \
  --interval "$INTERVAL" \
  --host-name "$HOST_NAME" \
  --service-name "$SERVICE_NAME" \
  --deployment-environment "$DEPLOYMENT_ENVIRONMENT" \
  --diagnostics-file "$DIAGNOSTICS" >"$RUN_DIR/metrics.log" 2>&1 &
METRICS_PID=$!

echo "canary collector started: alloy pid=$ALLOY_PID metrics pid=$METRICS_PID duration=${DURATION}s" >&2

# Fail loudly if either child dies during startup (bad config, bad args).
sleep 2
if ! kill -0 "$ALLOY_PID" 2>/dev/null; then
  echo "Alloy exited during startup; log follows:" >&2
  cat "$RUN_DIR/alloy.log" >&2
  exit 1
fi
if ! kill -0 "$METRICS_PID" 2>/dev/null; then
  echo "metrics bridge exited during startup; log follows:" >&2
  cat "$RUN_DIR/metrics.log" >&2
  exit 1
fi

METRICS_STATUS=0
wait "$METRICS_PID" || METRICS_STATUS=$?
echo "metrics bridge exited with status $METRICS_STATUS" >&2

# Keep the log collector alive briefly after the metrics bridge finishes so
# late JSONL lines still ship, then stop it. The bridge only exits after the
# bounded duration (or a loud failure), so this grace window is fixed.
sleep 5
if kill -0 "$ALLOY_PID" 2>/dev/null; then
  kill -INT "$ALLOY_PID" 2>/dev/null || true
  wait "$ALLOY_PID" 2>/dev/null || true
fi
ALLOY_PID=""

exit "$METRICS_STATUS"