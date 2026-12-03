"""Disposable integration checks against a pinned local Garage v2.6.0 binary.

Run with GARAGE_BINARY=/absolute/path/to/garage. Only loopback endpoints and
temporary data are used. Generated test credentials are never published.
"""
import importlib.util, json, os, pathlib, secrets, socket, subprocess, tempfile, time, urllib.request
ROOT=pathlib.Path(__file__).resolve().parents[5]
BINARY=os.environ['GARAGE_BINARY']  # Use a verified v2.6.0 binary, never a remote endpoint.
spec=importlib.util.spec_from_file_location('bootstrap',ROOT/'k8s/apps/platform/garage/overlays/management/bootstrap.py')
b=importlib.util.module_from_spec(spec); spec.loader.exec_module(b)
temporary=tempfile.TemporaryDirectory(prefix='garage-vfo64-')
base=pathlib.Path(temporary.name)
ports=[]
for _ in range(4):
 s=socket.socket(); s.bind(('127.0.0.1',0)); ports.append(s.getsockname()[1]); s.close()
rpc,s3,web,admin=ports
rpc_secret=secrets.token_hex(32); root_token=secrets.token_hex(32); metrics=secrets.token_hex(32)
config=f'''metadata_dir = "{base}/meta"
data_dir = "{base}/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:{rpc}"
rpc_public_addr = "127.0.0.1:{rpc}"
rpc_secret = "{rpc_secret}"
[s3_api]
api_bind_addr = "127.0.0.1:{s3}"
s3_region = "us-east-1"
root_domain = ".s3.localhost"
[s3_web]
bind_addr = "127.0.0.1:{web}"
root_domain = ".web.localhost"
[admin]
api_bind_addr = "127.0.0.1:{admin}"
metrics_token = "{metrics}"
admin_token = "{root_token}"
'''
(base/'garage.toml').write_text(config)
proc=subprocess.Popen([BINARY,'-c',str(base/'garage.toml'),'server','--single-node'],stdout=(base/'garage.log').open('w'),stderr=subprocess.STDOUT)
try:
 b.ADMIN_API_URL=f'http://127.0.0.1:{admin}'; b.S3_ENDPOINT=f'http://127.0.0.1:{s3}'; b.S3_REGION='us-east-1'
 deadline=time.time()+40
 while time.time()<deadline:
  if proc.poll() is not None: raise RuntimeError('Garage exited: '+(base/'garage.log').read_text()[-2000:])
  try:
   if urllib.request.urlopen(b.ADMIN_API_URL+'/health',timeout=1).status==200: break
  except Exception: time.sleep(.5)
 else: raise RuntimeError('health timeout: '+(base/'garage.log').read_text()[-2000:])
 print('garage v2.6.0 disposable instance healthy')
 # Create a narrowly scoped admin token using Garage's native CLI; secrets never printed.
 scope='GetBucketInfo,CreateBucket,GetKeyInfo,AllowBucketKey,DenyBucketKey'
 out=subprocess.check_output([BINARY,'-c',str(base/'garage.toml'),'admin-token','create','--scope',scope,'garage-bootstrap'],text=True,stderr=subprocess.DEVNULL)
 token=next((line.strip() for line in out.splitlines() if len(line.strip())>=32 and ' ' not in line.strip()),None)
 if not token: raise RuntimeError('could not parse native admin-token response')
 b.ADMIN_TOKEN=token
 cfg=json.loads((ROOT/'k8s/apps/platform/garage/overlays/management/bootstrap-config.json').read_text())
 path_ids={}
 for key in cfg['keys']:
  out=subprocess.check_output([BINARY,'-c',str(base/'garage.toml'),'key','create',key['name']],text=True,stderr=subprocess.DEVNULL)
  lines=[line.strip() for line in out.splitlines() if line.strip()]
  # Native CLI displays the access key ID and secret once in a table.
  pairs={}
  for line in lines:
   if ':' in line:
    k,v=line.split(':',1); pairs[k.strip().lower()]=v.strip()
  ak=pairs.get('key id') or pairs.get('access key id')
  sk=pairs.get('secret key') or pairs.get('secret access key')
  if not ak or not sk:
   raise RuntimeError('unrecognized key-create output shape; credential output suppressed')
  d=base/key['name']; d.mkdir(); (d/'accessKeyId').write_text(ak); (d/'secretAccessKey').write_text(sk)
  key['secretDir']=str(d); path_ids[str(d)+'/accessKeyId']=ak
 b.read_file=lambda path: (pathlib.Path(path).read_text().strip())
 b.wait_for_health=lambda: None
 b.ensure_buckets(cfg); b.ensure_keys(cfg); b.ensure_permissions(cfg); b.ensure_lifecycle(cfg); b.ensure_key_authentication(cfg)
 print('fresh bootstrap created buckets, verified native keys, reconciled grants, applied lifecycle')
 b.ensure_buckets(cfg); b.ensure_keys(cfg); b.ensure_permissions(cfg); b.ensure_lifecycle(cfg); b.ensure_key_authentication(cfg)
 print('repeated bootstrap completed')
 ids={key['name']:(base/key['name']/'accessKeyId').read_text().strip() for key in cfg['keys']}
 by_alias={}
 for alias in cfg['buckets']: by_alias[alias]=b.admin_call('GetBucketInfo',params={'globalAlias':alias})
 reader=ids['llm-payloads-reader']; payload=by_alias['llm-payloads']; loki=by_alias['loki-chunks']
 b.admin_call('AllowBucketKey',{'bucketId':payload['id'],'accessKeyId':reader,'permissions':{'read':False,'write':True,'owner':False}})
 b.admin_call('AllowBucketKey',{'bucketId':loki['id'],'accessKeyId':reader,'permissions':{'read':True,'write':False,'owner':False}})
 b.ensure_permissions(cfg)
 for alias in cfg['buckets']:
  info=b.admin_call('GetBucketInfo',params={'globalAlias':alias})
  entry=next((x for x in info.get('keys',[]) if x['accessKeyId']==reader),None)
  wanted={'read'} if alias=='llm-payloads' else set()
  actual={p for p,v in (entry or {}).get('permissions',{}).items() if v}
  if actual!=wanted: raise RuntimeError(f'permission drift not removed: {alias} {actual}')
 print('actual Garage Allow/Deny drift reconciliation passed')
 # Exercise actual S3 auth: reader is denied cross-bucket listing and writes.
 reader_secret=(base/'llm-payloads-reader'/'secretAccessKey').read_text().strip()
 loki_url=f'http://127.0.0.1:{s3}/loki-chunks'
 status,_=b.http_call(loki_url+'?list-type=2',headers=b.sigv4_headers('GET',loki_url,'us-east-1',reader,reader_secret,query_params=[('list-type','2')]))
 if status not in (401,403): raise RuntimeError(f'reader cross-bucket request returned {status}')
 payload_url=f'http://127.0.0.1:{s3}/llm-payloads/garage-vfo64-probe'
 status,_=b.http_call(payload_url,method='PUT',headers=b.sigv4_headers('PUT',payload_url,'us-east-1',reader,reader_secret,payload=b'probe'),body=b'probe')
 if status not in (401,403): raise RuntimeError(f'reader write returned {status}')
 print('actual S3 reader cross-bucket and write denials passed')
finally:
 proc.terminate()
 try: proc.wait(timeout=10)
 except subprocess.TimeoutExpired: proc.kill(); proc.wait()
 temporary.cleanup()
 print('disposable process and files removed')
