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
JS=JS.replace("  boot();",r"""
  // Isolated GitHub test WebView only, no instrumented code in the app.
  if (!cfg.init) {
    const arm = cfg.lane.endsWith('5') ? 'TQE5' : cfg.lane;
    const clock = (k) => {if (!t[k]) t[k]=Date.now()};
    const later=window.setTimeout.bind(window);
    const base=window.fetch.bind(window);
    let pending=null, used=false, check="", initHeaders, timeouts=0, attempts=0;
    const same = (a,b) => {
      const left=new Headers(a),right=new Headers(b);
      let ok=true;
      left.forEach((v,k)=>{if(right.get(k)!==v)ok=false});
      right.forEach((v,k)=>{if(left.get(k)!==v)ok=false});
      return ok;
    };
    const frame=window.requestAnimationFrame.bind(window);
    if (arm==="TQE4") {
      window.requestAnimationFrame=function(cb){
        if(String(cb).includes("qp:consoleBegin")) {
          window.requestAnimationFrame=frame;
          return frame(ts=>{ clock("frameReady");later(()=>{clock("frameDeferred");cb(performance.now())},800) });
        }
        return frame(cb);
      }
    }
    // This SDK's sleep hands a Promise resolver to setTimeout. No other timeout
    // is altered, and only the first matching one after JSON creation is eligible.
    window.setTimeout=function(cb,ms,...args){
      if (ms===100 && t.created && !t.finalPost && typeof cb==="function" &&
          Function.prototype.toString.call(cb).includes("[native code]")) {
        timeouts++;
        if(!t.timerSet) {
          clock("timerSet");
          const short=arm==="TQE1"||arm==="TQE3"||arm==="TQE6";
          if(short)clock("shortened");
          return later(function(...values){clock("timerFire");return cb.apply(this,values)},short?0:ms,...args);
        }
      }
      return later(cb,ms,...args);
    };
    function interceptJSON(res,fn){
      if(res.ok) {
        const json=res.json.bind(res);
        res.json=()=>json().then(val=>{fn(val);return val});
      }
      return res;
    }
    window.fetch=function(url,opts){
      let u;
      try{u=new URL(typeof url==='string'?url:(url.url||String(url)),location.href)}
      catch {return base(url,opts)}
      const method=String(opts?.method||url.method||'GET').toUpperCase();
      if(method==="POST" && u.pathname.endsWith("/api/chats") && t.send && !t.created) {
        return base(url,opts).then(res=>interceptJSON(res,chat=>{
          clock("created");
          if(!chat?.id)return;
          check=u.origin+u.pathname+"/"+encodeURIComponent(chat.id)+"/thinking";
          if(["TQE2","TQE3","TQE5","TQE6"].includes(arm)){
            initHeaders=new Headers(opts?.headers);
            initHeaders.delete('content-type');
            if(!initHeaders.has('X-Agent-Id'))initHeaders.set('X-Agent-Id','default');
            clock("prefetch");
            pending=base(check,{method:"GET",headers:initHeaders}).then(r=>{
              clock("prefetched");
              if(r.ok && (arm==="TQE5"||arm==="TQE6")){
                // Exercise actual decoding in parallel. Keep this exact response and body
                // for a single matching consumer. A rejection remains an error.
                const parsed=r.json().then(value=>{clock("preBody");return value});
                parsed.catch(()=>{});
                r.json=()=>parsed;
              }
              return r
            },()=>null);
          }
        }));
      }
      if (method==="GET" && !t.finalPost && u.href===check) {
        attempts++;
        if(t.timerFire && !t.checked) {
          clock("checked");
          let p;
          if (pending && same(opts?.headers,initHeaders) && !opts?.signal?.aborted) {
            p=pending.then(r=>{
              if(!r?.ok || opts?.signal?.aborted)return base(url,opts);
              used=true;clock("consumed");return r;
            });
          } else p=base(url,opts);
          return p.then(r=>{clock("checkHeaders");return interceptJSON(r,body=>{
            clock("checkBody");
            if(body?.provider_id==="integ-mock-llm" && body?.model==="mock-model")clock("correctModel");
          })});
        }
      }
      if(method==="POST" && u.pathname.endsWith("/api/console/chat")){
        clock("finalPost");
        if(timeouts===1)clock("oneTimer");
        if(attempts===1)clock("oneCheck");
        if(used)clock("usedCheck");
      }
      return base(url,opts);
    };
    const original=history.replaceState.bind(history);
    history.replaceState=function(...args){
      const z=original(...args);
      if(t.created && !t.finalPost && /\/chat\/[^/]+/.test(location.pathname))clock("moved");
      return z;
    };
    let last=0,gap=0;
    function tick() {
      if(t.finalPost||finished)return;
      const now=Date.now();
      if(t.created && last) {
        const delta=now-Math.max(last,t.created);
        if(delta>gap) {gap=delta;t.gapStart=Math.max(last,t.created);t.gapEnd=now}
      }
      last=now;
      frame(tick);
    }
    frame(tick);
    try{new PerformanceObserver(list=>{
      for(const e of list.getEntries()){
        if(e.name===check && t.created && !t.netEnd){
          const epoch=performance.timeOrigin || Date.now()-performance.now();
          t.netBegin=Math.round(epoch+e.startTime);
          t.netEnd=Math.round(epoch+e.responseEnd);
        }
      }
    }).observe({entryTypes:['resource']})}catch{}
  }
  boot();""")
