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


mac=False
panels = {"longtext-input","prompt-optimizer-plus"}

def launch(stage,profile='normal'):
    global app, hwnd, base, backend, stage_time
    stage_time=time.monotonic()
    hwnd=None
    log=root/(stage+'.json')
    env=dict(os.environ,QWENPAW_WORKING_DIR=str(work),QWENPAW_SECRET_DIR=str(root/'secret'),
             WEBVIEW2_USER_DATA_FOLDER=str(root/profile),
             WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=f'--force-renderer-accessibility')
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



def type_sample(trial,box,value):
    click(box)
    if os.name=='nt':
        keyboard.send_keys(value,pause=.03)
    else:
        keys.write(value,interval=.04)
    time.sleep(.55)
    return capture(trial)

result84 = dict(package=os.environ['VARIANT'],os=platform.system())
def observe_inputs():
    # Passive change listeners and resource timings, no fetch or DOM interception.
    dest=work/'plugins'/'zz-observe-files'
    dest.mkdir(exist_ok=True,parents=True)
    (dest/'plugin.json').write_text(json.dumps(dict(id=dest.name,type='frontend',version='1.0.0',name='Observe file input targets',entry={'frontend':'report.js'})))
    js=r"""
    const panel=document.createElement('span');
    panel.style.cssText='position:fixed;left:2px;bottom:0;pointer-events:none;font:11px monospace;color:#333;background:white;z-index:2147483647';
    document.body.append(panel);
    const changes=[], uploads=[];
    let routes='-';
    const show=()=>panel.textContent='OBS7841 inputs='+changes.join(',')+' uploads='+uploads.length+' routes='+routes;
    show();
    document.addEventListener('change',ev=>{
        const node=ev.target;
        if (!node.matches('input[type=file]')) return;
        const nodes=[...document.querySelectorAll('input[type=file]')];
        const box=node.closest('.ant-upload-wrapper');
        const kind=box?.querySelector('[data-composer-tool="attach"]')?'paperclip':
          node.closest('.ant-upload-drag,[class*="attachment-placeholder"]')?'drag':
          node.closest('[class*="attachment"]')?'filelist':'other';
        const visible=node.parentElement.getClientRects().length?'visible':'hidden';
        changes.push(kind+'-'+visible+'-'+nodes.indexOf(node)+'of'+nodes.length);
        show();
    },{capture:true,passive:true});
    try {new PerformanceObserver(list=>{
      for (let entry of list.getEntries()) if(entry.name.split('?')[0].endsWith('/api/console/upload')) uploads.push(entry.startTime);
      show();
    }).observe({entryTypes:['resource']});} catch {}
    const path='/prompt-optimizer-plus/templates';
    async function probe(url){
        try {
          const r=await fetch(url+'?qa=1',{headers:{'Content-Type':'application/json','X-Agent-Id':'default'},cache:'no-store'});
          const type=r.headers.get('Content-Type')?.split(';')[0], data=await r.json().catch(()=>null);
          return [r.status,type,data?.templates?.length??'-'].join('/');
        } catch(e) {return e.name;}
    }
    const handle=setInterval(async()=>{
       if(!document.querySelector('.po-input-edit')) return;
       clearInterval(handle);
       const relative=await probe('/api'+path);
       const sdk=await probe(window.QwenPaw.host.getApiUrl(path));
       routes='relative='+relative+' SDK='+sdk;
       show();
    },350);
    """
    (dest/'report.js').write_text(js)
def obs(phase,rows):
    seen=[r[0] for r in rows if 'OBS7841' in r[0]]
    if seen: result84[phase]=seen
    print('OBS',phase,seen)
def by_bytes(marker):
    return [p.name for p in work.rglob('*.txt') if p.is_file() and p.stat().st_size==len(marker) and p.read_bytes()==marker.encode()]
