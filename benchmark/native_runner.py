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
JS=JS.replace('},45000);','},78000);')
JS=JS.replace('  const t = {document:',r'''  // CI-only replay of the packaged preload callback. Never load a different
  // module URL. loadConsole() is memoized, so the second call only kicks Chat.
  if (cfg.schedule) {
    window.__qpEarly = false;
    const frame = window.requestAnimationFrame.bind(window);
    const mark = performance.mark.bind(performance);
    let preload, started=false, fired=false;
    window.requestAnimationFrame = function(cb) {
      if (!started && String(cb).includes('qp:consoleBegin')) preload = cb;
      return frame(cb);
    };
    const fire = () => {
      if (fired || !preload) return;
      fired = true;
      window.__qpEarly = true;
      mark("qp:replay");
      preload(performance.now());
    };
    performance.mark = function(label, ...args) {
      if (label==="qp:consoleBegin" && !started) {
        started=true;
        window.requestAnimationFrame=frame;
        if(cfg.schedule==="L") setTimeout(fire,750);
      }
      if (fired && (label==="qp:consoleBegin" || label==="qp:consoleLoaded")) return;
      const result = mark(label, ...args);
      if ((label==="qp:consoleLoaded" && cfg.schedule==="J") ||
          (label==="qp:ready" && cfg.schedule==="Y")) queueMicrotask(fire);
      return result;
    };
  }
  const t = {document:''')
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
    # Only the sidecar process imports the benchmark package, as opposed to
    # WebView helpers. Match PID to the trace containing "publish" at the end.
    processes={}
    cycle=0
    while not stop_event.wait(.050):
        cycle+=1
        if not processes or cycle%10==0:
            for path in TRACE.glob("python-*.tsv"):
                with suppress(ValueError, psutil.Error, OSError):
                    pid=int(path.stem.split("-")[-1])
                    if pid not in processes:processes[pid]=psutil.Process(pid)
        for pid, child in tuple(processes.items()):
            try:
                mi=child.memory_info()
                peak.append([ms()-start,round(mi.rss/1048576,2),pid])
            except (psutil.Error,OSError):
                processes.pop(pid,None)

