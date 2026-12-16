"""Exercise the unmodified QwenPaw installer using only the real desktop WebView2."""
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import urlopen, Request
from urllib.error import HTTPError

import psutil
from pywinauto import Desktop, mouse, keyboard
from PIL import ImageGrab
import win32gui
import win32process
import win32con

root = Path(tempfile.mkdtemp(prefix="stall-7363-"))
work = root / "data"
cfg = work / "config.json"
evidence = Path("evidence")
evidence.mkdir(exist_ok=True)
result = []
app = None
hwnd = None
ui = Desktop(backend="uia")
import requests, re
stage_time = 0



def wait(name, check, timeout=90):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            value = check()
            if value:
                return value
        except Exception as ex:
            last = ex
        time.sleep(.3)
    raise RuntimeError(f"Timed out waiting for {name}: {last}")


def get(url, data=None, agent=None):
    headers = {"Content-Type": "application/json"}
    if agent:
        headers["X-Agent-Id"] = agent
    req = Request(url, data=json.dumps(data).encode() if data else None, headers=headers)
    with urlopen(req, timeout=40 if data else 2) as resp:
        return json.load(resp)


def desktop_window():
    out = []
    def visit(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == app.pid and win32gui.IsWindowVisible(h) and "QwenPaw" in win32gui.GetWindowText(h):
            out.append(h)
    win32gui.EnumWindows(visit, None)
    return out[0] if out else None


def read_config():
    return json.loads(cfg.read_text(encoding="utf-8-sig"))


def controls():
    items=[]
    for item in ui.window(handle=hwnd).descendants():
        try:
            name=item.window_text().strip()
            rect=item.rectangle()
            kind=item.element_info.control_type
            if rect.width() and rect.height() and item.is_visible() and (name or kind=='ComboBox'):
                items.append((name,kind,rect.left,rect.top,rect.right,rect.bottom))
        except Exception:
            pass
    return items


def click(item):
    name,kind,l,t,r,b=item
    print('Click',item)
    point=((l+r)//2,(t+b)//2)
    hit=win32gui.GetAncestor(win32gui.WindowFromPoint(point),2)
    assert hit==hwnd,('Window obscured',hit,win32gui.GetWindowText(hit))
    mouse.click(coords=point)


def capture(stage):
    ImageGrab.grab(bbox=win32gui.GetWindowRect(hwnd) if hwnd and win32gui.IsWindow(hwnd) else None).save(evidence/(stage+'.png'))
    items=controls() if hwnd and win32gui.IsWindow(hwnd) else []
    (evidence/(stage+'-ui.json')).write_text(json.dumps(items,ensure_ascii=False,indent=1), encoding='utf-8')
    print('Controls',stage,str([x[:2] for x in items if x[1] in ['Text','Button','ComboBox','ListItem']])[:940])
    return items


def match(text,items=None):
    if items is None:
        items=controls()
    return next((x for x in items if x[0]==text and x[1] in ('Text','Button','ListItem','ComboBox','Hyperlink')),None)


import socket, threading, select
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import Counter
from datetime import date
from time import monotonic as now, sleep
traces=[]
calls={}
model_id='mock-model'
def since():
    return round(now()-stage_time,3)
class Local(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        if self.path.endswith('/models'):
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"object":"list","data":[{"id":model_id,"object":"model","owned_by":"fixture"}]}).encode())
        else: self.send_error(404)
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path.endswith('/embeddings'):
            start=now()
            entry=dict(time=since(),model=body.get('model'))
            traces.append(entry)
            print('EMBEDDING accepted, withholding response',entry)
            # Capture client cancellation from outside the app, not from its timers.
            self.connection.settimeout(35)
            try:
                data=self.connection.recv(1)
                entry['closed']=data==b''
            except ConnectionError: entry['closed']=True
            except TimeoutError: entry['closed']=False
            entry['seconds']=round(now()-start,3)
            print('EMBEDDING disconnect',entry)
            return
        if not self.path.endswith('/chat/completions'):
            self.send_error(404)
            return
        messages=body.get('messages',[])
        text=' '.join(str(m.get('content','')) for m in messages if m.get('role')=='user')
        tags=re.findall('probe[0-9]+[ab]',text.lower())
        tag=tags[-1] if tags else 'other'
        rec=dict(tag=tag,at=since(),previous=sorted(set(tags[:-1])),model=body.get('model'),stream=body.get('stream'))
        calls.setdefault(tag,[]).append(rec)
        print('MODEL input',rec)
        answer='received'+tag
        if not rec['stream']:
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.end_headers()
            self.wfile.write(json.dumps(dict(id='test',object='chat.completion',created=int(time.time()),model=model_id,choices=[dict(index=0,message=dict(role='assistant',content=answer),finish_reason='stop')])).encode())
            return
        self.send_response(200)
        self.send_header('Content-Type','text/event-stream')
        self.send_header('Cache-Control','no-cache')
        self.end_headers()
        def event(delta,stop=False):
            obj=dict(id='chatcmpl-'+tag,object='chat.completion.chunk',created=int(time.time()),model=model_id,choices=[dict(index=0,delta=delta,finish_reason='stop' if stop else None)],usage=dict(prompt_tokens=30,completion_tokens=450,total_tokens=480) if stop else None)
            self.wfile.write(('data: '+json.dumps(obj)+chr(10)*2).encode())
            self.wfile.flush()
        event(dict(role='assistant',content='Reply '))
        if tag.endswith('b'):
            start=now()
            for n in range(450):
                event(dict(content='ok '))
                sleep(max(0,start+(n+1)/150-now()))
            rec['chunks_per_s']=round(450/(now()-start),1)
        event(dict(content='\n\n'+answer))
        event({},True)
        self.wfile.write(b'data: [DONE]\n\n')
        self.wfile.flush()
        rec['finished']=since()
        print('MODEL done',rec)

