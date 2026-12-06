"""Check pinned CRDs and derive a native fixture using Operator 0.79.2 mappings.

This does not run the Operator; its generated live config remains a live gate.
"""
import copy
import jsonschema
from pathlib import Path
import sys
import yaml

work, chart = map(Path, sys.argv[1:])
def docs(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]
def one(ds, kind, name=None):
    found = [d for d in ds if d['kind'] == kind and
             (name is None or d['metadata']['name'] == name)]
    assert len(found) == 1, (kind, name, len(found))
    return found[0]

active, staged = (docs(work / f'{name}.yaml') for name in ('active', 'stage-c'))
a, c = (one(ds, 'Prometheus') for ds in (active, staged))
assert a['metadata']['name'] == c['metadata']['name'] == 'kube-prometheus-stack-prometheus'
claim = a['spec']['storage']['volumeClaimTemplate']
assert claim['metadata']['name'] == 'iscsi-db'
assert claim['spec']['storageClassName'] == 'truenas-iscsi'
assert a['spec']['retention'] == '30d' and a['spec']['retentionSize'] == '130GB'
assert a['spec']['enableOTLPReceiver'] and not a['spec'].get('enableRemoteWriteReceiver')
cs = c['spec']
assert cs['enableRemoteWriteReceiver'] is True and cs['enableOTLPReceiver'] is True
assert cs['otlp']['translationStrategy'] == 'UnderscoreEscapingWithSuffixes'
assert cs['tsdb']['outOfOrderTimeWindow'] == '1h'
assert cs['retention'] == a['spec']['retention'] and cs['retentionSize'] == a['spec']['retentionSize']
assert 'exemplar-storage' in cs['enableFeatures']
assert cs['exemplars']['maxSize'] == 100000

crd = one(docs(chart/'charts/crds/crds/crd-prometheuses.yaml'), 'CustomResourceDefinition')
schema = next(v for v in crd['spec']['versions'] if v['name'] == 'v1')['schema']['openAPIV3Schema']
# Kubernetes' nullable extension is irrelevant to these non-null fields.
for resource in (a, c): jsonschema.Draft4Validator(schema).validate(resource)

stage_a = docs(work/'stage-a.yaml')
assert len(stage_a) == 1
claim = one(stage_a, 'PersistentVolumeClaim')
assert claim['spec']['storageClassName'] == 'truenas-iscsi'
assert claim['spec']['resources']['requests']['storage'] == '200Gi'

# Real comparisons, including Grafana's patched PV binding and LAN ingress.
for kind in ('Deployment', 'PersistentVolumeClaim', 'Ingress'):
    left = copy.deepcopy(one(active, kind, 'kube-prometheus-stack-grafana'))
    right = copy.deepcopy(one(staged, kind, 'kube-prometheus-stack-grafana'))
    if kind == 'Deployment':
        # Helm generates an ephemeral admin Secret during each offline render.
        for obj in (left, right):
            obj['spec']['template']['metadata']['annotations'].pop('checksum/secret', None)
    assert left == right, f'Grafana {kind} changed in receiver-only stage'

native = {
    'global': {'scrape_interval': '1s'},
    'scrape_configs': [],
    'otlp': {
        'translation_strategy': cs['otlp']['translationStrategy'],
        'promote_resource_attributes': cs['otlp']['promoteResourceAttributes'],
    },
    'storage': {
        'tsdb': {'out_of_order_time_window': cs['tsdb']['outOfOrderTimeWindow']},
        'exemplars': {'max_exemplars': cs['exemplars']['maxSize']},
    },
}
(work/'native.yaml').write_text(yaml.safe_dump(native))
print('PASS: active/staged renders, pinned CRD, separate retention, and Grafana preservation')
