"""Disposable Prometheus 3.1.0 fixture; loopback, synthetic metrics, no lab writes."""
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

binary, config = sys.argv[1:]
version = subprocess.check_output([binary, '--version'], text=True)
assert re.search(r'prometheus, version 3\.1\.0(?:\s|$)', version), version
with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
base = f'http://127.0.0.1:{port}'
trace_id, span_id = '11223344556677889900aabbccddeeff', '1122334455667788'
now = int(time.time())

def get(path, **params):
    url = base + path + ('?' + urllib.parse.urlencode(params) if params else '')
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)

def series(query, **params):
    result = get('/api/v1/query', query=query, **params)
    assert result['status'] == 'success', result
    return result['data']['result']

def sample(metric, expected):
    found = series(metric)
    assert len(found) == 1, (metric, found)
    assert float(found[0]['value'][1]) == expected, (metric, found)
    labels = found[0]['metric']
    assert labels['service_name'] == 'vfo65-fixture', labels
    assert labels['k8s_cluster_name'] == 'fixture-cluster', labels
    assert 'unapproved_identity' not in labels, labels

def payload(timestamp, count, histogram=False):
    stamp = str(timestamp * 1_000_000_000)
    point = {'startTimeUnixNano': str((now-10000)*1_000_000_000),
             'timeUnixNano': stamp, 'asDouble': count}
    metrics = [{'name': 'fixture.requests', 'sum': {
        'aggregationTemporality': 2, 'isMonotonic': True, 'dataPoints': [point]}}]
    if histogram:
        metrics.append({'name': 'fixture.duration', 'unit': 's', 'histogram': {
            'aggregationTemporality': 2, 'dataPoints': [{
                'startTimeUnixNano': point['startTimeUnixNano'], 'timeUnixNano': stamp,
                'count': '3', 'sum': 1.6, 'explicitBounds': [0.1, 1.0],
                'bucketCounts': ['1', '1', '1'], 'exemplars': [{
                    'timeUnixNano': stamp, 'asDouble': 0.5,
                    'traceId': trace_id, 'spanId': span_id}]}]}})
    attrs = {'service.name': 'vfo65-fixture', 'service.namespace': 'lab-test',
             'service.instance.id': 'one', 'k8s.cluster.name': 'fixture-cluster',
             'unapproved.identity': 'not-a-series-label'}
    return {'resourceMetrics': [{'resource': {'attributes': [
        {'key': k, 'value': {'stringValue': v}} for k, v in attrs.items()]},
        'scopeMetrics': [{'scope': {'name': 'vfo65-test'}, 'metrics': metrics}]}]}

def send(body, expected=200, error_text=None):
    request = urllib.request.Request(base + '/api/v1/otlp/v1/metrics',
        data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            code, data = response.status, response.read()
    except urllib.error.HTTPError as error:
        code, data = error.code, error.read()
    assert code == expected, (code, data)  # Only synthetic fixture data.
    if error_text is not None: assert error_text in data, data

with tempfile.TemporaryDirectory(prefix='vfo65-prometheus-') as tmp:
    process = None
    def stop():
        global process
        if process is not None:
            process.terminate()
            try: process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait()
            process = None
    def start():
        global process
        with open(Path(tmp)/'server.log', 'ab') as log:
            process = subprocess.Popen([binary, '--config.file='+config,
                '--storage.tsdb.path='+str(Path(tmp)/'data'),
                '--web.listen-address=127.0.0.1:'+str(port),
                '--web.enable-otlp-receiver', '--web.enable-remote-write-receiver',
                '--enable-feature=exemplar-storage'], stdout=log, stderr=log)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            assert process.poll() is None, (Path(tmp)/'server.log').read_text()
            try:
                with urllib.request.urlopen(base+'/-/ready', timeout=1) as response:
                    if response.status == 200: return
            except (urllib.error.URLError, TimeoutError): pass
            time.sleep(0.1)
        raise AssertionError('Prometheus did not become ready')
    try:
        start()
        send(payload(now-10, 3, histogram=True))
        send(payload(now-30, 2))  # Earlier than newest, inside the 1h window.
        send(payload(now-10, 3))  # Exact replay must not double count.
        sample('fixture_requests_total', 3)
        older = series('fixture_requests_total', time=now-20)
        assert len(older) == 1 and float(older[0]['value'][1]) == 2, older
        assert float(series('rate(fixture_requests_total[1m])')[0]['value'][1]) > 0
        sample('fixture_duration_seconds_count', 3)
        sample('fixture_duration_seconds_sum', 1.6)
        for bound, count in (('0.1', 1), ('1', 2), ('+Inf', 3)):
            sample('fixture_duration_seconds_bucket{le="'+bound+'"}', count)
        exemplars = get('/api/v1/query_exemplars', query='fixture_duration_seconds_bucket',
                        start=now-60, end=now)['data']
        assert any(e['labels'].get('trace_id') == trace_id and
                   e['labels'].get('span_id') == span_id
                   for s in exemplars for e in s['exemplars']), exemplars
        # 3.1.0 reports this permanent age error as 500. Gateway retries must
        # have a finite horizon shorter than the accepted replay window.
        send(payload(now-7200, 1), expected=500, error_text=b'too old sample')
        assert not series('fixture_requests_total', time=now-7100)
        stop(); start()
        sample('fixture_requests_total', 3)
        sample('fixture_duration_seconds_count', 3)
        older = series('fixture_requests_total', time=now-20)
        assert len(older) == 1 and float(older[0]['value'][1]) == 2, older
        print('PASS: native OTLP promotion, counter/rate, histogram, exemplar, replay, 1h window and restart')
    finally:
        stop()
