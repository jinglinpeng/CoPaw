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
import statistics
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
TRIALS = int(os.environ.get('PAIRS', '8'))
PROMPT = 'Hi DesktopPing'
APP = Path(os.environ["PROBE_APP"]).resolve()
assert APP.is_file(), APP
JS = Path('benchmark/native_window.js').read_text(encoding='utf-8')
if sys.argv[1] in ('hubs','skill-check'):JS=JS.replace('},45000);','},78000);')
FIX = ROOT / 'saved'
TRACE = ROOT / 'trace'
TRACE.mkdir(exist_ok=True)
NATIVE = ROOT / 'native.tsv'
EVENTS = ROOT / 'events.jsonl'
PLATFORM = platform.system()
PHASE = sys.argv[1]
print('Machine', PLATFORM, platform.machine(),os.cpu_count(), 'CPUs', 'phase',PHASE,flush=True)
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
        if self.dialog and self.server.delay:
            time.sleep(self.server.delay)
        super()._stream_text((self.server.reply+('N' if len(self.server.requests)>1 else '')) if self.dialog else 'Desktop Test')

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
    for _ in range(200):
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

class CollidedMark(ValueError): pass

def native():
    items = {}
    for line in read_lines(NATIVE):
        if not line:continue
        parts=line.split('\t')
        if len(parts)==3 and parts[0].isdigit() and parts[1].isdigit() and parts[2]:
            items[parts[2]]=(int(parts[0]),int(parts[1]))
            continue
        # Two writes from the same PID within the same exact millisecond
        # can interleave. Split only unambiguous, byte-identical pairs.
        m=re.fullmatch(r'(\d+)\1\t\t(\d{13})\2\t\t(poll200buildWindow|buildWindowpoll200)',line)
        if not m:raise CollidedMark(line[:120])
        print('SAME_MS_MARKS',line,flush=True)
        items['poll200']=items['buildWindow']=(int(m[1]),int(m[2]))
    return items

def save(data):
    with (OUT/'samples.jsonl').open('a',encoding='utf-8') as f:
        print(json.dumps(data),file=f)

def tail():
    for p in (NATIVE,EVENTS,ROOT/'driver.log', RUNTIME.with_name('launcher.log'), WORK/'desktop.log'):
        lines=read_lines(p)
        print(p.name,'lines',len(lines))
        for line in lines[-10:]:
            if not re.search('token|secret|password|api_key|authorization|bearer|cookie|key=',line,re.I):
                print(line[:285])

def trace_data(start, label):
    spans = {}
    for p in TRACE.glob('python-*.tsv'):
        marks = {}
        for line in read_lines(p):
            if '\t' not in line: continue
            n,k = line.split('\t',1)
            marks[k] = int(n)-start
        if 'main' in marks or 'publish' in marks:
            spans=marks
    for p in TRACE.glob("imports-*.tsv"):
        if (TRACE/('python-'+p.name[8:])).exists() and 'publish' in (TRACE/('python-'+p.name[8:])).read_text():
            shutil.copyfile(p,OUT/(label+'-imports.tsv'))
            print('Imports self/inclusive, ns',read_lines(p)[:10])
    return spans

def restore():
    assert not RUNTIME.exists()
    if HOME.exists():
        for i in range(10):
            try:
                shutil.rmtree(HOME)
                break
            except PermissionError:
                if i==9:raise
                time.sleep(.5)
    if FIX.exists():
        shutil.copytree(FIX,HOME,symlinks=True)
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

def capacity(stop_event, peak, start):
    known={}
    while not stop_event.wait(.25):
        rss=0
        try:
            active = psutil.Process().children(recursive=True)
            for p in active:
                with suppress(psutil.Error,OSError):
                    cpu=p.cpu_times()
                    rss += p.memory_info().rss
                    known[p.pid] = cpu.system+cpu.user
            peak.append([ms()-start, round(rss/(1024*1024),1), round(sum(known.values()),3),len(active)])
        except psutil.Error:
            pass

supervisor = None

