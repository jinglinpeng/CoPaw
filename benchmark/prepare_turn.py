"""CI-only alternate timing entry for the existing test package. Never uploaded."""
from pathlib import Path
import ast,marshal
base=Path('q/src/qwenpaw')
def read(mod):
    return (base/mod).read_text(encoding="utf8")
def sub(src,a,b):
    assert src.count(a)==1,(a,src.count(a))
    return src.replace(a,b)
def script(src,path):
    return marshal.dumps(compile(src,'qwenpaw/'+path,'exec',dont_inherit=True))

# All four test arms use identical instrumentation. Preserve every check and
# the actual real first checkpoint read at PRE_DISPATCH.
trace=read('_qp_trace.py')
trace+='''
import sys as _sys
def sizes(name):
    if not trial:return
    point("counts:"+name+":"+":".join(str(i) for i in gc.get_count())+":"+str(int("aiohttp" in _sys.modules)))
    if os.getenv('QP_OBJECTS')=='1':
        for gen in (0,1,2):
            items=gc.get_objects(gen)
            kinds={}
            for x in items:
                k=type(x).__name__
                kinds[k]=kinds.get(k,0)+1
            point("heap:"+name+":"+str(gen)+":"+str(len(items))+":"+",".join(k+"="+str(cnt) for k,cnt in sorted(kinds.items(),key=lambda p:-p[1])[:12]))
            del items,kinds
def release_full(stage):
    if trial and (('V' in trial and stage=='agents') or ('X' in trial and stage=='phaseTwo')):
        gc.set_threshold(*_normal)
        mark("normal:"+stage+":"+":".join(map(str,gc.get_threshold())))
    if stage in ('agents','phaseTwo'):
        sizes(stage)
'''
trace=sub(trace,'        reset_after(stage)','''        reset_after(stage)
        global _normal
        _normal=original
        if "V" in trial or "X" in trial:
            gc.set_threshold(original[0],original[1],50)
            mark("holdingFull")
        sizes("publish")''')
trace=sub(trace,'    if _pending is not None and _pending[0] == stage:', '''    if stage in ('agents','phaseTwo'):
        release_full(stage)
    if _pending is not None and _pending[0] == stage:''')
trace=sub(trace,'        _ticks[i] = t','''        _ticks[i] = t
        if i==2:
            f=__import__('sys')._getframe(1)
            loc=[]
            for depth in range(9):
                if f is None:break
                loc.append(f.f_globals.get('__name__','?')+'.'+f.f_code.co_name+'@'+str(f.f_lineno))
                f=f.f_back
            _ticks["where"]="|".join(loc)
            _ticks["counts"]=gc.get_count()''')
trace=sub(trace,'        _gc_us[i] += us','''        _gc_us[i] += us
        if i==2:
            mark("full:"+str(us)+":"+str(info["collected"])+":"+str(t)+":"+str(_ticks["counts"][2])+":"+_ticks["where"])''')
trace=sub(trace,'        point("cost:" + key','''        if key in ("post","query","beforeQuery"):sizes(key)
        point("cost:" + key''')
trace=sub(trace, '    if trial and key not in _samples:', '''    if trial and key not in _samples:''')
modules={'qwenpaw._qp_trace':script(trace,'_qp_trace.py')}
path='app/chats/api.py'
api=read(path)
api=sub(api,'async def create_chat(\n    request: ChatSpec,','''async def create_chat(
    request: ChatSpec,
    background_tasks: BackgroundTasks,
    workspace=Depends(get_workspace),''')
api=sub(api,'        return await mgr.create_chat(spec)','''        from qwenpaw import _qp_trace as clock
        clock.point("edge_db_start")
        created = await mgr.create_chat(spec)
        clock.point("edge_db_done")
        if "I" in clock.trial and request.channel=="console":
            async def prime():
                clock.point("ckScheduled")
                try:
                    await CHECKPOINT_RUNTIME.get_for_workspace_async(workspace)
                    clock.point("ckReady")
                except Exception:
                    clock.point("ckFailed")
            background_tasks.add_task(prime)
        return created''')
