"""VFO-74 canary entry point tests: pure helpers plus one real AIAgent turn.

The integration cases drive the real runner as a subprocess against a
loopback mock OpenAI-compatible provider (SSE streaming: one tool call, then
one final completion) and a loopback HTTP OTLP collector. They prove the
normal ``AIAgent.run_conversation`` entry point end to end: plugin discovery,
the real middleware/tool/finalizer path, W3C propagation to both client
requests, span parentage, the allowlisted JSONL stream and the bounded
collector windows. No production provider, gateway or payload store is
contacted; a passing fixture run is not a live acceptance.

    LAB_HERMES_SOURCE=/path/to/pinned/hermes/agent \
    LAB_HERMES_DEPS=/path/to/disposable/deps/overlay \
    PYTHON=/path/to/pinned/venv/bin/python3 \
    bash k8s/apps/workloads/app-instrumentation/tests/run.sh
"""

import json
import os
import pathlib
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COMPONENT = pathlib.Path(__file__).resolve().parents[1]
RUNNER = COMPONENT / "hermes_canary.py"
HERMES_SOURCE = os.environ.get("LAB_HERMES_SOURCE", "")
HERMES_DEPS = os.environ.get("LAB_HERMES_DEPS", "")

if str(COMPONENT) not in sys.path:
    sys.path.insert(0, str(COMPONENT))
import hermes_canary as hc  # noqa: E402

_FIXTURE_HEADERS = "Authorization=Bearer%20canary-fixture-token-0123456789"
_FIXTURE_API_KEY = "canary-fixture-api-key-9876543210"
_FIXTURE_MODEL = "canary-mock-model"
_FINAL_TEXT = "canary turn complete"
_W3C = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _pins_ok():
    from importlib.metadata import PackageNotFoundError, version
    for package, pin in hc.PIN_PACKAGES.items():
        try:
            if version(package) != pin:
                return False
        except PackageNotFoundError:
            return False
    return True


