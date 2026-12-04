"""Loopback test for the staged PR39 source-route/rate-limit composition.

Set NGINX_BINARY to the same nginx build used by PR39. All credentials and
upstreams are disposable; nothing connects to Kubernetes or sends real data.
"""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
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


@unittest.skipUnless(os.environ.get("NGINX_BINARY"), "set NGINX_BINARY for staged proxy loopback checks")
class StagedSourceRoutes(unittest.TestCase):
    def test_auth_mapping_denial_rate_limit_and_safe_counters(self):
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
        groups = []
        for name in ("tenant", "linux"):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
            server.source = name
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
            groups.append((name, server.server_port))

        compat = (Path(__file__).resolve().parents[1] / "staged/proxy-compat/nginx-source-routing.conf").read_text()
        for name, port in groups:
            hostname = "tenant_fixture_a" if name == "tenant" else "standalone_linux_fixture"
            compat = compat.replace(f"alloy-otlp-gateway.alloy.svc.cluster.local:{4328 if name == 'tenant' else 4338}", f"127.0.0.1:{port}")

        with tempfile.TemporaryDirectory(prefix="vfo68-proxy-test-") as temporary:
            directory = Path(temporary)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            password = secrets.token_urlsafe(24)
            digest = base64.b64encode(hashlib.sha1(password.encode()).digest()).decode()
            (directory / "htpasswd").write_text(
                f"tenant_fixture_a:{{SHA}}{digest}\nlinux_fixture:{{SHA}}{digest}\nunmapped_fixture:{{SHA}}{digest}\n"
            )
            route_map = compat + """
access_log __TMP__/access.log source;
server {
  listen 127.0.0.1:__PORT__;
  server_name _;
  location = /v1/traces {
    auth_basic "telemetry";
    auth_basic_user_file __AUTH__;
    limit_except POST { deny all; }
    if ($otlp_authenticated_backend = "") { return 403; }
    limit_req zone=otlp_per_source burst=4 nodelay;
    proxy_set_header Authorization "";
    proxy_pass http://$otlp_authenticated_backend;
  }
  location = /v1/metrics {
    auth_basic "telemetry";
    auth_basic_user_file __AUTH__;
    limit_except POST { deny all; }
    if ($otlp_authenticated_backend = "") { return 403; }
    limit_req zone=otlp_per_source burst=4 nodelay;
    proxy_set_header Authorization "";
    proxy_pass http://$otlp_authenticated_backend;
  }
  location = /v1/logs {
    auth_basic "telemetry";
    auth_basic_user_file __AUTH__;
    limit_except POST { deny all; }
    if ($otlp_authenticated_backend = "") { return 403; }
    limit_req zone=otlp_per_source burst=4 nodelay;
    proxy_set_header Authorization "";
    proxy_pass http://$otlp_authenticated_backend;
  }
  location / { return 403; }
}
""".replace("__PORT__", str(port)).replace("__AUTH__", str(directory / "htpasswd")).replace("__TMP__", str(directory))
            conf = directory / "nginx.conf"
            conf.write_text("""
worker_processes 1;
pid __PID__;
error_log /dev/null;
events { worker_connections 128; }
http {
  client_body_temp_path __TMP__/client;
  proxy_temp_path __TMP__/proxy;
  fastcgi_temp_path __TMP__/fastcgi;
  uwsgi_temp_path __TMP__/uwsgi;
  scgi_temp_path __TMP__/scgi;
  map $uri $telemetry_route {
    default rejected;
    /v1/traces otlp_traces;
    /v1/metrics otlp_metrics;
    /v1/logs otlp_logs;
  }
""".replace("__PID__", str(directory / "nginx.pid")).replace("__TMP__", str(directory)) + "\n" + route_map + "\n}")
            command = [os.environ["NGINX_BINARY"], "-p", str(directory) + "/", "-c", str(conf)]
            syntax = subprocess.run(command + ["-t"], capture_output=True)
            self.assertEqual(syntax.returncode, 0, syntax.stderr.decode())
            process = subprocess.Popen(command + ["-g", "daemon off;"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def request(user=None, method="POST", path="/v1/traces", headers=None):
                actual = dict(headers or {})
                if user:
                    actual["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    connection.request(method, path, body=b"BODY_MARKER_SECRET", headers=actual)
                    response = connection.getresponse()
                    response.read()
                    return response.status
                finally:
                    connection.close()

            try:
                for _ in range(100):
                    if process.poll() is not None:
                        break
                    try:
                        status = request("tenant_fixture_a")
                        if status == 204:
                            break
                    except OSError:
                        time.sleep(0.02)
                else:
                    self.fail("nginx did not become ready")
                first = received.get(timeout=2)
                self.assertEqual(first[0], "tenant")
                self.assertNotIn("authorization", {key.lower() for key in first[2]})

                self.assertEqual(request("unmapped_fixture"), 403)
                self.assertEqual(request("tenant_fixture_a", "POST", "/v1/logs", {"X-Telemetry-Source": "linux_fixture"}), 204)
                self.assertEqual(received.get(timeout=2)[0], "tenant")
                self.assertEqual(request("tenant_fixture_a", "GET"), 403)
                self.assertIn(request(None, "POST", "/v1/traces", {"Authorization": "Basic invalid"}), (401, 403))

                time.sleep(1.1)
                burst = [request("tenant_fixture_a", path="/v1/metrics") for _ in range(6)]
                self.assertGreaterEqual(burst.count(429), 1, burst)
                self.assertGreaterEqual(burst.count(204), 1, burst)
                for _ in range(burst.count(204)):
                    received.get(timeout=2)
                time.sleep(1.1)
                self.assertEqual(request("linux_fixture", path="/v1/traces"), 204)
                self.assertEqual(received.get(timeout=2)[0], "linux")
            finally:
                process.terminate()
                stdout, stderr = process.communicate(timeout=5)
                for server in servers:
                    server.shutdown()
                    server.server_close()

            logs = (directory / "access.log").read_bytes() if (directory / "access.log").exists() else stdout + stderr
            # Access logging in the real PR39 service is stdout; the test's nginx
            # config keeps the log format exact and receives stdout after shutdown.
            logs += stdout + stderr
            self.assertIn(b"status=429", logs)
            self.assertIn(b"rate=REJECTED", logs)
            self.assertNotIn(password.encode(), logs)
            self.assertNotIn(b"BODY_MARKER_SECRET", logs)


if __name__ == "__main__":
    unittest.main()
