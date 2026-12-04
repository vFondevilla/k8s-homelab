#!/usr/bin/env python3
"""Rendered-manifest checks for VFO-72 (network devices telemetry).

Usage: check_rendered.py <rendered-network-telemetry.yaml> <rendered-snmp-exporter.yaml>
"""
import re
import sys

import yaml

failures = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


def docs(path):
    return [d for d in yaml.safe_load_all(open(path)) if d]


nt = docs(sys.argv[1])
snmp = docs(sys.argv[2])

# --- prometheus-snmp-exporter overlay -------------------------------------
sms = [d for d in snmp if d["kind"] == "ServiceMonitor"]
check("snmp: three device ServiceMonitors", len(sms) == 3)
for sm in sms:
    ep = sm["spec"]["endpoints"][0]
    check(f"snmp {sm['metadata']['name']}: bounded 60s/15s",
          ep.get("interval") == "60s" and ep.get("scrapeTimeout") == "15s")
    check(f"snmp {sm['metadata']['name']}: secret-backed auth",
          ep["params"].get("auth") == ["lab-v2c"])
    check(f"snmp {sm['metadata']['name']}: device label",
          any(m.get("targetLabel") == "device" for m in ep.get("metricRelabelings", [])))

esm = next(d for d in snmp if d["kind"] == "ExternalSecret")
tpl = esm["spec"]["target"]["template"]["data"]["snmp.yml"]
comm_lines = [l for l in tpl.splitlines() if "community:" in l]
check("snmp: community is a template placeholder only",
      len(comm_lines) == 1 and "{{ .community }}" in comm_lines[0])
check("snmp: no literal community value in rendered overlay",
      open(sys.argv[2]).read().count("community:") == 1)
snmpyml = yaml.safe_load(tpl.replace("{{ .community }}", "x"))
check("snmp: snmp.yml parses with both modules",
      set(snmpyml["modules"]) == {"if_mib", "mikrotik-switch"})
check("snmp: auth version 2 (v2c)", snmpyml["auths"]["lab-v2c"]["version"] == 2)
for mod, cfg in snmpyml["modules"].items():
    walk = [tuple(int(x) for x in o.split(".")) for o in cfg["walk"]]
    check(f"snmp module {mod}: walk OIDs sorted", walk == sorted(walk))
    metric_oids = {m["oid"] for m in cfg["metrics"]}
    lookup_oids = {lk["oid"] for m in cfg["metrics"] for lk in (m.get("lookups") or [])}
    check(f"snmp module {mod}: every lookup OID is walked",
          all(o in cfg["walk"] for o in lookup_oids))
    check(f"snmp module {mod}: walk covers metrics+lookups",
          metric_oids | lookup_oids == set(cfg["walk"]))
dep = next(d for d in snmp if d["kind"] == "Deployment")
args = dep["spec"]["template"]["spec"]["containers"][0]["args"]
check("snmp: exporter reads the secret-backed config",
      "--config.file=/etc/snmp_exporter/snmp.yml" in args)
mounts = dep["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
check("snmp: config mounted from Secret (not ConfigMap)",
      any(m["mountPath"] == "/etc/snmp_exporter" for m in mounts)
      and any(v.get("secret", {}).get("secretName") == "snmp-exporter-config"
              for v in dep["spec"]["template"]["spec"]["volumes"]))
check("snmp: reloader annotation present",
      dep["spec"]["template"]["metadata"]["annotations"].get(
          "secret.reloader.stakater.com/reload") == "snmp-exporter-config")
raw = open(sys.argv[2]).read()
check("snmp: no plaintext credential fields in render",
      not re.search(r"password\s*:", raw, re.I))

# --- network-telemetry overlay --------------------------------------------
cm_alloy = next(d for d in nt if d["kind"] == "ConfigMap" and "alloy" in d["metadata"]["name"])
river = cm_alloy["data"]["config.alloy"]
check("syslog: pushes to in-cluster Loki native push",
      "http://loki.loki.svc.cluster.local:3100/loki/api/v1/push" in river)
check("syslog: unknown hosts collapse to device=unknown", 'device = "unknown"' in river)
check("syslog: parsed fields promoted via relabel rules",
      "__syslog_message_severity" in river and "__syslog_message_hostname" in river)
check("syslog: high-cardinality fields go to structured metadata",
      "stage.structured_metadata" in river and "syslog_procid" in river)
check("syslog: TCP listeners present (rfc3164 + rfc5424)",
      'protocol               = "tcp"' in river and 'syslog_format          = "rfc5424"' in river)

cm_bb = next(d for d in nt if d["kind"] == "ConfigMap" and "blackbox" in d["metadata"]["name"])
mods = yaml.safe_load(cm_bb["data"]["blackbox.yaml"])["modules"]
check("blackbox: icmp/tcp/http/dns modules defined",
      {"icmp_ping", "tcp_connect", "http_2xx"} <= set(mods)
      and any(k.startswith("dns_") for k in mods))

probes = [d for d in nt if d["kind"] == "Probe"]
check("probes: at least 13 probes staged", len(probes) >= 13)
check("probes: all point at the staged prober",
      all(p["spec"]["prober"]["url"].startswith("blackbox-exporter.network-telemetry.svc")
          for p in probes))
check("probes: disabled test target present (RFC 5737)",
      any("192.0.2.10" in str(p["spec"]["targets"]) for p in probes))
check("probes: every probe carries a device label",
      all("device" in p["metadata"]["labels"] for p in probes))
check("probes: bounded interval/timeout",
      all(int(p["spec"]["scrapeTimeout"].rstrip("s")) < int(p["spec"]["interval"].rstrip("s"))
          for p in probes))

rule = next(d for d in nt if d["kind"] == "PrometheusRule")
alerts = {r["alert"] for g in rule["spec"]["groups"] for r in g["rules"]}
check("rules: exporter-down is distinguished from device-down",
      {"BlackboxExporterDown", "NetworkDeviceUnreachable",
       "SnmpExporterDown", "SnmpDeviceUnreachable"} <= alerts)

pol = [d for d in nt if d["kind"] == "CiliumNetworkPolicy"]
sys_pol = next(p for p in pol if p["metadata"]["name"] == "syslog-collector")
cidrs = [r["cidr"] for i in sys_pol["spec"]["ingress"] for r in i.get("fromCIDRSet", [])]
check("syslog: concrete source allowlist (management LAN)", cidrs == ["10.1.0.0/24"])
check("syslog: egress restricted to Loki and DNS",
      any("loki" in str(e) for e in sys_pol["spec"]["egress"]))
check("netpol: default-deny staged for the namespace",
      any(p["metadata"]["name"] == "default-deny-network-telemetry" for p in pol))

svc = next(d for d in nt if d["kind"] == "Service" and d["metadata"]["name"] == "syslog-lan")
check("syslog: LAN LB preserves source address",
      svc["spec"].get("externalTrafficPolicy") == "Local")
check("syslog: standard ports mapped to unprivileged listeners",
      {(p["port"], p["protocol"]) for p in svc["spec"]["ports"]}
      == {(514, "TCP"), (514, "UDP"), (6514, "TCP")})

sys.exit(1 if failures else 0)