def start_server(port=0):
    server=ThreadingHTTPServer(('127.0.0.1',port),Local)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    return server

def read_port():
    for path in [work/'runtime/shared/runtime.json',work/'desktop_port']:
        try:
            raw=path.read_text(encoding='utf-8-sig')
            return int(json.loads(raw)['port'] if path.suffix=='.json' else raw)
        except (ValueError,OSError,KeyError):pass

def monitor(stop,samples):
    session=requests.Session()
    session.trust_env=False
    while not stop.is_set():
        port=read_port()
        if port:
            s=since()
            try:
                r=session.get(f'http://127.0.0.1:{port}/api/healthz',timeout=(.5,1.2))
                samples.append([s,since(),r.status_code, r.json().get('agents_loaded',[])])
            except Exception as exc: samples.append([s,since(),type(exc).__name__,[]])
        stop.wait(.25)

def api(method,route,data):
    r=requests.request(method,base+route,json=data,timeout=85)
    print('SETUP',route,r.status_code)
    if not r.ok:print('ERROR',r.text[:280])
    r.raise_for_status()
    return r.json() if r.content else None

def configure():
    addr='http://127.0.0.1:'+str(model.server_port)+'/v1'
    pid='test7363'
    api('POST','/models/custom-providers',dict(id=pid,name='Windows test',default_base_url=addr,chat_model='OpenAIChatModel',models=[dict(id=model_id,name='StallCheck7363')]))
    api('PUT','/models/'+pid+'/config',dict(api_key='test-only',base_url=addr,auto_discover=False))
    api('PUT','/models/active',dict(provider_id=pid,model=model_id,scope='global'))
    for aid in ('writer','life','qa','lastagent'):
        profiles=read_config()['agents']['profiles']
        if len(profiles)>=4:break
        if aid not in profiles:api('POST','/agents',dict(id=aid,name=aid))
    profiles=read_config()['agents']['profiles']
    print('AGENTS',list(profiles))
    assert len(profiles)==4 and 'default' in profiles
    for aid,row in profiles.items():
        folder=Path(row['workspace_dir'])
        assert folder.resolve().is_relative_to(work.resolve())
        daily=folder/'memory'
        daily.mkdir(parents=True,exist_ok=True)
        (daily/(date.today().isoformat()+'.md')).write_text('# Test note\n\nThe following memory should be indexed for future conversations. The fir tree next to the lake is green. '+aid+'\n',encoding='utf8')
    sleep(6)

