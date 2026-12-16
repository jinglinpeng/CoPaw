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
        return body

    def _stream_text(self, text):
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

def native():
    items = {}
    for line in read_lines(NATIVE):
        pid, timestamp, name = line.split('\t')
        items[name] = (int(pid),int(timestamp))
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
    if profile or mode=='sample':
        env['QP_TRACE_DIR']=str(TRACE)
    sampler=threading.Event()
    peak=[]
    record=None
    with (ROOT/'driver.log').open('w',encoding='utf-8') as logfile:
        start=ms()
        proc=subprocess.Popen([str(APP)],cwd=APP.parent,env=env,stdout=logfile,stderr=logfile)
        if profile:
            threading.Thread(target=capacity,args=(sampler,peak,start),daemon=True).start()
        try:
            until=time.monotonic()+65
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
                assert len(model.requests)==(2 if double else 1),model.requests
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
            proc.wait(timeout=12)
            if mode=="sample": print("SAMPLE_LOCKS",trace_data(start,label))
            if profile:
                print('PROFILE',label,'resources',record['resources'],'scripts',record['scripts'],
                      'peak-process-RSS-MiB',max((p[1] for p in peak),default=0))
            sample={'label':label,'platform':PLATFORM,'mode':mode,'variant':variant,'times':t,'network':reqs,
                    'requests':len(model.requests),'longtasks':record['long'],'resources':record['resources'],
                    'scripts':record['scripts'],'tours':record['tourCount'],'usage':peak,
                    'python':trace_data(start,label) if profile else {},'delay':delay}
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

if PHASE=='smoke':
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
