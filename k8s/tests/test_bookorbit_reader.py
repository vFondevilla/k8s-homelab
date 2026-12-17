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

import yaml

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


@unittest.skipUnless(shutil.which("kubectl"), "requires kubectl for local Kustomize rendering")
class ReaderGatewayManifestTest(unittest.TestCase):
    def test_isolated_service_and_policy(self):
        rendered = subprocess.check_output(["kubectl", "kustomize", str(CONF.parent)], text=True)
        docs = list(yaml.safe_load_all(rendered))
        self.assertCountEqual([doc["kind"] for doc in docs],
                              ["ConfigMap", "Service", "Certificate", "NetworkPolicy", "CiliumNetworkPolicy", "Deployment"])
        self.assertTrue(all(doc["metadata"]["namespace"] == "bookorbit" for doc in docs))
        resources = {doc["kind"]: doc for doc in docs}
        deployment = resources["Deployment"]["spec"]
        self.assertEqual(deployment["replicas"], 0)
        pod = deployment["template"]["spec"]
        volumes = {volume["name"]: volume for volume in pod["volumes"]}
        config = resources["ConfigMap"]
        self.assertEqual(config["data"]["nginx.conf"], CONF.read_text())
        self.assertEqual(volumes["nginx-config"]["configMap"]["name"], config["metadata"]["name"])
        cert = resources["Certificate"]["spec"]
        self.assertEqual(volumes["tls"]["secret"]["secretName"], cert["secretName"])
        service = resources["Service"]
        annotations = service["metadata"]["annotations"]
        self.assertEqual(annotations["external-dns.alpha.kubernetes.io/cloudflare-proxied"], "false")
        self.assertEqual([annotations["external-dns.alpha.kubernetes.io/hostname"]], cert["dnsNames"])
        self.assertEqual(service["spec"]["type"], "LoadBalancer")
        self.assertIs(service["spec"]["allocateLoadBalancerNodePorts"], False)
        self.assertEqual(service["spec"]["ports"], [{"name": "https", "port": 443, "targetPort": "https"}])
        self.assertEqual(pod["containers"][0]["ports"], [{"name": "https", "containerPort": 8443}])
        policy = resources["NetworkPolicy"]["spec"]
        self.assertEqual(policy["podSelector"], deployment["selector"])
        self.assertEqual(service["spec"]["selector"], deployment["selector"]["matchLabels"])
        self.assertEqual(policy["ingress"], [])
        cilium = resources["CiliumNetworkPolicy"]["spec"]
        self.assertEqual(cilium["endpointSelector"], deployment["selector"])
        self.assertEqual(cilium["egressDeny"], [{"toEntities": ["ingress", "host", "remote-node"]}])
        self.assertEqual(annotations["lbipam.cilium.io/ips"], "10.253.0.138")
        self.assertEqual(service["spec"]["externalTrafficPolicy"], "Local")
        lans = ["10.1.0.0/24", "10.1.1.0/24"]
        self.assertEqual(service["spec"]["loadBalancerSourceRanges"], lans)
        sources = [{"cidr": cidr, "except": [f"10.1.{i}.3/32", f"10.1.{i}.4/32"]}
                   for i, cidr in enumerate(lans)]
        self.assertEqual(cilium["ingress"], [{
            "fromCIDRSet": sources,
            "toPorts": [{"ports": [{"port": "8443", "protocol": "TCP"}]}],
        }])
        web = CONF.parents[1] / "overlays/management/web.conf"
        for conf in (CONF, web):
            geo = conf.read_text().split(" $home {", 1)[1].split("}", 1)[0]
            rules = [line.strip() for line in geo.splitlines() if line.strip().endswith(";")]
            self.assertCountEqual(rules, ["default 0;", *[f"{net} 1;" for net in lans],
                                          *[f"{ip} 0;" for src in sources for ip in src["except"]]])
        self.assertEqual(len(policy["egress"]), 2)
        app, dns = policy["egress"]
        self.assertEqual(app["to"], [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "bookorbit"}}}])
        self.assertEqual(app["ports"], [{"protocol": "TCP", "port": 3000}])
        self.assertEqual(dns["to"], [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
        }])
        self.assertCountEqual(dns["ports"], [{"protocol": proto, "port": 53} for proto in ("UDP", "TCP")])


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
        config = CONF.read_text().replace("/tmp/", temp.name + "/").replace("/tls/", temp.name + "/")
        # Loopback represents home Wi-Fi only in this test.
        config = config.replace("10.1.1.0/24 1;", "127.0.0.1/32 1;")
        config = config.replace("listen 8443 ssl", f"listen 127.0.0.1:{port} ssl")
        config = config.replace("bookorbit.bookorbit.svc.cluster.local:3000", f"127.0.0.1:{api.server_port}")
        (base / "nginx.conf").write_text(config)
        command = ["nginx", "-p", temp.name, "-c", str(base / "nginx.conf"), "-e", "stderr"]
        syntax = subprocess.run(command + ["-t"], capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr.decode())
        nginx = subprocess.Popen(command + ["-g", "daemon off;"], stderr=subprocess.PIPE)
        self.addCleanup(nginx.communicate, timeout=5)
        self.addCleanup(nginx.terminate)

        def request(method, path, host="reader.apps.fondevilla.io", source="127.0.0.1"):
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=3,
                                               source_address=(source, 0))
            try:
                conn.request(method, path, body=b"{}" if method in ("PUT", "POST") else None,
                             headers={"Host": host, "X-Auth-User": "test", "X-Auth-Key": "fixture",
                                      "Cookie": "unrelated", "Authorization": "unrelated",
                                      "X-Forwarded-For": "10.1.1.5"})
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
        self.assertEqual(request("GET", prefix + "users/auth", source="127.0.0.2"), 403)
        self.assertEqual(request("HEAD", prefix + "users/auth"), 403)
        self.assertEqual(request("GET", prefix + "users/auth", "other.invalid"), 403)
        self.assertEqual(request("POST", prefix + catalog + "page-stats"), 403)
        self.assertEqual(request("GET", "/api/v1/health"), 403)
        self.assertEqual(seen, [], "a denied request reached the upstream")


if __name__ == "__main__":
    unittest.main()
