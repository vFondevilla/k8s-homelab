"""Source and render contract checks for the BookOrbit application and
storage unit.

Render the app and gateway separately. Verify that their service names,
ports and network policy selectors agree without activating either unit.
"""

import copy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
COMPONENT = 'k8s/apps/workloads/bookorbit'
BASE = f'{COMPONENT}/base'
OVERLAY = f'{COMPONENT}/overlays/management'
HOST = 'bookorbit.apps.fondevilla.io'
NAMESPACE = 'bookorbit'
APP_LABELS = {'app.kubernetes.io/name': 'bookorbit'}
READER_LABELS = {'app.kubernetes.io/name': 'bookorbit-reader'}
# Reused pinned CNPG image from the other management clusters; never re-pinned
# per component so Renovate-style bumps stay consistent repo-wide.
PINNED_DB_IMAGE = ('ghcr.io/cloudnative-pg/postgresql:18.4-standard-trixie'
                   '@sha256:ebf3919504d7523a63e8e2fee9b051211de714644b36469275558c624afd50ec')
CALIBRE_EXPORT = {'server': '10.1.0.3', 'path': '/mnt/flash/k8s_static_pv/calibre-library',
                  'readOnly': True}


def render_text(path):
    command = ['kustomize', 'build', path]
    if shutil.which('kustomize') is None:
        command = ['kubectl', 'kustomize', path]
    return subprocess.check_output(command, cwd=ROOT, text=True)


def render(path):
    return [resource for resource in yaml.safe_load_all(render_text(path)) if resource]


def render_without_hold():
    """Render the management overlay with the staging-hold patch removed."""
    overlay = ROOT / OVERLAY
    config = yaml.safe_load((overlay / 'kustomization.yaml').read_text())
    holds = [item for item in config.get('patches', [])
             if item.get('path') == 'install-hold.yaml']
    if len(holds) != 1:
        raise ValueError('Expected exactly one install-hold patch')
    with tempfile.TemporaryDirectory() as directory:
        component = shutil.copytree(ROOT / COMPONENT, Path(directory) / 'bookorbit')
        target = component / 'overlays' / 'management'
        config['patches'] = [item for item in config['patches'] if item not in holds]
        (target / 'kustomization.yaml').write_text(yaml.safe_dump(config, sort_keys=False))
        return render(target)


def by_key(documents):
    return {(document['kind'], document['metadata']['name'],
             document['metadata'].get('namespace')): document for document in documents}


def container_env(container):
    return {item['name']: item.get('value') for item in container.get('env', [])}


class BookorbitDiscovery(unittest.TestCase):
    def test_management_discovery(self):
        apps = next(resource for resource in render('k8s/argocd')
                    if resource['metadata']['name'] == 'apps-control-plane')
        generators = apps['spec']['generators'][0]['matrix']['generators']
        paths = [entry['path'] for generator in generators if 'git' in generator
                 for entry in generator['git']['directories']]
        self.assertEqual(paths.count(OVERLAY), 1)


