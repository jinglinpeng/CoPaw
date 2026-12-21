"""Run the native desktop benchmark with a real host, real webview and loopback mock model."""
from contextlib import suppress
import psutil
import platform
import re
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time

import httpx

sys.path.insert(0, str(Path.cwd()))
from tests.integration.helpers import MockLLMHandler, register_mock_provider

ROOT = Path(os.environ['RUNNER_TEMP']) / 'qp-probe'
ROOT.mkdir(exist_ok=True)
HOME = ROOT / 'profile'
WORK = HOME / '.qwenpaw'
RUNTIME = WORK / 'runtime/shared/runtime.json'
OUT = Path.cwd() / 'native-results'
OUT.mkdir(exist_ok=True)
PHASE="test"
PROMPT = 'Hi DesktopPing'
JS = Path('benchmark/native_window.js').read_text(encoding='utf-8')
JS=JS.replace('},45000);','},78000);')
FIX = ROOT / 'saved'
TRACE = ROOT / 'trace'
TRACE.mkdir(exist_ok=True)
NATIVE = ROOT / 'native.tsv'
EVENTS = ROOT / 'events.jsonl'
PLATFORM = platform.system()
ENV = {
    **os.environ,
    'HOME': str(HOME),
    'XDG_DATA_HOME': str(HOME / '.local/share'),
    'XDG_CONFIG_HOME': str(HOME / '.config'),
    'XDG_CACHE_HOME': str(HOME / '.cache'),
    'QWENPAW_WORKING_DIR': str(WORK),
    'QWENPAW_SECRET_DIR': str(HOME / '.qwenpaw.secret'),
    'QWENPAW_DEPENDENCY_STATE_DIR': str(HOME / 'dependency'),
    'QWENPAW_BACKUP_DIR': str(HOME / 'backup'),
    'QWENPAW_TELEMETRY_DISABLED': 'true',
    'QWENPAW_AUTH_ENABLED': 'false',
    'QP_TEST_WINDOW': '1',
    'WEBVIEW2_USER_DATA_FOLDER':str(ROOT / 'webview2'),
    'WEBKIT_DISABLE_COMPOSITING_MODE': '1',
    'WEBKIT_DISABLE_DMABUF_RENDERER': '1',
    'NO_PROXY': 'localhost,127.0.0.1',
}
def ms():
    return time.time_ns() // 1000000

class Model(MockLLMHandler):
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin','*')
        self.send_header('Access-Control-Allow-Methods','POST,OPTIONS')
        self.send_header('Access-Control-Allow-Headers','content-type')
        self.send_header('Access-Control-Allow-Private-Network','true')
        self.end_headers()

    def do_POST(self):
        if self.path!=self.server.sink:
            return super().do_POST()
        size=int(self.headers.get('Content-Length',0))
        if size>500000 or size<1:
            self.send_error(400)
            return
        payload=json.loads(self.rfile.read(size))
        if payload.get('id')!=self.server.active:
            self.send_error(409)
            return
        with EVENTS.open('a',encoding='utf-8') as f:
            print(json.dumps(payload),file=f)
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin','*')
        self.send_header('Content-Length','2')
        self.end_headers()
        self.wfile.write(b'ok')

    def _read_body(self):
        now = ms()
        body = super()._read_body()
        msgs = json.dumps(body.get('messages', []))
        self.dialog = PROMPT in msgs and 'You generate short titles for chat sessions' not in msgs
        if self.dialog:
            self.server.requests.append(now)
            if PHASE=='skill-check':
                self.dialog_round=len(self.server.requests)
                tools={t.get('function',{}).get('name') for t in body.get('tools',[])}
                result=json.dumps([m.get('content') for m in body.get('messages',[]) if m.get('role')=='tool'])
                flags=dict(viewerTool='Skill' in tools,listed='qpviewprobe' in msgs,
                    preloaded=self.server.preload_marker in msgs,bodyInRequest=self.server.viewer_marker in msgs,
                    fromTool=self.server.viewer_marker in result,extras=len(set(re.findall(r'qpfixture[0-9]{2}',msgs))),
                    filtered=not any(k in msgs for k in ['qpdisabledprobe','qpchannelprobe','qpmissingprobe','DisabledQpMarker','OtherChannelQpMarker','MissingQpMarker']))
                print('MODEL_CHECK',self.server.active,self.dialog_round,json.dumps(flags),flush=True)
                self.server.flags.append(flags)
        return body

    def _stream_text(self, text):
        if PHASE=='skill-check' and self.dialog and self.dialog_round==1:
            return self._stream_tool_call()
        super()._stream_text(self.server.reply if self.dialog else "Desktop Test")

