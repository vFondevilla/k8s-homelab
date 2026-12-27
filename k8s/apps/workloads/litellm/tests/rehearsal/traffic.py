"""Run inside the disposable gateway, using only HTTP over its loopback."""
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path

ROUTES = {
    "local/Qwen3.8-Flash-Next": "halogen-qwen3.8-flash-next",
    "local/Qwen4-35B-A3B-FP8": "qwen4-35b-a3b-fp8",
}
OPT_OUT = "store_prompts_in_spend_logs"
CHAT = "/v1/chat/completions"
USAGE = {"prompt_tokens": 17, "completion_tokens": 6, "total_tokens": 23}


def ready():
    assert version("litellm") == sys.argv[2]
    assert (os.getuid(), os.getgid()) == (1000, 1000)
    with tempfile.TemporaryFile(dir="/tmp") as f:
        f.write(b"test")
    print(", ".join(f"{p} writable={os.access(p, os.W_OK)}"
                    for p in ("/app", "/app/.cache", "/tmp", os.environ["CHATGPT_TOKEN_DIR"])))
    for endpoint in ("liveliness", "readiness"):
        for _ in range(120):
            try:
                conn = HTTPConnection("127.0.0.1", 4000, timeout=5)
                conn.request("GET", f"/health/{endpoint}")
                with conn.getresponse() as response:
                    if response.status == 200:
                        break
            except OSError:
                pass
            finally:
                conn.close()
            time.sleep(1)
        else:
            raise TimeoutError(endpoint)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, body))
        case, answer, closed = self.server.reply
        if case in ("error", "plain"):
            # Two ways an upstream can echo the tool result in a validation error.
            message = json.dumps({"messages": body["messages"]})
            if case == "plain":
                message = "invalid tool result " + body["messages"][2]["content"]
            self.send(400, {"error": {"message": message, "type": "invalid_request_error"}})
            return
        response = {"id": "chatcmpl-" + uuid.uuid4().hex, "model": body["model"],
                    "created": int(time.time()), "object": "chat.completion"}
        if not body.get("stream"):
            message = {"role": "assistant", "content": answer}
            if case == "ask":
                call = {"id": "call_1", "type": "function",
                        "function": {"name": "lookup", "arguments": json.dumps({"q": answer})}}
                message = {"role": "assistant", "content": None, "tool_calls": [call]}
            self.send(200, dict(response, usage=USAGE, choices=[
                {"index": 0, "message": message, "finish_reason": "tool_calls" if case == "ask" else "stop"}]))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        response["object"] = "chat.completion.chunk"

        def chunk(delta, reason=None, **extra):
            choices = [{"index": 0, "delta": delta, "finish_reason": reason}]
            event = dict(response, choices=choices, **extra)
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
            self.wfile.flush()

        chunk({"role": "assistant", "content": answer})
        if case == "disconnect":
            # Never complete the stream until the client has closed the socket.
            closed.wait(15)
            time.sleep(1)
        try:
            chunk({}, "stop", usage=USAGE)
            self.wfile.write(b"data: [DONE]\n\n")
        except (BrokenPipeError, ConnectionResetError):
            if case != "disconnect":
                raise


def request(path, key=None, payload=None, expected=200, interrupt=False):
    conn = HTTPConnection("127.0.0.1", 4000, timeout=30)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        conn.request("GET" if payload is None else "POST", path,
                     None if payload is None else json.dumps(payload), headers)
        with conn.getresponse() as response:
            if path == "/metrics" and key and response.status == 307:
                assert response.getheader("Location") in ("/metrics/", "http://127.0.0.1:4000/metrics/")
                return request("/metrics/", key)
            assert response.status == expected, f"{path} expected {expected}, got {response.status}"
            data = response.readline() if interrupt else response.read()
            return data, response.getheader("x-litellm-call-id")
    finally:
        conn.close()


def generate(alias, **settings):
    payload = dict(key_alias=alias, **settings)
    data, _ = request("/key/generate", os.environ["LITELLM_MASTER_KEY"], payload)
    return json.loads(data)["key"]


def metrics(key):
    for path in ("/metrics", "/metrics/"):
        request(path, expected=401)
        body, _ = request(path, key)
        assert b"# HELP " in body
    for path, data in [(CHAT, {"model": "forbidden", "messages": []}), ("/key/list", None)]:
        denial, _ = request(path, key, data, expected=403)
        assert b"Virtual key is not allowed to call this route" in denial
    return body


