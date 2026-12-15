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

root = Path(tempfile.mkdtemp(prefix="cold-7841-"))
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


def launch(stage,profile='normal'):
    global app, hwnd, base, backend, stage_time
    stage_time=time.monotonic()
    hwnd=None
    log=root/(stage+'.json')
    env=dict(os.environ,QWENPAW_WORKING_DIR=str(work),QWENPAW_SECRET_DIR=str(root/'secret'),
             WEBVIEW2_USER_DATA_FOLDER=str(root/profile),
             WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f'--force-renderer-accessibility --log-net-log={log}')
    (root/profile).mkdir(exist_ok=True)
    app=subprocess.Popen([os.environ['DESKTOP_EXE']],env=env,cwd=Path(os.environ['DESKTOP_EXE']).parent,
                         stdout=open(root/(stage+'.out'),'w'),stderr=subprocess.STDOUT)
    print('Launch',stage,profile,'PID',app.pid)
    hwnd=wait('QwenPaw window',desktop_window,50)
    win32gui.ShowWindow(hwnd,win32con.SW_MAXIMIZE)
    win32gui.SetWindowPos(hwnd,win32con.HWND_TOPMOST,0,0,0,0,win32con.SWP_NOMOVE|win32con.SWP_NOSIZE|win32con.SWP_SHOWWINDOW)
    print('Native window',hwnd,win32gui.GetWindowText(hwnd))
    def ready():
        meta=work/'runtime/shared/runtime.json'
        runtime=json.loads(meta.read_text()) if meta.exists() else dict(port=int((work/'desktop_port').read_text()))
        url=f'http://127.0.0.1:{runtime["port"]}/api'
        if get(url+'/version'):
            return url
    base=wait('shared runtime',ready,145)
    port=urlsplit(base).port
    pid=wait('backend PID',lambda:next((c.pid for c in psutil.net_connections(kind='tcp') if c.status=='LISTEN' and c.laddr.port==port and c.pid),None))
    backend=psutil.Process(pid)
    print('Backend',pid,backend.name(),port,get(base+'/version'),'active_agent',read_config()['agents'].get('active_agent'))
    print('WebView2 processes',len([p for p in psutil.Process(app.pid).children(recursive=True) if p.name().lower()=='msedgewebview2.exe']))


def quit_desktop():
    win32gui.PostMessage(hwnd,win32con.WM_CLOSE,0,0)
    time.sleep(1)
    action=wait('Quit completely',lambda: match('Quit completely') or match('Quit App') or match('退出应用'),15)
    click(action)
    assert app.wait(75)==0
    wait('backend exit',lambda:not backend.is_running(),45)
    print('Fully quit',app.pid,backend.pid)
    time.sleep(2)



def add_models_and_plugins():
    addr='http://127.0.0.1:9/v1'
    provider='mock7841'
    session=requests.Session()
    for method,route,data in [
        ('POST','/models/custom-providers',dict(id=provider,name="Fixture7841",default_base_url=addr,chat_model="OpenAIChatModel",
           models=[dict(id="cedar-main",name="CedarMain7841"),dict(id="cedar-extra",name="CedarExtra7841")])),
        ('PUT',f'/models/{provider}/config',dict(api_key='test-key-mock',base_url=addr,auto_discover=False)),
        ('PUT','/models/active',dict(provider_id=provider,model="cedar-main",scope="global")),
    ]:
        resp=session.request(method,base+route,json=data,timeout=50)
        print('Fixture',route,resp.status_code)
        if not resp.ok:
            print(resp.text[:450])
            resp.raise_for_status()
    print('Active',get(base+'/models/active?scope=global'))
    import shutil
    for n,component in enumerate(['chrome','computer-use'],4):
        shutil.make_archive('dist/plugin'+str(n),'zip','matching/plugins/bundle/'+component)
    for n in [4,5,0,1,2,3]:
        with open(f'dist/plugin{n}.zip','rb') as src:
            r=session.post(base+'/plugins/upload',files={'file':(f'plugin{n}.zip',src,'application/zip')},timeout=135)
        print('Installed',n,r.status_code, r.text[:360] if not r.ok else '')
        if n==2 and not r.ok and (work/'desktop.log').exists():
            for line in [l for l in (work/'desktop.log').read_text(encoding='utf8',errors='replace').splitlines() if re.search(r'No solution|unavailable|chardet|pathspec|pytrash|puremagic|incompatible',l,re.I)][-5:]:
                if not any(word in line.lower() for word in ['https:', 'api_key', 'token', 'secret']): print("DEP",line[:200])
    print('Plugins on disk', [x.parent.name for x in (work/'plugins').glob('*/plugin.json')])
    catalog('setup')

