#!/usr/bin/env python3
"""End-to-end Alertmanager behavior test against the pinned 0.28 binary.

Runs the composed VFO-76 configuration (fake Slack webhook and a loopback
heartbeat sink substituted for the private endpoints; the bearer token
file path is rewritten to a temp file) against a real Alertmanager 0.28
and a loopback mock sink. Proves: Watchdog routing and the PR44 webhook
version-4 shape, grouping, inhibition, silence suppression, severity
routing and resolved notifications. No real Slack, VPS or network
endpoint is contacted.

Requires ALERTMANAGER_BINARY pointing at alertmanager 0.28.x.
"""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
STAGED = os.path.dirname(HERE)
PROM = os.path.dirname(os.path.dirname(STAGED))
AM = os.environ["ALERTMANAGER_BINARY"]

sys.path.insert(0, HERE)
import mock_sink  # noqa: E402


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def alert(name, severity, **labels):
    labels.update({"alertname": name, "severity": severity, "cluster": "lab"})
    return {"labels": labels, "startsAt": iso(now())}


def main():
    tmp = tempfile.mkdtemp(prefix="vfo76-am-")
    sink_log = os.path.join(tmp, "sink.jsonl")
    os.environ["VFO76_SINK_LOG"] = sink_log
    sink = mock_sink.start(0)
    sink_port = sink.server_address[1]

    es_path = os.path.join(
        os.path.dirname(STAGED), "alertmanager-secret-bootstrap/external-secret.yaml")
    with open(es_path, encoding="utf-8") as fh:
        config_text = yaml.safe_load(fh)["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
    token_file = os.path.join(tmp, "token")
    with open(token_file, "w", encoding="utf-8") as fh:
        fh.write("fake-token\n")
    # Test-only substitutions: loopback sinks and a writable token path.
    config_text = config_text.replace(
        "{{ .slack_webhook_url }}", f"http://127.0.0.1:{sink_port}/slack")
    config_text = config_text.replace(
        "https://vps-watchdog.tailnet-placeholder.ts.net:9787/heartbeat",
        f"http://127.0.0.1:{sink_port}/heartbeat")
    config_text = config_text.replace(
        "/etc/alertmanager/secrets/vps-watchdog-heartbeat/token", token_file)
    # Resolved notifications are delivered on the group interval; shorten
    # only the root group_interval so the test proves the behavior without
    # waiting the production 5m cadence.
    config_text = config_text.replace("group_interval: 5m", "group_interval: 30s")
    config_path = os.path.join(tmp, "alertmanager.yaml")
    with open(config_path, "w", encoding="utf-8") as fh:
        fh.write(config_text)

    import socket
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    am_port = probe.getsockname()[1]
    probe.close()
    am_url = f"http://127.0.0.1:{am_port}"
    am_log = open(os.path.join(tmp, "alertmanager.log"), "wb")
    am = subprocess.Popen(
        [AM, f"--config.file={config_path}", f"--storage.path={tmp}/am",
         f"--web.listen-address=127.0.0.1:{am_port}"],
        stdout=am_log, stderr=subprocess.STDOUT)
    failures = []
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"{am_url}/-/ready", timeout=1).read()
                break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("alertmanager did not become ready")

        def post(path, body):
            req = urllib.request.Request(
                am_url + path, data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read() or b"{}")

        def delete(path):
            req = urllib.request.Request(am_url + path, method="DELETE")
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()

        silence = post("/api/v2/silences", {
            "matchers": [{"name": "alertname", "value": "TestSilenced",
                          "isRegex": False}],
            "startsAt": iso(now() - datetime.timedelta(minutes=1)),
            "endsAt": iso(now() + datetime.timedelta(minutes=15)),
            "createdBy": "vfo76-test", "comment": "silence behavior test",
        })
        silence_id = silence["silenceID"]

        post("/api/v2/alerts", [
            alert("Watchdog", "none"),
            alert("TestGroupingCritical", "critical", instance="a"),
            alert("TestGroupingCritical", "critical", instance="b"),
            alert("TestInhibit", "critical"),
            alert("TestInhibit", "warning"),
            alert("TestSilenced", "critical"),
            alert("TestWarn", "warning"),
            alert("TestInfo", "info"),
        ])

        # warning group_wait is 2m; wait past it plus delivery slack.
        time.sleep(145)

        records = [json.loads(line) for line in open(sink_log, encoding="utf-8")]
        heartbeats = [r for r in records if r["path"].startswith("/heartbeat")]
        slacks = [r for r in records if r["path"].startswith("/slack")]
        texts = [json.dumps(r["payload"]) for r in slacks]

        def expect(name, ok):
            print(("PASS " if ok else "FAIL ") + name)
            if not ok:
                failures.append(name)

        expect("heartbeat delivered to vps-watchdog sink", len(heartbeats) >= 1)
        hb = heartbeats[0]["payload"] if heartbeats else {}
        expect("webhook version is 4", hb.get("version") == "4"
               or str(hb.get("version")) == "4")
        expect("webhook receiver is vps-watchdog", hb.get("receiver") == "vps-watchdog")
        expect("webhook status is firing", hb.get("status") == "firing")
        expect("webhook carries only firing Watchdog alerts",
               bool(hb.get("alerts")) and all(
                   a["labels"]["alertname"] == "Watchdog" for a in hb["alerts"]))
        expect("firing Watchdog has the zero endsAt Alertmanager 0.28 emits",
               all(a.get("endsAt", "").startswith("0001-01-01")
                   for a in hb.get("alerts", [])))
        expect("webhook alert count within max_alerts",
               len(hb.get("alerts", [])) <= 8)
        expect("no truncation", hb.get("truncatedAlerts", 0) == 0)

        grouping = [t for t in texts if "TestGroupingCritical" in t
                    and "FIRING" in t]
        expect("critical grouping: one firing notification for both instances",
               len(grouping) == 1 and bool(grouping)
               and "FIRING:2" in grouping[0])
        expect("inhibition: critical delivered",
               any("TestInhibit" in t and "critical" in t for t in texts))
        expect("inhibition: matching warning suppressed",
               not any("TestInhibit" in t and "warning" in t for t in texts))
        expect("silence suppresses the silenced alert",
               not any("TestSilenced" in t for t in texts))
        expect("warning routed and delivered",
               any("TestWarn" in t for t in texts))
        expect("info routed and delivered", any("TestInfo" in t for t in texts))
        expect("Watchdog never reaches Slack",
               not any("Watchdog" in t for t in texts))

        post("/api/v2/alerts", [{
            "labels": {"alertname": "TestGroupingCritical", "severity": "critical",
                       "cluster": "lab", "instance": "a"},
            "startsAt": iso(now() - datetime.timedelta(hours=1)),
            "endsAt": iso(now() - datetime.timedelta(minutes=1)),
        }, {
            "labels": {"alertname": "TestGroupingCritical", "severity": "critical",
                       "cluster": "lab", "instance": "b"},
            "startsAt": iso(now() - datetime.timedelta(hours=1)),
            "endsAt": iso(now() - datetime.timedelta(minutes=1)),
        }])
        resolved_ok = False
        deadline = time.time() + 60
        while time.time() < deadline:
            records = [json.loads(line) for line in open(sink_log, encoding="utf-8")]
            texts = [json.dumps(r["payload"])
                     for r in records if r["path"].startswith("/slack")]
            if any("TestGroupingCritical" in t and "RESOLVED" in t
                   for t in texts):
                resolved_ok = True
                break
            time.sleep(2)
        expect("resolved notification delivered", resolved_ok)

        delete(f"/api/v2/silence/{silence_id}")
    finally:
        am.terminate()
        am.wait(timeout=10)
        sink.shutdown()

    if failures:
        print(f"\n{len(failures)} e2e check(s) failed: {failures}")
        sys.exit(1)
    print("\nAll Alertmanager e2e checks passed.")


if __name__ == "__main__":
    main()
