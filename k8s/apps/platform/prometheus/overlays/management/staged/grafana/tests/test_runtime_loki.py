"""Runtime proof: the staged LogQL expression and the Loki derived-field
matchers are exercised against a real pinned Loki 3.6.7 (PR47 version) with
pushed fixture streams shaped like the PR56 body-free JSON event logs and
PR54 syslog. Proves the dashboard LogQL parses/returns and that the
provisioned regexes extract trace IDs and opaque payload refs from actual
log lines (and refuse to match prompt bodies).

Binary: $LOKI_BIN or /tmp/vfo68-tools/loki/loki-linux-amd64
"""
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
STAGED = os.path.dirname(HERE)
LOKI_BIN = os.environ.get("LOKI_BIN", "/tmp/vfo68-tools/loki/loki-linux-amd64")

TRACE = "0af7651916cd43dd8448eb211c9ad6d7"
REF = "0123456789abcdef0123456789abcdef"

STREAMS = [
    ({"service": "hermes", "cluster": "homelab", "environment": "homelab"},
     json.dumps({"event": "tool_completed", "trace_id": TRACE,
                 "span_id": "b7ad6b7169203331",
                 "llm.payload.ref": REF,
                 "llm.payload.status": "available"})),
    ({"service": "syslog", "cluster": "homelab", "environment": "homelab"},
     "<134>1 2026-12-04T00:00:00Z unifi-gateway auth - - - user login ok"),
    ({"service": "litellm", "cluster": "homelab", "environment": "homelab"},
     json.dumps({"event": "llm_call", "trace_id": TRACE,
                 "messages": [{"role": "user", "content": "hello there"}]})),
]


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class RuntimeLoki(unittest.TestCase):
    proc = None

    @classmethod
    def setUpClass(cls):
        if not os.path.isfile(LOKI_BIN):
            raise unittest.SkipTest(f"missing pinned loki binary: {LOKI_BIN}")
        cls.tmp = tempfile.mkdtemp(prefix="vfo75-loki-")
        cls.port = free_port()
        with open(os.path.join(cls.tmp, "loki.yml"), "w") as f:
            yaml.safe_dump({
                "auth_enabled": False,
                "server": {"http_listen_port": cls.port,
                           "grpc_listen_port": free_port()},
                "common": {
                    "path_prefix": cls.tmp,
                    "replication_factor": 1,
                    "storage": {"filesystem": {
                        "chunks_directory": cls.tmp + "/chunks",
                        "rules_directory": cls.tmp + "/rules"}},
                    "ring": {"kvstore": {"store": "inmemory"},
                             "instance_addr": "127.0.0.1"},
                },
                "schema_config": {"configs": [{
                    "from": "2024-01-01", "store": "tsdb",
                    "object_store": "filesystem", "schema": "v13",
                    "index": {"prefix": "index_", "period": "24h"}}]},
                "compactor": {"delete_request_store": "filesystem"},
            }, f)
        cls.proc = subprocess.Popen(
            [LOKI_BIN, f"-config.file={cls.tmp}/loki.yml"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{cls.port}"
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/ready", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("loki did not become ready")
        now_ns = str(int(time.time() * 1e9))
        body = json.dumps({"streams": [
            {"stream": labels, "values": [[now_ns, line]]}
            for labels, line in STREAMS]}).encode()
        req = urllib.request.Request(base + "/loki/api/v1/push", data=body,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
        time.sleep(3)
        cls.base = base

    @classmethod
    def tearDownClass(cls):
        if cls.proc:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
                cls.proc.wait(timeout=5)

    def _query(self, q):
        import urllib.parse
        try:
            with urllib.request.urlopen(
                    self.base + "/loki/api/v1/query?" +
                    urllib.parse.urlencode({"query": q}), timeout=15) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            self.fail(f"query {q!r} -> HTTP {e.code}: {e.read()[:300]!r}")

    def test_dashboard_logql_executes(self):
        data = self._query(
            'sum by (service)(count_over_time({service=~"hermes|syslog|litellm"}[5m]))')
        self.assertEqual(data["status"], "success")
        services = {r["metric"]["service"] for r in data["data"]["result"]}
        self.assertEqual(services, {"hermes", "syslog", "litellm"})

    def test_derived_field_trace_matcher(self):
        prov = yaml.safe_load(open(os.path.join(
            STAGED, "datasources", "lab-datasources.yaml")))
        fields = {f["name"]: f for f in prov["datasources"][0]["jsonData"]["derivedFields"]}
        line = STREAMS[0][1]
        m = re.search(fields["TraceID"]["matcher"], line)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), TRACE)
        m = re.search(fields["LLMPayload"]["matcher"], line)
        self.assertEqual(m.group(1), REF)
        # prompt body must not yield a payload ref
        self.assertIsNone(re.search(fields["LLMPayload"]["matcher"], STREAMS[2][1]))

    def test_log_line_retrievable_by_trace(self):
        # trace-to-logs path: filter by trace id like tracesToLogsV2 does.
        # Loki 3.x requires range queries for log selectors.
        import urllib.parse
        now_ns = int(time.time() * 1e9)
        params = urllib.parse.urlencode({
            "query": f'{{service="hermes"}} |~ "{TRACE}"',
            "start": str(now_ns - 15 * 60 * int(1e9)),
            "end": str(now_ns), "limit": "10"})
        with urllib.request.urlopen(
                self.base + "/loki/api/v1/query_range?" + params,
                timeout=15) as r:
            data = json.loads(r.read())
        self.assertEqual(data["status"], "success")
        self.assertEqual(len(data["data"]["result"]), 1)


if __name__ == "__main__":
    unittest.main()
