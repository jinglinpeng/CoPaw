from __future__ import annotations
import json,os,re,sys,platform,subprocess,tempfile,threading,time,shutil
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen,Request
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import requests,psutil
from PIL import ImageGrab
import pyautogui as keys
keys.PAUSE=.10
mac=sys.platform=='darwin'
if mac:
    import Quartz, AppKit, ApplicationServices as AX
    print("macOS event and accessibility availability",Quartz.CGPreflightPostEventAccess(), AX.AXIsProcessTrusted())
else:
    sys.path.append('/usr/lib/python3/dist-packages')
    import pyatspi as at
root=Path(tempfile.mkdtemp(prefix='native-7841-'))
work=root/'data'
cfg=work/'config.json'
evidence=Path('evidence')
evidence.mkdir(exist_ok=True)
panels={'longtext-input','prompt-optimizer-plus'}
observations=[]
pids=[]
stage='init'
app=None
wid=None
mode=os.getenv('ACCESS','auto')
using_probe=False
def wait(label,fn,timeout=45):
    end=time.monotonic()+timeout
    last=None
    while time.monotonic()<end:
        try:
            value=fn()
            if value: return value
        except Exception as exc: last=exc
        time.sleep(.35)
    raise RuntimeError('Timed out: '+label+' '+str(last))
def get(url):
    with urlopen(url,timeout=4) as res: return json.load(res)
def output(*args):
    return subprocess.check_output(args,text=True,timeout=10,stderr=subprocess.DEVNULL).strip()
def screenshot(name):
    f=evidence/(name+'.png')
    try:
        if mac: subprocess.run(['/usr/sbin/screencapture','-x','-m',str(f)],timeout=10,check=True)
        else: ImageGrab.grab().save(f)
    except Exception as ex: print("screenshot",ex)
def macwindow():
    windows=Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
    return next(w['kCGWindowBounds'] for w in windows if w['kCGWindowOwnerPID']==app.pid and w['kCGWindowLayer']==0 and w['kCGWindowBounds']['Width']>400)
def windowBounds():
    if mac:
        b=macwindow()
        return tuple(int(b[k]) for k in ('X','Y','Width','Height'))
    g=dict(l.split('=',1) for l in output('xdotool','getwindowgeometry','--shell',wid).splitlines() if '=' in l)
    return tuple(int(g[k]) for k in ('X','Y','WIDTH','HEIGHT'))
def focus():
    if mac:
        native=AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(app.pid)
        native.activateWithOptions_(AppKit.NSApplicationActivateIgnoringOtherApps)
    else: output('xdotool','windowactivate','--sync',wid)
    time.sleep(.25)
def mac_items():
    def attr(node,k):
        err,val=AX.AXUIElementCopyAttributeValue(node,k,None)
        return val if not err else None
    def vec(v,typ):
        ok,point=AX.AXValueGetValue(v,typ,None)
        if not ok: raise ValueError('No position')
        return tuple(map(int,point))
    items=[]
    axapp=AX.AXUIElementCreateApplication(app.pid)
    AX.AXUIElementSetMessagingTimeout(axapp,2.)
    AX.AXUIElementSetAttributeValue(axapp,'AXManualAccessibility',True)
    AX.AXUIElementSetAttributeValue(axapp,'AXEnhancedUserInterface',True)
    stack=list(attr(axapp,'AXWindows') or [])
    count=0
    while stack and count < 1600:
        node=stack.pop()
        count+=1
        role=attr(node,'AXRole') or ''
        stack.extend(reversed(list(attr(node,'AXChildren') or [])))
        if role in ('AXWindow','AXScrollArea','AXWebArea','AXImage','AXSplitGroup','AXApplication'): continue
        kind={'AXButton':'Button','AXPopUpButton':'Button','AXTextArea':'Edit','AXTextField':'Edit','AXSearchField':'Edit'}.get(role,'Text')
        parts=[attr(node,k) for k in ('AXTitle','AXDescription','AXValue','AXHelp','AXPlaceholderValue')]
        name=' '.join(dict.fromkeys(v.strip() for v in parts if isinstance(v,str) and v.strip()))
        if not name and kind!='Edit': continue
        try:
            x,y=vec(attr(node,'AXPosition'), AX.kAXValueCGPointType)
            w,h=vec(attr(node,'AXSize'), AX.kAXValueCGSizeType)
        except Exception as exc:
            if name and len(items)<1: print('mac AX geometry',type(exc).__name__,str(exc)[:120])
            continue
        if w>0 and h>0 and x>=0 and y>=0: items.append((name[:250],kind,x,y,x+w,y+h))
    return items