def configure_reme():
    profile=read_config()
    for aid, row in profile['agents']['profiles'].items():
        folder=Path(row['workspace_dir'])
        file=folder/'agent.json'
        data=json.loads(file.read_text(encoding='utf-8-sig'))
        running=data.setdefault('running',{})
        running.update(memory_manager_backend='remelight',auto_title_config={'enabled':False})
        config=running.setdefault('reme_light_memory_config',{})
        config['embedding_model_config']=dict(backend='openai',model_name='bge-m3',base_url='http://127.0.0.1:11434/v1',api_key='ollama',health_check_timeout=5.0,dimensions=1024)
        file.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf8')
        row['enabled']=True
        print('CONFIG',aid,'daily',config.get('daily_dir','memory'),'chunks',[(p.name,p.stat().st_size) for p in folder.rglob('*chunk*') if p.is_file()][:6])
    profile['agents']['active_agent']='default'
    cfg.write_text(json.dumps(profile,ensure_ascii=False,indent=2),encoding='utf8')

def launch(stage,trial):
    global app,hwnd,base,backend,stage_time
    hwnd=None
    profile=root/'webview'
    profile.mkdir(exist_ok=True)
    env=dict(os.environ,QWENPAW_WORKING_DIR=str(work),QWENPAW_SECRET_DIR=str(root/'secret'),
             WEBVIEW2_USER_DATA_FOLDER=str(profile),WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS='--force-renderer-accessibility')
    if 'debug' in stage:env['QWENPAW_LOG_LEVEL']='debug'
    stage_time=now()
    app=subprocess.Popen([os.environ['DESKTOP_EXE']],env=env,cwd=Path(os.environ['DESKTOP_EXE']).parent,
                         stdout=open(root/(stage+'.out'),'w'),stderr=subprocess.STDOUT)
    print('LAUNCH',stage,app.pid)
    threading.Thread(target=monitor,args=(stop,samples),daemon=True).start()
    hwnd=wait('QwenPaw window',desktop_window,90)
    trial['window_s']=since()
    win32gui.ShowWindow(hwnd,win32con.SW_MAXIMIZE)
    win32gui.SetWindowPos(hwnd,win32con.HWND_TOPMOST,0,0,0,0,win32con.SWP_NOMOVE|win32con.SWP_NOSIZE|win32con.SWP_SHOWWINDOW)
    wait('HTTP ready',lambda:any(x[2]==200 for x in samples),300)
    port=read_port()
    base=f'http://127.0.0.1:{port}/api'
    pid=wait('backend PID',lambda:next((c.pid for c in psutil.net_connections(kind='tcp') if c.status=='LISTEN' and c.laddr.port==port and c.pid),None))
    backend=psutil.Process(pid)
    trial.update(backend=backend.name(),pid=pid,version=get(base+'/version')['version'],ready_s=next(x[1] for x in samples if x[2]==200))
    webviews=[p.pid for p in psutil.Process(app.pid).children(recursive=True) if p.name().lower()=='msedgewebview2.exe']
    trial['webview2_processes']=len(webviews)
    print('READY',trial)
    assert webviews and 'qwenpaw-backend' in backend.name().lower()
    if stage!='setup':
        wait('4 loaded',lambda:any(len(x[3])==4 for x in samples),290)
        trial['all_loaded_s']=next(x[1] for x in samples if len(x[3])==4)
        print('LOADED',trial['all_loaded_s'],next(x[3] for x in samples if len(x[3])==4))
    wait('chat input',editor,60)
    trial['input_s']=since()

def editor():
    items=controls()
    return next((x for x in items if x[1]=='Edit' and x[4]-x[2]>300 and x[3]>300),None)

