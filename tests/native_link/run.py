"""Exercise real native desktop chat and the runner's configured external browser."""
from contextlib import ExitStack
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import httpx
import psutil
import pyautogui as keys

repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo / 'tests/integration'))
from helpers import MockLLMHandler, MOCK_LLM_PROVIDER_ID

windows = os.name == 'nt'
temp = Path(tempfile.mkdtemp(prefix='qwenpaw-native-link-'))
work = temp/'work'
out = Path(__file__).parent/'evidence'
out.mkdir(exist_ok=True)
stage, state, action = 'start', {}, {}
visits, beacons, turns = [], [], []
nonce = uuid.uuid4().hex
route = '/outside/' + nonce
first, second = 'Share the acceptance link', 'Continue this same conversation'
keys.PAUSE = .12

class Model(MockLLMHandler):
    def _read_body(self):
        body = super()._read_body()
        msgs = [str(m.get('content')) for m in body.get('messages', []) if m.get('role')=='user']
        turns.append(msgs)
        self.server.response_text = ('Followup confirmed' if msgs and second in msgs[-1] else
                                     '[Open acceptance page](' + self.server.link + ')')
        return body

class Observer(BaseHTTPRequestHandler):
    def reply(self,kind,data):
        self.send_response(200)
        self.send_header('Content-Type',kind)
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path != route:
            self.send_error(404)
            return
        visits.append(dict(path=self.path,ua=self.headers.get('User-Agent')))
        self.reply('text/html',b"""<!doctype html><title>QwenPaw external link acceptance</title>
        <h1>External link opened</h1><script>fetch(location.pathname + '/loaded',{method:'POST',
        body:JSON.stringify({url:location.href, ua:navigator.userAgent, tauri:!!window.__TAURI_INTERNALS__})})</script>""")
    def do_POST(self):
        global state
        data=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path==route+'/loaded':
            beacons.append(data)
            self.reply('application/json',b'{}')
        elif self.path=='/__link_acceptance':
            state=data
            self.reply('application/json',json.dumps(action).encode())
        else:
            self.send_error(404)
    def log_message(self,*_):
        pass

def serve(stack,handler):
    srv=stack.enter_context(ThreadingHTTPServer(('127.0.0.1',0),handler))
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    stack.callback(srv.shutdown)
    return srv,'http://127.0.0.1:'+str(srv.server_port)

def wait(label,predicate,timeout=70):
    global stage
    stage = label
    print('WAIT',label,flush=True)
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if result:=predicate(): return result
        time.sleep(.3)
    raise AssertionError(label)

def command(name):
    global action
    action={'action':name,'from':state.get('doc'),'serial':time.monotonic()}

def launch(stack,args,cwd,env,log):
    file=stack.enter_context((temp/log).open('w',encoding='utf8'))
    process=subprocess.Popen(args,cwd=cwd,env=env,stdout=file,stderr=subprocess.STDOUT)
    stack.callback(lambda:process.terminate() if process.poll() is None else None)
    return process

def native_port():
    for path in [work/'runtime/shared/runtime.json',work/'desktop_port']:
        try:
            raw=path.read_text().strip()
            port=int(json.loads(raw)['port']) if path.suffix=='.json' else int(raw)
            if httpx.get(f'http://127.0.0.1:{port}/api/version',timeout=1).is_success: return port
        except (OSError,ValueError,KeyError,httpx.HTTPError): pass

def configure(origin,model):
    def api(method,path,body):
        r=httpx.request(method,origin+'/api'+path,json=body,timeout=30)
        r.raise_for_status()
    pid=MOCK_LLM_PROVIDER_ID
    api('POST','/models/custom-providers',dict(id=pid,name='Link test',default_base_url=model,chat_model='OpenAIChatModel',models=[dict(id='mock-model',name='Mock Model')]))
    api('PUT',f'/models/{pid}/config',dict(api_key='local-test-only',base_url=model,auto_discover=False))
    api('PUT','/models/active',dict(provider_id=pid,model='mock-model',scope='global'))
    (work/'workspaces/default/BOOTSTRAP.md').unlink(missing_ok=True)

def foreground():
    if windows:
        import win32gui, win32process
        hwnd=win32gui.GetForegroundWindow()
        if hwnd:
            try: return psutil.Process(win32process.GetWindowThreadProcessId(hwnd)[1]).name()
            except psutil.Error: pass
        return ''
    from AppKit import NSWorkspace
    app=NSWorkspace.sharedWorkspace().frontmostApplication()
    return str(app.bundleIdentifier() or app.localizedName()) if app else ''

def windows_hwnd(pid):
    import win32gui, win32process
    handles=[]
    def collect(h,_):
        if win32gui.GetWindowText(h)=='QwenPaw Desktop' and win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1]==pid:
            handles.append(h)
    win32gui.EnumWindows(collect,None)
    assert handles,'No native QwenPaw window'
    return handles[0]

def activate(pid):
    if windows:
        import win32gui, win32con
        hwnd=windows_hwnd(pid)
        keys.press('alt')
        win32gui.ShowWindow(hwnd,win32con.SW_MAXIMIZE)
        win32gui.SetWindowPos(hwnd,win32con.HWND_TOPMOST,0,0,0,0,win32con.SWP_NOMOVE|win32con.SWP_NOSIZE|win32con.SWP_SHOWWINDOW)
    else:
        subprocess.run(['open','-a',str(repo/'console/src-tauri/target/debug/dev-bundle/QwenPaw Desktop.app')],check=True)
    time.sleep(1)

