#!/usr/bin/env python3
"""VFO-77 independent lab watchdog.

Runs directly on the VPS and is independent of the management Kubernetes
cluster, TrueNAS, Garage and the central Alertmanager. It observes:

  * the private telemetry write endpoint (authenticated POST probe of an
    allowlisted path from the VFO-63 write-proxy contract),
  * management reachability (an operator-configured GET URL),
  * a heartbeat POST emitted by the central alerting pipeline (VFO-76
    contract, see README.md).

State is persisted locally so alerts do not re-fire after a restart.
Notifications go directly to Slack via a locally provisioned webhook.
The heartbeat/status receiver binds a private (tailnet) address only;
no public endpoint is created.

Secrets come from the environment (systemd EnvironmentFile) and are
never logged: a redacting filter scrubs every configured secret value
from all log records.
"""

import argparse
import base64
from datetime import datetime
import hmac
import ipaddress
import json
import logging
import os
import queue
import re
import socket
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_HEARTBEAT_BODY = 4096
DEFAULT_RECOVERY_SUCCESSES = 2
REQUEST_SLOTS = {lane: threading.BoundedSemaphore(1)
                 for lane in ("default", "telemetry", "management", "slack")}

log = logging.getLogger("vps-watchdog")


class SecretRedactingFilter(logging.Filter):
    """Scrub registered secret values from every log record."""

    def __init__(self):
        super().__init__()
        self._secrets = set()
        self._lock = threading.Lock()

    def register(self, value):
        if value and len(value) >= 6:
            with self._lock:
                self._secrets.add(value)

    def redact(self, text):
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            text = text.replace(secret, "***REDACTED***")
        return text

    def filter(self, record):
        record.msg = self.redact(str(record.msg))
        if record.args:
            record.args = tuple(
                self.redact(str(a)) if isinstance(a, str) else a
                for a in record.args
            )
        return True


REDACTOR = SecretRedactingFilter()


class Clock:
    def now(self):
        return time.time()


