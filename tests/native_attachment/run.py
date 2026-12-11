"""Native shell acceptance on disposable GitHub runners. Only the model is local and simulated."""
import base64
from contextlib import ExitStack
import hashlib
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

import httpx
from PIL import Image
import pyautogui as keyboard

repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo / 'tests/integration'))
from helpers import MockLLMHandler, MOCK_LLM_PROVIDER_ID, MOCK_LLM_RESPONSE

stage = 'starting'
state = {}
action = {}
received = []
temporary = Path(tempfile.mkdtemp(prefix='native-attachment-'))
work = temporary / 'work'
media = work / 'clipboard media'
entry = os.environ['ATTACHMENT_ENTRY']
darwin = sys.platform == 'darwin'
windows = os.name == 'nt'
keyboard.PAUSE = .12

class Model(MockLLMHandler):
    def _read_body(self):
        body = super()._read_body()
        for msg in body.get('messages', []):
            if msg.get('role') == 'user' and isinstance(msg.get('content'), list):
                for part in msg['content']:
                    if part.get('type') == 'image_url':
                        url = part['image_url']['url']
                        if url.startswith('data:image/png;base64,'):
                            received.append(base64.b64decode(url.partition(',')[2]))
        return body

class Observer(BaseHTTPRequestHandler):
    def do_POST(self):
        global state
        if self.path != '/__attachment_acceptance':
            self.send_error(404)
            return
        state = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        raw = json.dumps(action).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def log_message(self, *args):
        pass

def wait(label, fn, timeout=100):
    global stage
    stage = label
    end = time.monotonic() + timeout
    print('WAIT', label, flush=True)
    while time.monotonic() < end:
        if value := fn():
            return value
        time.sleep(.4)
    raise AssertionError('Timed out: ' + label)

def send_action(op):
    global action
    action = dict(action=op, serial=time.monotonic(), **{'from':state.get('doc')})

def server(stack, handler):
    srv = stack.enter_context(ThreadingHTTPServer(('127.0.0.1',0), handler))
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    stack.callback(srv.shutdown)
    return 'http://127.0.0.1:' + str(srv.server_port)

def start_proc(stack, args, cwd, env, logname):
    output=stack.enter_context((temporary/logname).open('w',encoding='utf-8'))
    proc=subprocess.Popen(args,cwd=cwd,env=env,stdout=output,stderr=subprocess.STDOUT)
    stack.callback(lambda: proc.terminate() if proc.poll() is None else None)
    return proc

def api(origin, method, path, **kwargs):
    resp=httpx.request(method, origin+'/api'+path,timeout=25,**kwargs)
    if not resp.is_success: raise RuntimeError(f'{method} {path} {resp.status_code} {resp.text[:700]}')
    return resp.json()

def get_port():
    for f in [work/'runtime/shared/runtime.json',work/'desktop_port']:
        try:
            raw=f.read_text().strip()
            port=int(json.loads(raw)['port']) if f.suffix=='.json' else int(raw)
            if httpx.get(f'http://127.0.0.1:{port}/api/version',timeout=1).is_success:
                return port
        except (OSError,ValueError,KeyError,httpx.HTTPError): pass

def configure(origin,model_url):
    media.mkdir(parents=True,exist_ok=True)
    directory=str(media)
    if windows:
        directory='\\\\?\\'+directory.removeprefix('\\\\?\\')
    api(origin,'PUT','/config/security/file-guard',json={'allow_preview_outside_workspace':False})
    cfg=api(origin,'GET','/config/channels/console')
    api(origin,'PUT','/config/channels/console',json={**cfg,'media_dir':directory})
    def ready():
        res=httpx.post(origin+'/api/console/upload',files={'file':('probe.txt',b'probe','text/plain')})
        return res.is_success and Path(res.json()['url']).parent.samefile(media)
    wait('host uses test media directory',ready,60)
    print('MEDIA CONFIG',directory,flush=True)
    pid=MOCK_LLM_PROVIDER_ID
    api(origin,'POST','/models/custom-providers',json={'id':pid,'name':'Native test model','default_base_url':model_url,'chat_model':'OpenAIChatModel','models':[{'id':'mock-model','name':'Mock Model','supports_image':True,'supports_multimodal':True}]})
    api(origin,'PUT',f'/models/{pid}/config',json={'api_key':'local-test-only','base_url':model_url,'auto_discover':False})
    api(origin,'PUT','/models/active',json={'provider_id':pid,'model':'mock-model','scope':'global'})
    (work/'workspaces/default/BOOTSTRAP.md').unlink(missing_ok=True)