def native_click(pid,key):
    x,y=state[key]
    w,h=state['view']
    if windows:
        import win32gui
        hwnd=windows_hwnd(pid)
        cw,ch=win32gui.GetClientRect(hwnd)[2:]
        xy=win32gui.ClientToScreen(hwnd,(round(x*cw/w),round(y*ch/h)))
        assert win32gui.GetAncestor(win32gui.WindowFromPoint(xy),2)==hwnd,(key,xy,foreground())
    else:
        import Quartz as Q
        windows_list=Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly,Q.kCGNullWindowID)
        bounds=next(item['kCGWindowBounds'] for item in windows_list if item['kCGWindowOwnerPID']==pid and item['kCGWindowLayer']==0 and item['kCGWindowBounds']['Width']>300)
        xy=(round(bounds['X']+x*bounds['Width']/w),round(bounds['Y']+bounds['Height']-h+y))
    print('MOUSE',key,xy,'client',w,h,flush=True)
    keys.click(*xy)

def send(pid,message):
    if windows:
        native_click(pid,'editorPoint')
    else:
        command('focus-editor')
    wait('editor ready for native typing',lambda:state.get('editorFocused'),20)
    keys.write(message,.045)
    wait('actual chat draft contains '+message,lambda:message in (state.get('editorText') or ''),15)
    keys.press('enter')

def main():
    with ExitStack() as stack:
        _,observer=serve(stack,Observer)
        llm,model=serve(stack,Model)
        url=observer+route
        llm.link=url
        env={**os.environ,'PROBE_ORIGIN':observer,'QWENPAW_WORKING_DIR':str(work),'QWENPAW_SECRET_DIR':str(temp/'secrets'),
             'QWENPAW_AUTH_ENABLED':'false','UV_NO_SYNC':'1','PYTHONUTF8':'1'}
        vite=launch(stack,['node',str(Path(__file__).with_name('serve.mjs').resolve())],repo/'console',env,'vite.log')
        def vite_ready():
            if vite.poll() is not None: raise RuntimeError('Vite exited')
            try: return httpx.get('http://localhost:5173/tauri.html',timeout=2).is_success
            except httpx.HTTPError: return False
        wait('desktop frontend',vite_ready)
        exe=repo/'console/src-tauri/target/debug'/('qwenpaw-desktop.exe' if windows else 'qwenpaw-desktop')
        desktop=launch(stack,[str(exe)],repo,env,'desktop.log')
        port=wait('native backend',native_port,180)
        configure('http://127.0.0.1:'+str(port),model+'/v1')
        wait('native IPC matches backend',lambda:state.get('phase')=='ready' and state.get('port')==port,150)
        ua=state['ua']
        assert ('Edg/' in ua) if windows else ('AppleWebKit/' in ua and 'Chrome/' not in ua),ua
        initial=state['doc']
        command('open-chat')
        wait('configured native chat',lambda:state.get('doc')!=initial and state.get('editor') and 'Mock Model' in state.get('body',''),150)
        activate(desktop.pid)
        send(desktop.pid,first)
        wait('assistant response rendered as link in persisted chat',lambda:state.get('link')==url and '/chat/' in state['path'])
        doc,chat=state['doc'],state['path']
        command('show-link')
        time.sleep(1)
        assert not visits and not beacons,'destination loaded before user clicked'
        native_click(desktop.pid,'linkPoint')
        if windows:
            import win32gui, win32con
            win32gui.SetWindowPos(windows_hwnd(desktop.pid),win32con.HWND_NOTOPMOST,0,0,0,0,win32con.SWP_NOACTIVATE|win32con.SWP_NOMOVE|win32con.SWP_NOSIZE)
        click=wait('trusted native mouse click on the rendered response',lambda:next((e for e in state.get('events',[]) if e['trusted'] and e['detail']==1 and e['href']==url),None),20)
        wait('destination requested and loaded by browser',lambda:beacons,80)
        assert beacons[-1]['url']==url and beacons[-1]['tauri'] is False
        def browser_foreground():
            app=foreground()
            return app if any(b in app.lower() for b in ('chrome','firefox','msedge','safari','microsoftedge','brave','opera')) and 'webview' not in app.lower() else None
        browser=wait('independent browser application in foreground',browser_foreground,30)
        print('BROWSER',browser,'VISIT',visits[-1],'PAGE',beacons[-1],flush=True)
        assert state['doc']==doc and state['path']==chat
        activate(desktop.pid)
        send(desktop.pid,second)
        wait('second reply rendered in the original chat',lambda:state.get('doc')==doc and state['path']==chat and 'Followup confirmed' in state['body'] and state.get('link')==url)
        assert any(any(first in m for m in msgs) and any(second in m for m in msgs) for msgs in turns),'model did not receive both turns in the same history'
        proof=dict(upstream='daf4fbcc6ebaf3936bdf51ccac465cd2aa51932d',os=sys.platform,webview=ua,browser=browser,visit=visits[-1],loaded=beacons[-1],trustedClick=click,chat=chat,sameDocument=True,followupWithHistory=True)
        (out/'result.json').write_text(json.dumps(proof,indent=2),encoding='utf8')
        print('NATIVE PASS',json.dumps(proof),flush=True)
if __name__=='__main__':
    try:
        main()
    except Exception:
        try:
            keys.screenshot().save(out/'failure.png')
        except Exception:
            pass
        print('FAILED',stage,'last UI',state,'browser',foreground(),'visits',visits,'beacons',beacons,flush=True)
        for path in [temp/'desktop.log',temp/'vite.log',work/'runtime/shared/launcher.log']:
            if path.exists(): print(path.name,path.read_text(encoding='utf8',errors='replace')[-4500:],flush=True)
        raise
