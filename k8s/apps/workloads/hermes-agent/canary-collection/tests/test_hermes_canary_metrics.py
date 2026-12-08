"""Static unit tests for the VFO-71 scoped Hermes canary metrics bridge.

These tests need no binaries and no network beyond loopback fixture
servers. The runtime rehearsal (rehearsal-local.sh) additionally exercises
the bridge, the pinned Alloy log collector, Prometheus 3.1.0 and Loki
3.6.7 together.

Run from the repository root:

    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
      -s k8s/apps/workloads/hermes-agent/canary-collection/tests -v
"""

import importlib.util
import json
import http.server
import pathlib
import sys
import threading
import unittest

MODULE_PATH = (
    pathlib.Path(__file__).resolve().parent.parent / "hermes_canary_metrics.py"
)
_spec = importlib.util.spec_from_file_location("hermes_canary_metrics", MODULE_PATH)
bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bridge)

MARKER_TRACE = "deadbeefdeadbeefdeadbeefdeadbeef"
MARKER_SPAN = "deadbeefdeadbeef"

FIXTURE_EXPOSITION = """# HELP hermes_agent_operation_duration_seconds Hermes agent operation duration
# TYPE hermes_agent_operation_duration_seconds histogram
hermes_agent_operation_duration_seconds_bucket{le="0.05",operation="llm"} 0.0
hermes_agent_operation_duration_seconds_bucket{le="0.1",operation="llm"} 0.0
hermes_agent_operation_duration_seconds_bucket{le="0.25",operation="llm"} 0.0
hermes_agent_operation_duration_seconds_bucket{le="0.5",operation="llm"} 3.0 # {trace_id="%s"} 0.42 1796754362.969684
hermes_agent_operation_duration_seconds_bucket{le="1.0",operation="llm"} 3.0
hermes_agent_operation_duration_seconds_bucket{le="+Inf",operation="llm"} 3.0
hermes_agent_operation_duration_seconds_count{operation="llm"} 3.0
hermes_agent_operation_duration_seconds_sum{operation="llm"} 1.26
hermes_agent_operation_duration_seconds_created{operation="llm"} 1.7967541223413868e+09
# TYPE hermes_agent_operations counter
hermes_agent_operations_total{operation="llm",outcome="ok"} 2.0 # {trace_id="%s"} 1.0 1796754362.4414504
hermes_agent_operations_total{operation="turn",outcome="completed"} 1.0
# TYPE canary_fixture_queue_spans gauge
canary_fixture_queue_spans 0.0
canary_fixture_meta{detail="say \\"hi\\"\\n",operation="llm"} 1.0
# EOF
""" % (MARKER_TRACE, MARKER_TRACE)


class ParseExpositionTest(unittest.TestCase):
    def setUp(self):
        self.types, self.samples, self.errors = bridge.parse_exposition(
            FIXTURE_EXPOSITION
        )

    def test_types_use_type_line_names(self):
        self.assertEqual(self.types["hermes_agent_operation_duration_seconds"], "histogram")
        self.assertEqual(self.types["hermes_agent_operations"], "counter")
        self.assertEqual(self.types["canary_fixture_queue_spans"], "gauge")

    def test_no_parse_errors(self):
        self.assertEqual(self.errors, [])

    def test_histogram_parts_are_separate_samples(self):
        names = [s["name"] for s in self.samples]
        self.assertIn("hermes_agent_operation_duration_seconds_bucket", names)
        self.assertIn("hermes_agent_operation_duration_seconds_count", names)
        self.assertIn("hermes_agent_operation_duration_seconds_sum", names)
        self.assertIn("hermes_agent_operation_duration_seconds_created", names)

    def test_bucket_le_label_parsed(self):
        bucket = next(
            s for s in self.samples
            if s["name"].endswith("_bucket") and s["labels"].get("le") == "0.5"
        )
        self.assertEqual(bucket["labels"]["operation"], "llm")
        self.assertEqual(bucket["value"], 3.0)

    def test_counter_total_samples(self):
        counters = [s for s in self.samples if s["name"].endswith("hermes_agent_operations_total")]
        self.assertEqual(len(counters), 2)
        self.assertEqual(counters[0]["labels"], {"operation": "llm", "outcome": "ok"})

    def test_exemplar_annotation(self):
        bucket = next(
            s for s in self.samples
            if s["name"].endswith("_bucket") and s["labels"].get("le") == "0.5"
        )
        exemplar = bucket["exemplar"]
        self.assertIsNotNone(exemplar)
        self.assertEqual(exemplar["attrs"]["trace_id"], MARKER_TRACE)
        self.assertEqual(exemplar["value"], 0.42)
        self.assertAlmostEqual(exemplar["timestamp"], 1796754362.969684)

    def test_sample_without_exemplar(self):
        plain = next(
            s for s in self.samples if s["name"].endswith("hermes_agent_operations_total")
            and s["labels"].get("outcome") == "completed"
        )
        self.assertIsNone(plain["exemplar"])

    def test_escaped_label_values(self):
        meta = next(s for s in self.samples if s["name"] == "canary_fixture_meta")
        self.assertEqual(meta["labels"]["detail"], 'say "hi"\n')

    def test_eof_and_help_are_not_samples(self):
        self.assertTrue(all(not s["name"].startswith("#") for s in self.samples))


