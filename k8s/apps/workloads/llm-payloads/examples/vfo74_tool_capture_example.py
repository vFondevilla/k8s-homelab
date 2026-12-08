"""VFO-74 example: bounded asynchronous capture for an out-of-proxy tool.

Set the same ``LLM_PAYLOAD_CAPTURE_*`` environment variables used by the
LiteLLM callback. ``capture_tool_execution`` returns immediately with an
opaque reference and admission status; its bounded preparation and upload
workers preserve the VFO-73 schema, redaction, retry-age, queue and metrics
contract. ``queued`` means memory admission only. A payload is not available
until Garage accepts the write; outages are observable as ``failed`` and are
never recorded as a durable failure ledger.

Off-cluster Hermes tool writer (VFO-74 VM): point
``LLM_PAYLOAD_S3_ENDPOINT`` at the private signed-S3 write endpoint
``https://llm-payload-writer.prod.fondevilla.io`` (path-style, region
``us-east-1``) and authenticate with the write-only ``hermes-tool-payloads``
key delivered through the protected handoff — never the reader, owner or
shared LiteLLM writer identity. The endpoint proxy forwards the SigV4
``Host``, path, signed headers and body verbatim and accepts only
``PUT /llm-payloads/<32 lowercase hex>.json`` without a query string; sign
the standard SigV4 headers against that hostname. See the component README
"Hermes tool writer" section for the full contract.
"""

import importlib.util
import os
import pathlib
import uuid
from datetime import datetime, timezone

HERE = pathlib.Path(__file__).resolve().parent
ADAPTER = HERE.parent / "staged" / "litellm-integration" / "llm_payload_capture.py"


def load_adapter():
    spec = importlib.util.spec_from_file_location("llm_payload_capture", ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_module = load_adapter()
_core = _module._build_core(_module.CaptureConfig())


def capture_tool_execution(*, trace_id, span_id, tool_call_id,
                           tool_name, arguments, result, error=None):
    """Return ``(status, payload_id)`` without doing redaction or S3 I/O inline."""
    payload_id = uuid.uuid4().hex
    _, _, active_span = _module._otel_context()
    payload = {
        "schema_version": _module.SCHEMA_VERSION,
        "payload_id": payload_id,
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {"service.name": os.environ.get("OTEL_SERVICE_NAME", "tool-runner"),
                   "deployment.environment.name": "homelab"},
        "correlation": {"trace_id": trace_id, "span_id": span_id,
                        "request_id": None, "litellm_call_id": None,
                        "tool_call_ids": [tool_call_id]},
        "request": {"tool": tool_name, "arguments": arguments},
        "response": {"result": result},
        # Exception messages may contain request/response bodies or credentials.
        "error": None if error is None else {"type": type(error).__name__},
        "status": "failure" if error is not None else "success",
        "_span": active_span,
    }
    return _core.submit_async(payload)


if __name__ == "__main__":
    status, payload_id = capture_tool_execution(
        trace_id="0" * 32, span_id="0" * 16, tool_call_id="call-demo-1",
        tool_name="example.tool", arguments={"path": "/tmp/demo"},
        result={"ok": True},
    )
    print(f"capture_admission={status} payload_ref={payload_id}")