def smoke(phase, keys):
    auth = Path(os.environ["CHATGPT_TOKEN_DIR"]) / os.environ["CHATGPT_AUTH_FILE"]
    if phase == "before":
        keys = {"investigation": generate("investigation", models=list(ROUTES), metadata={OPT_OUT: False}),
                "control": generate("control", models=list(ROUTES)),
                "metrics": generate("metrics", allowed_routes=["/metrics"])}
    else:
        assert auth.read_text() == '{"dummy":true}'
    auth.with_suffix(".tmp").write_text('{"dummy":true}')
    auth.with_suffix(".tmp").replace(auth)
    for alias in ("investigation", "control"):
        key = keys[alias]
        info = json.loads(request("/key/info", key)[0])["info"]
        assert info["key_alias"] == alias and sorted(info["models"]) == sorted(ROUTES)
        assert info["metadata"].get(OPT_OUT) is (False if alias == "investigation" else None)
        assert {m["id"] for m in json.loads(request("/v1/models", key)[0])["data"]} == set(ROUTES)
    return keys


def conversation(server, alias, key, model, full):
    prefix = "Marker" + uuid.uuid4().hex
    history = [{"role": "user", "content": prefix + "Prompt"}]
    cases = ["ask", "tool"]
    if full:
        cases += ["follow", "stream", "error", "plain", "disconnect"]
    for case in cases:
        messages = history.copy()
        if case not in ("ask", "tool"):
            messages.append({"role": "user", "content": prefix + case + "Followup"})
        payload = {"model": model, "messages": messages, "stream": case in ("stream", "disconnect")}
        if case == "ask":
            payload["tools"] = [{"type": "function", "function": {
                "name": "lookup", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}]
        if case == "follow":
            # A caller cannot override an authenticated opt-out, or forge one.
            override = {OPT_OUT: alias == "investigation"}
            payload["metadata"] = {**override, "user_api_key_metadata": override}
        answer = prefix + case + "Answer"
        closed = threading.Event()
        server.reply = case, answer, closed
        error = case in ("error", "plain")
        raw, call_id = request(CHAT, key, payload, expected=400 if error else 200,
                               interrupt=case == "disconnect")
        closed.set()
        assert len(server.calls) == 1, (model, case, len(server.calls))
        path, body = server.calls.pop()
        assert path == CHAT and body["model"] == ROUTES[model]
        if case != "ask":
            assert prefix + "Result" in json.dumps(body["messages"])
        if not error:
            assert answer.encode() in raw, (case, "missing answer")
        if case in ("ask", "tool"):
            message = json.loads(raw)["choices"][0]["message"]
            history.append(message)
            if case == "ask":
                call = message["tool_calls"][0]
                assert call["function"]["name"] == "lookup"
                history.append({"role": "tool", "tool_call_id": call["id"], "content": prefix + "Result"})
        if case == "stream":
            assert b"data: [DONE]" in raw
        if case == "disconnect":
            assert b"[DONE]" not in raw
        yield dict(alias=alias, model=model, case=case, prefix=prefix, call_id=call_id)


def main():
    if not __debug__ or os.listdir("/sys/class/net") != ["lo"]:
        raise SystemExit("Requires assertions and the rehearsal's isolated loopback network")
    phase = sys.argv[1]
    if phase == "ready":
        ready()
        return
    keys = smoke(phase, json.load(sys.stdin))
    full = phase in ("stock", "guarded")
    calls = []
    servers = {}
    for port, model in enumerate(ROUTES, 9001):
        server = ThreadingHTTPServer(("127.0.0.1", port), Provider)
        server.calls = []
        servers[model] = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
    for alias in ("investigation", "control"):
        for model, server in servers.items():
            calls.extend(conversation(server, alias, keys[alias], model, full))
    if full:
        prefix = "Marker" + uuid.uuid4().hex
        denied = {"model": "local/unlisted", "messages": [{"role": "user", "content": prefix}]}
        request(CHAT, keys["investigation"], denied, expected=403)
        calls.append(dict(alias="investigation", model=denied["model"], case="denied", prefix=prefix))
    time.sleep(2)  # let interrupted streams settle and callback metrics arrive
    assert not any(s.calls for s in servers.values())
    samples = metrics(keys["metrics"]).decode()
    assert not any(call["prefix"] in samples for call in calls)
    if full:
        for metric in ("proxy_total_requests_metric_total", "proxy_failed_requests_metric_total",
                       "total_tokens_metric_total", "request_total_latency_metric_count",
                       "llm_api_time_to_first_token_metric_count"):
            for model in ROUTES:
                assert any(line.startswith("litellm_" + metric + "{") and
                           f'requested_model="{model}"' in line and float(line.split()[-1]) > 0
                           for line in samples.splitlines()), (model, metric)
    print(json.dumps(dict(keys=keys, calls=calls)))


if __name__ == "__main__":
    main()
