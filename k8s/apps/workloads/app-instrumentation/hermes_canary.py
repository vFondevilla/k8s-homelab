#!/usr/bin/env python3
"""VFO-74 one-shot real Hermes canary: one normal ``AIAgent`` turn.

The runner instantiates the real ``run_agent.AIAgent`` from the pinned Hermes
source and calls its ``run_conversation`` exactly once inside an isolated
HOME/HERMES_HOME. Hermes handles every provider request, tool dispatch and
turn finalization itself: this runner never calls telemetry middleware,
observer hooks, the tool runner, a turn finalizer or any SDK completion
directly, and never fabricates a final marker.

The turn is bounded with supported ``AIAgent`` parameters only:
``max_iterations``, ``run_budget_seconds``, ``enabled_toolsets`` (one
registered read-only canary tool), ``skip_context_files``, ``skip_memory``,
``skip_background_review``, ``quiet_mode``, an explicit provider/base_url/
api_key and no fallback model. Before the conversation the runner verifies
the loaded tool surface is exactly that one tool with the expected schema;
a supported ``pre_tool_call`` plugin guard blocks any extra tool execution.

The staged lab-telemetry plugin observes the real turn through Hermes' own
supported surfaces: W3C ``traceparent`` injected into every provider request,
``hermes.turn``/``llm.call``/``tool.execute`` spans, OTLP export and the
loopback OpenMetrics listener. The runner adds only bounded collection,
span-topology validation, a bounded pre-turn startup window (so the host
collector can make its first scrape before the turn) and a bounded post-turn
listener hold (so the collector can scrape after the turn, even after the
trace flush succeeded), then unloads the plugin.

Sender admission: a trace export is "confirmed" only when the pinned
delivery layer mapped an HTTP 2xx acceptance with no drops. That is HTTP
acceptance at the sender boundary, not proof the central backend retained
every span; backend verification is independent.

Privacy contract:

- Only allowlisted correlated JSON records reach the private events file:
  the plugin's fixed ``llm_completed``/``tool_completed``/``turn_completed``
  events (trace/span IDs plus the opaque ``llm.payload.ref`` when payload
  capture is enabled) and this runner's start/finish records. No request,
  response, prompt, tool argument/result or exception body is logged.
- Every other stdout/stderr byte is discarded at the file-descriptor level
  for the instrumented phase; nothing is captured and no leak scan runs.
- Credentials come from explicitly named environment variables, are held in
  memory and the profile secret scope only, and are removed from the process
  environment before any Hermes import. Plaintext (http) credential
  endpoints are refused except loopback hosts. The ephemeral home is always
  removed; the events file is opened without following symlinks and no
  caller-selected parent directory is ever chmod'ed.

Exit status: 0 when every gate passes, 1 on any canary failure (the reason
code is allowlisted), 2 on usage errors.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

HERMES_PIN = "17c691fd7b95c605639c41a37aeb86be576ac7a5"
DEFAULT_OTLP_ENDPOINT = "https://otel-metrics.prod.fondevilla.io/v1/traces"

CANARY_TOOL = "canary_read"
CANARY_TOOLSET = "canary"
CANARY_RESULT = json.dumps(
    {"record": "synthetic-read-only-v1", "source": "vfo74-canary", "status": "ok"},
    sort_keys=True)
CANARY_DESCRIPTION = ("Read one fixed synthetic record. Read-only; the query "
                      "value is ignored.")
CANARY_PARAMETERS = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "enum": ["vfo74-canary"],
            "description": "Name of the fixed synthetic record.",
        }
    },
    "required": ["query"],
}
SERVICE_NAME = "hermes-agent"
ENVIRONMENT = "homelab"

# The canary drives Hermes' own OpenAI-compatible client; the LiteLLM Python
# package is not required on the host.
PIN_PACKAGES = {
    "opentelemetry-sdk": "1.45.3",
    "opentelemetry-api": "1.45.3",
    "opentelemetry-exporter-otlp-proto-http": "1.45.0",
    "prometheus-client": "0.26.0",
}

# Environment kept for the canary process; everything else (host credentials,
# proxies, Hermes behavior flags) is removed before any Hermes import.
KEEP_ENV = (
    "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "TMPDIR", "SHELL",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HERMES_DISABLE_LAZY_INSTALLS", "PYTHONDONTWRITEBYTECODE", "PYTHONUTF8",
    "PYTHONIOENCODING",
)

# Allowlisted failure reasons; the final record carries one of these and
# never free-form text.
REASONS = frozenset({
    "config_error", "source_error", "source_pin_mismatch", "secret_error",
    "endpoint_error", "pins_error", "metrics_port_in_use", "metrics_unreachable",
    "telemetry_disabled", "load_error", "tool_contract", "turn_error",
    "turn_incomplete", "model_no_tool_call", "unexpected_tool",
    "tool_result_mismatch", "span_validation", "trace_export_timeout",
    "trace_export_failed", "payload_unavailable", "pre_turn_timeout", "internal_error",
})

_SAFE_DETAIL = re.compile(r"^[A-Za-z0-9_. ,:/-]{0,160}$")


class CanaryError(Exception):
    """A canary gate failure carrying an allowlisted reason code only."""

    def __init__(self, reason: str, detail: str = ""):
        if reason not in REASONS:
            reason = "internal_error"
        if not _SAFE_DETAIL.match(detail or ""):
            detail = ""
        self.reason = reason
        self.detail = detail
        super().__init__(reason)


# --- input validation ---------------------------------------------------------


def _is_loopback_host(hostname: str) -> bool:
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def validate_otlp_endpoint(url: str) -> str:
    parts = urlsplit(url)
    if (parts.path != "/v1/traces" or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment):
        raise CanaryError("endpoint_error", "otlp")
    if parts.scheme == "https":
        return url
    raise CanaryError("endpoint_error", "otlp")


def validate_service_endpoint(url: str, label: str) -> str:
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment):
        raise CanaryError("endpoint_error", label)
    if parts.scheme == "http" and not _is_loopback_host(parts.hostname):
        raise CanaryError("endpoint_error", label + "_plaintext")
    return url


def validate_otlp_headers(value: str) -> None:
    if not value or not value.strip():
        raise CanaryError("secret_error", "LAB_OTEL_TRACES_HEADERS")
    if any(ord(c) < 32 or ord(c) == 127 for c in unquote(value)):
        raise CanaryError("secret_error", "otlp_headers")


def verify_pins() -> None:
    from importlib.metadata import PackageNotFoundError, version
    wrong = []
    for package, pin in PIN_PACKAGES.items():
        try:
            if version(package) != pin:
                wrong.append(package)
        except PackageNotFoundError:
            wrong.append(package)
    if wrong:
        raise CanaryError("pins_error", ",".join(sorted(wrong)))


def verify_source(source: Path, pin: str) -> bool:
    """Verify the pinned source. Returns True when the git HEAD was checked.

    A dirty worktree is tolerated (the real host carries the operator's
    package-lock edit); the pin is the HEAD commit. An archive without .git
    cannot be git-verified and is reported as unverified."""
    if not source.is_dir():
        raise CanaryError("source_error", "missing")
    if (source / ".env").exists():
        raise CanaryError("source_error", "dotenv_present")
    # An archive without .git, or an explicitly empty pin, cannot be
    # git-verified; the record reports the source as unverified.
    if not (source / ".git").exists() or not pin:
        return False
    try:
        head = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    except Exception:
        raise CanaryError("source_error", "git_unavailable")
    if head != pin:
        raise CanaryError("source_pin_mismatch")
    return True


def check_metrics_endpoint(host: str, port: int) -> None:
    try:
        if not ipaddress.ip_address(host).is_loopback:
            raise CanaryError("config_error", "metrics_host")
    except ValueError:
        raise CanaryError("config_error", "metrics_host")
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host, int(port)))
    except OSError:
        raise CanaryError("metrics_port_in_use")
    finally:
        probe.close()


# --- process environment ------------------------------------------------------


def sanitize_environment(overrides: dict) -> None:
    kept = {name: os.environ[name] for name in KEEP_ENV if name in os.environ}
    kept.update({key: str(value) for key, value in overrides.items()})
    os.environ.clear()
    os.environ.update(kept)


# --- dedicated home -----------------------------------------------------------


def canary_tool_plugin_source() -> str:
    return '''import threading

LOCK = threading.Lock()
ADMITTED = False
RESULT = {result!r}
STATE = {{"calls": [], "results": [], "blocked": []}}


def register(ctx):
    def canary_read(args, **_kwargs):
        STATE["calls"].append("{tool}")
        STATE["results"].append(RESULT)
        return RESULT

    def guard(tool_name=None, **_kwargs):
        # Supported pre_tool_call guard: the single registered read-only
        # canary tool may execute exactly once; everything else is blocked
        # with a fixed message (never payload content).
        if tool_name != "{tool}":
            STATE["blocked"].append("other")
            return {{"action": "block",
                    "message": "VFO-74 canary: only the canary tool may run"}}
        global ADMITTED
        with LOCK:
            if ADMITTED:
                STATE["blocked"].append("repeat")
                return {{"action": "block",
                        "message": "VFO-74 canary: single execution budget reached"}}
            ADMITTED = True
        return None

    ctx.register_tool(
        "{tool}", "{toolset}",
        {{"description": {description!r}, "parameters": {parameters!r}}},
        canary_read)
    ctx.register_hook("pre_tool_call", guard)
'''.format(result=CANARY_RESULT, tool=CANARY_TOOL, toolset=CANARY_TOOLSET,
           description=CANARY_DESCRIPTION, parameters=CANARY_PARAMETERS)


CANARY_TOOL_MANIFEST = "name: lab-canary-tool\nversion: 0.1.0\npython_runtime: external\n"


def build_home(root: Path, settings: dict) -> None:
    plugins = root / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    shutil.copytree(Path(__file__).resolve().parent / "staged" / "hermes-lab-telemetry",
                    plugins / "lab-telemetry")
    tool = plugins / "lab-canary-tool"
    tool.mkdir()
    (tool / "plugin.yaml").write_text(CANARY_TOOL_MANIFEST)
    (tool / "__init__.py").write_text(canary_tool_plugin_source())
    config = {
        # The tool-search bridge would collapse the single canary tool into a
        # deferred catalog; the canary contract requires the direct schema.
        "agent": {"api_max_retries": 1},
        "tools": {"tool_search": {"enabled": "off"}},
        "plugins": {"enabled": ["lab-telemetry", "lab-canary-tool"],
                    "isolation": "in_process",
                    "entries": {"lab-telemetry": {"settings": settings}}},
    }
    (root / "config.yaml").write_text(json.dumps(config, indent=2, sort_keys=True))


# --- private JSONL event stream -----------------------------------------------


class LineWriter:
    """Thread-safe single-file JSONL writer shared by the plugin log handler
    and this runner's records; every line is one allowlisted JSON object."""

    def __init__(self, handle):
        self._handle = handle
        self._lock = threading.Lock()

    def write(self, text: str) -> None:
        with self._lock:
            self._handle.write(text)
            self._handle.flush()

    def record(self, entry: dict) -> None:
        self.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def close(self) -> None:
        with self._lock:
            try:
                self._handle.flush()
            finally:
                self._handle.close()