def cpu():
    out={}
    for p in psutil.Process(app.pid).children(recursive=True):
        try:
            if p.name().lower()=='msedgewebview2.exe' and '--type=renderer' in p.cmdline():
                reads=p.cpu_times()
                out[p.pid]=reads.system+reads.user
        except psutil.Error:pass
    return out

def message(tag):
    target=wait('message field',editor,15)
    before=cpu()
    assert target[2]>220, target
    click(target)
    keyboard.send_keys(tag,pause=.04)
    sleep(.25)
    send=since()
    keyboard.send_keys('{ENTER}')
    wait('input arrived at model '+tag,lambda:calls.get(tag),170)
    wait('reply visible in WebView2 '+tag,lambda:any('received'+tag in n.lower() for n,*_ in controls()),95)
    rendered=since()
    after=cpu()
    rec=calls[tag][0]
    out=dict(tag=tag,sent=send,arrived=rec['at'],model_delay=round(rec['at']-send,3),
             visible=rendered,total=round(rendered-send,3),history='probe'+tag[5:-1]+'a' in rec['previous'],
             renderer_cpu_core_seconds=round(sum(after[k]-before[k] for k in after.keys() & before.keys()),3),
             renderer_count=len(after),rate=rec.get('chunks_per_s'))
    print('CHAT',out)
    sleep(1.2)
    return out

def logs():
    p=work/'desktop.log'
    if not p.exists():return ''
    return p.read_text(encoding='utf8',errors='replace').split('== qwenpaw tauri sidecar ')[-1]

def files_with_logs():
    native=Path(os.environ['LOCALAPPDATA'])/'io.agentscope.qwenpaw.desktop'/'logs'
    return list(native.glob('qwenpaw-desktop.log*')) + [work/'runtime/shared/launcher.log',work/'qwenpaw.log']

def stats(stage):
    data=logs()
    lines=data.splitlines()
    selected=[x[:350] for x in lines if re.search('embedding health check|embedding backfill (skipped|scheduled)|Core agents ready|All services started|ReMe memory manager started|ReMe start failed|ReMe import failed|channel_manager. ready for|[Ss]tartup complete|Load session state|Found existing chat',x,re.I)]
    (evidence/(stage+'-excerpt.txt')).write_text('\n'.join(selected),encoding='utf-8')
    for line in selected[:30]:
        if re.search('health check|ready|services started|re[mM]e start failed|re[mM]e import failed|reason=no_chunks|reason=embedding_disabled',line,re.I):
            print('LOG',line[-200:])
    ping=[x for x in samples if x[2] in (503,200)]
    gaps=[b[1]-a[1] for a,b in zip(ping,ping[1:])]
    timings=[float(m) for m in re.findall(r'EMBEDDING HEALTH CHECK.*?elapsed=([0-9.]+)s',data,re.I)]
    logged=[x for x in lines if 'console event #' in x]
    counts=Counter(re.search(r'\d\d:\d\d:\d\d',x).group() for x in logged if re.search(r'\d\d:\d\d:\d\d',x))
    native_counts={}
    for path in files_with_logs():
        if not path.is_file(): continue
        with path.open('rb') as log:
            size=path.stat().st_size
            start=offsets.get(str(path),0)
            if start<size:log.seek(start)
            elif start==size: continue
            data=log.read().decode('utf-8',errors='replace')
        events=[line for line in data.splitlines() if 'console event #' in line]
        native_counts[path.name]=dict(events=len(events),errors=sum('ERROR' in line.upper() for line in events))
    return dict(files=native_counts,probes=len(ping),first_response=ping[0][1] if ping else None,
                longest_gap=round(max(gaps,default=0),3),max_latency=round(max((x[1]-x[0] for x in ping),default=0),3),
                probe_errors=sum(x[2] not in (503,200) for x in samples if ping and x[0]>ping[0][1]),
                checks=timings,console_events=len(logged),event_peak=max(counts.values(),default=0),
                event_errors=sum('ERROR' in x for x in logged))