api = sub(api, '    """Read the session override and effective model-specific setting."""', '''    from qwenpaw import _qp_trace as clock
    clock.point("edge_view_handler")''')
api = api.replace('    return await thinking_view(\n        workspace,\n        model_override=session_model(chat.meta),',
          '''    clock.point("edge_view_found")
    return await thinking_view(
        workspace,
        model_override=session_model(chat.meta),''', 1)
modules['qwenpaw.app.chats.api']=script(api,path)
path='app/channels/ingress.py'
ing=sub(read(path),'\nimport aiohttp\n','''
from qwenpaw import _qp_trace as _timing
if 'U' not in _timing.trial:
    import aiohttp
''')
for key in ('def _session(self):','async def _http(self, request, send):','async def forward_websocket(self, websocket):','async def _from_child(self, forward):','async def _cleanup(self, forward):'):
    ing=sub(ing,'    '+key+'\n','    '+key+'\n        import aiohttp\n')
modules['qwenpaw.app.channels.ingress']=script(ing,path)
path='plugins/python_backend.py'
pl=read(path)
pl=sub(pl,'    resolve = _PathResolver()\n    pending, facts = [], []','''    from qwenpaw import _qp_trace as stats
    if not known:stats.sizes("scan")
    resolve = _PathResolver()
    pending, facts = [], []''')
pl=sub(pl,'    standard = _stdlib_modules(origins, resolved)','''    if not known:stats.sizes("paths")
    standard = _stdlib_modules(origins, resolved)
    if not known:stats.sizes("stdlib")''')
pl=sub(pl,'    return tuple(facts)\n\n\ndef _stdlib_modules','''    stats.sizes("facts"+str(len(pending)))
    return tuple(facts)


def _stdlib_modules''')
modules['qwenpaw.plugins.python_backend']=script(pl,path)
path='app/routers/market.py'
market=read(path)
market=sub(market,'    _qp_trace.send_points()', '''    _qp_trace.send_points()
    if _qp_trace.trial and request.headers.get('x-qp-timing')=='session':
        import gc,sys,time
        from qwenpaw.app.channels.ingress import ChannelIngressService
        _qp_trace.mark('lateState:'+':'.join(map(str,gc.get_threshold()))+':'+str(int('aiohttp' in sys.modules)))
        from types import SimpleNamespace
        service=ChannelIngressService(SimpleNamespace(),host_port=None)
        begin=time.perf_counter_ns()
        session=service._session()
        _qp_trace.mark('firstUse:'+str((time.perf_counter_ns()-begin)//1000))
        assert not session.closed
        await service.aclose()
        assert session.closed''')
modules['qwenpaw.app.routers.market']=script(market,path)
# Insert measurements and experiments into the temporary backend only.
from textwrap import indent
trace += r'''
_stage_sets={}
def membership(tag):
    if trial:
        point('nmod:'+tag+':'+str(len(_sys.modules)))
        if os.environ.get("QP_MAP")=="1":
            _stage_sets.setdefault(tag,tuple(_sys.modules))
def save_map():
    if _stage_sets:
        import json
        with open(os.path.join(_root,"modules-%d.json"%os.getpid()),"w",encoding='utf-8') as f:
            json.dump(_stage_sets,f)
'''
trace=sub(trace,'    if not trial:return\n    point("counts:"','    if not trial:return\n    membership(name)\n    point("counts:"')
trace+=r'''
def observe_workers():
    import asyncio,contextvars
    global _request_part
    _request_part=contextvars.ContextVar("measure_request",default="other")
    orig=asyncio.to_thread
    async def wrapped(func, /, *args, **kw):
        if "req:getChat" not in _samples or "req:startLease" in _samples:
            return await orig(func,*args,**kw)
        ns=time.perf_counter_ns
        label=getattr(func,'__qualname__',type(func).__name__).replace(':','_')
        origin=_request_part.get()
        clock=time.time_ns()//1000000
        started=ns()
        def invoke():
            nonlocal taken,done,work
            taken=ns()
            c=time.thread_time_ns()
            try:return func(*args,**kw)
            finally:
                work=time.thread_time_ns()-c
                done=ns()
        taken=done=work=0
        try:return await orig(invoke)
        finally:
            end=ns()
            if done:
                _samples[f"work:{origin}:{label}:{(taken-started)//1000}:{(done-taken)//1000}:{(end-done)//1000}:{work//1000}:{started}"]=clock
    asyncio.to_thread=wrapped
'''
trace=sub(trace,'        sizes("publish")','        sizes("publish")\n        if trial:observe_workers()')
trace=sub(trace,'        _samples[key] = time.time_ns() // 1000000','''        _samples[key] = time.time_ns() // 1000000
        if key in ("req:getChat","req:enter","req:state"):
            _request_part.set(key[4:])''')