def memory_for_host(start,peak):
    for p in TRACE.glob('python-*.tsv'):
        if any(line.endswith("\tpublish") for line in read_lines(p)):
            pid=int(p.stem.split("-")[-1])
            samples=[row[:2] for row in peak if row[2]==pid]
            final={}
            with suppress(psutil.Error,OSError):
                mi=psutil.Process(pid).memory_info()
                final['backendEndMiB']=round(mi.rss/1048576,2)
                high=getattr(mi,'peak_wset',None)
                if high:final['windowsPeakAfterMiB']=round(high/1048576,2)
            return samples,final
    return [],{}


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
        return dict(key=key,sent=sent,end=end,status=r.status_code,valid=valid)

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
    cfg['schedule']=next((x for x in 'JLY' if x in ENV.get('QP_TRIAL','')),'')
    cfg['pause']=1000 if mode=='pause' else 0
    model.sink='/probe-'+secrets.token_hex(16)
    model.active=label
    cfg['sink']=f'http://127.0.0.1:{model.server_port}'+model.sink
    (ROOT/'window.js').write_text(JS.replace('__QP_CONFIG__',json.dumps(cfg)).replace('window.__qpEarly = cfg.early;', 'window.__qpEarly = cfg.early; window.__qpParallel = cfg.overlap;'),encoding='utf-8')
    fast = variant in ('C','D')
    env={**ENV,'QP_TEST_FAST':'1' if fast else '0','QP_DETAILS':'1' if profile else '0'}
    env['QP_TRACE_DIR']=str(TRACE)
    sampler=threading.Event()
    peak=[]
    record=None
    with (ROOT/'driver.log').open('w',encoding='utf-8') as logfile:
        start=ms()
        proc=subprocess.Popen([str(APP)],cwd=APP.parent,env=env,stdout=logfile,stderr=logfile)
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
                    # Measure the cost moved out of launch into first API use.
                    t['firstApiStart']=ms()-start
                    extra=api.api_request("GET","/api/envs/catalog",timeout=35)
                    t['firstApiEnd']=ms()-start
                    t['extrasStatus']=extra.status_code if len(extra.json()) else 0
                    if label.startswith(('cal-', 'skills-', 'profile-')):
                        again=api.api_request("GET","/api/envs/catalog",timeout=35)
                        t['repeatApiEnd']=ms()-start
                        assert again.status_code==200 and len(again.json())==len(extra.json())
                        for path in ("/api/tools","/api/agents/default/tools","/api/backups"):
                            assert api.api_request("GET",path,timeout=30).status_code==200
                        bad=httpx.post(base()+"/api/market/search",
                            json={"query":"probe","provider_pages":{"qp-cold-invalid":1}},
                            trust_env=False,timeout=25)
                        assert bad.status_code==400 and "qp-cold-invalid" in bad.text
                        t['routeCheck']=1
                    t['tailStart']=ms()-start
                    missing=httpx.get(base()+"/api/qp-probe-not-found",trust_env=False,timeout=35)
                    t['tailEnd']=ms()-start
                    t['missStatus']=missing.status_code
                except Exception as e:
                    print("API_CHECK_ERROR",label,type(e).__name__,str(e)[:130],flush=True)
                    t['routeCheck']=0
                    t.setdefault('probeEnd',ms()-start)
                t['afterProbes']=ms()-start
            if label.startswith("race-"):
                t["race"]=[f.result(timeout=80) for f in probes]
                executor.shutdown()
            sampler.set()
            peak,post_usage=memory_for_host(start,peak)
            t.update(post_usage)
            proc.wait(timeout=12)
            if mode=="sample": print("SAMPLE_LOCKS",trace_data(start,label))
            if profile:
                print('PROFILE',label,'resources',record['resources'],'scripts',record['scripts'],
                      'peak-backend-RSS-MiB',max((p[1] for p in peak),default=0))
            sample={'label':label,'platform':PLATFORM,'mode':mode,'variant':variant,'times':t,'network':reqs,
                    'requests':len(model.requests),'longtasks':record['long'],'resources':record['resources'],
                    'scripts':record['scripts'],'tours':record['tourCount'],'usage':peak,
                    'python':trace_data(start,label),'delay':delay}
            if profile: print('PYTHON',label,sample['python'])
            save(sample)
            if not prime and PHASE=='skill-check':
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

def configure(v, verify=False):
    ENV['QP_TRIAL']=v
    ENV['QP_SCAN_MODE']='verify' if verify else 'fast' if 'S' in v else 'base'
    ENV['QP_OVERLAP']='1' if 'M' in v else '0'
    return 'B' if 'E' in v else 'A'

LANE=PHASE
ENV['QP_STAGE_MODE']='C'
rows=[]
errors=[]
def problem(label,key,detail):
    errors.append([label,key,detail])
    print('PROBLEM',json.dumps(errors[-1]),flush=True)

def read_last():
    return json.loads(read_lines(OUT/'samples.jsonl')[-1])