class GroupFamiliesTest(unittest.TestCase):
    def setUp(self):
        types, samples, errors = bridge.parse_exposition(
            FIXTURE_EXPOSITION
        )
        self.assertEqual(errors, [])
        self.counters, self.gauges, self.histograms, self.skipped = bridge.group_families(
            types, samples
        )

    def test_counter_grouping_keeps_wire_names(self):
        self.assertIn("hermes_agent_operations_total", self.counters)
        self.assertEqual(len(self.counters["hermes_agent_operations_total"]), 2)

    def test_histogram_grouping(self):
        key = ("hermes_agent_operation_duration_seconds", (("operation", "llm"),))
        self.assertIn(key, self.histograms)
        group = self.histograms[key]
        self.assertEqual(group["labels"], {"operation": "llm"})
        self.assertEqual(group["sum"], 1.26)
        self.assertEqual(group["count"], 3.0)
        self.assertEqual(len(group["buckets"]), 6)
        self.assertEqual(len(group["exemplars"]), 1)

    def test_gauge_grouping(self):
        self.assertIn("canary_fixture_queue_spans", self.gauges)

    def test_created_dropped_silently_and_unknown_skipped(self):
        skipped_names = [entry[0] for entry in self.skipped]
        self.assertNotIn(
            "hermes_agent_operation_duration_seconds_created", skipped_names
        )
        self.assertIn("canary_fixture_meta", skipped_names)


