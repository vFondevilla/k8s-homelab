import re
import unittest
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
        self.assertEqual(len(re.findall(r"proxy_pass http://", self.conf)) >= 1, "no proxy_pass")
        for m in re.findall(r"proxy_pass\s+([^;]+);", self.conf):
            self.assertEqual(m, "http://bookorbit_api")

    def test_streaming_preserved(self):
        self.assertIn("proxy_buffering off;", self.conf)
        self.assertIn("proxy_request_buffering off;", self.conf)

    def test_default_deny(self):
        self.assertIn("location / {\n            deny all;", self.conf)
        self.assertIn("location /api/v1/koreader/ {\n            deny all;", self.conf)

    def test_allowed_paths_verb_restricted(self):
        cases = [
            (r"= /api/v1/koreader/users/auth", "GET"),
            (r"syncs/progress/([0-9a-fA-F]+)\$", "GET"),
            (r"= /api/v1/koreader/plugin/version", "GET"),
            (r"plugin/catalog/dashboard", "GET"),
            (r"plugin/catalog/sections/\[A-Za-z0-9_-\]+", "GET"),
            (r"= /api/v1/koreader/plugin/catalog/books\b", "GET"),
            (r"= /api/v1/koreader/plugin/catalog/manifest", "GET"),
            (r"plugin/catalog/books/\(\[0-9A-Za-z_-\]\+\)\$", "GET"),
            (r"plugin/catalog/books/\(\[0-9A-Za-z_-\]\+\)/thumbnail", "GET"),
            (r"plugin/catalog/books/\(\[0-9A-Za-z_-\]\+\)/\(rating\|read-status\)", "PUT"),
            (r"plugin/catalog/authors/\(\[0-9A-Za-z_-\]\+\)/photo", "GET"),
            (r"plugin/catalog/files/\(\[0-9A-Za-z_-\]\+\)/download", "GET"),
            (r"plugin/delivery-settings/\(\[0-9A-Za-z_-\]\+\)", "GET PUT"),
            (r"plugin/catalog/\(books/query\|match-check\|page-stats\)", "POST"),
            (r"plugin/\(annotations\|annotations/exchange\|annotations/pending\|annotations/exchange-ack\|bookmarks/exchange\|bookmarks/exchange-ack\|book-states\|progress\|sweeps\)", "POST"),
        ]
        for pattern, verbs in cases:
            self.assertRegex(self.conf, pattern, f"missing location for {pattern}")
            loc = None
            for block in self.conf.split("location ")[1:]:
                header = block.split("\n", 1)[0]
                if re.search(pattern, header):
                    loc = block
                    break
            self.assertIsNotNone(loc, f"no location block matched {pattern}")
            self.assertRegex(loc.split("proxy_pass")[0], r"limit_except (" + verbs.replace(" ", "|") + r") \{ deny all; \}")


if __name__ == "__main__":
    unittest.main()
