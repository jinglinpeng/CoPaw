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
trace=sub(trace,'        point("cost:" + key','''        if key in ("post","query"):sizes(key)
        point("cost:" + key''')
trace=sub(trace, '    if trial and key not in _samples:', '''    if trial and key not in _samples:''')
modules={'qwenpaw._qp_trace':script(trace,'_qp_trace.py')}
path='app/chats/api.py'
api=read(path)
api=sub(api,'async def create_chat(\n    request: ChatSpec,','''async def create_chat(
    request: ChatSpec,
    background_tasks: BackgroundTasks,
    workspace=Depends(get_workspace),''')
api=sub(api,'        return await mgr.create_chat(spec)','''        created = await mgr.create_chat(spec)
        from qwenpaw import _qp_trace as clock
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
path='tauri/entry.py'
src=read(path)
src=sub(src,'from qwenpaw import _qp_trace as probe','''# Use the instrumented copies built from the same source as the package.
import marshal
_test_modules='''+repr(modules)+'''
_loader=type(click.__loader__)
_saved_get_code=_loader.get_code
def _bench_code(self,fullname):
    if fullname in _test_modules:
        return marshal.loads(_test_modules[fullname])
    return _saved_get_code(self,fullname)
_loader.get_code=_bench_code
from qwenpaw import _qp_trace as probe''')
# Leave the test loader in place until the last instrumented import.
ast.parse(src)
Path("check_app.py").write_text(src,encoding="utf-8")
print("SCRIPT",len(src),list(modules))