class BookorbitWorkload(unittest.TestCase):
    def workload(self):
        held = render(OVERLAY)
        active = render_without_hold()
        expected = copy.deepcopy(active)
        for document in expected:
            if document['kind'] == 'Deployment':
                document['spec']['replicas'] = 0
        self.assertEqual(by_key(held), by_key(expected))
        self.assertEqual(len(held), len(expected))
        for document in held:
            metadata = document['metadata']
            if document['kind'] == 'Namespace':
                self.assertEqual(metadata['name'], NAMESPACE)
            elif document['kind'] not in ('PersistentVolume', 'StorageClass'):
                self.assertEqual(metadata['namespace'], NAMESPACE)
        kinds = {}
        for document in held:
            kinds[document['kind']] = kinds.get(document['kind'], 0) + 1
            self.assertNotIn('reader', document['metadata']['name'].lower())
        self.assertEqual(kinds, {
            'Namespace': 1,
            'Deployment': 1,
            'Service': 1,
            'Ingress': 1,
            'CiliumNetworkPolicy': 1,
            'NetworkPolicy': 1,
            'Cluster': 1,
            'PersistentVolume': 3,
            'PersistentVolumeClaim': 2,
            'StorageClass': 1,
            'ExternalSecret': 2,
        })
        resources = by_key(held)
        deployment = resources[('Deployment', 'bookorbit', NAMESPACE)]
        pod = deployment['spec']['template']['spec']
        containers = {item['name']: item for item in pod['containers']}
        return resources, deployment, pod, containers['bookorbit']

    def test_staging_hold_is_the_committed_default(self):
        resources, deployment, _, _ = self.workload()
        self.assertEqual(deployment['spec']['replicas'], 0)
        # Everything else still provisions while the writer is held.
        self.assertIn(('Ingress', 'bookorbit', NAMESPACE), resources)
        self.assertEqual(sum(kind == 'PersistentVolumeClaim'
                             for kind, _, _ in resources), 2)

    def test_single_writer(self):
        _, deployment, pod, _ = self.workload()
        active = render_without_hold()
        active_deployment = next(document for document in active
                                 if document['kind'] == 'Deployment')
        self.assertEqual(active_deployment['spec']['replicas'], 1)
        self.assertEqual(active_deployment['spec']['strategy'], {'type': 'Recreate'})
        self.assertEqual(deployment['spec']['replicas'], 0)
        self.assertEqual(deployment['spec']['selector']['matchLabels'], APP_LABELS)
        self.assertEqual(deployment['spec']['template']['metadata']['labels'], APP_LABELS)
        self.assertFalse(pod['automountServiceAccountToken'])
        self.assertFalse(pod['enableServiceLinks'])
        claims = [volume['persistentVolumeClaim']['claimName']
                  for volume in pod['volumes'] if 'persistentVolumeClaim' in volume]
        self.assertEqual(claims, ['bookorbit-data', 'bookorbit-calibre-library'])
        mounts = {item['mountPath']: item for item in
                  next(item for item in pod['containers']
                       if item['name'] == 'bookorbit')['volumeMounts']}
        self.assertNotIn('readOnly', mounts['/data'])
        self.assertTrue(mounts['/books']['readOnly'])
        books = next(v for v in pod['volumes'] if v['name'] == 'books')
        self.assertTrue(books['persistentVolumeClaim']['readOnly'])
        self.assertTrue(mounts['/run/secrets']['readOnly'])
        tmp = next(volume for volume in pod['volumes'] if volume['name'] == 'tmp')
        self.assertEqual(tmp['emptyDir'], {})
        self.assertEqual(mounts['/tmp']['name'], 'tmp')

    def test_retained_node_local_writable_volumes(self):
        resources, _, pod, _ = self.workload()
        data_pvc = resources[('PersistentVolumeClaim', 'bookorbit-data', NAMESPACE)]
        data_pv = resources[('PersistentVolume', 'bookorbit-data', None)]
        self.assertEqual(data_pvc['spec']['accessModes'], ['ReadWriteOnce'])
        self.assertEqual(data_pvc['spec']['storageClassName'], '')
        self.assertEqual(data_pvc['spec']['volumeName'], 'bookorbit-data')
        self.assertEqual(data_pvc['spec']['resources']['requests']['storage'], '10Gi')
        self.assertEqual(data_pv['spec']['persistentVolumeReclaimPolicy'], 'Retain')
        self.assertEqual(data_pv['spec']['storageClassName'], '')
        self.assertEqual(data_pv['spec']['capacity']['storage'], '10Gi')
        self.assertEqual(data_pv['spec']['local']['path'], '/var/mnt/local-storage/bookorbit/data')
        self.assertEqual(data_pv['spec']['claimRef'], {'namespace': NAMESPACE, 'name': 'bookorbit-data'})
        db_pv = resources[('PersistentVolume', 'bookorbit-db-data', None)]
        self.assertEqual(db_pv['spec']['persistentVolumeReclaimPolicy'], 'Retain')
        self.assertEqual(db_pv['spec']['capacity']['storage'], '20Gi')
        self.assertEqual(db_pv['spec']['local']['path'], '/var/mnt/local-storage/bookorbit/postgresql')
        self.assertEqual(db_pv['spec']['claimRef'], {'namespace': NAMESPACE, 'name': 'bookorbit-db-1'})
        for pv in (data_pv, db_pv):
            self.assertNotIn('hostPath', pv['spec'])
            affinity = pv['spec']['nodeAffinity']['required']['nodeSelectorTerms']
            self.assertEqual(len(affinity), 1)
            expressions = affinity[0]['matchExpressions']
            self.assertEqual(len(expressions), 1)
            self.assertEqual(expressions[0]['key'], 'kubernetes.io/hostname')
            self.assertEqual(expressions[0]['operator'], 'In')
            self.assertEqual(expressions[0]['values'], ['node09'])
        # The database claim is created and owned by CNPG (bookorbit-db-1);
        # committing one would make the operator reconcile it forever. The
        # static no-provisioner class binds CNPG's claim to the retained
        # volume above and keeps a missing volume Pending, never silent.
        self.assertEqual(db_pv['spec']['storageClassName'], 'bookorbit-db-local')
        self.assertNotIn(('PersistentVolumeClaim', 'bookorbit-db-1', NAMESPACE), resources)
        storage_class = resources[('StorageClass', 'bookorbit-db-local', None)]
        self.assertEqual(storage_class['provisioner'], 'kubernetes.io/no-provisioner')
        self.assertEqual(storage_class['volumeBindingMode'], 'Immediate')
        # The deleting local-path class must not be used for retained data.
        for pvc in (data_pvc,):
            self.assertNotIn('local-path', str(pvc['spec'].get('storageClassName')))
        for resource in (resources[('Namespace', NAMESPACE, None)], data_pvc,
                         data_pv, db_pv, storage_class):
            options = resource['metadata']['annotations']['argocd.argoproj.io/sync-options']
            self.assertTrue({'Prune=false', 'Delete=false'} <= set(options.split(',')))

    def test_calibre_library_is_read_only_and_never_adopted(self):
        resources, _, _, _ = self.workload()
        library_pvc = resources[('PersistentVolumeClaim', 'bookorbit-calibre-library', NAMESPACE)]
        library_pv = resources[('PersistentVolume', 'bookorbit-calibre-library', None)]
        self.assertEqual(library_pv['spec']['nfs'], CALIBRE_EXPORT)
        self.assertIn('nfsvers=4.1', library_pv['spec']['mountOptions'])
        self.assertIn('ro', library_pv['spec']['mountOptions'])
        self.assertEqual(library_pv['spec']['claimRef'],
                         {'name': library_pvc['metadata']['name'], 'namespace': NAMESPACE})
        self.assertEqual(library_pv['spec']['persistentVolumeReclaimPolicy'], 'Retain')
        self.assertEqual(library_pv['spec']['accessModes'], ['ReadOnlyMany'])
        self.assertEqual(library_pvc['spec']['accessModes'], ['ReadOnlyMany'])
        self.assertEqual(library_pvc['spec']['volumeName'], 'bookorbit-calibre-library')
        # Calibre's existing claim and PV belong to the Calibre deployment and
        # must never be adopted or bound by this unit. The export path itself
        # may mention the library name; object identities may not.
        for name in ('calibre-library', 'calibre-library-truenas'):
            for (_kind, resource_name, _ns), document in resources.items():
                self.assertNotEqual(resource_name, name)
            self.assertNotEqual(library_pv['spec'].get('claimRef', {}).get('name'), name)
        for document in resources.values():
            if document['kind'] == 'PersistentVolumeClaim':
                self.assertNotIn(document['metadata']['name'],
                                 ('calibre-library', 'calibre-library-truenas'))
        config = container_env(next(item for item in
                                    resources[('Deployment', 'bookorbit', NAMESPACE)]
                                    ['spec']['template']['spec']['containers']
                                    if item['name'] == 'bookorbit'))
        self.assertEqual(config['LIBRARY_BROWSE_ROOT'], '/books')

    def test_database_contract(self):
        resources, _, _, _ = self.workload()
        cluster = resources[('Cluster', 'bookorbit-db', NAMESPACE)]
        spec = cluster['spec']
        self.assertEqual(spec['instances'], 1)
        self.assertEqual(spec['imageName'], PINNED_DB_IMAGE)
        self.assertIn('postgresql:18', spec['imageName'])
        initdb = spec['bootstrap']['initdb']
        self.assertEqual(initdb['database'], 'bookorbit')
        self.assertEqual(initdb['owner'], 'bookorbit')
        self.assertTrue(initdb['dataChecksums'])
        statements = ' '.join(initdb['postInitApplicationSQL'])
        for extension in ('vector', 'pg_trgm', '"uuid-ossp"', 'unaccent'):
            self.assertIn(f'CREATE EXTENSION IF NOT EXISTS {extension} WITH SCHEMA public;',
                          statements)
        self.assertFalse(spec['enableSuperuserAccess'])
        self.assertEqual(spec['storage']['size'], '20Gi')
        self.assertEqual(spec['storage']['storageClass'], 'bookorbit-db-local')
        annotations = cluster['metadata']['annotations']
        self.assertEqual(annotations['argocd.argoproj.io/sync-wave'], '-1')
        self.assertIn('SkipDryRunOnMissingResource=true',
                      annotations['argocd.argoproj.io/sync-options'])
        # The pinned image is the same one the other management CNPG clusters use.
        for sibling in ('hindsight', 'semaphore'):
            source = (ROOT / 'k8s/apps/workloads' / sibling / 'base/database.yaml').read_text()
            self.assertIn(PINNED_DB_IMAGE, source)

    def test_database_ingress(self):
        resources, _, _, _ = self.workload()
        policy = resources[('NetworkPolicy', 'bookorbit-db', NAMESPACE)]['spec']
        database = {'matchLabels': {'cnpg.io/cluster': 'bookorbit-db'}}
        self.assertEqual(policy['podSelector'], database)
        self.assertEqual(policy['policyTypes'], ['Ingress'])
        sql, status = policy['ingress']
        self.assertEqual(sql['ports'], [{'port': 5432, 'protocol': 'TCP'}])
        self.assertCountEqual(sql['from'], [{'podSelector': {'matchLabels': APP_LABELS}},
                                            {'podSelector': database}])
        self.assertEqual(status['ports'], [{'port': 8000, 'protocol': 'TCP'}])
        self.assertEqual(status['from'], [{
            'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'cnpg-system'}},
            'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'cloudnative-pg',
                                            'app.kubernetes.io/instance': 'cnpg'}},
        }])

    def test_secrets_contract(self):
        resources, _, pod, _ = self.workload()
        for name, secret_key, item in (
                ('bookorbit-setup-token', 'token', 'bookorbit-setup-token'),
                ('bookorbit-jwt-secret', 'secret', 'bookorbit-jwt-secret')):
            external = resources[('ExternalSecret', name, NAMESPACE)]
            self.assertEqual(external['spec']['secretStoreRef'],
                             {'kind': 'ClusterSecretStore', 'name': '1password'})
            target = external['spec']['target']
            self.assertEqual(target['name'], name)
            self.assertEqual(target['creationPolicy'], 'Owner')
            self.assertEqual(target['deletionPolicy'], 'Retain')
            entry = external['spec']['data'][0]
            self.assertEqual(entry['secretKey'], secret_key)
            remote = entry['remoteRef']
            self.assertEqual(remote['key'], item)
            self.assertEqual(remote['property'], secret_key)
        config = container_env(next(item for item in pod['containers']
                                    if item['name'] == 'bookorbit'))
        self.assertEqual(config['POSTGRES_PASSWORD_FILE'], '/run/secrets/postgres-password')
        self.assertEqual(config['JWT_SECRET_FILE'], '/run/secrets/jwt-secret')
        self.assertEqual(config['SETUP_BOOTSTRAP_TOKEN_FILE'], '/run/secrets/setup-token')
        # No literal credential ever reaches the pod spec.
        for name in ('POSTGRES_PASSWORD', 'JWT_SECRET', 'SETUP_BOOTSTRAP_TOKEN', 'DATABASE_URL'):
            self.assertNotIn(name, config)
        projected = next(volume for volume in pod['volumes'] if volume['name'] == 'secrets')
        self.assertEqual(projected['projected']['defaultMode'], 0o440)
        sources = {source['secret']['name']: source['secret']['items'][0]
                   for source in projected['projected']['sources']}
        self.assertEqual(sources, {
            'bookorbit-setup-token': {'key': 'token', 'path': 'setup-token'},
            'bookorbit-jwt-secret': {'key': 'secret', 'path': 'jwt-secret'},
            'bookorbit-db-app': {'key': 'password', 'path': 'postgres-password'},
        })
        self.assertEqual(config['POSTGRES_HOST'], 'bookorbit-db-rw')
        self.assertEqual(config['POSTGRES_USER'], 'bookorbit')
        self.assertEqual(config['POSTGRES_DB'], 'bookorbit')

    def test_no_cloudflare_tunnel_in_private_pilot(self):
        # Comments may discuss the rejected option; rendered resources may not
        # contain any tunnel construct.
        self.assertNotIn('tunnel', render_text(OVERLAY).lower())
        self.assertNotIn('tunnel', render_text(BASE).lower())

    def test_private_web_entrypoint(self):
        resources, _, _, _ = self.workload()
        ingress = resources[('Ingress', 'bookorbit', NAMESPACE)]
        annotations = ingress['metadata']['annotations']
        self.assertGreater(int(annotations['argocd.argoproj.io/sync-wave']), 0)
        self.assertEqual(annotations['ingress.cilium.io/force-https'], 'enabled')
        self.assertNotIn('external-dns.alpha.kubernetes.io/controller', annotations)
        self.assertEqual(annotations['external-dns.alpha.kubernetes.io/cloudflare-proxied'], 'false')
        self.assertEqual(annotations['external-dns.alpha.kubernetes.io/hostname'], HOST)
        self.assertEqual(annotations['cert-manager.io/cluster-issuer'], 'letsencrypt-prod')
        self.assertEqual(ingress['spec']['ingressClassName'], 'cilium')
        self.assertEqual(ingress['spec']['tls'], [dict(hosts=[HOST], secretName='bookorbit-tls')])
        self.assertEqual([rule['host'] for rule in ingress['spec']['rules']], [HOST])
        paths = ingress['spec']['rules'][0]['http']['paths']
        self.assertEqual([(route['path'], route['pathType']) for route in paths], [('/', 'Prefix')])
        backend = paths[0]['backend']['service']
        self.assertEqual(backend['name'], 'bookorbit')
        self.assertEqual(backend['port']['name'], 'http')
        service = resources[('Service', 'bookorbit', NAMESPACE)]
        self.assertEqual(service['spec']['type'], 'ClusterIP')
        self.assertEqual(service['spec']['selector'], APP_LABELS)
        self.assertEqual(service['spec']['ports'],
                         [dict(name='http', port=3000, targetPort='http')])
        config = container_env(next(item for item in
                                    resources[('Deployment', 'bookorbit', NAMESPACE)]
                                    ['spec']['template']['spec']['containers']
                                    if item['name'] == 'bookorbit'))
        self.assertEqual(config['APP_URL'], 'https://' + HOST)

    def test_network_policy_contract(self):
        resources, _, _, _ = self.workload()
        policy = resources[('CiliumNetworkPolicy', 'bookorbit', NAMESPACE)]
        self.assertEqual(policy['metadata']['annotations']['argocd.argoproj.io/sync-wave'], '-1')
        service = resources[('Service', 'bookorbit', NAMESPACE)]
        self.assertEqual(policy['spec']['endpointSelector']['matchLabels'],
                         service['spec']['selector'])
        port_rule = {'ports': [{'port': '3000', 'protocol': 'TCP'}]}
        self.assertEqual(policy['spec']['ingress'], [
            {'fromEntities': ['ingress'], 'toPorts': [port_rule]},
            {'fromEndpoints': [{'matchLabels': {
                'k8s:io.kubernetes.pod.namespace': NAMESPACE, **READER_LABELS}}],
             'toPorts': [port_rule]},
        ])

    def test_image_and_probes(self):
        _, _, _, container = self.workload()
        image, digest = container['image'].split('@sha256:')
        self.assertRegex(digest, r'^[0-9a-f]{64}$')
        self.assertRegex(image, r'^ghcr\.io/bookorbit/bookorbit:3\.13\.0$')
        self.assertEqual(container['ports'], [dict(name='http', containerPort=3000)])
        for probe in ('startupProbe', 'readinessProbe', 'livenessProbe'):
            self.assertEqual(container[probe]['httpGet'],
                             dict(path='/api/v1/health', port='http'))

    def test_pod_security_context(self):
        _, _, pod, container = self.workload()
        security = pod['securityContext']
        self.assertTrue(security['runAsNonRoot'])
        self.assertEqual(security['runAsUser'], 1000)
        self.assertEqual(security['runAsGroup'], 1000)
        self.assertEqual(security['fsGroup'], 1000)
        self.assertEqual(security['seccompProfile'], {'type': 'RuntimeDefault'})
        self.assertFalse(container['securityContext']['allowPrivilegeEscalation'])
        self.assertTrue(container['securityContext']['readOnlyRootFilesystem'])
        self.assertEqual(container['securityContext']['capabilities']['drop'], ['ALL'])