class OtlpPayloadTest(unittest.TestCase):
    def setUp(self):
        types, samples, errors = bridge.parse_exposition(
            FIXTURE_EXPOSITION
        )
        self.assertEqual(errors, [])
        counters, gauges, histograms, skipped = bridge.group_families(types, samples)
        resource = [
            bridge._key_value("host.name", "hermes-agent"),
            bridge._key_value("service.name", "hermes-agent"),
            bridge._key_value("deployment.environment.name", "homelab"),
        ]
        self.payload = bridge.build_otlp_payload(counters, gauges, histograms, resource, 1796754362969684000)
        self.metrics = {
            m["name"]: m for m in self.payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        }

    def test_resource_identity(self):
        attrs = self.payload["resourceMetrics"][0]["resource"]["attributes"]
        self.assertEqual(
            [(a["key"], a["value"]["stringValue"]) for a in attrs],
            [
                ("deployment.environment.name", "homelab"),
                ("host.name", "hermes-agent"),
                ("service.name", "hermes-agent"),
            ],
        )

    def test_counter_becomes_monotonic_cumulative_sum(self):
        summary = self.metrics["hermes_agent_operations_total"]["sum"]
        self.assertEqual(summary["aggregationTemporality"], 2)
        self.assertTrue(summary["isMonotonic"])
        points = summary["dataPoints"]
        self.assertEqual(len(points), 2)
        ok_point = next(
            d for d in points
            if any(a["key"] == "outcome" and a["value"]["stringValue"] == "ok" for a in d["attributes"])
        )
        self.assertEqual(ok_point["asDouble"], 2.0)
        self.assertEqual(ok_point["timeUnixNano"], "1796754362969684000")
        exemplar = ok_point["exemplars"][0]
        self.assertEqual(exemplar["traceId"], MARKER_TRACE)
        self.assertEqual(exemplar["asDouble"], 1.0)
        self.assertNotIn("spanId", exemplar)

    def test_histogram_round_trip_shape(self):
        histogram = self.metrics["hermes_agent_operation_duration_seconds"]["histogram"]
        self.assertEqual(histogram["aggregationTemporality"], 2)
        self.assertEqual(len(histogram["dataPoints"]), 1)
        point = histogram["dataPoints"][0]
        self.assertEqual(point["attributes"], [{"key": "operation", "value": {"stringValue": "llm"}}])
        self.assertEqual(point["count"], "3")
        self.assertEqual(point["sum"], 1.26)
        self.assertEqual(point["explicitBounds"], [0.05, 0.1, 0.25, 0.5, 1.0])
        # Disjoint per-bucket counts plus the overflow element: the scraped
        # cumulative values 0,0,0,3,3 with +Inf/count 3 become 0,0,0,3,0 + 0.
        self.assertEqual(point["bucketCounts"], ["0", "0", "0", "3", "0", "0"])
        self.assertEqual(sum(int(c) for c in point["bucketCounts"]), int(point["count"]))
        exemplar = point["exemplars"][0]
        self.assertEqual(exemplar["traceId"], MARKER_TRACE)
        self.assertEqual(exemplar["asDouble"], 0.42)
        # Exemplar timestamp comes from the exposition annotation (epoch
        # seconds with microseconds); allow float-rounding tolerance.
        self.assertAlmostEqual(int(exemplar["timeUnixNano"]), 1796754362969684000, delta=1000000)

    def test_gauge_has_no_exemplars(self):
        gauge = self.metrics["canary_fixture_queue_spans"]["gauge"]
        self.assertEqual(gauge["dataPoints"][0]["asDouble"], 0.0)
        self.assertNotIn("exemplars", gauge["dataPoints"][0])

    def test_no_trace_id_as_series_label(self):
        for name, metric in self.metrics.items():
            for dp in bridge._data_points(metric):
                for attr in dp["attributes"]:
                    self.assertNotIn("trace", attr["key"])
                    self.assertNotIn("span", attr["key"])

    def test_payload_is_json_serializable(self):
        json.dumps(self.payload)


MULTI_LABEL_EXPOSITION = """# TYPE multi_seconds histogram
multi_seconds_bucket{le="0.1",operation="llm"} 0.0
multi_seconds_bucket{le="0.25",operation="llm"} 1.0 # {trace_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"} 0.125 1796754362.100000
multi_seconds_bucket{le="+Inf",operation="llm"} 1.0
multi_seconds_count{operation="llm"} 1.0
multi_seconds_sum{operation="llm"} 0.125
multi_seconds_bucket{le="0.1",operation="tool"} 2.0
multi_seconds_bucket{le="0.25",operation="tool"} 3.0 # {trace_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"} 0.2 1796754362.200000
multi_seconds_bucket{le="1.0",operation="tool"} 4.0 # {trace_id="cccccccccccccccccccccccccccccccc"} 0.9 1796754362.300000
multi_seconds_bucket{le="+Inf",operation="tool"} 6.0
multi_seconds_count{operation="tool"} 6.0
multi_seconds_sum{operation="tool"} 9.9
# TYPE overflow_seconds histogram
overflow_seconds_bucket{le="0.1",operation="llm"} 0.0
overflow_seconds_bucket{le="0.25",operation="llm"} 0.0
overflow_seconds_bucket{le="+Inf",operation="llm"} 2.0
overflow_seconds_count{operation="llm"} 2.0
overflow_seconds_sum{operation="llm"} 5.5
# EOF
"""