def gtk_items():
    desktop=at.Registry.getDesktop(0)
    items=[]
    for owner in list(desktop):
        try: name=owner.name.lower()
        except Exception: continue
        if not any(x in name for x in ('qwen','webkit','tauri')): continue
        stack=[owner]
        while stack and len(items)<1200:
            node=stack.pop()
            try:
                stack.extend(reversed(list(node)))
                role=node.getRoleName()
                if role in ('window','frame','document web','application','scroll pane','icon','image'): continue
                kind='Button' if 'button' in role else ('Edit' if role in ('text','entry','password text','multi line text') and node.getState().contains(at.STATE_EDITABLE) else 'Text')
                parts=[node.name,node.description]
                if role in ('text','entry','static','paragraph','label','heading') and not node.name:
                    try: parts.append(node.queryText().getText(0,-1))
                    except Exception: pass
                name=' '.join(dict.fromkeys(t.strip() for t in parts if t and t.strip()))
                if not name and kind!='Edit': continue
                box=node.queryComponent().getExtents(at.DESKTOP_COORDS)
                x,y,w,h=box.x,box.y,box.width,box.height
                if w>0 and h>0 and x>=0 and y>=0: items.append((name[:250],kind,x,y,x+w,y+h))
            except Exception: continue
    return items
def accessible():
    return mac_items() if mac else gtk_items()

state={}
def controls(): return accessible()
def capture(name):
    screenshot(name)
    items=controls()
    (evidence/(name+'.json')).write_text(json.dumps(dict(items=items,startup_ms=state.get('times',[])),ensure_ascii=False,indent=1))
    print('VISIBLE',name,'rows',len(items),[x[:2] for x in items if x[1]=='Button'][-21:])
    return items
def click(item):
    assert item is not None
    name,kind,l,t,r,b=item
    x,y=int((l+r)/2),int((t+b)/2)
    print("NATIVE CLICK",name[:75],kind,x,y)
    if mac:
        front=AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if front.processIdentifier()!=app.pid: focus()
        keys.moveTo(x,y,.10)
        keys.click()
    else:
        output('xdotool','mousemove',str(x),str(y),'click','1')
    time.sleep(.70)
def key(seq):
    if mac: keys.hotkey(*seq.split('+'))
    else: output('xdotool','key','--clearmodifiers',seq)
    time.sleep(.5)
def find(items,pattern,kind=None):
    rows=[r for r in items if re.search(pattern,r[0],re.I) and (not kind or r[1]==kind)]
    return min(rows,key=lambda r:(r[1]!='Button',len(r[0])),default=None)
def matching(pattern,timeout=12):
    return wait('visible control '+pattern,lambda:find(controls(),pattern),timeout)
def alive(proc):
    try:
        return proc.is_running() and proc.status()!=psutil.STATUS_ZOMBIE
    except psutil.Error: return False
