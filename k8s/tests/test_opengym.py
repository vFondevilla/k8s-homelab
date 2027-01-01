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


def workload_resources(documents):
    resources = {}
    for item in documents:
        kind = item['kind']
        if kind == 'ConfigMap':
            continue
        if kind in resources:
            raise AssertionError(f'Unexpected second {kind}')
        resources[kind] = item
    return resources


def deployment_pod(resources):
    return resources['Deployment']['spec']['template']['spec']


def mounted_script(pod):
    volume, = [item for item in pod['volumes'] if item['name'] == 'maintenance']
    return volume['configMap']['name']


def render_phase(phase_patch=None, *, backup=False):
    overlay = ROOT / OVERLAY
    config = yaml.safe_load((overlay / 'kustomization.yaml').read_text())
    phase_files = {'install-hold.yaml', 'owner-signup.yaml'}
    selected = [item for item in config['patches'] if item.get('path') in phase_files]
    if len(selected) > 1:
        raise ValueError('Select only one OpenGym startup phase')
    requested = [{'path': phase_patch}] if phase_patch else []
    if backup:
        if phase_patch:
            raise ValueError('Backups require the enrolled writer')
        config['components'] = ['../../recovery']
    elif selected == requested:
        return render(overlay)
    with tempfile.TemporaryDirectory() as directory:
        component = shutil.copytree(ROOT / COMPONENT, Path(directory) / 'opengym')
        target = component / 'overlays/management'
        config['patches'] = requested + [item for item in config['patches'] if item not in selected]
        (target / 'kustomization.yaml').write_text(yaml.safe_dump(config, sort_keys=False))
        return render(target)


class OpenGymRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.documents = render_phase(backup=True)
        cls.resources = workload_resources(cls.documents)
        cls.cron = cls.resources['CronJob']['spec']
        cls.backup_pod = cls.cron['jobTemplate']['spec']['template']['spec']
        cls.backup, = cls.backup_pod['containers']

    def test_schedule_is_opt_in_and_cannot_write_the_claim(self):
        for patch in (None, 'owner-signup.yaml', 'install-hold.yaml'):
            self.assertNotIn('CronJob', workload_resources(render_phase(patch)))
        self.assertNotIn('CronJob', workload_resources(render(OVERLAY)))
        resources = self.resources
        cron = self.cron
        self.assertEqual(cron['schedule'], '0 3 * * *')
        self.assertEqual(cron['timeZone'], 'Etc/UTC')
        self.assertEqual(cron['concurrencyPolicy'], 'Forbid')
        job = cron['jobTemplate']['spec']
        self.assertEqual(job['backoffLimit'], 0)
        self.assertLessEqual(job['activeDeadlineSeconds'], 600)
        pod = self.backup_pod
        self.assertFalse(pod['automountServiceAccountToken'])
        self.assertTrue(pod['securityContext']['runAsNonRoot'])
        affinity, = pod['affinity']['podAffinity']['requiredDuringSchedulingIgnoredDuringExecution']
        self.assertEqual(affinity['topologyKey'], 'kubernetes.io/hostname')
        self.assertEqual(affinity['labelSelector']['matchLabels'], resources['Service']['spec']['selector'])
        backup = self.backup
        self.assertRegex(backup['image'], r'^restic/restic:[\d.]+@sha256:[0-9a-f]{64}$')
        self.assertTrue(backup['securityContext']['readOnlyRootFilesystem'])
        claim, = [volume for volume in pod['volumes'] if 'persistentVolumeClaim' in volume]
        self.assertEqual(claim['persistentVolumeClaim'], {'claimName': 'opengym-data', 'readOnly': True})
        mount, = [item for item in backup['volumeMounts'] if item['name'] == claim['name']]
        self.assertEqual(mount['mountPath'], '/data')
        self.assertTrue(mount['readOnly'])

    def test_secrets_and_alerts_are_separate_from_the_application(self):
        resources = self.resources
        self.assertNotIn('Secret', resources)
        secret = resources['ExternalSecret']
        self.assertEqual(secret['spec']['secretStoreRef'], {'name': '1password', 'kind': 'ClusterSecretStore'})
        self.assertEqual(self.backup['envFrom'], [{'secretRef': {'name': secret['metadata']['name']}}])
        self.assertEqual({ref['secretKey'] for ref in secret['spec']['data']}, {
            'RESTIC_REPOSITORY', 'RESTIC_PASSWORD', 'AWS_ACCESS_KEY_ID',
            'AWS_SECRET_ACCESS_KEY', 'AWS_DEFAULT_REGION',
        })
        job_name, = self.backup['env']
        self.assertEqual(job_name['name'], 'BACKUP_RUN')
        self.assertEqual(job_name['valueFrom']['fieldRef']['fieldPath'],
                         "metadata.labels['batch.kubernetes.io/job-name']")
        deployment = deployment_pod(resources)
        self.assertNotIn(secret['metadata']['name'], str(deployment))
        self.assertFalse(deployment['automountServiceAccountToken'])
        groups = resources['PrometheusRule']['spec']['groups']
        self.assertEqual({rule['alert'] for group in groups for rule in group['rules']},
                         {'OpenGymBackupFailed', 'OpenGymBackupOverdue'})

    def test_only_the_expected_maintenance_scripts_are_mounted(self):
        def scripts(documents):
            return [(item['metadata']['name'], list(item['data']))
                    for item in documents if item['kind'] == 'ConfigMap']

        self.assertCountEqual(scripts(self.documents), [
            (mounted_script(deployment_pod(self.resources)), ['serve.sh']),
            (mounted_script(self.backup_pod), ['backup.sh']),
        ])
        restore = render(f'{COMPONENT}/recovery/isolated/restore')
        job = workload_resources(restore)['Job']['spec']['template']['spec']
        self.assertEqual(scripts(restore), [(mounted_script(job), ['restore.sh'])])

    def test_isolated_restore_has_no_route_or_live_mount(self):
        documents = render(f'{COMPONENT}/recovery/isolated/restore')
        isolated = workload_resources(documents)
        self.assertEqual(set(isolated), {'Namespace', 'PersistentVolumeClaim', 'NetworkPolicy', 'Job',
                                         'Deployment', 'ExternalSecret'})
        for item in documents:
            key = 'name' if item['kind'] == 'Namespace' else 'namespace'
            self.assertEqual(item['metadata'][key], 'opengym-recovery')
        policy = isolated['NetworkPolicy']['spec']
        self.assertEqual(policy['podSelector'], {})
        self.assertCountEqual(policy['policyTypes'], ['Ingress', 'Egress'])
        self.assertFalse(policy.get('ingress') or policy.get('egress'))
        self.assertEqual(isolated['Deployment']['spec']['replicas'], 0)
        target = isolated['PersistentVolumeClaim']['metadata']['name']
        self.assertEqual(target, 'opengym-restored')
        self.assertTrue(isolated['Job']['spec']['suspend'])
        job = isolated['Job']['spec']['template']['spec']
        self.assertFalse(job['automountServiceAccountToken'])
        restore, = job['containers']
        self.assertEqual(restore['image'], self.backup['image'])
        self.assertEqual(container_env(restore), {'RESTIC_REPOSITORY': '/archive'})
        mounts = {v['mountPath']: v for v in restore['volumeMounts']}
        self.assertTrue(mounts['/archive']['readOnly'])
        self.assertEqual(mounts['/restore']['name'], 'target')
        claims = [volume['persistentVolumeClaim'] for volume in job['volumes'] if 'persistentVolumeClaim' in volume]
        self.assertCountEqual(claims, [{'claimName': target}, {'claimName': 'opengym-archive', 'readOnly': True}])
        pod = deployment_pod(isolated)
        self.assertEqual([item['persistentVolumeClaim'] for item in pod['volumes'] if 'persistentVolumeClaim' in item],
                         [{'claimName': target}])
        api = next(item for item in pod['containers'] if item['name'] == 'api')
        live = deployment_pod(self.resources)
        live_api = next(item for item in live['containers'] if item['name'] == 'api')
        self.assertEqual(api['image'], live_api['image'])
        expected_env = dict(container_env(live_api), ORIGIN='https://opengym.test', RP_ID='opengym.test')
        self.assertEqual(container_env(api), expected_env)
        self.assertNotIn('opengym-data', str(documents))
        self.assertNotIn('opengym-backup-credentials', str(documents))
        fields = {ref['secretKey'] for ref in isolated['ExternalSecret']['spec']['data']}
        self.assertEqual(fields, {'RESTIC_PASSWORD', 'BACKUP_RUN', 'SNAPSHOT_ID'})
        for kind in ('Namespace', 'PersistentVolumeClaim'):
            self.assertEqual(isolated[kind]['metadata']['annotations']['argocd.argoproj.io/sync-options'],
                             'Prune=false,Delete=false')

    def test_drill_sign_in_only_starts_the_isolated_pair(self):
        expected = workload_resources(render(f'{COMPONENT}/recovery/isolated/restore'))
        del expected['Job'], expected['ExternalSecret']
        stopped = render(f'{COMPONENT}/recovery/isolated/standby')
        self.assertEqual(len(stopped), len(expected))
        self.assertEqual(workload_resources(stopped), expected)
        expected['Deployment']['spec']['replicas'] = 1
        verification = render(f'{COMPONENT}/recovery/isolated/verify')
        self.assertEqual(len(verification), len(expected))
        self.assertEqual(workload_resources(verification), expected)

    def test_synthetic_rollback_changes_only_the_matching_pair_and_guard(self):
        expected = workload_resources(render(f'{COMPONENT}/recovery/isolated/verify'))
        pod = deployment_pod(expected)
        pins = (ROOT / COMPONENT / 'README.md').read_text().splitlines()
        for container in pod['initContainers'] + pod['containers']:
            repository = container['image'].split(':')[0]
            previous, = [line for line in pins if line.startswith(f'{repository}:1.4.6@sha256:')]
            container['image'] = previous
        actual = render(f'{COMPONENT}/recovery/isolated/rollback')
        self.assertEqual(len(actual), len(expected))
        self.assertEqual(workload_resources(actual), expected)

    def test_backup_only_wraps_the_enrolled_api(self):
        expected = workload_resources(render_phase())
        pod = deployment_pod(expected)
        api = next(c for c in pod['containers'] if c['name'] == 'api')
        api['command'] = ['/bin/sh', '/maintenance/serve.sh']
        api['livenessProbe'].update(periodSeconds=10, failureThreshold=40)
        api['volumeMounts'].insert(0, dict(name='maintenance', mountPath='/maintenance', readOnly=True))
        pod['volumes'].insert(0, dict(name='maintenance', configMap=dict(
            name=mounted_script(deployment_pod(self.resources)))))
        self.assertEqual({kind: self.resources[kind] for kind in expected}, expected)
        self.assertEqual(set(self.resources) - set(expected), {'ExternalSecret', 'CronJob', 'PrometheusRule'})

    def test_failure_drill_is_unmounted_and_outside_the_schedule(self):
        drill = yaml.safe_load((ROOT / COMPONENT / 'tests/failure-job.yaml').read_text())
        self.assertEqual(drill['kind'], 'Job')
        self.assertEqual(drill['metadata']['name'], 'opengym-backup-failure-drill')
        self.assertNotIn('Job', self.resources)
        pod = drill['spec']['template']['spec']
        self.assertFalse(pod['automountServiceAccountToken'])
        self.assertNotIn('volumes', pod)
        self.assertNotIn('initContainers', pod)
        container, = pod['containers']
        self.assertEqual(container['image'], self.backup['image'])
        self.assertEqual(container['command'], ['/bin/sh', '-c', 'exit 1'])
        for key in ('env', 'envFrom', 'volumeMounts'):
            self.assertNotIn(key, container)