def catalog(stage):
    rows=get(base+'/frontend_plugin')
    print('CATALOG',stage,[(r['id'],r.get('version'),r.get('status')) for r in rows if r.get("frontend_entry") or r['id'] in ["qwenpaw-plugin-file-tools","qwenpaw-plugin-process-tools","chrome","computer-use"]])
    return [r["id"] for r in rows]

def find_item(items,pattern):
    pos=[x for x in items if re.search(pattern,x[0],re.I) and x[1] in ('Button','Text','MenuItem','Hyperlink','ListItem')]
    return next((x for x in pos if x[1]=='Button'),pos[0] if pos else None)

def visible(items):
    return {k:bool(find_item(items,p)) for k,p in dict(main='CedarMain7841|cedar-main',extra='CedarExtra7841|cedar-extra',select='^Select (?:a )?model$|^Thinking intensity$|^选择模型$',long='长文本|打开编辑器',prompt='优化').items()}

def observe(step,items):
    report=dict(stage=step,desktop_pid=app.pid,backend_pid=backend.pid,t=round(time.monotonic()-stage_time,2),catalog=catalog(step),shown=visible(items))
    print('BEFORE INTERACTION',step,report['shown'])
    choice=find_item(items,r'^Select (?:a )?model$|^Thinking intensity$|^选择模型$') or find_item(items,'CedarMain7841|cedar-main')
    if choice:
        click(choice)
        time.sleep(1.6)
        options=capture(step+'-model-dropdown')
        sub=find_item(options,r'^Select (?:a )?model$|^选择模型$|CedarMain7841|cedar-main')
        if choice[0]=='Thinking intensity' and sub and not visible(options)['extra']:
            click(sub)
            time.sleep(1.5)
            options=capture(step+'-all-models')
        flags=visible(options)
        print('MODEL MENU',step,[x[:2] for x in options if 'cedar' in x[0].lower() or '7841' in x[0] or 'model' in x[0].lower() or 'thinking' in x[0].lower()][:20])
        report['dropdown_both']=flags['main'] and flags['extra']
        keyboard.send_keys('{ESC}')
        time.sleep(.45)
        if visible(controls())['extra'] or match('Restore default model',controls()):
            mouse.click(coords=(349,260))
            time.sleep(.45)
    longtext=find_item(controls(),r'长文本|打开编辑器')
    if longtext:
        click(longtext)
        time.sleep(.85)
        dialog=capture(step+'-longtext')
        report['long_content']=any('保存并加入附件' in x[0] or '长文本输入' in x[0] for x in dialog)
        cancel=match('取消',dialog)
        if cancel:
            click(cancel)
        else:
            keyboard.send_keys('{ESC}')
        time.sleep(.45)
    opt=find_item(controls(),r'优化')
    if opt:
        if get(base+'/version')['version']=='2.2.1':
            click((*opt[:4],opt[2]+14,opt[-1]))
        else:
            click(opt)
        time.sleep(1.35)
        dialog=capture(step+'-prompt')
        report['prompt_content']=any(re.search('优化设置|模板管理|原始提示词|优化结果|选择模板|当前输入|内置模板',x[0]) for x in dialog)
        close=find_item(dialog,r'^✕|关闭（清除状态）')
        if close:
            click(close)
        else:
            keyboard.send_keys('{ESC}')
        time.sleep(.45)
    print('RESULT',json.dumps(report,ensure_ascii=False))
    result.append(report)
    (evidence/'result.json').write_text(json.dumps(result,indent=2),encoding='utf-8')

def trace(stage):
    paths=[]
    logfile=root/(stage+'.json')
    if not logfile.exists():
        print("No WebView2 NetLog available")
        return
    with logfile.open(encoding='utf8',errors='replace') as f:
        for line in f:
            if '/api/' not in line:
                continue
            try:
                d=json.loads(line.rstrip().rstrip(','))
                url=urlsplit(d['params']['url'])
            except Exception:
                continue
            if url.hostname not in ('127.0.0.1','localhost'): continue
            if re.match(r'/api/(frontend_plugin|models\b|chats/thinking-default|version|auth/status|agents$)',url.path):
                paths.append((d['time'],url.path,d['source']['id']))
    print('WebView2 navigation',stage,len(paths),'requests; plugin catalog requests',len(set(x[2] for x in paths if x[1]=='/api/frontend_plugin')),'scripts',sorted({x[1] for x in paths if '/files/' in x[1]}))
    (evidence/(stage+'-net.json')).write_text(json.dumps(paths,indent=1))

