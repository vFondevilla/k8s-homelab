#!/usr/bin/env python3
"""Exercise rendered Alloy node discovery and verified kubelet HTTPS scrapes.

Uses a disposable loopback Kubernetes API NodeList, TLS kubelet, and Prometheus
remote-write receiver. No cluster, credentials, or external endpoint is used.
Env: ALLOY_BINARY, PROMETHEUS_BINARY, RENDER_TENANT, WORK.
"""
import http.server
import json
import os
import pathlib
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import yaml

ALLOY = os.environ["ALLOY_BINARY"]
PROM = os.environ["PROMETHEUS_BINARY"]
RENDER = pathlib.Path(os.environ["RENDER_TENANT"])
WORK = pathlib.Path(os.environ["WORK"])
WORK.mkdir(parents=True, exist_ok=True)
TOKEN = "fixture-service-account-token"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class ApiHandler(http.server.BaseHTTPRequestHandler):
    port = 0
    requests = []

    def do_GET(self):
        self.requests.append(self.path)
        body = json.dumps({
            "apiVersion": "v1", "kind": "NodeList",
            "metadata": {"resourceVersion": "1"},
            "items": [{
                "apiVersion": "v1", "kind": "Node",
                "metadata": {"name": "fixture-node", "labels": {}},
                "spec": {},
                "status": {
                    "addresses": [{"type": "InternalIP", "address": "127.0.0.1"}],
                    "daemonEndpoints": {"kubeletEndpoint": {"Port": self.port}},
                },
            }],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class KubeletHandler(http.server.BaseHTTPRequestHandler):
    requests = []

    def do_GET(self):
        self.requests.append((self.path, self.headers.get("Authorization")))
        body = b"# HELP fixture_kubelet_scrape Fixture scrape marker\n# TYPE fixture_kubelet_scrape gauge\nfixture_kubelet_scrape 1\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def start_server(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def wait_ready(url, process, logpath):
    until = time.time() + 30
    while time.time() < until:
        if process.poll() is not None:
            raise RuntimeError(f"process exited: {logpath.read_text(errors='replace')[-3000:]}")
        try:
            urllib.request.urlopen(url, timeout=1).read()
            return
        except Exception:
            time.sleep(.2)
    raise RuntimeError(f"process not ready: {logpath.read_text(errors='replace')[-3000:]}")


def start_prom(port, path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "prometheus.yml").write_text("global:\n  scrape_interval: 1m\n")
    log = (path / "prom.log").open("ab")
    p = subprocess.Popen([PROM, f"--config.file={path}/prometheus.yml", f"--storage.tsdb.path={path}/data",
        f"--web.listen-address=127.0.0.1:{port}", "--web.enable-remote-write-receiver"],
        stdout=log, stderr=subprocess.STDOUT)
    wait_ready(f"http://127.0.0.1:{port}/-/ready", p, path / "prom.log")
    return p, log


def prom_query(port, query):
    url = f"http://127.0.0.1:{port}/api/v1/query?query={urllib.parse.quote(query)}"
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read())["data"]["result"]


def wait_up(port, expected, timeout=40):
    until = time.time() + timeout
    while time.time() < until:
        values = prom_query(port, 'up{cluster="fixture-cluster",collector_role="cluster"}')
        byjob = {v["metric"].get("job"): float(v["value"][1]) for v in values}
        if all(byjob.get(job) == value for job, value in expected.items()):
            return byjob
        time.sleep(.5)
    return {v["metric"].get("job"): float(v["value"][1]) for v in
            prom_query(port, 'up{cluster="fixture-cluster",collector_role="cluster"}')}


def run_phase(config, phase, expected, ca_path, cert_path, key_path, kubelet_port, api_port):
    prom_port = free_port()
    prom, prom_log = start_prom(prom_port, WORK / f"prom-{phase}")
    work = WORK / f"alloy-{phase}"
    work.mkdir(parents=True, exist_ok=True)
    ca = work / "ca.crt"
    shutil.copyfile(ca_path, ca)
    config = config.replace("__API_SERVER__", f"http://127.0.0.1:{api_port}")
    config = config.replace("__CA_FILE__", str(ca))
    config = config.replace("__PROM_REMOTE_WRITE__", f"http://127.0.0.1:{prom_port}/api/v1/write")
    config = config.replace("__TOKEN_FILE__", str(work / "token"))
    (work / "token").write_text(TOKEN)
    (work / "config.alloy").write_text(config)
    logpath = work / "alloy.log"
    log = logpath.open("ab")
    env = {**os.environ, "TENANT_CLUSTER_NAME": "fixture-cluster", "TENANT_ENVIRONMENT": "test",
           "TELEMETRY_USERNAME": "fixture", "TELEMETRY_PASSWORD": "fixture-password"}
    alloy = subprocess.Popen([ALLOY, "run", str(work / "config.alloy"),
        f"--storage.path={work}/data", f"--server.http.listen-addr=127.0.0.1:{free_port()}"],
        stdout=log, stderr=log, env=env)
    try:
        observed = wait_up(prom_port, expected)
        if any(observed.get(k) != v for k, v in expected.items()):
            raise RuntimeError(f"{phase}: expected up {expected}, got {observed}; "
                               f"Alloy: {logpath.read_text(errors='replace')[-2500:]}; "
                               f"Prom: {prom_log.name}")
        return observed
    finally:
        alloy.send_signal(signal.SIGTERM)
        alloy.wait(timeout=15)
        prom.send_signal(signal.SIGTERM)
        prom.wait(timeout=15)
        log.close()
        prom_log.close()


def strip_component(text, pattern):
    import re
    match = re.search(pattern + r"\s*\{", text)
    if not match:
        return text
    start = match.start()
    brace = text.index("{", match.start())
    depth = 0
    for end in range(brace, len(text)):
        if text[end] == "{": depth += 1
        elif text[end] == "}":
            depth -= 1
            if depth == 0:
                return text[:start] + text[end + 1:]
    raise ValueError(f"unclosed component {pattern}")


def main():
    docs = list(yaml.safe_load_all(RENDER.read_text()))
    cm = next(d for d in docs if d and d.get("kind") == "ConfigMap" and
              d["metadata"]["name"] == "alloy-tenant-cluster")
    cfg = cm["data"]["config.alloy"]
    cfg = cfg.replace('discovery.kubernetes "nodes" {\n  role = "node"\n}',
        'discovery.kubernetes "nodes" {\n  role = "node"\n  api_server = "__API_SERVER__"\n}')
    if 'api_server = "__API_SERVER__"' not in cfg:
        raise RuntimeError("could not parameterize actual rendered node discovery")
    # Remove unrelated API and sink components; keep the rendered node target
    # discovery, relabeling, kubelet/cAdvisor scrapes, and native remote-write.
    for pat in [r'loki\.source\.kubernetes_events "events"', r'loki\.process "events"',
                r'loki\.write "loki"', r'discovery\.kubernetes "ksm"',
                r'discovery\.relabel "ksm"', r'prometheus\.scrape "ksm"']:
        cfg = strip_component(cfg, pat)
    cfg = cfg.replace('url = sys.env("TELEMETRY_REMOTE_WRITE_URL")', 'url = "__PROM_REMOTE_WRITE__"')
    cfg = cfg.replace('bearer_token_file = "/var/run/secrets/kubernetes.io/serviceaccount/token"',
                      'bearer_token_file = "__TOKEN_FILE__"')
    cfg = cfg.replace('ca_file = "/etc/kubelet-serving-ca/ca.crt"', 'ca_file = "__CA_FILE__"')
    cfg = cfg.replace('scrape_interval   = "60s"', 'scrape_interval   = "1s"')
    cfg = cfg.replace('scrape_interval = "60s"', 'scrape_interval = "1s"')
    cfg = cfg.replace('scrape_interval   = "1s"',
                      'scrape_interval   = "1s"\n  scrape_timeout    = "900ms"')
    if 'url = "__PROM_REMOTE_WRITE__"' not in cfg or 'bearer_token_file = "__TOKEN_FILE__"' not in cfg:
        raise RuntimeError("rendered config rewrite did not find expected sink/auth fields")

    temp = pathlib.Path(tempfile.mkdtemp(prefix="vfo70-discovery-", dir=WORK))
    ca = temp / "ca.crt"
    key = temp / "tls.key"
    crt = temp / "tls.crt"
    wrong_ca = temp / "wrong-ca.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(key), "-out", str(ca), "-subj", "/CN=fixture-kubelet",
        "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "basicConstraints=critical,CA:TRUE"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Use the same self-signed certificate as the serving cert and trust root.
    shutil.copyfile(ca, crt)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(temp / "wrong.key"), "-out", str(wrong_ca), "-subj", "/CN=wrong-ca"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    kp = free_port()
    ApiHandler.port = kp
    api_port = free_port()
    api = http.server.ThreadingHTTPServer(("127.0.0.1", api_port), ApiHandler)
    start_server(api)
    kubelet = http.server.ThreadingHTTPServer(("127.0.0.1", kp), KubeletHandler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(crt), str(key))
    kubelet.socket = context.wrap_socket(kubelet.socket, server_side=True)
    start_server(kubelet)
    try:
        good = run_phase(cfg, "valid-ca", {"kubelet": 1.0, "cadvisor": 1.0},
                         ca, crt, key, kp, api_port)
        print(f"  ok: live role=node discovery reached kubelet and cAdvisor on discovered port {kp}: {good}")
        assert any(p == "/metrics" and a == f"Bearer {TOKEN}" for p, a in KubeletHandler.requests)
        assert any(p == "/metrics/cadvisor" and a == f"Bearer {TOKEN}" for p, a in KubeletHandler.requests)
        assert any("/api/v1/nodes" in p for p in ApiHandler.requests)
        print("  ok: API NodeList supplied kubelet port and both HTTPS paths used bearer auth")

        wrong_ca_cfg = cfg.replace("__CA_FILE__", "__CA_FILE__")
        # run_phase copies the supplied CA to its configured path; replace the
        # trust placeholder with the untrusted file for this separate process.
        original = run_phase
        observed = run_phase(wrong_ca_cfg, "wrong-ca", {"kubelet": 0.0, "cadvisor": 0.0},
                             wrong_ca, crt, key, kp, api_port)
        print(f"  ok: wrong serving CA rejected for both kubelet scrape paths: {observed}")

        wrong_name_cfg = cfg.replace('ca_file = "__CA_FILE__"',
                                     'ca_file = "__CA_FILE__"\n          server_name = "wrong.invalid"')
        observed = run_phase(wrong_name_cfg, "wrong-san", {"kubelet": 0.0, "cadvisor": 0.0},
                             ca, crt, key, kp, api_port)
        print(f"  ok: wrong TLS SAN rejected for both kubelet scrape paths: {observed}")
    finally:
        api.shutdown()
        kubelet.shutdown()
        api.server_close()
        kubelet.server_close()
    print("actual rendered Kubernetes node discovery/TLS fixture passed")


if __name__ == "__main__":
    main()
