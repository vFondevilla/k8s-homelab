#!/usr/bin/env python3
"""Exercise the init command with CAP_CHOWN only, then write as UID 65534.

Disposable host fixture, not a Talos/PSA acceptance test. Needs root or sudo -n.
"""
import os
import pathlib
import shlex
import stat
import subprocess
import tempfile
import yaml

root = pathlib.Path(__file__).resolve().parents[1]
priv = [] if os.geteuid() == 0 else ['sudo', '-n']
with tempfile.TemporaryDirectory(prefix='vfo69-state-') as tmp:
    parent = pathlib.Path(tmp); parent.chmod(0o755)
    for component in ('node-collector', 'cluster-collector'):
        values=yaml.safe_load((root/component/'values.yaml').read_text())
        init=values['controller']['initContainers'][0]
        assert init['securityContext']['capabilities'] == {'drop':['ALL'],'add':['CHOWN']}
        path=parent/component; path.mkdir()
        subprocess.run(priv+['chown','0:0',str(path)],check=True)
        command=init['command'][2].replace('/var/lib/alloy/data',shlex.quote(str(path)))
        try:
            for run in range(2):
                subprocess.run(priv+['setpriv','--bounding-set=-all,+chown','--inh-caps=-all',
                    '--ambient-caps=-all','sh','-ec',command],check=True)
                data=path.stat()
                assert data.st_uid == data.st_gid == 65534 and stat.S_IMODE(data.st_mode)==0o700
                subprocess.run(priv+['setpriv','--reuid=65534','--regid=65534','--clear-groups',
                    '--bounding-set=-all','--inh-caps=-all','--ambient-caps=-all','sh','-ec',
                    'printf checkpoint >> '+shlex.quote(str(path/'positions'))],check=True)
            result=subprocess.check_output(priv+['cat',str(path/'positions')])
            assert result == b'checkpointcheckpoint', 'rerun destroyed state'
        finally:
            subprocess.run(priv+['chown','-R',f'{os.getuid()}:{os.getgid()}',str(path)],check=True)
print('CAP_CHOWN-only init and UID65534 writes pass for fresh and existing state')
