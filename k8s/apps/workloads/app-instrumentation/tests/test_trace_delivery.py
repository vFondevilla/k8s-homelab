"""Pinned HTTP exporter + real loopback wire, expiry/retry and TLS tests."""
import importlib.util
import pathlib
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Link, Status, StatusCode
from prometheus_client import CollectorRegistry

COMPONENT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('trace_delivery_test', COMPONENT / 'trace_delivery.py')
delivery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delivery)


class Sink:
    def __init__(self, respond=None, tls=None):
        self.requests = []
        self.seen = threading.Event()
        sink = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                sink.requests.append((self.path, {k.lower():v for k,v in self.headers.items()}, body))
                sink.seen.set()
                code = respond(len(sink.requests)) if respond else 200
                self.send_response(code)
                self.send_header('Location', '/credential-leak')
                self.send_header('Content-Length', '0')
                self.end_headers()
            def log_message(self, *_):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        if tls:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval':0.02}, daemon=True)
        self.thread.start()
        self.endpoint = ('https' if tls else 'http') + '://127.0.0.1:' + str(self.server.server_port) + '/v1/traces'

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(1)


class DeliveryTests(unittest.TestCase):
    def processor(self, sink, **kwargs):
        registry = CollectorRegistry()
        p = delivery.FreshSpanProcessor(sink.endpoint, {'Authorization':'Bearer fixture'}, registry, **kwargs)
        self.addCleanup(p.shutdown)
        provider = TracerProvider(shutdown_on_exit=False)
        provider.add_span_processor(p)
        return p, provider.get_tracer('wire-test'), registry

    def sink(self, **kwargs):
        s = Sink(**kwargs); self.addCleanup(s.close); return s

    def test_wire_strips_link_attributes_events_status_text(self):
        sink = self.sink()
        p, tracer, registry = self.processor(sink)
        parent = tracer.start_span('parent')
        span = tracer.start_span('safe', links=[Link(parent.get_span_context(), {'authorization':'private-link'})])
        span.add_event('exception', {'message':'private-event'})
        span.set_status(Status(StatusCode.ERROR, 'private-status'))
        span.end(); parent.end()
        self.assertTrue(p.force_flush())
        spans = [s for _, _, b in sink.requests for rs in ExportTraceServiceRequest.FromString(b).resource_spans
                 for ss in rs.scope_spans for s in ss.spans]
        got = next(s for s in spans if s.name == 'safe')
        self.assertEqual(len(got.links), 1)
        self.assertEqual(got.links[0].attributes, [])
        self.assertEqual(got.events, [])
        self.assertEqual(got.status.message, '')
        self.assertEqual(got.status.code, 2)
        self.assertEqual(sink.requests[0][1]['authorization'], 'Bearer fixture')
        self.assertNotIn(b'private-', b''.join(r[2] for r in sink.requests))

    def test_queue_full_expiry_and_long_running_span_completion_age(self):
        clock = [0.0]
        release = threading.Event()
        sink = self.sink(respond=lambda n: (release.wait(2), 200)[1] if n == 1 else 200)
        p, tracer, registry = self.processor(sink, capacity=2, batch_size=1, clock=lambda:clock[0])
        tracer.start_span('first').end()
        self.assertTrue(sink.seen.wait(1))
        for name in ('queued-1', 'queued-2', 'overflow'):
            tracer.start_span(name).end()
        clock[0] = 301.0; release.set()
        self.assertTrue(p.force_flush())
        self.assertEqual(registry.get_sample_value('lab_otel_spans_dropped_total', {'reason':'queue_full'}), 1)
        self.assertEqual(registry.get_sample_value('lab_otel_spans_dropped_total', {'reason':'expired'}), 2)
        self.assertEqual(len(sink.requests), 1)
        tracer.start_span('long-running', start_time=1).end()
        self.assertTrue(p.force_flush())
        self.assertEqual(len(sink.requests), 2, 'age is since on_end, not span start')

    def test_expired_retry_never_sends_another_request(self):
        clock = [0.0]
        def fail(_):
            clock[0] = 301.0
            return 503
        sink = self.sink(respond=fail)
        p, tracer, registry = self.processor(sink, clock=lambda:clock[0])
        tracer.start_span('retry').end()
        self.assertTrue(p.force_flush(4000))
        self.assertEqual(len(sink.requests), 1)
        self.assertEqual(registry.get_sample_value('lab_otel_spans_dropped_total', {'reason':'expired'}), 1)

    def test_expiry_rechecked_after_connection_before_body(self):
        clock = [0.0]
        sink = self.sink()
        transport = delivery.DeadlineTransport(sink.endpoint, clock=lambda:clock[0]); transport.deadline = 300
        real = delivery.http.client.HTTPConnection.connect
        def connect(conn):
            real(conn); clock[0] = 301.0
        with patch.object(delivery.http.client.HTTPConnection, 'connect', connect):
            result = transport.request('POST', sink.endpoint, data=b'never-sent')
        self.assertIsInstance(result.error, delivery.DeliveryExpired)
        self.assertEqual(sink.requests, [])

    def test_transient_outage_recovers_and_redirect_is_not_followed(self):
        sink = self.sink(respond=lambda n:503 if n == 1 else 200)
        p, tracer, registry = self.processor(sink)
        tracer.start_span('retry-recovers').end()
        self.assertTrue(p.force_flush(4000)); self.assertEqual(len(sink.requests), 2)
        self.assertEqual(registry.get_sample_value('lab_otel_export_batches_total', {'result':'accepted'}), 1)
        redirect = self.sink(respond=lambda _:302)
        p2, t2, r2 = self.processor(redirect)
        t2.start_span('redirect-denied').end(); self.assertTrue(p2.force_flush())
        self.assertEqual(len(redirect.requests), 1)
        self.assertEqual(r2.get_sample_value('lab_otel_spans_dropped_total', {'reason':'export_failed'}), 1)

    def test_shutdown_interrupts_retry_wait_and_denies_new_spans(self):
        sink = self.sink(respond=lambda _:503)
        p, tracer, registry = self.processor(sink)
        tracer.start_span('retry').end(); self.assertTrue(sink.seen.wait(1))
        began = time.monotonic(); p.shutdown()
        self.assertLess(time.monotonic() - began, 3.6)
        self.assertFalse(p.worker.is_alive())
        tracer.start_span('after-shutdown').end()
        self.assertEqual(registry.get_sample_value('lab_otel_spans_dropped_total', {'reason':'shutdown'}), 1)

    def test_tls_verifies_certificate_and_hostname(self):
        with tempfile.TemporaryDirectory() as tmp:
            key, cert = str(pathlib.Path(tmp)/'key'), str(pathlib.Path(tmp)/'cert')
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',key,'-out',cert,
                '-days','1','-subj','/CN=localhost','-addext','subjectAltName=IP:127.0.0.1'], check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert,key)
            sink=self.sink(tls=context)
            transport=delivery.DeadlineTransport(sink.endpoint, ca_file=cert)
            transport.deadline=time.monotonic()+3
            self.assertEqual(transport.request('POST',sink.endpoint,data=b'fixture').status_code,200)
            bad=delivery.DeadlineTransport(sink.endpoint); bad.deadline=time.monotonic()+3
            self.assertIsNotNone(bad.request('POST',sink.endpoint,data=b'never-sent').error)
            self.assertEqual(len(sink.requests),1)


if __name__ == '__main__':
    unittest.main()