def window(label, variant, mode, *, prime=False, profile=False, history=None, double=False, delay=0):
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
    model.delay=delay
    model.reply=history['reply'] if history else 'DesktopAck'+secrets.token_hex(4)
    cfg={'id':label,'early':variant in ('B','D'),'init':prime,'prompt':PROMPT,'reply':model.reply,
         'profile':profile,'next':double,'history':bool(history),'path':history['path'] if history else None,
         'input':'.qwenpaw-sender [role="textbox"][contenteditable="true"], textarea.qwenpaw-sender-input',
         'button':'button.qwenpaw-sender-actions-btn.qwenpaw-btn-primary'}
    cfg['pause']=1000 if mode=='pause' else 0
    model.sink='/probe-'+secrets.token_hex(16)
    model.active=label
    cfg['sink']=f'http://127.0.0.1:{model.server_port}'+model.sink
    (ROOT/'window.js').write_text(JS.replace('__QP_CONFIG__',json.dumps(cfg)),encoding='utf-8')
    fast = variant in ('C','D')
    env={**ENV,'QP_TEST_FAST':'1' if fast else '0','QP_DETAILS':'1' if profile else '0'}
    if profile or PHASE in ('paths','snapshots','hubs') or mode in ('sample','gate','probe','warmup'):
        env['QP_TRACE_DIR']=str(TRACE)
    sampler=threading.Event()
    peak=[]
    record=None
    with (ROOT/'driver.log').open('w',encoding='utf-8') as logfile:
        start=ms()
        proc=subprocess.Popen([str(APP)],cwd=APP.parent,env=env,stdout=logfile,stderr=logfile)
        if profile or label.startswith("memory-"):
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
            sampler.set()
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
            assert ('poll50' if fast else 'poll200') in n,n
            t={k:int(v-start) for k,v in record['times'].items()}
            t.update({k:ts-start for k,(_,ts) in n.items()})
            if not previous:
                t['published']=RUNTIME.stat().st_mtime_ns//1000000-start
            reqs = [[a,b,c-start]+([end[0]-start,end[1]] if end else []) for a,b,c,*end in record['requests']]
            if not prime and not history:
                assert len(model.requests)==(2 if double or PHASE=="skill-check" else 1),model.requests
                assert ('early' in t)==cfg['early'] and 'earlyError' not in t,t
                t['model']=model.requests[0]-start
                if double:
                    t['model2']=model.requests[-1]-start
                    t['reply2']=t['reply']
                    t['reply']=t['firstReply']
                assert 0<=t['input']<=t['send']<=t['model']+20 and t['model']<=t['reply']+20,t
                for key,method,end in [('chatMake','POST','/chats'),('post','POST','/console/chat'),('auth','GET','/auth/status'),('thinking','GET','/thinking')]:
                    found=next((r for r in reqs if r[0].rstrip('/').endswith(end) and r[1]==method),None)
                    if found:
                        t[key]=found[2]
                        if len(found)==5:t[key+'Headers']=found[3]
                t.update(sendModel=t['model']-t['send'],sendReply=t['reply']-t['send'],
                         modelReply=t['reply']-t['model'],hostInput=t['input']-t['connected'])
                if 'chatBegin' in t and 'chatLoaded' in t:
                    t['chatLoad']=t['chatLoaded']-t['chatBegin']
                if 'post' in t:t.update(sendPost=t['post']-t['send'],postModel=t['model']-t['post'])
            if history:assert not model.requests
            if PHASE=='hubs' and not prime:
                t['probeStart']=ms()-start
                catalog=Api().api_request("GET","/api/market/providers",timeout=18)
                t['probeEnd']=ms()-start
                t['firstCount']=len(catalog.json())
            proc.wait(timeout=12)
            if mode=="sample": print("SAMPLE_LOCKS",trace_data(start,label))
            if profile:
                print('PROFILE',label,'resources',record['resources'],'scripts',record['scripts'],
                      'peak-process-RSS-MiB',max((p[1] for p in peak),default=0))
            sample={'label':label,'platform':PLATFORM,'mode':mode,'variant':variant,'times':t,'network':reqs,
                    'requests':len(model.requests),'longtasks':record['long'],'resources':record['resources'],
                    'scripts':record['scripts'],'tours':record['tourCount'],'usage':peak,
                    'python':trace_data(start,label) if profile or PHASE in ('paths','snapshots','hubs') or mode in ('sample','gate','probe','warmup') else {},'delay':delay}
            if profile: print('PYTHON',label,sample['python'])
            save(sample)
            if not prime:
                print('SAMPLE',json.dumps([label,variant,mode,t]),flush=True)
            elif label=='setup':
                print('FIRST_SETUP',t,event_data()[0])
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
    window('setup','A','setup',prime=True,profile=True)
    ensure_ready()
    register_mock_provider(Api(),f'http://127.0.0.1:{model.server_port}/v1')
    (WORK/'workspaces/default/BOOTSTRAP.md').unlink(missing_ok=True)
    time.sleep(.5)
    stop()
    shutil.copytree(HOME,FIX,symlinks=True,ignore=shutil.ignore_patterns('Singleton*','*.sock','*.socket','*.lock-wal'))

def run_one(i,variant,mode):
    label=f'{mode}-{i}-{variant}'
    restore()
    if mode=='warm':
        window('prime-'+label,variant,'prime',prime=True)
        ensure_ready()
        time.sleep(.75)
    try:
        t,_=window(label,variant,mode)
        return t
    finally:
        if RUNTIME.exists():
            stop()

def details():
    for v in 'AD':
        restore()
        try:
            one,history=window('trace-'+v,v,'trace',profile=True)
            if not history.get('path'):
                chats=Api().api_request('GET','/api/chats').json()
                history['path']='/chat/'+chats[0]['id']
            ensure_ready()
            time.sleep(.7)
            window('history-'+v,v,'history',history=history)
        finally:
            if RUNTIME.exists():stop()
    restore()
    try:
        window('turns-A','A','turns',double=True)
    finally:
        if RUNTIME.exists():stop()
    restore()
    try:
        t,_=window('delay-A','A','delay',delay=1)
        assert t['modelReply']>=980, t
    finally:
        if RUNTIME.exists():stop()

if PHASE=='skill-check':
    # All test skills exist only under the runner's disposable profile.
    ENV['QP_STAGE_MODE']='C'
    setup()
    stock=['qwenpaw-hub','aliyun-hub','modelscope-hub','clawhub-hub']
    PROMPT='DesktopPing Read the local qpviewprobe skill to get its reference.'
    model.tool_call_name='Skill'
    model.tool_call_arguments=json.dumps({'skill':'qpviewprobe'})
    def trial(i,v,extra):
        label=f'skills-{i}-{v}-{extra}'
        restore()
        plugins=WORK/'plugins'
        seeded=json.loads((plugins/'.hub-defaults.json').read_text(encoding='utf-8'))
        assert set(stock)<=set(seeded)
        for name in stock:
            root=plugins/name
            assert not root.is_symlink()
            if v=='Z':
                root.rename(HOME/('parked-'+name))
            elif v in 'GH':
                path=root/'plugin.json'
                data=json.loads(path.read_text(encoding='utf-8'))
                assert data['type']=='hub'
                data['type']='general'
                path.write_text(json.dumps(data),encoding='utf-8')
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
            t,_=window(label,'B' if v=='H' else 'A','gate')
            sample=json.loads(read_lines(OUT/'samples.jsonl')[-1])
            p=sample['python']
            assert 'gcRestore' in p and ('early' in t)==(v=='H')
            count=sum(k.startswith('admit:') and ts<=p['pluginsReady'] for k,ts in p.items())
            assert count==(4 if v=='A' else 0),count
            assert len(model.flags)==2,model.flags
            first,second=model.flags
            assert all(first[c] for c in ('viewerTool','listed','preloaded','filtered')),first
            assert not first['bodyInRequest'] and not first['fromTool'],first
            assert second['fromTool'] and second['filtered'],second
            assert first['extras']==extra,first
            deadline=time.monotonic()+25
            while True:
                catalog=Api().api_request('GET','/api/market/providers',timeout=18).json()
                providers=sorted(k['key'] for k in catalog)
                if providers==([] if v=='Z' else ['aliyun','clawhub','modelscope','qwenpaw']):break
                if time.monotonic()>=deadline:raise AssertionError(providers)
                time.sleep(.2)
            out=dict(label=label,i=i,v=v,extra=extra,pre=count,providers=providers,flags=model.flags,
                     input=t['input'],host=t['connected'],ready=p['agentsReady'],send=t['send'],reply=t['reply'],
                     make=t['chatMakeHeaders']-t['chatMake'],beforePost=t['post']-t['chatMakeHeaders'],postModel=t['postModel'],
                     sendReply=t['sendReply'],toolRound=model.requests[1]-model.requests[0],lastReply=t['reply']-t['model']-(model.requests[1]-model.requests[0]),
                     skills=[z[3]-z[2] for z in sample['network'] if z[0].rstrip('/').endswith('/skills') and len(z)==5])
            print('SKILLCHECK',json.dumps(out),flush=True)
            with (OUT/'skill-check.jsonl').open('a',encoding='utf8') as f:print(json.dumps(out),file=f)
        finally:
            if RUNTIME.exists():stop()
    for v in 'AGZH':trial(0,v,0)
    for i in range(1,TRIALS+1):
        for extra in ([0,30] if i%2 else [30,0]):trial(i,'H',extra)
