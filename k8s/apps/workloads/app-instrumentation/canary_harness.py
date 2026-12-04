"""Reference contract harness: application turn -> LLM call -> actual tool execution.

This is test infrastructure for the VFO-74 contract (not a lab application).
It shows the minimal wiring an owned LiteLLM-SDK application needs:

- one parent span per agent turn;
- an ``llm.call`` client span around each ``litellm`` call with W3C context
  active so the LiteLLM payload callback (VFO-73) attaches ``llm.payload.ref``
  to it;
- ``tool_execution`` child spans for tools the model asked to run outside the
  proxy, with full redacted arguments/results through the shared CaptureCore.

Applications with their own runner (Hermes) integrate through their native
extension surface instead — see ``staged/hermes-lab-telemetry``.
"""

from __future__ import annotations

import json as _json


def run_agent_turn(telemetry, litellm, *, prompt, api_base, api_key, tools, tool_handlers,
                   stream=False, num_retries=0):
    """Execute one model turn plus any requested tool executions. Returns a dict."""
    tracer = telemetry.current_handle().tracer
    with tracer.start_as_current_span("agent.turn") as turn_span:
        outcome = {"tool_results": [], "content": None, "error": None}
        try:
            from opentelemetry.trace import set_span_in_context
            with telemetry.llm_call_span("mock") as llm_span:
                llm_context = set_span_in_context(llm_span)
                span_ctx = llm_span.get_span_context()
                kwargs = dict(model="openai/mock", api_base=api_base, api_key=api_key,
                              messages=[{"role": "user", "content": prompt}],
                              tools=tools, num_retries=num_retries,
                              # VFO-73 contract: LiteLLM's logging callback may
                              # run off the caller thread, so the W3C context
                              # travels explicitly in metadata.
                              metadata={"traceparent": "00-{}-{}-01".format(
                                  format(span_ctx.trace_id, "032x"),
                                  format(span_ctx.span_id, "016x"))})
                if stream:
                    stream_obj = litellm.completion(stream=True, **kwargs)
                    chunks = list(stream_obj)
                    content_parts = []
                    fragments: dict = {}
                    for chunk in chunks:
                        delta = chunk.choices[0].delta if chunk.choices else None
                        if delta is None:
                            continue
                        if getattr(delta, "content", None):
                            content_parts.append(delta.content)
                        for call in (getattr(delta, "tool_calls", None) or []):
                            get = (lambda key, obj=call: obj.get(key)) if isinstance(call, dict) \
                                else (lambda key, obj=call: getattr(obj, key, None))
                            fragment = fragments.setdefault(get("index") or 0, {
                                "id": None, "name": "", "arguments": ""})
                            if get("id"):
                                fragment["id"] = get("id")
                            function = get("function")
                            if function:
                                fget = (lambda key, obj=function: obj.get(key)) \
                                    if isinstance(function, dict) \
                                    else (lambda key, obj=function: getattr(obj, key, None))
                                if fget("name"):
                                    fragment["name"] += fget("name")
                                if fget("arguments"):
                                    fragment["arguments"] += fget("arguments") or ""
                    outcome["content"] = "".join(content_parts)
                    response_tool_calls = [
                        {"id": f["id"], "function": {"name": f["name"], "arguments": f["arguments"]}}
                        for f in fragments.values() if f["id"]]
                    usage = getattr(chunks[-1], "usage", None) if chunks else None
                    telemetry.record_llm_usage(llm_span,
                                               getattr(usage, "__dict__", None) or {})
                else:
                    response = litellm.completion(**kwargs)
                    message = response.choices[0].message
                    outcome["content"] = message.content
                    response_tool_calls = message.tool_calls or []
                    telemetry.record_llm_usage(llm_span, getattr(response.usage, "__dict__", None)
                                               or {}, getattr(response, "model", None))
            def _attr(obj, key):
                return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
            for call in response_tool_calls:
                function = _attr(call, "function")
                name = _attr(function, "name")
                raw_arguments = _attr(function, "arguments")
                try:
                    arguments = _json.loads(raw_arguments) if isinstance(raw_arguments, str) \
                        else dict(raw_arguments)
                except Exception:
                    arguments = {"raw": raw_arguments}
                handler = tool_handlers.get(name)
                with telemetry.tool_execution(name, arguments, parent_context=llm_context,
                                              tool_call_id=_attr(call, "id")) as execution:
                    result = handler(**arguments) if handler else {"error": "unknown tool"}
                    execution.set_result(result)
                outcome["tool_results"].append({"tool": name, "result": result})
        except BaseException as exc:
            turn_span.set_attribute("error.type", type(exc).__name__)
            outcome["error"] = type(exc).__name__
            if isinstance(exc, KeyboardInterrupt):
                raise
            return outcome
        return outcome