class TestServer(ThreadingHTTPServer):
    allow_reuse_address = True
port_file = ROOT/'model-port'
model = TestServer(('127.0.0.1', int(port_file.read_text()) if port_file.exists() else 0), Model)
port_file.write_text(str(model.server_port))
model.requests,model.reply,model.delay = [],'Generic',0
threading.Thread(target=model.serve_forever, daemon=True).start()

def runtime():
    return json.loads(RUNTIME.read_text())

def base():
    return 'http://127.0.0.1:' + str(runtime()['port'])

class Api:
    def api_request(self, method, path, **kwargs):
        r = httpx.request(method, base()+path, trust_env=False, **kwargs)
        r.raise_for_status()
        return r

def ensure_ready():
    for _ in range(450):
        try:
            if httpx.get(base()+'/api/healthz', trust_env=False).status_code == 200:
                return
        except (httpx.HTTPError, FileNotFoundError):
            pass
        time.sleep(0.2)
    raise RuntimeError('host not healthy')

def stop():
    for _ in range(60):
        r = httpx.post(base()+'/api/runtime/shutdown', trust_env=False,
                       headers={'X-QwenPaw-Control-Token': runtime()['token']})
        if r.status_code == 200:
            break
        assert r.status_code == 409, r.status_code
        time.sleep(0.25)
    else:
        raise RuntimeError('window did not detach')
    for _ in range(600):
        if not RUNTIME.exists():
            break
        time.sleep(.1)
    else:
        raise RuntimeError('runtime did not stop')
    if supervisor:
        try:
            proc=psutil.Process(supervisor)
            for _ in range(150):
                if not proc.is_running() or proc.status()==psutil.STATUS_ZOMBIE:
                    break
                time.sleep(.1)
            else:
                raise RuntimeError('supervisor still running')
        except psutil.NoSuchProcess:
            pass
    time.sleep(.15)

def read_lines(path):
    if not path.exists():
        return []
    return path.read_text(encoding='utf-8',errors='replace').splitlines()

def native():
    items = {}
    for line in read_lines(NATIVE):
        pid, stamp, key = line.split("\t")
        items[key] = int(pid), int(stamp)
    return items

def save(data):
    with (OUT/'samples.jsonl').open('a',encoding='utf-8') as f:
        print(json.dumps(data),file=f)

def tail():
    for p in (NATIVE,EVENTS,ROOT/'driver.log', RUNTIME.with_name('launcher.log'), WORK/'desktop.log'):
        lines=read_lines(p)
        print(p.name,'lines',len(lines))
        for line in lines[-20:]:
            if not re.search('token|secret|password|api_key|authorization|bearer|cookie|key=',line,re.I):
                print(line[:285])

def restore(source=FIX):
    assert not RUNTIME.exists()
    if HOME.exists():
        for i in range(10):
            try:
                shutil.rmtree(HOME)
                break
            except PermissionError:
                if i==9:raise
                time.sleep(.5)
    if source.exists():
        shutil.copytree(source,HOME,symlinks=True)
    else:
        HOME.mkdir()
    assert not RUNTIME.exists()

def event_data():
    items=[]
    for line in read_lines(EVENTS):
        try:
            items.append(json.loads(line))
        except ValueError: pass
    return items


def marks():
    rows=[]
    for line in read_lines(TRACE/'backend.tsv'):
        if line.count('\t')==2:
            pid,stamp,key=line.split('\t')
            rows.append((int(pid),int(stamp),key))
    return rows

def capacity(stop_event,peak,start):
    # Watch the sidecar, without attaching a debugger to the app or the WebView.
    pid=None
    while not stop_event.wait(.10):
        with suppress(psutil.Error,ValueError,OSError):
            if pid is None:
                pid=next((p for p,_,k in marks() if k=='package'),None)
                if pid is None: continue
                process=psutil.Process(pid)
            mem=process.memory_info()
            cpu=process.cpu_times()
            peak.append([ms()-start,round(mem.rss/1048576,2),pid,round((cpu.system+cpu.user)*1000)])

def switch(version):
    global APP
    assert not RUNTIME.exists()
    if PLATFORM=='Linux':
        link=ROOT/'next'
        link.symlink_to('/opt/qwen-'+version, target_is_directory=True)
        os.replace(link,ROOT/'current')
    APP=Path(os.environ['APP_'+version.upper()]).resolve()
    assert APP.is_file() and version in str(APP),APP
    print('SELECTED',version,APP,flush=True)

