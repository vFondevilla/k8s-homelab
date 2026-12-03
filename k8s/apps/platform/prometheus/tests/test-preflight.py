"""Reject wrong writer/claim selections before any kubectl exec or TSDB reads."""
import copy
import json
import os
from pathlib import Path
import runpy
import subprocess
import unittest
from unittest.mock import patch

ENV = {'PROM_CR': 'metrics', 'PROM_STS': 'metrics-sts', 'PROM_POD': 'metrics-0',
       'PROM_CONTAINER': 'prometheus', 'PROM_PVC': 'db', 'TSDB_DIR': '/prometheus/db'}
def owned(uid): return [{'uid': uid, 'controller': True}]
OBJECTS = {
    'prometheus': {'metadata': {'uid': 'cr-uid'}},
    'sts': {'metadata': {'uid': 'sts-uid', 'ownerReferences': owned('cr-uid')}},
    'pod': {'metadata': {'ownerReferences': owned('sts-uid')}, 'status': {'phase': 'Running'},
        'spec': {'volumes': [{'name': 'data', 'persistentVolumeClaim': {'claimName': 'db'}},
                             {'name': 'other', 'emptyDir': {}}],
                 'containers': [{'name': 'prometheus', 'volumeMounts': [
                     {'name': 'data', 'mountPath': '/prometheus'}]}]}},
    'pvc': {'metadata': {'uid': 'pvc-uid'}, 'status': {'phase': 'Bound'},
            'spec': {'volumeName': 'pv-db'}},
    'pv': {'metadata': {'name': 'pv-db', 'uid': 'pv-uid'}, 'spec': {
        'claimRef': {'uid': 'pvc-uid'}, 'persistentVolumeReclaimPolicy': 'Retain'}},
}

class PreflightTests(unittest.TestCase):
    def reject(self, objects, message):
        def fake_kubectl(argv, **kwargs):
            # Any attempt to read TSDB content is itself a failure here.
            self.assertIn('get', argv)
            return json.dumps(objects[argv[argv.index('get')+1]]).encode()
        with patch.dict(os.environ, ENV), patch.object(subprocess, 'check_output', fake_kubectl):
            with self.assertRaisesRegex(AssertionError, message):
                runpy.run_path(str(Path(__file__).parent.parent/'migration/preflight-measure.py'))
    def test_wrong_owner(self):
        objects = copy.deepcopy(OBJECTS)
        objects['sts']['metadata']['ownerReferences'] = owned('other-cr')
        self.reject(objects, 'owner chain')
    def test_pvc_only_mounted_in_sidecar(self):
        objects = copy.deepcopy(OBJECTS)
        objects['pod']['spec']['containers'].append({'name': 'sidecar', 'volumeMounts': [
            {'name': 'data', 'mountPath': '/prometheus'}]})
        objects['pod']['spec']['containers'][0]['volumeMounts'][0]['name'] = 'other'
        self.reject(objects, 'not on the selected PVC')
    def test_stale_claim_uid(self):
        objects = copy.deepcopy(OBJECTS)
        objects['pv']['spec']['claimRef']['uid'] = 'deleted-claim'
        self.reject(objects, 'claim UID')
    def test_shadowed_mount(self):
        objects = copy.deepcopy(OBJECTS)
        objects['pod']['spec']['containers'][0]['volumeMounts'].append(
            {'name': 'other', 'mountPath': '/prometheus/db'})
        self.reject(objects, 'not on the selected PVC')

if __name__ == '__main__': unittest.main()