elif PHASE=='hubs':
    # Only in the ephemeral runner HOME. Each process starts with identical settings
    # from FIX. Keep the "already seeded" flag that also preserves user uninstalls.
    ENV['QP_STAGE_MODE']='C'
    setup()
    results=[]
    hubs=['qwenpaw-hub','aliyun-hub','modelscope-hub','clawhub-hub']
    arms={'A':(4,False),'B':(4,True),'G':(4,False),'H':(4,True)}
    def trial(i,v,kind):
        n,early=arms[v]
        label=f'{kind}-{i}-{v}'
        restore()
        plugins=WORK/'plugins'
        marker=json.loads((plugins/'.hub-defaults.json').read_text(encoding='utf-8'))
        assert set(hubs)<=set(marker),marker
        # Change only the classification used by load_all_plugins in this disposable fixture.
        # All four original Python plugins and their registration code stay in place.
        if v in 'GH':
            for name in hubs:
                path=plugins/name/'plugin.json'
                data=json.loads(path.read_text(encoding='utf-8'))
                assert data['type']=='hub'
                data['type']='general'
                path.write_text(json.dumps(data),encoding='utf-8')
        try:
            if kind=='warm':
                window('prime-'+label,'A','gate',prime=True)
                ensure_ready()
                time.sleep(1)
            t,_=window(label,'B' if early else 'A','pause' if kind=='typed' else 'gate')
            sample=json.loads(read_lines(OUT/'samples.jsonl')[-1])
            p=sample['python']
            assert ('early' in t)==early and 'poll200' in t
            if kind=='typed': assert t['filled']-t['input']>=990
            assert 'gcRestore' in p and 'gcRaise' in p
            assert sum((plugins/x/'plugin.json').exists() for x in hubs)==n
            deadline=time.monotonic()+20
            while True:
                endpoint=Api().api_request('GET','/api/market/providers',timeout=18)
                providers=sorted(x['key'] for x in endpoint.json())
                if len(providers)==n:break
                if time.monotonic()>=deadline:raise AssertionError((label,providers))
                time.sleep(.15)
            assert providers==['aliyun','clawhub','modelscope','qwenpaw'],providers
            req,end=t['chatMake'],t['chatMakeHeaders']
            bg,pre,agt=p['background'],p['pluginsReady'],p['agentsReady']
            batch=[list(map(int,k.split(':')[1:5])) for k,when in p.items() if k.startswith('batch:') and when<=pre]
            relevant=[k.split(':') for k,when in p.items() if k.startswith('admit:') and when<=pre]
            assert all(k[1]=='1' for k in relevant)
            assert (not relevant)==(v in 'GH'),(v,relevant)
            if early:assert 'earlyDone' in t,t
            assert req<=end<=t['post']
            net=sample['network']
            nr=[(q[0],q[1],q[2],q[3]-q[2] if len(q)>3 else None,q[4] if len(q)>4 else None) for q in net if q[2]<=t['model']]
            if i==1 or kind=='warmup':
                print("NETWORK",label,json.dumps(nr),flush=True)
                print("MARKS",label,json.dumps(p),flush=True)
            row=dict(kind=kind,i=i,arm=v,hubs=n,providers=providers,early=early,host=t['connected'],
                bg=bg,pre=pre,ready=agt,plugin=pre-bg,other=agt-pre,calls=len(relevant),
                ctx=round(sum(int(k[2]) for k in relevant)/1000,1),capture=round(sum(x[3] for x in batch)/1000,1),
                firstCapture=round(batch[0][3]/1000,1) if batch else 0,mods=batch[0][1] if batch else 0,
                importMs=p['publish']-p['packageStart'],package=p['entry']-p['packageStart'],
                envLoad=p['envDone']-p['envLoaded'],routes=p['apiInclude']-p['apiImports'],
                initApp=p['appImported']-p['appImport'],lifespan=p['lifespanReady']-p['publish'],
                auth=t.get('authHeaders',0)-t.get('auth',0),info=t.get('infoDone',0)-t.get('infoBegin',0),
                input=t['input'],send=t['send'],chatReady=t.get('chatLoaded'),chatLoad=t.get('chatLoad'),
                make=req,made=end,chat=end-req,overlap=max(0,min(pre,end)-max(req,bg)),
                agentOverlap=max(0,min(agt,end)-max(req,bg)),post=t['post'],toPost=t['post']-end,
                reply=t['reply'],sendReply=t['sendReply'],model=t['model'],postModel=t['postModel'],
                modelReply=t['modelReply'],lease=p.get('leaseDone',0)-p.get('lease',0),
                think=t.get('thinkingHeaders',0)-t.get('thinking',0),hostReply=t['reply']-t['connected'],
                hostInput=t['input']-t['connected'],sendPost=t['sendPost'],requests=len(nr),
                probeBegin=t['probeStart']-t['reply'],probeEnd=t['probeEnd']-t['reply'],firstCount=t['firstCount'],
                lateCalls=sum(k.startswith('admit:') and pre<when<=t['reply'] for k,when in p.items()),
                lateBatch=sum(k.startswith('batch:') and pre<when<=t['reply'] for k,when in p.items()),
                marketReq=sum('/market/' in x[0] for x in nr),tours=sample['tours'])
            results.append(row)
            print('HUBROW',json.dumps(row),flush=True)
            with (OUT/'hubs.jsonl').open('a',encoding='utf-8') as f:print(json.dumps(row),file=f)
        finally:
            if RUNTIME.exists():stop()
    for v in 'AGHB':trial(0,v,'warmup')
    for i in range(TRIALS):
        for v in ('AGHB','GBAH','BHGA','HABG')[i%4]:trial(i+1,v,'now')
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as out:
        print('###',PLATFORM,'paired launches, milliseconds',file=out)
        print('All use the most recent Python improvements. All four stock Hub scripts active. G/H simulate phase 2 discovery via disposable manifest classification. B/H prefetch Chat. Not for distribution.',file=out)
        print('|arms|measure|left|right|paired saving|wins|',file=out)
        print('|---|---|---:|---:|---:|---:|',file=out)
        for va,vb in ['AG','AB','BH','GH','AH']:
            a=[r for r in results if r['kind']=='now' and r['arm']==va]
            b=[r for r in results if r['kind']=='now' and r['arm']==vb]
            for key in ('host','plugin','capture','ready','input','chat','sendReply','reply'):
                d=[x[key]-y[key] for x,y in zip(a,b)]
                print('',va+vb,key,statistics.median([x[key] for x in a]),statistics.median([x[key] for x in b]),statistics.median(d),sum(t>0 for t in d),'',sep='|',file=out)