def early_market(key, start):
    # Only test the explicitly configured local host, with a mismatched
    # domain so the registered provider refuses the URL before any download.
    deadline=time.monotonic()+65
    while time.monotonic()<deadline:
        try:
            origin=base()
            break
        except (OSError, ValueError, KeyError): time.sleep(.025)
    else: raise RuntimeError("runtime not published")
    body=dict(bundle_url='https://example.invalid/skill',provider_key='qwenpaw')
    method,path,payload={
        'providers':('GET','/api/market/providers',None),
        'search':('POST','/api/market/search',dict(query='probe',provider_pages={'qp-cold-invalid':1,'qwenpaw':1})),
        'install':('POST','/api/agents/default/skills/hub/install/start',body),
        'pool':('POST','/api/skills/pool/import',body),
    }[key]
    with httpx.Client(base_url=origin,trust_env=False,timeout=60) as client:
        while True:
            try:
                sent=ms()-start
                r=client.request(method,path,json=payload)
                end=ms()-start
                break
            except httpx.ConnectError:
                if time.monotonic()>=deadline: raise
                time.sleep(.04)
        valid=False
        if key=='providers':
            valid=r.status_code==200 and sorted(row['key'] for row in r.json())==['aliyun','clawhub','modelscope','qwenpaw']
        if key=='search':
            valid=r.status_code==400 and 'qp-cold-invalid' in r.text and 'qwenpaw' not in r.text
        expected="URL does not belong to Hub 'qwenpaw'"
        if key=='pool':
            valid=r.status_code==400 and expected in r.text
        if key=='install' and r.status_code==200:
            for _ in range(100):
                result=client.get('/api/agents/default/skills/hub/install/status/'+r.json()['task_id']).json()
                if result['status'] not in ('pending','importing'): break
                time.sleep(.04)
            valid=result['status']=='failed' and expected in str(result.get('error',''))
        extra={}
        if key=='providers' and valid:
            agents=client.get('/api/healthz').json().get('agents_loaded', [])
            extra=dict(loaded=len(agents),customLoaded=len(set(agents)&CUSTOM))
        return dict(key=key,sent=sent,end=end,wait=end-sent,status=r.status_code,valid=valid,**extra)

supervisor = None