assert 'clock("oneTimer")' in JS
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
        for line in lines[-20:]:
            if not re.search('token|secret|password|api_key|authorization|bearer|cookie|key=',line,re.I):
                print(line[:285])

def trace_data(start, label):
    spans = {}
    for p in TRACE.glob('python-*.tsv'):
        marks = {}
        for line in read_lines(p):
            if '\t' not in line: continue
            n,k = line.split('\t',1)
            if k in ('postConsole','workspace') and k in marks:continue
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
                c=child.cpu_times()
                peak.append([ms()-start,round(mi.rss/1048576,2),pid,round(c.user*1000,3),round(c.system*1000,3)])
            except (psutil.Error,OSError):
                processes.pop(pid,None)

def memory_for_host(start,peak):
    for p in TRACE.glob('python-*.tsv'):
        if any(line.endswith("\tpublish") for line in read_lines(p)):
            pid=int(p.stem.split("-")[-1])
            samples=[row[:2] for row in peak if row[2]==pid]
            final={'cpu':[[r[0],r[3],r[4]] for r in peak if r[2]==pid]}
            with suppress(psutil.Error,OSError):
                final['pidBorn']=round(psutil.Process(pid).create_time()*1000)-start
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
    cfg['lane']=ENV.get('QP_TRIAL','')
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
            assert ('poll50' if fast else 'poll200') in n,n
            t={k:int(v-start) for k,v in record['times'].items()}
            t.update({k:ts-start for k,(_,ts) in n.items()})
            t['launchReturn']=launched
            with suppress(psutil.Error, OSError):
                t['windowBorn']=round(psutil.Process(proc.pid).create_time()*1000)-start
            if not previous:
                t['published']=RUNTIME.stat().st_mtime_ns//1000000-start
            perf = record.get('perf', {})
            for key in ('spans','loaf'):
                for segment in perf.get(key, []):
                    segment[0] -= start
                    if key=='loaf':
                        if segment[2]:segment[2]-=start
                        if segment[3]:segment[3]-=start
                        for part in segment[4]:
                            part[0]-=start
            if not prime:
                v = perf.get('visual',{})
                assert v.get('log') and any(x[0]=='page' for x in v['log']), 'no page measurements'
                ui = perf.pop('ui',None)
                if ui:
                    payload = json.dumps(ui,separators=(',',':'))
                    for pos in range(0,len(payload),6200):
                        print('RENDER',label,pos,payload[pos:pos+6200],flush=True)
                print('PERF',label,json.dumps(perf,separators=(',',':')),flush=True)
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
                    if not prime:
                        again=api.api_request("GET","/api/envs/catalog",timeout=35)
                        t['repeatApiEnd']=ms()-start
                        assert again.status_code==200 and len(again.json())==len(extra.json())
                        for path in ("/api/tools","/api/agents/default/tools","/api/backups"):
                            key=path.rsplit("/",1)[-1] if not path.startswith("/api/agents") else "scopedTools"
                            t[key+"Start"]=ms()-start
                            assert api.api_request("GET",path,timeout=30).status_code==200
                            t[key+"End"]=ms()-start
                            assert api.api_request("GET",path,timeout=30).status_code==200
                            t[key+"Again"]=ms()-start
                        bad=httpx.post(base()+"/api/market/search",
                            json={"query":"probe","provider_pages":{"qp-cold-invalid":1}},
                            trust_env=False,timeout=25)
                        assert bad.status_code==400 and "qp-cold-invalid" in bad.text
                        wrong=httpx.post(base()+'/api/envs/catalog',trust_env=False,timeout=25)
                        assert wrong.status_code==405
                        t['endCommands']=ms()-start
                        print('EXTRA_CHECK',label,again.status_code,bad.status_code,wrong.status_code,flush=True)
                        t['routeCheck']=1
                    t['tailStart']=ms()-start
                    missing=httpx.get(base()+"/api/qp-probe-not-found",trust_env=False,timeout=35)
                    t['tailEnd']=ms()-start
                    t['missStatus']=missing.status_code
                except Exception as e:
                    print("API_CHECK_ERROR",label,type(e).__name__,str(e)[:130],flush=True)
                    t['routeCheck']=0
                    t.setdefault('probeEnd',ms()-start)
                t['beforeClient']=ms()-start
                try:
                    api.api_request('GET','/api/market/providers',headers={'x-qp-timing':'session'},timeout=35)
                except Exception as exc:
                    print("CLIENT_ERROR",type(exc).__name__,flush=True);time.sleep(.3);tail()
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
            if profile and not prime: print('PYTHONCOUNT',label,len(sample['python']))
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
    layout = "list" if v=="TQE" else "raw" if "h" in v else "zip" if "z" in v else ""
    ENV['QP_LAYOUT']=layout
    if layout in ("raw","zip"):
        ENV['QP_BENCH_BUNDLE'], ENV['QP_BENCH_SHA'] = archives[layout]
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
    ENV['QP_OBJECTS']='0'
    ENV['QP_MAP']='1' if kind=='trace' else '0'
    (TRACE/'contract.json').unlink(missing_ok=True)
    for f in TRACE.glob('modules-*.json'): f.unlink()
    try:
        t,_=window(label,variant,'pause' if kind=='typed' else 'gate',profile=kind=='trace')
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
            return source[a]-source[b] if source.get(a) is not None and source.get(b) is not None else None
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
        for k in ('entry','compatBegin','compatEnd','envBegin','envLoaded','envDone','uvicorn','appImport','fastapiBegin','fastapiEnd','routersBegin','apiImports','apiInclude','routersEnd','fastapi','appImported'):
            row[k]=p.get(k)
        if kind=='trace':
            assert number('loaderCost') and len(list(OUT.glob(label+'-imports.tsv')))==1
            row['loader']=number('loaderCost')/1000
            row['codeN']=next(int(k.split(':')[1]) for k in p if k.startswith('loaderCost:'))
        else:
            row['loader']=row['codeN']=None
        for key in ('launchReturn windowBorn desktop buildWindow pidBorn frameReady frameDeferred created moved timerSet timerFire shortened checked checkHeaders checkBody correctModel prefetch prefetched preBody consumed finalPost oneTimer oneCheck usedCheck netBegin netEnd gapStart gapEnd').split():
            row[key]=t.get(key)
        for key,hi,lo in [('buildWindowMs','window','buildWindow'),('setupMs','buildWindow','desktop'),('spawnGap','spawn','window'),
                          ('beforePkg','prefix','spawn'),('createMs','created','made'),('beforeTimer','timerSet','created'),('timerMs','timerFire','timerSet'),
                          ('resumeMs','checked','timerFire'),('readModel','checkBody','checked'),('finishMs','post','checkBody'),
                          ('networkMs','netEnd','netBegin'),('preCheck','prefetched','prefetch'),('rafGap','gapEnd','gapStart')]:
            row[key]=diff(hi,lo,row)
        selected=[(a,b,c,d[0] if len(d) else None) for a,b,c,*d in net if c>=req and c<=t['post'] and (a.endswith('/thinking') or a.endswith('/chats') or a.endswith('/console/chat'))]
        row['realChecks']=sum(a.endswith('/thinking') for a,b,c,d in selected)
        if kind=='cal' or not t.get("correctModel") or (v in ('TQE2','TQE3','TQE5','TQE6') and 'usedCheck' not in t):
            print("DIAG",label,json.dumps([selected,{k:row[k] for k in ('created','timerSet','timerFire','checked','correctModel','prefetch','usedCheck','oneCheck','oneTimer')}]),flush=True)
        print("TURN_NET",label,json.dumps([r for r in net if req<=r[2]<=t["reply"]],separators=(',',':')),flush=True)
        cpu=t['cpu']
        ensure(len(cpu)>8,'cpu',len(cpu))
        for milestone in ('prefix','entry','apiImports','apiInclude','publish','ready','post','model','reply'):
            target=row[milestone]
            near=min(cpu,key=lambda z:abs(z[0]-target))
            row['cpuOffset_'+milestone]=near[0]-target
            row['cpuUser_'+milestone]=near[1]
            row['cpuSys_'+milestone]=near[2]
        sliced=[z for z in cpu if row['prefix']<=z[0]<=row['publish']]
        row['cpuInterval']=sliced[-1][0]-sliced[0][0]
        row['cpuUser']=round(sliced[-1][1]-sliced[0][1],3)
        row['cpuSys']=round(sliced[-1][2]-sliced[0][2],3)
        row['cpuShare']=round(100*(row['cpuUser']+row['cpuSys'])/row['cpuInterval'],1)
        details={k:stamp for k,stamp in p.items() if k.startswith(('counts:', 'heap:', 'full:', 'normal:', 'lateState:', 'firstUse:', 'pause:', 'ckReady','ckFailed','ckScheduled','holdingFull','batch:','work:','req:','nmod:','opened:','schemaDigest:','schemaIssue:','remaining:','afterMod:','rebuild:'))}
        print('SPANS',label,json.dumps(details,separators=(',',':')),flush=True)
        ensure(t.get('correctModel') and t.get('oneTimer') and bool(t.get('usedCheck'))==v.endswith('5') and (not v.endswith('5') or bool(t.get('preBody'))),'model-view')
        ensure(('I' in v)==('ckReady' in p) and 'ckFailed' not in p,'preload-checkpoint')
        ensure(('X' in v or 'V' in v)==('holdingFull' in p),'post-gc')
        ensure(any(k.startswith('lateState:'+initial+':') for k in p),'restored-at-check')
        ensure(any(k.startswith('counts:publish:') for k in p),'snapshot')
        row.update(ckScheduled=p.get('ckScheduled'),ckReady=p.get('ckReady'),beforeClient=t.get('beforeClient'),clientDone=t.get('afterProbes'),
            lateAio=number('lateState'),firstUse=number('firstUse')/1000,ckInit=int('ckBegin' in p))
        ensure(row['firstUse']>0,'client')
        for stage in ['env','publish','agents','post','beforeQuery','phaseTwo']:
            row['count_'+stage]=next((int(k.split(':')[-1]) for k in p if k.startswith('nmod:'+stage+':')),None)
        row['slots']=next((int(k.split(':')[1]) for k in p if k.startswith('remaining:')),None)
        row['nAfter']=next((int(k.split(':')[1]) for k in p if k.startswith('afterMod:')),None)
        row['digest']=next((k for k in p if k.startswith(('schemaDigest:','schemaIssue:'))),None)
        for key in ('tools','scopedTools','backups'):
            row[key+'At']=t.get(key+'Start')
            row[key+'First']=diff(key+'End',key+'Start',t)
            row[key+'Second']=diff(key+'Again',key+'End',t)
        row['firstEnvAt']=t.get('firstApiStart')
        row['endCommands']=t.get('endCommands')
        if kind=='trace':
            contract=TRACE/'contract.json'
            if contract.is_file():
                schemas[label]=json.loads(contract.read_text(encoding='utf8'))
            print('CHECK_SCHEMA',label,row['digest'],flush=True)
            maps=list(TRACE.glob('modules-*.json'))
            if len(maps)==1:
                data=json.loads(maps[0].read_text(encoding='utf8'))
                shutil.copyfile(maps[0],OUT/(label+'-modules.json'))
                marks=('env','publish','agents','post','beforeQuery','phaseTwo','after')
                for k in marks:
                    print('MOD_COUNT',v,k,len(data.get(k,())),flush=True)
                snapshots[v]=data
        edge = {k:v for k,v in p.items() if k.startswith('edge_')}
        print('EDGE', label, json.dumps(edge,separators=(',',':')),flush=True)
        flow = []
        for k, at in p.items():
            if k.startswith('wire:') and at <= t['reply']:
                _,idx,channel,verb,path = k.split(':',4)
                flow.append([int(channel),verb,path,at,p.get('sent:'+idx)])
        beats = sorted(v for k,v in p.items() if k.startswith('tick:') and v<=t['reply'])
        gaps = [[a,b] for a,b in zip(beats, beats[1:]) if b-a>45]
        print('FLOW',label,json.dumps(dict(server=flow, ui=[q for q in net if q[2]<=t['reply']], gaps=gaps),separators=(',',':')),flush=True)
        records=next(k.split(':') for k in p if k.startswith('loaded:'))
        row.update(hits=int(records[1]), calls=int(records[2]), codeMS=int(records[3])/1000)
        for k in ('alloc','configView'):
            for suffix in ('Issue','Begin','End','Load'):
                row[k+suffix] = t.get(k+suffix)
        xr=bool(row['configViewLoad'] and row['allocLoad'])
        ensure(xr==('x' in v),'delivery',list((row['configViewLoad'],row['allocLoad'])))
        ensure(('h' in v or 'z' in v)==(row['hits']>1500),'layout',row['hits'])
        ensure('edge_create_POST' in edge and 'edge_view_GET' in edge and 'edge_submit_POST' in edge,'asgi')
        ensure('edge_firstHook' in edge and 'edge_bundleEnd' in edge,'boot')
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