def launch(trial):
    global app,base,backend,wid,stage,t0,child,state
    t0=time.monotonic()
    stage=trial
    state={}
    env=dict(QWENPAW_WORKING_DIR=str(work),QWENPAW_SECRET_DIR=str(root/'secret'),QWENPAW_TELEMETRY_DISABLED='1')
    print('START',stage,platform.platform(),platform.machine())
    if mac:
        bundle=Path(os.environ['APP_BUNDLE']).resolve()
        env['PATH']='/usr/bin:/bin:/usr/sbin:/sbin'
        previous={p.pid for p in psutil.process_iter()}
        subprocess.run(['/usr/bin/open','-n',str(bundle),*[s for k,v in env.items() for s in ('--env',k+'='+v)]],check=True)
        def process():
            for p in psutil.process_iter(['pid','name','exe']):
                if p.pid not in previous and p.info['exe']==str(bundle/'Contents/MacOS/qwenpaw-desktop'): return p
        app=wait('Tauri LaunchServices process',process,80)
        wait('WKWebView main window',macwindow)
    else:
        child=subprocess.Popen(['/usr/bin/qwenpaw-desktop'],env={**os.environ,**env},stdout=(root/(trial+'.log')).open('w'),stderr=subprocess.STDOUT)
        app=psutil.Process(child.pid)
        def window():
            rows=output('xdotool','search','--onlyvisible','--pid',str(app.pid)).split()
            return next((w for w in rows if 'QwenPaw' in output('xdotool','getwindowname',w)),None)
        wid=wait('GTK main window',window,60)
        output('wmctrl','-ir',hex(int(wid)),'-b','add,maximized_vert,maximized_horz')
    focus()
    def ready():
        runtime=json.loads((work/'runtime/shared/runtime.json').read_text())
        origin='http://127.0.0.1:'+str(runtime['port'])+'/api'
        if get(origin+'/version'): return origin
    base=wait('desktop host',ready,160)
    port=urlsplit(base).port
    def find_backend():
        if mac: return int(output('/usr/sbin/lsof','-nP',f'-iTCP:{port}','-sTCP:LISTEN','-t').splitlines()[0])
        return next((r.pid for r in psutil.net_connections(kind='tcp') if r.status=='LISTEN' and r.laddr.port==port and r.pid),None)
    backend=psutil.Process(wait('host PID',find_backend))
    assert all(app.pid!=a for a,b in pids),pids
    pids.append((app.pid,backend.pid))
    print('NATIVE',app.name(),app.pid,'backend',backend.name(),backend.pid,'display',keys.size(),'window',windowBounds(),get(base+'/version'))
    early=get(base+'/frontend_plugin?startup=1')
    if isinstance(early,list): early=dict(pending='main-array',plugins=early)
    print('EARLY API',stage,'pending',early['pending'],'panels',{r['id']:r.get('status','disk') for r in early['plugins'] if r['id'] in panels})
    return early['pending']
def quit_desktop():
    focus()
    if mac:
        bounds=macwindow()
        print('Clicking macOS window close control')
        keys.click(int(bounds['X'])+16,int(bounds['Y'])+16)
    else: key('alt+F4')
    time.sleep(1.4)
    items=capture(stage+'-quit')
    action=find(items,r'Quit completely|退出应用|完全退出')
    if action: click(action)
    elif alive(app):
        print('Selecting Quit completely by Tab from focused Run in background')
        key('Tab' if not mac else 'tab')
        key('Return' if not mac else 'enter')
    wait('desktop exit',lambda:not alive(app),40)
    time.sleep(3)
    if mac and alive(backend):
        print('Stopping isolated test backend still running after desktop exit',backend.pid)
        assert backend.name()=='qwenpaw-backend' and (app.pid,backend.pid) in pids
        backend.terminate()
    wait('backend exit',lambda:not alive(backend),60)
    if not mac: child.wait(timeout=10)
    print('CLOSED',app.pid,backend.pid)
    time.sleep(1.5)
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
        shutil.make_archive('dist/plugin'+str(n),'zip','plugins/bundle/'+component)
    for n in [4,5,0,1,2,3]:
        with open(f'dist/plugin{n}.zip','rb') as src:
            r=session.post(base+'/plugins/upload',files={'file':(f'plugin{n}.zip',src,'application/zip')},timeout=135)
        if n!=2: r.raise_for_status()
        print('Installed',n,r.status_code, r.text[:360] if not r.ok else '')
        if n==2 and not r.ok and (work/'desktop.log').exists():
            for line in [l for l in (work/'desktop.log').read_text(encoding='utf8',errors='replace').splitlines() if re.search(r'No solution|unavailable|chardet|pathspec|pytrash|puremagic|incompatible',l,re.I)][-5:]:
                if not any(word in line.lower() for word in ['https:', 'api_key', 'token', 'secret']): print("DEP",line[:200])
    print('Plugins on disk', [x.parent.name for x in (work/'plugins').glob('*/plugin.json')])
    assert panels.issubset({x.parent.name for x in (work/'plugins').glob('*/plugin.json')})