# Do not time any disk logging between these points.
trace=sub(trace,'        if "reportSent" not in _samples:', '''        if "reportSent" in _samples:
            label=route_names.get(id(getattr(router,"original_router",None)),"unknown")
            _samples[f"rebuild:{label}:{(time.perf_counter_ns()-ns)//1000}:{ns}"]=at
        if "reportSent" not in _samples:''')
modules['qwenpaw._qp_trace']=script(trace,'_qp_trace.py')
def install(path,src):
    name=path.removesuffix('.py').replace('/','.').removesuffix('.__init__')
    modules['qwenpaw.'+name]=script(src,path)

# Pinned source. Tags precede the statement they name.
def timed(path,labels):
    src=read(path)
    for label,stmt in labels:
        n=src.count('\n'+stmt+'\n')
        if n==0:
            print("MARK_MISSING",path,label,n,flush=True)
            continue
        spaces=stmt[:len(stmt)-len(stmt.lstrip())]
        src=src.replace('\n'+stmt+'\n','\n'+spaces+'from qwenpaw import _qp_trace as _qstep\n'+spaces+'_qstep.point("req:'+label+'")\n'+stmt+'\n',1)
    install(path,src)
timed('app/routers/console.py',[
 ('getChat','    chat = await workspace.chat_manager.get_or_create_chat('),
 ('gotChat','    tracker = workspace.task_tracker'),
 ('rename','            renamed = await workspace.chat_manager.patch_chat_if_name_matches('),
 ('pending','        chat = await _persist_pending_project_dirs('),
 ('attach','            queue, is_new_run = await tracker.attach_or_start('),
 ('attached','        if not is_new_run:'),
 ('title','        if first_text and chat.name == name:'),
])
timed('app/workspace/workspace.py',[
 ('enter','        wait_ready = getattr(self._manager, "wait_workspace_ready", None)'),
 ('norm','        request = Runtime.normalize_request(request)'),
 ('guard','        async with self.task_tracker.session_execution('),
 ('checked','            stream = self._stream_query(request)'),
 ('config','        config = await load_agent_config_async(self.agent_id)'),
 ('configured','        backend = config.backend'),
 ('legacy','        legacy_messages = []'),
 ('migrated','                has_transcript = await asyncio.to_thread('),
 ('checkedStore','                if not has_transcript:'),
 ('state','                    state = await self.session.get_session_state_dict('),
 ('convert','                    legacy_messages = await asyncio.to_thread('),
 ('recorder','        recorder = TranscriptRecorder('),
 ('startLease','                lease = transcript_store.recording_lease('),
])
timed("app/chats/manager.py",[
 ('readChat','            existing = await self._repo.get_chat_by_id('),
 ('renameLocked','            if existing is None or existing.name != expected_name:'),
 ('upsert','        await self._repo.upsert_chat(merged)'),
])
# Delay public backup re-exports while leaving the real restore lock intact.
path='backup/__init__.py'
backup=read(path)
exports={}
for n in ast.parse(backup).body:
    if isinstance(n,ast.ImportFrom):
        for x in n.names: exports[x.asname or x.name]=('.'*n.level+n.module,x.name)
