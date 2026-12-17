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
if sys.argv[1] in ('hubs','skill-check','immediate','follow'):JS=JS.replace('},45000);','},78000);')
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
    cfg['overlap']=ENV.get('QP_OVERLAP')=='1'
    cfg['pause']=1000 if mode=='pause' else 0
    model.sink='/probe-'+secrets.token_hex(16)
    model.active=label
    cfg['sink']=f'http://127.0.0.1:{model.server_port}'+model.sink
    (ROOT/'window.js').write_text(JS.replace('__QP_CONFIG__',json.dumps(cfg)).replace('window.__qpEarly = cfg.early;', 'window.__qpEarly = cfg.early; window.__qpParallel = cfg.overlap;'),encoding='utf-8')
    fast = variant in ('C','D')
    env={**ENV,'QP_TEST_FAST':'1' if fast else '0','QP_DETAILS':'1' if profile else '0'}
    if profile or PHASE in ('paths','snapshots','hubs','immediate','follow') or mode in ('sample','gate','probe','warmup'):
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
            if PHASE in ('hubs','immediate','follow') and not prime:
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
                    'python':trace_data(start,label) if profile or PHASE in ('paths','snapshots','hubs','immediate','follow') or mode in ('sample','gate','probe','warmup') else {},'delay':delay}
            if profile: print('PYTHON',label,sample['python'])
            save(sample)
            if not prime and PHASE not in ('immediate','follow'):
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

# Bits 1=one-capture parent reuse, 2=early Chat, 4=overlap model validation.
codes='ASBEMPQX'
def configure(v, check=False):
    bits=codes.index(v)
    ENV['QP_SCAN_MODE']='verify' if check else 'fast' if bits&1 else 'base'
    ENV['QP_OVERLAP']='1' if bits&4 else '0'
    return 'B' if bits&2 else 'A'