def test():
    print('OS',platform.platform())
    launch('setup')
    time.sleep(6)
    capture('setup')
    add_models_and_plugins()
    quit_desktop()
    trials=['fresh-a','fresh-a','fresh-b','delay-test']
    if os.getenv('MODE')=='delay': trials=['delay-test']
    if os.getenv('MODE')=='repeat': trials=['fresh-a','delay-test']
    if os.getenv('MODE')=='original': trials=['fresh-a','fresh-a','fresh-b']
    for idx,profile in enumerate(trials,1):
        if profile=='delay-test':
            print('CONTROLLED DELAY ONLY: first phase-2 plugin awaits 12 seconds while server runs')
            fixture=work/'plugins'/'aaa-startup-7841'
            fixture.mkdir(exist_ok=True)
            (fixture/'plugin.json').write_text(json.dumps(dict(id=fixture.name,version='1.0.0',type='general',name='Timing control',entry=dict(backend='plugin.py'))))
            (fixture/'plugin.py').write_text("""import asyncio, time
from pathlib import Path
class Plugin:
    async def register(self, api):
        stamp=Path(__file__).parent / 'phase.txt'
        stamp.write_text(str(time.time()))
        await asyncio.sleep(12)
        stamp.write_text(stamp.read_text()+' '+str(time.time()))
plugin=Plugin()
""")
        stage=f'{idx}-{profile}'
        print("Cold",stage,'existing WebView profile',(root/profile).exists())
        launch(stage,profile)
        if profile=='delay-test':
            for _ in range(5):
                print('TIMELINE',time.time(),catalog('before-delay-completes'))
                time.sleep(.55)
        else:
            time.sleep(3)
        early=capture(stage+'-early')
        print('EARLY',stage,visible(early),catalog('early'))
        time.sleep(14)
        def ready_panels():
            active={r["id"] for r in get(base+'/frontend_plugin') if r.get("status")=="active"}
            return {"longtext-input","prompt-optimizer-plus"}.issubset(active)
        wait('two active panel plugins in backend',ready_panels,70)
        print('BOTH PLUGINS ACTIVE',stage,round(time.monotonic()-stage_time,1))
        time.sleep(24 if idx==1 else 12)
        if profile=='delay-test':
            stamp=fixture/'phase.txt'
            print('DELAY INTERVAL',stamp.read_text() if stamp.exists() else 'not applied',time.time())
        items=capture(stage+'-settled')
        observe(stage+'-settled',items)
        print('F5 in desktop',stage,time.time())
        win32gui.SetForegroundWindow(hwnd)
        keyboard.send_keys('{F5}')
        time.sleep(1)
        capture(stage+'-refreshing')
        time.sleep(8)
        observe(stage+'-F5',capture(stage+'-F5'))
        quit_desktop()
        trace(stage)
        desktop=work/'desktop.log'
        if desktop.exists():
            data=desktop.read_text(encoding='utf8',errors='replace')
            trace_lines=[m.group() for m in re.finditer(r'(?:GET|OPTIONS) /api/(?:frontend_plugin(?:/[\w\./-]+)?|chats/thinking-default|models(?:/active)?)(?: HTTP/[\d.]+)? \d\d\d',data)]
            print('ROUTES',stage,trace_lines[-22:])
            for phrase in ['Server ready','Agent startup complete','Core agents ready','Scanning plugin directory','Loaded plugin','Activated plugin']:
                print('DIAGNOSTIC',phrase, [l[:25] for l in data.splitlines() if phrase.lower() in l.lower()][-3:])
    for row in result:
        print('SUMMARY',row['stage'],{k:row.get(k) for k in ('dropdown_both','long_content','prompt_content')})
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf8') as out:
        print('### Native Windows desktop cold starts on aa9216421',file=out)
        print('Each observation follows a new backend and WebView2 process. Both plugin records were active for at least 12 seconds before opening the menu. A successful run means the observations and refresh controls were collected. Missing panels before F5 reproduce #7841.',file=out)
        print('| Trial | Time since launch | Both models in menu | Long text opens | Prompt optimizer opens |',file=out)
        print('| --- | --- | --- | --- | --- |',file=out)
        for x in result:
            print('|',x['stage'],'|',x['t'],'s |', ' | '.join('yes' if x.get(k) else 'no' for k in ('dropdown_both','long_content','prompt_content')),'|',file=out)
    assert all(r.get('long_content') and r.get('prompt_content') for r in result if r['stage'].endswith('-F5')), 'Missing panel control after F5'
    if not all(r.get('dropdown_both') for r in result):
        raise RuntimeError("Model menu not confirmed at every step")
    for k in ('long_content','prompt_content'):
        if not any(r.get(k) for r in result):
            raise RuntimeError("No positive control for "+k)

try:
    test()
except Exception:
    print('Desktop exit code',app.poll() if app else None,'work files',[x.name for x in work.glob('*')][:20])
    if app and app.poll() is None:
        print('Child processes',[p.name() for p in psutil.Process(app.pid).children(recursive=True)][:28])
    items=capture('failure')
    print('UI failure details',str(items)[:2300])
    raise