def verify_files():
    print('STORED FILES',[(p.name,p.stat().st_size) for p in work.rglob('*.txt') if p.is_file() and ('长文本' in p.name or 'media' in p.parts)])
    for index,marker in enumerate(['784107841078410784','7841sampleusertext','784103control']):
        result84['matching_file_'+str(index+1)]=by_bytes(marker)
    print('OBSERVED OUTCOME',json.dumps(result84,ensure_ascii=False))
    (evidence/'outcome.json').write_text(json.dumps(result84,ensure_ascii=False,indent=2),encoding='utf-8')
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as out:
        print('### Diagnostic results (completed means measurements captured, not a product pass)',file=out)
        print('~~~json\n'+json.dumps(result84,ensure_ascii=False,indent=2)+'\n~~~',file=out)
    assert result84.get('editor_1') and result84.get('editor_2') and result84.get('matching_file_1') and result84.get('api_count') and ('ui_empty' in result84)
def write_attachment(trial,editor,marker='784107841078410784'):
    area=next((r for r in editor if r[1]=='Edit' and r[5]-r[3]>150),None)
    save=next((r for r in editor if r[1]=='Button' and '保存并加入附件' in r[0]),None)
    print('LONGTEXT CONTROLS',area,save)
    assert area and save,'Long text editor not interactive'
    typed=type_sample(trial+'-typed',area,marker)
    print('CHAR COUNT',[(x[0][:32],x[1]) for x in typed if str(len(marker))+' 字' in x[0]])
    clicked=time.monotonic()
    click(save)
    time.sleep(4.3)
    items=capture(trial+'-attachment')
    labels=[r[0][:180] for r in items if '.txt' in r[0] or '长文本_' in r[0]]
    idx=1 if marker.startswith('78410') else 2
    result84['editor_'+str(idx)]=True
    result84['cards_'+str(idx)]=labels
    obs('after_save_'+str(idx),items)
    while time.monotonic()-clicked<40:
        media=[p.name for p in work.rglob('*.txt') if p.is_file() and p.stat().st_size==len(marker) and p.read_bytes()==marker.encode()]
        if media: break
        time.sleep(.45)
    print('ATTACHMENT',trial,'names',labels[:4],'exact bytes',media,'elapsed',round(time.monotonic()-clicked,2))
    if not media: print('Test media file names and sizes',[(p.name,p.stat().st_size) for p in work.rglob('*') if p.is_file() and ('长文本' in p.name or 'media' in p.parts)][:12])
    return bool(media and (labels or not mac))
def prompt_diagnostic(trial,dialog):
    boxes=[r for r in dialog if r[1]=='Edit' and 45<=r[5]-r[3]<=190 and r[4]-r[2]>260]
    print('PROMPT EDITORS',boxes)
    if boxes:
        box=next((r for r in boxes if '原始提示词' in r[0]),None) or min(boxes,key=lambda r:r[3])
        type_sample(trial+'-prompt-typed',box,'testprompt7841')
    time.sleep(5)
    items=capture(trial+'-prompt-settled')
    texts=[r[0] for r in items]
    api=requests.get(base+'/prompt-optimizer-plus/templates',headers={'X-Agent-Id':'default'},timeout=10)
    templates=api.json().get('templates',[]) if api.status_code==200 else []
    names=[row['name'] for row in templates]
    visible_names=[n for n in names if any(n in txt for txt in texts)]
    obs('routes',items)
    result84.update(api_count=len(names),ui_names=visible_names,ui_empty=any('暂无模板' in t for t in texts))
    print('PLUGIN TEMPLATES',trial,'backend',api.status_code,'total',len(names),'displayed',visible_names,'empty label',any('暂无模板' in t for t in texts))


