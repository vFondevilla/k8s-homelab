"""Private read-only LLM payload reader (VFO-73).

Standard-library-only HTTP service in front of the dedicated Garage
``llm-payloads`` bucket. It is the only component that holds the read-only S3
key; browsers never receive an S3 credential and trace links never embed a
signed URL.

Security and expiry contract:

- Requests require a bearer token or a short-lived HMAC session cookie
  (constant-time comparison). No anonymous payload access.
- Object keys are constructed server-side as ``<id>.json`` from a strict
  ``^[0-9a-f]{32}$`` id. Traversal, arbitrary bucket/prefix access and
  arbitrary paths are structurally impossible and rejected with 400.
- The seven-day access cutoff is enforced here from the object's S3
  ``Last-Modified`` (set by Garage at upload, not by the writer), so forged
  or client-controlled capture timestamps cannot extend the window. Physical
  Garage lifecycle deletion is asynchronous and is not relied upon.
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
import json
import logging
import os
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
        self.max_body_bytes = int(env.get("PAYLOAD_MAX_BODY_BYTES", str(32 * 1024 * 1024)))
        self.skew_seconds = float(env.get("PAYLOAD_CAPTURE_SKEW_SECONDS", "300"))
        self.timeout = float(env.get("PAYLOAD_S3_TIMEOUT_SECONDS", "10"))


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

    def _url(self, key: str) -> str:
        return f"{self.config.endpoint}/{self.config.bucket}/{key}"

    def _request(self, method: str, key: str):
        url = self._url(key)
        headers = sigv4_headers(method, url, self.config.region,
                                self.config.access_key_id, self.config.secret_access_key)
        request = urllib.request.Request(url, method=method, headers=headers)
        try:
            return urllib.request.urlopen(request, timeout=self.config.timeout)
        except urllib.error.HTTPError as exc:
            return exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpstreamError(type(exc).__name__) from exc

    def head(self, key: str):
        response = self._request("HEAD", key)
        status = getattr(response, "status", 502)
        if status == 404:
            return None
        if status >= 400:
            raise UpstreamError(f"head-{status}")
        return {k.lower(): v for k, v in response.headers.items()}

    def get(self, key: str, limit: int):
        response = self._request("GET", key)
        status = getattr(response, "status", 502)
        if status == 404:
            return None
        if status >= 400:
            raise UpstreamError(f"get-{status}")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise UpstreamError("body-too-large")
        return body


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
        if not expiry.isdigit() or len(mac) != 64:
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
<form method=post action=/login><label>Reader token
<input type=password name=token size=48 autocomplete=current-password></label>
<button type=submit>Sign in</button></form></body>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "llm-payload-reader"
    protocol_version = "HTTP/1.1"

    # silence BaseHTTPRequestHandler default logging (raw URIs)
    def log_message(self, fmt, *args):  # noqa: A003
        return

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
        if header.startswith("Bearer "):
            return hmac.compare_digest(header[7:].strip(), self.app.config.token)
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get("llm_payload_session")
        return bool(morsel and self.app.sessions.valid(morsel.value))

    def _safe_log(self, event: str, outcome: str, status: int,
                  payload_id: str = "-", size: int = 0) -> None:
        log.info("event=%s outcome=%s status=%d id=%s bytes=%d",
                 event, outcome, status, payload_id, size)

    # -- routes -------------------------------------------------------------

    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self):  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == "/login":
            self._login()
        else:
            self._safe_log("request", "not-found", 404)
            self._json(404, {"status": "not-found"})

    def _dispatch(self, method: str) -> None:
        path = urllib.parse.urlsplit(self.path).path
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
            body = LOGIN_PAGE.encode()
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
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 4096:
            self._safe_log("login", "denied", 400)
            self._json(400, {"status": "malformed-request"})
            return
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        token = (form.get("token") or [""])[0]
        if not token or not hmac.compare_digest(token, self.app.config.token):
            self.app.counters.inc("login_denied")
            self._safe_log("login", "denied", 401)
            self._json(401, {"status": "unauthorized"})
            return
        self.app.counters.inc("login_ok")
        cookie = f"llm_payload_session={self.app.sessions.mint()}; HttpOnly; SameSite=Lax; Path=/"
        self._safe_log("login", "ok", 200)
        self._json(200, {"status": "ok"}, {"Set-Cookie": cookie})

    # -- payload serving ------------------------------------------------------

    def _payload(self, raw_id: str) -> None:
        counters = self.app.counters
        if not self._authorized():
            counters.inc("denied")
            self._safe_log("payload", "denied", 401)
            self._json(401, {"status": "unauthorized"})
            return
        payload_id = urllib.parse.unquote(raw_id)
        if not PAYLOAD_ID_RE.match(payload_id):
            # Covers traversal, encoded slashes, bucket/prefix injection.
            counters.inc("malformed")
            self._safe_log("payload", "malformed-id", 400)
            self._json(400, {"status": "malformed-request"})
            return

        store = self.app.store
        try:
            meta = store.head(f"{payload_id}.json")
        except UpstreamError as exc:
            counters.inc("upstream_error")
            self._safe_log("payload", "upstream-error", 502, payload_id)
            self._json(502, {"status": "upstream-unavailable", "detail": str(exc)})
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
        expires_at = last_modified + timedelta(seconds=self.app.config.retention_seconds)
        if age > self.app.config.retention_seconds:
            # Physical Garage deletion is asynchronous; access is denied here.
            counters.inc("expired")
            self._safe_log("payload", "expired", 410, payload_id)
            self._json(410, {"status": "expired",
                             "expired_at": expires_at.isoformat(timespec="seconds")})
            return

        if meta.get("x-amz-meta-schema-version") != SCHEMA_VERSION:
            counters.inc("malformed")
            self._safe_log("payload", "bad-schema", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return
        expected_sha = meta.get("x-amz-meta-sha256", "")
        if not SHA256_RE.match(expected_sha):
            counters.inc("malformed")
            self._safe_log("payload", "bad-integrity-meta", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return
        declared_length = meta.get("content-length", "")
        if declared_length.isdigit() and int(declared_length) > self.app.config.max_body_bytes:
            counters.inc("malformed")
            self._safe_log("payload", "oversize-object", 400, payload_id)
            self._json(400, {"status": "malformed-metadata"})
            return

        try:
            body = store.get(f"{payload_id}.json", self.app.config.max_body_bytes)
        except UpstreamError as exc:
            counters.inc("upstream_error")
            self._safe_log("payload", "upstream-error", 502, payload_id)
            self._json(502, {"status": "upstream-unavailable", "detail": str(exc)})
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

        counters.inc("served")
        counters.inc("served_bytes", len(body))
        self._safe_log("payload", "available", 200, payload_id, len(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Payload-Status", "available")
        self.send_header("X-Payload-Captured-At", str(captured_at))
        self.send_header("X-Payload-Expires-At", expires_at.isoformat(timespec="seconds"))
        self.send_header("Last-Modified", format_datetime(last_modified))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class ReaderServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config: Config):
        super().__init__(("0.0.0.0", config.port), Handler)
        self.app = _App(config)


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
    ReaderServer(config).serve_forever()


if __name__ == "__main__":
    main()