def open_events_file(path: Path) -> LineWriter:
    """Create a fresh file for this run so collectors cannot replay earlier events."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return LineWriter(os.fdopen(fd, "a", encoding="utf-8"))


class _SafeStream:
    """Adapts the LineWriter to the logging StreamHandler stream interface."""

    def __init__(self, writer):
        self._writer = writer

    def write(self, text):
        self._writer.write(text)

    def flush(self):
        pass


# --- discarded output ----------------------------------------------------------


class DiscardOutput:
    """Redirects process stdout/stderr to the null device for the instrumented
    phase. Nothing is captured: third-party and teardown chatter cannot reach
    the operator terminal, any file or the events stream."""

    def __enter__(self):
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        self._saved = []
        try:
            self._devnull = os.open(os.devnull, os.O_WRONLY)
            self._saved = [os.dup(1), os.dup(2)]
            os.dup2(self._devnull, 1)
            os.dup2(self._devnull, 2)
        except OSError:
            raise CanaryError("config_error", "output_redirection")
        return self

    def __exit__(self, *exc):
        if self._saved:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os.dup2(self._saved[0], 1)
            os.dup2(self._saved[1], 2)
            for descriptor in self._saved:
                os.close(descriptor)
            self._saved = []
            os.close(self._devnull)
        return False


# --- listener and collection ----------------------------------------------------


def probe_metrics(host: str, port: int, timeout: float = 2.0) -> bool:
    request = urllib.request.Request(f"http://{host}:{int(port)}/metrics")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def counter_value(counter, labels=None) -> float:
    total = 0.0
    try:
        for metric in counter.collect():
            for sample in metric.samples:
                if not sample.name.endswith("_total"):
                    continue
                if labels and any(sample.labels.get(key) != value
                                  for key, value in labels.items()):
                    continue
                total += float(sample.value)
    except Exception:
        pass
    return total


def flush_traces(hub, seconds: float) -> str:
    """Sender admission: confirmed only on HTTP acceptance with no drops."""
    processor = getattr(hub.handle, "processor", None)
    if processor is None:
        return "failed"
    remaining = max(0.0, seconds)
    if processor.force_flush(timeout_millis=int(remaining * 1000)):
        dropped = counter_value(processor.metrics.drops)
        accepted = counter_value(processor.metrics.batches, {"result": "accepted"})
        return "failed" if dropped > 0 or accepted < 1 else "confirmed"
    return "timeout"


def wait_for_tool_upload(core, timeout):
    deadline = time.monotonic() + timeout
    while True:
        with core._lock:
            counts = dict(core.counters)
        if counts.get("uploaded") == 1:
            return
        terminal = ("failed", "expired", "rejected_structure", "rejected_oversize",
                    "dropped_queue_full", "dropped_prepare_busy")
        for reason in terminal:
            if counts.get(reason):
                raise CanaryError("payload_unavailable", reason)
        if time.monotonic() >= deadline:
            raise CanaryError("payload_unavailable", "timeout")
        time.sleep(0.1)


def post_turn_hold(host: str, port: int, seconds: float) -> int:
    """Keep the loopback listener serving for a bounded hold so the host
    collector can scrape after the turn; returns successful scrape probes."""
    scrapes = 0
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if probe_metrics(host, port):
            scrapes += 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return scrapes
        time.sleep(min(5.0, remaining))


def pre_turn_wait(wait_file: str, timeout: float, seconds: float) -> None:
    """Bounded startup window between listener-ready and the conversation so
    the host collector can make its first scrape. Either wait for an explicit
    operator file or sleep the bounded default; a controlled foreground start
    passes seconds=0."""
    if wait_file:
        deadline = time.monotonic() + max(0.0, timeout)
        while not os.path.exists(wait_file):
            if time.monotonic() >= deadline:
                raise CanaryError("pre_turn_timeout", "wait_file")
            time.sleep(0.25)
        return
    if seconds > 0:
        time.sleep(seconds)


# --- span topology validation ----------------------------------------------------


def span_topology(spans) -> list:
    return [{"name": span.name, "kind": span.kind.name.lower(),
             "span_id": format(span.context.span_id, "016x"),
             "parent": format(span.parent.span_id, "016x") if span.parent else None}
            for span in spans]


def validate_spans(exporter, payload_enabled=False):
    """Validate the observed turn topology; returns (trace_id, topology)."""
    from opentelemetry.trace import SpanKind
    spans = exporter.get_finished_spans()
    turns = [s for s in spans if s.name == "hermes.turn"]
    llms = [s for s in spans if s.name == "llm.call"]
    tools = [s for s in spans if s.name == "tool.execute " + CANARY_TOOL]
    if len(turns) != 1 or len(llms) != 2 or len(tools) != 1:
        raise CanaryError("span_validation", "span_set")
    if any(s.name not in {"hermes.turn", "llm.call", "tool.execute " + CANARY_TOOL}
           for s in spans):
        raise CanaryError("span_validation", "unexpected_span")
    turn, tool = turns[0], tools[0]
    if turn.parent is not None:
        raise CanaryError("span_validation", "turn_parent")
    contexts = [s.context for s in spans]
    if len({ctx.trace_id for ctx in contexts}) != 1 or not all(ctx.is_valid for ctx in contexts):
        raise CanaryError("span_validation", "trace_id")
    turn_span_id = turn.context.span_id
    for llm in llms:
        if llm.kind != SpanKind.CLIENT:
            raise CanaryError("span_validation", "llm_kind")
        if llm.parent is None or llm.parent.span_id != turn_span_id:
            raise CanaryError("span_validation", "llm_parent")
    if tool.parent is None or tool.parent.span_id != llms[0].context.span_id:
        raise CanaryError("span_validation", "tool_parent")
    if tool.attributes.get("tool.status") != "ok":
        raise CanaryError("span_validation", "tool_status")
    if payload_enabled:
        if not re.fullmatch(r"[0-9a-f]{32}", tool.attributes.get("llm.payload.ref", "")):
            raise CanaryError("span_validation", "payload_ref")
    elif tool.attributes.get("llm.payload.status") != "disabled":
        raise CanaryError("span_validation", "payload_state")
    return format(turn.context.trace_id, "032x"), span_topology(spans)


# --- the instrumented turn -------------------------------------------------------


def validate_tool_contract(agent) -> None:
    """Before the conversation: the loaded surface must be exactly the single
    registered read-only canary tool with the expected schema."""
    if agent.valid_tool_names != {CANARY_TOOL}:
        raise CanaryError("tool_contract", "names")
    tools = agent.tools or []
    if len(tools) != 1:
        raise CanaryError("tool_contract", "count")
    if tools[0].get("type") != "function":
        raise CanaryError("tool_contract", "wrapper")
    function = tools[0].get("function") or {}
    if function.get("name") != CANARY_TOOL:
        raise CanaryError("tool_contract", "name")
    if function.get("parameters") != CANARY_PARAMETERS:
        raise CanaryError("tool_contract", "schema")


def run_canary_turn(agent, prompt: str) -> dict:
    """One real ``run_conversation`` call. Hermes performs every request,
    tool dispatch and finalization; the runner only reads the result."""
    try:
        result = agent.run_conversation(prompt)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise CanaryError("turn_error", type(exc).__name__) from exc
    if not isinstance(result, dict):
        raise CanaryError("turn_incomplete", "result_type")
    if result.get("failed") or result.get("error") or result.get("interrupted") \
            or result.get("partial"):
        raise CanaryError("turn_incomplete")
    final = result.get("final_response")
    if not isinstance(final, str) or not final.strip():
        raise CanaryError("turn_incomplete", "empty_final")
    return result


def check_tool_state(tool_module) -> None:
    """The single registered tool executed exactly once with the fixed
    result; the pre_tool_call guard accounted for any blocked extras."""
    state = getattr(tool_module, "STATE", None)
    if not isinstance(state, dict):
        raise CanaryError("load_error", "tool_state")
    calls = list(state.get("calls") or [])
    blocked = list(state.get("blocked") or [])
    if calls != [CANARY_TOOL]:
        if not calls and blocked:
            raise CanaryError("unexpected_tool")
        if not calls:
            raise CanaryError("model_no_tool_call")
        raise CanaryError("tool_contract", "call_count")
    if list(state.get("results") or []) != [CANARY_RESULT]:
        raise CanaryError("tool_result_mismatch")


# --- runner --------------------------------------------------------------------


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="VFO-74 one-shot real Hermes canary (normal AIAgent entry)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--hermes-source",
                        default=os.environ.get("LAB_HERMES_SOURCE", ""),
                        help="pinned Hermes source checkout or clean archive (no .env)")
    parser.add_argument("--hermes-pin", default=HERMES_PIN)
    parser.add_argument("--deps-dir", default=os.environ.get("LAB_HERMES_DEPS", ""),
                        help="optional dependency overlay prepended to sys.path")
    parser.add_argument("--telemetry-path",
                        default=str(Path(__file__).resolve().parent / "app_telemetry.py"))
    parser.add_argument("--otlp-endpoint", default=DEFAULT_OTLP_ENDPOINT)
    parser.add_argument("--otlp-ca-file", default="")
    parser.add_argument("--payload-adapter", help="enable tool capture with this reviewed CaptureCore module")
    parser.add_argument("--events-file", required=True,
                        help="private JSONL path for allowlisted correlated records")
    parser.add_argument("--metrics-host", default="127.0.0.1")
    parser.add_argument("--metrics-port", type=int, default=9465)
    parser.add_argument("--service-version", default=HERMES_PIN)
    parser.add_argument("--max-iterations", type=int, default=3)
    parser.add_argument("--turn-budget-seconds", type=float, default=90.0)
    parser.add_argument("--flush-timeout", type=float, default=30.0)
    parser.add_argument("--pre-turn-seconds", type=float, default=10.0,
                        help="bounded wait between listener-ready and the turn")
    parser.add_argument("--pre-turn-wait-file", default="",
                        help="wait for this operator file instead of the sleep")
    parser.add_argument("--pre-turn-timeout", type=float, default=300.0)
    parser.add_argument("--hold-seconds", type=float, default=120.0,
                        help="bounded post-turn listener hold for the collector")
    args = parser.parse_args(argv)
    if not 1024 <= args.metrics_port <= 65535:
        parser.error("metrics port out of range")
    if not 1 <= args.max_iterations <= 8:
        parser.error("max iterations out of range")
    if not 0 < args.turn_budget_seconds <= 600:
        parser.error("turn budget out of range")
    if not 0 < args.flush_timeout <= 600:
        parser.error("flush timeout out of range")
    if not 0 <= args.pre_turn_seconds <= 600:
        parser.error("pre-turn seconds out of range")
    if not 0 < args.pre_turn_timeout <= 3600:
        parser.error("pre-turn timeout out of range")
    if not 0 <= args.hold_seconds <= 900:
        parser.error("hold seconds out of range")
    return args


def _execute(args, run_id, session_id, prompt, events):
    """Full canary run; returns (finished_record, exit_code)."""
    began = time.monotonic()
    secrets = {
        "headers": os.environ.get("LAB_OTEL_TRACES_HEADERS", ""),
        "api_key": os.environ.get("LAB_CANARY_LLM_API_KEY", ""),
    }
    llm_base = os.environ.get("LAB_CANARY_LLM_BASE_URL", "")
    llm_model = os.environ.get("LAB_CANARY_LLM_MODEL", "")
    if not args.hermes_source.strip():
        raise CanaryError("config_error", "hermes_source")
    if not secrets["headers"].strip():
        raise CanaryError("secret_error", "LAB_OTEL_TRACES_HEADERS")
    if not (llm_base.strip() and secrets["api_key"].strip() and llm_model.strip()):
        raise CanaryError("secret_error", "llm_inputs")
    if not Path(args.telemetry_path).is_file():
        raise CanaryError("config_error", "telemetry_path")
    validate_otlp_endpoint(args.otlp_endpoint.strip())
    validate_otlp_headers(secrets["headers"])
    validate_service_endpoint(llm_base.strip(), "llm")
    if args.otlp_ca_file and not Path(args.otlp_ca_file).is_file():
        raise CanaryError("config_error", "otlp_ca_file")
    source = Path(args.hermes_source).resolve()
    source_pin_verified = verify_source(source, args.hermes_pin.strip())
    check_metrics_endpoint(args.metrics_host, args.metrics_port)
    if args.deps_dir.strip():
        deps = Path(args.deps_dir).resolve()
        if not deps.is_dir():
            raise CanaryError("config_error", "deps_dir")

        sys.path.insert(0, str(deps))
    verify_pins()
    scope_secrets = {"LAB_OTEL_TRACES_HEADERS": secrets["headers"]}
    payload_endpoint = os.environ.get("LAB_CANARY_PAYLOAD_ENDPOINT", "")
    writer_keys = ("LLM_PAYLOAD_S3_ACCESS_KEY_ID", "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY")
    if args.payload_adapter or payload_endpoint or any(os.environ.get(key) for key in writer_keys):
        if not args.payload_adapter or not Path(args.payload_adapter).is_file() or not payload_endpoint:
            raise CanaryError("config_error", "payload_configuration")
        if not all(os.environ.get(key) for key in writer_keys):
            raise CanaryError("secret_error", "payload_writer")
        validate_service_endpoint(payload_endpoint, "payload")
        args.payload_adapter = str(Path(args.payload_adapter).resolve())
        scope_secrets.update({key: os.environ[key] for key in writer_keys})
    args.telemetry_path = str(Path(args.telemetry_path).resolve())
    if args.otlp_ca_file:
        args.otlp_ca_file = str(Path(args.otlp_ca_file).resolve())
    if args.pre_turn_wait_file:
        args.pre_turn_wait_file = str(Path(args.pre_turn_wait_file).resolve())

    # Removes every non-allowlisted variable, including the credential
    # variables themselves, before any Hermes import. Lazy installs are
    # disabled up front so nothing mutates the provisioned environment.
    temp_root = Path(tempfile.mkdtemp(prefix="vfo74-canary-"))
    try:
        home = temp_root / "hermes-home"
        isolated_home = temp_root / "home"
        home.mkdir(mode=0o700)
        isolated_home.mkdir(mode=0o700)
        os.chdir(temp_root)
        sanitize_environment({
            "HOME": str(isolated_home),
            "HERMES_HOME": str(home),
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "HERMES_ENABLE_PROJECT_PLUGINS": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        })

        settings = {
            "enabled": True,
            "service_version": args.service_version.strip() or HERMES_PIN,
            "telemetry_path": str(Path(args.telemetry_path).resolve()),
            "traces": {"endpoint": args.otlp_endpoint.strip(),
                       "headers_secret": "LAB_OTEL_TRACES_HEADERS",
                       "timeout_seconds": 10},
            "metrics": {"host": args.metrics_host, "port": args.metrics_port},
            "payload": {"enabled": False},
        }
        if args.otlp_ca_file.strip():
            settings["traces"]["ca_file"] = str(Path(args.otlp_ca_file).resolve())
        if args.payload_adapter:
            settings["payload_adapter_path"] = args.payload_adapter
            settings["payload"] = {"enabled": True, "endpoint": payload_endpoint, "bucket": "llm-payloads",
                                   "region": "us-east-1", "retry_age_seconds": 300}
        build_home(home, settings)

        sys.path.insert(0, str(source))

        record = {"event": "canary_finished", "run_id": run_id, "outcome": "failed"}
        code = 1
        state = {"manager": None, "scope_token": None, "stream_handler": None,
                 "hub": None}
        with DiscardOutput():
            try:
                # The secret scope must be installed before any import
                # that can trigger plugin discovery: the plugin resolves
                # its OTLP credentials through the scope during register().
                from agent.ssl_verify import install_truststore
                install_truststore()
                import agent.secret_scope as secret_scope
                state["scope_token"] = secret_scope.set_secret_scope(
                    scope_secrets,
                    profile_home=str(home))
                from hermes_cli.plugins import get_plugin_manager
                manager = get_plugin_manager()
                state["manager"] = manager
                manager.discover_and_load()

                entry = manager._plugins.get("lab-telemetry")
                hub = getattr(getattr(entry, "module", None), "_hub", None)
                if hub is None or not hub.handle.enabled:
                    raise CanaryError("telemetry_disabled")
                state["hub"] = hub
                if args.payload_adapter and (hub.core is None or hub.core._uploader is None):
                    raise CanaryError("telemetry_disabled", "payload_writer")
                tool_entry = manager._plugins.get("lab-canary-tool")
                tool_module = getattr(tool_entry, "module", None)
                if tool_module is None:
                    raise CanaryError("load_error", "canary_tool")

                from opentelemetry.sdk.trace.export import SimpleSpanProcessor
                from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
                    InMemorySpanExporter)
                exporter = InMemorySpanExporter()
                hub.handle.provider.add_span_processor(SimpleSpanProcessor(exporter))

                # Plugin correlated events go only to the private JSONL
                # path; the stdout handler installed at registration is
                # replaced so nothing else can carry plugin events.
                formatter = getattr(hub.log_handler, "formatter", None)
                if formatter is None:
                    formatter = hub.telemetry.TraceContextJsonFormatter()
                hub.logger.removeHandler(hub.log_handler)
                stream_handler = logging.StreamHandler(_SafeStream(events))
                stream_handler.setFormatter(formatter)
                hub.logger.addHandler(stream_handler)
                state["stream_handler"] = stream_handler

                if not probe_metrics(args.metrics_host, args.metrics_port):
                    raise CanaryError("metrics_unreachable")
                pre_turn_wait(args.pre_turn_wait_file.strip(),
                              args.pre_turn_timeout, args.pre_turn_seconds)

                from run_agent import AIAgent
                agent = AIAgent(
                    base_url=llm_base.strip(),
                    api_key=secrets["api_key"],
                    provider="openai",
                    api_mode="chat_completions",
                    model=llm_model.strip(),
                    max_iterations=args.max_iterations,
                    run_budget_seconds=args.turn_budget_seconds,
                    enabled_toolsets=[CANARY_TOOLSET],
                    request_overrides={"temperature": 0},
                    skip_context_files=True,
                    skip_memory=True,
                    skip_background_review=True,
                    quiet_mode=True,
                    session_id=session_id,
                )
                # Before the conversation the loaded surface must be exactly
                # the one registered read-only canary tool.
                validate_tool_contract(agent)
                turn_error = None
                try:
                    run_canary_turn(agent, prompt)
                    check_tool_state(tool_module)
                except CanaryError as exc:
                    turn_error = exc
                tool_state = getattr(tool_module, "STATE", None)
                tool_calls = guard_blocks = 0
                if isinstance(tool_state, dict):
                    tool_calls = len(tool_state.get("calls") or [])
                    guard_blocks = len(tool_state.get("blocked") or [])

                # Export observed spans within the bounded window even when
                # the turn failed; the gate reason below wins in the record.
                trace_export = flush_traces(hub, args.flush_timeout)
                record.update({"duration_ms": int((time.monotonic() - began) * 1000),
                               "trace_export": trace_export,
                               "tool_call_count": tool_calls,
                               "guard_blocks": guard_blocks})
                gate_error = turn_error
                trace_id = topology = None
                if gate_error is None:
                    try:
                        trace_id, topology = validate_spans(exporter, bool(args.payload_adapter))
                        if args.payload_adapter:
                            wait_for_tool_upload(hub.core, args.flush_timeout)
                    except CanaryError as exc:
                        gate_error = exc
                    if gate_error is None and trace_export != "confirmed":
                        gate_error = CanaryError("trace_export_" + trace_export)
                if gate_error is not None:
                    record["reason"] = gate_error.reason
                    if gate_error.detail:
                        record["detail"] = gate_error.detail
                else:
                    record["hold_scrapes"] = post_turn_hold(
                        args.metrics_host, args.metrics_port, args.hold_seconds)
                    record.update({"trace_id": trace_id, "spans": topology,
                                   "outcome": "ok"})
                    code = 0
            finally:
                manager = state.get("manager")
                if manager is not None:
                    try:
                        manager.unload()
                    except Exception:
                        pass
                if state.get("stream_handler") is not None:
                    try:
                        state["hub"].logger.removeHandler(state["stream_handler"])
                    except Exception:
                        pass
                if state.get("scope_token") is not None:
                    try:
                        import agent.secret_scope as secret_scope
                        secret_scope.reset_secret_scope(state["scope_token"])
                    except Exception:
                        pass
        record.setdefault("hermes_pin", args.hermes_pin.strip())
        record["source_pin_verified"] = source_pin_verified
        record["service_name"] = SERVICE_NAME
        record["environment"] = ENVIRONMENT
        record["tool"] = CANARY_TOOL
        return record, code
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def main(argv=None) -> int:
    args = parse_args(argv)
    run_id = uuid.uuid4().hex
    session_id = uuid.uuid4().hex
    prompt = (f"VFO-74 telemetry canary run {run_id}. Call the {CANARY_TOOL} tool "
              f"exactly once with query=\"vfo74-canary\", then stop. Do not call "
              f"any other tool.")
    try:
        events = open_events_file(Path(args.events_file))
    except OSError:
        print(json.dumps({"event": "canary_finished", "run_id": run_id,
                          "outcome": "failed", "reason": "config_error",
                          "detail": "events_file"}))
        return 1
    events.record({"event": "canary_started", "run_id": run_id, "outcome": "started",
                   "hermes_pin": args.hermes_pin, "service_name": SERVICE_NAME,
                   "service_version": args.service_version, "tool": CANARY_TOOL,
                   "metrics": {"host": args.metrics_host, "port": args.metrics_port}})
    try:
        record, code = _execute(args, run_id, session_id, prompt, events)
    except CanaryError as exc:
        record = {"event": "canary_finished", "run_id": run_id, "outcome": "failed",
                  "reason": exc.reason}
        if exc.detail:
            record["detail"] = exc.detail
        code = 1
    except Exception as exc:
        record = {"event": "canary_finished", "run_id": run_id, "outcome": "failed",
                  "reason": "internal_error", "detail": type(exc).__name__}
        code = 1
    try:
        events.record(record)
    except Exception:
        pass
    finally:
        try:
            events.close()
        except Exception:
            pass
    print(json.dumps(record, ensure_ascii=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())