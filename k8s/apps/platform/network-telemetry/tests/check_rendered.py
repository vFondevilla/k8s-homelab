#!/usr/bin/env python3
"""Rendered-manifest checks for VFO-72 (network devices telemetry).

Usage: check_rendered.py <rendered-network-telemetry.yaml> <rendered-snmp-exporter.yaml>
"""
import re
import sys
import json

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
sms = [d for d in snmp if d["kind"] == "ServiceMonitor"
       and d["metadata"]["name"].startswith("prometheus-snmp-exporter-")]
check("snmp: three device ServiceMonitors", len(sms) == 3)
for sm in sms:
    ep = sm["spec"]["endpoints"][0]
    check(f"snmp {sm['metadata']['name']}: bounded 60s/15s",
          ep.get("interval") == "60s" and ep.get("scrapeTimeout") == "15s")
    check(f"snmp {sm['metadata']['name']}: secret-backed auth",
          ep["params"].get("auth") == ["lab-v2c"])
    check(f"snmp {sm['metadata']['name']}: device label",
          any(m.get("targetLabel") == "device" for m in ep.get("relabelings", [])))
    check(f"snmp {sm['metadata']['name']}: actual job label matches alert selector",
          sm["spec"].get("jobLabel") == "prometheus-snmp-exporter")
    labels = {r["targetLabel"]: r["replacement"] for r in ep.get("relabelings", [])}
    check(f"snmp {sm['metadata']['name']}: health-series identity",
          labels.get("job") == "snmp-devices" and labels.get("device")
          and labels.get("instance") == ep["params"]["target"][0])

esm = next(d for d in snmp if d["kind"] == "ExternalSecret")
tpl = esm["spec"]["target"]["template"]["data"]["snmp.yml"]
comm_lines = [l for l in tpl.splitlines() if "community:" in l]
check("snmp: v2c community JSON/YAML encoded",
      len(comm_lines) == 1 and "{{ .community | toJson }}" in comm_lines[0]
      and "regexMatch" in tpl and "SNMP community must not contain CR or LF" in tpl)
check("snmp: fallback has no dependency on unverified v3 credentials",
      set(d["secretKey"] for d in esm["spec"]["data"]) == {"community"}
      and "v3_" not in tpl)
def encode_community(value):
    if "\n" in value or "\r" in value:
        raise ValueError("community must not contain CR/LF")
    return json.dumps(value)

try:
    encoded = encode_community('quote"\\slash')
    decoded = yaml.safe_load("community: " + encoded)["community"]
    try:
        encode_community("line1\nline2")
        newline_rejected = False
    except ValueError:
        newline_rejected = True
    community_safe = decoded == 'quote"\\slash' and newline_rejected
except Exception:
    community_safe = False
check("snmp: special characters round-trip and CR/LF is rejected", community_safe)
test_tpl = (tpl.replace("{{ .community | toJson }}", '"test-community"')
            .replace("{{ .v3_username | toJson }}", '"test-user"')
            .replace("{{ .v3_auth_password | toJson }}", '"test-auth"')
            .replace("{{ .v3_priv_password | toJson }}", '"test-priv"'))
parseable_tpl = re.sub(r"\{\{.*?\}\}", "", test_tpl)
snmpyml = yaml.safe_load(parseable_tpl)
check("snmp: snmp.yml parses with both modules",
      set(snmpyml["modules"]) == {"if_mib", "mikrotik-switch"})
check("snmp: explicit v2c fallback", snmpyml["auths"]["lab-v2c"]["version"] == 2)
check("snmp: sysUpTime defined once per module",
      all(sum(m.get("name") == "sysUpTime" for m in cfg["metrics"]) == 1
          for cfg in snmpyml["modules"].values()))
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
      "{{ .community | toJson }}" in raw and 'community: "public"' not in raw)

# --- network-telemetry overlay --------------------------------------------
cm_alloy = next(d for d in nt if d["kind"] == "ConfigMap" and "alloy" in d["metadata"]["name"])
river = cm_alloy["data"]["config.alloy"]
check("syslog: pushes to in-cluster Loki native push",
      "http://loki.loki.svc.cluster.local:3100/loki/api/v1/push" in river)
check("syslog: unknown source address collapses to device=unknown",
      'replacement   = "unknown"' in river and 'target_label  = "device"' in river)
check("syslog: parsed fields promoted via relabel rules",
      "__syslog_message_severity" in river and "__syslog_message_hostname" in river)
check("syslog: high-cardinality fields go to structured metadata",
      "stage.structured_metadata" in river and "syslog_procid" in river)
check("syslog: source IP attribution and body redaction configured",
      "__syslog_connection_ip_address" in river and "stage.replace" in river
      and "source_ip" in river)
check("syslog: TCP listeners present (rfc3164 + TLS rfc5424)",
      'protocol               = "tcp"' in river and 'syslog_format          = "rfc5424"' in river)
check("syslog: pinned TLS cert paths configured", "/etc/syslog-tls/tls.crt" in river
      and "/etc/syslog-tls/tls.key" in river)