def paperclip_control():
    # Feed an independent file to the normal attachment picker. Keep the failing plugin cards in situ.
    if os.name=='nt':
        button=match('Attach files',controls())
    else:
        button=find(controls(),r'^Attach files$|^添加附件$|^上传附件$')
    if not button:
        print('No paperclip button found')
        return
    path=root/'qa-control.txt'
    path.write_bytes(b'784103control')
    click(button)
    time.sleep(1.7)
    if os.name=='nt':
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardText(str(path),win32con.CF_UNICODETEXT)
        finally: win32clipboard.CloseClipboard()
        ImageGrab.grab().save(evidence/'chooser.png')
        keyboard.send_keys('^v{ENTER}',pause=.2)
    elif mac:
        screenshot('chooser')
        subprocess.run(['pbcopy'],input=str(path).encode(),check=True)
        key('command+shift+g')
        key('command+v')
        time.sleep(1.2)
        key('enter')
        time.sleep(.8)
        key('enter')
    else:
        screenshot('chooser')
        key('ctrl+l')
        subprocess.run(['xdotool','type','--delay','20',str(path)],check=True)
        key('Return')
    time.sleep(5)
    rows=capture('paperclip-control')
    obs('control',rows)
    print('REGULAR PICKER FILE',by_bytes('784103control'))
def observe(step,items):
    report=dict(stage=step,desktop_pid=app.pid,backend_pid=backend.pid,t=round(time.monotonic()-stage_time,2),catalog=catalog(step),shown=visible(items))
    for key,pattern in [('long','长文本|打开编辑器'),('prompt','优化')]:
        item=find_item(items,pattern)
        matching=[x[:2] for x in items if item and x[1]==item[1] and re.search(pattern,x[0])]
        print('ENTRY COUNT',step,key,matching)
        report[key+'_count']=len(matching)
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
        if step.endswith('-settled'):
            report['attachment_verified']=write_attachment(step,dialog)
            if report['attachment_verified']:
                time.sleep(.75)
                click(find_item(controls(),r'长文本|打开编辑器'))
                time.sleep(1.15)
                report['second']=write_attachment(step+'-second',capture(step+'-second-editor'),'7841sampleusertext')
        elif cancel:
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
        if step.endswith('-settled'): prompt_diagnostic(step,dialog)
        close=find_item(dialog,r'^✕|关闭（清除状态）')
        if close:
            click(close)
        else:
            keyboard.send_keys('{ESC}')
        time.sleep(.45)
    print('RESULT',json.dumps(report,ensure_ascii=False))
    result.append(report)
    (evidence/'result.json').write_text(json.dumps(result,indent=2),encoding='utf-8')


def test():
    print('OS',platform.platform())
    launch('setup')
    time.sleep(10)
    capture('setup')
    add_models_and_plugins()
    quit_desktop()
    observe_inputs()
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

    launch('cold','fresh')
    def activated():
        return panels.issubset({p['id'] for p in get(base+'/frontend_plugin') if p.get('status')=='active'})
    wait('plugin activation',activated,120)
    start,stop=map(float,(fixture/'phase.txt').read_text().split())
    print('DELAY',stop-start)
    assert stop-start>11.9
    time.sleep(9)
    first=visible(capture('cold-before-reload'))
    result84['controls_before_reopen']=[first['long'],first['prompt']]
    print('COLD START',result84)
    win32gui.SetForegroundWindow(hwnd)
    print('F5 for matched comparison on ready backend')
    keyboard.send_keys('{F5}')
    time.sleep(9)
    wait('both controls after F5',lambda:all(visible(controls())[k] for k in ['long','prompt']),35)
    observe('after-F5-settled',capture('after-F5'))
    try: paperclip_control()
    except Exception as e: print('Picker check skipped',str(e)[:150])
    verify_files()
    quit_desktop()
try:
    test()
except Exception:
    print('Desktop exit code',app.poll() if app else None,'work files',[x.name for x in work.glob('*')][:20])
    if app and app.poll() is None:
        print('Child processes',[p.name() for p in psutil.Process(app.pid).children(recursive=True)][:28])
    items=capture('failure')
    print('UI failure details',str(items)[:2300])
    raise
