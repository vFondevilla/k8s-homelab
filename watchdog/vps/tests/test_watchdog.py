"""Local validation for the VFO-77 watchdog.

Uses only disposable loopback HTTP sinks, fake credentials and
time/state fixtures. No live lab endpoint, Slack workspace or secret
store is contacted.
"""

import json
import logging
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import importlib.util

MODULE_PATH = Path(__file__).resolve().parents[1] / "watchdog.py"
spec = importlib.util.spec_from_file_location("vps_watchdog", MODULE_PATH)
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)


class FakeClock:
    def __init__(self, start=1_000_000.0):
        self.t = start

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class RecordingNotifier:
    def __init__(self, fail_first=0):
        self.sent = []
        self.fail_first = fail_first

    def send(self, text):
        if self.fail_first > 0:
            self.fail_first -= 1
            return False
        self.sent.append(text)
        return True


class Sink:
    def __init__(self, behavior):
        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                self.server.requests.append((self.command, self.path, body))
                status, body = self.server.behavior(self.command, self.path)
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

            def log_message(self, fmt, *args):
                pass

            def handle_error(self, request, client_address):
                # Timed-out probe tests intentionally close the socket early.
                pass

        class QuietServer(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.server.behavior = behavior
        self.server.requests = []
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def set(self, behavior):
        self.server.behavior = behavior

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def make_config(tmpdir, endpoint_url, mgmt_url, **overrides):
    config = {
        "state_file": os.path.join(tmpdir, "state.json"),
        "maintenance_file": os.path.join(tmpdir, "maintenance"),
        "check_interval_seconds": 60,
        "http_timeout_seconds": 2,
        "recovery_successes": 2,
        "endpoint": {"url": endpoint_url + "/loki/api/v1/push", "fail_threshold": 3},
        "management": {"url": mgmt_url, "fail_threshold": 3},
        "heartbeat": {
            "max_age_seconds": 300,
            "startup_grace_seconds": 0,
            "fail_threshold": 1000,  # isolated unless a test enables it
            "receiver_bind": "127.0.0.1",
            "receiver_port": 0,
        },
        "slack": {"max_per_window": 100, "window_seconds": 300},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            config[key].update(value)
        else:
            config[key] = value
    return config


FAKE_ENV = {
    "VPS_WATCHDOG_SLACK_WEBHOOK_URL": "https://hooks.slack.test/FAKE-WEBHOOK",
    "VPS_WATCHDOG_TELEMETRY_USER": "vps-watchdog",
    "VPS_WATCHDOG_TELEMETRY_PASSWORD": "fake-telemetry-password",
    "VPS_WATCHDOG_HEARTBEAT_TOKEN": "fake-heartbeat-token-with-more-than-32-characters",
}


def ok_sink():
    return lambda method, path: (204, b"")


class WatchdogTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.endpoint_sink = Sink(ok_sink())
        self.addCleanup(self.endpoint_sink.stop)
        self.mgmt_sink = Sink(lambda m, p: (200, b"ok"))
        self.addCleanup(self.mgmt_sink.stop)
        self.clock = FakeClock()
        self.env = patch.dict(os.environ, FAKE_ENV)
        self.env.start()
        self.addCleanup(self.env.stop)

    def build(self, notifier=None, start_receiver=False, **overrides):
        config = make_config(self.tmp.name, self.endpoint_sink.url,
                             self.mgmt_sink.url, **overrides)
        self.notifier = notifier or RecordingNotifier()
        return wd.Watchdog(config, clock=self.clock, notifier=self.notifier,
                           start_receiver=start_receiver)


class TestEndpointThresholds(WatchdogTestBase):
    def test_fires_after_threshold_and_recovers_once(self):
        watchdog = self.build()
        self.endpoint_sink.set(lambda m, p: (503, b"down"))
        for _ in range(2):
            watchdog.tick()
        self.assertEqual(self.notifier.sent, [])
        watchdog.tick()  # third consecutive failure
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("FIRING: telemetry_endpoint", self.notifier.sent[0])
        self.assertIn("backend_error", self.notifier.sent[0])
        watchdog.tick()  # still failing: no duplicate storm
        self.assertEqual(len(self.notifier.sent), 1)
        self.endpoint_sink.set(ok_sink())
        watchdog.tick()
        self.assertEqual(len(self.notifier.sent), 1)  # one success is not enough
        watchdog.tick()
        self.assertEqual(len(self.notifier.sent), 2)
        self.assertIn("RECOVERY: telemetry_endpoint", self.notifier.sent[1])
        watchdog.tick()
        self.assertEqual(len(self.notifier.sent), 2)  # no repeat recovery

    def test_no_duplicate_storm_over_many_ticks(self):
        watchdog = self.build()
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(10):
            watchdog.tick()
        firings = [t for t in self.notifier.sent if "FIRING" in t]
        self.assertEqual(len(firings), 1)

    def test_auth_denial_is_not_healthy(self):
        watchdog = self.build()
        self.endpoint_sink.set(lambda m, p: (401, b"denied"))
        ok, reason, _ = watchdog.probe_endpoint()
        self.assertFalse(ok)
        self.assertEqual(reason, "auth_denied")
        self.endpoint_sink.set(lambda m, p: (405, b"nope"))
        ok, reason, _ = watchdog.probe_endpoint()
        self.assertFalse(ok)
        self.assertEqual(reason, "path_denied")

    def test_bounded_timeout(self):
        watchdog = self.build(http_timeout_seconds=0.5)
        import time as real_time

        def slow(method, path):
            real_time.sleep(2.0)
            return (204, b"")

        self.endpoint_sink.set(slow)
        started = real_time.monotonic()
        ok, reason, _ = watchdog.probe_endpoint()
        elapsed = real_time.monotonic() - started
        self.assertFalse(ok)
        self.assertEqual(reason, "timeout")
        self.assertLess(elapsed, 1.9)

    def test_dns_error_classification(self):
        watchdog = self.build()
        watchdog.config["endpoint"]["url"] = (
            "https://vfo77-nonexistent-host.invalid/loki/api/v1/push")
        ok, reason, _ = watchdog.probe_endpoint()
        self.assertFalse(ok)
        self.assertEqual(reason, "dns_error")

    def test_rejects_non_allowlisted_target(self):
        watchdog = self.build()
        watchdog.config["endpoint"]["url"] = "https://example.test/admin"
        ok, reason, _ = watchdog.probe_endpoint()
        self.assertFalse(ok)
        self.assertEqual(reason, "path_denied")


class TestHeartbeat(WatchdogTestBase):
    def test_startup_grace_delays_missing_heartbeat_alert(self):
        watchdog = self.build(heartbeat={"startup_grace_seconds": 300,
                                         "fail_threshold": 1})
        self.assertTrue(watchdog.check_heartbeat((False, "backend_error", "503"))[0])
        self.clock.advance(301)
        self.assertFalse(watchdog.check_heartbeat((True, "ok", "204"))[0])

    def test_future_heartbeat_timestamp_is_not_healthy(self):
        watchdog = self.build()
        watchdog.state.data["last_heartbeat_ts"] = self.clock.now() + 3600
        ok, reason, _ = watchdog.check_heartbeat((True, "ok", "204"))
        self.assertFalse(ok)
        self.assertEqual(reason, "heartbeat_clock_skew")

    def test_missing_heartbeat_fires_with_reason(self):
        watchdog = self.build(heartbeat={"fail_threshold": 2})
        watchdog.tick()
        self.assertEqual(self.notifier.sent, [])
        watchdog.tick()
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("heartbeat_missing", self.notifier.sent[0])
        self.assertNotIn("tunnel", self.notifier.sent[0])

    def test_tunnel_failure_distinguished_from_missing_heartbeat(self):
        watchdog = self.build(heartbeat={"fail_threshold": 1})
        watchdog.config["endpoint"]["url"] = (
            "https://vfo77-nonexistent-host.invalid/loki/api/v1/push")
        watchdog.tick()
        reasons = [t for t in self.notifier.sent if "heartbeat" in t]
        self.assertEqual(len(reasons), 1)
        self.assertIn("heartbeat_missing_tunnel_suspect", reasons[0])

    def test_management_dns_failure_is_evidence_for_tunnel_suspicion(self):
        watchdog = self.build(heartbeat={"fail_threshold": 1})
        watchdog.config["management"]["url"] = (
            "https://vfo77-management-missing.invalid/health")
        watchdog.tick()
        reasons = [t for t in self.notifier.sent if "heartbeat" in t]
        self.assertIn("heartbeat_missing_tunnel_suspect", reasons[0])

    def test_heartbeat_delivery_clears_check(self):
        watchdog = self.build(heartbeat={"fail_threshold": 1})
        watchdog.record_heartbeat({"schema": wd.HEARTBEAT_SCHEMA,
                                   "source": "central-alerting"})
        watchdog.tick()
        self.assertEqual(self.notifier.sent, [])
        self.clock.advance(301)
        watchdog.tick()
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("heartbeat_missing", self.notifier.sent[0])
        watchdog.record_heartbeat({"schema": wd.HEARTBEAT_SCHEMA,
                                   "source": "central-alerting"})
        watchdog.tick()
        watchdog.tick()
        self.assertIn("RECOVERY: heartbeat", self.notifier.sent[-1])


class TestReceiver(WatchdogTestBase):
    def request(self, method, path, token=None, body=b"{}"):
        import urllib.error
        import urllib.request
        url = f"http://127.0.0.1:{self.watchdog.receiver.port}{path}"
        req = urllib.request.Request(url, data=body if method == "POST" else None,
                                     method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def setUp(self):
        super().setUp()
        self.watchdog = self.build(start_receiver=True)
        self.addCleanup(self.watchdog.receiver.stop)

    def test_heartbeat_auth_and_contract(self):
        body = json.dumps({"schema": wd.HEARTBEAT_SCHEMA,
                           "source": "central-alerting"}).encode()
        status, _ = self.request("POST", "/heartbeat", "wrong-token", body)
        self.assertEqual(status, 401)
        self.assertIsNone(self.watchdog.state.data["last_heartbeat_ts"])
        status, _ = self.request("POST", "/heartbeat",
                                 FAKE_ENV["VPS_WATCHDOG_HEARTBEAT_TOKEN"], body)
        self.assertEqual(status, 202)
        self.assertIsNotNone(self.watchdog.state.data["last_heartbeat_ts"])
        status, _ = self.request("POST", "/heartbeat",
                                 FAKE_ENV["VPS_WATCHDOG_HEARTBEAT_TOKEN"],
                                 b'{"schema":"other/1","source":"x"}')
        self.assertEqual(status, 400)
        status, _ = self.request("POST", "/heartbeat",
                                 FAKE_ENV["VPS_WATCHDOG_HEARTBEAT_TOKEN"],
                                 b'{"schema":"vfo77-heartbeat/1","source":"other"}')
        self.assertEqual(status, 400)
        status, _ = self.request("POST", "/not-heartbeat",
                                 FAKE_ENV["VPS_WATCHDOG_HEARTBEAT_TOKEN"], body)
        self.assertEqual(status, 404)
        status, _ = self.request("PUT", "/heartbeat",
                                 FAKE_ENV["VPS_WATCHDOG_HEARTBEAT_TOKEN"])
        self.assertEqual(status, 405)

    def test_status_requires_auth_and_has_no_secrets(self):
        status, _ = self.request("GET", "/status")
        self.assertEqual(status, 401)
        status, body = self.request("GET", "/status",
                                    FAKE_ENV["VPS_WATCHDOG_HEARTBEAT_TOKEN"])
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        self.assertEqual(snapshot["schema"], "vfo77-status/1")
        for secret in FAKE_ENV.values():
            self.assertNotIn(secret, body.decode())
        status, body = self.request("GET", "/metrics")
        self.assertEqual(status, 200)
        self.assertIn(b"vfo77_watchdog_up 1", body)

    def test_oversized_and_malformed_heartbeat_denied(self):
        token = FAKE_ENV["VPS_WATCHDOG_HEARTBEAT_TOKEN"]
        self.assertEqual(self.request("POST", "/heartbeat", token,
                                      b"x" * (wd.MAX_HEARTBEAT_BODY + 1))[0], 413)
        self.assertEqual(self.request("POST", "/heartbeat", token, b"{")[0], 400)
        self.assertIsNone(self.watchdog.state.data["last_heartbeat_ts"])


class TestSlackDelivery(WatchdogTestBase):
    def test_real_slack_http_sink_and_pending_retry_after_restart(self):
        responses = [500, 200]
        slack_sink = Sink(lambda method, path: (responses.pop(0), b"ok"))
        self.addCleanup(slack_sink.stop)
        first = self.build(notifier=wd.SlackNotifier(slack_sink.url, 1, self.clock))
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(3):
            first.tick()
        self.assertEqual(len(first.state.data["pending"]), 1)
        restarted = self.build(
            notifier=wd.SlackNotifier(slack_sink.url, 1, self.clock))
        self.clock.advance(60)
        restarted.tick()
        self.assertEqual(restarted.state.data["pending"], [])
        self.assertEqual([r[0] for r in slack_sink.server.requests], ["POST", "POST"])
        self.assertEqual(slack_sink.server.requests[0][2],
                         slack_sink.server.requests[1][2])
        self.assertIn(b"FIRING: telemetry_endpoint",
                      slack_sink.server.requests[1][2])

    def test_failed_delivery_is_retried_once(self):
        notifier = RecordingNotifier(fail_first=2)
        watchdog = self.build(notifier=notifier)
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(3):
            watchdog.tick()
        self.assertEqual(notifier.sent, [])
        self.assertEqual(len(watchdog.state.data["pending"]), 1)
        self.clock.advance(60)  # past first backoff
        watchdog.tick()
        self.assertEqual(notifier.sent, [])
        self.clock.advance(120)
        watchdog.tick()
        self.assertEqual(len(notifier.sent), 1)
        self.assertEqual(watchdog.state.data["pending"], [])
        watchdog.tick()
        self.assertEqual(len(notifier.sent), 1)  # no duplicate after success

    def test_retry_does_not_discard_after_many_failures(self):
        notifier = RecordingNotifier(fail_first=5)
        watchdog = self.build(notifier=notifier)
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(3):
            watchdog.tick()
        for _ in range(8):
            self.clock.advance(1000)
            watchdog.tick()
        self.assertTrue(notifier.sent)
        self.assertEqual(watchdog.state.data["pending"], [])

    def test_recovery_waits_behind_failed_firing_delivery(self):
        notifier = RecordingNotifier(fail_first=1)
        watchdog = self.build(notifier=notifier)
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(3):
            watchdog.tick()
        self.endpoint_sink.set(ok_sink())
        watchdog.tick()
        watchdog.tick()
        self.clock.advance(100)
        watchdog.tick()
        self.assertIn("FIRING: telemetry_endpoint", notifier.sent[0])
        self.assertIn("RECOVERY: telemetry_endpoint", notifier.sent[1])

    def test_notifier_object_is_reused_across_restart(self):
        notifier = RecordingNotifier()
        first = self.build(notifier=notifier)
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(3):
            first.tick()
        restarted = self.build(notifier=notifier)
        self.clock.advance(301)
        restarted.tick()
        self.assertEqual(len([s for s in notifier.sent if "FIRING" in s]), 1)

    def test_rate_limit_defers_without_dropping(self):
        watchdog = self.build(
            endpoint={"fail_threshold": 1},
            heartbeat={"fail_threshold": 1},
            slack={"max_per_window": 1, "window_seconds": 300})
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        watchdog.tick()  # endpoint + heartbeat fire together: 2 notes
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertEqual(len(watchdog.state.data["pending"]), 1)
        self.clock.advance(301)
        watchdog.tick()
        self.assertEqual(len(self.notifier.sent), 2)
        self.assertEqual(watchdog.state.data["pending"], [])


class TestStatePersistence(WatchdogTestBase):
    def test_config_requires_private_routes_and_tls_for_tailnet_listener(self):
        config = make_config(self.tmp.name, self.endpoint_sink.url,
                             self.mgmt_sink.url)
        config["endpoint"]["url"] = "https://public.example/loki/api/v1/push"
        path = os.path.join(self.tmp.name, "config.json")
        with open(path, "w") as handle:
            json.dump(config, handle)
        with self.assertRaisesRegex(ValueError, "private IP"):
            wd.load_config(path)
        config["endpoint"]["url"] = "https://100.108.125.31/loki/api/v1/push"
        config["heartbeat"]["receiver_bind"] = "100.108.125.31"
        with open(path, "w") as handle:
            json.dump(config, handle)
        with self.assertRaisesRegex(ValueError, "TLS certificate"):
            wd.load_config(path)
        config["heartbeat"]["tls_cert_file"] = "/etc/vps-watchdog/tls/fullchain.pem"
        config["heartbeat"]["tls_key_file"] = "/etc/vps-watchdog/tls/privkey.pem"
        with open(path, "w") as handle:
            json.dump(config, handle)
        self.assertEqual(wd.load_config(path)["heartbeat"]["receiver_bind"],
                         "100.108.125.31")

    def test_firing_state_survives_restart_without_realert(self):
        notifier = RecordingNotifier()
        watchdog = self.build(notifier=notifier)
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(3):
            watchdog.tick()
        self.assertEqual(len(notifier.sent), 1)
        restarted = self.build(notifier=notifier)  # fresh instance, same state file
        for _ in range(3):
            restarted.tick()
        self.assertEqual(len(notifier.sent), 1)  # no re-fire storm
        self.endpoint_sink.set(ok_sink())
        restarted.tick()
        restarted.tick()
        self.assertEqual(len(notifier.sent), 2)
        self.assertIn("RECOVERY", notifier.sent[1])

    def test_corrupt_state_is_quarantined_not_fatal(self):
        path = os.path.join(self.tmp.name, "state.json")
        with open(path, "w") as handle:
            handle.write("{not json")
        watchdog = self.build()
        self.assertTrue(os.path.exists(f"{path}.corrupt"))
        self.assertEqual(watchdog.state.data["checks"], {})

    def test_atomic_state_file_is_private(self):
        watchdog = self.build()
        watchdog.state.save()
        self.assertEqual(os.stat(watchdog.config["state_file"]).st_mode & 0o777, 0o600)


class TestMaintenance(WatchdogTestBase):
    def test_suppression_and_exit_realert(self):
        maintenance = os.path.join(self.tmp.name, "maintenance")
        watchdog = self.build()
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        open(maintenance, "w").close()
        for _ in range(4):
            watchdog.tick()
        self.assertEqual(self.notifier.sent, [])
        self.assertTrue(watchdog.state.data["checks"]["telemetry_endpoint"]["firing"])
        self.assertTrue(watchdog.state.data["maintenance_active"])
        os.remove(maintenance)
        watchdog.tick()
        texts = "\n".join(self.notifier.sent)
        self.assertIn("maintenance mode ended", texts)
        self.assertIn("FIRING (post-maintenance): telemetry_endpoint", texts)
        watchdog.tick()
        self.assertEqual(len(self.notifier.sent), 2)  # sent once only


class TestSecretHygiene(WatchdogTestBase):
    def test_no_raw_secrets_in_logs(self):
        watchdog = self.build()
        for secret in FAKE_ENV.values():
            wd.REDACTOR.register(secret)
        import io
        buffer = io.StringIO()
        stream = logging.StreamHandler(buffer)
        stream.addFilter(wd.REDACTOR)
        logger = logging.getLogger("vps-watchdog")
        logger.addHandler(stream)
        self.addCleanup(lambda: logger.removeHandler(stream))
        self.endpoint_sink.set(lambda m, p: (500, b"x"))
        for _ in range(4):
            watchdog.tick()
        failing = wd.SlackNotifier("http://127.0.0.1:9/slack", 1, self.clock)
        failing.send("probe again")
        for secret in FAKE_ENV.values():
            logger.warning("secret hygiene fixture %s", secret)
        output = buffer.getvalue()
        for secret in FAKE_ENV.values():
            self.assertNotIn(secret, output)


if __name__ == "__main__":
    unittest.main()
