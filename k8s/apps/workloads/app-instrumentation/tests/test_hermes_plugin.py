"""Load the real external plugin via pinned Hermes discovery in a temp profile.

Uses supported middleware/hook dispatch, the actual model_tools tool runner and
turn finalizer. LLM responses and S3 upload are local fixtures, never lab calls.
"""
import io
import json
import logging
import os
import pathlib
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from types import SimpleNamespace
from unittest.mock import patch

from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

COMPONENT = pathlib.Path(__file__).resolve().parents[1]
HERMES_SOURCE = os.environ.get('LAB_HERMES_SOURCE', '')
ADAPTER_PATH = os.environ.get('LLM_PAYLOAD_ADAPTER_PATH', '')


@unittest.skipUnless(HERMES_SOURCE and ADAPTER_PATH, 'provide pinned LAB_HERMES_SOURCE and LLM_PAYLOAD_ADAPTER_PATH')
class HermesPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, HERMES_SOURCE)
        # Do not let Hermes initialize a real user home during module imports.
        cls.import_home = tempfile.TemporaryDirectory(prefix='vfo74-hermes-import-')
        cls.env = patch.dict(os.environ, {'HERMES_HOME':cls.import_home.name, 'HERMES_ENABLE_PROJECT_PLUGINS':'0'})
        cls.env.start()
        import hermes_cli.plugins, hermes_cli.middleware
        cls.plugins, cls.middleware = hermes_cli.plugins, hermes_cli.middleware
        import model_tools
        cls.runner = model_tools

    @classmethod
    def tearDownClass(cls):
        cls.plugins._reset_plugin_managers_for_tests()
        cls.env.stop(); cls.import_home.cleanup()

    def setUp(self):
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override
        from agent.secret_scope import set_secret_scope, reset_secret_scope
        self.tmp = tempfile.TemporaryDirectory(prefix='vfo74-hermes-profile-')
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        token = set_hermes_home_override(self.home)
        self.addCleanup(reset_hermes_home_override, token)
        token = set_secret_scope({'LAB_OTEL_TRACES_HEADERS':'Authorization=Bearer%20scoped-fixture',
            'LLM_PAYLOAD_S3_ACCESS_KEY_ID':'fixture', 'LLM_PAYLOAD_S3_SECRET_ACCESS_KEY':'fixture'}, profile_home=str(self.home))
        self.addCleanup(reset_secret_scope, token)
        shutil.copytree(COMPONENT/'staged/hermes-lab-telemetry', self.home/'plugins/lab-telemetry')
        echo = self.home/'plugins/lab-echo'; echo.mkdir()
        (echo/'plugin.yaml').write_text('name: lab-echo\nversion: 0.1.0\npython_runtime: external\n')
        (echo/'__init__.py').write_text('''import json

def register(ctx):
    def echo(args, **kwargs):
        return json.dumps({"echo": args.get("note"), "authorization": "Bearer payload-fixture"})
    ctx.register_tool("telemetry_echo", "lab_echo", {"name":"telemetry_echo", "description":"safe fixture", "parameters":{"type":"object"}}, echo)
''')
        self.settings = {'enabled':True, 'telemetry_path':str(COMPONENT/'app_telemetry.py'),
            'payload_adapter_path':ADAPTER_PATH, 'service_version':'17c691f',
            'traces':{'endpoint':'https://127.0.0.1:1/v1/traces'}, 'metrics':{'port':0},
            'payload':{'enabled':True,'endpoint':'http://127.0.0.1:1','retry_age_seconds':5}}
        self.write_config()
        self.manager = self.plugins.get_plugin_manager()
        self.addCleanup(self.manager.unload)
        self.manager.discover_and_load()
        self.plugin = self.manager._plugins['lab-telemetry'].module
        self.hub = self.plugin._hub
        self.assertIsNotNone(self.hub, 'actual discover/register must activate the plugin')
        self.assertIsNone(next(p for p in self.manager.list_plugins() if p['name']=='lab-telemetry')['error'])
        self.exporter = InMemorySpanExporter()
        self.hub.handle.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.captures, self.captured = [], threading.Event()
        def upload(payload_id, body):
            self.captures.append((payload_id, json.loads(body))); self.captured.set()
        self.hub.core.set_uploader(upload)
        self.logs = io.StringIO(); self.hub.log_handler.setStream(self.logs)

    def write_config(self):
        (self.home/'config.yaml').write_text(json.dumps({'plugins':{'enabled':['lab-telemetry','lab-echo'],
            'isolation':'in_process','entries':{'lab-telemetry':{'settings':self.settings}}}}))

    def request(self, rid='req-1', turn='turn-1', session='session-1'):
        return self.middleware.apply_llm_request_middleware(
            {'model':'mock','messages':[{'role':'user','content':'private prompt'}],
             'extra_headers':{'x-original':'preserved','Baggage':'secret-baggage'}},
            api_request_id=rid, turn_id=turn, session_id=session, model='mock', provider='openai',
            api_mode='chat_completions', api_call_count=1)

    def fire(self, name, **kwargs):
        return self.plugins.invoke_hook(name, **kwargs)

    def spans(self):
        return {s.name:s for s in self.exporter.get_finished_spans()}

    def complete(self):
        from agent.turn_finalizer import _apply_output_hooks
        agent = SimpleNamespace(session_id='session-1', model='mock')
        result = _apply_output_hooks(agent, 'private response', logging.getLogger('fixture'),
            platform='cli', effective_task_id='task-1', turn_id='turn-1', original_user_message='private prompt', messages=[])
        self.assertEqual(result[0], 'private response')

    def test_real_loader_runner_finalizer_trace_logs_payloads_and_scrape(self):
        request = self.request().payload
        self.assertEqual(request['extra_headers']['x-original'], 'preserved')
        self.assertNotIn('Baggage', request['extra_headers'])
        self.fire('post_api_request', api_request_id='req-1', api_duration=1.5, started_at=100,
                  first_chunk_at=100.25, usage={'prompt_tokens':10,'completion_tokens':3}, finish_reason='tool_calls')
        outcome = self.runner.handle_function_call('telemetry_echo', {'note':'ordinary tool input','api_key':'secret-fixture'},
            task_id='task-1', tool_call_id='call-1', session_id='session-1', turn_id='turn-1', api_request_id='req-1')
        self.assertEqual(json.loads(outcome)['echo'], 'ordinary tool input', outcome)
        self.complete()
        spans = self.spans(); turn, llm, tool = (spans[n] for n in ('hermes.turn','llm.call','tool.execute telemetry_echo'))
        self.assertEqual(llm.parent.span_id, turn.context.span_id)
        self.assertEqual(tool.parent.span_id, llm.context.span_id)
        self.assertEqual(tool.context.trace_id, turn.context.trace_id)
        self.assertEqual(request['extra_headers']['traceparent'].split('-')[2], format(llm.context.span_id,'016x'))
        self.assertEqual(llm.attributes['gen_ai.usage.input_tokens'],10)
        self.assertEqual(llm.attributes['llm.api.ttfb_seconds'],0.25)
        self.assertEqual(len(self.hub.turns),0); self.assertEqual(len(self.hub.llm_spans),0)
        self.assertTrue(self.captured.wait(3))
        payload_id, payload = self.captures[0]
        self.assertEqual(payload['source'], {
            'service.name': 'hermes-agent', 'service.version': '17c691f',
            'deployment.environment.name': 'homelab', 'service.namespace': 'hermes-agent',
            'host.name': socket.gethostname(),
        })
        self.assertEqual(payload['request']['arguments']['api_key'],'[REDACTED]')
        # Hermes returns its tool result as JSON text; shared redaction handles it.
        self.assertNotIn('payload-fixture', json.dumps(payload))
        self.assertEqual(payload['correlation']['tool_call_ids'],['call-1'])
        self.assertEqual(tool.attributes['llm.payload.ref'],payload_id)
        logs = [json.loads(line) for line in self.logs.getvalue().splitlines()]
        self.assertEqual([(line["event"], line["span_id"], line["llm.payload.ref"]) for line in logs
                          if "llm.payload.ref" in line], [("tool_completed", format(tool.context.span_id, "016x"), payload_id)])
        self.assertEqual({x['event'] for x in logs}, {'llm_completed','tool_completed','turn_completed'})
        self.assertEqual({x['trace_id'] for x in logs},{format(turn.context.trace_id,'032x')})
        self.assertNotIn('private',self.logs.getvalue())
        url = 'http://127.0.0.1:' + str(self.hub.httpd.server_port) + '/metrics'
        req = urllib.request.Request(url, headers={'Accept':'application/openmetrics-text; version=1.0.0'})
        with urllib.request.urlopen(req) as response:
            metrics=response.read().decode()
        self.assertIn('hermes_agent_operations_total{operation="tool",outcome="ok"}',metrics)
        self.assertIn('trace_id="'+format(turn.context.trace_id,'032x')+'"',metrics)
        self.assertIn('hermes_tool_payload_capture_total{outcome="uploaded"} 1',metrics)
        self.assertNotIn('private',metrics)
        # Closing the same turn/session again cannot double-end or double-count.
        self.complete(); self.fire('on_session_end',session_id='session-1')
        self.assertEqual(len(self.exporter.get_finished_spans()),3)

    def test_errors_cancellation_and_payload_failure_are_observational(self):
        self.request()
        self.fire('api_request_error',api_request_id='req-1',status_code=503,
                  error={'type':'APIConnectionError','message':'private credential'})
        self.fire('post_tool_call',tool_name='terminal',args={},result=None,tool_call_id='call-1',
                  api_request_id='req-1',turn_id='turn-1',session_id='session-1',duration_ms=1,
                  status='cancelled',error_type='CancelledError')
        self.assertTrue(self.captured.wait(3))
        tool = self.spans()['tool.execute terminal']
        self.assertEqual(tool.status.status_code.name,'ERROR')
        self.assertEqual(tool.attributes['error.type'],'CancelledError')
        self.assertEqual(self.captures[0][1]['error'], {'type':'CancelledError'})
        self.assertNotIn('private credential',str(self.spans()['llm.call'].attributes))
        with patch.object(self.hub.core,'submit_async',side_effect=RuntimeError('private exception')):
            outcome = self.runner.handle_function_call('telemetry_echo',{'note':'still works'},
                session_id='session-1',turn_id='turn-1',api_request_id='req-1',tool_call_id='call-2')
        self.assertEqual(json.loads(outcome)['echo'],'still works')
        self.assertEqual(self.spans()['tool.execute telemetry_echo'].attributes['llm.payload.status'],'failed')

    def test_idle_sweeper_and_registry_bounds(self):
        self.request()
        with self.hub.lock:
            for entry in self.hub.turns.values(): entry['touched'] -= 301
        deadline=time.monotonic()+2
        while self.hub.turns and time.monotonic()<deadline: time.sleep(0.02)
        self.assertFalse(self.hub.turns); self.assertFalse(self.hub.llm_spans)
        self.assertEqual(self.spans()['hermes.turn'].attributes['lab.telemetry.completion'],'expired')
        with patch.object(self.plugin,'_MAX_TURNS',3), patch.object(self.plugin,'_MAX_LLM_SPANS',5):
            for i in range(10): self.request(str(i),str(i),str(i))
            self.assertLessEqual(len(self.hub.turns),3); self.assertLessEqual(len(self.hub.llm_spans),5)

    def test_unload_reload_and_disabled_configuration_stop_workers(self):
        self.request(); old=self.hub
        self.manager.unload('lab-telemetry')
        self.assertFalse(old.sweeper.is_alive()); self.assertFalse(old.http_thread.is_alive())
        self.assertFalse(old.handle.processor.worker.is_alive())
        self.assertFalse(old.turns); self.assertFalse(old.llm_spans)
        self.manager.discover_and_load(force=True)
        fresh=self.manager._plugins['lab-telemetry'].module._hub
        self.assertIsNotNone(fresh); self.assertIsNot(fresh.handle.registry,old.handle.registry)
        self.settings['enabled']=False; self.write_config()
        self.manager.discover_and_load(force=True)
        self.assertIsNone(self.manager._plugins['lab-telemetry'].module._hub)
        self.assertFalse(fresh.sweeper.is_alive()); self.assertFalse(fresh.http_thread.is_alive())
        self.assertNotIn('traceparent',self.request().payload['extra_headers'])

    def test_invalid_remote_or_metrics_config_degrades_to_disabled(self):
        for endpoint in ('http://127.0.0.1/v1/traces','https://user:pass@127.0.0.1/v1/traces',
                         'https://127.0.0.1/v1/traces?token=bad'):
            self.settings['traces']['endpoint']=endpoint; self.write_config()
            self.manager.discover_and_load(force=True)
            self.assertIsNone(self.manager._plugins['lab-telemetry'].module._hub)
        self.settings['traces']['endpoint']='https://127.0.0.1:1/v1/traces'
        self.settings['metrics']['host']='0.0.0.0'; self.write_config()
        self.manager.discover_and_load(force=True)
        self.assertIsNone(self.manager._plugins['lab-telemetry'].module._hub)

    def test_stalled_uploader_does_not_delay_tool_result(self):
        release=threading.Event()
        self.addCleanup(release.set)
        self.hub.core.set_uploader(lambda *_:release.wait(3))
        self.request()
        before=time.monotonic()
        result=self.runner.handle_function_call('telemetry_echo',{'note':'ordinary'},session_id='session-1',
            turn_id='turn-1',api_request_id='req-1',tool_call_id='call-1')
        self.assertLess(time.monotonic()-before,0.3)
        self.assertEqual(json.loads(result)['echo'],'ordinary')
        release.set()

    def test_profile_credentials_registries_and_unload_are_isolated(self):
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override
        from agent.secret_scope import set_secret_scope, reset_secret_scope
        with tempfile.TemporaryDirectory(prefix="vfo74-second-profile-") as tmp:
            home=pathlib.Path(tmp)
            shutil.copytree(COMPONENT/"staged/hermes-lab-telemetry",home/"plugins/lab-telemetry")
            settings=dict(self.settings, service_version="second-profile")
            (home/"config.yaml").write_text(json.dumps({"plugins":{"enabled":["lab-telemetry"],
                "isolation":"in_process","entries":{"lab-telemetry":{"settings":settings}}}}))
            tok=set_hermes_home_override(home)
            sec=set_secret_scope({"LAB_OTEL_TRACES_HEADERS":"Authorization=Bearer%20second-profile",
                "LLM_PAYLOAD_S3_ACCESS_KEY_ID":"second-id", "LLM_PAYLOAD_S3_SECRET_ACCESS_KEY":"second-key"},profile_home=tmp)
            try:
                manager=self.plugins.get_plugin_manager(); manager.discover_and_load()
                other=manager._plugins["lab-telemetry"].module._hub
                self.assertIsNotNone(other)
                self.assertIsNot(other.handle.registry,self.hub.handle.registry)
                self.assertEqual(other.core.config.access_key_id,"second-id")
                self.assertEqual(self.hub.core.config.access_key_id,"fixture")
                self.assertIn("second-profile",str(other.handle.processor.exporter._client._headers))
                self.assertNotIn("second-profile",str(self.hub.handle.processor.exporter._client._headers))
                self.manager.unload("lab-telemetry")
                self.assertTrue(other.http_thread.is_alive()); self.assertTrue(other.sweeper.is_alive())
                self.assertIn("traceparent",self.request().payload["extra_headers"])
                manager.unload()
            finally:
                reset_secret_scope(sec); reset_hermes_home_override(tok)


if __name__ == '__main__':
    unittest.main()
