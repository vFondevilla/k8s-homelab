"""Loopback regression test for the codex-agent-lan write proxy (VFO-15).

Exercises the actual overlay nginx.conf with fake credentials and disposable
loopback upstreams standing in for the Alloy gateway receivers. Proves the
VFO-15 route contract without any cluster, real credential or live telemetry:

- exact POST /v1/metrics and /v1/traces only; other methods/paths denied;
- separate Basic htpasswd per route: the codex-agent user cannot authenticate
  to /v1/traces and the hermes user cannot authenticate to /v1/metrics;
- authentication finishes on the front listener before rate accounting: a
  failed password returns 401 even when the source zone is exhausted, and
  valid over-limit requests return 429;
- the verified source header is overwritten from the authenticated user and
  never reaches the Alloy receiver; no Authorization header is forwarded;
- access logs stay status-only: no password, credential header, query string
  or request body marker is logged.

Run with NGINX_BINARY set to a local nginx build. The binary version does not
establish pinned-container or live-network behavior; the production proxy runs
nginxinc/nginx-unprivileged:1.29.4-alpine behind Cilium with the LAN XFF
contract, which this loopback fixture simulates with an explicit forwarded
peer.
"""

import base64
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import unittest

NGINX_BINARY = os.environ.get("NGINX_BINARY")
CONFIG = (Path(__file__).resolve().parents[1] / "overlays/codex-agent-lan/nginx.conf")
# The geo map admits the management LAN and the KubeVirt masquerade range;
# the test simulates the ingress-appended peer on the management LAN.
LAN_PEER_HEADER = {"X-Forwarded-For": "10.1.0.5"}


