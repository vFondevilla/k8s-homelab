#!/usr/bin/env python3
"""Real local journal -> pinned Alloy -> loopback Loki push, exact unit allowlists.

Creates only disposable system/user units. Needs local sudo -n and user manager.
No lab hosts, stored credentials or production journal entries are exported.
"""
import importlib.util
import grp
import json
import os
import pathlib
import shutil
import subprocess
import time

HERE=pathlib.Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('fixture',HERE/'loopback-e2e.py')
f=importlib.util.module_from_spec(spec);spec.loader.exec_module(f)
server=f.Server();server.start()
try:
    for scope in ('system','user'):
        name='vfo71-journal-'+os.urandom(4).hex()
        selected=name+'-selected';excluded=name+'-excluded'
        marker='selected-'+os.urandom(12).hex();denied='excluded-'+os.urandom(12).hex()
        base=f.WORK/scope;base.mkdir()
        values={
            'alloy_host_name':'journal-fixture', 'alloy_service_scope':scope,
            'alloy_loki_push_url':f'http://127.0.0.1:{f.MOCK_PORT}/loki/api/v1/push',
            'alloy_telemetry_auth_header': f.AUTH, 'alloy_journal_units':[selected+'.service'],
            'ansible_facts':{'user_uid':os.getuid()},
        }
        variables=base/'vars.json';variables.write_text(json.dumps(values));variables.chmod(0o600)
        config=base/'config.alloy'
        subprocess.run([os.environ.get('ANSIBLE','ansible'),'localhost','-c','local',
            '-e','@'+str(f.ROLE/'defaults/main.yml'),'-e','@'+str(variables),
            '-m','ansible.builtin.template','-a',f'src={f.ROLE}/templates/config.alloy.j2 dest={config}'],
            check=True,stdout=subprocess.DEVNULL)
        output=(base/'alloy.log').open('w')
        command=[f.ALLOY,'run',str(config),'--storage.path='+str(base/'state'),'--server.http.listen-addr='+f.ALLOY_HTTP]
        if scope=='system':
            command=['sudo','-n','env','ALLOY_TELEMETRY_AUTH_HEADER='+f.AUTH,'setpriv',
                '--reuid='+str(os.getuid()),'--regid='+str(os.getgid()),
                '--groups='+str(os.getgid())+','+str(grp.getgrnam('systemd-journal').gr_gid)]+command
        proc=subprocess.Popen(command,stdout=output,stderr=subprocess.STDOUT,
            env=dict(os.environ, ALLOY_TELEMETRY_AUTH_HEADER=f.AUTH))
        try:
            assert f.wait_for(lambda:f._ok('http://'+f.ALLOY_HTTP+'/-/ready'))
            for unit,line in [(selected,marker),(excluded,denied)]:
                cmd=['systemd-run']+(['--user'] if scope=='user' else [])+['--unit',unit,'--wait','--collect','/usr/bin/printf','%s\n',line]
                if scope=='system':cmd=['sudo','-n']+cmd
                subprocess.run(cmd,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            assert f.wait_for(lambda:f.find('/loki/api/v1/push',marker.encode()),timeout=20), 'selected journal entry never arrived'
            time.sleep(1)
            assert f.find('/loki/api/v1/push',denied.encode()) is None, 'unselected journal entry leaked'
            print('PASS:',scope,'journal selected exact unit and excluded unrelated unit')
        finally:
            proc.terminate();proc.wait(timeout=15);output.close()
finally:
    server.stop();shutil.rmtree(f.WORK)