assert 'BackupManager' in exports
install(path,'from qwenpaw import _qp_trace as _tm\nif "Z" not in _tm.trial:\n'+indent(backup,'    ')+'\nelse:\n    _exports='+repr(exports)+'''
    __all__ = list(_exports)
    def __getattr__(key):
        from importlib import import_module
        if key not in _exports: raise AttributeError(key)
        mod,name=_exports[key]
        val=getattr(import_module(mod,__name__),name)
        globals()[key]=val
        return val
''')
path='__init__.py'
pkg=read(path)
pkg=sub(pkg,'_qp_trace.mark("envDone")','_qp_trace.mark("envDone")\n_qp_trace.membership("env")')
modules['qwenpaw']=script(pkg,path)

# Keep real handlers, dependencies, router priority and the scoped copies.
# Each optional group occupies its original slot. Never defer lifespan routers.
path='app/routers/__init__.py'
src=read(path)
groups=dict(community='/community',community_connection='/community/connection',
    community_report='/community/report',chatgpt='/providers/chatgpt',fork='/fork',
    mcp_oauth='/mcp',mcp='/mcp',mcp_plugin='/mcp-plugin',messages='/messages',
    skills_stream='/skills/ai/optimize/stream',tools='/tools',envs='/envs',
    token_usage='/token-usage',agent_stats='/agent-stats',files='/files',plugins='/plugins',
    backup='/backups',git='/workspace/git',access_control='/access-control',
    mail_access_control='/mail-access-control',pawapps='/pawapps',checkpoints='/workspace/checkpoints')
helper='''
_pending_groups={}
def _slot(key,prefix):
    router=APIRouter()
    _pending_groups[key]=(prefix,router)
    return router
def load_for(path=None):
    from importlib import import_module
    import time
    for key,(prefix,slot) in tuple(_pending_groups.items()):
        if path is not None and not (path==prefix or path.startswith(prefix+"/")):
            continue
        begin=time.perf_counter_ns()
        real=import_module("."+key,__name__).router
        assert not real.on_startup and not real.on_shutdown
        slot.include_router(real)
        del _pending_groups[key]
        _qp_trace.mark("opened:"+key+":"+str((time.perf_counter_ns()-begin)//1000))
class SelectGroups:
    def __init__(self,app):
        self.app=app
    async def __call__(self,scope,receive,send):
        if _pending_groups and scope['type'] in ('http','websocket'):
            path=scope.get('path','')
            if path.endswith('/openapi.json'):
                load_for()
            elif path.startswith('/api/'):
                relative=path[4:]
                if relative.startswith('/agents/') and len(relative.split('/',3))==4:
                    relative='/'+relative.split('/',3)[3]
                load_for(relative)
        await self.app(scope,receive,send)
'''
src=sub(src,'from fastapi import APIRouter','from fastapi import APIRouter\n'+helper)
for key,prefix in groups.items():
    old=f'from .{key} import router as {key}_router'
    src=sub(src,old,f'if "P" in _qp_trace.trial:\n    {key}_router=_slot({key!r},{prefix!r})\nelse:\n    '+old)
    group_text=read(f'app/routers/{key}.py')
    assert 'lifespan=' not in group_text and '.on_event(' not in group_text,key
# Use the original order for both unscoped layouts. Avoid invalidating
# the whole /api include tree on the first request to an optional router.
import re
src=sub(src,'_qp_trace.route_names.update(', '_bench_order=[]\n_qp_trace.route_names.update(')
def record(m):
    return m[1]+'_bench_order.append('+m[2]+')\n'+m[0]
src=re.sub(r'^( +)router\.include_router\((\w+)\)$',record,src,flags=re.MULTILINE)
assert src.count('_bench_order.append(')>60
install(path,src)
path='app/routers/agent_scoped.py'
src=read(path)
for key in ['mcp','mcp_oauth','mcp_plugin','tools','plugins','checkpoints']:
    old=f'from .{key} import router as {key}_router'
    src=sub(src,old,'from . import '+key+'_router')
install(path,src)
path='app/_app.py'
src=read(path)
src=sub(src,'app.include_router(api_router, prefix="/api")','''if 'K' in _qp.trial:
    from .routers import _bench_order
    assert len(_bench_order) == len(api_router.routes)
    for _bench_child in _bench_order:
        app.include_router(_bench_child,prefix="/api")
else:
    app.include_router(api_router,prefix="/api")''')