def measure(i,v,kind):
    label=f'{kind}-{i}-{v}'
    restore()
    variant=configure(v,kind=='verify')
    try:
        t,_=window(label,variant,'pause' if kind=='typed' else 'gate',profile=kind=='profile')
        sample=read_last()
        p=sample['python']
        def ensure(ok,key,value=None):
            if not ok:problem(label,key,value)
        ensure('gcRestore' in p and 'gcRaise' in p and 'poll200' in t,'startup')
        ensure(('Q' in v)==('prioritized' in p),'order')
        initial=next((k.split(':',1)[-1] for k in p if k.startswith('initialThreshold:')),None)
        ensure(initial and 'resumedThreshold:'+initial in p,'resumed',initial)
        ensure(any(k.startswith('importThreshold:'+('30000:' if 'N' in v else '10000:')) for k in p),'threshold')
        ensure('restoreAt'+('phaseTwo' if 'B' in v else 'agents' if 'C' in v else 'publish') in p,'at')
        ensure(t.get('missStatus')==404,'miss',t.get('missStatus'))
        if kind=='typed': ensure(t['filled']-t['input']>=990,'pause')
        ensure(('E' in v)==('early' in t) and ('E' not in v or 'earlyDone' in t),'early')
        ensure(('W' in v)==('parallel' in t),'window')
        ensure(('R' in v)==('slim' in p),'routes')
        ensure(('M' in v)==('used' in t),'model')
        ensure(t['marketCode']==1,'providers',t['firstCount'])
        ensure(t['extrasStatus']==200 and t.get('routeCheck',1)==1,'extra',t['extrasStatus'])
        bg,pr,ready=p['background'],p['pluginsReady'],p['agentsReady']
        def marks(key,cutoff=10**9):
            return [list(map(int,k.split(':')[1:-1])) for k,ts in p.items()
                    if k.startswith(key+':') and ts<=cutoff]
        def number(key):
            return next((int(k.split(':')[-1]) for k in p if k.startswith(key+':')),0)
        def diff(a,b,source=p):
            return source[a]-source[b] if a in source and b in source else None
        def amount(name,index,until=10**9):
            return round(sum(z[index] for z in marks(name,until))/1000,2)
        admissions=len(marks('admit',pr))
        ensure(admissions==(0 if 'H' in v or 'T' in v else 4),'before',admissions)
        ensure(len(marks('admit'))>=4,'after',len(marks('admit')))
        ensure('marketReady' in p,'market-startup')
        if 'H' in v:ensure('marketStart' in p,'demand')
        if 'D' in v:ensure(number('deferred')>0,'schema')
        if 'R' in v:ensure('extrasEnd' in p,'extra-trigger')
        ensure(not marks('changed'),'changed')
        if kind=='verify':
            checks=marks('checked')
            ensure(len(checks)>=4 and all(row[0] for row in checks),'equivalence',checks)
            print("COMPARE",label,json.dumps(checks),flush=True)
        req,end=t['chatMake'],t['chatMakeHeaders']
        assert req<=end<=t['post']
        net=sample['network']
        early_errors=[(r[0],r[4]) for r in net if len(r)==5 and r[4]>=400 and r[2]<=t['reply']]
        if early_errors:print("EARLY_HTTP",label,json.dumps(early_errors),flush=True)
        if kind=='cal':
            print("TIMING",label,json.dumps(p),flush=True)
            print("NETWORK",label,json.dumps(net),flush=True)
        batches=marks('batch')
        first=marks('scan')
        row=dict(kind=kind,i=i,arm=v,
          spawn=t['spawnBackend'],window=t['windowBuilt'],prefix=p['packageStart'],
          compat=diff('compatEnd','compatBegin'),envLoad=diff('envDone','envLoaded'),pkg=diff('entry','packageStart'),
          routes=diff('apiInclude','apiImports'),app=diff('appImported','appImport'),imports=diff('publish','packageStart'),
          modules=number('size:publish'),schemas=number('deferred'),postModules=number('size:post'),publish=p['publish'],
          bg=bg,host=t['connected'],pre=pr,ready=ready,plugin=pr-bg,agent=ready-pr,
          seed=diff('channelBegin','background'),channel=diff('loaderBegin','channelBegin'),
          setup=diff('preparePlugins','loaderBegin'),prepare=diff('pluginsReady','preparePlugins'),
          earlyAdmit=admissions,admit=len(marks('admit')),ctx=amount('admit',1,pr),observe=amount('observe',0,pr),
          firstBatch=round(batches[0][3]/1000,2) if batches else None,firstMods=first[0][1] if first else 0,
          preScan=amount('batch',3,pr),replyScan=amount('batch',3,t['reply']),allScan=amount('batch',3),
          input=t['input'],send=t['send'],make=req,made=end,chat=end-req,
          wait=max(0,min(ready,end)-max(req,bg)),post=t['post'],toPost=t['post']-end,model=t['model'],
          reply=t['reply'],sendReply=t['sendReply'],postModel=t['postModel'],modelReply=t['modelReply'],
          lease=diff('leaseDone','lease'),auth=diff('authHeaders','auth',t),
          sendPost=t['sendPost'],validate=diff('validated','validate',t),used=int('used' in t),
          apiCalls=len([r for r in net if r[2]<=t['reply']]),httpErrors=len(early_errors),
          phaseTwo=p.get('phaseTwo'),backgroundDone=p.get('backgroundDone'),marketStart=p.get('marketStart'),
          marketReady=p.get('marketReady'),market=t['probeEnd']-t['probeStart'],queryAt=t['probeStart'],
          firstCount=t['firstCount'],four=t['marketCode'],extras=diff('firstApiEnd','firstApiStart',t),
          extraStart=p.get('extrasBegin'),extraImports=diff('extrasEnd','extrasBegin'),
          extraEarly=int(p.get('extrasBegin',10**9)<t['reply']),extraStatus=t['extrasStatus'],
          extraRepeat=diff('repeatApiEnd','firstApiEnd',t),routeCheck=t.get('routeCheck'),
          requests=sample['requests'],tours=sample['tours'])
        def gc_total(phase):
            for key in p:
                if key.startswith('cost:'+phase+':'):
                    return round(sum(map(int,key.split(':')[2:]))/1000,2)
        def overlap(lo,hi):
            if lo is None or hi is None:return None
            return round(sum(max(0,min(hi,ts+int(k.split(':')[1])/1000)-max(lo,ts)) for k,ts in p.items() if k.startswith('routing:')),2)
        row['rtDuringChannel']=overlap(p.get("channelBegin"),p.get("loaderBegin"))
        row['rtDuringWorker']=overlap(p.get("channelWorker"),p.get("channelEnd"))
        row['rtDuringWake']=overlap(p.get("channelEnd"),p.get("loaderBegin"))
        row['rtDuringAuth']=overlap(t.get("auth"),t.get("authHeaders"))
        row['rtAfterAuth']=overlap(t.get("authHeaders"),t["reply"])
        row['rtPost']=overlap(t["post"],t["model"])
        row['authStart']=t.get("auth")
        row['authEnd']=t.get("authHeaders")
        for phase in ('publish','resumed','post','beforeQuery','query'):
            row['gc_'+phase]=gc_total(phase)
        row['frozen']=number('frozen:resumed')
        row['restored']=int('gcStateOK' in p)
        ensure(row['restored']==1,'gc-state')
        ensure(('G' in v or 'F' in v)==('disabledGC' in p),'paused')
        ensure(('F' in v)==(row['frozen']>0),'permanent-generation',row['frozen'])
        ensure('reportSent' in p and 'routesWatched' in p,'diagnostics')
        memory=sample["usage"]
        def peak_to(until):
            return max((rss for stamp,rss in memory if stamp<=until),default=None)
        row.update(memPublish=peak_to(p['publish']),memReply=peak_to(t['reply']),memProbe=peak_to(t['afterProbes']),
                   memAfter=t.get("backendEndMiB"),winPeak=t.get("windowsPeakAfterMiB"),nMem=len(memory),
                   pubBG=bg-p['publish'],serverLife=diff('background','life'),pubLife=diff('life','publish'),
                   rtTotal=amount('routing',0,t['reply']),rtCount=len(marks('routing',t['reply'])),
                   rtAuth=amount('routing',0,t.get('authHeaders',0)),
                   rtChannel=round(sum(int(key.split(':')[1]) for key,stamp in p.items()
                      if key.startswith('routing:') and p.get('channelBegin',0)<=stamp<p.get('loaderBegin',0))/1000,2),
                   rtSetup=round(sum(int(key.split(':')[1]) for key,stamp in p.items()
                      if key.startswith('routing:') and p.get('loaderBegin',0)<=stamp<p.get('preparePlugins',0))/1000,2),
                   channelWork=diff('channelEnd','channelWorker'),channelWake=diff('loaderBegin','channelEnd'),
                   warmWork=diff('warmEnd','warmWorker'),zoneWork=diff('zoneEnd','zoneWorker'),
                   loadPlugin=diff('loaderDone','loaderBegin'),dispatchTotal=diff('builder','dispatch'),
                   ckpt=diff('checkpointOpen','checkpoint'),buildTotal=diff('built','builder'),
                   govWork=diff('governed','governor'),modelWork=diff('modelBuilt','modelBuild'),
                   skillWork=diff('skillsResolved','skillsStart'),kitWork=diff('sysPrompt','toolkit'),
                   promptWork=diff('middleware','sysPrompt'),afterBuilder=t['model']-p['built'] if 'built' in p else None,
                   postHandler=p['postConsole']-t['post'] if 'postConsole' in p else None)
        for name in ('published channelBegin channelWorker channelEnd loaderBegin loaderDone preparePlugins warm warmWorker warmEnd warmed zone zoneWorker zoneEnd zoned postConsole workspace leaseDone recorderReady queryRequest life restored migrationRead legacy defaultSetup poolMigrate qaSetup importRecovery providerBegin servicesBegin servicesReady factory backupBegin browserBegin fastEnd contextBegin dispatch dispatched preBuild builder built preExec exec activity inference skillLoad skillPreload buildImports thinking skillsStart skillsInit skillsResolved governor governed modelBuild modelBuilt scroll toolkit sysPrompt middleware agentNew agentDone checkpoint checkpointOpen gate gateDone').split():
            row['at_'+name]=p.get(name)
        row['at_lease']=p.get('lease')
        for key in ["bfStart","bfTool","bfCmd","bfSpecs","bfHooks","bfTracing","bfPrompt","bfModes","bfEnd","dbLook","dbTarget","dbStage","dbCreate","dbId","dbClose","dbMove","dbCommit","dbOpen","dbRecover","dbActive","sqlCreate","sqlSchema","sqlDone","sqlWal","ckGit","ckFs","ckConfig","ckBegin","ckEnd","ckRepo","ckPolicy","ckService","govLoad","govSave","govProbe","govDone"]:
            row['at_'+key]=p.get(key)
        by_router={}
        for key, stamp in p.items():
            if key.startswith('routerGroup:') and stamp<t['reply']:
                _,name,us,ns=key.split(':')
                group='auth' if stamp<t.get("authHeaders",0) else 'later'
                by_router.setdefault(group,{}).setdefault(name,0)
                by_router[group][name]+=int(us)
        if by_router:print('ROUTECOST',label,json.dumps(by_router,separators=(',',':')),flush=True)
        if kind=='cal':
            print("QUICK",label,json.dumps({k:row[k] for k in ['pubBG','rtTotal','gc_publish','frozen','nMem','memReply','memAfter','channelWork','ckpt','buildTotal','reply']}),flush=True)
        for name in 'document consoleBegin consoleLoaded early earlyDone ready infoBegin infoDone chatBegin chatLoaded filled hostInput chatLoad poll200'.split():
            row['ui_'+name]=t.get(name)
        row['restoredAt']=p.get('gcRestore')
        row['tail']=diff('tailEnd','tailStart',t)
        row['missStatus']=t.get('missStatus')
        row['rtGC']=round(sum(int(k.split(':')[2]) for k,s in p.items() if k.startswith('routeGC:') and s<t['reply'])/1000,2)
        pauses=[(s,int(k.split(':')[2])/1000,int(k.split(':')[1])) for k,s in p.items() if k.startswith('pause:')]
        row['gen2']=round(sum(us for s,us,g in pauses if s<t['reply'] and g==2),2)
        row['maxPause']=round(max((us for s,us,g in pauses if s<t['reply']),default=0),2)
        for name,a,b in [('imports',0,p['publish']),('pre',p['publish'],t['post']),('model',t['post'],t['model']),('display',t['model'],t['reply']),('after',t['reply'],t['probeEnd'])]:
            row['pause_'+name]=round(sum(max(0,min(b,s+dt)-max(s,a)) for s,dt,g in pauses),2)
        if any(c in v for c in 'JLY'):
            ensure('replay' in t and abs(t['early']-t['replay'])<100,'replay')
            anchor='ready' if 'Y' in v else 'consoleLoaded' if 'J' in v else 'consoleBegin'
            delta=t['early']-t[anchor]
            ensure((delta>=735 if 'L' in v else abs(delta)<120),'preload time',delta)
        row['longs']=len(sample['longtasks'])
        if kind=='profile':
            print("IMPORTCOST",json.dumps({k.rsplit(':',2)[0]:list(map(int,k.split(':')[-2:])) for k in p if k.startswith(('profile-','loaderCost:'))}),flush=True)
        if not rows:print('FIELDS',json.dumps(list(row)),flush=True)
        rows.append(row)
        print('COLDROW',json.dumps(list(row.values()),separators=(',',':')),flush=True)
        with (OUT/'cold.jsonl').open('a',encoding='utf-8') as f:print(json.dumps(row),file=f)
    finally:
        if RUNTIME.exists():stop()