import itertools
print('CALCPU',platform.python_version(),platform.processor(),flush=True)
try:
    if PLATFORM=='Windows':
        name=subprocess.check_output(['powershell.exe','-NoProfile','-Command','(Get-CimInstance Win32_Processor | Select-Object -First 1).Name'],text=True,timeout=20).strip()
    elif PLATFORM=='Darwin':
        name=subprocess.check_output(['sysctl','-n','machdep.cpu.brand_string'],text=True,timeout=10).strip()
    else:name=next(l.split(':',1)[1].strip() for l in Path('/proc/cpuinfo').read_text().splitlines() if l.startswith('model name'))
    print('PROCESSOR',name[:100])
except Exception as ex: print('NO_CPU_BRAND',type(ex).__name__)
def calibrate(tag):
    # Fixed interpreter work outside the launch. Keep out of benchmark totals.
    runtimes=[]
    for i in range(4):
        before=time.perf_counter_ns()
        total=sum(((x*17)%509)^x for x in range(1200000))
        runtimes.append(round((time.perf_counter_ns()-before)/1e6,2))
    print('INTERPRETER',json.dumps([tag,total,runtimes]),flush=True)
calibrate('before')
setup()
run(0,'TQE','cal')
print('SEED_REPOS',len(list(FIX.rglob("shadow.git"))),flush=True)
# Install only the repository created by the seeded calibration run.
for path in HOME.rglob("shadow.git"):
    dst=FIX/path.parent.relative_to(HOME)
    if not (dst/'shadow.git').exists():
        shutil.copytree(path.parent,dst,symlinks=True,dirs_exist_ok=True)
