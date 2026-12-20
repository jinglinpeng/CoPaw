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
class _RequestClock:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or "reportSent" in _qp._samples:
            return await self.app(scope, receive, send)
        path = scope.get("path", "").rstrip("/")
        verb = scope["method"]
        if path.endswith("/chats") and verb in ("POST", "OPTIONS"):
            label = "create"
        elif path.endswith("/chats") and verb=="GET":
            label = "list"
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
        # Check private copy isolation, a same-length externally replaced
        # document, a conflicting storage ID and recovery after corruption.
        if "d" in _qp_trace.trial:
            from ..chats.repo.json_repo import JsonChatRepository
            import tempfile
            from pathlib import Path
            import json
            with tempfile.TemporaryDirectory() as tmp:
                file=Path(tmp)/"chats.json"
                record=dict(id="alpha",storage_id="store",session_id="a",user_id="u",name="One",meta={"ids":[1]})
                file.write_text(json.dumps({"chats":[record]}),encoding="utf8")
                repo=JsonChatRepository(file)
                first=await repo.get_chat("alpha")
                first.meta["ids"].append(2)
                again=await repo.get_chat("alpha")
                assert again.meta["ids"]==[1] and again.name=="One"
                previous=file.stat()
                record["name"]="Two"
                file.write_text(json.dumps({"chats":[record]}),encoding="utf8")
                _qp_trace.os.utime(file,ns=(previous.st_atime_ns,previous.st_mtime_ns))
                assert file.stat().st_size==previous.st_size
                assert (await repo.get_chat("alpha")).name=="Two"
                assert (await repo.get_chat("missing")) is None
                file.write_text(json.dumps({"chats":[record,dict(record,id="beta",session_id="b")]}),encoding="utf8")
                try:
                    await repo.get_chat("alpha")
                except ValueError as exc:
                    assert "duplicate chat storage_id" in str(exc)
                else:
                    raise AssertionError("missed identity conflict")
                file.unlink()
                assert (await repo.get_chat("alpha")) is None
                file.write_text(json.dumps({"chats":[dict(record,name="New")]}),encoding="utf8")
                assert (await repo.get_chat("alpha")).name=="New"
                _qp_trace.mark("privateCopyOK")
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


# Time the actual registry loads, writes and catalog paths in worker threads.
# Labels never contain chat IDs or content.
ledger = r'''
import time as _registry_time
from qwenpaw import _qp_trace as _registry_probe

def _registry_op(label):
    def wrapper(func):
        def observed(*args, **kwargs):
            t = _registry_time.time_ns() // 1000000
            c = _registry_time.thread_time_ns()
            n = _registry_time.perf_counter_ns()
            value = func(*args, **kwargs)
            us = (_registry_time.perf_counter_ns() - n) // 1000
            cpu = (_registry_time.thread_time_ns() - c) // 1000
            if "reportSent" not in _registry_probe._samples:
                _registry_probe._samples[f"ledger:{label}:{us}:{cpu}:{n}"] = t
            return value
        observed.__qualname__ = func.__qualname__
        return observed
    return wrapper
'''

path = "app/chats/repo/json_repo.py"
src = read(path)
src = sub(src, "logger = logging.getLogger(__name__)", ledger + '''
_read = _registry_op("decode")(read_json)
_validate = _registry_op("validate")(ChatsFile.model_validate)
_encode = _registry_op("encode")(write_json_atomic)
logger = logging.getLogger(__name__)
''')
src = sub(src, '        raw = read_json(self._path)', '        raw = _read(self._path)')
src = sub(src, '        result = ChatsFile.model_validate(raw)', '        result = _validate(raw)')
src = sub(src, '    def _load_sync(', '    @_registry_op("load")\n    def _load_sync(')
src = sub(src, '    def _save_sync(', '    @_registry_op("save")\n    def _save_sync(')
src = sub(src, '''        write_json_atomic(
            self._path,
            chats_file.model_dump(mode="json"),
            sort_keys=True,''', '''        _encode(
            self._path,
            chats_file.model_dump(mode="json"),
            indent=None if "c" in _registry_probe.trial else 2,
            sort_keys=True,''')
# Record the requesting coroutine before offloading to the worker. No request data.
src = sub(src, "        return await run_sync_io(self._load_sync)", '''        _origin("read")
        return await run_sync_io(self._load_sync)''')
