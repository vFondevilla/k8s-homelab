#!/usr/bin/env python3
"""Opt-in disposable local systemd install/reapply/remove smoke test.

Uses fresh paths/accounts/unit names, never the existing alloy service. Needs
local passwordless sudo and a running user manager. No lab host is contacted.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

ROLE = Path(__file__).resolve().parents[1]
ANSIBLE = os.environ.get('ANSIBLE_PLAYBOOK', 'ansible-playbook')

def run(cmd, **kwargs):
    return subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **kwargs).stdout

parser = argparse.ArgumentParser()
parser.add_argument('--run-local', action='store_true', required=True)
parser.add_argument("--scope", choices=("user", "system", "all"), default="all")
args = parser.parse_args()
# Installation state goes outside /tmp because PrivateTmp hides that directory.
root = Path(tempfile.mkdtemp(prefix='vfo71-install-', dir=Path.home()))
root.chmod(0o755)
try:
    for scope in (('user', 'system') if args.scope == 'all' else (args.scope,)):
        name = 'vfo71-fixture-' + os.urandom(4).hex()
        base = root / scope
        base.mkdir(mode=0o755)
        installed = base if scope == 'user' else Path('/var/lib') / name
        if scope == 'system': run(['sudo', '-n', 'mkdir', '-m', '0755', str(installed)])
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]; sock.close()
        command = ['systemctl'] + (['--user'] if scope == 'user' else [])
        if scope == 'system': command = ['sudo', '-n'] + command
        unit = (Path.home()/'.config/systemd/user' if scope == 'user' else Path('/etc/systemd/system')) / (name+'.service')
        env = os.environ.copy()
        env['ANSIBLE_ROLES_PATH'] = str(ROLE.parent)
        values = {
            'alloy_enabled': True, 'alloy_service_scope': scope,
            'alloy_service_name': name, 'alloy_service_user': name, 'alloy_service_group': name,
            'alloy_unit_path': str(unit), 'alloy_host_name': 'fixture',
            'alloy_install_prefix': str(installed/'opt'), 'alloy_binary_path': str(installed/'bin/alloy'),
            'alloy_config_dir': str(installed/'config'), 'alloy_state_dir': str(installed/'state'),
            'alloy_http_listen': f'127.0.0.1:{port}',
            'alloy_telemetry_auth_header': 'Basic ' + __import__('base64').b64encode(os.urandom(24)).decode(),
        }
        play = base/'play.yml'; vars_file = base/'vars.json'
        play.write_text('- hosts: localhost\n  connection: local\n  gather_facts: true\n  become: '+str(scope=='system').lower()+'\n  roles: [alloy]\n')
        vars_file.write_text(json.dumps(values));vars_file.chmod(0o600)
        call = [ANSIBLE, '-i', 'localhost,', str(play), '-e', '@'+str(vars_file)]
        try:
            first = run(call, env=env); (root/(scope+'-first.log')).write_text(first)
            second = run(call, env=env); (root/(scope+'-second.log')).write_text(second)
            assert 'changed=0' in second.split('PLAY RECAP')[-1], second[-1000:]
            assert run(command+['is-active', name+'.service']).strip() == 'active'
            assert run(command+['is-enabled', name+'.service']).strip() == 'enabled'
            for _ in range(50):
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/-/ready', timeout=1) as resp:
                        if resp.status == 200: break
                except Exception: time.sleep(.2)
            else: raise AssertionError('local Alloy readiness failed')
            old = run(command+['show', '-p', 'MainPID', '--value', name+'.service']).strip()
            values['alloy_telemetry_auth_header'] = ''
            vars_file.write_text(json.dumps(values))
            run(call, env=env)
            assert subprocess.run((['sudo', '-n'] if scope == 'system' else []) + ['test', '!', '-e', str(installed/'config/telemetry.env')]).returncode == 0
            new = run(command+['show', '-p', 'MainPID', '--value', name+'.service']).strip()
            assert old != new and new != '0', 'credential removal must restart to clear process environment'
            print('PASS:', scope, 'fresh install, second apply unchanged, loopback readiness, credential removal/restart')
        except subprocess.CalledProcessError as e:
            # no_log guards credentials in Ansible; never print vars_file.
            print(e.stdout[-8000:]); raise
        finally:
            subprocess.run(command+['disable', '--now', name+'.service'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if scope == 'system':
                subprocess.run(['sudo','-n','rm','-f',str(unit)],check=True)
                subprocess.run(['sudo','-n','userdel',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                subprocess.run(['sudo','-n','groupdel',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                subprocess.run(['sudo','-n','rm','-rf',str(installed)],check=True)
            else: unit.unlink(missing_ok=True)
            subprocess.run(command+['daemon-reload'],check=True)
finally:
    subprocess.run(['sudo','-n','rm','-rf',str(root)],check=True)