def window(label, variant, mode, *, prime=False, profile=False, history=None):
    global supervisor
    print('Opening',label,flush=True)
    previous = runtime()['instance'] if RUNTIME.exists() else None
    if not previous:
        supervisor=None
        for p in TRACE.glob('*.tsv'):
            p.unlink()
    for p in (EVENTS,NATIVE):
        p.unlink(missing_ok=True)
    model.requests=[]
    model.reply=history['reply'] if history else 'DesktopAck'+secrets.token_hex(4)
    cfg={'id':label,'init':prime,'prompt':PROMPT,'reply':model.reply,
         'profile':profile,'next':False,'history':bool(history),'path':history['path'] if history else None,
         'input':'.qwenpaw-sender [role="textbox"][contenteditable="true"], textarea.qwenpaw-sender-input',
         'button':'button.qwenpaw-sender-actions-btn.qwenpaw-btn-primary'}
    cfg['marketOnly']=mode=='providers'
    cfg['pause']=1000 if mode=='pause' else 0
    model.sink='/probe-'+secrets.token_hex(16)
    model.active=label
    cfg['sink']=f'http://127.0.0.1:{model.server_port}'+model.sink
    (ROOT/'window.js').write_text(JS.replace('__QP_CONFIG__',json.dumps(cfg)),encoding='utf-8')
    env={**ENV,'QP_TRACE_DIR':str(TRACE)}
    sampler=threading.Event()
    peak=[]
    record=None
    with (ROOT/'driver.log').open('w',encoding='utf-8') as logfile:
        start=ms()
        proc=subprocess.Popen([str(APP)],cwd=APP.parent,env=env,stdout=logfile,stderr=logfile)
        launched=ms()-start
        if label.startswith("race-"):
            from concurrent.futures import ThreadPoolExecutor
            executor=ThreadPoolExecutor(4)
            probes=[executor.submit(early_market,key,start) for key in ('providers','search','install','pool')]
        if not previous:
            threading.Thread(target=capacity,args=(sampler,peak,start),daemon=True).start()
        try:
            until=time.monotonic()+95
            while time.monotonic()<until:
                for item in event_data():
                    if item.get('complete') and item['id']==label:
                        record=item
                if record or proc.poll() is not None:
                    break
                time.sleep(.08)
            if not record or record.get('error'):
                raise RuntimeError(f"window failed: {proc.poll()}, {record and record.get('error')}")
            r=runtime()
            assert r['port']==record['port']
            if previous:
                assert r['instance']==previous, 'host silently replaced'
            n=native()
            if not previous:
                assert 'spawnBackend' in n,n
                supervisor=n['spawnBackend'][0]
            else:
                assert 'spawnBackend' not in n
            t={k:int(v-start) for k,v in record['times'].items()}
            t.update({k:ts-start for k,(_,ts) in n.items()})
            t['launchReturn']=launched
            with suppress(psutil.Error, OSError):
                t['windowBorn']=round(psutil.Process(proc.pid).create_time()*1000)-start
            if not previous:
                t['published']=RUNTIME.stat().st_mtime_ns//1000000-start
            reqs = [[a,b,c-start]+([end[0]-start,end[1]] if end else []) for a,b,c,*end in record['requests']]
            if not prime and not history:
                assert len(model.requests)==(2 if PHASE=="skill-check" else 1),model.requests
                t['model']=model.requests[0]-start
                assert 0<=t['input']<=t['send']<=t['model']+20 and t['model']<=t['reply']+20,t
                for key,method,end in [('chatMake','POST','/chats'),('post','POST','/console/chat'),('auth','GET','/auth/status'),('thinking','GET','/thinking')]:
                    found=next((r for r in reqs if r[0].rstrip('/').endswith(end) and r[1]==method),None)
                    if found:
                        t[key]=found[2]
                        if len(found)==5:t[key+'Headers']=found[3]
                t.update(sendModel=t['model']-t['send'],sendReply=t['reply']-t['send'],
                         modelReply=t['reply']-t['model'],hostInput=t['input']-t['connected'])
                assert 'post' in t and 'chatMakeHeaders' in t,reqs
                if 'post' in t:t.update(sendPost=t['post']-t['send'],postModel=t['model']-t['post'])
            if history:assert not model.requests
            if not prime and not history:
                t['probeStart']=ms()-start
                t['firstCount']=0
                t['extrasStatus']=t['marketCode']=0
                try:
                    api=Api()
                    catalog=api.api_request("GET","/api/market/providers",timeout=42)
                    t['probeEnd']=ms()-start
                    keys=sorted(k["key"] for k in catalog.json())
                    t['firstCount']=len(keys)
                    t['marketCode']=int(keys==["aliyun","clawhub","modelscope","qwenpaw"])
                    t['marketWait']=t['probeEnd']-t['probeStart']
                    t['untilMarket']=t['probeEnd']
                    assert t['marketCode'],keys
                    again=api.api_request("GET","/api/market/providers",timeout=30)
                    t['marketAgain']=ms()-start-t['probeEnd']
                    assert again.json()==catalog.json()
                    if mode=='warmup':
                        for path in ("/api/envs/catalog","/api/tools","/api/agents/default/tools","/api/backups"):
                            assert api.api_request("GET",path,timeout=30).status_code==200
                        assert httpx.post(base()+'/api/envs/catalog',trust_env=False,timeout=30).status_code==405
                        assert httpx.get(base()+'/api/qp-probe-not-found',trust_env=False,timeout=30).status_code==404
                except Exception as exc:
                    print('MARKET_ERROR',label,type(exc).__name__,str(exc)[:150],flush=True)
                    raise
            if label.startswith("race-"):
                t["race"]=[f.result(timeout=80) for f in probes]
                executor.shutdown()
            sampler.set()
            proc.wait(timeout=15)
            if not previous:
                data=marks()
                pid=next((p for p,_,key in data if key=='publish'),None)
                stamps={key:v-start for p,v,key in data if p==pid}
                t.update(stamps)
                if variant=='pr' and 'market' in t:
                    assert 'earlyMarket' not in t and t['market']>=t['agents']-5,t
                if mode=='providers':
                    assert not model.requests and 'spawnBackend' in t
                    assert t['input']<=t['listStart']<=t['listEnd']
                    assert t['market']<=t['listEnd']+5
                    t['listWait']=t['listEnd']-t['listStart']
                    assert t['listWait']<30000
                    if variant=='pr':
                        print('MARKET_PATH',label,'phase2',flush=True)

                if not prime and not history:
                    assert {'package','publish','agents','market','phaseOne','appImport'}<=set(stamps), data
                rss=[m for when,m,p,_ in peak if p==pid and when<=t.get('reply',10**8)]
                t['maxSidecarMiB']=max(rss,default=0)
                if 'publish' in t and 'package' in t:
                    t['imports']=t['publish']-t['package']
            if not prime and not history:
                t["startupOverlap"]=max(0,t.get('agents',0)-t.get('chatMake',t['send']))
                if 'chatMakeHeaders' in t and 'post' in t:
                    t['createWait']=t['chatMakeHeaders']-t['chatMake']
                    t['afterCreate']=t['post']-t['chatMakeHeaders']
            sample={'label':label,'platform':PLATFORM,'mode':mode,'variant':variant,'times':t,'network':reqs,
                    'requests':len(model.requests),'longtasks':record['long'],'resources':record['resources'],
                    'scripts':record['scripts'],'tours':record['tourCount'],'usage':peak}
            save(sample)
            print("ROW",json.dumps([label,t],separators=(',',':')),flush=True)
            return t,{'reply':model.reply,'path':record.get('chatPath')}
        except Exception:
            tail()
            raise
        finally:
            sampler.set()
            if proc.poll() is None:
                proc.terminate()
                with suppress(subprocess.TimeoutExpired):proc.wait(5)