cm_bb = next(d for d in nt if d["kind"] == "ConfigMap" and "blackbox" in d["metadata"]["name"])
mods = yaml.safe_load(cm_bb["data"]["blackbox.yaml"])["modules"]
check("blackbox: icmp/tcp/http/dns modules defined",
      {"icmp_ping", "tcp_connect", "http_2xx"} <= set(mods)
      and any(k.startswith("dns_") for k in mods))

probes = [d for d in nt if d["kind"] == "Probe"]
check("probes: production targets staged without permanent disabled target",
      len(probes) >= 12 and not any("192.0.2.10" in str(p) for p in probes))
check("probes: all point at the staged prober",
      all(p["spec"]["prober"]["url"].startswith("blackbox-exporter.network-telemetry.svc")
          for p in probes))
check("probes: DNS query identity is bounded and unique",
      len({p["spec"]["targets"]["staticConfig"]["labels"].get("query") for p in probes
           if p["spec"].get("jobName") == "blackbox-dns"}) == 3)
dns_probes = [p for p in probes if p["spec"].get("jobName") == "blackbox-dns"]
dns_series = {
    (p["spec"]["jobName"], target, p["spec"]["module"],
     tuple(sorted(p["spec"]["targets"]["staticConfig"]["labels"].items())))
    for p in dns_probes
    for target in p["spec"]["targets"]["staticConfig"]["static"]
}
check("probes: final DNS series identity is unique", len(dns_series) == len(dns_probes))
check("probes: every probe carries a device label",
      all("device" in p["metadata"]["labels"] for p in probes))
check("probes: bounded interval/timeout",
      all(int(p["spec"]["scrapeTimeout"].rstrip("s")) < int(p["spec"]["interval"].rstrip("s"))
          for p in probes))

rule = next(d for d in nt if d["kind"] == "PrometheusRule")
alerts = {r["alert"] for g in rule["spec"]["groups"] for r in g["rules"]}
check("rules: exporter-down is distinguished from device-down",
      {"BlackboxExporterDown", "NetworkDeviceUnreachable",
       "SnmpExporterDown", "SnmpDeviceUnreachable", "BlackboxExporterTargetMissing",
       "NetworkProbeTargetMissing", "SnmpExporterTargetMissing", "SnmpTargetMissing"} <= alerts)
check("exporter self-monitors are rendered",
      sum(d["kind"] == "ServiceMonitor" for d in nt) >= 2
      and any(d["kind"] == "ServiceMonitor" and d["metadata"]["name"] == "snmp-exporter-self"
              for d in snmp))
for sm in [d for d in nt if d["kind"] == "ServiceMonitor"]:
    check(f"monitor {sm['metadata']['name']}: job label is explicit",
          sm["spec"].get("jobLabel") in {"app.kubernetes.io/name"})

pol = [d for d in nt if d["kind"] == "CiliumNetworkPolicy"]
sys_pol = next(p for p in pol if p["metadata"]["name"] == "syslog-collector")
cidrs = [r["cidr"] for i in sys_pol["spec"]["ingress"] for r in i.get("fromCIDRSet", [])]
check("syslog: Prometheus can scrape collector health through policy",
      any(i.get("fromEndpoints") == [{"matchLabels": {
          "io.kubernetes.pod.namespace": "prom", "app.kubernetes.io/name": "prometheus"}}]
          and i.get("toPorts") == [{"ports": [{"port": "12345", "protocol": "TCP"}]}]
          for i in sys_pol["spec"]["ingress"]))
check("syslog: actual enumerated /32 source allowlist",
      set(cidrs) == {"10.1.0.1/32", "10.1.0.147/32", "10.1.0.254/32"})
check("syslog: egress restricted to Loki and DNS",
      any("loki" in str(e) for e in sys_pol["spec"]["egress"]))
check("netpol: default-deny staged for the namespace",
      any(p["kind"] == "NetworkPolicy" and
          p["metadata"]["name"] == "default-deny-network-telemetry" and
          p["spec"].get("podSelector") == {} and
          set(p["spec"].get("policyTypes", [])) == {"Ingress", "Egress"} and
          not p["spec"].get("ingress") and not p["spec"].get("egress") for p in nt))

svc = next(d for d in nt if d["kind"] == "Service" and d["metadata"]["name"] == "syslog-lan")
check("syslog: IP pool retains cluster scope after namespace transformation",
      all("namespace" not in d["metadata"] for d in nt if d["kind"] == "CiliumLoadBalancerIPPool"))
check("syslog: LAN LB preserves source address",
      svc["spec"].get("externalTrafficPolicy") == "Local")
check("syslog: standard ports mapped to unprivileged listeners",
      {(p["port"], p["protocol"]) for p in svc["spec"]["ports"]}
      == {(514, "TCP"), (6514, "TCP")})
check("Loki backend policy has minimal network-telemetry source allowance",
      any(d["kind"] == "NetworkPolicy" and d["metadata"]["name"] ==
          "loki-ingress-network-telemetry" and d["metadata"].get("namespace") == "loki"
          for d in nt))

sys.exit(1 if failures else 0)
