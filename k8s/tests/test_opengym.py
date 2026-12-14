import copy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
COMPONENT = 'k8s/apps/workloads/opengym'
OVERLAY = f'{COMPONENT}/overlays/management'


def render(path):
    output = subprocess.check_output(['kustomize', 'build', path], cwd=ROOT, text=True)
    return [resource for resource in yaml.safe_load_all(output) if resource]


def container_env(container):
    return {item['name']: item['value'] for item in container['env']}


def render_phase(held):
    overlay = ROOT / OVERLAY
    config = yaml.safe_load((overlay / 'kustomization.yaml').read_text())
    if ({'path': 'install-hold.yaml'} in config['patches']) == held:
        return render(overlay)
    with tempfile.TemporaryDirectory() as directory:
        component = shutil.copytree(ROOT / COMPONENT, Path(directory) / 'opengym')
        target = component / 'overlays/management'
        action = 'add' if held else 'remove'
        subprocess.run(['kustomize', 'edit', action, 'patch', '--path', 'install-hold.yaml'],
                       cwd=target, check=True)
        return render(target)


class OpenGymDeployment(unittest.TestCase):
    def test_management_discovery(self):
        apps = next(resource for resource in render('k8s/argocd')
                    if resource['metadata']['name'] == 'apps-control-plane')
        generators = apps['spec']['generators'][0]['matrix']['generators']
        paths = [entry['path'] for generator in generators if 'git' in generator
                 for entry in generator['git']['directories']]
        self.assertEqual(paths.count(OVERLAY), 1)
        self.assertIn('k8s/apps/workloads/hwpo-flex/overlays/management', paths)

    def workload(self):
        documents = render_phase(held=False)
        for resource in documents:
            metadata = resource['metadata']
            if resource['kind'] == 'Namespace':
                self.assertEqual(metadata['name'], 'opengym')
            else:
                self.assertEqual(metadata['namespace'], 'opengym')
        resources = {resource['kind']: resource for resource in documents}
        for kind in ('Namespace', 'Deployment', 'Service', 'Ingress', 'PersistentVolumeClaim', 'CiliumNetworkPolicy'):
            self.assertEqual(sum(resource['kind'] == kind for resource in documents), 1)
        self.assertNotIn('Secret', resources)
        pod = resources['Deployment']['spec']['template']['spec']
        containers = {item['name']: item for item in pod['containers']}
        return resources, containers['api'], containers['web']

    def test_install_hold_only_withdraws_ingress_and_stops_writer(self):
        active, _, _ = self.workload()
        expected = copy.deepcopy(active)
        del expected['Ingress']
        expected['Deployment']['spec']['replicas'] = 0
        held = render_phase(held=True)
        self.assertEqual(len(held), len(expected))
        self.assertEqual({item['kind']: item for item in held}, expected)

    def test_isolated_single_writer(self):
        resources, api, web = self.workload()
        deployment = resources['Deployment']['spec']
        self.assertEqual(deployment['replicas'], 1)
        self.assertEqual(deployment['strategy']['type'], 'Recreate')
        pod = deployment['template']['spec']
        claim = resources['PersistentVolumeClaim']
        self.assertEqual(claim['spec']['accessModes'], ['ReadWriteOnce'])
        self.assertEqual(claim['spec']['storageClassName'], 'truenas-iscsi')
        for resource in (resources['Namespace'], claim):
            options = resource['metadata']['annotations']['argocd.argoproj.io/sync-options']
            self.assertTrue({'Prune=false', 'Delete=false'} <= set(options.split(',')))
        claims = [volume['persistentVolumeClaim']['claimName'] for volume in pod['volumes']
                  if 'persistentVolumeClaim' in volume]
        self.assertEqual(claims, [claim['metadata']['name']])
        config = container_env(api)
        self.assertEqual(config['DATA_DIR'], '/data')
        mount = next(item for item in api['volumeMounts'] if item['mountPath'] == config['DATA_DIR'])
        volume = next(item for item in pod['volumes'] if item['name'] == mount['name'])
        self.assertEqual(volume['persistentVolumeClaim']['claimName'], claim['metadata']['name'])
        self.assertNotIn(mount['name'], [item['name'] for item in web.get('volumeMounts', [])])
        self.assertEqual(pod['securityContext']['fsGroup'], 1000)
        self.assertEqual(api['securityContext']['runAsUser'], 1000)
        self.assertEqual(api['securityContext']['runAsGroup'], 1000)
        self.assertFalse(pod['automountServiceAccountToken'])

    def test_seed_guard_is_read_only_and_uses_the_api_identity(self):
        resources, api, _ = self.workload()
        pod = resources['Deployment']['spec']['template']['spec']
        guard, = pod['initContainers']
        self.assertEqual(guard['image'], api['image'])
        self.assertEqual(guard['securityContext'], api['securityContext'])
        data = next(mount for mount in api['volumeMounts'] if mount['mountPath'] == '/data')
        self.assertEqual(guard['volumeMounts'], [dict(data, readOnly=True)])
        with tempfile.TemporaryDirectory() as directory:
            def check():
                return subprocess.run(guard['command'], cwd=directory).returncode

            self.assertNotEqual(check(), 0)
            self.assertEqual(list(Path(directory).iterdir()), [])
            (Path(directory) / 'db.json').write_text('{}')
            self.assertNotEqual(check(), 0)
            (Path(directory) / 'secret').write_text('fixture')
            self.assertEqual(check(), 0)
            (Path(directory) / 'db.json').write_text('')
            self.assertNotEqual(check(), 0)
        self.assertEqual(guard['workingDir'], data['mountPath'])

    def test_matching_pinned_images_and_probes(self):
        _, api, web = self.workload()
        releases = set()
        for container, path in ((api, '/api/health'), (web, '/')):
            name = container['name']
            image, digest = container['image'].split('@sha256:')
            self.assertRegex(digest, r'^[0-9a-f]{64}$')
            self.assertRegex(image, rf'^ghcr\.io/duartesantos8/opengym-{name}:\d+\.\d+\.\d+$')
            releases.add(image.split(':')[-1])
            for probe in ('readinessProbe', 'livenessProbe'):
                self.assertEqual(container[probe]['httpGet'], dict(path=path, port=name))
        self.assertEqual(len(releases), 1)

    def test_private_web_entrypoint(self):
        resources, api, web = self.workload()
        config = container_env(api)
        self.assertEqual(config['RP_ID'], 'opengym.apps.fondevilla.io')
        self.assertEqual(config['INVITE_ONLY'], '1')
        for flag in ('API_TOKENS', 'MCP'):
            self.assertEqual(config[flag], 'off')
        for flag in ('FIRST_USER_ADMIN', 'PASSWORD_LOGIN', 'ALLOW_GUEST', 'TRUST_PROXY'):
            self.assertEqual(config[flag], '0')
        ingress = resources['Ingress']['spec']
        annotations = resources['Ingress']['metadata']['annotations']
        self.assertGreater(int(annotations['argocd.argoproj.io/sync-wave']), 0)
        self.assertEqual(annotations['ingress.cilium.io/force-https'], 'enabled')
        self.assertEqual(annotations['external-dns.alpha.kubernetes.io/controller'], 'private-only')
        self.assertEqual(annotations['external-dns.alpha.kubernetes.io/cloudflare-proxied'], 'false')
        self.assertEqual(annotations['external-dns.alpha.kubernetes.io/hostname'], config['RP_ID'])
        self.assertEqual(annotations['cert-manager.io/cluster-issuer'], 'letsencrypt-prod')
        self.assertEqual(ingress['ingressClassName'], 'cilium')
        self.assertEqual(ingress['tls'][0]['hosts'], [config['RP_ID']])
        self.assertEqual(config['ORIGIN'], 'https://' + config['RP_ID'])
        self.assertEqual([rule['host'] for rule in ingress['rules']], [config['RP_ID']])
        paths = ingress['rules'][0]['http']['paths']
        self.assertEqual([(route['path'], route['pathType']) for route in paths], [('/', 'Prefix')])
        backend = paths[0]['backend']['service']
        service = resources['Service']
        labels = resources['Deployment']['spec']['template']['metadata']['labels']
        self.assertTrue(service['spec']['selector'].items() <= labels.items())
        self.assertEqual(backend['name'], service['metadata']['name'])
        self.assertEqual(service['spec']['type'], 'ClusterIP')
        self.assertEqual(service['spec']['ports'], [dict(name=backend['port']['name'], port=80, targetPort='web')])
        proxy = container_env(web)
        self.assertEqual(proxy['BACKEND'], '127.0.0.1')
        self.assertEqual(proxy['MCP_BACKEND'], '127.0.0.1')
        self.assertEqual(proxy['PORT'], config['PORT'])
        self.assertEqual(api['ports'][0]['containerPort'], int(config['PORT']))
        self.assertEqual(web['ports'][0]['containerPort'], int(proxy['NGINX_PORT']))
        policy = resources['CiliumNetworkPolicy']['spec']
        self.assertEqual(policy['endpointSelector']['matchLabels'], service['spec']['selector'])
        self.assertEqual(policy['ingress'], [{'fromEntities': ['ingress'], 'toPorts': [
            {'ports': [{'port': proxy['NGINX_PORT'], 'protocol': 'TCP'}]}]}])