print('EXISTING_REPOS',len(list(FIX.rglob('shadow.git'))),flush=True)
assert len(list(FIX.rglob('shadow.git')))==1
# Use the exact compressed entries already in the verified installation.
# The calibration run contributes names only, never compiled user code.
import hashlib
import marshal
import zlib
lab = Path('probe')
pyz_name, toc = json.loads((lab/'layout.json').read_text(encoding='utf8'))
selected = (TRACE/'modules-used.txt').read_text(encoding='utf8').splitlines()
packed = {}
with (lab/pyz_name).open('rb') as file:
    for name in selected:
        if name not in toc or toc[name][0] not in (0, 1):
            continue
        _, offset, size = toc[name]
        file.seek(offset)
        packed[name] = file.read(size)
assert len(packed)>1500
archives = {}
for method in ('zip','raw'):
    data=marshal.dumps(packed if method=='zip' else {k:zlib.decompress(b) for k,b in packed.items()})
    file=lab/('first-import-'+method)
    file.write_bytes(data)
    archives[method]=(str(file.resolve()), hashlib.sha256(data).hexdigest())
    print('STARTUP_SET',method,len(packed),len(data),archives[method][1],flush=True)
del packed, data
# Paired complete 2^4 matrix. Reverse the order in block 2.
# Confirm the combined change separately with AB/BA pairs.
def flags(mask):
    return ''.join(x for i,x in enumerate('amso') if mask & (1<<i))

