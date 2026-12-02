"""Official QwenPaw app and packaged collector with loopback-only fixtures."""
import argparse
from collections import Counter
from contextlib import ExitStack
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

FAKE = "AKIA" + "QWERTYUIOPASDFGH"
CASES = {"probe-text", "probe-tools", "probe-away", "probe-restart", "probe-off", "probe-failed-tool", "probe-disabled"}
PREP = """
import asyncio
import os
from pathlib import Path
from qwenpaw.app.migration import ensure_default_agent_exists
from qwenpaw.config.config import load_agent_config, save_agent_config, ModelSlotConfig
from qwenpaw.config.utils import load_config, save_config
from qwenpaw.providers.provider import ModelInfo, ProviderInfo
from qwenpaw.providers.provider_manager import ProviderManager
ensure_default_agent_exists()
p=ProviderManager.get_instance()
provider=asyncio.run(p.add_custom_provider(ProviderInfo(
    id='pilot-fixture', name='Local fixture', base_url=os.environ['FIXTURE_URL'],
    api_key='local-synthetic-only', models=[ModelInfo(id='gpt-4o-mini', name='Local fixture')],
)))
assert provider.base_url.startswith('http://127.0.0.1:')
c=load_agent_config('default')
c.name='Pilot Windows Native Probe'
c.active_model=ModelSlotConfig(provider_id=provider.id,model='gpt-4o-mini')
c.running.memory_manager_backend='remelight'
c.running.max_iters=4
c.running.llm_retry_enabled=False
save_agent_config('default',c)
save_config(load_config())
w=Path(c.workspace_dir)
(w/'one.txt').write_text('LOCAL_WITNESS_ONE',encoding='utf-8')
(w/'two.txt').write_text('LOCAL_WITNESS_TWO',encoding='utf-8')
Path(os.environ['FIXTURE_ROOT_FILE']).write_text(str(w),encoding='utf-8')
"""

def jsonrows(d):
    return [json.loads(l) for p in d.glob('*.jsonl') for l in p.read_bytes().splitlines(keepends=True) if l.endswith(b'\n')]

def stamp_sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def send_body(handler, body, mime="application/json", code=200):
    handler.send_response(code)
    handler.send_header("Content-Type", mime)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)