src = sub(src, "        await run_sync_io(self._save_sync, chats_file)", '''        _origin("write")
        await run_sync_io(self._save_sync, chats_file)''')
src = sub(src, 'class JsonChatRepository(BaseChatRepository):', '''
def _origin(which):
    if "reportSent" in _registry_probe._samples:
        return
    import sys
    frame = sys._getframe(2)
    stack = []
    for _ in range(5):
        if frame is None or not frame.f_globals.get("__name__", "").startswith("qwenpaw"):
            break
        stack.append(frame.f_code.co_qualname)
        frame = frame.f_back
    ns = _registry_time.perf_counter_ns()
    _registry_probe._samples[f"ledger:{which}+{'+'.join(stack)}:0:0:{ns}"] = _registry_time.time_ns()//1000000

class JsonChatRepository(BaseChatRepository):''')
# Limit reuse to returning a SINGLE chat by ID. Full loads, saves, recovery
# and explicit identity checks follow the stock implementation. The cache
# contains one private object that never escapes. Never key it by mtime.
src = sub(src, '    @_registry_op("load")', '''    async def get_chat(self, chat_id):
        if "d" not in _registry_probe.trial:
            return await super().get_chat(chat_id)
        _origin("point")
        return await run_sync_io(self._one, chat_id)

    @_registry_op("point")
    def _one(self, chat_id):
        cf = self._load_sync(point=True)
        for item in cf.chats:
            if item.id == chat_id:
                return item.model_copy(deep=True)
        return None

    @_registry_op("load")''')
src = sub(src, '*, verify_bindings: bool = False', '*, verify_bindings: bool = False, point: bool = False')
src = sub(src, '        raw = _read(self._path)', '''        if point and not verify_bindings:
            body = self._path.read_bytes()
            saved = getattr(self, "_last_point", None)
            if saved is not None and saved[0] == body:
                _registry_probe._samples["ledger:hit:0:0:"+str(_registry_time.perf_counter_ns())] = _registry_time.time_ns()//1000000
                return saved[1]
            raw = json.loads(body.decode("utf-8"))
        else:
            raw = _read(self._path)''')
src = sub(src, '        return result\n\n    def _recover_catalog_bindings', '''        if point and not verify_bindings and not changed:
            self._last_point = (body, result)
        return result

    def _recover_catalog_bindings''')
install(path,src)

path = "app/chats/transcript_catalog.py"
src = read(path)
src = sub(src, "logger = logging.getLogger(__name__)", ledger+"\nlogger = logging.getLogger(__name__)")
src = sub(src,'    def _rebuild_from_chats(', '    @_registry_op("rebuild")\n    def _rebuild_from_chats(')
src = sub(src,'    def _chat_spec(', '    @_registry_op("spec")\n    def _chat_spec(')
install(path,src)

# Exercise only the default JSON repository under the original manager lock.
# No persistent snapshot, no shared mutable state across requests.
path = "app/chats/manager.py"
src = read(path)
start = src.index('    async def create_chat(self, spec: ChatSpec)')
end = src.index('    async def _validate_group_id_locked',start)
section = src[start:end]
section = sub(section, '        async with self._lock:', '''        from qwenpaw import _qp_trace
        async with self._lock:
            one = await self._repo.load() if "r" in _qp_trace.trial else None''')
section = section.replace('(await self._repo.load()).chats','(one if one is not None else await self._repo.load()).chats')
section = sub(section,'            await self._validate_group_id_locked(spec.group_id)', '''            if one is None:
                await self._validate_group_id_locked(spec.group_id)
            elif spec.group_id not in {group.id for group in one.groups}:
                raise ValueError(f"Unknown chat group: {spec.group_id}")''')
section = sub(section,'            await self._repo.upsert_chat(spec)', '''            if one is None:
                await self._repo.upsert_chat(spec)
            else:
                for index, old in enumerate(one.chats):
                    if old.id == spec.id:
                        one.chats[index] = spec
                        break
                else:
                    one.chats.append(spec)
                await self._repo.save(one)''')
install(path,src[:start]+section+src[end:])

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
src = sub(src, '        probe.mark("publish")', '''        import sys as _boot_sys
        _boot_sys._release_probe()
        probe.point("reader:"+str(_boot_sys._reader_calls)+":"+str(int(_boot_sys._reader_closed)))
        _packed.clear()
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
