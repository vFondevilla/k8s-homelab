"""Obtain a correlation line from the real PR49 CaptureCore, not a copied shape."""
import importlib.util
import io
import json
import os
import pathlib

TRACE = '0af7651916cd43dd8448eb211c9ad6d7'

def capture_event():
    default = pathlib.Path(__file__).resolve().parents[7] / 'workloads/llm-payloads/staged/litellm-integration/llm_payload_capture.py'
    path = pathlib.Path(os.environ.get('PAYLOAD_CAPTURE_ADAPTER', str(default)))
    if not path.is_file():
        raise RuntimeError('Set PAYLOAD_CAPTURE_ADAPTER to the reviewed PR49 adapter; do not substitute a fabricated log fixture')
    spec = importlib.util.spec_from_file_location('grafana_capture_fixture', path)
    adapter = importlib.util.module_from_spec(spec); adapter.CORE_ONLY = True; spec.loader.exec_module(adapter)
    stream = io.StringIO()
    config = adapter.CaptureConfig(env={'LLM_PAYLOAD_CAPTURE_ENABLED':'true'})
    core = adapter.CaptureCore(config, uploader=lambda *_: None, event_stream=stream)
    payload = adapter.build_payload({'messages':[{'role':'user','content':'private-canary-body'}]},
        {'choices':[{'message':{'content':'private-canary-response'}}]},
        trace_id=TRACE, span_id='b7ad6b7169203331')
    status, ref = core.submit_async(payload)
    assert status == 'queued'
    core.drain()
    assert 'private-canary' not in stream.getvalue()
    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
    row = next(row for row in rows if row['llm.payload.status'] == 'available')
    assert row['llm.payload.ref'] == ref and row['trace_id'] == TRACE
    return json.dumps(row), ref