src=sub(src,'register_exception_handlers(app)','''register_exception_handlers(app)
if 'P' in _qp.trial:
    from .routers import SelectGroups
    app.add_middleware(SelectGroups)''')

# The same outer ASGI timer in every arm. Record only known routes and no bodies.
src += '''

# Record slow loop callbacks and sample only their owner thread. No arguments,
# user payloads, local variables or absolute paths are collected.
import asyncio as _event
import time as _wall
import sys as _runtime
import threading as _thread
_original = _event.Handle._run
def _timed_callback(handle):
    if "reportSent" in _qp._samples:
        return _original(handle)
    before=_wall.perf_counter_ns()
    cpu=_wall.thread_time_ns()
    try:
        return _original(handle)
    finally:
        elapsed=(_wall.perf_counter_ns()-before)//1000
        if elapsed>=18000:
            used=(_wall.thread_time_ns()-cpu)//1000
            at=_wall.time_ns()//1000000-elapsed//1000
            cb=getattr(handle,"_callback",None)
            owner=getattr(cb,"__self__",None)
            target=owner.get_coro() if isinstance(owner,_event.Task) else cb
            name=getattr(target,"__qualname__",type(target).__name__)
            _qp._samples[f"slowcb:{elapsed}:{used}:{name}:{before}"]=at

def _pulse_thread(tid):
    for j in range(700):
        if "reportSent" in _qp._samples:
            break
        ptr=_runtime._current_frames().get(tid)
        if ptr is None: break
        instant=_wall.time_ns()//1000000
        names=[]
        while ptr is not None and len(names)<14:
            mod=ptr.f_globals.get("__name__","?").split(".")[-1]
            names.append(f"{mod}.{ptr.f_code.co_name}@{ptr.f_lineno}")
            ptr=ptr.f_back
        _qp._samples["maintrace:"+str(j)+":"+"|".join(names)]=instant
        _wall.sleep(0.010)

_event.Handle._run=_timed_callback

class _RequestClock:
    def __init__(self, app):
        self.app = app
        self.seq = 0
        self.channels = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or "reportSent" in _qp._samples:
            return await self.app(scope, receive, send)
        path = scope.get("path", "").rstrip("/")
        verb = scope["method"]
        from time import time_ns as nano
        import re as pattern
        self.seq += 1
        idx = self.seq
        channel = self.channels.setdefault(str(scope.get("client")), len(self.channels))
        clean = pattern.sub(r"[a-zA-Z0-9_-]{18,}", "_", path)[:90]
        _qp._samples[f"wire:{idx}:{channel}:{verb}:{clean}"] = nano()//1000000
        original = send
        async def reply(message):
            await original(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                _qp._samples[f"sent:{idx}"] = nano()//1000000
        send = reply
        if idx == 1:
            _thread.Thread(target=_pulse_thread,args=(_thread.get_ident(),),daemon=True).start()
            import asyncio as aio
            loop = aio.get_running_loop()
            def beat(n=0):
                if n < 900 and "reportSent" not in _qp._samples:
                    _qp._samples[f"tick:{n}"] = nano()//1000000
                    loop.call_later(0.020, beat, n+1)
            beat()
        if path.endswith("/chats") and verb in ("POST", "OPTIONS"):
            label = "create"
        elif "/chats/" in path and path.endswith("/thinking"):
            label = "view"
        elif path.endswith("/console/chat"):
            label = "submit"
        elif path.endswith("/auth/status"):
            label = "auth"
        elif path.endswith("/thinking-default"):
            label = "default"
        elif path.endswith("/model-info"):
            label = "info"
        else:
            return await self.app(scope, receive, send)
        key = "edge_" + label + "_" + verb
        if key in _qp._samples:
            return await self.app(scope, receive, send)
        _qp.point(key)

        async def observed(message):
            kind = message["type"]
            if kind == "http.response.start":
                _qp.point(key + "_start")
            await send(message)
            if kind == "http.response.body" and not message.get("more_body", False):
                _qp.point(key + "_done")
        return await self.app(scope, receive, observed)

app.add_middleware(_RequestClock)
'''
install(path,src)