def classify_request_error(exc):
    """Map a failed urllib request to a bounded reason code."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        if 200 <= code < 300:
            return "ok", None
        if code in (401, 403):
            return "auth_denied", f"HTTP {code}"
        if code in (404, 405):
            return "path_denied", f"HTTP {code}"
        if 500 <= code < 600:
            return "backend_error", f"HTTP {code}"
        return f"http_error_{code}", f"HTTP {code}"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, socket.gaierror):
        return "dns_error", str(reason)
    if isinstance(reason, ssl.SSLError):
        return "tls_error", str(reason)
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "timeout", str(reason)
    if isinstance(reason, ConnectionRefusedError):
        return "connect_refused", str(reason)
    if isinstance(reason, OSError):
        return "network_error", str(reason)
    return "network_error", str(reason)


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect may forward credentials or turn a login page into a false
        # healthy result. Routes are explicit and must answer directly.
        return None


def _http_request(url, method, timeout, headers=None, body=None):
    request = urllib.request.Request(url, data=body, method=method)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        # Never route private telemetry or Slack requests through ambient proxy
        # environment variables on the VPS.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirects())
        with opener.open(request, timeout=timeout) as response:
            if 200 <= response.status < 300:
                return True, "ok", f"HTTP {response.status}"
            return False, f"http_error_{response.status}", f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        kind, detail = classify_request_error(exc)
        return kind == "ok", kind, detail
    except (urllib.error.URLError, OSError) as exc:
        kind, detail = classify_request_error(exc)
        return False, kind, detail


def http_request(url, method, timeout, headers=None, body=None, lane="default"):
    """Total deadline including DNS; at most one outstanding worker per lane.

    Socket timeouts alone do not bound DNS. A stuck resolver occupies its lane
    until it returns, without accumulating threads or blocking heartbeat/Slack
    handling. Restart clears a persistently stuck lane.
    """
    slot = REQUEST_SLOTS[lane]
    if not slot.acquire(blocking=False):
        return False, "timeout", "previous network request still running"
    result = queue.Queue(maxsize=1)
    def request_worker():
        try:
            try:
                outcome = _http_request(url, method, timeout, headers, body)
            except Exception:
                outcome = (False, "network_error", "request failed")
        finally:
            slot.release()
        result.put(outcome)
    threading.Thread(target=request_worker, daemon=True).start()
    try:
        return result.get(timeout=timeout)
    except queue.Empty:
        return False, "timeout", "network deadline exceeded"


class StateStore:
    """JSON state file with atomic replace so restarts never lose state."""

    def __init__(self, path):
        self.path = path
        self.data = self._defaults()

    @staticmethod
    def _defaults():
        return {
            "checks": {},
            "last_heartbeat_ts": None,
            "pending": [],
            "sent_times": [],
            "maintenance_active": False,
            "suppressed": [],
        }

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if not isinstance(loaded, dict):
                raise ValueError("state root must be an object")
            merged = self._defaults()
            merged.update(loaded)
            self.data = merged
        except FileNotFoundError:
            self.data = self._defaults()
        except (ValueError, OSError) as exc:
            backup = f"{self.path}.corrupt"
            try:
                os.replace(self.path, backup)
            except OSError:
                pass
            log.warning("state file unreadable, starting fresh (backup: %s): %s",
                        backup, exc)
            self.data = self._defaults()
        return self.data

    def save(self):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".watchdog-", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


class SlackNotifier:
    """Direct Slack webhook delivery with bounded timeout and retries."""

    def __init__(self, webhook_url, timeout, clock):
        self.webhook_url = webhook_url
        self.timeout = timeout
        self.clock = clock

    def send(self, text):
        if not self.webhook_url:
            log.error("slack webhook not configured; cannot deliver notification")
            return False
        from urllib.parse import urlsplit
        target = urlsplit(self.webhook_url)
        if target.scheme != "https" and target.hostname not in (
                "127.0.0.1", "localhost", "::1"):
            log.error("slack webhook must use HTTPS")
            return False
        payload = json.dumps({"text": text}).encode("utf-8")
        ok, reason, detail = http_request(
            self.webhook_url, "POST", self.timeout,
            headers={"Content-Type": "application/json"}, body=payload, lane="slack")
        if ok:
            return True
        log.warning("slack delivery failed: %s (%s)", reason, detail)
        return False


class HeartbeatReceiver:
    """Private authenticated receiver: POST /heartbeat, GET /status.

    Binds only the configured private address (tailnet IP by default).
    Never bind 0.0.0.0. Metrics are private by network binding/ACL.
    """

    def __init__(self, bind, port, token, on_heartbeat, status_provider,
                 metrics_provider, tls_cert_file=None, tls_key_file=None):
        self.bind = bind
        self.port = port
        self.token = token
        self.on_heartbeat = on_heartbeat
        self.status_provider = status_provider
        self.metrics_provider = metrics_provider
        self.tls_cert_file = tls_cert_file
        self.tls_key_file = tls_key_file
        self.server = None
        self.thread = None

    def start(self):
        if len(self.token) < 32:
            raise ValueError("heartbeat bearer token must be at least 32 characters")
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def setup(self):
                super().setup()
                self.connection.settimeout(5)

            def log_message(self, fmt, *args):
                # BaseHTTPRequestHandler includes arbitrary request paths and
                # malformed request text. Do not retain client-supplied data.
                pass

            def _authorized(self):
                provided = self.headers.get("Authorization", "")
                if not receiver.token:
                    return False
                return hmac_compare(provided, f"Bearer {receiver.token}")

            def _respond(self, code, body=b"{}"):
                log.info("receiver response: HTTP %s", code)
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path != "/heartbeat":
                    self._respond(404)
                    return
                if not self._authorized():
                    log.warning("receiver: heartbeat rejected (auth)")
                    self._respond(401)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length <= 0 or length > MAX_HEARTBEAT_BODY:
                    self._respond(413 if length > MAX_HEARTBEAT_BODY else 400)
                    return
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    self._respond(400)
                    return
                try:
                    receiver.on_heartbeat(payload)
                except (ValueError, TypeError, KeyError):
                    self._respond(400)
                    return
                self._respond(202, json.dumps({"status": "accepted"}).encode())

            def do_GET(self):
                if self.path == "/metrics":
                    body = receiver.metrics_provider().encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; version=0.0.4")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path != "/status":
                    self._respond(404)
                    return
                if not self._authorized():
                    self._respond(401)
                    return
                body = json.dumps(receiver.status_provider()).encode()
                self._respond(200, body)

            def do_PUT(self):
                self._respond(405)

            do_DELETE = do_PUT
            do_PATCH = do_PUT

        server_type = ThreadingHTTPServer
        if ":" in self.bind:
            class IPv6ThreadingHTTPServer(ThreadingHTTPServer):
                address_family = socket.AF_INET6
            server_type = IPv6ThreadingHTTPServer
        self.server = server_type((self.bind, self.port), Handler)
        self.server.daemon_threads = True
        if self.tls_cert_file and self.tls_key_file:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.tls_cert_file, self.tls_key_file)
            # Defer the TLS handshake to the request thread, whose socket has
            # a timeout. A client that never handshakes must not stall accept().
            self.server.socket = context.wrap_socket(self.server.socket,
                server_side=True, do_handshake_on_connect=False)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        return self

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def hmac_compare(provided, expected):
    return hmac.compare_digest(provided.encode("utf-8", "replace"),
                               expected.encode("utf-8", "replace"))


class Watchdog:
    def __init__(self, config, clock=None, notifier=None, start_receiver=True):
        self.config = config
        self.clock = clock or Clock()
        self.state = StateStore(config["state_file"])
        self.state.load()
        self.lock = threading.RLock()
        self.tick_lock = threading.Lock()
        self.started_at = self.clock.now()
        self.notifier = notifier if notifier is not None else SlackNotifier(
            os.environ.get("VPS_WATCHDOG_SLACK_WEBHOOK_URL", ""),
            config["http_timeout_seconds"], self.clock)
        self.receiver = None
        if start_receiver:
            hb = config["heartbeat"]
            token = os.environ.get("VPS_WATCHDOG_HEARTBEAT_TOKEN", "")
            if token:
                self.receiver = HeartbeatReceiver(
                    hb["receiver_bind"], hb["receiver_port"], token,
                    self.record_heartbeat, self.status_snapshot,
                    self.metrics, hb.get("tls_cert_file"),
                    hb.get("tls_key_file")).start()
            else:
                log.warning("heartbeat token not set; receiver disabled")

    # -- heartbeat -------------------------------------------------------

    def record_heartbeat(self, payload):
        with self.lock:
            # Alertmanager's native webhook is driven by Prometheus rule
            # evaluation and actual alert delivery, not a separate cron job.
            if (not isinstance(payload, dict) or payload.get("version") != "4"
                    or payload.get("receiver") != "vps-watchdog"
                    or payload.get("status") != "firing"
                    or payload.get("truncatedAlerts", 0) != 0):
                raise ValueError("expected a Watchdog webhook")
            alerts = payload.get("alerts")
            if not isinstance(alerts, list) or not 1 <= len(alerts) <= 8:
                raise ValueError("expected bounded Watchdog alerts")
            deadlines = []
            for alert in alerts:
                if (not isinstance(alert, dict) or alert.get("status") != "firing"
                        or not isinstance(alert.get("labels"), dict)
                        or alert["labels"].get("alertname") != "Watchdog"):
                    raise ValueError("only firing Watchdog alerts are accepted")
                if not isinstance(alert.get("endsAt"), str):
                    raise ValueError("heartbeat requires an expiry timestamp")
                # Alertmanager 0.28 sends the zero timestamp for firing alerts.
                # Its own alert timeout stops delivery after Prometheus stops
                # refreshing the alert; our receive-age timeout then expires.
                if alert["endsAt"] == "0001-01-01T00:00:00Z":
                    deadlines.append(self.clock.now()+self.config["heartbeat"]["max_age_seconds"])
                    continue
                deadline = datetime.fromisoformat(alert["endsAt"].replace("Z", "+00:00"))
                if deadline.tzinfo is None or deadline.timestamp() <= self.clock.now():
                    raise ValueError("heartbeat alert has expired")
                deadlines.append(deadline.timestamp())
            self.state.data["last_heartbeat_ts"] = self.clock.now()
            self.state.data["last_heartbeat_valid_until"] = min(deadlines)
            self.state.save()

    # -- checks ----------------------------------------------------------

    def probe_endpoint(self):
        cfg = self.config["endpoint"]
        from urllib.parse import urlsplit
        parsed = urlsplit(cfg["url"])
        allowed = {"/v1/traces", "/v1/metrics", "/v1/logs",
                   "/api/v1/write", "/loki/api/v1/push"}
        if (parsed.path not in allowed or parsed.query or parsed.fragment
                or parsed.username or parsed.password
                or (parsed.scheme != "https" and parsed.hostname not in
                    ("127.0.0.1", "localhost", "::1"))):
            return False, "path_denied", "endpoint URL is not an allowed private write route"
        user = os.environ.get("VPS_WATCHDOG_TELEMETRY_USER", "")
        password = os.environ.get("VPS_WATCHDOG_TELEMETRY_PASSWORD", "")
        auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        ok, reason, detail = http_request(
            cfg["url"], "POST", self.config["http_timeout_seconds"],
            headers={
                "Authorization": f"Basic {auth}",
                "Content-Type": "application/json",
            },
            body=cfg.get("probe_body", '{"streams":[]}').encode(), lane="telemetry")
        return ok, reason, detail

    def probe_management(self):
        cfg = self.config["management"]
        ok, reason, detail = http_request(
            cfg["url"], "GET", self.config["http_timeout_seconds"], lane="management")
        return ok, reason, detail

    def check_heartbeat(self, endpoint_result, management_result=None):
        hb = self.config["heartbeat"]
        last = self.state.data.get("last_heartbeat_ts")
        now = self.clock.now()
        if last is not None and last > now:
            return False, "heartbeat_clock_skew", "last accepted heartbeat timestamp is in the future"
        valid_until = self.state.data.get("last_heartbeat_valid_until", 0)
        if last is not None and (now - last) <= hb["max_age_seconds"] and now < valid_until:
            return True, "ok", f"age {int(now - last)}s"
        already_firing = self.state.data["checks"].get("heartbeat", {}).get("firing", False)
        if (not already_firing and last is None
                and now - self.started_at < hb.get("startup_grace_seconds", 0)):
            return True, "startup_grace", "waiting for first central heartbeat"
        path_results = [endpoint_result]
        if management_result is not None:
            path_results.append(management_result)
        if any(reason in ("dns_error", "tls_error", "timeout",
                          "connect_refused", "network_error")
               for _, reason, _ in path_results):
            return False, "heartbeat_missing_tunnel_suspect", \
                "no heartbeat and a private endpoint or management route is failing"
        return False, "heartbeat_missing", \
            f"last heartbeat age {int(now - last) if last is not None else 'never'}s"

    # -- transitions and notifications ------------------------------------

    def _check_config(self, name):
        return self.config[{
            "telemetry_endpoint": "endpoint",
            "management": "management",
            "heartbeat": "heartbeat",
        }[name]]

    def _check_state(self, name):
        checks = self.state.data["checks"]
        if name not in checks:
            checks[name] = {"consecutive_failures": 0,
                            "consecutive_successes": 0,
                            "firing": False, "notified": False,
                            "reason": None, "since": None}
        return checks[name]

    def _enqueue(self, kind, check_name, text):
        self.state.data["pending"].append({
            "id": f"{check_name}:{kind}:{self.clock.now()}",
            "kind": kind,
            "check": check_name,
            "text": text,
            "attempts": 0,
            "next_attempt_at": self.clock.now(),
            "created_at": self.clock.now(),
        })

    def _rate_limited(self):
        slack = self.config["slack"]
        window = slack["window_seconds"]
        cutoff = self.clock.now() - window
        self.state.data["sent_times"] = [
            t for t in self.state.data["sent_times"] if t > cutoff]
        return len(self.state.data["sent_times"]) >= slack["max_per_window"]

    def _flush_pending(self):
        while True:
            with self.lock:
                pending = self.state.data["pending"]
                now = self.clock.now()
                if not pending or os.path.exists(self._maintenance_path()):
                    return
                note = pending[0]
                if note["next_attempt_at"] > now:
                    return
                if self._rate_limited():
                    note["next_attempt_at"] = now + 30
                    self.state.save()
                    return
            # No network operation holds the state lock: a slow Slack/DNS
            # response must not block heartbeat persistence or metrics.
            delivered = self.notifier.send(note["text"])
            with self.lock:
                if delivered:
                    self.state.data["sent_times"].append(self.clock.now())
                    self.state.data["pending"].pop(0)
                    log.info("slack delivered: %s/%s", note["check"], note["kind"])
                else:
                    note["attempts"] += 1
                    backoff = min(900, 15 * (2 ** min(note["attempts"], 6)))
                    note["next_attempt_at"] = self.clock.now() + backoff
                # Persist each success before sending another notice. A crash
                # can duplicate only the current in-flight webhook.
                self.state.save()
                if not delivered:
                    return

    def _apply_result(self, name, result):
        ok, reason, detail = result
        cfg = self._check_config(name)
        state = self._check_state(name)
        recovery_needed = self.config.get("recovery_successes",
                                          DEFAULT_RECOVERY_SUCCESSES)
        if ok:
            state["consecutive_failures"] = 0
            state["consecutive_successes"] += 1
            if (state["firing"]
                    and state["consecutive_successes"] >= recovery_needed):
                state["firing"] = False
                state["notified"] = False
                state["reason"] = None
                state["since"] = None
                self._enqueue("recovery", name,
                              f"[watchdog] RECOVERY: {name} is healthy again "
                              f"({detail})")
        else:
            state["consecutive_successes"] = 0
            state["consecutive_failures"] += 1
            state["reason"] = reason
            state["since"] = state["since"] or self.clock.now()
            if (not state["firing"]
                    and state["consecutive_failures"]
                    >= cfg["fail_threshold"]):
                state["firing"] = True
                state["notified"] = True
                self._enqueue("firing", name,
                              f"[watchdog] FIRING: {name} failed "
                              f"{state['consecutive_failures']}x "
                              f"(reason={reason}; {detail})")

    def _maintenance_path(self):
        return self.config.get("maintenance_file",
                               "/etc/vps-watchdog/maintenance")

    def tick(self):
        # Serialise tick callers, independently of receiver/state access.
        with self.tick_lock:
            endpoint = self.probe_endpoint()
            management = self.probe_management()
            with self.lock:
                results = self._record_results_locked(endpoint, management)
                self.state.save()
            self._flush_pending()
            with self.lock:
                self.state.data["last_tick_completed_ts"] = self.clock.now()
                self.state.save()
            return results

    def _record_results_locked(self, endpoint, management):
        maintenance = os.path.exists(self._maintenance_path())
        leaving_maintenance = not maintenance and self.state.data["maintenance_active"]
        if maintenance and not self.state.data["maintenance_active"]:
            log.info("maintenance mode entered; notifications suppressed")
        self.state.data["maintenance_active"] = maintenance
        if leaving_maintenance:
            self._enqueue("info", "maintenance",
                          "[watchdog] maintenance mode ended; re-alerting "
                          "any checks still in a failing state")
        results = {
            "telemetry_endpoint": endpoint,
            "management": management,
            "heartbeat": self.check_heartbeat(endpoint, management),
        }
        for name, result in results.items():
            self._apply_result(name, result)
        if leaving_maintenance:
            for name, state in self.state.data["checks"].items():
                if state["firing"] and not any(
                        n["check"] == name and n["kind"] == "firing"
                        for n in self.state.data["pending"]):
                    self._enqueue("firing", name,
                                  f"[watchdog] FIRING (post-maintenance): "
                                  f"{name} still failing "
                                  f"(reason={state['reason']})")
        if maintenance:
            for note in self.state.data["pending"]:
                self.state.data["suppressed"].append(note["id"])
            self.state.data["pending"] = []
            self.state.data["suppressed"] = self.state.data["suppressed"][-100:]
        return results

    def status_snapshot(self):
        with self.lock:
            return self._status_snapshot_locked()

    def _status_snapshot_locked(self):
        return {
            "schema": "vfo77-status/1",
            "time": self.clock.now(),
            "maintenance": self.state.data["maintenance_active"],
            "last_heartbeat_ts": self.state.data.get("last_heartbeat_ts"),
            "last_tick_completed_ts": self.state.data.get("last_tick_completed_ts", 0),
            "checks": {
                name: {"firing": state["firing"], "reason": state["reason"],
                       "consecutive_failures": state["consecutive_failures"]}
                for name, state in self.state.data["checks"].items()
            },
            "pending_notifications": len(self.state.data["pending"]),
        }

    def metrics(self):
        snapshot = self.status_snapshot()
        lines = ["# HELP vfo77_watchdog_up Watchdog process is serving requests.",
                 "# TYPE vfo77_watchdog_up gauge", "vfo77_watchdog_up 1",
                 "# HELP vfo77_watchdog_pending_notifications Durable queued notifications.",
                 "# TYPE vfo77_watchdog_pending_notifications gauge",
                 f"vfo77_watchdog_pending_notifications {snapshot['pending_notifications']}",
                 "# HELP vfo77_watchdog_last_heartbeat_timestamp_seconds Last accepted heartbeat timestamp.",
                 "# TYPE vfo77_watchdog_last_heartbeat_timestamp_seconds gauge"]
        lines.append(f"vfo77_watchdog_last_heartbeat_timestamp_seconds {snapshot['last_heartbeat_ts'] or 0}")
        lines.extend(("# HELP vfo77_watchdog_last_tick_timestamp_seconds Last completed observation and notification cycle.",
                      "# TYPE vfo77_watchdog_last_tick_timestamp_seconds gauge",
                      f"vfo77_watchdog_last_tick_timestamp_seconds {snapshot['last_tick_completed_ts']}"))
        for name, state in snapshot["checks"].items():
            safe = re.sub(r"[^a-zA-Z0-9_]", "_", name)
            lines.extend((f"vfo77_watchdog_check_firing{{check=\"{safe}\"}} {int(state['firing'])}",
                          f"vfo77_watchdog_check_consecutive_failures{{check=\"{safe}\"}} {state['consecutive_failures']}"))
        return "\n".join(lines) + "\n"

    def run(self):
        interval = self.config["check_interval_seconds"]
        while True:
            started = self.clock.now()
            try:
                self.tick()
            except Exception:  # keep the observer alive; log without secrets
                log.exception("tick failed")
            elapsed = self.clock.now() - started
            time.sleep(max(1.0, interval - elapsed))


def load_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        config = json.load(handle)
    for key in ("state_file", "check_interval_seconds",
                "http_timeout_seconds", "endpoint", "management",
                "heartbeat", "slack"):
        if key not in config:
            raise ValueError(f"config missing required key: {key}")
    for name in ("endpoint", "management"):
        check = config[name]
        if not isinstance(check.get("fail_threshold"), int) or check["fail_threshold"] < 1:
            raise ValueError(f"{name}.fail_threshold must be a positive integer")
        from urllib.parse import urlsplit
        parsed = urlsplit(check["url"])
        host = parsed.hostname or ""
        loopback = host in ("localhost", "127.0.0.1", "::1")
        try:
            address = ipaddress.ip_address(host)
            private_host = (address.is_private or address in
                            ipaddress.ip_network("100.64.0.0/10"))
        except ValueError:
            private_host = host.endswith(".ts.net")
        if (parsed.scheme != "https" and not loopback) or not (loopback or private_host) or (
                parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError(f"{name}.url must use HTTPS and a private IP or .ts.net host")
    hb = config["heartbeat"]
    for key in ("max_age_seconds", "fail_threshold", "receiver_bind", "receiver_port"):
        if key not in hb:
            raise ValueError(f"heartbeat missing required key: {key}")
    if hb["receiver_bind"] in ("0.0.0.0", "::", ""):
        raise ValueError("heartbeat receiver must bind a specific private address")
    try:
        bind_ip = ipaddress.ip_address(hb["receiver_bind"])
    except ValueError as exc:
        raise ValueError("heartbeat.receiver_bind must be a numeric interface address") from exc
    loopback_bind = bind_ip.is_loopback
    tailnet_bind = (bind_ip in ipaddress.ip_network("100.64.0.0/10")
                    if bind_ip.version == 4 else
                    bind_ip in ipaddress.ip_network("fd7a:115c:a1e0::/48"))
    if not loopback_bind and not tailnet_bind:
        raise ValueError("heartbeat receiver must bind a loopback or Tailscale address")
    if not loopback_bind and not (
            hb.get("tls_cert_file") and hb.get("tls_key_file")):
        raise ValueError("non-loopback heartbeat receiver requires a TLS certificate and key")
    if bool(hb.get("tls_cert_file")) != bool(hb.get("tls_key_file")):
        raise ValueError("heartbeat TLS certificate and key must be configured together")
    if not 0 <= int(hb["receiver_port"]) <= 65535:
        raise ValueError("heartbeat.receiver_port must be between 0 and 65535")
    if int(config["http_timeout_seconds"]) <= 0 or int(config["check_interval_seconds"]) <= 0:
        raise ValueError("timeouts and check interval must be positive")
    if int(config.get("recovery_successes", DEFAULT_RECOVERY_SUCCESSES)) < 1:
        raise ValueError("recovery_successes must be positive")
    if int(hb["max_age_seconds"]) < 1 or int(hb.get("startup_grace_seconds", 0)) < 0:
        raise ValueError("heartbeat age must be positive and startup grace nonnegative")
    if (int(config["slack"]["max_per_window"]) < 1
            or int(config["slack"]["window_seconds"]) < 1):
        raise ValueError("Slack rate limits must be positive")
    return config


def main():
    parser = argparse.ArgumentParser(description="VFO-77 VPS watchdog")
    parser.add_argument("--config", required=True)
    parser.add_argument("--once", action="store_true",
                        help="run a single tick and exit")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger().addFilter(REDACTOR)
    for secret in ("VPS_WATCHDOG_SLACK_WEBHOOK_URL",
                   "VPS_WATCHDOG_HEARTBEAT_TOKEN",
                   "VPS_WATCHDOG_TELEMETRY_PASSWORD"):
        REDACTOR.register(os.environ.get(secret, ""))
    for handler in logging.getLogger().handlers:
        handler.addFilter(REDACTOR)

    config = load_config(args.config)
    watchdog = Watchdog(config)
    if args.once:
        results = watchdog.tick()
        for name, (ok, reason, detail) in results.items():
            print(f"{name}: {'ok' if ok else 'fail'} {reason} {detail}")
        return 0
    watchdog.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
