"""Exercise the actual PR39 ConfigMap after staged source-routing composition."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import importlib.util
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

ROOT = Path(__file__).resolve().parents[1]
ACCESS = Path(os.environ.get('ACCESS_COMPONENT', str(ROOT.parent / 'observability-ingress')))
spec = importlib.util.spec_from_file_location('proxy_compose', ROOT / 'staged/proxy-compat/compose.py')
compose = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compose)


@unittest.skipUnless(os.environ.get('NGINX_BINARY'), 'set NGINX_BINARY')
class StagedSourceRoutes(unittest.TestCase):
    def test_composed_proxy_authentication_admission_and_native_routes(self):
        received = queue.Queue()

        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                received.put((self.server.source, self.path, dict(self.headers), body))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_):
                pass

        servers = []
        config = compose.configmap(ACCESS)['data']['nginx.conf']
        replacements = {
            'tenant': ['alloy-otlp-gateway.alloy.svc.cluster.local:4328'],
            'linux': ['alloy-otlp-gateway.alloy.svc.cluster.local:4338'],
            'native': ['kube-prometheus-stack-prometheus.prom.svc.cluster.local:9090',
                       'loki.loki.svc.cluster.local:3100'],
        }
        for name, hosts in replacements.items():
            server = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
            server.source = name
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
            for hostname in hosts:
                config = config.replace(hostname, f'127.0.0.1:{server.server_port}')

        try:
            with tempfile.TemporaryDirectory(prefix='vfo68-proxy-test-') as temporary:
                directory = Path(temporary)
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    port = sock.getsockname()[1]
                password = secrets.token_urlsafe(24)
                digest = base64.b64encode(hashlib.sha1(password.encode()).digest()).decode()
                (directory / 'htpasswd').write_text(''.join(
                    f'{user}:{{SHA}}{digest}\n'
                    for user in ('tenant_fixture_a', 'linux_fixture', 'unmapped_fixture')))
                config = config.replace('/tmp/', str(directory) + '/')
                config = config.replace('listen 8080;', f'listen 127.0.0.1:{port};')
                config = config.replace('/etc/telemetry/auth/htpasswd', str(directory / 'htpasswd'))
                config = config.replace('access_log /dev/stdout source;', f'access_log {directory}/access.log source;')
                conf = directory / 'nginx.conf'
                conf.write_text(config)
                command = [os.environ['NGINX_BINARY'], '-p', str(directory) + '/', '-c', str(conf)]
                syntax = subprocess.run(command + ['-t'], capture_output=True)
                self.assertEqual(syntax.returncode, 0, syntax.stderr.decode())
                process = subprocess.Popen(command + ['-g', 'daemon off;'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

                def request(user=None, method='POST', path='/v1/traces', headers=None):
                    actual = dict(headers or {})
                    if user:
                        actual['Authorization'] = 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()
                    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
                    try:
                        connection.request(method, path, body=b'BODY_MARKER_SECRET', headers=actual)
                        response = connection.getresponse()
                        response.read()
                        self.assertNotIn('X-Telemetry-Rate-Status', dict(response.getheaders()))
                        return response.status
                    finally:
                        connection.close()

                try:
                    for _ in range(100):
                        try:
                            if request(method='GET', path='/-/healthy') == 200:
                                break
                        except OSError:
                            time.sleep(.02)
                    else:
                        self.fail('nginx did not become ready')

                    # Failed passwords must never reach the admission limiter.
                    bad = 'Basic ' + base64.b64encode(b'tenant_fixture_a:wrong-fixture-value').decode()
                    for _ in range(20):
                        self.assertEqual(request(headers={'Authorization': bad}), 401)
                    self.assertTrue(received.empty())
                    self.assertEqual(request('tenant_fixture_a'), 204)
                    first = received.get(timeout=2)
                    self.assertEqual(first[0], 'tenant')
                    self.assertNotIn('authorization', {k.lower() for k in first[2]})
                    self.assertNotIn('x-verified-telemetry-source', {k.lower() for k in first[2]})
                    self.assertEqual(request('unmapped_fixture'), 403)
                    self.assertEqual(request('tenant_fixture_a', path='/v1/logs?hidden=query-secret',
                                             headers={'X-Verified-Telemetry-Source': 'linux_fixture'}), 204)
                    self.assertEqual(received.get(timeout=2)[0], 'tenant')
                    self.assertEqual(request('tenant_fixture_a', 'GET'), 403)
                    self.assertEqual(request('tenant_fixture_a', path='/v1/traces/extra'), 403)
                    self.assertEqual(request('tenant_fixture_a', path='/api/v1/query'), 403)
                    self.assertIn(request(), (401, 403))
                    self.assertEqual(request('tenant_fixture_a', headers={'Content-Length': str(16 * 1024 * 1024 + 1)}), 413)

                    burst = [request('tenant_fixture_a', path='/v1/metrics') for _ in range(8)]
                    self.assertIn(429, burst)
                    for _ in range(burst.count(204)):
                        received.get(timeout=2)
                    self.assertEqual(request('linux_fixture'), 204)
                    self.assertEqual(received.get(timeout=2)[0], 'linux')
                    for path in ('/api/v1/write', '/loki/api/v1/push'):
                        self.assertEqual(request('linux_fixture', path=path), 204)
                        item = received.get(timeout=2)
                        self.assertEqual(item[:2], ('native', path))
                        self.assertNotIn('authorization', {k.lower() for k in item[2]})
                finally:
                    process.terminate()
                    stdout, stderr = process.communicate(timeout=5)

                logs = (directory / 'access.log').read_bytes() + stdout + stderr
                self.assertIn(b'status=429', logs)
                self.assertIn(b'rate=REJECTED', logs)
                for secret in (password.encode(), b'wrong-fixture-value', b'BODY_MARKER_SECRET', b'query-secret'):
                    self.assertNotIn(secret, logs)
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