elif PHASE=='smoke':
    setup()
    for variant in 'ABCD':
        run_one(0,variant,'smoke')
elif PHASE=='typing':
    setup()
    for variant in 'AB':
        run_one(0,variant,'warmup')
    elapsed = {x:[] for x in 'ABEF'}
    for i in range(TRIALS):
        for case in ['ABFE','BEAF','EFBA','FAEB'][i%4]:
            variant = {'E':'A','F':'B'}.get(case,case)
            mode = 'pause' if case in 'EF' else 'now'
            t=run_one(i+1,variant,mode)
            if mode=='pause':assert t['filled']-t['input']>=990, t
            elapsed[case].append(t['reply'])
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as out:
        print('###', PLATFORM,'· ordinary vs preloaded chat, 8 matched blocks (ms)',file=out)
        print('|entry|ordinary|preloaded|median paired saving|wins|',file=out)
        print('|---|---:|---:|---:|---:|',file=out)
        for title,default,early in [('immediate','A','B'),('wait 1 s before fill','E','F')]:
            a,b=elapsed[default],elapsed[early]
            d=[x-y for x,y in zip(a,b)]
            print(title,statistics.median(a),statistics.median(b),statistics.median(d),sum(v>0 for v in d),sep='|',file=out)
elif PHASE=='sample':
    # Sample only the packaged backend launched under this isolated CI profile.
    from collections import Counter
    setup()
    def sample_backend(index, result):
        start=time.monotonic()
        while time.monotonic()-start<40:
            if RUNTIME.exists() and 'spawnBackend' in native():
                break
            time.sleep(.02)
        else: return
        pid=native()['spawnBackend'][0]
        child=next(c for c in psutil.Process(pid).children() if c.name().lower().startswith('qwenpaw-backend'))
        assert Path(child.exe()).resolve().is_relative_to(APP.parent)
        raw=OUT/f'stacks-{index}.txt'
        cmd=['py-spy','record','--pid',str(child.pid),'--duration','7','--rate','50',
             '--format','raw','--output',str(raw)]
        if index!=2:cmd.append('--idle')
        print('Sampling isolated packaged host',child.name(),'after publish, ms',ms()-RUNTIME.stat().st_mtime_ns//1000000)
        r=subprocess.run(cmd,timeout=30)
        if r.returncode or not raw.exists():return
        groups,leaves=Counter(),Counter()
        for line in read_lines(raw):
            if ' ' not in line:continue
            stack,n=line.rsplit(' ',1)
            if not n.isdigit(): continue
            frames=[e for e in stack.split(';') if 'qwenpaw' in e.lower() or 'plugin' in e.lower()]
            if not frames:continue
            groups.update({f:int(n) for f in set(frames)})
            leaves[(frames[-1],stack.split(';')[-1])]+=int(n)
        print('TOP_QWEN_FUNCS',index,groups.most_common(20))
        print('TOP_QWEN_LEAVES',index,leaves.most_common(14))
        result.append(len(groups))
    results=[]
    for i in [1,2,3]:
        t=threading.Thread(target=sample_backend,args=(i,results),daemon=True)
        t.start()
        run_one(i,'A','sample')
        t.join(32)
    if not any(results):raise RuntimeError('no application frames obtained')
elif PHASE=='paths':
    ENV['QP_STAGE_MODE']='A'
    setup()
    records=[]
    def show_imports(label):
        lines=read_lines(OUT/(label+'-imports.tsv'))
        own={}; parents={}; sub={}
        for line in lines[2:]:
            name,n,total,parent=line.split('\t')
            own[name]=int(n)/1e6
            sub[name]=int(total)/1e6
            parents[name]=parent
        def top(values,limit=28):
            return [(n,round(v,1)) for n,v in sorted(values.items(),key=lambda kv:-kv[1])[:limit]]
        for depth in [1,2,3]:
            groups={}
            for name,n in own.items():
                key='.'.join(name.split('.')[:depth])
                groups[key]=groups.get(key,0)+n
            print('GROUPS',label,depth,json.dumps(top(groups,35)))
        print('CUMULATIVE',label,json.dumps([(n,v,parents[n]) for n,v in top(sub,55)]))
        print('SELF',label,json.dumps(top(own,28)))
        print('ROUTES',label,json.dumps(top({k:v for k,v in sub.items() if k.startswith('qwenpaw.app.routers.')},16)))
        print('GC',label,lines[:2])
    def trial(index,v,scenario):
        for _ in range(3):
            try:return _trial(index,v,scenario)
            except CollidedMark as exc:
                print("RETRY_MARK",str(exc),flush=True)
        raise RuntimeError("unrecoverable interleaved marks")
    def _trial(index,v,scenario):
        label=f'{scenario}-{index}-{v}'
        ENV['QP_STAGE_MODE']=v
        restore()
        try:
            t,history=window(label,'A','pause' if scenario=='typed' else 'gate',profile=scenario=='trace')
            sample=json.loads(read_lines(OUT/'samples.jsonl')[-1])
            p=sample['python']
            assert ('parallel' in t)==(v in 'WBC'),t
            assert ('gcRaise' in p)==('gcRestore' in p)==(v in 'CG'),p
            assert 'early' not in t and 'poll200' in t,t
            assert t['chatMake']<=t['chatMakeHeaders']<=t['post'],t
            if scenario=='typed':assert t['filled']-t['input']>=990,t
            req,end=t['chatMake'],t['chatMakeHeaders']
            bg,e,ready=p['background'],p['pluginsReady'],p['agentsReady']
            def costs(key):
                return [tuple(map(int,tag.split(':')[1:3])) for tag,at in p.items() if tag.startswith(key+':') and at<=e]
            adm=costs('admit'); fp=costs('fingerprint')
            assert all(a==int(v in 'FBC') for a,n in adm),p
            row=dict(scenario=scenario,index=index,version=v,host=t['connected'],
                window=t['windowBuilt']-t['buildWindow'],spawn=t['spawnBackend'],
                beforeImport=p['packageStart'],package=p['entry']-p['packageStart'],
                app=p['appImported']-p['appImport'],phase=e-bg,background=bg,
                calls=len(adm),admission=round(sum(n for a,n in adm)/1000,1),
                fps=len(fp),fp=round(sum(n for a,n in fp)/1000,1),files=sum(a for a,n in fp),
                input=t['input'],send=t['send'],req=req,chat=end-req,
                end=end,plugins=e,agent=ready,remaining=ready-e,
                overlap=max(0,min(e,end)-max(req,bg)),
                afterAgent=end-ready,post=t['post'],model=t['model'],reply=t['reply'],
                sendReply=t['sendReply'],postModel=t['postModel'],modelReply=t['modelReply'],
                hostReply=t['reply']-t['connected'])
            for key,left,right in [
                ('custody','packageStart','compatBegin'),('compat','compatBegin','compatEnd'),
                ('envs','envBegin','envDone'),('envImport','envBegin','envLoaded'),
                ('envLoad','envLoaded','envDone'),('entryGap','entry','appImport'),
                ('fastApi','fastapiBegin','fastapiEnd'),('preRouter','fastapiEnd','routersBegin'),
                ('routing','apiImports','apiInclude'),('include','apiInclude','apiIncluded'),
                ('setupApp','fastapi','appImported'),('lifespan','appImported','lifespanReady'),
                ('init','packageStart','publish'),('lease','lease','leaseDone')]:
                if left in p and right in p: row[key]=p[right]-p[left]
            with (OUT/'stage-results.jsonl').open('a',encoding='utf-8') as f:
                print(json.dumps(row),file=f)
            records.append(row)
            print('RESULT',json.dumps(row),flush=True)
            if scenario=='trace':show_imports(label)
            if scenario=='history':
                if not history.get('path'):
                    chats=Api().api_request('GET','/api/chats').json()
                    history['path']='/chat/'+chats[0]['id']
                ensure_ready()
                time.sleep(.8)
                th,_=window('reopen-'+label,'A','history',history=history)
                print('HISTORY_OK',v,th['reply'])
        finally:
            if RUNTIME.exists():stop()
    for v in 'AC':trial(0,v,'warmup')
    # Williams design: rotate a balanced six-arm block; no tracing in timed arms.
    arms='AFWBGC'
    for i in range(TRIALS):
        for off in (0,1,5,2,4,3):
            trial(i+1,arms[(i+off)%6],'now')
    for i in range(4):
        for v in ('AC' if i%2==0 else 'CA'):
            trial(i+1,v,'typed')
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as f:
        for va,vb in ['AF','WB','AW','FB','AG','BC','AC']:
            a=[r for r in records if r['scenario']=='now' and r['version']==va]
            b=[r for r in records if r['scenario']=='now' and r['version']==vb]
            print('###',PLATFORM,va,vb,len(a),'paired cold processes, ms',file=f)
            print('|phase|baseline|candidate|paired saving|wins|',file=f)
            print('|---|---:|---:|---:|---:|',file=f)
            for key in ('spawn','host','input','phase','admission','fp','plugins','agent','chat','overlap','end','sendReply','reply'):
                d=[x[key]-y[key] for x,y in zip(a,b)]
                print('',key,statistics.median([x[key] for x in a]),statistics.median([x[key] for x in b]),
                      statistics.median(d),sum(t>0 for t in d),'',sep='|',file=f)
    for v in 'AG':trial(0,v,'trace')
    for v in 'FC':trial(0,v,'history')
    ENV['QP_STAGE_MODE']='C'
    restore()
    try:
        t,_=window('follow-up-C','A','gate',double=True)
        print('SECOND_OK',t['reply2']-t['nextSend'])
    finally:
        if RUNTIME.exists():stop()

    # Cold failure and update handoff probes, after all timing trials. Only
    # this job's isolated desktop process and profile are touched.
    def boundary_checks():
        global supervisor
        loc=(Path(ENV["LOCALAPPDATA"]) if PLATFORM=="Windows" else HOME/"Library/Application Support" if PLATFORM=="Darwin" else Path(ENV['XDG_DATA_HOME']))/'io.agentscope.qwenpaw.desktop'
        locks=list(loc.glob('installations/*/admission.lock'))
        env={**ENV, "QP_STAGE_MODE":"W","QP_TEST_FAST":"0","QP_DETAILS":"0"}
        def launch():
            NATIVE.unlink(missing_ok=True)
            EVENTS.unlink(missing_ok=True)
            return subprocess.Popen([str(APP)],cwd=APP.parent,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        def diagnosis(proc):
            return '\n'.join('\n'.join(read_lines(log)) for log in (loc/'logs/startup').glob('startup-*-'+str(proc.pid)+'-*.log'))
        def exit_child(proc):
            if proc.poll() is None:proc.kill()
            proc.wait(timeout=10)
        if len(locks)==1:
            with locks[0].open('r+b') as fp:
                if PLATFORM=='Windows':
                    import msvcrt
                    msvcrt.locking(fp.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(fp,fcntl.LOCK_EX|fcntl.LOCK_NB)
                proc=launch()
                try:
                    for _ in range(150):
                        if 'Update deferred' in diagnosis(proc) or proc.poll() is not None: break
                        time.sleep(.05)
                    n=native()
                    print("UPDATE_LOCK",json.dumps(dict(deferred='Update deferred' in diagnosis(proc),markers=list(n),runtime=RUNTIME.exists())),flush=True)
                    assert 'spawnBackend' not in n and 'buildWindow' not in n and not RUNTIME.exists()
                finally:exit_child(proc)
        else:print('UPDATE_LOCK skipped, ambiguous install count',len(locks))
        for v in 'AW':
            restore()
            env["QP_STAGE_MODE"]=v
            if PLATFORM=='Windows':
                # Unusable WebView2 profile forces WebView initialization to fail.
                invalid=ROOT/'invalid-user-data-folder'
                invalid.write_text("file")
                env['WEBVIEW2_USER_DATA_FOLDER']=str(invalid)
            proc=launch()
            try:
                until=time.monotonic()+10
                while time.monotonic()<until:
                    if proc.poll() is not None:break
                    with suppress(ValueError,PermissionError):
                        keys=native()
                        if PLATFORM=='Windows':
                            if 'FATAL:' in diagnosis(proc) or 'windowBuilt' in keys:break
                        elif 'buildWindow' in keys and (v=='A' or 'spawnBackend' in keys or 'windowBuilt' in keys):break
                    time.sleep(.002 if PLATFORM!='Windows' else .04)
            finally:exit_child(proc)
            time.sleep(.6)
            n=native()
            supervisor=n.get('spawnBackend',(None,))[0]
            healthy=False
            if supervisor or RUNTIME.exists():
                try:
                    ensure_ready()
                    healthy=True
                except RuntimeError:pass
            print('FAILED_WINDOW',v,json.dumps(dict(fatal='FATAL:' in diagnosis(proc),markers=list(n),healthyAfterExit=healthy)),flush=True)
            if healthy:stop()
    boundary_checks()
elif PHASE=='snapshots':
    ENV['QP_STAGE_MODE']='A'
    setup()
    records=[]
    def show_imports(label):
        lines=read_lines(OUT/(label+'-imports.tsv'))
        own={}; parents={}; sub={}
        for line in lines[2:]:
            name,n,total,parent=line.split('\t')
            own[name]=int(n)/1e6
            sub[name]=int(total)/1e6
            parents[name]=parent
        def top(values,limit=28):
            return [(n,round(v,1)) for n,v in sorted(values.items(),key=lambda kv:-kv[1])[:limit]]
        for depth in [1,2,3]:
            groups={}
            for name,n in own.items():
                key='.'.join(name.split('.')[:depth])
                groups[key]=groups.get(key,0)+n
            print('GROUPS',label,depth,json.dumps(top(groups,35)))
        print('CUMULATIVE',label,json.dumps([(n,v,parents[n]) for n,v in top(sub,55)]))
        print('SELF',label,json.dumps(top(own,28)))
        print('ROUTES',label,json.dumps(top({k:v for k,v in sub.items() if k.startswith('qwenpaw.app.routers.')},16)))
        print('GC',label,lines[:2])
    def trial(index,v,scenario):
        for _ in range(3):
            try:return _trial(index,v,scenario)
            except CollidedMark as exc:
                print("RETRY_MARK",str(exc),flush=True)
        raise RuntimeError("unrecoverable interleaved marks")
    def _trial(index,v,scenario):
        label=f'{scenario}-{index}-{v}'
        ENV['QP_STAGE_MODE']=v
        restore()
        try:
            t,history=window(label,'A','pause' if scenario=='typed' else 'gate',profile=scenario=='trace')
            sample=json.loads(read_lines(OUT/'samples.jsonl')[-1])
            p=sample['python']
            assert 'parallel' not in t,t
            assert ('gcRaise' in p)==('gcRestore' in p)==(v in 'CGHR'),p
            assert 'early' not in t and 'poll200' in t,t
            assert t['chatMake']<=t['chatMakeHeaders']<=t['post'],t
            if scenario=='typed':assert t['filled']-t['input']>=990,t
            req,end=t['chatMake'],t['chatMakeHeaders']
            bg,e,ready=p['background'],p['pluginsReady'],p['agentsReady']
            def costs(key):
                return [tuple(map(int,tag.split(':')[1:3])) for tag,at in p.items() if tag.startswith(key+':') and at<=e]
            adm=costs('admit'); fp=costs('fingerprint')
            assert all(a==int(v in 'FPCH') for a,n in adm),p
            row=dict(scenario=scenario,index=index,version=v,host=t['connected'],
                window=t['windowBuilt']-t['buildWindow'],spawn=t['spawnBackend'],
                beforeImport=p['packageStart'],package=p['entry']-p['packageStart'],
                app=p['appImported']-p['appImport'],phase=e-bg,background=bg,
                calls=len(adm),admission=round(sum(n for a,n in adm)/1000,1),
                fps=len(fp),fp=round(sum(n for a,n in fp)/1000,1),files=sum(a for a,n in fp),
                input=t['input'],send=t['send'],req=req,chat=end-req,
                end=end,plugins=e,agent=ready,remaining=ready-e,
                overlap=max(0,min(e,end)-max(req,bg)),
                afterAgent=end-ready,post=t['post'],model=t['model'],reply=t['reply'],
                sendReply=t['sendReply'],postModel=t['postModel'],modelReply=t['modelReply'],
                hostReply=t['reply']-t['connected'])
            for key,left,right in [
                ('custody','packageStart','compatBegin'),('compat','compatBegin','compatEnd'),
                ('envs','envBegin','envDone'),('envImport','envBegin','envLoaded'),
                ('envLoad','envLoaded','envDone'),('entryGap','entry','appImport'),
                ('fastApi','fastapiBegin','fastapiEnd'),('preRouter','fastapiEnd','routersBegin'),
                ('routing','apiImports','apiInclude'),('include','apiInclude','apiIncluded'),
                ('setupApp','fastapi','appImported'),('lifespan','appImported','lifespanReady'),
                ('init','packageStart','publish'),('lease','lease','leaseDone')]:
                if left in p and right in p: row[key]=p[right]-p[left]
            batches=[tuple(map(int,k.split(':')[1:5])) for k,at in p.items() if k.startswith('batch:') and at<=e]
            settle=costs('settle')
            thresholds=[k for k in p if k.startswith('threshold:')]
            assert batches and thresholds and not any(k.startswith('threshold:10000:') for k in thresholds),p
            row.update(checked=sum(x[1] for x in batches),late=sum(x[2] for x in batches if x[0]),
                       settleCount=sum(x[0] for x in settle),settle=round(sum(x[1] for x in settle)/1000,1),
                       batches=len(batches),capture=round(sum(x[3] for x in batches)/1000,1),
                       memory=max((x[1] for x in sample['usage']),default=0))
            print('BATCH',label,batches,settle,thresholds,flush=True)
            with (OUT/'snapshot-results.jsonl').open('a',encoding='utf-8') as f:
                print(json.dumps(row),file=f)
            records.append(row)
            print('RESULT',json.dumps(row),flush=True)
            if scenario=='trace':show_imports(label)
            if scenario=='history':
                if not history.get('path'):
                    chats=Api().api_request('GET','/api/chats').json()
                    history['path']='/chat/'+chats[0]['id']
                ensure_ready()
                time.sleep(.8)
                th,_=window('reopen-'+label,'A','history',history=history)
                print('HISTORY_OK',v,th['reply'])
        finally:
            if RUNTIME.exists():stop()
    for v in 'AC':trial(0,v,'warmup')
    # Williams design: rotate a balanced eight-arm block; no tracing in timed arms.
    arms='AFTPGRHC'
    for i in range(TRIALS):
        for off in (0,1,7,2,6,3,5,4):
            trial(i+1,arms[(i+off)%8],'now')
    for i in range(4):
        for v in ('AC' if i%2==0 else 'CA'):
            trial(i+1,v,'typed')
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as f:
        for va,vb in ['AF','AT','FP','TP','GR','RC','HC','PC','AG','AC']:
            a=[r for r in records if r['scenario']=='now' and r['version']==va]
            b=[r for r in records if r['scenario']=='now' and r['version']==vb]
            print('###',PLATFORM,va,vb,len(a),'paired cold processes, ms',file=f)
            print('|phase|baseline|candidate|paired saving|wins|',file=f)
            print('|---|---:|---:|---:|---:|',file=f)
            for key in ('spawn','host','input','phase','admission','fp','late','settle','plugins','agent','chat','overlap','end','sendReply','reply'):
                d=[x[key]-y[key] for x,y in zip(a,b)]
                print('',key,statistics.median([x[key] for x in a]),statistics.median([x[key] for x in b]),
                      statistics.median(d),sum(t>0 for t in d),'',sep='|',file=f)
    for v in 'AC':trial(0,v,'trace')
    for i in range(3):
        for v in ('GA' if i%2 else 'AG'):
            trial(i+1,v,'memory')
    for v in 'PCG':trial(0,v,'history')
    ENV['QP_STAGE_MODE']='C'
    restore()
    try:
        t,_=window('follow-up-C','A','gate',double=True)
        print('SECOND_OK',t['reply2']-t['nextSend'])
    finally:
        if RUNTIME.exists():stop()
elif PHASE=='admission-study':
    from collections import Counter
    ENV['QP_STAGE_MODE']='A'
    setup()
    length=4
    def inspect_host(i,stats):
        start=time.monotonic()
        while time.monotonic()-start<55:
            if RUNTIME.exists() and 'spawnBackend' in native():break
            time.sleep(.01)
        else: return
        supervisor_pid=native()['spawnBackend'][0]
        host=next(c for c in psutil.Process(supervisor_pid).children() if c.name().lower().startswith('qwenpaw-backend'))
        exe=Path(host.exe()).resolve()
        allowed={'Darwin':APP.parents[1]/'Resources','Linux':Path('/usr/lib/QwenPaw Desktop'),'Windows':APP.parent}[PLATFORM]
        assert exe.is_relative_to(allowed.resolve()) and exe.name.lower() in ('qwenpaw-backend','qwenpaw-backend.exe'),exe
        raw=OUT/f'plugin-stacks-{i}.txt'
        cmd=[shutil.which('py-spy'),'record','--pid',str(host.pid),'--duration',str(length),
             '--rate','100','--format','raw','--output',str(raw)]
        if i<=4:cmd.append('--idle')
        if PLATFORM!='Windows':cmd=['sudo','-n',*cmd]
        print('PROFILER',i,'after publish ms',ms()-RUNTIME.stat().st_mtime_ns//1000000,'duration',length,flush=True)
        result=subprocess.run(cmd,timeout=length+25)
        if not raw.exists():return
        weights=Counter()
        groups=Counter()
        sites=Counter()
        callers=Counter()
        names=['_plain_metadata','_bundle_parent_witness','_missing_bundle_source','_shared_observation','_inventory_sites','_is_within','_capture_host_module_facts','_host_file_witness','_PathResolver','_stdlib_modules','_host_dependency_state',
               'record_host_modules','dependency_metadata_identity','_bundle_dependency_fingerprint',
               'read_dependency_inventory','resolve_default_channel_runtime','seed_builtin_hub_plugins','PluginManager.discover',
               'prepare_startup_plugins','_is_within','Path.stat','Path.resolve','realpath','_find_and_load',
               'plugin_install_lock','_dependency_environment','_recover_startup_transactions','_getfinalpathname_nonstrict']
        for line in read_lines(raw):
            if ' ' not in line: continue
            stack,n=line.rsplit(' ',1)
            if not n.isdigit():continue
            frames=stack.split(';')
            n=int(n)
            for name in names:
                if name in stack:weights[name]+=n
            for fn in set(frames):
                if ' (' in fn and not fn.startswith(('Thread.', '_worker ', '_WorkItem.', 'run (','_run_once','_run (','_bootstrap','_bootstrap_inner','_wait','wait (','select (','_poll','recv','_read','poll (','thread_body','run_forever','run_until_complete','_Proactor','Queue.get','_wait_for_tstate_lock')):
                    groups[fn]+=n
            for k in ('_capture_host_module_facts','dependency_metadata_identity'):
                if k in stack:
                    if k=='_capture_host_module_facts':
                        key='witness' if '_host_file_witness' in stack else 'resolve' if '_PathResolver' in stack else 'stdlib' if '_stdlib_modules' in stack else 'other'
                        sites[key]+=n
                    callers[' > '.join(x.split(' (')[0] for x in frames[-6:])]+=n
        print('HITS',i,json.dumps(weights))
        print('FACTS',i,dict(sites))
        print('WORK',i,groups.most_common(24))
        print('STACKS',i,callers.most_common(7))
        stats.append(len(groups))
    stats=[]
    for i,v in enumerate('AFFAFAAFG',1):
        ENV['QP_STAGE_MODE']=v
        restore()
        NATIVE.unlink(missing_ok=True)
        t=threading.Thread(target=inspect_host,args=(i,stats),daemon=True)
        t.start()
        try:
            marks,_=window(f'prof-{i}-{v}','A','probe')
            p=json.loads(read_lines(OUT/'samples.jsonl')[-1])['python']
            print('PROBE',i,v,json.dumps(dict(p=p,reply=marks['reply'],req=marks['chatMake'],input=marks['input'],chatEnd=marks['chatMakeHeaders'])),flush=True)
        finally:
            t.join(30)
            if RUNTIME.exists(): stop()
    for i,v in enumerate('AFFA',1):
        ENV['QP_STAGE_MODE']=v
        restore()
        try:
            window(f'quiet-{i}-{v}','A','probe',prime=True)
            ensure_ready()
            for j in range(300):
                p=trace_data(0,'detached')
                if 'agentsReady' in p:break
                time.sleep(.05)
            print('QUIET',i,v,json.dumps({k:at-p['background'] for k,at in p.items() if at>=p['background']}),flush=True)
        finally:
            if RUNTIME.exists():stop()
    assert len(stats)>=2
elif PHASE=='plugin-study':
    # Same native artifact for normal trials and for sampling. Expensive
    # import tracing is disabled in all trials after the fixture is prepared.
    from collections import Counter
    setup()
    def trial(i,variant,mode):
        label=f'{mode}-{i}-{variant}'
        restore()
        try:
            t,_=window(label,variant,mode)
            # Use the same launch origin as WebView/host marks (see saved data).
            data=json.loads(read_lines(OUT/'samples.jsonl')[-1])
            p=data['python']
            b,e,agent=p['background'],p['pluginsReady'],p['agentsReady']
            req,end=t['chatMake'],t['chatMakeHeaders']
            row=dict(label=label,phase=e-b,after=agent-e,host=t['connected'],input=t['input'],
                     req=req,end=end,bg=b,plugins=e,agent=agent,chat=end-req,
                     overlap=max(0,min(end,e)-max(req,b)),
                     afterAgent=end-agent,reply=t['reply'],model=t['model'],post=t.get('post'))
            print('TIMELINE',json.dumps(row))
            return row
        finally:
            if RUNTIME.exists():stop()

    trial(0,'A','warmup')
    base_trials=[]
    for i in range(1,5):
        for variant in ('AB' if i%2 else 'BA'):
            row=trial(i,variant,'gate')
            if variant=='A':base_trials.append(row)
    length=max(1,round(statistics.median([r['plugins']-r['host'] for r in base_trials])/1000))
    def inspect_host(i,stats):
        start=time.monotonic()
        while time.monotonic()-start<55:
            if RUNTIME.exists() and 'spawnBackend' in native():break
            time.sleep(.01)
        else: return
        supervisor_pid=native()['spawnBackend'][0]
        host=next(c for c in psutil.Process(supervisor_pid).children() if c.name().lower().startswith('qwenpaw-backend'))
        exe=Path(host.exe()).resolve()
        allowed={'Darwin':APP.parents[1]/'Resources','Linux':Path('/usr/lib/QwenPaw Desktop'),'Windows':APP.parent}[PLATFORM]
        assert exe.is_relative_to(allowed.resolve()) and exe.name.lower() in ('qwenpaw-backend','qwenpaw-backend.exe'),exe
        raw=OUT/f'plugin-stacks-{i}.txt'
        cmd=[shutil.which('py-spy'),'record','--pid',str(host.pid),'--duration',str(length),
             '--rate','100','--format','raw','--output',str(raw)]
        if i!=2:cmd.append('--idle')
        if PLATFORM!='Windows':cmd=['sudo','-n',*cmd]
        print('PROFILER',i,'after publish ms',ms()-RUNTIME.stat().st_mtime_ns//1000000,'duration',length,flush=True)
        result=subprocess.run(cmd,timeout=length+25)
        if not raw.exists():return
        weights=Counter()
        groups=Counter()
        sites=Counter()
        callers=Counter()
        names=['_capture_host_module_facts','_host_file_witness','_PathResolver','_stdlib_modules','_host_dependency_state',
               'record_host_modules','dependency_metadata_identity','_bundle_dependency_fingerprint',
               'read_dependency_inventory','resolve_default_channel_runtime','seed_builtin_hub_plugins','PluginManager.discover',
               'prepare_startup_plugins','_is_within','Path.stat','Path.resolve','realpath','_find_and_load',
               'plugin_install_lock','_dependency_environment','_recover_startup_transactions','_getfinalpathname_nonstrict']
        for line in read_lines(raw):
            if ' ' not in line: continue
            stack,n=line.rsplit(' ',1)
            if not n.isdigit():continue
            frames=stack.split(';')
            n=int(n)
            for name in names:
                if name in stack:weights[name]+=n
            for fn in set(frames):
                if ' (' in fn and not fn.startswith(('Thread.', '_worker ', '_WorkItem.', 'run (','_run_once','_run (','_bootstrap','_bootstrap_inner','_wait','wait (','select (','_poll','recv','_read','poll (','thread_body','run_forever','run_until_complete','_Proactor','Queue.get','_wait_for_tstate_lock')):
                    groups[fn]+=n
            for k in ('_capture_host_module_facts','dependency_metadata_identity'):
                if k in stack:
                    if k=='_capture_host_module_facts':
                        key='witness' if '_host_file_witness' in stack else 'resolve' if '_PathResolver' in stack else 'stdlib' if '_stdlib_modules' in stack else 'other'
                        sites[key]+=n
                    callers[' > '.join(x.split(' (')[0] for x in frames[-6:])]+=n
        print('HITS',i,json.dumps(weights))
        print('FACTS',i,dict(sites))
        print('WORK',i,groups.most_common(24))
        print('STACKS',i,callers.most_common(7))
        stats.append(len(groups))
    stats=[]
    for i in [1,2,3]:
        t=threading.Thread(target=inspect_host,args=(i,stats),daemon=True)
        t.start()
        trial(i,'A','probe')
        t.join(length+30)
    if not any(stats):raise RuntimeError('No profiles collected. See samples.jsonl for all timing runs.')
elif PHASE=='diagnose':
    details()
else:
    assert PHASE in ('cold','warm') and FIX.exists()
    values={k:[] for k in 'ABCD'}
    for i in range(TRIALS):
        order=['ABDC','BCAD','CDBA','DACB'][i%4]
        if PHASE=='warm':order=order[::-1]
        for v in order:
            values[v].append(run_one(i+1,v,PHASE))
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as out:
        print('###',PLATFORM,PHASE,'· medians in ms (8 matched blocks)',file=out)
        print('|phase|A default|B preload|C poll 50 ms|D both|',file=out)
        print('|---|---:|---:|---:|---:|',file=out)
        for field in ['published','connected','infoDone','chatLoad','input','send','sendPost','postModel','model','modelReply','reply']:
            def value(k):
                ns=[x[field] for x in values[k] if field in x]
                return statistics.median(ns) if ns else '–'
            print('|'+field+'|'+'|'.join(str(value(k)) for k in 'ABCD')+'|',file=out)
model.shutdown()
model.server_close()
