"""Read-only measurements; requires kubectl exec and pod-proxy RBAC.

No volume mutation, credential output, findmnt, GNU du, or port forwarding.
Measurements on a running TSDB are approximate; repeat and inspect block bounds.
"""
import datetime
import json
import os
from pathlib import PurePosixPath
import subprocess
import urllib.parse

ns = 'prom'
cr_name, sts_name, pod_name, claim_name, container_name, tsdb = (
    os.environ[k] for k in ('PROM_CR', 'PROM_STS', 'PROM_POD', 'PROM_PVC', 'PROM_CONTAINER', 'TSDB_DIR'))
assert tsdb.startswith('/') and '..' not in PurePosixPath(tsdb).parts, 'TSDB_DIR must be absolute'
def kubectl(*args):
    return subprocess.check_output(['kubectl', *args], timeout=120)
def obj(kind, name, namespaced=True):
    return json.loads(kubectl(*(['-n', ns] if namespaced else []), 'get', kind, name, '-o', 'json'))
def remote(*args):
    return kubectl('-n', ns, 'exec', pod_name, '-c', container_name, '--', *args)
def owned(child, parent):
    return any(o['uid'] == parent['metadata']['uid'] and o.get('controller') is True
               for o in child['metadata'].get('ownerReferences', []))

cr, sts, pod, claim = (obj(kind, name) for kind, name in (
    ('prometheus', cr_name), ('sts', sts_name), ('pod', pod_name), ('pvc', claim_name)))
assert owned(sts, cr) and owned(pod, sts), 'selected CR/StatefulSet/pod owner chain does not match'
assert pod['status']['phase'] == 'Running', 'pod is not Running'
assert claim['status']['phase'] == 'Bound', 'PVC is not Bound'
pv = obj('pv', claim['spec']['volumeName'], False)
assert pv['spec']['claimRef']['uid'] == claim['metadata']['uid'], 'PV claim UID does not match'
assert pv['spec']['persistentVolumeReclaimPolicy'] == 'Retain', 'old PV must be Retain'
container = next(c for c in pod['spec']['containers'] if c['name'] == container_name)
volumes = {v['name']: v for v in pod['spec']['volumes']}
mounts = [m for m in container.get('volumeMounts', [])
          if PurePosixPath(tsdb).is_relative_to(m['mountPath'])]
assert mounts, 'TSDB_DIR is outside the selected container mounts'
mount = max(mounts, key=lambda m: len(m['mountPath']))
assert volumes[mount['name']].get('persistentVolumeClaim', {}).get('claimName') == claim_name, \
    'TSDB_DIR is not on the selected PVC in this container'
args = remote('cat', '/proc/1/cmdline').decode().split('\0')
assert '--storage.tsdb.path='+tsdb in args or any(
    a == '--storage.tsdb.path' and i+1 < len(args) and args[i+1] == tsdb
    for i, a in enumerate(args)), 'PID 1 does not use the selected TSDB path'
mountinfo = remote('cat', '/proc/self/mountinfo').decode().splitlines()
assert any(line.split()[4] == mount['mountPath'] for line in mountinfo), 'mount absent at runtime'
print(json.dumps({'measured_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
    'cr': cr_name, 'statefulset': sts_name, 'pod': pod_name, 'container': container_name,
    'pvc': claim_name, 'pvc_uid': claim['metadata']['uid'], 'pv': pv['metadata']['name'],
    'pv_uid': pv['metadata']['uid'], 'storage_class': claim['spec'].get('storageClassName'),
    'csi_volume_handle': pv['spec'].get('csi', {}).get('volumeHandle'),
    'mount': mount, 'tsdb_dir': tsdb}, sort_keys=True))

# BusyBox find/stat suffice. argv preserves spaces; no interpolation into sh.
files = [p.decode() for p in remote('find', tsdb, '-type', 'f', '-print0').split(b'\0') if p]
logical_bytes = 0
for i in range(0, len(files), 100):
    sizes = remote('stat', '-c', '%s', *files[i:i+100]).splitlines()
    assert len(sizes) == len(files[i:i+100]), 'file measurement was incomplete'
    logical_bytes += sum(int(s) for s in sizes)
print(json.dumps({'logical_file_bytes': logical_bytes, 'file_count': len(files),
                  'consistent_snapshot': False}))
for path in sorted(files):
    if PurePosixPath(path).name == 'meta.json':
        meta = json.loads(remote('cat', path))
        print(json.dumps({'block': meta['ulid'], 'minTime': meta['minTime'],
                          'maxTime': meta['maxTime']}))

# Kubernetes' authenticated pod proxy bypasses the broken public hostname.
proxy = '/api/v1/namespaces/prom/pods/'+urllib.parse.quote(pod_name, safe='')+':9090/proxy'
queries = {
    'head_series': 'prometheus_tsdb_head_series',
    'samples_per_second_1h': 'sum(rate(prometheus_tsdb_head_samples_appended_total[1h]))',
    'block_bytes': 'prometheus_tsdb_storage_blocks_bytes',
    'wal_bytes': 'prometheus_tsdb_wal_storage_size_bytes',
    'lowest_timestamp': 'prometheus_tsdb_lowest_timestamp_seconds',
    # This is a summary in 3.1.0; use its count, not histogram_quantile().
    'wal_fsync_observations': 'prometheus_tsdb_wal_fsync_duration_seconds_count',
}
missing = []
for label, query in queries.items():
    data = json.loads(kubectl('get', '--raw', proxy+'/api/v1/query?'+urllib.parse.urlencode({'query': query})))
    assert data.get('status') == 'success', label+': query failed'
    values = data['data']['result']
    if not values: missing.append(label)
    print(label, json.dumps(values, separators=(',', ':')))
if missing: raise SystemExit('Missing series (no acceptance): '+', '.join(missing))
print('OPEN: repeat growth >=24h apart, 30d projection, head/WAL/compaction headroom, iSCSI fsync/fencing, '
      'all writer/attachment inventory, NAS reservations, consistent copy and rollback. This is not cutover approval.')
