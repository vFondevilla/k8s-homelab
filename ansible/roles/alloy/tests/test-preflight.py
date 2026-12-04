#!/usr/bin/env python3
"""Exercise deployment rejection before any host mutation."""
import json
import os
import pathlib
import subprocess
import tempfile

ROLE=pathlib.Path(__file__).resolve().parents[1]
BIN=os.environ.get('ANSIBLE_PLAYBOOK','ansible-playbook')
with tempfile.TemporaryDirectory(prefix='vfo71-preflight-') as name:
    work=pathlib.Path(name)
    play=work/'play.yml'
    play.write_text('- hosts: localhost\n  connection: local\n  gather_facts: true\n  vars_files:\n'+''.join('    - '+str(ROLE/p)+'\n' for p in ['defaults/main.yml','vars/main.yml'])+'  tasks:\n    - ansible.builtin.import_tasks: '+str(ROLE/'tasks/preflight.yml')+'\n')
    cases=[
        ('inert defaults',{},True),
        ('private authenticated native paths',{'alloy_remote_write_url':'https://telemetry.fixture.invalid/api/v1/write','alloy_telemetry_auth_header':'Basic Zml4dHVyZQ=='},True),
        ('missing credential',{'alloy_loki_push_url':'https://telemetry.fixture.invalid/loki/api/v1/push'},False),
        ('unencrypted remote endpoint',{'alloy_remote_write_url':'http://telemetry.fixture.invalid/api/v1/write'},False),
        ('network listener',{'alloy_http_listen':'0.0.0.0:12345'},False),
        ('unproven OTLP queue age',{'alloy_otlp_receiver':True,'alloy_otlp_endpoint':'https://telemetry.fixture.invalid'},False),
        ('credential line injection',{'alloy_telemetry_auth_header':'Basic fixture\nINJECTED=yes'},False),
        ('remote extra scrape',{'alloy_extra_scrape_jobs':[{'job':'x','target':'192.0.2.1:9000'}]},False),
    ]
    for label,values,ok in cases:
        var=work/'vars.json';var.write_text(json.dumps(values));var.chmod(0o600)
        result=subprocess.run([BIN,'-i','localhost,',str(play),'-e','@'+str(var)],text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        assert (result.returncode==0)==ok,(label,result.stdout)
        print('PASS:',label)
