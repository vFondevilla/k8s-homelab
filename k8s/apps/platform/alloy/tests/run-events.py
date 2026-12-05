#!/usr/bin/env python3
"""Pinned Alloy's real Events list/watch client -> redaction -> pinned Loki.

Only API coordinates, sink URL and storage location change from the render.
This does not prove live RBAC or Cilium policy enforcement.
"""
import importlib.util
import json
import os
import pathlib
import threading
import ssl
import subprocess
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

here=pathlib.Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('collector_fixture',here/'run-runtime.py')
base=importlib.util.module_from_spec(spec); spec.loader.exec_module(base)
base.WORK.mkdir(parents=True,exist_ok=True)
paths=[]; authorized=[]; stopped=threading.Event(); watching=threading.Event(); update=threading.Event()
now=datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00','Z')
message=json.dumps({'password':'a','authorization':'Bearer b','token':'c','trace_id':'0123456789abcdef0123456789abcdef','message':'ordinary event text'})
event={'apiVersion':'v1','kind':'Event','metadata':{'name':'fixture.1','namespace':'fixture','uid':'fixture-event','resourceVersion':'1'},
    'involvedObject':{'apiVersion':'v1','kind':'Pod','namespace':'fixture','name':'fixture-pod','uid':'fixture-pod'},
    'reason':'FixtureWarning','type':'Warning','message':message,'count':1,'firstTimestamp':now,'lastTimestamp':now}

class API(BaseHTTPRequestHandler):
    def log_message(self,*_): pass
    def do_GET(self):
        uri=urllib.parse.urlsplit(self.path); paths.append(uri.path)
        authorized.append(self.headers.get('Authorization')=='Bearer fixture-events-token')
        if not authorized[-1]: self.send_error(403); return
        if uri.path=='/api': result={'kind':'APIVersions','apiVersion':'v1','versions':['v1'],'serverAddressByClientCIDRs':[]}
        elif uri.path=='/apis': result={'kind':'APIGroupList','apiVersion':'v1','groups':[]}
        elif uri.path=='/api/v1': result={'kind':'APIResourceList','apiVersion':'v1','groupVersion':'v1',
            'resources':[{'name':'events','singularName':'event','namespaced':True,'kind':'Event','verbs':['get','list','watch']}]}
        elif uri.path=='/api/v1/events':
            if urllib.parse.parse_qs(uri.query).get('watch')==['true']:
                self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.flush()
                if urllib.parse.parse_qs(uri.query).get('sendInitialEvents') == ['true']:
                    initial=[{'type':'ADDED','object':event}, {'type':'BOOKMARK','object':{
                        'apiVersion':'v1','kind':'Event','metadata':{'resourceVersion':'1',
                        'annotations':{'k8s.io/initial-events-end':'true'}}}}]
                    for row in initial:
                        self.wfile.write(json.dumps(row).encode()+b'\n')
                    self.wfile.flush()
                watching.set()
                if update.wait(20) and not stopped.is_set():
                    changed=json.loads(json.dumps(event)); changed['metadata']['resourceVersion']='2'; changed['count']=2
                    changed['message']="password='x' token=y Authorization: Bearer z ordinary-update"
                    changed['lastTimestamp']=datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00','Z')
                    try:
                        self.wfile.write(json.dumps({'type':'MODIFIED','object':changed}).encode()+b'\n'); self.wfile.flush()
                        stopped.wait(20)
                    except (BrokenPipeError,ConnectionResetError): pass
                return
            result={'apiVersion':'v1','kind':'EventList','metadata':{'resourceVersion':'1'},'items':[event]}
        else: self.send_error(404); return
        body=json.dumps(result).encode(); self.send_response(200); self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)

api=ThreadingHTTPServer(('127.0.0.1',0),API)
key,cert=base.WORK/'api.key',base.WORK/'api.crt'
subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',str(key),'-out',str(cert),
    '-days','1','-subj','/CN=localhost','-addext','subjectAltName=IP:127.0.0.1'],check=True,
    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert,key)
api.socket=context.wrap_socket(api.socket,server_side=True)
thread=threading.Thread(target=api.serve_forever,daemon=True); thread.start()
kubeconfig=base.WORK/'kubeconfig.yaml'
kubeconfig.write_text(yaml.safe_dump({'apiVersion':'v1','kind':'Config','clusters':[{'name':'fixture',
    'cluster':{'server':f'https://127.0.0.1:{api.server_port}','certificate-authority':str(cert)}}], 'contexts':[{'name':'fixture',
    'context':{'cluster':'fixture','user':'fixture'}}], 'current-context':'fixture',
    'users':[{'name':'fixture','user':{'token':'fixture-events-token'}}]}))
config=next(d['data']['config.alloy'] for d in yaml.safe_load_all(pathlib.Path(os.environ['RENDER_EVENTS']).read_text())
    if d and d.get('kind')=='ConfigMap')
config=config.replace('loki.source.kubernetes_events "events" {',
    'loki.source.kubernetes_events "events" {\n  client { kubeconfig_file = '+json.dumps(str(kubeconfig))+' }',1)
loki=base.Loki(base.free_port()); alloy=None
try:
    loki.start()
    config=config.replace('http://loki.loki.svc.cluster.local:3100/loki/api/v1/push',f'http://127.0.0.1:{loki.port}/loki/api/v1/push')
    alloy=base.Alloy(config,base.WORK/'events-state','events',{}); alloy.start()
    assert watching.wait(10), 'actual watch not established'
    selector='{job="kubernetes-events",namespace="fixture",cluster="management"}'
    entries=loki.wait_for(selector,1,timeout=12)
    assert entries, 'list event absent'
    row=json.loads(entries[0][2]); inner=json.loads(row['msg'])
    assert inner['password']==inner['authorization']==inner['token']=='[REDACTED]', row
    assert inner['message']=='ordinary event text' and inner['trace_id']=='0123456789abcdef0123456789abcdef'
    assert row['reason']=='FixtureWarning' and row['kind']=='Pod' and row['name']=='fixture-pod'
    assert row['count']==1 and 'instance' not in entries[0][0]
    update.set(); entries=loki.wait_for(selector,2,timeout=12)
    rows=[json.loads(entry[2]) for entry in entries]
    changed=next(row for row in rows if row['count']==2)
    assert 'ordinary-update' in changed['msg']
    for raw in ("password='x'",'token=y','Bearer z'):
        assert raw not in changed['msg'], 'unredacted watched event'
    assert authorized and all(authorized)
    assert '/api/v1/events' in paths
    print('Events actual list/watch, authenticated client, JSON/message redaction, labels and update passed')
finally:
    stopped.set(); update.set()
    if alloy and alloy.proc and alloy.proc.poll() is None: alloy.stop()
    if loki.proc and loki.proc.poll() is None: loki.stop()
    api.shutdown(); api.server_close(); thread.join(1)