class HistogramLabelSetIsolationTest(unittest.TestCase):
    """Regression: series label sets and exemplars must never pool."""

    def setUp(self):
        types, samples, errors = bridge.parse_exposition(MULTI_LABEL_EXPOSITION)
        self.assertEqual(errors, [])
        counters, gauges, histograms, skipped = bridge.group_families(types, samples)
        self.assertEqual(skipped, [])
        resource = [bridge._key_value("host.name", "hermes-agent")]
        self.payload = bridge.build_otlp_payload(counters, gauges, histograms, resource, 1796754362969684000)
        self.metrics = {
            m["name"]: m for m in self.payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        }

    def _points(self, name):
        return self.metrics[name]["histogram"]["dataPoints"]

    def _by_operation(self, name):
        return {
            tuple(a["value"]["stringValue"] for a in p["attributes"] if a["key"] == "operation")[0]: p
            for p in self._points(name)
        }

    def test_separate_datapoints_per_label_set(self):
        points = self._by_operation("multi_seconds")
        self.assertEqual(sorted(points), ["llm", "tool"])

    def test_llm_point_conversion(self):
        point = self._by_operation("multi_seconds")["llm"]
        self.assertEqual(point["explicitBounds"], [0.1, 0.25])
        self.assertEqual(point["bucketCounts"], ["0", "1", "0"])
        self.assertEqual(point["count"], "1")
        self.assertEqual(point["sum"], 0.125)
        self.assertEqual(sum(int(c) for c in point["bucketCounts"]), int(point["count"]))

    def test_tool_point_conversion_with_overflow(self):
        point = self._by_operation("multi_seconds")["tool"]
        self.assertEqual(point["explicitBounds"], [0.1, 0.25, 1.0])
        # Cumulative 2,3,4 with +Inf/count 6 -> disjoint 2,1,1 plus overflow 2.
        self.assertEqual(point["bucketCounts"], ["2", "1", "1", "2"])
        self.assertEqual(point["count"], "6")
        self.assertEqual(point["sum"], 9.9)
        self.assertEqual(sum(int(c) for c in point["bucketCounts"]), int(point["count"]))

    def test_exemplars_stay_on_their_own_datapoint(self):
        llm = self._by_operation("multi_seconds")["llm"]
        tool = self._by_operation("multi_seconds")["tool"]
        llm_traces = [e.get("traceId") for e in llm.get("exemplars", [])]
        tool_traces = sorted(e.get("traceId") for e in tool.get("exemplars", []))
        self.assertEqual(llm_traces, ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
        self.assertEqual(tool_traces, ["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "cccccccccccccccccccccccccccccccc"])

    def test_receiver_style_cumulative_reconstruction(self):
        # The Prometheus OTLP receiver cumulative-sums disjoint bucketCounts
        # and takes +Inf from count; reconstruction must equal the scrape.
        for operation, expected in (
            ("llm", [0.0, 1.0, 1.0]),
            ("tool", [2.0, 3.0, 4.0, 6.0]),
        ):
            point = self._by_operation("multi_seconds")[operation]
            running = 0
            cumulative = []
            for count in point["bucketCounts"][: len(point["explicitBounds"])]:
                running += int(count)
                cumulative.append(float(running))
            cumulative.append(float(point["count"]))
            self.assertEqual(cumulative, expected, operation)

    def test_overflow_only_histogram(self):
        point = self._by_operation("overflow_seconds")["llm"]
        self.assertEqual(point["explicitBounds"], [0.1, 0.25])
        self.assertEqual(point["bucketCounts"], ["0", "0", "2"])
        self.assertEqual(point["count"], "2")
        self.assertEqual(point["sum"], 5.5)
        self.assertEqual(sum(int(c) for c in point["bucketCounts"]), int(point["count"]))


class ExemplarAttributeTest(unittest.TestCase):
    def test_valid_ids_become_trace_and_span(self):
        exemplar = bridge._otlp_exemplar(
            {"attrs": {"trace_id": MARKER_TRACE.upper(), "span_id": MARKER_SPAN}, "value": 1.0, "timestamp": None},
            123,
        )
        self.assertEqual(exemplar["traceId"], MARKER_TRACE)
        self.assertEqual(exemplar["spanId"], MARKER_SPAN)
        self.assertEqual(exemplar["timeUnixNano"], "123")

    def test_invalid_length_becomes_filtered_attribute(self):
        exemplar = bridge._otlp_exemplar(
            {"attrs": {"trace_id": "nope", "operation": "llm"}, "value": 2.0, "timestamp": 1.5},
            456,
        )
        self.assertNotIn("traceId", exemplar)
        keys = [a["key"] for a in exemplar["filteredAttributes"]]
        self.assertEqual(keys, ["operation", "trace_id"])
        self.assertEqual(exemplar["timeUnixNano"], "1500000000")


class ValidationTest(unittest.TestCase):
    def test_scrape_target_must_be_loopback(self):
        with self.assertRaises(bridge.CollectorError) as ctx:
            bridge._validate_scrape_target("http://10.0.0.5:9465/metrics")
        self.assertEqual(ctx.exception.exit_code, bridge._EXIT_USAGE)

    def test_scrape_target_accepts_loopback(self):
        bridge._validate_scrape_target("http://127.0.0.1:9465/metrics")
        bridge._validate_scrape_target("http://localhost:9465/metrics")
        bridge._validate_scrape_target("http://[::1]:9465/metrics")

    def test_scrape_target_rejects_credentials_and_query(self):
        for url in (
            "http://user:pass@127.0.0.1:9465/metrics",
            "http://127.0.0.1:9465/metrics?x=1",
            "https://127.0.0.1:9465/metrics",
        ):
            with self.assertRaises(bridge.CollectorError):
                bridge._validate_scrape_target(url)

    def test_otlp_url_rejects_user_info_and_query(self):
        for url in (
            "http://prom.svc:9090/api/v1/otlp/v1/metrics?tenant=x",
            "http://user@prom.svc:9090/api/v1/otlp/v1/metrics",
            "ftp://prom.svc/metrics",
        ):
            with self.assertRaises(bridge.CollectorError):
                bridge._validate_otlp_url(url)

    def test_otlp_url_accepts_plain_http(self):
        bridge._validate_otlp_url("http://prom.svc:9090/api/v1/otlp/v1/metrics")

    def test_check_openmetrics(self):
        bridge.check_openmetrics("application/openmetrics-text; version=1.0.0; charset=utf-8")
        with self.assertRaises(bridge.CollectorError) as ctx:
            bridge.check_openmetrics("text/plain; version=0.0.4; charset=utf-8")
        self.assertEqual(ctx.exception.exit_code, bridge._EXIT_NEGOTIATION)

    def test_duration_cap(self):
        with self.assertRaises(SystemExit):
            bridge.parse_args([
                "--metrics-target", "http://127.0.0.1:9465/metrics",
                "--otlp-url", "http://prom.svc:9090/api/v1/otlp/v1/metrics",
                "--duration", "99999",
                "--host-name", "h", "--service-name", "s", "--deployment-environment", "e",
            ])


class _StubHandler(http.server.BaseHTTPRequestHandler):
    mode = "200"
    seen = []

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        type(self).seen.append((self.path, self.command))
        if self.mode == "200":
            self.send_response(200)
            self.end_headers()
        elif self.mode == "302":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()
        else:
            self.send_response(500)
            self.end_headers()


class PostOtlpTest(unittest.TestCase):
    server = None
    thread = None
    port = None

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _StubHandler.mode = "200"
        _StubHandler.seen = []
        self.backups = bridge.RETRY_BACKOFF_SECONDS
        bridge.RETRY_BACKOFF_SECONDS = (0.0, 0.0)
        self.url = f"http://127.0.0.1:{self.port}/api/v1/otlp/v1/metrics"

    def tearDown(self):
        bridge.RETRY_BACKOFF_SECONDS = self.backups

    def payload(self):
        return {"resourceMetrics": []}

    def test_success(self):
        status, attempts, error = bridge.post_otlp(self.url, self.payload())
        self.assertEqual((status, attempts, error), (200, 1, None))

    def test_redirect_is_not_followed(self):
        _StubHandler.mode = "302"
        status, attempts, error = bridge.post_otlp(self.url, self.payload())
        self.assertEqual(status, 302)
        self.assertEqual(attempts, 1)
        self.assertIn("302", error or "")

    def test_server_error_retries_then_fails(self):
        _StubHandler.mode = "500"
        status, attempts, error = bridge.post_otlp(self.url, self.payload())
        self.assertIsNone(status)
        self.assertEqual(attempts, bridge.SCRAPE_RETRIES)


if __name__ == "__main__":
    unittest.main()