def setup():
    restore()
    window('setup','main','setup',prime=True,profile=True)
    ensure_ready()
    register_mock_provider(Api(),f'http://127.0.0.1:{model.server_port}/v1')
    (WORK/'workspaces/default/BOOTSTRAP.md').unlink(missing_ok=True)
    time.sleep(.5)
    stop()
    shutil.copytree(HOME,FIX,symlinks=True,ignore=shutil.ignore_patterns('Singleton*','*.sock','*.socket','*.lock-wal'))


def trial(v,i,kind):
    label=f"{kind}-{i}-{v}"
    switch(v)
    restore(SAVED if kind=='history' else FIX)
    try:
        if kind=='warm':
            window("prime-"+label,v,'prime',prime=True)
            ensure_ready()
            Api().api_request('GET','/api/market/providers',timeout=50)
            time.sleep(1)
        t,chat=window(label,v,kind,history=saved if kind=='history' else None)
        if kind=='pause':assert t['filled']-t['input']>=990
        if kind=='race':
            assert all(x['valid'] and x['end']>=t['market']-5 for x in t['race']),t['race']
        if kind=='warmup' and v=='main':
            if not chat.get('path') or chat['path']=='/chat/new':
                chats=Api().api_request('GET','/api/chats',timeout=30).json()
                assert len(chats)==1
                chat['path']='/chat/'+chats[0]['id']
            assert chat['path'].startswith('/chat/')
            saved.update(chat)
            time.sleep(.6)
    finally:
        if RUNTIME.exists():stop()
    if kind=='warmup' and v=='main':
        shutil.copytree(HOME,SAVED,symlinks=True,ignore=shutil.ignore_patterns('Singleton*','*.sock','*.socket','*.lock-wal'))

def pair(kind, count):
    for i in range(1,count+1):
        for v in (['main','pr'] if i%2 else ['pr','main']):
            trial(v,i,kind)

# Build an independent, fully initialized snapshot through the real API.
CUSTOM = {'verifyagent%d'%n for n in range(6)}
MULTI = ROOT/'six-custom-agents'
def health():
    return set(Api().api_request("GET","/api/healthz",timeout=20).json()['agents_loaded'])
def await_all_agents():
    limit=time.monotonic()+60
    while time.monotonic() < limit:
        agents=health()
        if CUSTOM <= agents:return len(agents)
        time.sleep(.20)
    raise AssertionError(('missing agents',CUSTOM-agents))

def setup_multi():
    switch('pr')
    restore()
    try:
        window('add-agents','pr','setup',prime=True)
        ensure_ready()
        api=Api()
        api.api_request('GET','/api/market/providers',timeout=30)
        for uid in sorted(CUSTOM):
            r=api.api_request('POST','/api/agents',json={'id':uid,'name':uid,'language':'en','skill_names':[]},timeout=40)
            assert r.json()['id']==uid and r.json()['enabled']
        print('AGENTS_LOADED',await_all_agents(),flush=True)
    finally:
        if RUNTIME.exists():stop()
    shutil.copytree(HOME,MULTI,symlinks=True,ignore=shutil.ignore_patterns('Singleton*','*.sock','*.socket','*.lock-wal'))