class OpenGymDeployment(unittest.TestCase):
    def test_management_discovery(self):
        apps = next(resource for resource in render('k8s/argocd')
                    if resource['metadata']['name'] == 'apps-control-plane')
        generators = apps['spec']['generators'][0]['matrix']['generators']
        paths = [entry['path'] for generator in generators if 'git' in generator
                 for entry in generator['git']['directories']]
        self.assertEqual([path for path in paths if path.startswith(COMPONENT)], [OVERLAY])
        self.assertIn('k8s/apps/workloads/hwpo-flex/overlays/management', paths)

    def workload(self, phase_patch=None):
        documents = render_phase(phase_patch)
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

    def test_install_hold_preserves_ingress_and_only_stops_writer(self):
        active, _, _ = self.workload()
        expected = copy.deepcopy(active)
        expected['Deployment']['spec']['replicas'] = 0
        held = render_phase('install-hold.yaml')
        self.assertEqual(len(held), len(expected))
        self.assertEqual({item['kind']: item for item in held}, expected)

    def test_owner_signup_changes_only_account_flags_and_the_data_check(self):
        signup, signup_api, _ = self.workload('owner-signup.yaml')
        expected, api, _ = self.workload()
        flags = {'INVITE_ONLY': '0', 'FIRST_USER_ADMIN': '1', 'API_TOKENS': 'off'}
        for item in api['env']:
            if item['name'] in flags:
                item['value'] = flags[item['name']]
        for container in (signup_api, api):
            container['env'].sort(key=lambda item: item['name'])
        signup_check, = signup['Deployment']['spec']['template']['spec']['initContainers']
        expected_check, = expected['Deployment']['spec']['template']['spec']['initContainers']
        expected_check['command'] = signup_check['command']
        self.assertEqual(signup, expected)

    def test_owner_signup_accepts_new_storage_and_retries_before_registration(self):
        resources, _, _ = self.workload('owner-signup.yaml')
        guard, = resources['Deployment']['spec']['template']['spec']['initContainers']
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)

            def accepted():
                return subprocess.run(guard['command'], cwd=data, capture_output=True).returncode == 0

            self.assertTrue(accepted())
            (data / 'lost+found').mkdir()
            self.assertTrue(accepted())
            # Stock 1.4.7 creates these files before anyone has registered.
            (data / 'secret').write_text('fixture')
            self.assertTrue(accepted())
            (data / 'vapid.json').write_text('{}')
            self.assertTrue(accepted())
            for name in ('db.json', 'db.json.bak', 'state-old-user.json', '.restore'):
                with self.subTest(name=name):
                    path = data / name
                    path.write_text('fixture')
                    self.assertFalse(accepted())
                    self.assertEqual(path.read_text(), 'fixture')
                    path.unlink()
            (data / 'secret').write_text('')
            self.assertFalse(accepted())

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
        self.assertEqual(config['API_TOKENS'], 'on')
        self.assertEqual(config['MCP'], 'off')
        for flag in ('FIRST_USER_ADMIN', 'PASSWORD_LOGIN', 'ALLOW_GUEST', 'TRUST_PROXY'):
            self.assertEqual(config[flag], '0')
        ingress = resources['Ingress']['spec']
        annotations = resources['Ingress']['metadata']['annotations']
        self.assertGreater(int(annotations['argocd.argoproj.io/sync-wave']), 0)
        self.assertEqual(annotations['ingress.cilium.io/force-https'], 'enabled')
        self.assertNotIn('external-dns.alpha.kubernetes.io/controller', annotations)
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
