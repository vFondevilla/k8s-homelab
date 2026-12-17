import http.client
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONF = Path(__file__).resolve().parents[1] / "apps/workloads/bookorbit/reader-gateway/nginx.conf"


class ReaderGatewayConfTest(unittest.TestCase):
    def setUp(self):
        self.conf = CONF.read_text()

    def test_nginx_unprivileged_settings(self):
        self.assertIn("pid /tmp/nginx.pid;", self.conf)
        self.assertIn("client_body_temp_path /tmp/client_body;", self.conf)
        self.assertIn("proxy_temp_path /tmp/proxy;", self.conf)
        self.assertIn("fastcgi_temp_path /tmp/fastcgi;", self.conf)
        self.assertIn("uwsgi_temp_path /tmp/uwsgi;", self.conf)
        self.assertIn("scgi_temp_path /tmp/scgi;", self.conf)
        self.assertIn("listen 8443 ssl;", self.conf)
        self.assertIn("ssl_certificate /tls/tls.crt;", self.conf)
        self.assertIn("ssl_certificate_key /tls/tls.key;", self.conf)
        self.assertRegex(self.conf, r"access_log\s+off;")

    def test_single_upstream(self):
        self.assertIn("server bookorbit.bookorbit.svc.cluster.local:3000;", self.conf)
        self.assertIn("proxy_pass http://", self.conf)
        for m in re.findall(r"proxy_pass\s+([^;]+);", self.conf):
            self.assertEqual(m, "http://bookorbit_api")

    def test_streaming_preserved(self):
        self.assertIn("proxy_buffering off;", self.conf)
        self.assertIn("proxy_request_buffering off;", self.conf)

    def test_default_deny(self):
        self.assertIn("location / {\n            deny all;", self.conf)


@unittest.skipUnless(shutil.which("nginx") and shutil.which("openssl"), "requires nginx and openssl")
class ReaderGatewayRuntimeTest(unittest.TestCase):
    def test_device_routes(self):
        # Exercise the actual allowlist with a disposable TLS endpoint and fake API.
        seen = []

        class FakeAPI(BaseHTTPRequestHandler):
            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                seen.append((self.command, self.path, self.headers, body))
                self.send_response(204)
                self.end_headers()

            do_GET = do_PUT = do_POST = do_HEAD = handle_request

            def log_message(self, *_):
                pass

        api = HTTPServer(("127.0.0.1", 0), FakeAPI)
        self.addCleanup(api.server_close)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.shutdown)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        cert = base / "tls.crt"
        subprocess.run([
            "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
            "-keyout", str(base / "tls.key"), "-out", str(cert),
        ], check=True, capture_output=True)
        context = ssl.create_default_context(cafile=str(cert))
        config = CONF.read_text().replace("worker_processes auto", "worker_processes 1")
        config = config.replace("/tmp/", temp.name + "/").replace("/tls/", temp.name + "/")
        config = config.replace("listen 8443 ssl", f"listen 127.0.0.1:{port} ssl")
        config = config.replace("bookorbit.bookorbit.svc.cluster.local:3000", f"127.0.0.1:{api.server_port}")
        (base / "nginx.conf").write_text(config)
        command = ["nginx", "-p", temp.name, "-c", str(base / "nginx.conf"), "-e", "stderr"]
        syntax = subprocess.run(command + ["-t"], capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr.decode())
        nginx = subprocess.Popen(command + ["-g", "daemon off;"], stderr=subprocess.PIPE)
        self.addCleanup(nginx.communicate, timeout=5)
        self.addCleanup(nginx.terminate)

        def request(method, path, host="reader.apps.fondevilla.io"):
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=3)
            try:
                conn.request(method, path, body=b"{}" if method in ("PUT", "POST") else None,
                             headers={"Host": host, "X-Auth-User": "test", "X-Auth-Key": "fixture",
                                      "Cookie": "unrelated", "Authorization": "unrelated"})
                with conn.getresponse() as response:
                    response.read()
                    return response.status
            finally:
                conn.close()

        for _ in range(100):
            try:
                self.assertEqual(request("GET", "/"), 403)
                break
            except ConnectionRefusedError:
                time.sleep(0.02)
        else:
            self.fail("loopback nginx failed to start")

        prefix = "/api/v1/koreader/"
        catalog = "plugin/catalog/"
        allowed = {
            "GET": [
                "users/auth", "syncs/progress/" + "a" * 32, "plugin/version",
                "plugin/delivery-settings/paperwhite_1",
                *[catalog + route for route in (
                    "root", "dashboard", "dashboard/discover", "dashboard/sections/reading",
                    "sections/authors", "books?search=a%20book&limit=2", "manifest", "books/1",
                    "books/1/thumbnail", "authors/1/photo", "files/1/download?variant=original",
                )],
            ],
            "PUT": ["syncs/progress", "plugin/delivery-settings/paperwhite_1",
                    catalog + "books/1/rating", catalog + "books/1/read-status"],
            "POST": ["plugin/" + route for route in (
                "catalog/books/query", "match-check", "page-stats", "annotations",
                "annotations/exchange", "annotations/pending", "annotations/exchange-ack",
                "bookmarks/exchange", "bookmarks/exchange-ack", "book-states", "progress", "sweeps",
            )],
        }
        for method, routes in allowed.items():
            for route in routes:
                with self.subTest(method=method, route=route):
                    self.assertEqual(request(method, prefix + route), 204)
                    verb, path, headers, body = seen.pop()
                    self.assertEqual((verb, path), (method, prefix + route))
                    self.assertEqual(headers["X-Auth-User"], "test")
                    self.assertEqual(headers["X-Auth-Key"], "fixture")
                    self.assertIsNone(headers["Cookie"])
                    self.assertIsNone(headers["Authorization"])
                    self.assertEqual(body, b"" if method == "GET" else b"{}")
                    wrong = "GET" if method == "POST" else "POST"
                    self.assertEqual(request(wrong, prefix + route), 403)

        for path in ("credentials", "devices", "plugin/package", "plugin-package",
                     "plugin/catalog/books/query", "plugin/catalog/books/not-an-id",
                     "users/../users/auth", "users//auth", "users%2fauth", "syncs/progress/abc"):
            with self.subTest(denied=path):
                self.assertEqual(request("GET", prefix + path), 403)
        self.assertEqual(request("HEAD", prefix + "users/auth"), 403)
        self.assertEqual(request("GET", prefix + "users/auth", "other.invalid"), 403)
        self.assertEqual(request("POST", prefix + catalog + "page-stats"), 403)
        self.assertEqual(request("GET", "/api/v1/health"), 403)
        self.assertEqual(seen, [], "a denied request reached the upstream")


if __name__ == "__main__":
    unittest.main()