if PHASE in ('immediate','follow'):
    ENV['QP_STAGE_MODE']='C'
    setup()
    rows=[]
    issues=[]
    def trial(i,v,kind):
        label=f'{kind}-{i}-{v}'
        restore()
        flags=codes.index(v)
        variant=configure(v,kind=='verify')
        try:
            if kind=='warm':
                window('prime-'+label,'A','gate',prime=True)
                ensure_ready()
                time.sleep(1)
            t,_=window(label,variant,'pause' if kind=='typed' else 'gate')
            sample=json.loads(read_lines(OUT/'samples.jsonl')[-1])
            p=sample['python']
            assert 'gcRestore' in p and 'gcRaise' in p and 'poll200' in t
            if kind=='typed': assert t['filled']-t['input']>=990
            if flags&2: assert 'earlyDone' in t
            assert bool(flags&2)==('early' in t)
            bg,pr,ready=p['background'],p['pluginsReady'],p['agentsReady']
            def marks(name):
                return [list(map(int,key.split(':')[1:-1])) for key,ts in p.items()
                        if key.startswith(name+':') and ts<=pr]
            scans=marks('scan')
            batches=marks('batch')
            comp=marks('compare')
            checked=marks('checked')
            admits=marks('admit')
            assert len(admits)==4 and all(k[0]==1 for k in admits),admits
            assert len(batches)>=4 and len(batches)==len(comp),(batches,comp)
            fast=bool(flags&1)
            if kind=='verify':
                print('MATCH17',json.dumps([label,checked,scans]),flush=True)
                if len(checked)<4 or not all(k[0] for k in checked):issues.append(('check',label,checked))
            if marks('changed'):issues.append(('change',label))
            if not scans or scans[0][0]!=int(fast):issues.append(('mode',label,scans[:1]))
            if bool(flags&4)!=('used' in t):issues.append(('reuse',label))
            if t['firstCount']!=4:issues.append(('market',label,t['firstCount']))
            catalog=Api().api_request('GET','/api/market/providers',timeout=18)
            assert sorted(x['key'] for x in catalog.json())==['aliyun','clawhub','modelscope','qwenpaw']
            sel=[x for x in scans if x[0]==int(fast)]
            first=sel[0] if sel else [0]*15
            def us(collection,index):
                return round(sum(a[index] for a in collection)/1000,2)
            net=sample['network']
            req,end=t['chatMake'],t['chatMakeHeaders']
            assert req<=end<=t['post']
            estimates=[r for r in net if r[0].rstrip('/').endswith('/thinking') and end<=r[2]<=t['post']]
            if i==0:
                print('MARKS17',label,json.dumps(p),flush=True)
                print('NETWORK17',label,json.dumps(net),flush=True)
            row=dict(kind=kind,i=i,arm=v,host=t['connected'],bg=bg,pre=pr,ready=ready,
                prefix=p['packageStart'],importMs=p['publish']-p['packageStart'],
                plugin=pr-bg,other=ready-pr,ctx=us(admits,1),capture=us(batches,3),
                first=round(batches[0][3]/1000,2),mods=first[1],origins=first[2],stdlib=first[3],facts=first[4],
                known=us(sel,5),resolve=us(sel,6),classify=us(sel,7),construct=us(sel,8),witness=us(sel,9),
                parent=us(sel,10),recheck=us(sel,11),calls=first[12],hits=first[13],dirs=first[14],
                worker=us(comp,2),record=us(comp,3),copy=us(comp,4),diff=us(comp,5),
                firstKnown=round(first[5]/1000,2),firstResolve=round(first[6]/1000,2),
                firstClassify=round(first[7]/1000,2),firstConstruct=round(first[8]/1000,2),
                firstWitness=round(first[9]/1000,2),firstParent=round(first[10]/1000,2),
                input=t['input'],send=t['send'],make=req,made=end,chat=end-req,
                overlap=max(0,min(ready,end)-max(req,bg)),post=t['post'],toPost=t['post']-end,
                reply=t['reply'],sendReply=t['sendReply'],model=t['model'],postModel=t['postModel'],
                modelReply=t['modelReply'],lease=p.get('leaseDone',0)-p.get('lease',0),
                hostInput=t['input']-t['connected'],sendPost=t['sendPost'],firstCount=t['firstCount'],
                prefetch=t.get('modelStart'),prefetchDone=t.get('modelDone'),used=int('used' in t),
                validate=t['validate'],checked=t['validated'],validation=t['validated']-t['validate'],
                beforeCheck=t['validate']-end,afterCheck=t['post']-t['validated'],think=len(estimates),
                tours=sample['tours'],visits=sample['requests'],batches=len(batches))
            if not rows:print('COLS17',json.dumps(list(row)),flush=True)
            rows.append(row)
            print('ROW17',json.dumps(list(row.values()),separators=(',',':')),flush=True)
            with (OUT/'study.jsonl').open('a',encoding='utf-8') as f:print(json.dumps(row),file=f)
        finally:
            if RUNTIME.exists():stop()
    def run(i,v,kind):
        for attempt in range(2):
            try:
                trial(i,v,kind)
                return
            except CollidedMark:
                if attempt:raise
                print('REPEAT_COLLISION',i,v,kind)
    def design(arms,kind,n):
        # Williams design balances position and first-order carryover.
        seq=[0]
        for j in range(1,len(arms)//2):seq.extend([j,-j])
        seq.append(len(arms)//2)
        for i in range(n):
            for j in seq:
                run(i+1,arms[(i+j)%len(arms)],kind)
    run(0,'A','prime')
    run(0,'X','verify')
    if PHASE=='immediate':
        design(codes,'now',8)
    else:
        design('ASBX','typed',8)
        design('ABMQ','warm',4)
    run(1,'X','verify')
    print('ISSUES17',json.dumps(issues),flush=True)
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as out:
        print('###',PLATFORM,PHASE,'paired medians in milliseconds',file=out)
        print('A baseline, S parent reuse, B preload Chat, M overlap validation, E S+B, P S+M, Q B+M, X S+B+M. All four hub plugins load normally. Mock stream.',file=out)
        print('|scenario|arm|n|plugin|ready|input|chat|validate|click to reply|reply|paired saving|wins|',file=out)
        print('|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',file=out)
        for kind in ('now','typed','warm'):
            for v in codes:
                a=[r for r in rows if r['arm']=='A' and r['kind']==kind]
                b=[r for r in rows if r['arm']==v and r['kind']==kind]
                if not b:continue
                d=[u['reply']-w['reply'] for u,w in zip(a,b)]
                print('',kind,v,len(b),*(statistics.median(r[k] for r in b) for k in ('plugin','ready','input','chat','validation','sendReply','reply')),
                      statistics.median(d),sum(t>0 for t in d),'',sep='|',file=out)
    PHASE='skill-check' if PHASE=='follow' else 'done'

if PHASE=='skill-check':
    # All test skills exist only under the runner's disposable profile.
    ENV['QP_STAGE_MODE']='C'
    if not FIX.exists():setup()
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
            t,_=window(label,configure(v),'gate')
            sample=json.loads(read_lines(OUT/'samples.jsonl')[-1])
            p=sample['python']
            assert 'gcRestore' in p and ('early' in t)==(v=='X')
            assert ('used' in t)==(v=='X') and not any(k.startswith('changed:') for k in p)
            count=sum(k.startswith('admit:') and ts<=p['pluginsReady'] for k,ts in p.items())
            assert count==4,count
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
                if providers==['aliyun','clawhub','modelscope','qwenpaw']:break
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
    for i in range(1,5):
        for v in ('AX' if i%2 else 'XA'):
            try:trial(i,v,0 if i<=2 else 30)
            except CollidedMark:
                print('REPEAT_COLLISION',i,v,'skill-check')
                trial(i,v,0 if i<=2 else 30)
if sys.argv[1] in ('immediate','follow'):
    assert not issues,issues
model.shutdown()
model.server_close()
