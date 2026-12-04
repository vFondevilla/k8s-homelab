#!/usr/bin/env python3
"""End-to-end Alertmanager behavior test against the pinned 0.28 binary.

Runs the composed VFO-76 configuration (fake Slack webhook and a loopback
Slack sink and the real PR44 HeartbeatReceiver bound to loopback (the
bearer token file is temporary) against Alertmanager 0.28. Proves actual
failure/recovery delivery, webhook size/shape, source-scoped inhibition,
and reads Alertmanager's real failure metric labels after rejection. No
real Slack, VPS or lab endpoint is contacted.

Requires ALERTMANAGER_BINARY pointing at alertmanager 0.28.x.
"""
import datetime
import json
import os
import signal
import importlib.util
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
    open(sink_log, "w", encoding="utf-8").close()
    os.environ["VFO76_SINK_LOG"] = sink_log
    sink = mock_sink.start(0)
    sink_port = sink.server_address[1]

    watchdog_path = os.environ.get("WATCHDOG_SOURCE_PATH", "")
    if not watchdog_path or not os.path.isfile(watchdog_path):
        raise RuntimeError("WATCHDOG_SOURCE_PATH must point to the reviewed PR44 watchdog.py")
    spec = importlib.util.spec_from_file_location("vfo77_watchdog", watchdog_path)
    watchdog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watchdog)
    accepted = []
    token = "fake-watchdog-token-for-local-validation-123456"
    receiver = watchdog.HeartbeatReceiver(
        "127.0.0.1", 0, token, accepted.append, lambda: {},
        lambda: "vfo77_watchdog_up 1\n").start()
    receiver_url = f"http://127.0.0.1:{receiver.port}/heartbeat"

    es_path = os.path.join(
        os.path.dirname(STAGED), "alertmanager-secret-bootstrap/external-secret.yaml")
    with open(es_path, encoding="utf-8") as fh:
        config_text = yaml.safe_load(fh)["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
    token_file = os.path.join(tmp, "token")
    with open(token_file, "w", encoding="utf-8") as fh:
        fh.write("deliberately-wrong-token\n")
    # Test-only substitutions: loopback sinks and a writable token path.
    config_text = config_text.replace(
        "{{ .slack_webhook_url }}", f"http://127.0.0.1:{sink_port}/slack")
    config_text = config_text.replace(
        "https://vps-watchdog.tailnet-placeholder.ts.net:9787/heartbeat",
        receiver_url)
    config_text = config_text.replace(
        "/etc/alertmanager/secrets/vps-watchdog-heartbeat/token", token_file)
    # Resolved notifications are delivered on the group interval; shorten
    # only the root group_interval so the test proves the behavior without
    # waiting the production 5m cadence.
    config_text = config_text.replace("group_wait: 30s", "group_wait: 10s")
    config_text = config_text.replace("group_interval: 5m", "group_interval: 30s")
    config_text = config_text.replace("group_interval: 1m", "group_interval: 10s")
    config_text = config_text.replace("group_wait: 2m", "group_wait: 10s")
    config_text = config_text.replace("repeat_interval: 1m", "repeat_interval: 10s")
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
         "--cluster.listen-address=",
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

        def expect(name, ok):
            print(("PASS " if ok else "FAIL ") + name)
            if not ok:
                failures.append(name)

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

        direct_payload = {
            "version": "4", "receiver": "vps-watchdog", "status": "firing",
            "truncatedAlerts": 0,
            "alerts": [{"status": "firing", "labels": {"alertname": "Watchdog"},
                        "endsAt": "0001-01-01T00:00:00Z"}],
        }
        direct_req = urllib.request.Request(
            receiver_url, data=json.dumps(direct_payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {token}"}, method="POST")
        with urllib.request.urlopen(direct_req, timeout=5) as response:
            expect("real PR44 receiver returns HTTP 202", response.status == 202)
        accepted.clear()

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
            alert("Watchdog", "warning", instance="same-source"),
            alert("TestWatchdogInhibit", "critical", instance="same-source"),
            alert("TestGroupingCritical", "critical", instance="a"),
            alert("TestGroupingCritical", "critical", instance="b"),
            alert("TestInhibit", "critical", instance="same-source"),
            alert("TestInhibit", "warning", instance="same-source"),
            alert("TestSilenced", "critical"),
            alert("TestWarn", "warning"),
            alert("TestInfo", "info"),
        ])

        # warning group_wait is 2m; wait past it plus delivery slack.
        # Wait for Slack's warning route and at least one rejected heartbeat.
        deadline = time.time() + 150
        failed_metric = False
        while time.time() < deadline:
            try:
                metrics = urllib.request.urlopen(f"{am_url}/metrics", timeout=2).read().decode()
                if any(line.startswith("alertmanager_notifications_failed_total{")
                       and 'integration="webhook"' in line
                       and float(line.rsplit(" ", 1)[-1]) > 0
                       for line in metrics.splitlines()):
                    failed_metric = True
                    break
            except Exception:
                pass
            time.sleep(1)

        records = [json.loads(line) for line in open(sink_log, encoding="utf-8")]
        slacks = [r for r in records if r["path"].startswith("/slack")]
        texts = [json.dumps(r["payload"]) for r in slacks]

        expect("rejected synthetic delivery increments actual Alertmanager metric",
               failed_metric)
        # Correct the temporary token and wait for Alertmanager's configured retry.
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
        am.send_signal(signal.SIGHUP)
        time.sleep(1)
        expect("Alertmanager reloads recovered synthetic token", am.poll() is None)
        # A new firing Watchdog alert changes the receiver group and drives
        # an immediate fresh request after the credential reload.
        post("/api/v2/alerts", [alert("Watchdog", "none", instance="recovery-canary")])
        accepted_deadline = time.time() + 30
        while time.time() < accepted_deadline and not accepted:
            time.sleep(0.5)
        expect("real PR44 receiver accepts after token recovery", len(accepted) >= 1)
        hb = accepted[0] if accepted else {}
        expect("webhook version is 4", hb.get("version") == "4"
               or str(hb.get("version")) == "4")
        expect("webhook receiver is vps-watchdog", hb.get("receiver") == "vps-watchdog")
        expect("webhook status is firing", hb.get("status") == "firing")
        expect("webhook carries only firing Watchdog alerts",
               bool(hb.get("alerts")) and all(
                   a["labels"]["alertname"] == "Watchdog" for a in hb["alerts"]))
        expect("generic critical inhibition cannot suppress Watchdog",
               any(a.get("labels", {}).get("severity") == "warning"
                   for a in hb.get("alerts", [])))
        expect("firing Watchdog has Alertmanager 0.28 zero endsAt",
               all(a.get("endsAt", "") == "0001-01-01T00:00:00Z"
                   for a in hb.get("alerts", [])))
        expect("webhook body is at most 4KiB",
               len(json.dumps(hb, separators=(",", ":")).encode()) <= 4096)
        expect("webhook alert count within max_alerts",
               len(hb.get("alerts", [])) <= 8)
        expect("no truncation", hb.get("truncatedAlerts", 0) == 0)
        expect("real receiver callback recorded the accepted heartbeat",
               bool(accepted) and accepted[0].get("receiver") == "vps-watchdog")
        # Allow warning/info group_wait (2m) to elapse for Slack routing checks.
        slack_deadline = time.time() + 150
        while time.time() < slack_deadline:
            records = [json.loads(line) for line in open(sink_log, encoding="utf-8")]
            texts = [json.dumps(r["payload"]) for r in records
                     if r["path"].startswith("/slack")]
            if any("TestWarn" in t for t in texts) and any("TestInfo" in t for t in texts):
                break
            time.sleep(1)

        grouping = [t for t in texts if "TestGroupingCritical" in t
                    and "FIRING" in t]
        expect("critical grouping: one firing notification for both instances",
               len(grouping) == 1 and bool(grouping)
               and "FIRING:2" in grouping[0])
        expect("inhibition: critical delivered",
               any("TestInhibit" in t and "critical" in t for t in texts))
        expect("inhibition: matching warning suppressed",
               not any("TestInhibit" in t and "warning" in t for t in texts))
        post("/api/v2/alerts", [
            alert("TestScoped", "critical", instance="source-a"),
            alert("TestScoped", "warning", instance="source-a"),
            alert("TestScoped", "warning", instance="source-b"),
            alert("TestUnrelatedSymptom", "warning", instance="source-a"),
        ])
        time.sleep(35)
        records = [json.loads(line) for line in open(sink_log, encoding="utf-8")]
        scoped_texts = [json.dumps(r["payload"]) for r in records
                        if r["path"].startswith("/slack")]
        expect("inhibition suppresses matching source but preserves independent source",
               any("TestScoped" in t and "source-b" in t and "warning" in t
                   for t in scoped_texts)
               and not any("TestScoped" in t and "source-a" in t and "warning" in t
                           for t in scoped_texts))
        expect("critical alert preserves an unrelated warning on the same source",
               any("TestUnrelatedSymptom" in t and "source-a" in t and "warning" in t
                   for t in scoped_texts))
        expect("silence suppresses the silenced alert",
               not any("TestSilenced" in t for t in texts))
        expect("warning routed and delivered",
               any("TestWarn" in t for t in texts))
        expect("info routed and delivered", any("TestInfo" in t for t in texts))
        expect("Watchdog never reaches Slack",
               not any(" Watchdog " in t for t in texts))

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
        receiver.stop()

    if failures:
        print(f"\n{len(failures)} e2e check(s) failed: {failures}")
        sys.exit(1)
    print("\nAll Alertmanager e2e checks passed.")


if __name__ == "__main__":
    main()
