"""VFO-74 contract example: capture a tool execution outside the LiteLLM proxy.

The gateway cannot observe tools that execute in the agent/tool runner. VFO-74
owns that instrumentation. This example shows the exact contract:

1. Build a schema-version-1 payload object (same shape the LiteLLM adapter
   writes) with the active W3C/OTel trace and span ids and the tool-call id.
2. Redact credential fields before upload (reuse the adapter's `redact`).
3. Upload to the dedicated bucket with an opaque immutable key and the
   integrity metadata the reader requires.

The object's S3 Last-Modified (server-set) is the authoritative capture time
for the seven-day cutoff; `captured_at` is informational and cannot extend it.

Run from this directory:

    python3 examples/vfo74_tool_capture_example.py

with LLM_PAYLOAD_S3_* environment variables pointing at the private endpoint.
"""

import hashlib
import importlib.util
import json
import os
import pathlib
import sys
import uuid
from datetime import datetime, timezone

HERE = pathlib.Path(__file__).resolve().parent
ADAPTER = HERE.parent / "staged" / "litellm-integration" / "llm_payload_capture.py"


def load_adapter():
    spec = importlib.util.spec_from_file_location("llm_payload_capture", ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capture_tool_execution(module, *, trace_id, span_id, tool_call_id,
                           tool_name, arguments, result, error=None):
    """Upload one tool-execution payload. Returns the opaque payload id."""
    payload = {
        "schema_version": module.SCHEMA_VERSION,
        "payload_id": uuid.uuid4().hex,
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {"service.name": os.environ.get("OTEL_SERVICE_NAME", "tool-runner"),
                   "deployment.environment.name": "homelab"},
        "correlation": {"trace_id": trace_id, "span_id": span_id,
                        "request_id": None, "litellm_call_id": None,
                        "tool_call_ids": [tool_call_id]},
        "request": {"tool": tool_name, "arguments": arguments},
        "response": {"result": result},
        "error": None if error is None else {"type": type(error).__name__,
                                             "message": str(error)},
        "status": "failure" if error is not None else "success",
    }
    payload = module.redact(payload)
    body = module.canonical_json(payload)

    import boto3
    from botocore.config import Config as BotoConfig

    client = boto3.client(
        "s3",
        endpoint_url=os.environ["LLM_PAYLOAD_S3_ENDPOINT"],
        region_name=os.environ.get("LLM_PAYLOAD_S3_REGION", "us-east-1"),
        aws_access_key_id=os.environ["LLM_PAYLOAD_S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["LLM_PAYLOAD_S3_SECRET_ACCESS_KEY"],
        use_ssl=os.environ["LLM_PAYLOAD_S3_ENDPOINT"].startswith("https://"),
        config=BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    client.put_object(
        Bucket=os.environ.get("LLM_PAYLOAD_S3_BUCKET", "llm-payloads"),
        Key=f"{payload['payload_id']}.json",
        Body=body,
        ContentType="application/json",
        Metadata={
            "schema-version": str(module.SCHEMA_VERSION),
            "payload-id": payload["payload_id"],
            "sha256": hashlib.sha256(body).hexdigest(),
        },
    )
    # Publish the id on the tool span so Grafana can link it:
    #   span.set_attribute("llm.payload.ref", payload["payload_id"])
    #   span.set_attribute("llm.payload.status", "available")
    return payload["payload_id"]


if __name__ == "__main__":
    module = load_adapter()
    payload_id = capture_tool_execution(
        module,
        trace_id="0" * 32, span_id="0" * 16, tool_call_id="call-demo-1",
        tool_name="example.tool", arguments={"path": "/tmp/demo"},
        result={"ok": True},
    )
    print(json.dumps({"payload_id": payload_id}))
    sys.exit(0)
