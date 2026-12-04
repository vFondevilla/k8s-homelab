"""Native Grafana 11.4.1 provisioning/restart/rollback; loopback, disposable DB.

This is not a browser click or Kubernetes sidecar test. The actual pinned
chart supplies the preserved Prometheus datasource and dashboard provider.
"""
import base64
import json
import os
import pathlib
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import yaml

STAGED = pathlib.Path(__file__).resolve().parents[1]
OVERLAY = STAGED.parents[1]
GRAFANA_HOME = pathlib.Path(os.environ.get('GRAFANA_HOME', '/tmp/vfo75-grafana/grafana-v11.4.1'))
HELM = os.environ.get('HELM_BINARY', '/tmp/linux-amd64/helm')
CHART = os.environ.get('KPS_CHART', '/tmp/charts/kube-prometheus-stack')

class GrafanaProvisioning(unittest.TestCase):
    def test_pinned_provisioning_reload_restart_and_rollback(self):
        self.assertTrue((GRAFANA_HOME/'bin/grafana').is_file(), 'Provide pinned Grafana 11.4.1')
        self.assertIn('version 11.4.1', subprocess.check_output([str(GRAFANA_HOME/'bin/grafana'), '--version'], text=True))
        with tempfile.TemporaryDirectory(prefix='vfo75-grafana-runtime-') as name:
            work = pathlib.Path(name)
            # Render only the Grafana ConfigMaps: never print unrelated chart secrets.
            args = [HELM, 'template', 'kube-prometheus-stack', CHART, '--namespace', 'prom',
                    '-f', str(OVERLAY/'values.yaml'), '-f', str(STAGED/'values-fragment.yaml')]
            datasource_render = subprocess.check_output(args+['--show-only','templates/grafana/configmaps-datasources.yaml'], text=True)
            cm = next(yaml.safe_load_all(datasource_render))
            original = yaml.safe_load(cm['data']['datasource.yaml'])
            prom = next(ds for ds in original['datasources'] if ds['type']=='prometheus')
            self.assertEqual(prom['uid'], 'prometheus')
            self.assertEqual(prom['jsonData']['exemplarTraceIdDestinations'], [{'datasourceUid':'tempo','name':'trace_id'}])
            provider_render = subprocess.check_output(args+['--show-only','charts/grafana/templates/configmap-dashboard-provider.yaml'], text=True)
            cfg = yaml.safe_load(provider_render)['data']
            provider = yaml.safe_load(cfg['provider.yaml'])
            self.assertTrue(provider['providers'][0]['options']['foldersFromFilesStructure'])
            self.assertFalse(provider['providers'][0]['disableDeletion'])
            provisioning = work/'provisioning'
            for d in ('datasources', 'dashboards'): (provisioning/d).mkdir(parents=True)
            (provisioning/'datasources/default.yaml').write_text(yaml.safe_dump(original))
            dsfile = provisioning/'datasources/lab.yaml'
            dsfile.write_text((STAGED/'datasources/lab-datasources.yaml').read_text().replace('REPLACE_PAYLOAD_READER_HOST','payloads.fixture.invalid'))
            dashboards = work/'dashboards'; dashboards.mkdir()
            lab = dashboards/'Whole Lab'; lab.mkdir()
            for p in (STAGED/'dashboards').glob('*.json'): shutil.copyfile(p, lab/p.name)
            for p in (OVERLAY/'dashboards').glob('*.json'): shutil.copyfile(p, dashboards/p.name)
            provider['providers'][0]['options']['path'] = str(dashboards)
            provider['providers'][0]['updateIntervalSeconds'] = 1
            (provisioning/'dashboards/provider.yaml').write_text(yaml.safe_dump(provider))
            sock = socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
            password = secrets.token_urlsafe(24)
            env = dict(os.environ, GF_PATHS_DATA=str(work/'data'), GF_PATHS_LOGS=str(work/'logs'),
                GF_PATHS_PLUGINS=str(work/'plugins'), GF_PATHS_PROVISIONING=str(provisioning),
                GF_SERVER_HTTP_ADDR='127.0.0.1', GF_SERVER_HTTP_PORT=str(port),
                GF_SECURITY_ADMIN_USER='fixture', GF_SECURITY_ADMIN_PASSWORD=password,
                GF_SECURITY_DISABLE_GRAVATAR='true', GF_ANALYTICS_REPORTING_ENABLED='false',
                GF_ANALYTICS_CHECK_FOR_UPDATES='false', GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES='false',
                GF_PLUGINS_PUBLIC_KEY_RETRIEVAL_DISABLED='true', GF_LOG_LEVEL='error')
            basic = base64.b64encode(('fixture:'+password).encode()).decode()
            base = f'http://127.0.0.1:{port}'
            def api(path, method='GET'):
                request=urllib.request.Request(base+path, method=method, headers={'Authorization':'Basic '+basic})
                with urllib.request.urlopen(request,timeout=5) as response: return json.load(response)
            proc = None
            output = (work/'grafana.log').open('w')
            def start():
                nonlocal proc
                proc=subprocess.Popen([str(GRAFANA_HOME/'bin/grafana'),'server','--homepath',str(GRAFANA_HOME)],env=env,stdout=output,stderr=subprocess.STDOUT)
                deadline=time.monotonic()+40
                while time.monotonic()<deadline:
                    if proc.poll() is not None: self.fail('Grafana exited: '+(work/'grafana.log').read_text()[-3000:])
                    try:
                        if api('/api/health')['database']=='ok': return
                    except (OSError,ValueError):time.sleep(.2)
                self.fail('Grafana readiness timeout')
            def stop():
                if proc is not None:
                    proc.terminate()
                    try:proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:proc.kill();proc.wait()
            def verify():
                sources={ds['uid']:ds for ds in api('/api/datasources')}
                self.assertIn('prometheus',sources)
                self.assertEqual(sources['prometheus']['jsonData']['exemplarTraceIdDestinations'][0]['name'],'trace_id')
                fields=sources['loki']['jsonData']['derivedFields']
                self.assertTrue(all('matcherRegex' in f and 'matcher' not in f for f in fields))
                self.assertEqual(fields[0]['url'],'${__value.raw}')
                self.assertEqual(fields[1]['url'],'https://payloads.fixture.invalid/payloads/${__value.raw}')
                self.assertEqual(sources['tempo']['jsonData']['tracesToLogsV2']['query'],'{service_name=~".+"} |= "${__span.traceId}"')
                deadline=time.monotonic()+15
                while True:
                    rows={row['uid']:row for row in api('/api/search?type=dash-db')}
                    if {'local-llm-inference','litellm-gateway','lab-overview'}.issubset(rows):break
                    if time.monotonic()>deadline:self.fail('Dashboard provisioning incomplete: '+str(sorted(rows))+' '+(work/'grafana.log').read_text()[-2000:])
                    time.sleep(.2)
                for path in (STAGED/'dashboards').glob('*.json'):
                    uid=json.loads(path.read_text())['uid'];self.assertEqual(rows[uid]['folderTitle'],'Whole Lab')
            try:
                start();verify()
                api('/api/admin/provisioning/datasources/reload','POST');verify()
                stop();start();verify()
                # Roll back staged files. Prune removes only this file's sources.
                stop();dsfile.unlink();shutil.rmtree(lab);start()
                sources={ds['uid'] for ds in api('/api/datasources')}
                self.assertIn('prometheus',sources);self.assertFalse({'loki','tempo'} & sources)
                rows={row['uid'] for row in api('/api/search?type=dash-db')}
                self.assertTrue({'local-llm-inference','litellm-gateway'}.issubset(rows))
                self.assertFalse(any(uid.startswith('lab-') for uid in rows))
            finally:stop();output.close()

if __name__ == '__main__':unittest.main()