class Quiet(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

def start_test(a):
    root = a.root.resolve()
    package = a.package.resolve()
    data, work, secret = root/'pilot-data', root/'QwenPaw 工作区', root/'qwen-secret'
    for d in (data, work, secret):
        d.mkdir(parents=True, exist_ok=False)
    raw, normalized, debug = (data/'logs'/p for p in ('qwenpaw','output','otlp-debug'))
    observations = []
    received = []
    otlp_counts = Counter()
    result = {"side": a.side, "fchmod": hasattr(os, 'fchmod'), "http": []}
    children = []

    class Fixture(Quiet):
        def do_GET(self):
            send_body(self, json.dumps({"object":"list","data":[{"id":"gpt-4o-mini","object":"model"}]}).encode())

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if not self.path.endswith('/chat/completions'):
                send_body(self, b'{"error":{"message":"unsupported fixture route"}}', code=400)
                return
            messages = payload.get('messages', [])
            users = [i for i, m in enumerate(messages) if m.get('role') == 'user']
            user = users[-1] if users else 0
            prompt = json.dumps(messages[user], ensure_ascii=False) if messages else ''
            case = next((c for c in sorted(CASES) if c in prompt), 'other')
            since_user = messages[user+1:]
            tools_returned = any(m.get('role') == 'tool' for m in since_user)
            parallel = []
            if case in ('probe-tools','probe-failed-tool','probe-off') and not tools_returned:
                defs = [d.get('function',{}) for d in payload.get('tools', [])]
                tool = next((x for x in defs if x.get('name') == 'read_file'), None)
                tool = tool or next((x for x in defs if x.get('name') == 'read'), None)
                if not tool:
                    observations.append({"case":case,"tool_available":False})
                    send_body(self, b'{"error":{"message":"native file tool is missing"}}', code=400)
                    return
                props = tool.get('parameters',{}).get('properties',{})
                file_arg = next((k for k in ('file_path','path','filename') if k in props), 'file_path')
                dir_path = Path((root/'workspace.txt').read_text(encoding='utf-8'))
                files = ['one.txt','two.txt'] if case=='probe-tools' else ['missing.txt'] if case=='probe-failed-tool' else ['one.txt']
                parallel = [{"index":n,"id":"call_"+uuid.uuid4().hex[:12],"type":"function","function":{
                    "name":tool['name'],"arguments":json.dumps({file_arg:str(dir_path/name)},ensure_ascii=False)
                }} for n,name in enumerate(files)]
            content = 'WINDOWS_OK_'+case
            if case in ('probe-tools','probe-off') and tools_returned:
                values = json.dumps(since_user)
                observations.append({"case":case,"file_one_seen":'LOCAL_WITNESS_ONE' in values,
                                     "file_two_seen":'LOCAL_WITNESS_TWO' in values})
            if case == 'probe-restart':
                observations.append({"case":case,"prior_text_in_history":'WINDOWS_OK_probe-text' in json.dumps(messages[:user])})
            if case == 'probe-text':
                content += ' ' + FAKE
            observations.append({"case":case,"tool_count":len(parallel),"tools_returned":tools_returned})
            req_id = "chatcmpl-"+uuid.uuid4().hex
            common = {"id":req_id,"created":int(time.time()),"model":payload.get('model','gpt-4o-mini')}
            usage = {"prompt_tokens":37,"completion_tokens":8,"total_tokens":45}
            reason = "tool_calls" if parallel else "stop"
            if payload.get('stream'):
                def chunk(delta=None, finish=None, counts=False):
                    return b'data: '+json.dumps({**common,"object":"chat.completion.chunk",
                        "choices":[] if counts else [{"index":0,"delta":delta or {},"finish_reason":finish}],
                        **({"usage":usage} if counts else {})}).encode()+b'\n\n'
                reply = chunk({"role":"assistant"}) + chunk({"tool_calls":parallel} if parallel else {"content":content})
                reply += chunk(None,reason) + chunk(counts=True) + b'data: [DONE]\n\n'
                send_body(self, reply, 'text/event-stream')
            else:
                msg = {"role":"assistant","content":None if parallel else content}
                if parallel:
                    msg["tool_calls"] = [{k:v for k,v in row.items() if k!='index'} for row in parallel]
                send_body(self,json.dumps({**common,"object":"chat.completion","usage":usage,
                    "choices":[{"index":0,"message":msg,"finish_reason":reason}]}).encode())

    class Receiver(Quiet):
        def do_POST(self):
            if self.path != '/v1/traces':
                send_body(self,b'{}',code=404)
                return
            if 'chunked' in self.headers.get('Transfer-Encoding','').lower():
                pieces = []
                while True:
                    n = int(self.rfile.readline().split(b';',1)[0].strip(),16)
                    if not n:
                        while self.rfile.readline() not in (b'\r\n',b'\n',b''):
                            pass
                        break
                    pieces.append(self.rfile.read(n))
                    assert self.rfile.read(2)==b'\r\n'
                content = b''.join(pieces)
            else:
                content = self.rfile.read(int(self.headers.get('Content-Length','0')))
            if self.headers.get('Content-Encoding')=='gzip':
                content = gzip.decompress(content)
            request = ExportTraceServiceRequest.FromString(content)
            packet = [(s.trace_id.hex(),s.span_id.hex()) for r in request.resource_spans for p in r.scope_spans for s in p.spans]
            if not packet:
                send_body(self,b'{}',code=400)
                return
            received.extend(packet)
            otlp_counts['requests'] += 1
            send_body(self,b'',mime='application/x-protobuf')

    config_path = data/'config.json'
    def update_config(bom=False):
        tmp = config_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(cfg, ensure_ascii=False), encoding='utf-8-sig' if bom else 'utf-8')
        for attempt in range(20):
            try:
                os.replace(tmp,config_path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(.05)

    def spawn(cmd, name, **kwargs):
        with (root/f'{name}.log').open('wb') as log:
            p = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, **kwargs)
        children.append(p)
        return p

    def stop(p):
        if p.poll() is None:
            if p.stdin:
                try:
                    p.stdin.write(b'stop\n')
                    p.stdin.flush()
                    p.wait(timeout=20)
                    return
                except (OSError, subprocess.TimeoutExpired):
                    pass
            p.terminate()
            p.wait(timeout=12)

    def wait_until(p, check, why, timeout=40):
        until = time.monotonic()+timeout
        while time.monotonic()<until:
            if p.poll() is not None:
                raise RuntimeError(f'{why}: process exited ({p.returncode})')
            if check():
                return
            time.sleep(.15)
        raise TimeoutError(why)

    cli = Path(sys.executable).with_name('qwenpaw.exe' if os.name=='nt' else 'qwenpaw')
    def start_app(label):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0))
            port = listener.getsockname()[1]
        if os.name=='nt':
            # Run the same Click app in this tracked Python process; no exe shim
            # process survives a test shutdown.
            app_cmd=[sys.executable,'-c','from qwenpaw.cli.main import cli;cli()', 'app']
        else:
            app_cmd=[cli,'app']
        p=spawn([*app_cmd,'--host','127.0.0.1','--port',str(port),'--log-level','info'],label)
        log=root/f'{label}.log'
        wait_until(p, lambda: b'Application startup complete.' in log.read_bytes() and
                   b"Loaded plugin 'loongsuite-pilot' successfully" in log.read_bytes(),
                   'official qwenpaw app loaded the deployed plugin',60)
        return p, f'http://127.0.0.1:{port}/api/console/chat'

    def app_call(endpoint, case, session):
        req = {'id':str(uuid.uuid4()),'session_id':session,'user_id':'pilot-windows-test',
            'stream':True,'agent_id':'default','channel':'console',
            'input':[{'role':'user','content':[{'type':'text','text':case}]}]}
        request=urllib.request.Request(endpoint,data=json.dumps(req).encode(),
            headers={'Content-Type':'application/json'},method='POST')
        with urllib.request.urlopen(request,timeout=75) as response:
            assert response.status==200
            body=response.read().decode()
        (root/f'{case}.sse').write_text(body,encoding='utf-8')
        marker = 'WINDOWS_OK_'+case
        result['http'].append({'case':case,'marker':marker in body,'session':session})
        assert marker in body, f'{case}: official app did not return the fixture response'

    def entry_count():
        return sum(x.get('attributes',{}).get('gen_ai.span.kind')=='ENTRY' for x in jsonrows(debug))

    wrapper=root/'collector.mjs'
    wrapper.write_text("import{pathToFileURL}from'node:url';const f=process.argv[2];process.argv=[process.argv[0],f];"
                        "await import(pathToFileURL(f));process.stdin.on('data',()=>process.emit('SIGTERM'));",encoding='utf-8')
    def start_collector(label):
        p=spawn([a.node,wrapper,package/'dist/index.js'],label,stdin=subprocess.PIPE)
        wait_until(p,lambda:b'Pilot started' in (root/f'{label}.log').read_bytes() or
                   (data/'logs'/'qwenpaw').is_dir(),'collector started',30)
        return p

    try:
        with ExitStack() as servers:
            fixture = servers.enter_context(ThreadingHTTPServer(('127.0.0.1',0),Fixture))
            receiver = servers.enter_context(ThreadingHTTPServer(('127.0.0.1',0),Receiver))
            for srv in (fixture,receiver):
                threading.Thread(target=srv.serve_forever,daemon=True).start()
                servers.callback(srv.shutdown)
            cfg = dict(enabled=True,dataDir=str(data),serviceName=f'pilot-qwenpaw-windows-{a.side}',
                collectLog=False,collectTrace=True,agents={'qwenpaw':{'enabled':True,'captureMessageContent':True}},
                listeners={'qwenpaw-log':{'enabled':True,'pollInterval':500}},jsonl={'enabled':True},
                otlpTrace={'debug':True,'endpoint':f'http://127.0.0.1:{receiver.server_port}/v1/traces'},
                enableStatusBarApp=False,autoUpdate={'enabled':False},dashboard={'enabled':False},
                pipeline={'enabled':False},hookWatchdog={'enabled':False},interceptor={'mode':'none'},
                mask={'mode':'all','replacementMode':'placeholder'})
            for definition in (package/'agents.d').glob('*.json'):
                agent_id=json.loads(definition.read_text(encoding='utf-8')).get('id')
                if agent_id and agent_id!='qwenpaw':
                    cfg['agents'][agent_id]={'enabled':False}
            env={k:v for k,v in os.environ.items() if not k.startswith(
                ('LOONGSUITE_PILOT_','OTEL_','QWENPAW_','LANGFUSE_','AGENT_DATA_COLLECTION_CONFIG',
                 'DASHSCOPE_API_KEY','OPENAI_API_KEY','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'))}
            env.update(QWENPAW_WORKING_DIR=str(work),QWENPAW_SECRET_DIR=str(secret),
                LOONGSUITE_PILOT_DATA_DIR=str(data),AGENT_DATA_COLLECTION_CONFIG=str(config_path),
                OTEL_METRICS_EXPORTER='none',LOONGSUITE_PYTHON_SITE_BOOTSTRAP='false',
                FIXTURE_URL=f'http://127.0.0.1:{fixture.server_port}/v1',FIXTURE_ROOT_FILE=str(root/'workspace.txt'),
                NO_PROXY='127.0.0.1,localhost',PYTHONDONTWRITEBYTECODE='1',PYTHONIOENCODING='utf-8')
            update_config()
            with (root/'prepare.log').open('wb') as log:
                subprocess.run([sys.executable,'-c',PREP],env=env,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=60)
            with (root/'deploy.log').open('wb') as log:
                subprocess.run([a.node,package/'dist/index.js','deploy','--require','qwenpaw','--json'],env=env,
                               stdout=log,stderr=subprocess.STDOUT,check=True,timeout=90)
            deployed=work/'plugins/loongsuite-pilot/plugin.py'
            result['plugin_sha256']=stamp_sha(deployed)
            assert result['plugin_sha256']==stamp_sha(package/'assets/plugins/qwenpaw/loongsuite-pilot/plugin.py')
            collector=start_collector('collector-1')
            app,endpoint=start_app('app-1')
            app_call(endpoint,'probe-text','main')
            if a.expect_broken:
                time.sleep(5)
                result['expected_red']=not jsonrows(raw) and not jsonrows(debug) and 'telemetry records dropped' in (root/'app-1.log').read_text(encoding='utf-8',errors='replace')
                assert result['expected_red'], 'baseline did not reproduce missing source telemetry'
                stop(app)
                stop(collector)
            else:
                wait_until(collector,lambda:entry_count()==1,'initial trace')
                app_call(endpoint,'probe-tools','tools')
                wait_until(collector,lambda:entry_count()==2,'parallel tools')
                app_call(endpoint,'probe-failed-tool','failure')
                wait_until(collector,lambda:entry_count()==3,'failed file tool')
                stop(collector)
                result['first_collector_exit']=collector.returncode
                old = {s['spanId'] for s in jsonrows(debug)}
                app_call(endpoint,'probe-away','main')
                wait_until(app,lambda:any(x.get('agent.qwenpaw.boundary')=='entry.end' for x in jsonrows(raw)
                                        if x.get('gen_ai.session.id')=='main' and FAKE not in json.dumps(x)) and
                                        sum(x.get('agent.qwenpaw.boundary')=='entry.end' for x in jsonrows(raw))==4,'raw while collector stopped')
                assert {s['spanId'] for s in jsonrows(debug)} == old
                collector=start_collector('collector-2')
                wait_until(collector,lambda:entry_count()==4,'collector backlog recover')
                stop(app)
                app,endpoint=start_app('app-2')
                app_call(endpoint,'probe-restart','main')
                wait_until(collector,lambda:entry_count()==5,'requested after app restart')
                cfg['agents']['qwenpaw']['captureMessageContent']=False
                update_config(bom=True)
                app_call(endpoint,'probe-off','off')
                wait_until(collector,lambda:entry_count()==6,'content-off')
                cfg['agents']['qwenpaw']['enabled']=False
                update_config(bom=True)
                app_call(endpoint,'probe-disabled','disabled')
                time.sleep(1.5)
                stop(app)
                stop(collector)
                assert all(x.get('marker') for x in result['http'])
                assert any(o.get('prior_text_in_history') for o in observations),'session history missing after restart'
                assert any(o.get('tool_count')==2 for o in observations),'actual parallel tool batch missing'
                assert any(o.get('file_one_seen') and o.get('file_two_seen') for o in observations),'native toolkit did not return both file witnesses'
                result['http_and_recovery_pass']=True

        raws, evs, spans = jsonrows(raw), jsonrows(normalized), jsonrows(debug)
        ids={(s['traceId'],s['spanId']) for s in spans}
        span_ids=Counter((s['traceId'],s['spanId']) for s in spans)
        result.update(raw=len(raws),normalized=len(evs),traces=len({s['traceId'] for s in spans}),spans=len(spans),
                      sink_unique=len(set(received)),sink_requests=otlp_counts['requests'],
                      duplicates_events=len(evs)-len({e.get('event.id') for e in evs}),duplicates_spans=sum(i-1 for i in span_ids.values()),
                      missing_at_sink=len(ids-set(received)),extra_at_sink=len(set(received)-ids),
                      duplicate_sink=len(received)-len(set(received)),orphan_spans=sum(bool(s.get('parentSpanId')) and
                             (s['traceId'],s['parentSpanId']) not in ids for s in spans))
        result['mask']={name:[json.dumps(v).count(FAKE),json.dumps(v).count('[ACCESSKEY_MASKED]')]
                               for name,v in (('raw',raws),('normalized',evs),('otlp',spans))}
        attrs={'gen_ai.input.messages','gen_ai.output.messages','gen_ai.system_instructions','gen_ai.tool.definitions',
               'gen_ai.tool.call.arguments','gen_ai.tool.call.result','error.message'}
        off=[x for x in raws if x.get('gen_ai.session.id')=='off']
        result['content_off']={'events':len(off),'leaked':sum(bool(attrs & x.keys()) for x in off)}
        result['disabled_events']=sum(x.get('gen_ai.session.id')=='disabled' for x in raws)
        result['failed_tool_spans']=sum(x.get('status',{}).get('code')==2 and
            x.get('attributes',{}).get('gen_ai.span.kind')=='TOOL' and
            x.get('attributes',{}).get('gen_ai.session.id')=='failure' for x in spans)
        result['llm_usage']=[s['attributes'].get('gen_ai.usage.input_tokens') for s in spans
                             if s['attributes'].get('gen_ai.span.kind')=='LLM']
        result['file_tool_calls']=sum(e.get('event.name')=='tool.call' for e in raws)
        if not a.expect_broken:
            assert all(result[k]==0 for k in ('duplicates_events','duplicates_spans','missing_at_sink','extra_at_sink',
                                               'duplicate_sink','orphan_spans')), 'delivery or parent reconciliation failed'
            assert result['mask']['raw'][0]>0 and result['mask']['normalized'][0]==0 and result['mask']['normalized'][1]>0
            assert result['mask']['otlp'][0]==0 and result['mask']['otlp'][1]>0
            assert result['content_off']['events'] and not result['content_off']['leaked']
            assert result['disabled_events']==0 and result['failed_tool_spans']==1
            assert result['llm_usage'] and all(v==37 for v in result['llm_usage'])
    except Exception as error:
        result['error']=f'{type(error).__name__}: {error}'
        raise
    finally:
        for child in reversed(children):
            if child.poll() is None:
                stop(child)
        (root/'observations.json').write_text(json.dumps(observations,indent=2),encoding='utf-8')
        (root/'result.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        print(json.dumps(result,ensure_ascii=True),flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--package',type=Path,required=True)
    p.add_argument('--node',type=Path,required=True)
    p.add_argument('--side',required=True)
    p.add_argument('--expect-broken',action='store_true')
    start_test(p.parse_args())
