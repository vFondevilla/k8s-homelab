#!/usr/bin/env python3
"""Loopback mock Slack webhook and VPS heartbeat sink (test-only).

Records every POST body as one JSON line in the file given by
VFO76_SINK_LOG. Slack paths answer 200 (like Slack), heartbeat paths
answer 202 (like the PR44 receiver). Nothing here contacts Slack, the
VPS, or any real endpoint.
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class Sink(BaseHTTPRequestHandler):
    log_file = None

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {"raw": raw.decode("utf-8", "replace")}
        record = {"path": self.path, "payload": payload}
        with open(self.log_file, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        code = 500 if self.path.startswith("/failure") else (202 if self.path.startswith("/heartbeat") else 200)
        self.send_response(code)
        self.end_headers()
        if not self.path.startswith("/heartbeat"):
            # Real Slack answers the literal string "ok"; Alertmanager
            # treats anything else as a delivery failure.
            self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def start(port=0):
    sink_file = os.environ["VFO76_SINK_LOG"]
    Sink.log_file = sink_file
    server = HTTPServer(("127.0.0.1", port), Sink)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


if __name__ == "__main__":
    srv = start(int(os.environ.get("VFO76_SINK_PORT", "9191")))
    print(f"listening on 127.0.0.1:{srv.server_address[1]}", flush=True)
    threading.Event().wait()