@unittest.skipUnless(NGINX_BINARY, "set NGINX_BINARY for loopback LAN proxy checks")
class LanProxyRoutes(unittest.TestCase):
    def test_metrics_and_traces_routes_are_exclusive_and_safe(self):
        received = queue.Queue()

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                received.put((self.server.source, self.path, dict(self.headers), body))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_):
                pass

        servers = []
        config = CONFIG.read_text()
        for source, host in (
            ("metrics", "alloy-otlp-gateway.alloy.svc.cluster.local:4348"),
            ("traces", "alloy-otlp-gateway.alloy.svc.cluster.local:4358"),
        ):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
            server.source = source
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
            config = config.replace(host, f"127.0.0.1:{server.server_port}")

        try:
            with tempfile.TemporaryDirectory(prefix="vfo15-lan-proxy-") as temporary:
                directory = Path(temporary)
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                # Disposable SHA fixtures test auth behavior, not the
                # production bcrypt implementation in the pinned container.
                passwords = {"codex-agent": secrets.token_urlsafe(24),
                             "hermes": secrets.token_urlsafe(24)}
                digest = {user: base64.b64encode(hashlib.sha1(pw.encode()).digest()).decode()
                          for user, pw in passwords.items()}
                (directory / "codex-htpasswd").write_text(
                    f"codex-agent:{{SHA}}{digest['codex-agent']}\n")
                (directory / "hermes-htpasswd").write_text(
                    f"hermes:{{SHA}}{digest['hermes']}\n")
                config = config.replace("listen 8080;", f"listen 127.0.0.1:{port};")
                config = config.replace("/tmp/", str(directory) + "/")
                config = config.replace("/etc/telemetry/auth/htpasswd",
                                        str(directory / "codex-htpasswd"))
                config = config.replace("/etc/telemetry/hermes-auth/htpasswd",
                                        str(directory / "hermes-htpasswd"))
                config = config.replace("access_log /dev/stdout status_only;",
                                        f"access_log {directory}/access.log status_only;")
                conf = directory / "nginx.conf"
                conf.write_text(config)
                command = [NGINX_BINARY, "-p", str(directory) + "/", "-c", str(conf)]
                syntax = subprocess.run(command + ["-t"], capture_output=True)
                self.assertEqual(syntax.returncode, 0, syntax.stderr.decode())
                process = subprocess.Popen(command + ["-g", "daemon off;"],
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)

                def request(user=None, password=None, method="POST", path="/v1/traces",
                             headers=None, body=b"BODY_MARKER_SECRET"):
                    actual = dict(LAN_PEER_HEADER)
                    actual.update(headers or {})
                    if user:
                        token = password if password is not None else passwords[user]
                        actual["Authorization"] = "Basic " + base64.b64encode(
                            f"{user}:{token}".encode()).decode()
                    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                    try:
                        connection.request(method, path, body=body, headers=actual)
                        response = connection.getresponse()
                        response.read()
                        return response.status
                    finally:
                        connection.close()

                try:
                    for _ in range(100):
                        try:
                            if request(method="GET", path="/-/healthy") == 200:
                                break
                        except OSError:
                            time.sleep(0.02)
                    else:
                        self.fail("local nginx did not become ready")

                    # --- codex-agent metrics route stays exactly as before ---
                    self.assertEqual(request("codex-agent", path="/v1/metrics"), 204)
                    item = received.get(timeout=2)
                    self.assertEqual(item[0], "metrics")
                    self.assertEqual(item[1], "/v1/metrics")
                    self.assertEqual(item[3], b"BODY_MARKER_SECRET")
                    self.assertNotIn("authorization", {k.lower() for k in item[2]})
                    self.assertNotIn("x-verified-source", {k.lower() for k in item[2]})
                    self.assertEqual(request(path="/v1/metrics"), 401)
                    self.assertEqual(request("codex-agent", method="GET", path="/v1/metrics"), 405)

                    # --- hermes traces route: dedicated credential, exact path ---
                    self.assertEqual(request("hermes"), 204)
                    item = received.get(timeout=2)
                    self.assertEqual(item[0], "traces")
                    self.assertEqual(item[1], "/v1/traces")
                    self.assertEqual(item[3], b"BODY_MARKER_SECRET")
                    self.assertNotIn("authorization", {k.lower() for k in item[2]})
                    self.assertNotIn("x-verified-source", {k.lower() for k in item[2]})
                    self.assertEqual(request(path="/v1/traces"), 401)
                    self.assertEqual(request("hermes", method="GET"), 405)

                    # --- route/credential exclusivity ---
                    # The codex-agent user is absent from the hermes htpasswd.
                    self.assertEqual(request("codex-agent", path="/v1/traces"), 401)
                    # The hermes user is absent from the codex htpasswd.
                    self.assertEqual(request("hermes", path="/v1/metrics"), 401)
                    self.assertEqual(request("hermes", password="wrong-password"), 401)
                    # Exact request URI only; query strings and subpaths 404.
                    self.assertEqual(request("hermes", path="/v1/traces?hidden=query-secret"), 404)
                    self.assertEqual(request("hermes", path="/v1/traces/extra"), 404)
                    self.assertEqual(request("hermes", path="/v1/logs"), 404)
                    self.assertEqual(request("codex-agent", path="/api/v1/query"), 404)
                    # Oversized bodies are rejected before the upstream.
                    self.assertEqual(request("hermes", headers={
                        "Content-Length": str(16 * 1024 * 1024 + 1)}), 413)

                    # --- a client-sent source header cannot choose the source ---
                    self.assertEqual(request("hermes", headers={
                        "X-Verified-Source": "codex-agent"}), 204)
                    item = received.get(timeout=2)
                    self.assertEqual(item[0], "traces")

                    # --- rate limit per authenticated source, auth first ---
                    burst = [request("hermes") for _ in range(8)]
                    self.assertIn(429, burst)
                    for _ in range(burst.count(204)):
                        received.get(timeout=2)
                    # Even with the hermes zone exhausted, a failed password is
                    # answered 401 on the front listener: authentication
                    # precedes rate accounting and cannot be probed by 429.
                    self.assertEqual(request("hermes", password="wrong-password"), 401)
                    # The codex-agent zone is independent and untouched.
                    self.assertEqual(request("codex-agent", path="/v1/metrics"), 204)
                    received.get(timeout=2)
                    self.assertTrue(received.empty())
                finally:
                    process.terminate()
                    stdout, stderr = process.communicate(timeout=5)

                logs = (directory / "access.log").read_bytes() + stdout + stderr
                self.assertIn(b"status=429", logs)
                self.assertIn(b"status=401", logs)
                for secret in [pw.encode() for pw in passwords.values()] + [
                        b"wrong-password", b"BODY_MARKER_SECRET", b"query-secret",
                        b"Authorization", b"Basic "]:
                    self.assertNotIn(secret, logs)
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()