# Fingerprint the complete names & API contract after all timed probes.
market=sub(market,'        assert session.closed','''        assert session.closed
        for k,v in list(_qp_trace._samples.items()):
            if k.startswith('rebuild:'):
                _qp_trace.mark(k+':'+str(v))
        _qp_trace.mark('afterMod:'+str(len(sys.modules)))
        _qp_trace.membership("after")
        from . import _pending_groups,load_for
        _qp_trace.mark('remaining:'+str(len(_pending_groups)))
        if _qp_trace.os.getenv("QP_MAP")=="1":
            import hashlib,json
            _qp_trace.save_map()
            try:
                load_for()
                schema=request.app.openapi()
                data=json.dumps(schema,sort_keys=True,separators=(',',':')).encode()
                with open(_qp_trace.os.path.join(_qp_trace._root,"contract.json"),"wb") as artifact:
                    artifact.write(data)
                _qp_trace.mark('schemaDigest:'+str(len(schema['paths']))+':'+hashlib.sha256(data).hexdigest())
            except Exception as exc:
                _qp_trace.mark('schemaIssue:'+type(exc).__name__)''')
install('app/routers/market.py',market)

path='tauri/entry.py'
src=read(path)
src=sub(src,'from qwenpaw import _qp_trace as probe','''# Use the instrumented copies built from the same source as the package.
import marshal
_test_modules='''+repr(modules)+'''
_loader=type(click.__loader__)
_saved_get_code=_loader.get_code
import time as _startup_clock
from hashlib import sha256 as _digest
_startup_pts = getattr(sys, "_qp_start", [])
def _clock(label):
    _startup_pts.append((label, _startup_clock.time_ns()//1000000))

# Disposable diagnostic runner only. Data is produced exclusively from the
# pinned archive in the measurement job. Never load from the user profile.
_mode = os.environ.get("QP_LAYOUT", "") if os.environ.get("GITHUB_ACTIONS")=="true" and os.environ.get("QP_TEST_WINDOW")=="1" else ""
_records = {}
_packed = {}
_hits = 0
_spent_ns = 0
_calls = 0
_clock("bundleStart")
if _mode in ("raw", "zip"):
    with open(os.environ["QP_BENCH_BUNDLE"],"rb") as _stream:
        _image = _stream.read()
    if _digest(_image).hexdigest()!=os.environ["QP_BENCH_SHA"]:
        raise RuntimeError("Diagnostic input mismatch")
    _packed = marshal.loads(_image)
    del _image
    if _mode=="zip":
        import zlib as _inflate
_clock("bundleEnd")
def _bench_code(self,fullname):
    global _hits,_spent_ns,_calls
    tic = _startup_clock.perf_counter_ns()
    try:
        if _mode=="list" and fullname not in _test_modules:
            _records[fullname] = None
        if _packed and fullname in _packed:
            _hits += 1
            buf = _packed.pop(fullname)
            return marshal.loads(_inflate.decompress(buf) if _mode=="zip" else buf)
        return _normal_code(self,fullname)
    finally:
        _calls += 1
        _spent_ns += _startup_clock.perf_counter_ns()-tic

def _normal_code(self,fullname):
    if fullname in _test_modules:
        return marshal.loads(_test_modules[fullname])
    return _saved_get_code(self,fullname)
_loader.get_code=_bench_code
from qwenpaw import _qp_trace as probe''')
src = sub(src, '        probe.mark("publish")', '''        _packed.clear()
        _clock("bundleDone")
        for _key,_time in _startup_pts:
            probe._samples["edge_"+_key] = _time
        probe.point("loaded:"+str(_hits)+":"+str(_calls)+":"+str(_spent_ns//1000))
        if _mode=="list":
            with open(os.path.join(probe._root,"modules-used.txt"),"w",encoding="utf-8") as _out:
                _out.write(chr(10).join(_records))
        probe.mark("publish")''')
# Leave the test loader in place until the last instrumented import.
ast.parse(src)
Path("check_app.py").write_text(src,encoding="utf-8")
print("SCRIPT",len(src),list(modules))