def _agent_importable():
    """Probe: the pinned source (+ optional deps overlay) imports AIAgent."""
    if not HERMES_SOURCE:
        return False
    path = [HERMES_DEPS, HERMES_SOURCE] if HERMES_DEPS else [HERMES_SOURCE]
    with tempfile.TemporaryDirectory() as home:
        env = {"PATH": os.defpath, "HOME": home, "HERMES_HOME": str(pathlib.Path(home) / "profile"),
               "HERMES_DISABLE_LAZY_INSTALLS": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": os.pathsep.join(path)}
        probe = subprocess.run([sys.executable, "-c", "from run_agent import AIAgent"],
                               capture_output=True, timeout=120, env=env, cwd=home)
        return probe.returncode == 0


class CanaryHelperTests(unittest.TestCase):
    """Pure validation/helper gates; no Hermes or network required."""

    def test_otlp_endpoint_https_or_loopback_http(self):
        self.assertEqual(hc.validate_otlp_endpoint(hc.DEFAULT_OTLP_ENDPOINT),
                         hc.DEFAULT_OTLP_ENDPOINT)
        with self.assertRaises(hc.CanaryError):
            hc.validate_otlp_endpoint("http://127.0.0.1:9/v1/traces")
        for bad in ("http://host.example/v1/traces", "https://host/v1/traces?token=x",
                    "https://user:pass@host/v1/traces", "https://host/other",
                    "https://host/v1/traces#frag", "ftp://127.0.0.1/v1/traces",
                    "not-a-url"):
            with self.assertRaises(hc.CanaryError) as ctx:
                hc.validate_otlp_endpoint(bad)
            self.assertEqual(ctx.exception.reason, "endpoint_error")

    def test_service_endpoint_plaintext_only_loopback(self):
        hc.validate_service_endpoint("http://127.0.0.1:8010/v1", "llm")
        hc.validate_service_endpoint("https://llm.example/v1", "llm")
        for bad in ("http://10.0.0.1:8010/v1", "http://llm.example/v1",
                    "ftp://127.0.0.1/v1", "http://user:pass@127.0.0.1/v1",
                    "http://127.0.0.1/v1?x=1", "garbage"):
            with self.assertRaises(hc.CanaryError) as ctx:
                hc.validate_service_endpoint(bad, "llm")
            self.assertEqual(ctx.exception.reason, "endpoint_error")

    def test_header_secret_required_and_control_chars_rejected(self):
        hc.validate_otlp_headers(_FIXTURE_HEADERS)
        for bad in ("", "   ", "Authorization=Bearer%00x"):
            with self.assertRaises(hc.CanaryError) as ctx:
                hc.validate_otlp_headers(bad)
            self.assertEqual(ctx.exception.reason, "secret_error")

    def test_source_pin_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(hc.CanaryError) as ctx:
                hc.verify_source(pathlib.Path(tmp) / "missing", "")
            self.assertEqual(ctx.exception.reason, "source_error")
            # Archive without .git: accepted, reported unverified.
            self.assertFalse(hc.verify_source(pathlib.Path(tmp), "abc"))
            (pathlib.Path(tmp) / ".env").write_text("X=1")
            with self.assertRaises(hc.CanaryError) as ctx:
                hc.verify_source(pathlib.Path(tmp), "")
            self.assertEqual(ctx.exception.detail, "dotenv_present")

    def test_source_git_head_pin_tolerates_dirty_tree(self):
        if not shutil.which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True,
                           capture_output=True)
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
            subprocess.run(["git", "-C", str(root), "commit", "-q", "--allow-empty",
                            "-m", "pin"], check=True, capture_output=True, env=env)
            head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True
                                  ).stdout.strip()
            # The real host carries the operator's package-lock edit: a dirty
            # worktree at the pinned HEAD must pass.
            (root / "package-lock.json").write_text("{}\n")
            self.assertTrue(hc.verify_source(root, head))
            # An explicitly empty pin skips git verification.
            self.assertFalse(hc.verify_source(root, ""))
            with self.assertRaises(hc.CanaryError) as ctx:
                hc.verify_source(root, "0" * 40)
            self.assertEqual(ctx.exception.reason, "source_pin_mismatch")

    def test_metrics_endpoint_must_be_loopback_and_free(self):
        with self.assertRaises(hc.CanaryError) as ctx:
            hc.check_metrics_endpoint("0.0.0.0", _free_port())
        self.assertEqual(ctx.exception.reason, "config_error")
        hc.check_metrics_endpoint("127.0.0.1", _free_port())

    def test_metrics_port_in_use_is_refused(self):
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        with self.assertRaises(hc.CanaryError) as ctx:
            hc.check_metrics_endpoint("127.0.0.1", blocker.getsockname()[1])
        self.assertEqual(ctx.exception.reason, "metrics_port_in_use")

    def test_sanitize_environment_keeps_only_allowlist(self):
        saved = dict(os.environ)

        def restore():
            os.environ.clear()
            os.environ.update(saved)

        self.addCleanup(restore)
        os.environ.clear()
        os.environ.update({"PATH": "/usr/bin", "HOME": "/tmp", "OPENAI_API_KEY": "host-secret",
                           "HTTPS_PROXY": "http://proxy", "LAB_CANARY_LLM_API_KEY": "x",
                           "HERMES_SAFE_MODE": "1", "HERMES_HOME": "/live/profile"})
        hc.sanitize_environment({"HERMES_DISABLE_LAZY_INSTALLS": "1",
                                 "HERMES_HOME": "/tmp/canary-home"})
        self.assertEqual(os.environ.get("PATH"), "/usr/bin")
        self.assertEqual(os.environ.get("HERMES_HOME"), "/tmp/canary-home")
        for removed in ("OPENAI_API_KEY", "HTTPS_PROXY", "LAB_CANARY_LLM_API_KEY",
                        "HERMES_SAFE_MODE"):
            self.assertNotIn(removed, os.environ)

    def test_canary_tool_is_read_only_single_budget_and_guarded(self):
        source = hc.canary_tool_plugin_source()
        namespace = {}
        exec(compile(source, "lab-canary-tool", "exec"), namespace)
        registered = {}

        class Ctx:
            def register_tool(self, name, toolset, schema, handler, **kwargs):
                registered[name] = (toolset, schema, handler)

            def register_hook(self, name, callback):
                registered["_hook_" + name] = callback

        namespace["register"](Ctx())
        self.assertIn(hc.CANARY_TOOL, registered)
        self.assertIn("_hook_pre_tool_call", registered)
        toolset, schema, handler = registered[hc.CANARY_TOOL]
        self.assertEqual(toolset, hc.CANARY_TOOLSET)
        self.assertEqual(schema, {"description": hc.CANARY_DESCRIPTION,
                                  "parameters": hc.CANARY_PARAMETERS})
        guard = registered["_hook_pre_tool_call"]
        # Supported dispatch order: the guard runs before the handler.
        self.assertIsNone(guard(tool_name=hc.CANARY_TOOL))
        self.assertEqual(handler({"query": "anything"}), hc.CANARY_RESULT)
        # The handler stays deterministic whatever the input.
        self.assertEqual(handler({}), hc.CANARY_RESULT)
        self.assertNotIn("error", json.loads(hc.CANARY_RESULT))
        # A second canary call and any foreign tool are blocked with a fixed,
        # bounded message (never payload content).
        fixed_messages = {"VFO-74 canary: only the canary tool may run",
                          "VFO-74 canary: single execution budget reached"}
        repeat = guard(tool_name=hc.CANARY_TOOL)
        self.assertEqual(repeat["action"], "block")
        self.assertIn(repeat["message"], fixed_messages)
        foreign = guard(tool_name="write_file")
        self.assertEqual(foreign["action"], "block")
        self.assertIn(foreign["message"], fixed_messages)
        state = namespace["STATE"]
        self.assertEqual(state["calls"], [hc.CANARY_TOOL, hc.CANARY_TOOL])
        self.assertEqual(state["results"], [hc.CANARY_RESULT, hc.CANARY_RESULT])
        self.assertEqual(state["blocked"], ["repeat", "other"])

    def test_tool_state_gates(self):
        empty = {"calls": [], "results": [], "blocked": []}
        with self.assertRaises(hc.CanaryError) as ctx:
            hc.check_tool_state(type("M", (), {"STATE": empty}))
        self.assertEqual(ctx.exception.reason, "model_no_tool_call")
        blocked = {"calls": [], "results": [], "blocked": ["other"]}
        with self.assertRaises(hc.CanaryError) as ctx:
            hc.check_tool_state(type("M", (), {"STATE": blocked}))
        self.assertEqual(ctx.exception.reason, "unexpected_tool")
        good = {"calls": [hc.CANARY_TOOL], "results": [hc.CANARY_RESULT], "blocked": []}
        self.assertIsNone(hc.check_tool_state(type("M", (), {"STATE": good})))
        wrong = {"calls": [hc.CANARY_TOOL], "results": ["nope"], "blocked": []}
        with self.assertRaises(hc.CanaryError) as ctx:
            hc.check_tool_state(type("M", (), {"STATE": wrong}))
        self.assertEqual(ctx.exception.reason, "tool_result_mismatch")

    def test_build_home_writes_plugins_and_secret_free_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "home"
            root.mkdir()
            settings = {"enabled": True, "traces": {"endpoint": "https://h/v1/traces",
                        "headers_secret": "LAB_OTEL_TRACES_HEADERS"}}
            hc.build_home(root, settings)
            self.assertTrue((root / "plugins" / "lab-telemetry" / "plugin.yaml").is_file())
            self.assertTrue((root / "plugins" / "lab-canary-tool" / "__init__.py").is_file())
            config = json.loads((root / "config.yaml").read_text())
            self.assertEqual(config["tools"]["tool_search"]["enabled"], "off")
            entry = config["plugins"]["entries"]["lab-telemetry"]["settings"]
            self.assertEqual(entry["traces"]["headers_secret"], "LAB_OTEL_TRACES_HEADERS")
            self.assertNotIn("Bearer", (root / "config.yaml").read_text())

    def test_events_file_is_private_and_never_follows_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "nested" / "events.jsonl"
            writer = hc.open_events_file(path)
            writer.record({"event": "canary_started", "run_id": "a"})
            writer.record({"event": "canary_finished", "outcome": "ok"})
            writer.close()
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
            lines = path.read_text().splitlines()
            self.assertEqual([json.loads(x)["event"] for x in lines],
                             ["canary_started", "canary_finished"])
            with self.assertRaises(FileExistsError):
                hc.open_events_file(path)
            self.assertEqual(len(path.read_text().splitlines()), 2)
            # A symlinked events path must be refused, never followed.
            target = pathlib.Path(tmp) / "target.jsonl"
            target.write_text("secret\n")
            link = pathlib.Path(tmp) / "link.jsonl"
            link.symlink_to(target)
            with self.assertRaises(OSError):
                hc.open_events_file(link)
            self.assertEqual(target.read_text(), "secret\n")

    def test_span_topology_validation(self):
        from types import SimpleNamespace

        def span(name, kind, span_id, parent, trace="a" * 32, attrs=None, valid=True):
            return SimpleNamespace(
                name=name, kind=kind, start_time=0,
                context=SimpleNamespace(span_id=span_id, trace_id=int(trace, 16),
                                        is_valid=valid),
                parent=SimpleNamespace(span_id=parent) if parent else None,
                attributes=attrs or {})

        from opentelemetry.trace import SpanKind
        turn = span("hermes.turn", SpanKind.INTERNAL, 0x11, None,
                    attrs={"lab.telemetry.completion": "completed"})
        llm1 = span("llm.call", SpanKind.CLIENT, 0x22, 0x11,
                    attrs={"gen_ai.response.finish_reason": "tool_calls"})
        llm2 = span("llm.call", SpanKind.CLIENT, 0x33, 0x11,
                    attrs={"gen_ai.response.finish_reason": "stop"})
        tool = span("tool.execute " + hc.CANARY_TOOL, SpanKind.INTERNAL, 0x44, 0x22,
                    attrs={"tool.name": hc.CANARY_TOOL, "tool.status": "ok",
                           "llm.payload.status": "disabled"})

        class Exporter:
            def __init__(self, spans):
                self._spans = spans

            def get_finished_spans(self):
                return self._spans

        trace_id, topology = hc.validate_spans(Exporter([turn, llm1, llm2, tool]))
        self.assertEqual(trace_id, "a" * 32)
        self.assertEqual(len(topology), 4)
        by_id = {entry["span_id"]: entry for entry in topology}
        self.assertEqual(by_id["0000000000000044"]["parent"], "0000000000000022")
        # Wrong tool parent, wrong kind, wrong payload state, extra spans.
        bad_tool = span("tool.execute " + hc.CANARY_TOOL, SpanKind.INTERNAL, 0x44, 0x99,
                        attrs={"tool.status": "ok", "llm.payload.status": "disabled"})
        with self.assertRaises(hc.CanaryError) as ctx:
            hc.validate_spans(Exporter([turn, llm1, llm2, bad_tool]))
        self.assertEqual(ctx.exception.reason, "span_validation")
        bad_kind = span("llm.call", SpanKind.INTERNAL, 0x22, 0x11)
        with self.assertRaises(hc.CanaryError):
            hc.validate_spans(Exporter([turn, bad_kind, llm2, tool]))
        no_payload = span("tool.execute " + hc.CANARY_TOOL, SpanKind.INTERNAL, 0x44, 0x22,
                          attrs={"tool.status": "ok"})
        with self.assertRaises(hc.CanaryError):
            hc.validate_spans(Exporter([turn, llm1, llm2, no_payload]))
        with self.assertRaises(hc.CanaryError):
            hc.validate_spans(Exporter([turn, llm1, llm2, tool, turn]))

    def test_canary_error_detail_is_allowlisted(self):
        error = hc.CanaryError("config_error", "missing:LAB_CANARY_LLM_API_KEY")
        self.assertEqual(error.detail, "missing:LAB_CANARY_LLM_API_KEY")
        self.assertEqual(hc.CanaryError("config_error", "Bearer SECRET VALUE!").detail, "")
        self.assertEqual(hc.CanaryError("not-a-reason").reason, "internal_error")