def run(i,v,kind):
    try:measure(i,v,kind)
    except CollidedMark:
        print('COLLISION',kind,i,v,flush=True)
        measure(i,v,kind)

def design(arms,kind,n):
    order=[0]
    for j in range(1,len(arms)//2):order.extend([j,-j])
    order.append(len(arms)//2)
    for i in range(n):
        for j in order:run(i+1,arms[(j+i)%len(arms)],kind)

def summarize():
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as out:
        print('###',PLATFORM,LANE,'paired medians in ms',file=out)
        print('T is the current phase-two baseline. E preloads Chat, Q reorders routers, N raises the import threshold, C/B restore it at agent/market readiness.',file=out)
        print('|kind|arm|n|import|ready|input|create|POST to model|click to reply|launch to reply|paired saving|wins|first market|first optional API|',file=out)
        print('|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|',file=out)
        for kind in ['now','typed']:
            group=[r for r in rows if r['kind']==kind]
            for v in sorted(set(x['arm'] for x in group)):
                a=[x for x in group if x['arm']=='T']
                b=[x for x in group if x['arm']==v]
                d=[x['reply']-y['reply'] for x,y in zip(a,b)]
                med=lambda k:statistics.median(r[k] for r in b if r[k]!=None) if any(r[k]!=None for r in b) else "-"
                print('',kind,v,len(b),*(med(k) for k in ['imports','ready','input','chat','postModel','sendReply','reply']),
                    statistics.median(d),sum(z>0 for z in d),med('market'),med('extras'),'',sep='|',file=out)

setup()
run(0,'T','cal')
if LANE=='timing':
    for arm in ['TQEJ','TQEY','TQEL']:run(0,arm,'cal')
    design(['T','TQE','TQEJ','TQEL','TQEY','TNQE'],'now',6)
    design(['T','TQE','TQEJ','TQEL'],'typed',4)
    summarize()
    print('FINAL_ISSUES',json.dumps(errors),flush=True)
    model.shutdown()
    model.server_close()
    assert not errors,errors
    sys.exit(0)
elif LANE=='core':
    combo='TCQE'
    run(0,combo,'cal')
    design(['T','TE','TQ','TQE','TC','TCE','TCQ',combo],'now',8)
    design(['T','TE','TCQ',combo],'typed',4)
elif LANE=='confirm':
    combo='TQE'
    run(0,combo,'cal')
    design(['T','TE','TQ',combo],'now',4)
    design(['T','TE','TQ',combo],'typed',4)
    summarize()
    print('ISSUES',json.dumps(errors),flush=True)
    # Save a single conversation and replay its deep link with a fresh host
    # on each launch. No model request may be sent when reading history.
    restore()
    try:
        _,saved=window('seed',configure('T'),'gate')
        if not saved.get('path'):
            chats=Api().api_request('GET','/api/chats',timeout=30).json()
            assert len(chats)==1
            saved['path']='/chat/'+chats[0]['id']
        assert saved['path'].startswith('/chat/') and saved['path']!='/chat/new'
    finally:
        if RUNTIME.exists():stop()
    FIX=ROOT/'saved-conversation'
    shutil.copytree(HOME,FIX,symlinks=True,ignore=shutil.ignore_patterns('Singleton*','*.sock','*.socket','*.lock-wal'))
    for i in range(1,5):
        for v in (['T',combo] if i%2 else [combo,'T']):
            restore()
            try:
                t,_=window(f'history-{i}-{v}',configure(v),'history',history=saved)
                sample=read_last()
                errors_http=[(x[0],x[4]) for x in sample['network'] if len(x)==5 and x[4]>=400]
                print('HISTORY',json.dumps(dict(i=i,arm=v,reply=t['reply'],connected=t['connected'],earlyDone=t.get('earlyDone'),chat=t.get('chatBegin'),loaded=t.get('chatLoaded'),requests=sample['requests'],http=errors_http)),flush=True)
                assert sample['requests']==0 and ('E' in v)==('earlyDone' in t)
                assert ('Q' in v)==('prioritized' in sample['python'])
            finally:
                if RUNTIME.exists():stop()
    print('FINAL_ISSUES',json.dumps(errors),flush=True)
    model.shutdown()
    model.server_close()
    assert not errors,errors
    sys.exit(0)
elif LANE=='follow':
    combo='TNBQE'
    run(0,combo,'cal')
    design(['T','TN','TB','TNB','TQE','TNQE','TBQE',combo],'now',8)
    design(['T','TE','TBQE',combo],'typed',4)
    run(0,'T','profile')
else:
    raise ValueError(LANE)
PHASE='skill-check'

summarize()
print('ISSUES',json.dumps(errors),flush=True)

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
            assert 'gcRestore' in p and ('early' in t)==('E' in v)
            assert t['marketCode']==1 and t.get('routeCheck')==1 and t['extrasStatus']==200
            assert ('used' in t)==('M' in v) and not any(k.startswith('changed:') for k in p)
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
                if providers==['aliyun','clawhub','modelscope','qwenpaw']:break
                if time.monotonic()>=deadline:raise AssertionError(providers)
                time.sleep(.2)
            out=dict(label=label,i=i,v=v,extra=extra,pre=count,market=t['probeEnd']-t['probeStart'],providers=providers,flags=model.flags,
                     input=t['input'],host=t['connected'],ready=p['agentsReady'],send=t['send'],reply=t['reply'],
                     make=t['chatMakeHeaders']-t['chatMake'],beforePost=t['post']-t['chatMakeHeaders'],postModel=t['postModel'],
                     sendReply=t['sendReply'],toolRound=model.requests[1]-model.requests[0],lastReply=t['reply']-t['model']-(model.requests[1]-model.requests[0]),
                     skills=[z[3]-z[2] for z in sample['network'] if z[0].rstrip('/').endswith('/skills') and len(z)==5])
            print('SKILLCHECK',json.dumps(out),flush=True)
            with (OUT/'skill-check.jsonl').open('a',encoding='utf8') as f:print(json.dumps(out),file=f)
        finally:
            if RUNTIME.exists():stop()
    group=['T',combo]
    for i in range(1,3):
        for v in (group if i==1 else reversed(group)):
            try:trial(i,v,0 if i==1 else 30)
            except CollidedMark:
                print('REPEAT_COLLISION',i,v,'skill-check')
                trial(i,v,0 if i==1 else 30)
PHASE='race'
PROMPT='Hi DesktopPing'
for i,v in enumerate([combo,'T']):
    label=f'race-{i}-{v}'
    restore()
    try:
        try:
            t,_=window(label,configure(v),'gate')
        except CollidedMark:
            print('REPEAT_COLLISION',label,'race')
            if RUNTIME.exists():stop()
            restore()
            t,_=window(label,configure(v),'gate')
        p=read_last()['python']
        print('GATECHECK',json.dumps(dict(label=label,checks=t['race'],ready=p['agentsReady'],market=p['marketReady'],reply=t['reply'])),flush=True)
        if not all(x['valid'] and x['end']>=p['marketReady']-5 for x in t['race']): problem(label,'race',t['race'])
    finally:
        if RUNTIME.exists():stop()
print('FINAL_ISSUES',json.dumps(errors),flush=True)
model.shutdown()
model.server_close()
assert not errors,errors

