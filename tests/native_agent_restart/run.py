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

root = Path(tempfile.mkdtemp(prefix="agent-4182-"))
work = root / "data"
cfg = work / "config.json"
evidence = Path("evidence")
evidence.mkdir(exist_ok=True)
result = []
app = None
hwnd = None
ui = Desktop(backend="uia")
custom = "PA_hai"

labels = {}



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


def configure(agent):
    assert app.poll() == 0 and not backend.is_running()
    config = read_config()
    assert agent in config["agents"]["profiles"]
    config["agents"]["active_agent"] = agent
    cfg.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Changed only agents.active_agent while desktop and backend stopped:", agent)


def setup():
    created=get(base+"/agents",{"id":custom,"name":custom,"language":"en"})
    assert created["id"]==custom,created.get("id")
    def both_ready():
        data=get(base+"/agents")["agents"]
        ids=[a["id"] for a in data if a.get("enabled") and a.get("startup_status") not in ("starting","pending")]
        return custom in ids and "default" in ids
    wait("two enabled agents",both_ready,100)
    for agent in ("default",custom):
        marker="History4182-"+agent
        get(base+"/chats",{"name":marker,"user_id":"default","session_id":"console:4182-"+agent,"channel":"console"},agent)
        assert marker in [c["name"] for c in get(base+"/chats",agent=agent)]
    print("Distinct chat markers created for both agents")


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
    ImageGrab.grab().save(evidence/(stage+'.png'))
    items=controls() if hwnd and win32gui.IsWindow(hwnd) else []
    (evidence/(stage+'-ui.json')).write_text(json.dumps(items,ensure_ascii=False,indent=1), encoding='utf-8')
    print('Controls',stage,str([x[:2] for x in items if x[1] in ['Text','Button','ComboBox','ListItem']])[:680])
    return items


def match(text,items=None):
    if items is None:
        items=controls()
    return next((x for x in items if x[0]==text and x[1] in ('Text','Button','ListItem','ComboBox','Hyperlink')),None)


def agent_label(items):
    for key in ('PA_hai','Default Agent','Default','默认智能体'):
        if match(key,items):
            return key


def open_ui():
    items=controls()
    if agent_label(items):
        return True
    expand=match('Expand sidebar',items)
    if expand:
        click(expand)
        time.sleep(.8)
    return False


def launch(stage,profile='normal'):
    global app, hwnd, base, backend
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
        runtime=json.loads((work/'runtime/shared/runtime.json').read_text())
        url=f'http://127.0.0.1:{runtime["port"]}/api'
        if get(url+'/version'):
            return url
    base=wait('shared runtime',ready,145)
    port=urlsplit(base).port
    pid=wait('backend PID',lambda:next((c.pid for c in psutil.net_connections(kind='tcp') if c.status=='LISTEN' and c.laddr.port==port and c.pid),None))
    backend=psutil.Process(pid)
    print('Backend',pid,backend.name(),port,get(base+'/version'),'active_agent',read_config()['agents'].get('active_agent'))
    print('WebView2 processes',len([p for p in psutil.Process(app.pid).children(recursive=True) if p.name().lower()=='msedgewebview2.exe']))
    time.sleep(5)
    capture(stage+'-boot')
    wait('agent selector',open_ui,40)
    time.sleep(2)


def quit_desktop():
    win32gui.PostMessage(hwnd,win32con.WM_CLOSE,0,0)
    time.sleep(1)
    capture('exit-'+str(app.pid))
    action=wait('Quit completely',lambda: match('Quit completely'),15)
    click(action)
    assert app.wait(75)==0
    wait('backend exit',lambda:not backend.is_running(),45)
    print('Fully quit',app.pid,backend.pid)
    time.sleep(2)


def snapshot(stage):
    time.sleep(2)
    items=capture(stage)
    label=agent_label(items)
    displayed=' '.join(x[0] for x in items)
    control={}
    if stage != '01_initial':
        for agent in (None,'default',custom):
            names=[chat["name"] for chat in get(base+'/chats',agent=agent)]
            control[agent or 'no-header']=[a for a in ('default',custom) if 'History4182-'+a in names]
        assert control['default']==['default'] and control[custom]==[custom],control
    row=dict(api=control,stage=stage,desktop=app.pid,backend=backend.pid,config=read_config()['agents'].get('active_agent'),
             label=label,markers=[a for a in ('default',custom) if 'History4182-'+a in displayed])
    result.append(row)
    print('SAMPLE',json.dumps(row,ensure_ascii=False))
    (evidence/'result.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    return label


def select(agent):
    print('Switch via UI to',agent)
    items=controls()
    pick=match(agent_label(items),items)
    click(pick)
    time.sleep(.8)
    items=capture('dropdown-'+agent)
    option=match('ID: '+agent,items) or match(labels[agent],items)
    if not option:
        option=next((x for x in items if 'ID: '+agent in x[0] and x[1] in ('ListItem','Text')),None)
    if not option:
        raise RuntimeError('Missing option '+agent)
    click(option)
    time.sleep(2)
    wait('switched to '+agent,lambda: agent_label(controls())==labels[agent],12)


def test():
    print('OS',platform.platform())
    launch('setup')
    labels['default']=snapshot('01_initial')
    labels[custom]=custom
    setup()
    quit_desktop()
    configure(custom)
    for idx,profile in enumerate(['clean-a','clean-a','clean-b'],1):
        stage=f'{idx}-{profile}'
        print('Profile exists before launch:',(root/profile).exists())
        launch(stage,profile)
        snapshot(stage+'-initial')
        for sec in (10,20):
            time.sleep(sec)
            snapshot(stage+f'-plus-{10 if sec==10 else 30}s')
        if idx==3:
            select(custom)
            snapshot(stage+'-clicked-custom')
            select('default')
            snapshot(stage+'-clicked-default')
        quit_desktop()
        assert read_config()['agents'].get('active_agent')==custom
    print('Recorded clean and repeat launches, with explicit and implicit GET /api/chats controls.')


try:
    test()
except Exception:
    print('Desktop exit code',app.poll() if app else None,'work files',[x.name for x in work.glob('*')][:20])
    if app and app.poll() is None:
        print('Child processes',[p.name() for p in psutil.Process(app.pid).children(recursive=True)][:28])
    items=capture('failure')
    print('UI failure details',str(items)[:2300])
    raise
finally:
    for logfile in root.glob('*.json'):
        found=[]
        for line in logfile.open(encoding='utf-8',errors='replace'):
            if 'x-agent-id' in line.lower() and '/api/chats' in line:
                import re
                found+=re.findall(r'x-agent-id: (default|PA_hai)',line,re.I)
        print('Chat request agent headers',logfile.name,found[:20])