longpat=r'长文本|打开编辑器'
optpat=r'优化|提示词增强'
selectpat=r'Thinking intensity|Select (?:a )?model|选择模型|CedarMain7841|cedar-main'
def unique(items,pat):
    buttons={tuple(r[2:]) for r in items if r[1]=='Button' and re.search(pat,r[0])}
    if not buttons: buttons={tuple(r[2:]) for r in items if re.search(pat,r[0])}
    assert len(buttons)==1,(pat,buttons)
    return find(items,pat)
def ready_controls():
    items=controls()
    return items if all(find(items,p) for p in [longpat,optpat,selectpat]) else None



result84 = dict(package=os.environ['VARIANT'],os=platform.system())
def observe_inputs():
    # Passive change listeners and resource timings, no fetch or DOM interception.
    dest=work/'plugins'/'zz-observe-files'
    dest.mkdir(exist_ok=True,parents=True)
    (dest/'plugin.json').write_text(json.dumps(dict(id=dest.name,type='frontend',version='1.0.0',name='Observe file input targets',entry={'frontend':'report.js'})))
    port=0
    if not mac:
        class Report(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                data=self.rfile.read(min(600,int(self.headers.get('Content-Length',0)))).decode(errors='replace')
                if data.startswith("OBS7841 "):
                    print("WEBKIT EVENTS",data)
                    result84["events"]=data
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin","*")
                self.end_headers()
        srv=ThreadingHTTPServer(('127.0.0.1',0),Report)
        port=srv.server_port
        threading.Thread(target=srv.serve_forever,daemon=True).start()
    js=r"""
    const panel=document.createElement('span');
    panel.style.cssText='position:fixed;left:2px;bottom:0;pointer-events:none;font:11px monospace;color:#333;background:white;z-index:2147483647';
    document.body.append(panel);
    const changes=[], uploads=[];
    let routes='-';
    const show=()=>{ const value='OBS7841 inputs='+changes.join(',')+' uploads='+uploads.length+' routes='+routes;
      if(panel.textContent===value)return;
      panel.textContent=value;
      if(OUTPUTPORT)fetch('http://127.0.0.1:OUTPUTPORT/',{method:'POST',body:value}).catch(()=>{});
    };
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
    (dest/'report.js').write_text(js.replace('OUTPUTPORT',str(port)))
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
def type_sample(trial,box,value):
    click(box)
    if os.name=='nt':
        keyboard.send_keys(value,pause=.03)
    else:
        keys.write(value,interval=.04)
    time.sleep(.55)
    return capture(trial)
def prompt_flow(trial):
    click(matching(optpat))
    matching('模板管理|原始提示词|优化设置|当前输入|选择模板')
    time.sleep(.45)
    dialog=capture(trial+'-optimizer')
    assert find(dialog,'模板管理|原始提示词|优化设置|当前输入|选择模板')
    print('OPTIMIZER CONTENT OPEN',trial)
    if trial.endswith('delay-test'):
        prompt_diagnostic(trial,dialog)
    close=find(dialog,r'^✕|关闭（清除状态）|^×|清除状态')
    if close: click(close)
    else: key('esc' if mac else 'Escape')
    time.sleep(1)

def interact(trial):
    items=capture(trial+'-after-attach')
    unique(items,longpat)
    unique(items,optpat)
    click(find(items,selectpat))
    time.sleep(.55)
    options=capture(trial+'-selector')
    if not find(options,'CedarExtra7841|cedar-extra'):
        sub=find(options,r'Select (?:a )?model|选择模型|CedarMain7841|cedar-main')
        assert sub, ('no model picker',options[-25:])
        click(sub)
        time.sleep(.7)
        options=capture(trial+'-model-list')
    assert find(options,'CedarMain7841|cedar-main') and find(options,'CedarExtra7841|cedar-extra'),options[-24:]
    print('MODEL MENU BOTH',trial)
    key('esc' if mac else 'Escape')
    if find(controls(),'Restore default model|CedarExtra7841|cedar-extra'):
        x,y,w,h=windowBounds()
        keys.click(int(x+w*.67),int(y+h*.18))
        time.sleep(.8)
    if not mac: prompt_flow(trial)
    click(matching(longpat))
    matching(r'保存并加入附件|长文本输入|在此输入长文本')
    time.sleep(.55)
    editor=capture(trial+'-longtext')
    assert find(editor,r'保存并加入附件|长文本输入|在此输入长文本')
    print('LONG TEXT MODAL OPEN',trial)
    cancel=find(editor,r'取\s*消')
    if trial.endswith('delay-test'):
        saved=write_attachment(trial,editor,'784107841078410784')
        if saved:
            click(matching(longpat))
            matching(r'保存并加入附件|长文本输入|在此输入长文本')
            time.sleep(.55)
            saved=write_attachment(trial+'-second',capture(trial+'-second-editor'),'7841sampleusertext')
    elif cancel: click(cancel)
    else: key('esc' if mac else 'Escape')
    wait('editor dismissed',lambda:not find(controls(),r'保存并加入附件|长文本输入|在此输入长文本'),6)
    if not mac:
        print("AFTER TWO FILES, desktop process return",child.poll())
        if child.poll() is not None:
            log=root/'warm.log'
            print("APP EXIT",child.returncode,log.name,[l[:300] for l in log.read_text(errors='replace').splitlines()[-18:] if not re.search('token|api_key|secret|https?://',l,re.I)])
            result84['desktop_exit']=child.returncode
            verify_files()
            return
    if mac: prompt_flow(trial)
    if not find(controls(),'模板管理|原始提示词|优化设置|当前输入|选择模板'):
        final=capture(trial+'-final')
        unique(final,longpat)
        unique(final,optpat)

        try: paperclip_control()
        except Exception as e: print('Picker check skipped',str(e)[:150])
    verify_files()
def install_test_controls():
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

def test():
    launch('setup')
    time.sleep(15)
    capture('initial-profile')
    add_models_and_plugins()
    quit_desktop()
    if mode!='clean':
        install_test_controls()
    else:
        print('NORMAL START: original plugin files only, no diagnostic plugin or injected delay')
        print('Plugins on disk',[p.parent.name for p in (work/'plugins').glob('*/plugin.json')])
        assert not (work/'plugins'/'zz-observe-files').exists()
    launch('cold')
    def activated():
        return panels.issubset({p['id'] for p in get(base+'/frontend_plugin') if p.get('status')=='active'})
    wait('plugin activation',activated,120)
    if mode!='clean':
        start,stop=map(float,(work/'plugins'/'aaa-startup-7841'/'phase.txt').read_text().split())
        print('DELAY',stop-start)
        assert stop-start>11.9
    time.sleep(9)
    if mac:
        accessible()
        time.sleep(2)
    first=capture('cold-before-reopen')
    result84['controls_before_reopen']=[bool(find(first,p)) for p in (longpat,optpat)]
    print('COLD START',result84)
    # Match both versions by opening a new native client on the same ready backend.
    old,oldbackend,previous_window=app,backend,wid
    launch('warm')
    print('NATIVE CLIENTS',pids)
    assert oldbackend.pid==backend.pid, 'Backend restarted during second client start'
    time.sleep(4)
    if mode=='clean' and not mac:
        output('wmctrl','-i','-c',previous_window)
        time.sleep(2)
    if alive(old):
        assert old.name()=='qwenpaw-desktop' and old.pid!=app.pid
        old.terminate()
        wait('old window exited',lambda:not alive(old),15)
    focus()
    time.sleep(4)
    wait('both controls on ready host',ready_controls,36)
    interact('warm-delay-test')
    if alive(app): quit_desktop()
try:
    test()
except Exception:
    if not mac: print('DESKTOP STATUS',child.poll())
    print('Failure in',stage, 'view type',using_probe, 'snapshot keys',list(state))
    screenshot('failure')
    try:
        rows=capture('failure-window')
        print('Last control sample',rows[-28:])
        print('Window',windowBounds())
    except Exception as exc: print('No UI',str(exc)[:220])
    for log in [root/(stage+'.log'),work/'desktop.log',work/'runtime/shared/launcher.log']:
        if log.exists():
            tail=log.read_text(errors='replace').splitlines()[-100:]
            print('Diagnostics',log.name,[s[:190] for s in tail if re.search(r'error|failed|warn|observer|ready|timed out|terminated',s,re.I) and not re.search('token|api_key|secret|https?://',s,re.I)][-10:])
    raise
