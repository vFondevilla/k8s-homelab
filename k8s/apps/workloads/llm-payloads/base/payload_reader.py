"""Private read-only LLM payload reader (VFO-73).

Standard-library-only HTTP service in front of the dedicated Garage
``llm-payloads`` bucket. It is the only component that holds the read-only S3
key; browsers never receive an S3 credential and trace links never embed a
signed URL.

Security and expiry contract:

- Requests require a bearer token or a short-lived HMAC session cookie
  (constant-time comparison). No anonymous payload access. An unauthenticated
  *browser navigation* (``Accept: text/html``) on a well-formed payload path
  receives a 302 to the local ``/login`` page with a validated return path;
  API clients keep receiving 401. Tokens never travel in URLs.
- Object keys are constructed server-side as ``<id>.json`` from a strict
  ``^[0-9a-f]{32}$`` id. Traversal, arbitrary bucket/prefix access and
  arbitrary paths are structurally impossible and rejected with 400.
- The seven-day access cutoff is enforced here from the **earlier** of the
  object's server-set S3 ``Last-Modified`` (set by Garage at upload) and its
  integrity-verified ``captured_at``. A restored or backdated document is
  therefore expired from its original capture time even when Garage reports a
  fresh upload time; a client-controlled ``captured_at`` can only shorten the
  window, never extend it (values ahead of ``Last-Modified`` beyond the skew
  tolerance are rejected as forged). Expiry is answered with 410 and explicit
  status headers before any payload byte is served. Physical Garage lifecycle
  deletion is asynchronous and is not relied upon.
- Objects must carry valid ``x-amz-meta-schema-version``/``x-amz-meta-sha256``
  metadata; the body hash is verified before any byte is returned. Malformed
  metadata, integrity failures and forged timestamps are rejected without
  echoing body content.
- Logs contain fixed safe fields only: no bodies, no tokens, no raw query
  strings.

Honest states: 200 available, 404 not-found, 410 expired, 401 unauthorized,
400 malformed request/metadata/integrity, 502 upstream (S3 outage or
misconfiguration). A 404 after a previously available object may mean
expiry+cleanup or data loss; the reader cannot distinguish them.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import http.client
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime, format_datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("payload_reader")

PAYLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# The only accepted post-login return path: an opaque payload route. Never a
# token, an absolute URL or any other target (no open redirect).
PAYLOAD_RETURN_RE = re.compile(r"/payloads/[0-9a-f]{32}")
SCHEMA_VERSION = "1"


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.port = int(env.get("PAYLOAD_READER_PORT", "8080"))
        self.token = env.get("PAYLOAD_READER_TOKEN", "")
        self.session_ttl = int(env.get("PAYLOAD_READER_SESSION_TTL_SECONDS", "900"))
        self.endpoint = env.get("GARAGE_S3_ENDPOINT", "http://garage.garage.svc:3900")
        self.region = env.get("GARAGE_S3_REGION", "us-east-1")
        self.bucket = env.get("GARAGE_S3_BUCKET", "llm-payloads")
        self.access_key_id = env.get("S3_ACCESS_KEY_ID", "")
        self.secret_access_key = env.get("S3_SECRET_ACCESS_KEY", "")
        retention_days = float(env.get("PAYLOAD_RETENTION_DAYS", "7"))
        self.retention_seconds = float(
            env.get("PAYLOAD_RETENTION_SECONDS", str(retention_days * 86400)))
        self.max_body_bytes = int(env.get("PAYLOAD_MAX_BODY_BYTES", str(8 * 1024 * 1024)))
        self.skew_seconds = float(env.get("PAYLOAD_CAPTURE_SKEW_SECONDS", "300"))
        self.timeout = float(env.get("PAYLOAD_S3_TIMEOUT_SECONDS", "10"))
        self.client_timeout = float(env.get("PAYLOAD_CLIENT_TIMEOUT_SECONDS", "5"))
        self.request_deadline = float(env.get("PAYLOAD_REQUEST_DEADLINE_SECONDS", "15"))
        self.max_connections = int(env.get("PAYLOAD_MAX_CONNECTIONS", "8"))
        parsed = urllib.parse.urlsplit(self.endpoint)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("GARAGE_S3_ENDPOINT must be an absolute HTTP(S) origin without credentials or query")
        if parsed.path not in ("", "/"):
            raise ValueError("GARAGE_S3_ENDPOINT must be an origin without a path prefix")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", self.bucket):
            raise ValueError("GARAGE_S3_BUCKET is invalid")
        if (not 1 <= self.max_body_bytes <= 32 * 1024 * 1024 or not 0 < self.timeout <= 30
                or not 0 < self.client_timeout <= 10 or not self.client_timeout <= self.request_deadline <= 60
                or not 1 <= self.max_connections <= 128
                or self.retention_seconds <= 0 or self.skew_seconds < 0):
            raise ValueError("reader bounds and timeouts are invalid")
        if self.max_body_bytes * self.max_connections > 64 * 1024 * 1024:
            raise ValueError("reader concurrent response memory budget exceeds 64 MiB")
        if not 1 <= self.session_ttl <= 86400:
            raise ValueError("reader session TTL must be between 1 second and 24 hours")


# --- SigV4 (path-style, minimal: HEAD/GET) ----------------------------------


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(method, url, region, access_key, secret_key, payload=b""):
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    canonical_uri = urllib.parse.quote(parsed.path or "/", safe="/")
    amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    datestamp = amz_date[:8]
    payload_hash = hashlib.sha256(payload).hexdigest()
    canonical_headers = (
        f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join(
        [method, canonical_uri, "", canonical_headers, signed_headers, payload_hash])
    credential_scope = f"{datestamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signing_key = _sign(_sign(_sign(_sign(("AWS4" + secret_key).encode(), datestamp),
                               region), "s3"), "aws4_request")
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }


class S3Store:
    """HEAD/GET on one fixed bucket only. No list, no write, no other bucket."""

    def __init__(self, config: Config):
        self.config = config
        self._slots = threading.BoundedSemaphore(config.max_connections)

    def _bounded(self, operation, deadline=None):
        # A socket timeout does not bound DNS or a trickling response. Keep
        # those operations in a separately bounded set of daemon workers; a
        # stalled backend must not retain HTTP handlers or prevent shutdown.
        deadline = min(deadline or float("inf"), time.monotonic() + self.config.timeout)
        if deadline <= time.monotonic() or not self._slots.acquire(blocking=False):
            raise UpstreamError("upstream-busy-or-expired")
        result = queue.Queue(maxsize=1)

        def run():
            try:
                result.put((True, operation()))
            except Exception:
                result.put((False, None))
            finally:
                self._slots.release()

        try:
            threading.Thread(target=run, daemon=True, name="payload-s3-read").start()
        except Exception:
            self._slots.release()
            raise UpstreamError("upstream-worker-unavailable") from None
        try:
            ok, value = result.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise UpstreamError("upstream-deadline") from None
        if not ok:
            raise UpstreamError("upstream-read-failed")
        return value

    def _url(self, key: str) -> str:
        return f"{self.config.endpoint}/{self.config.bucket}/{key}"

    def _request(self, method: str, key: str):
        url = self._url(key)
        headers = sigv4_headers(method, url, self.config.region,
                                self.config.access_key_id, self.config.secret_access_key)
        request = urllib.request.Request(url, method=method, headers=headers)
        try:
            opener = urllib.request.build_opener(_NoRedirect())
            return opener.open(request, timeout=self.config.timeout)
        except urllib.error.HTTPError as exc:
            return exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(type(exc).__name__) from exc

    def head(self, key: str, *, deadline=None):
        return self._bounded(lambda: self._head(key), deadline)

    def _head(self, key: str):
        response = self._request("HEAD", key)
        try:
            status = getattr(response, "status", 502)
            if status == 404:
                return None
            if status >= 300:
                raise UpstreamError(f"head-{status}")
            return {k.lower(): v for k, v in response.headers.items()}
        finally:
            response.close()

    def get(self, key: str, limit: int, *, deadline=None):
        return self._bounded(lambda: self._get(key, limit), deadline)

    def _get(self, key: str, limit: int):
        response = self._request("GET", key)
        try:
            status = getattr(response, "status", 502)
            if status == 404:
                return None
            if status >= 300:
                raise UpstreamError(f"get-{status}")
            body = response.read(limit + 1)
            if len(body) > limit:
                raise UpstreamError("body-too-large")
            return body
        finally:
            response.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class UpstreamError(Exception):
    pass


# --- sessions ---------------------------------------------------------------


class Sessions:
    """Stateless HMAC-signed session cookies derived from the reader token."""

    def __init__(self, config: Config):
        self._key = hashlib.sha256(
            config.token.encode() + b"|llm-payloads-session").digest()
        self.ttl = config.session_ttl

    def mint(self) -> str:
        expiry = int(time.time()) + self.ttl
        mac = hmac.new(self._key, str(expiry).encode(), hashlib.sha256).hexdigest()
        return f"{expiry}.{mac}"

    def valid(self, value: str) -> bool:
        expiry, _, mac = value.partition(".")
        if not re.fullmatch(r"[0-9]{1,12}", expiry) or not re.fullmatch(r"[0-9a-f]{64}", mac):
            return False
        if int(expiry) < time.time():
            return False
        expected = hmac.new(self._key, expiry.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, mac)


# --- counters ----------------------------------------------------------------


class Counters:
    def __init__(self):
        self._lock = threading.Lock()
        self._values = defaultdict(int)

    def inc(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._values[name] += amount

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._values)

    def render(self) -> str:
        lines = []
        for name, value in sorted(self.snapshot().items()):
            metric = f"llm_payload_reader_{name}"
            lines.append(f"# TYPE {metric} counter")
            lines.append(f"{metric} {value}")
        return "\n".join(lines) + "\n"


# --- HTTP handler -------------------------------------------------------------


LOGIN_PAGE = """<!doctype html><meta charset=utf-8><title>LLM payload reader</title>
<body style="font-family:sans-serif;max-width:26em;margin:4em auto">
<h1>LLM payload reader</h1>
<form method=post action=/login>{next_field}<label>Reader token
<input type=password name=token size=48 autocomplete=current-password></label>
<button type=submit>Sign in</button></form></body>"""


def login_page(next_value: str = "") -> bytes:
    """Render the sign-in page. Only a strictly validated payload return path
    is echoed, HTML-escaped; anything else is dropped, never reflected."""
    next_field = ""
    if PAYLOAD_RETURN_RE.fullmatch(next_value):
        next_field = ('<input type="hidden" name="next" value="'
                      + html.escape(next_value, quote=True) + '">')
    return LOGIN_PAGE.format(next_field=next_field).encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "llm-payload-reader"
    protocol_version = "HTTP/1.1"

    # silence BaseHTTPRequestHandler default logging (raw URIs)
    def log_message(self, fmt, *args):  # noqa: A003
        return

    def send_error(self, code, message=None, explain=None):  # noqa: A003
        self.close_connection = True
        try:
            self._json(code, {"status": "malformed-request"})
        except (OSError, ValueError):
            pass

    def setup(self):
        self.request.settimeout(self.server.app.config.client_timeout)
        super().setup()
        duration = self.server.app.config.request_deadline
        self._upstream_deadline = time.monotonic() + duration - min(0.1, duration / 10)
        self._deadline_timer = threading.Timer(
            self.server.app.config.request_deadline, self._abort_request)
        self._deadline_timer.daemon = True
        self._deadline_timer.start()

    def _abort_request(self):
        self.close_connection = True
        try:
            self.request.shutdown(2)
        except OSError:
            pass

    def finish(self):
        timer = getattr(self, "_deadline_timer", None)
        if timer is not None:
            timer.cancel()
        super().finish()

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ValueError, TimeoutError, OSError, http.client.HTTPException):
            self.close_connection = True

    def end_headers(self):
        # One request per connection gives the deadline unambiguous semantics
        # and discards unconsumed bodies on rejected/malformed requests.
        self.send_header("Connection", "close")
        self.close_connection = True
        super().end_headers()

    def _path(self):
        if len(self.path) > 4096:
            raise ValueError("request target too long")
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.scheme or parsed.netloc or parsed.fragment:
            raise ValueError("invalid request target")
        return parsed.path

    # -- helpers ----------------------------------------------------------

    @property
    def app(self):
        return self.server.app

    def _json(self, status: int, obj: dict, extra_headers=None) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if len(header) <= 8192:
            match = re.fullmatch(r"Bearer ([^\s]+)", header, re.IGNORECASE)
            if match and hmac.compare_digest(match.group(1).encode(), self.app.config.token.encode()):
                return True
        raw_cookie = self.headers.get("Cookie", "")
        if len(raw_cookie) > 8192:
            return False
        try:
            cookie = SimpleCookie(raw_cookie)
        except Exception:
            return False
        morsel = cookie.get("llm_payload_session")
        return bool(morsel and self.app.sessions.valid(morsel.value))

    def _wants_html(self) -> bool:
        # Browser navigation heuristic. API clients (bearer tools, probes)
        # never claim text/html and keep the plain 401 JSON behavior.
        accept = self.headers.get("Accept", "")
        return len(accept) <= 8192 and "text/html" in accept.lower()

    def _redirect(self, location: str, status: int = 302) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _safe_log(self, event: str, outcome: str, status: int,
                  payload_id: str = "-", size: int = 0) -> None:
        log.info("event=%s outcome=%s status=%d id=%s bytes=%d",
                 event, outcome, status, payload_id, size)

    # -- routes -------------------------------------------------------------

    def do_GET(self):  # noqa: N802
        self._dispatch_safe("GET")

    def do_HEAD(self):  # noqa: N802
        self._dispatch_safe("HEAD")

    def do_POST(self):  # noqa: N802
        try:
            path = self._path()
            if path == "/login":
                self._login()
            else:
                self._safe_log("request", "not-found", 404)
                self._json(404, {"status": "not-found"})
        except (ValueError, UnicodeError):
            self._safe_log("request", "malformed", 400)
            self._json(400, {"status": "malformed-request"})

    def _dispatch_safe(self, method):
        try:
            self._dispatch(method)
        except (ValueError, UnicodeError):
            self._safe_log("request", "malformed", 400)
            self._json(400, {"status": "malformed-request"})
        except OSError:
            self.close_connection = True
        except Exception as exc:
            self._safe_log("request", "internal-error", 502)
            self.app.counters.inc("upstream_error")
            self._json(502, {"status": "upstream-unavailable"})

    def _dispatch(self, method: str) -> None:
        path = self._path()
        if path == "/healthz":
            self._json(200, {"status": "ok"})
            return
        if path == "/metrics":
            body = self.app.counters.render().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(body)
            return
        if path == "/login" and method == "GET":
            query = urllib.parse.parse_qs(
                urllib.parse.urlsplit(self.path).query, max_num_fields=4)
            body = login_page((query.get("next") or [""])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/payloads/"):
            self._payload(path[len("/payloads/"):])
            return
        self._safe_log("request", "not-found", 404)
        self._json(404, {"status": "not-found"})

    def _login(self) -> None:
        values = self.headers.get_all("Content-Length", [])
        raw_length = values[0] if len(values) == 1 else ""
        if not raw_length.isdigit():
            self._safe_log("login", "malformed", 400)
            self._json(400, {"status": "malformed-request"})
            return
        length = int(raw_length)
        if length <= 0 or length > 4096:
            self._safe_log("login", "denied", 400)
            self._json(400, {"status": "malformed-request"})
            return
        if self.headers.get("Transfer-Encoding"):
            self._safe_log("login", "malformed", 400)
            self._json(400, {"status": "malformed-request"})
            return
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("short request body")
            form = urllib.parse.parse_qs(body.decode("utf-8", "strict"), max_num_fields=4)
        except (ValueError, UnicodeError):
            self._safe_log("login", "malformed", 400)
            self._json(400, {"status": "malformed-request"})
            return
        token = (form.get("token") or [""])[0]
        if not token or not hmac.compare_digest(token.encode(), self.app.config.token.encode()):
            self.app.counters.inc("login_denied")
            self._safe_log("login", "denied", 401)
            self._json(401, {"status": "unauthorized"})
            return
        self.app.counters.inc("login_ok")
        cookie = f"llm_payload_session={self.app.sessions.mint()}; HttpOnly; Secure; SameSite=Lax; Path=/"
        # A validated return path turns sign-in into a browser round trip:
        # 303 + session cookie, then the browser re-requests the payload.
        # Invalid or absent values keep the original JSON API behavior. The
        # token is only ever posted in the form body, never placed in a URL.
        next_value = (form.get("next") or [""])[0]
        if PAYLOAD_RETURN_RE.fullmatch(next_value):
            self.app.counters.inc("login_redirect")
            self._safe_log("login", "ok-redirect", 303)
            self._json(303, {"status": "ok"},
                       {"Set-Cookie": cookie, "Location": next_value})
            return
        self._safe_log("login", "ok", 200)
        self._json(200, {"status": "ok"}, {"Set-Cookie": cookie})

    # -- payload serving ------------------------------------------------------

    def _payload(self, raw_id: str) -> None:
        counters = self.app.counters
        if not self._authorized():
            # A browser that followed a Grafana link gets a usable sign-in
            # return path instead of a JSON 401. Only a well-formed opaque id
            # is redirected (no validity oracle for malformed paths), and the
            # URL carries just the payload path — never a token.
            if self._wants_html() and PAYLOAD_ID_RE.fullmatch(raw_id):
                counters.inc("login_redirect")
                self._safe_log("payload", "login-redirect", 302)
                self._redirect("/login?next=" + urllib.parse.quote(
                    "/payloads/" + raw_id, safe=""))
                return
            counters.inc("denied")
            self._safe_log("payload", "denied", 401)
            self._json(401, {"status": "unauthorized"})
            return
        payload_id = raw_id
        if not PAYLOAD_ID_RE.fullmatch(payload_id):
            # Covers traversal, encoded slashes, bucket/prefix injection.
            counters.inc("malformed")
            self._safe_log("payload", "malformed-id", 400)
            self._json(400, {"status": "malformed-request"})
            return

        store = self.app.store
        try:
            meta = store.head(f"{payload_id}.json", deadline=self._upstream_deadline)
        except Exception as exc:
            counters.inc("upstream_error")
            self._safe_log("payload", "upstream-error", 502, payload_id)
            self._json(502, {"status": "upstream-unavailable"})
            return
        if meta is None:
            counters.inc("not_found")
            self._safe_log("payload", "not-found", 404, payload_id)
            self._json(404, {"status": "not-found"})
            return

        # Expiry is decided from server-set Last-Modified before any bytes.
        last_modified = None
        try:
            last_modified = parsedate_to_datetime(meta.get("last-modified", ""))
        except (TypeError, ValueError):
            pass
        if last_modified is None:
            counters.inc("malformed")
            self._safe_log("payload", "malformed-metadata", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return
        age = (datetime.now(timezone.utc) - last_modified).total_seconds()
        if age < -self.app.config.skew_seconds:
            counters.inc("malformed")
            self._safe_log("payload", "future-last-modified", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return
        expires_at = last_modified + timedelta(seconds=self.app.config.retention_seconds)
        if age >= self.app.config.retention_seconds:
            # Physical Garage deletion is asynchronous; access is denied here,
            # before any payload byte is fetched or served.
            counters.inc("expired")
            self._safe_log("payload", "expired", 410, payload_id)
            stamp = expires_at.isoformat(timespec="seconds")
            self._json(410, {"status": "expired", "expired_at": stamp},
                       {"X-Payload-Status": "expired", "X-Payload-Expires-At": stamp})
            return

        if meta.get("x-amz-meta-schema-version") != SCHEMA_VERSION:
            counters.inc("malformed")
            self._safe_log("payload", "bad-schema", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return
        expected_sha = meta.get("x-amz-meta-sha256", "")
        if not SHA256_RE.fullmatch(expected_sha):
            counters.inc("malformed")
            self._safe_log("payload", "bad-integrity-meta", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return
        declared_length = meta.get("content-length", "")
        if not declared_length.isdigit() or int(declared_length) > self.app.config.max_body_bytes:
            counters.inc("malformed")
            self._safe_log("payload", "oversize-object", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return

        try:
            body = store.get(f"{payload_id}.json", self.app.config.max_body_bytes,
                             deadline=self._upstream_deadline)
        except Exception as exc:
            counters.inc("upstream_error")
            self._safe_log("payload", "upstream-error", 502, payload_id)
            self._json(502, {"status": "upstream-unavailable"})
            return
        if body is None:
            counters.inc("not_found")
            self._safe_log("payload", "not-found", 404, payload_id)
            self._json(404, {"status": "not-found"})
            return

        if hashlib.sha256(body).hexdigest() != expected_sha:
            counters.inc("integrity_failure")
            self._safe_log("payload", "integrity-failure", 400, payload_id, len(body))
            self._json(400, {"status": "integrity-failure"})
            return

        try:
            document = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            counters.inc("malformed")
            self._safe_log("payload", "unparseable-body", 400, payload_id, len(body))
            self._json(400, {"status": "malformed-metadata"})
            return
        if not isinstance(document, dict) or document.get("payload_id") != payload_id:
            counters.inc("malformed")
            self._safe_log("payload", "id-mismatch", 400, payload_id, len(body))
            self._json(400, {"status": "malformed-metadata"})
            return
        captured_at = document.get("captured_at", "")
        try:
            captured_dt = datetime.fromisoformat(captured_at)
            if captured_dt.tzinfo is None:
                captured_dt = captured_dt.replace(tzinfo=timezone.utc)
            # A writer timestamp ahead of the server-set upload time beyond
            # clock-skew tolerance is treated as forged metadata.
            if (captured_dt - last_modified).total_seconds() > self.app.config.skew_seconds:
                counters.inc("malformed")
                self._safe_log("payload", "forged-capture-time", 400, payload_id)
                self._json(400, {"status": "malformed-metadata"})
                return
        except (TypeError, ValueError):
            counters.inc("malformed")
            self._safe_log("payload", "bad-captured-at", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return

        # Restored or backdated documents: the cutoff is the EARLIER of the
        # integrity-verified capture time and the server-set upload time, so a
        # restored object can never receive a fresh window from Garage's
        # upload clock. A client-controlled captured_at can only shorten the
        # access window, never extend it. Expiry is answered before serving.
        cutoff = min(captured_dt, last_modified) + timedelta(
            seconds=self.app.config.retention_seconds)
        if datetime.now(timezone.utc) >= cutoff:
            counters.inc("expired")
            self._safe_log("payload", "expired", 410, payload_id)
            stamp = cutoff.isoformat(timespec="seconds")
            self._json(410, {"status": "expired", "expired_at": stamp},
                       {"X-Payload-Status": "expired", "X-Payload-Expires-At": stamp})
            return

        counters.inc("served")
        counters.inc("served_bytes", len(body))
        self._safe_log("payload", "available", 200, payload_id, len(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Payload-Status", "available")
        self.send_header("X-Payload-Expires-At", cutoff.isoformat(timespec="seconds"))
        self.send_header("Last-Modified", format_datetime(last_modified))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class ReaderServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True

    def __init__(self, config: Config):
        self._slots = threading.BoundedSemaphore(config.max_connections)
        super().__init__(("0.0.0.0", config.port), Handler)
        self.app = _App(config)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(0.25)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # Never let the base server print exception text containing input.
        log.error("event=request outcome=internal-error")
        self.app.counters.inc("upstream_error")


class _App:
    def __init__(self, config: Config):
        self.config = config
        self.store = S3Store(config)
        self.sessions = Sessions(config)
        self.counters = Counters()


def main() -> None:
    config = Config()
    if not config.token:
        log.error("event=startup outcome=refused reason=missing-token")
        sys.exit(1)
    if not config.access_key_id or not config.secret_access_key:
        log.error("event=startup outcome=refused reason=missing-s3-credentials")
        sys.exit(1)
    server = ReaderServer(config)
    import signal

    def stop(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