@unittest.skipUnless(hc and _pins_ok(), "pinned runtime unavailable")
@unittest.skipUnless(HERMES_SOURCE, "provide pinned LAB_HERMES_SOURCE")
@unittest.skipUnless(_agent_importable(), "pinned source does not import AIAgent "
                     "(set LAB_HERMES_DEPS to the disposable dependency overlay)")
class CanaryRunnerEndToEndTests(unittest.TestCase):
    """Subprocess runs of the real runner: one actual AIAgent turn each."""

    def setUp(self):
        self.workdir = tempfile.TemporaryDirectory(prefix="vfo74-canary-test-")
        self.addCleanup(self.workdir.cleanup)
        self.events = os.path.join(self.workdir.name, "events.jsonl")
        self.metrics_port = _free_port()
        self.otlp_requests = []
        self.llm_requests = []
        self.tool_mode = "tool"

        class OpenAICompat(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                if self.path != "/v1/chat/completions":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.server.requests.append({
                    "traceparent": self.headers.get("traceparent"),
                    "tracestate": self.headers.get("tracestate"),
                    "auth": self.headers.get("Authorization"),
                    "body": body})
                model = body.get("model", "mock")
                want_usage = bool((body.get("stream_options") or {}).get("include_usage"))
                # Only /chat/completions requests are recorded above.
                n = len(self.server.requests)
                if self.server.tool_mode == "tool" and n == 1:
                    chunks = [
                        {"role": "assistant", "tool_calls": [
                            {"index": 0, "id": "call-1", "type": "function",
                             "function": {"name": hc.CANARY_TOOL, "arguments": ""}}]},
                        {"tool_calls": [{"index": 0, "function": {
                            "arguments": json.dumps({"query": "vfo74-canary"})}}]},
                    ]
                    finish = "tool_calls"
                elif self.server.tool_mode == "wrongtool" and n == 1:
                    chunks = [
                        {"role": "assistant", "tool_calls": [
                            {"index": 0, "id": "call-x", "type": "function",
                             "function": {"name": "write_file", "arguments": "{}"}}]},
                    ]
                    finish = "tool_calls"
                else:
                    chunks = [{"role": "assistant", "content": _FINAL_TEXT}]
                    finish = "stop"
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for delta in chunks:
                        chunk = {"id": "chatcmpl-1", "object": "chat.completion.chunk",
                                 "created": 1, "model": model,
                                 "choices": [{"index": 0, "delta": delta,
                                              "finish_reason": None}]}
                        self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                    finish_chunk = {"id": "chatcmpl-1", "object": "chat.completion.chunk",
                                    "created": 1, "model": model,
                                    "choices": [{"index": 0, "delta": {},
                                                 "finish_reason": finish}]}
                    self.wfile.write(b"data: " + json.dumps(finish_chunk).encode() + b"\n\n")
                    if want_usage:
                        usage_chunk = {"id": "chatcmpl-1", "object": "chat.completion.chunk",
                                       "created": 1, "model": model, "choices": [],
                                       "usage": {"prompt_tokens": 5, "completion_tokens": 7,
                                                 "total_tokens": 12}}
                        self.wfile.write(b"data: " + json.dumps(usage_chunk).encode() + b"\n\n")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.close_connection = True
                    return
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        class OTLP(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.server.requests.append({"path": self.path,
                                             "auth": self.headers.get("Authorization")})
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.llm_port = _free_port()
        self.llm_server = ThreadingHTTPServer(("127.0.0.1", self.llm_port), OpenAICompat)
        self.llm_server.requests = self.llm_requests
        self.llm_server.tool_mode = "tool"
        threading.Thread(target=self.llm_server.serve_forever, daemon=True).start()
        self.addCleanup(self.llm_server.shutdown)
        self.addCleanup(self.llm_server.server_close)

        self.otlp_port = _free_port()
        self.otlp_server = ThreadingHTTPServer(("127.0.0.1", self.otlp_port), OTLP)
        self.cert = os.path.join(self.workdir.name, "cert.pem")
        key = os.path.join(self.workdir.name, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", key,
                        "-out", self.cert, "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, key)
        self.otlp_server.socket = ctx.wrap_socket(self.otlp_server.socket, server_side=True)
        self.otlp_server.requests = self.otlp_requests
        threading.Thread(target=self.otlp_server.serve_forever, daemon=True).start()
        self.addCleanup(self.otlp_server.shutdown)
        self.addCleanup(self.otlp_server.server_close)

    def _env(self, **extra):
        env = {"PATH": os.environ.get("PATH", "/usr/bin"),
               "HOME": self.workdir.name,
               "LAB_OTEL_TRACES_HEADERS": _FIXTURE_HEADERS,
               "LAB_CANARY_LLM_BASE_URL": f"http://127.0.0.1:{self.llm_port}/v1",
               "LAB_CANARY_LLM_API_KEY": _FIXTURE_API_KEY,
               "LAB_CANARY_LLM_MODEL": _FIXTURE_MODEL}
        env.update({key: value for key, value in extra.items() if value is not None})
        return env

    def _run(self, *, env=None, args=None, source=None):
        command = [sys.executable, str(RUNNER),
                   "--hermes-source", source or HERMES_SOURCE,
                   "--events-file", self.events,
                   "--metrics-port", str(self.metrics_port),
                   "--flush-timeout", "20",
                   "--pre-turn-seconds", "0",
                   "--hold-seconds", "2"]
        if HERMES_DEPS:
            command += ["--deps-dir", HERMES_DEPS]
        command += ["--otlp-endpoint", f"https://127.0.0.1:{self.otlp_port}/v1/traces", "--otlp-ca-file", self.cert]
        command += args or []
        return subprocess.run(command, env=env or self._env(), capture_output=True,
                              text=True, timeout=420)

    def _records(self):
        if not os.path.exists(self.events):
            return []
        return [json.loads(line) for line in
                pathlib.Path(self.events).read_text().splitlines() if line.strip()]

    def test_full_real_agent_turn_exports_connected_trace_and_clean_jsonl(self):
        self.llm_server.tool_mode = "tool"
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Discarded-output contract: stdout carries exactly the final record.
        stdout_lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(len(stdout_lines), 1)
        self.assertEqual(result.stderr, "")
        record = json.loads(stdout_lines[0])
        self.assertEqual(record["outcome"], "ok")
        self.assertNotIn("reason", record)
        self.assertEqual(record["trace_export"], "confirmed")
        self.assertEqual(record["tool_call_count"], 1)
        self.assertEqual(record["guard_blocks"], 0)
        self.assertGreaterEqual(record.get("hold_scrapes", 0), 1)
        self.assertIn(record["source_pin_verified"], (True, False))
        self.assertRegex(record["trace_id"], r"^[0-9a-f]{32}$")
        spans = record["spans"]
        self.assertEqual(len(spans), 4)
        by_name = {}
        for entry in spans:
            by_name.setdefault(entry["name"], []).append(entry)
        self.assertEqual(len(by_name["hermes.turn"]), 1)
        self.assertEqual(len(by_name["llm.call"]), 2)
        self.assertEqual(len(by_name["tool.execute " + hc.CANARY_TOOL]), 1)
        turn = by_name["hermes.turn"][0]
        self.assertIsNone(turn["parent"])
        for entry in by_name["llm.call"]:
            self.assertEqual(entry["kind"], "client")
            self.assertEqual(entry["parent"], turn["span_id"])
        tool = by_name["tool.execute " + hc.CANARY_TOOL][0]
        requesting = {entry["span_id"] for entry in by_name["llm.call"]}
        self.assertIn(tool["parent"], requesting)

        # Both client requests reached the provider with W3C IDs from this trace.
        self.assertEqual(len(self.llm_requests), 2)
        seen_span_ids = set()
        for index, request in enumerate(self.llm_requests):
            match = _W3C.match(request["traceparent"] or "")
            self.assertIsNotNone(match, f"request {index}: bad traceparent")
            self.assertEqual(match.group(1), record["trace_id"])
            seen_span_ids.add(match.group(2))
            self.assertTrue(request["auth"], "API key must reach the provider")
        self.assertEqual(seen_span_ids, {entry["span_id"] for entry in by_name["llm.call"]})
        # The tool result the model received back is exactly the fixed record.
        second_messages = self.llm_requests[1]["body"]["messages"]
        tool_messages = [m for m in second_messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(json.loads(tool_messages[0]["content"]),
                         json.loads(hc.CANARY_RESULT))

        self.assertTrue(self.otlp_requests)
        self.assertTrue(all(r["path"] == "/v1/traces" and r["auth"] for r in self.otlp_requests))

        events = self._records()
        names = [event["event"] for event in events]
        self.assertEqual(names[0], "canary_started")
        self.assertEqual(names[-1], "canary_finished")
        self.assertEqual(names.count("llm_completed"), 2)
        self.assertEqual(names.count("tool_completed"), 1)
        self.assertEqual(names.count("turn_completed"), 1)
        self.assertEqual({event.get("trace_id") for event in events if "trace_id" in event},
                         {record["trace_id"]})
        # No credential, prompt or fixed-result body outside the allowlisted stream.
        blob = result.stdout + result.stderr + pathlib.Path(self.events).read_text()
        for needle in (_FIXTURE_API_KEY, _FIXTURE_HEADERS,
                       "canary-fixture-token-0123456789", hc.CANARY_RESULT,
                       "vfo74-canary"):
            self.assertNotIn(needle, blob)

    def test_real_agent_tool_capture_ref_and_readonly_result(self):
        captured = []
        class Writer(BaseHTTPRequestHandler):
            def do_PUT(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                captured.append((self.path, json.loads(body)))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Writer)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        adapter = COMPONENT.parent / "llm-payloads/staged/litellm-integration/llm_payload_capture.py"
        env = self._env(LAB_CANARY_PAYLOAD_ENDPOINT=f"http://127.0.0.1:{server.server_port}",
                        LLM_PAYLOAD_S3_ACCESS_KEY_ID="writer-fixture",
                        LLM_PAYLOAD_S3_SECRET_ACCESS_KEY="fixture-value")
        result = self._run(env=env, args=["--payload-adapter", str(adapter)])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(captured), 1)
        path, data = captured[0]
        event, = [e for e in self._records() if e["event"] == "tool_completed"]
        self.assertEqual(event["llm.payload.ref"], data["payload_id"])
        self.assertEqual(path, f'/llm-payloads/{data["payload_id"]}.json')
        self.assertEqual(event["trace_id"], data["correlation"]["trace_id"])
        self.assertEqual(event["span_id"], data["correlation"]["span_id"])
        self.assertEqual(data["request"]["arguments"], {"query": "vfo74-canary"})
        self.assertEqual(json.loads(data["response"]["result"]), json.loads(hc.CANARY_RESULT))

    def test_model_that_never_calls_the_tool_fails_the_gate(self):
        self.llm_server.tool_mode = "notool"
        result = self._run()
        self.assertEqual(result.returncode, 1)
        record = json.loads(result.stdout)
        self.assertEqual(record["outcome"], "failed")
        self.assertEqual(record["reason"], "model_no_tool_call")
        names = [event["event"] for event in self._records()]
        self.assertIn("turn_completed", names)
        self.assertNotIn("tool_completed", names)

    def test_foreign_tool_call_is_refused_and_fails_the_gate(self):
        self.llm_server.tool_mode = "wrongtool"
        result = self._run()
        self.assertEqual(result.returncode, 1)
        record = json.loads(result.stdout)
        # Hermes refuses the unknown tool name through its own tool-call
        # validation before dispatch; the canary tool never executes and the
        # supported pre_tool_call guard stays untouched (defense in depth).
        self.assertEqual(record["reason"], "model_no_tool_call")
        self.assertEqual(record["tool_call_count"], 0)
        self.assertEqual(record["guard_blocks"], 0)
        self.assertEqual(len(self.llm_requests), 2)
        names = [event["event"] for event in self._records()]
        self.assertNotIn("tool_completed", names)

    def test_missing_otlp_header_secret_is_refused_before_any_call(self):
        env = self._env()
        env.pop("LAB_OTEL_TRACES_HEADERS")
        result = self._run(env=env)
        self.assertEqual(result.returncode, 1)
        record = json.loads(result.stdout)
        self.assertEqual(record["reason"], "secret_error")
        self.assertEqual(self.llm_requests, [])
        self.assertEqual(self.otlp_requests, [])

    def test_plaintext_remote_otlp_endpoint_is_refused(self):
        result = self._run(args=["--otlp-endpoint", "http://remote.example/v1/traces"])
        self.assertEqual(result.returncode, 1)
        record = json.loads(result.stdout)
        self.assertEqual(record["reason"], "endpoint_error")
        self.assertEqual(self.llm_requests, [])
        self.assertEqual(self.otlp_requests, [])

    def test_source_with_dotenv_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            pathlib.Path(tmp, ".env").write_text("HERMES_HOME=/tmp/x\n")
            result = self._run(source=tmp)
        self.assertEqual(result.returncode, 1)
        record = json.loads(result.stdout)
        self.assertEqual(record["reason"], "source_error")
        self.assertEqual(record["detail"], "dotenv_present")

    def test_pre_turn_wait_file_gate_is_bounded(self):
        missing = os.path.join(self.workdir.name, "never-created")
        result = self._run(args=["--pre-turn-wait-file", missing,
                                 "--pre-turn-timeout", "1", "--hold-seconds", "0"])
        self.assertEqual(result.returncode, 1)
        record = json.loads(result.stdout)
        self.assertEqual(record["reason"], "pre_turn_timeout")
        self.assertEqual(self.llm_requests, [])


if __name__ == "__main__":
    unittest.main()