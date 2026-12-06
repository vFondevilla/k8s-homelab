#!/usr/bin/env python3
"""Check the rendered Garage overlay's Loki config and workload contracts."""
import pathlib
import sys

import yaml


def fail(message):
    raise SystemExit(f"FAIL: {message}")


manifest = pathlib.Path(sys.argv[1])
documents = [doc for doc in yaml.safe_load_all(manifest.read_text()) if doc]
configmap = next((doc for doc in documents if doc.get("kind") == "ConfigMap"
                  and doc.get("metadata", {}).get("name") == "loki"), None)
if not configmap:
    fail("rendered manifest has no Loki ConfigMap")
config = yaml.safe_load(configmap["data"]["config.yaml"])
storage = config["common"]["storage"]
if storage.get("s3", {}).get("endpoint") != "garage.garage.svc:3900":
    fail("Loki chunk store endpoint is not Garage")
if storage.get("s3", {}).get("bucketnames") != "loki-chunks":
    fail("Loki chunk bucket is not loki-chunks")
if config["common"].get("replication_factor") != 1:
    fail("replication factor must be one")
schema = config["schema_config"]["configs"]
if not any(row.get("store") == "tsdb" and row.get("schema") == "v13" for row in schema):
    fail("TSDB schema v13 is missing")
limits = config["limits_config"]
if limits.get("retention_period") != "336h" or not config["compactor"].get("retention_enabled"):
    fail("14-day compactor retention is not enabled")
if config["compactor"].get("delete_request_store") != "loki-ruler":
    fail("delete-request store must name loki-ruler")
named = config["storage_config"]["named_stores"]["aws"]["loki-ruler"]
if named.get("bucketnames") != "loki-ruler":
    fail("named delete-request store does not target loki-ruler")
expected = {"service.name", "deployment.environment.name", "k8s.cluster.name", "k8s.namespace.name"}
otlp = limits["otlp_config"]["resource_attributes"]
indexed = {name for item in otlp["attributes_config"] if item.get("action") == "index_label"
           for name in item.get("attributes", [])}
if indexed != expected or not any(item.get("action") == "structured_metadata" for item in otlp["attributes_config"]):
    fail("OTLP index-label allowlist or structured metadata policy changed")
statefulsets = [doc for doc in documents if doc.get("kind") == "StatefulSet"]
if len(statefulsets) != 1 or statefulsets[0]["spec"]["replicas"] != 1:
    fail("expected exactly one single-binary Loki StatefulSet replica")
sts = statefulsets[0]
if sts['metadata']['name'] != 'loki' or sts['metadata'].get('namespace') != 'loki':
    fail('Loki workload identity changed')
if any(value == 'Delete' for value in sts['spec'].get('persistentVolumeClaimRetentionPolicy', {}).values()):
    fail('Loki PVCs must not be automatically deleted')
claim_templates = [claim for sts in statefulsets
                   for claim in sts["spec"].get("volumeClaimTemplates", [])]
if not any(claim["metadata"]["name"] == "garage-wal" for claim in claim_templates):
    fail("a separate Garage WAL claim is required")
claim = next(c for c in claim_templates if c['metadata']['name'] == 'garage-wal')['spec']
writer = next(c for c in sts["spec"]["template"]["spec"]["containers"] if c["name"] == "loki")
if not any(m["name"] == "garage-wal" and m["mountPath"] == "/var/loki" for m in writer["volumeMounts"]):
    fail("Loki must mount the fresh claim at its storage path")
if (claim.get('storageClassName') != 'truenas-iscsi'
        or claim['resources']['requests']['storage'] != '10Gi'):
    fail('staged WAL class/size differs from the provisional contract')
service = next((d for d in documents if d.get('kind') == 'Service' and d['metadata']['name'] == 'loki'), None)
if not service or service['metadata'].get('namespace') != 'loki' or not any(p['port'] == 3100 for p in service['spec']['ports']):
    fail('Loki Service contract changed')
if any("argocd" in doc.get("apiVersion", "").lower() for doc in documents):
    fail("render unexpectedly contains Argo registration")
print("PASS: endpoint, buckets, schema, retention, allowlist, StatefulSet and PVC")