def quit_desktop():
    win32gui.PostMessage(hwnd,win32con.WM_CLOSE,0,0)
    time.sleep(1)
    action=wait('Quit completely',lambda: match('Quit completely') or match('Quit App') or match('退出应用'),15)
    click(action)
    if trial.get('version')=='2.1.0':
        try:
            print('Legacy shell quit code',app.wait(24))
        except subprocess.TimeoutExpired:
            print('LEGACY shutdown did not finish; checking for quit dialog and backing app',backend.is_running())
            if win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd):
                items=capture(stage+'-quit')
                retry=match('Quit App',items)
                if retry:
                    click(retry)
                    sleep(6)
            if app.poll() is None:
                print('LEGACY ending test shell PID',app.pid)
                app.terminate()
                app.wait(15)
        if backend.is_running():
            print('LEGACY ending test backend PID',backend.pid)
            backend.terminate()
            backend.wait(15)
    else:
        assert app.wait(75)==0
    wait('backend exit',lambda:not backend.is_running(),45)
    print('Fully quit',app.pid,backend.pid)
    time.sleep(2)



print('WINDOWS',platform.platform(),os.cpu_count(), 'logical CPUs')
model=start_server()
for i,mode in enumerate(['setup']+os.environ['TRIALS'].split(',')):
    stage=str(i)+'-'+mode if i else 'setup'
    trial=dict(stage=stage)
    stop=threading.Event()
    samples=[]
    traces.clear()
    offsets={str(p):p.stat().st_size for p in files_with_logs() if p.is_file()}
    listener=start_server(11434) if 'slow' in mode else None
    if 'off' in mode:
        with socket.socket() as test:
            test.settimeout(3)
            assert test.connect_ex(('127.0.0.1',11434))!=0
    try:
        launch(stage,trial)
        if not i:
            configure()
            wait('4 configured agents',lambda:any(len(v[3])==4 for v in samples),80)
        else:
            sleep(.65)
            if 'slow' in mode: print('Delayed embedding requests by chat ready:',len(traces))
            capture(stage+'-ready')
            trial['first']=message('probe'+str(i)+'a')
            trial['second']=message('probe'+str(i)+'b')
            capture(stage+'-reply')
            if 'slow' in mode and traces:
                wait('embedding client closed',lambda:all('closed' in t for t in traces),42)
        stop.set()
        sleep(.35)
        trial.update(stats(stage))
        trial['delayed_embeddings']=list(traces)
        print('MEASUREMENT',json.dumps(trial))
        result.append(trial)
        (evidence/'summary.json').write_text(json.dumps(result,indent=2),encoding='utf8')
        quit_desktop()
        if not i:configure_reme()
    except Exception:
        print('ERROR stage',stage,'last probes',samples[-5:])
        stats(stage)
        capture(stage+'-failure')
        raise
    finally:
        stop.set()
        (evidence/(stage+'-probes.json')).write_text(json.dumps(samples))
        if listener:
            listener.shutdown()
            listener.server_close()
with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf8') as f:
    print('### Windows NSIS • native WebView2 • four agents • chat with deterministic local streaming',file=f)
    print('|Mode | Backend ready | All 4 loaded | First to model | Followup to model | Worst health gap | Slow sockets | Events logged |',file=f)
    print('|---|---|---|---|---|---|---|---|',file=f)
    for t in result[1:]:
        print('|',t['stage'],'|',t['ready_s'],'|',t['all_loaded_s'],'|',t['first']['model_delay'],'|',t['second']['model_delay'],'|',t['longest_gap'],'|',len(t['delayed_embeddings']),'|',t['console_events'],'|',file=f)
for t in result[1:]:
    assert t['ready_s']<30 and t['longest_gap']<10,t
    assert t['first']['model_delay']<30 and t['second']['model_delay']<30 and t['second']['history'],t
    assert t['second']['rate'] and t['second']['rate']>100,t
    if 'slow' in t['stage']:
        assert len(t['delayed_embeddings'])>=4 and all(e['model']=='bge-m3' and e['closed'] and 4<e['seconds']<8 for e in t['delayed_embeddings']),t
