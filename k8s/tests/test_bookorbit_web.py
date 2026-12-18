"""Verify Cilium's appended peer is the only address trusted by the web proxy."""

import http.client
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

CONF = Path(__file__).resolve().parents[1] / "apps/workloads/bookorbit/overlays/management/web.conf"
HOST = "bookorbit.apps.fondevilla.io"


@unittest.skipUnless(shutil.which("nginx"), "requires nginx")
class WebAccessTest(unittest.TestCase):
    def test_lan_and_truenas_forwarded_peers_can_reach_bookorbit(self):
        upstream = []

        class App(BaseHTTPRequestHandler):
            def do_GET(self):
                upstream.append((self.headers.get("X-Forwarded-For"), self.headers.get("Forwarded")))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_):
                pass

        api = HTTPServer(("127.0.0.1", 0), App)
        self.addCleanup(api.server_close)
        threading.Thread(target=api.serve_forever, daemon=True).start()
        self.addCleanup(api.shutdown)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        conf = CONF.read_text().replace("/tmp/", temp.name + "/")
        conf = conf.replace("listen 8080", f"listen 127.0.0.1:{port}")
        conf = conf.replace("127.0.0.1:3000", f"127.0.0.1:{api.server_port}")
        path = Path(temp.name) / "nginx.conf"
        path.write_text(conf)
        nginx = subprocess.Popen(["nginx", "-p", temp.name, "-c", str(path),
                                  "-e", "stderr", "-g", "daemon off;"])
        self.addCleanup(nginx.wait, timeout=5)
        self.addCleanup(nginx.terminate)

        def request(peer, host=HOST):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                headers = {"Host": host, "Forwarded": "for=10.1.1.5"}
                if peer:
                    headers["X-Forwarded-For"] = peer
                conn.request("GET", "/api/v1/auth/setup-status", headers=headers)
                with conn.getresponse() as response:
                    response.read()
                    return response.status
            finally:
                conn.close()

        for _ in range(100):
            try:
                self.assertEqual(request(None), 403)
                break
            except ConnectionRefusedError:
                time.sleep(0.02)
        else:
            self.fail("web proxy did not start")

        for peer in ("10.1.0.5, 192.0.2.1", "10.1.0.7, ::1", "10.1.0.7, invalid",
                     "10.244.0.10", "100.64.0.1", "10.1.0.3, 203.0.113.1"):
            with self.subTest(peer=peer):
                self.assertEqual(request(peer), 403)
        self.assertEqual(request("10.1.1.5", "other.invalid"), 403)
        self.assertEqual(upstream, [])
        self.assertEqual(request("192.0.2.1, 10.1.1.5"), 204)
        self.assertEqual(request("10.1.0.5"), 204)
        self.assertEqual(upstream, [("10.1.1.5", None), ("10.1.0.5", None)])

        # Trust only the final address that Cilium appended, even when a
        # Tailscale client supplied its own forwarding headers.
        for router in ("10.1.0.3", "10.1.0.4", "10.1.1.3", "10.1.1.4"):
            with self.subTest(router=router):
                self.assertEqual(request("100.64.0.1, " + router), 204)
                self.assertEqual(upstream[-1], (router, None))


if __name__ == "__main__":
    unittest.main()