def multi_pair():
    setup_multi()
    for i in range(1,4):
        for v in (['prev','pr'] if i%2 else ['pr','prev']):
            switch(v)
            restore(MULTI)
            try:
                label=f'race-multi-{i}-{v}'
                t,_=window(label,v,'multi')
                assert all(x['valid'] and x['end']>=t['market']-5 for x in t['race']),t['race']
                print('AGENT_CHECK',label,await_all_agents(),flush=True)
            finally:
                if RUNTIME.exists():stop()


saved={}
SAVED=ROOT/'saved-conversation'
print("RUNNER",PLATFORM,platform.machine(),os.cpu_count(),flush=True)
switch("main")
setup()
pair("warmup",1)
pair("now",10)
pair("pause",4)
pair("history",4)
pair("warm",2)
trial("pr",1,"race")
trial("prev",1,"prevwarmup")
for ix in range(1,9):
    for version in (['prev','pr'] if ix%2 else ['pr','prev']):
        trial(version,ix,'review')
multi_pair()
def measure(v,i,tag,fixture):
    switch(v)
    restore(fixture)
    try:
        window(f'{tag}-{i}-{v}', v, 'providers', prime=True)
        if fixture == MULTI:
            print('AGENT_CHECK',tag,i,v,await_all_agents(),flush=True)
    finally:
        if RUNTIME.exists():stop()
for i in range(1,5):
    for tag,fixture in ([('default',FIX),('multi',MULTI)] if i % 2 else [('multi',MULTI),('default',FIX)]):
        for v in (['prev','pr'] if i%2 else ['pr','prev']):
            measure(v,i,tag,fixture)

PHASE="skill-check"
if PHASE=='skill-check':
    stock=['qwenpaw-hub','aliyun-hub','modelscope-hub','clawhub-hub']
    PROMPT='DesktopPing Read the local qpviewprobe skill to get its reference.'
    model.tool_call_name='Skill'
    model.tool_call_arguments=json.dumps({'skill':'qpviewprobe'})
    def check_skills(i,v,extra):
        switch(v)
        label=f'skills-{i}-{v}-{extra}'
        restore()
        plugins=WORK/'plugins'
        seeded=json.loads((plugins/'.hub-defaults.json').read_text(encoding='utf-8'))
        assert set(stock)<=set(seeded)
        for name in stock:
            root=plugins/name
            assert not root.is_symlink()
            assert json.loads((root/'plugin.json').read_text(encoding='utf-8'))['type']=='hub'
        ws=WORK/'workspaces/default'
        path=ws/'skill.json'
        record=json.loads(path.read_text(encoding='utf-8')) if path.exists() else dict(schema_version='workspace-skill-manifest.v1',version=0,skills={})
        model.preload_marker='Preload'+secrets.token_hex(8)
        model.viewer_marker='Viewer'+secrets.token_hex(8)
        model.flags=[]
        def add(name,body,enabled=True,channel='console',preload=False,req=''):
            dest=ws/'skills'/name
            dest.mkdir(parents=True,exist_ok=False)
            (dest/'SKILL.md').write_text(f'---\nname: {name}\ndescription: Local reference for {name}\n{req}---\nLocal reference {body}\n',encoding='utf-8')
            record['skills'][name]=dict(enabled=enabled,channels=[channel],source='customized',preload=preload)
        add('qpviewprobe',model.viewer_marker)
        add('qppreloadprobe',model.preload_marker,preload=True)
        add('qpdisabledprobe','DisabledQpMarker',enabled=False)
        add('qpchannelprobe','OtherChannelQpMarker',channel='telegram',preload=True)
        add('qpmissingprobe','MissingQpMarker',req='requires:\n  env: [QP_TEST_NEVER_SET_SKILL_REQUIREMENT]\n')
        for ix in range(extra):
            add('qpfixture%02d'%ix, 'Optional reference')
        path.write_text(json.dumps(record),encoding='utf-8')
        try:
            t,_=window(label,v,"skills")
            assert len(model.flags)==2,model.flags
            first,second=model.flags
            assert all(first[c] for c in ('viewerTool','listed','preloaded','filtered')),first
            assert not first['bodyInRequest'] and not first['fromTool'],first
            assert second['fromTool'] and second['filtered'],second
            assert first['extras']==extra,first
            print('SKILL_CHECK_OK',label,flush=True)
        finally:
            if RUNTIME.exists():stop()
    for v in ('main','pr'):
        check_skills(1,v,0)
model.shutdown()
model.server_close()
print("PHASE_TWO_COMPLETE",PLATFORM,flush=True)
