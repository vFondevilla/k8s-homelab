"""Optional loopback nginx regression test; NGINX_BINARY selects the binary.

Uses fake credentials and a disposable upstream. No cluster or real telemetry.
"""

import base64
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import queue
import socket
import subprocess
import tempfile
import threading
import time
import unittest

import yaml


@unittest.skipUnless(os.environ.get("NGINX_BINARY"), "set NGINX_BINARY for loopback proxy checks")
class ProxyRuntime(unittest.TestCase):
    def test_routes_auth_forwarding_and_safe_logs(self):
        received = queue.Queue()

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                received.put((self.path, dict(self.headers), body))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_):
                pass

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        source = Path(__file__).resolve().parents[1] / "apps/platform/observability-ingress/base/configmap-proxy.yaml"
        config = yaml.safe_load(source.read_text())["data"]["nginx.conf"]
        paths = ("/v1/traces", "/v1/metrics", "/v1/logs", "/api/v1/write", "/loki/api/v1/push")
        password = "disposable-test-password"
        auth = "Basic " + base64.b64encode(f"test-source:{password}".encode()).decode()
        marker = "FAKE_SENSITIVE_MARKER"

        with tempfile.TemporaryDirectory(prefix="telemetry-proxy-test-") as temporary:
            directory = Path(temporary)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            # A deliberately disposable SHA fixture tests auth behavior, not
            # the production bcrypt implementation in the pinned container.
            digest = base64.b64encode(hashlib.sha1(password.encode()).digest()).decode()
            (directory / "htpasswd").write_text(f"test-source:{{SHA}}{digest}\n")
            config = config.replace("listen 8080;", f"listen 127.0.0.1:{port};")
            config = config.replace("/tmp/", temporary + "/")
            config = config.replace("/etc/telemetry/auth/htpasswd", str(directory / "htpasswd"))
            config = config.replace("/dev/stdout", str(directory / "access.log"))
            for endpoint in (
                "alloy-otlp-gateway.alloy.svc.cluster.local:4318",
                "kube-prometheus-stack-prometheus.prom.svc.cluster.local:9090",
                "loki.loki.svc.cluster.local:3100",
            ):
                config = config.replace(endpoint, f"127.0.0.1:{upstream.server_port}")
            (directory / "nginx.conf").write_text(config)
            command = [os.environ["NGINX_BINARY"], "-p", temporary + "/", "-c", str(directory / "nginx.conf")]
            syntax = subprocess.run(command + ["-t"], capture_output=True)
            self.assertEqual(syntax.returncode, 0, syntax.stderr.decode())
            process = subprocess.Popen(command + ["-g", "daemon off;"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def request(method, path, headers=None, body=None):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    connection.request(method, path, body=body, headers=headers or {})
                    response = connection.getresponse()
                    response.read()
                    return response.status
                finally:
                    connection.close()

            try:
                for _ in range(100):
                    try:
                        if request("GET", "/-/healthy") == 200:
                            break
                    except OSError:
                        time.sleep(0.02)
                else:
                    self.fail("local nginx did not become ready")

                for path in paths:
                    with self.subTest(path=path):
                        body = b"disposable payload"
                        self.assertEqual(request("POST", path, {"Authorization": auth}, body), 204)
                        forwarded_path, headers, forwarded_body = received.get(timeout=2)
                        self.assertEqual(forwarded_path, path)
                        self.assertEqual(forwarded_body, body)
                        self.assertNotIn("authorization", {key.lower() for key in headers})
                        self.assertEqual(request("POST", path, body=b"{}"), 401)
                        self.assertEqual(request("GET", path, {"Authorization": auth}), 403)

                bad_auth = "Basic " + base64.b64encode(b"test-source:wrong").decode()
                self.assertEqual(request("POST", f"/v1/traces?token={marker}", {"Authorization": bad_auth}, b"{}"), 401)
                self.assertEqual(request("GET", f"/unknown/{marker}?token={marker}"), 403)
                self.assertEqual(request("POST", f"/v1/logs?token={marker}", {"Authorization": auth}, marker.encode()), 204)
                received.get(timeout=2)
                # nginx rejects this declared body length before reading it;
                # the body itself is not allocated or transmitted.
                self.assertEqual(request("POST", f"/v1/traces?token={marker}", {
                    "Authorization": auth, "Content-Length": str(20 * 1024 * 1024),
                }), 413)
                self.assertTrue(received.empty(), "a denied request reached the upstream")
            finally:
                process.terminate()
                stdout, stderr = process.communicate(timeout=5)

            logs = (directory / "access.log").read_bytes() + stdout + stderr
            for forbidden in (marker.encode(), password.encode(), auth.encode(), b"disposable payload"):
                self.assertNotIn(forbidden, logs)
            self.assertIn(b"route=otlp_traces", logs)
            self.assertIn(b"route=rejected", logs)
            self.assertIn(b"status=401", logs)
            self.assertIn(b"status=413", logs)
