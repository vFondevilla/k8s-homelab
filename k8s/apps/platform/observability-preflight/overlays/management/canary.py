"""Send one body-free OTLP flow through the management gateway."""
import json
import secrets
import time
from urllib.request import Request, urlopen

GATEWAY = "http://alloy-otlp-gateway.alloy.svc:4318"
SERVICE = "otel-core-canary"


def signals(now, trace, span):
    resource = {"attributes": [{"key": "service.name", "value": {"stringValue": SERVICE}}]}
    scope = {"name": SERVICE}
    names = {"metrics": "metric", "logs": "log", "traces": "span"}
    records = {
        "metrics": {"metrics": [{"name": "lab.otel.canary", "gauge": {"dataPoints": [
            {"timeUnixNano": str(now), "asInt": str(now // 1_000_000_000)}
        ]}}]},
        "logs": {"logRecords": [{"timeUnixNano": str(now), "severityText": "INFO",
                                 "traceId": trace, "spanId": span,
                                 "body": {"stringValue": json.dumps({"event": SERVICE, "trace_id": trace, "span_id": span})}}]},
        "traces": {"spans": [{"traceId": trace, "spanId": span, "name": SERVICE, "kind": 2,
                              "startTimeUnixNano": str(now - 1_000_000), "endTimeUnixNano": str(now),
                              "status": {"code": 1}}]},
    }
    for route, singular in names.items():
        group = singular.title() + "s"
        yield route, {"resource" + group: [{"resource": resource, "scope" + group: [
            {"scope": scope, **records[route]}
        ]}]}


def main():
    now, trace, span = time.time_ns(), secrets.token_hex(16), secrets.token_hex(8)
    for route, body in signals(now, trace, span):
        request = Request(GATEWAY + "/v1/" + route, data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=10) as response:
            result = json.load(response)
            partial = result.get("partialSuccess", {})
            if response.status != 200 or any(v not in (0, "0", "") for v in partial.values()):
                raise RuntimeError(f"Gateway rejected {route}")
    print(json.dumps({"service": SERVICE, "unix_seconds": now // 1_000_000_000,
                      "trace_id": trace, "span_id": span}))


if __name__ == "__main__":
    main()