def activate(pid):
    if darwin:
        bundle=repo/'console/src-tauri/target/debug/dev-bundle/QwenPaw Desktop.app'
        subprocess.run(['open','-a',str(bundle)],check=True)
    elif windows:
        import win32gui, win32process, win32con
        wins=[]
        def collect(h, _):
            if win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1]==pid:
                if win32gui.GetWindowText(h): wins.append(h)
        win32gui.EnumWindows(collect,None)
        print('WINDOWS',[(h,win32gui.GetWindowText(h)) for h in wins],flush=True)
        if wins:
            keyboard.press('alt')
            win32gui.ShowWindow(wins[0],win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(wins[0])
    else:
        r=subprocess.run(['xdotool','search','--onlyvisible','--pid',str(pid)],capture_output=True,text=True)
        for wid in r.stdout.split():
            title=subprocess.check_output(['xdotool','getwindowname',wid],text=True).strip()
            if title:
                subprocess.run(['xdotool','windowactivate','--sync',wid],check=True,timeout=8)
                break
    time.sleep(.8)

def set_clipboard(image, stack):
    if darwin:
        subprocess.run(['osascript','-e','on run argv','-e','set the clipboard to (read (POSIX file (item 1 of argv)) as «class PNGf»)','-e','end run',str(image)],check=True)
    elif windows:
        import win32clipboard as cb
        data=BytesIO()
        with Image.open(image) as im: im.convert('RGB').save(data,format='BMP')
        cb.OpenClipboard()
        try:
            cb.EmptyClipboard()
            cb.SetClipboardData(cb.RegisterClipboardFormat('PNG'),image.read_bytes())
            cb.SetClipboardData(cb.CF_DIB,data.getvalue()[14:])
        finally: cb.CloseClipboard()
    else:
        script = """import gi,sys
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk, Gtk, GdkPixbuf
cb=Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
cb.set_image(GdkPixbuf.Pixbuf.new_from_file(sys.argv[1]))
Gtk.main()
"""
        proc=subprocess.Popen(['/usr/bin/python3','-c',script,str(image)])
        stack.callback(proc.terminate)
        def os_has_image():
            r=subprocess.run(['xclip','-selection','clipboard','-target','image/png','-out'],capture_output=True,timeout=5)
            if r.returncode==0 and r.stdout:
                with Image.open(BytesIO(r.stdout)) as native, Image.open(image) as expected:
                    return native.convert('RGB').tobytes()==expected.convert('RGB').tobytes()
            return False
        wait('GTK clipboard exports original image pixels',os_has_image,10)
        print('CLIPBOARD TARGETS',subprocess.check_output(['xclip','-selection','clipboard','-target','TARGETS','-out'],text=True),flush=True)

def choose_file(image):
    keyboard.press('space')
    time.sleep(1.4)
    if darwin:
        keyboard.hotkey('command','shift','g')
        time.sleep(.6)
        subprocess.run(['pbcopy'],input=str(image).encode(),check=True)
        keyboard.hotkey('command','v')
        time.sleep(.45)
        keyboard.press('enter')
        time.sleep(.8)
    elif windows:
        keyboard.hotkey('alt','n')
        keyboard.write(str(image),.015)
    else:
        title=lambda:subprocess.run(['xdotool','getactivewindow','getwindowname'],capture_output=True,text=True).stdout.strip()
        print('DIALOG WINDOWS',subprocess.run(['wmctrl','-l'],capture_output=True,text=True).stdout,flush=True)
        dialog=wait('native file chooser window',lambda:title() if any(t in title().lower() for t in ['open','select','choose','file upload']) else None,15)
        print('DIALOG',dialog,flush=True)
        keyboard.hotkey('ctrl','l')
        time.sleep(.3)
        subprocess.run(['xdotool','type','--clearmodifiers',str(image)],check=True)
    keyboard.press('enter')
    if sys.platform.startswith('linux'):
        time.sleep(1.5)
        if title()==dialog:
            keyboard.press('enter')

def main():
    with ExitStack() as stack:
        observer=server(stack,Observer)
        model=server(stack,Model)+'/v1'
        env={**os.environ,'PROBE_ORIGIN':observer,'QWENPAW_WORKING_DIR':str(work),
             'QWENPAW_SECRET_DIR':str(temporary/'secrets'),'QWENPAW_TELEMETRY_DISABLED':'1','QWENPAW_AUTH_ENABLED':'false','UV_NO_SYNC':'1','PYTHONUTF8':'1','WEBKIT_DISABLE_DMABUF_RENDERER':'1'}
        vite=start_proc(stack,['node',str(repo/'tests/native_attachment/serve.mjs')],repo/'console',env,'vite.log')
        def vite_ready():
            if vite.poll() is not None: raise RuntimeError('Vite exited')
            try: return httpx.get('http://localhost:5173/tauri.html',timeout=2).is_success
            except httpx.HTTPError:return False
        wait('Tauri development frontend',vite_ready,60)
        exe=repo/'console/src-tauri/target/debug'/('qwenpaw-desktop.exe' if windows else 'qwenpaw-desktop')
        desktop=start_proc(stack,[str(exe)],repo,env,'desktop.log')
        port=wait('QwenPaw native host API',get_port,180)
        origin='http://127.0.0.1:'+str(port)
        configure(origin,model)
        wait('native IPC reports same backend port',lambda: state.get('phase')=='ready' and state.get('port')==port,150)
        print('NATIVE IPC',port,state['ua'],flush=True)
        ua=state['ua']
        assert ('Edg/' in ua) if windows else ('AppleWebKit/' in ua and 'Chrome/' not in ua),ua
        original_doc=state['doc']
        send_action('reload' if state.get('path')=='/chat' else 'open-chat')
        wait('chat editor and file picker after model configuration',lambda:state.get('doc')!=original_doc and state.get('editor') and state.get('attach'),150)
        if windows:
            import win32gui,win32process,win32con
            handles=[]
            def own(h,_):
                if win32process.GetWindowThreadProcessId(h)[1]==desktop.pid and win32gui.IsWindowVisible(h) and win32gui.GetWindowText(h)=='QwenPaw Desktop':
                    handles.append(h)
            win32gui.EnumWindows(own,None)
            assert handles, 'native Tauri main HWND missing'
            hwnd=handles[0]
            win32gui.ShowWindow(hwnd,win32con.SW_MAXIMIZE)
            win32gui.SetWindowPos(hwnd,win32con.HWND_TOPMOST,0,0,0,0,win32con.SWP_NOMOVE|win32con.SWP_NOSIZE|win32con.SWP_SHOWWINDOW)
            wait('configured model visible in native window', lambda:'Mock Model' in state.get('body',''),45)
            time.sleep(1.5)
            def native_click(key):
                point=state[key]
                view=state['view']
                w,h=win32gui.GetClientRect(hwnd)[2:]
                xy=win32gui.ClientToScreen(hwnd,(round(point[0]*w/view[0]), round(point[1]*h/view[1])))
                print('NATIVE WIN32 CLICK',key,point,xy,'client',w,h,'view',view,flush=True)
                hit=win32gui.WindowFromPoint(xy)
                assert win32gui.GetAncestor(hit,2)==hwnd, ('Window obscured',xy,win32gui.GetClassName(hit),win32gui.GetWindowText(hit))
                keyboard.click(*xy)
            def foreground():
                h=win32gui.GetForegroundWindow()
                return (win32gui.GetClassName(h),win32gui.GetWindowText(h)) if h else ('','')
        else:
            activate(desktop.pid)
        img=temporary/'selected image.png'
        original=Image.new('RGB',(17,9),(18,127,214))
        original.save(img)
        if windows:
            if entry=='picker':
                def chooser_window():
                    found=[]
                    def collect(h,_):
                        if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h)=='#32770' and win32gui.GetWindowText(h)=='Open':
                            found.append(h)
                    win32gui.EnumWindows(collect,None)
                    return found[0] if found else None
                for attempt in range(3):
                    if chooser_window(): break
                    native_click('attachPoint')
                    time.sleep(2)
                dlg=wait('Windows Open file dialog',chooser_window,12)
                print('NATIVE DIALOG',win32gui.GetWindowText(dlg),flush=True)
                edits=[]
                def file_edit(h,_):
                    if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h)=='Edit': edits.append(h)
                win32gui.EnumChildWindows(dlg,file_edit,None)
                assert edits, 'Windows file picker has no filename input'
                edit=next((h for h in edits if 'ComboBox' in win32gui.GetClassName(win32gui.GetParent(h))),edits[-1])
                win32gui.SendMessage(edit,win32con.WM_SETTEXT,0,str(img))
                open_button=win32gui.GetDlgItem(dlg,win32con.IDOK)
                win32gui.PostMessage(open_button,win32con.BM_CLICK,0,0)
            else:
                native_click('editorPoint')
                set_clipboard(img,stack)
                keyboard.hotkey('ctrl','v')
        elif entry=='picker':
            send_action('focus-attach')
            wait('visible attachment button focused',lambda:state.get('attachFocused'))
            choose_file(img)
        else:
            send_action('focus-editor')
            wait('visible chat editor focused',lambda:state.get('editorFocused'))
            set_clipboard(img,stack)
            keyboard.hotkey('command' if darwin else 'ctrl','v')
        saved_path=wait('UI uploaded PNG',lambda: next(iter(media.glob('*.png')),None),60)
        assert any(e['trusted'] and (e['evt']=='change' and e['file'] if entry=='picker' else e['evt']=='paste' and any(t.startswith('image/') for t in e['types'])) for e in wait('trusted input from OS',lambda: [e for e in state.get('events',[]) if e['evt']==('change' if entry=='picker' else 'paste')],15)),state
        saved=saved_path.read_bytes()
        assert Image.open(BytesIO(saved)).convert('RGB').tobytes()==original.tobytes()
        if entry=='picker': assert saved==img.read_bytes()
        print('UPLOAD',entry,len(saved),saved_path.name,flush=True)
        if windows:
            native_click('editorPoint')
            keyboard.write('Describe the attached test image',.035)
            keyboard.press('enter')
        else:
            send_action('focus-editor')
            wait('editor ready for message',lambda:state.get('editorFocused'))
            time.sleep(.6)
            keyboard.write('Describe the attached test image',.035)
            keyboard.press('enter')
        wait('model received identical image',lambda:saved in received,120)
        print('MODEL received exact uploaded PNG bytes:',len(saved),flush=True)
        wait('conversation response persisted',lambda:'/chat/' in state.get('path','') and MOCK_LLM_RESPONSE in state.get('body',''),90)
        path=state['path']
        current=state['doc']
        send_action('reload')
        wait('same chat reopened in fresh native document',lambda:state.get('doc')!=current and state.get('path')==path and state.get('port')==port)
        send_action('history')
        proof=wait('reloaded preview contains exact PNG',lambda:state.get('imageProof'))
        assert proof==dict(status=200,width=17,height=9,sha256=hashlib.sha256(saved).hexdigest()),proof
        print('NATIVE PASS',sys.platform,entry,proof,flush=True)

if __name__=='__main__':
    try: main()
    except Exception:
        if windows:
            import win32gui
            h=win32gui.GetForegroundWindow()
            print('FAIL FOREGROUND', (win32gui.GetClassName(h),win32gui.GetWindowText(h)) if h else None,flush=True)
        print('FAILED STAGE',stage,'last UI report',state,flush=True)
        for log in [temporary/'desktop.log',work/'runtime/shared/launcher.log',temporary/'vite.log']:
            if log.exists(): print(log.name,log.read_text(encoding='utf-8',errors='replace')[-6500:],flush=True)
        raise