class BookorbitIndependence(unittest.TestCase):
    def test_reader_and_app_agree_on_upstream_and_peer_labels(self):
        app = by_key(render(OVERLAY))
        reader = by_key(render(f'{COMPONENT}/reader-gateway'))
        self.assertFalse(app.keys() & reader.keys())
        gateway = reader[('Deployment', 'bookorbit-reader', NAMESPACE)]['spec']
        self.assertEqual(gateway['replicas'], 0)
        allowed = app[('CiliumNetworkPolicy', 'bookorbit', NAMESPACE)]['spec']['ingress']
        peer = next(rule for rule in allowed if 'fromEndpoints' in rule)
        self.assertEqual(peer['fromEndpoints'][0]['matchLabels'],
                         {'k8s:io.kubernetes.pod.namespace': NAMESPACE,
                          **gateway['template']['metadata']['labels']})
        service = app[('Service', 'bookorbit', NAMESPACE)]
        egress = reader[('NetworkPolicy', 'bookorbit-reader', NAMESPACE)]['spec']['egress']
        target = next(rule for rule in egress if rule['ports'][0]['port'] == 3000)
        self.assertEqual(target['to'], [{'podSelector': {'matchLabels': service['spec']['selector']}}])
        name, port = service['metadata']['name'], service['spec']['ports'][0]['port']
        config = next(doc['data']['nginx.conf'] for doc in reader.values() if doc['kind'] == 'ConfigMap')
        self.assertIn(f'server {name}.{NAMESPACE}.svc.cluster.local:{port};', config)

    def test_base_renders_standalone(self):
        documents = render(BASE)
        namespaces = {document['metadata'].get('namespace', 'bookorbit')
                      for document in documents}
        self.assertEqual(namespaces, {'bookorbit'})
        kinds = {document['kind'] for document in documents}
        self.assertTrue({'Namespace', 'Deployment', 'Service', 'Cluster',
                         'ExternalSecret'} <= kinds)
        for document in documents:
            self.assertNotIn('reader', document['metadata']['name'].lower())

    def test_overlay_does_not_embed_the_reader_gateway(self):
        documents = render(OVERLAY)
        for document in documents:
            self.assertNotIn('reader', document['metadata']['name'].lower())
        # The sibling contract exists only as a policy peer label here.
        policy = next(document for document in documents
                      if document['kind'] == 'CiliumNetworkPolicy')
        peers = [peer for rule in policy['spec']['ingress']
                 for peer in rule.get('fromEndpoints', [])]
        self.assertEqual([peer['matchLabels'] for peer in peers],
                         [{'k8s:io.kubernetes.pod.namespace': NAMESPACE, **READER_LABELS}])


if __name__ == '__main__':
    unittest.main()