def combo(mask):
    return 'TQEX'+flags(mask)+'5'

if PHASE=='replicate':
    # A separate machine for verification of the smaller change, both
    # without model prefetch and with the previously measured startup bundle.
    arms=['TQEX','TQEXam','TQEXh5','TQEXham5']
    design(arms,'now',8)
    design(arms[:2],'typed',6)
    traced=(arms[0],arms[-1])
else:
    arms=[combo(i) for i in range(16)]
    order=[0,15,9,6,3,12,10,5,4,11,2,13,7,8,14,1]
    for i,seq in enumerate((order,order[::-1]),1):
        for j in seq:
            run(i,arms[j],'now')
    for i in range(3,9):
        for j in ([15,0] if i%2 else [0,15]):
            run(i,arms[j],'now')
    for i in range(1,3):
        for j in ([0,3,15,8] if i==1 else [8,15,3,0]):
            run(i,'TQEXv'+flags(j)+'5','inspect')
    traced=('TQEX5','TQEXamso5')
snapshots={}
schemas={}
for i,v in enumerate(traced,1):
    run(i,v,'trace')
    data=snapshots.get(v,{})
    for stage in ('env','publish','agents','post','beforeQuery','after'):
        print('COVERAGE',v,stage,len(data.get(stage,())),flush=True)
    src=next(OUT.glob('trace-*-'+v+'-imports.tsv'))
    groups={}
    for line in read_lines(src)[2:]:
        fields=line.split('\t')
        if len(fields)<3:continue
        name=fields[0]
        group='.'.join(name.split('.')[:2]) if name.startswith('qwenpaw.') else name.split('.')[0]
        groups[group]=groups.get(group,0)+int(fields[1])
    print('ORIGINS',v,json.dumps(sorted(groups.items(),key=lambda item:-item[1])[:35]),flush=True)
for stage in ('publish','beforeQuery','after'):
    left,right=[set(snapshots.get(v,{}).get(stage,())) for v in traced]
    print('EQUAL_SET',stage,len(left),len(right),sorted(left-right)[:20],sorted(right-left)[:20],flush=True)
print('API_PATHS',json.dumps([len(s['paths']) for s in schemas.values()]),flush=True)
assert len(schemas)==2 and len({tuple(sorted(s['paths'])) for s in schemas.values()})==1
calibrate('after')
assert all(not a['ckInit'] for a in rows if a['kind']!='cal')
print('FINAL_ISSUES',json.dumps(errors),flush=True)
model.shutdown()
model.server_close()
assert not errors,errors
