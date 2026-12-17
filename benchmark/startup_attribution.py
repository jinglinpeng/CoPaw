"""Fresh interpreter study on a disposable checkout. No model, socket or lifespan."""
import os, sys, time, gc, json
from pathlib import Path
ROOT=Path("src/qwenpaw").resolve()
targets = (ROOT/"backup/__init__.py", ROOT/"app/routers/__init__.py")
counter=time.perf_counter_ns
def elapsed(t):
    return round((counter()-t)/1e6,2)

def benchmark(name,iteration):
    prof = name=="trace"
    if prof:
        import cProfile, pstats
        track=cProfile.Profile()
        track.enable()
    original=gc.get_threshold()
    gc.set_threshold(10000,*original[1:])
    start=counter()
    import qwenpaw
    pkg=elapsed(start)
    assert qwenpaw._bootstrap_err is None, qwenpaw._bootstrap_err
    early=set(sys.modules)
    from qwenpaw.tauri import entry
    entry._install_desktop_runtime()
    import uvicorn
    from qwenpaw.browser.control_link.chrome.protocol import NM_MAX_INBOUND_BYTES
    from qwenpaw.config.utils import write_last_api
    from qwenpaw.utils.port import get_stable_port, write_port_file
    before=elapsed(start)
    from qwenpaw.app._app import app
    total=elapsed(start)
    gc.set_threshold(*original)
    if prof:
        track.disable()
    late=set(sys.modules)
    imports=("qwenpaw.app.chats.api","qwenpaw.backup.manager","qwenpaw.agents.context.scroll.history","openai","mcp","agentscope.model","qwenpaw.providers","qwenpaw.app.routers","fastapi","numpy")
    out=dict(i=iteration,version=name,pkg=pkg,preApp=round(before-pkg,2),app=round(total-before,2),total=total,
        modulesEarly=len(early),modules=len(late),early=[k for k in imports if k in early],late=[k for k in imports if k in late])
    from starlette.routing import Match,NoMatchFound
    def match(path,method="GET"):
        scope=dict(type='http',method=method,path=path,root_path="",scheme='http',headers=[],query_string=b'',app=app)
        t=counter()
        for route in app.router.routes:
            which,child=route.matches(scope)
            if which==Match.FULL:
                return elapsed(t)
        return -1
    def all_routes():
        t=counter()
        try:app.url_path_for("qp-study-does-not-exist")
        except NoMatchFound:pass
        return elapsed(t)
    out["runtime"]=match("/api/runtime/connect","POST")
    out["auth"]=match("/api/auth/status")
    out["nextAuth"]=match("/api/auth/status")
    out["agents"]=match("/api/agents")
    out["chat"]=match("/api/chats","POST")
    out["console"]=match("/api/console/chat","POST")
    out["frontend"]=match("/api/frontend_plugin")
    out["all"]=all_routes()
    out["allWarm"]=all_routes()
    out["throughChat"]=round(sum(out[k] for k in ["runtime","auth","agents","chat","console"]),2)
    out["throughAll"]=round(out["throughChat"]+out["frontend"]+out["all"],2)
    out["combined"]=round(total+out['throughAll'],2)
    out["valid"]=all(out[k]>=0 for k in ('auth','chat','console'))
    print("ATTR",json.dumps(out),flush=True)
    if prof:
        groups={}
        table=[]
        for (path,line,fn),(cc,n,own,sub,_) in pstats.Stats(track).stats.items():
            simple=path.replace("\\","/").split("/site-packages/")[-1].split("/src/")[-1]
            key=simple.split("/",1)[0]
            groups[key]=groups.get(key,0)+own*1000
            if any(x in simple for x in ('pydantic/','fastapi/','qwenpaw/','_bootstrap_external','_bootstrap>','_compiler.py','_sre','typing.py')):
                table.append([simple,fn,n,round(own*1000,1),round(sub*1000,1)])
        print("GROUP",json.dumps(sorted(((k,round(v,1)) for k,v in groups.items()),key=lambda x:-x[1])[:24]))
        print("PYD",json.dumps(sorted((r for r in table if 'pydantic/' in r[0]),key=lambda x:-x[-1])[:16]))
        print("API",json.dumps(sorted((r for r in table if 'fastapi/' in r[0]),key=lambda x:-x[-1])[:16]))
        print("QP",json.dumps(sorted((r for r in table if 'qwenpaw/' in r[0]),key=lambda x:-x[-2])[:20]))
        from pydantic import BaseModel
        def count(cls,seen):
            if cls in seen:return
            seen.add(cls)
            for c in cls.__subclasses__():count(c,seen)
        s=set()
        count(BaseModel,s)
        from collections import Counter
        print("MODELS",len(s),Counter(c.__module__.split('.')[0] for c in s).most_common(18))

if len(sys.argv)>1:
    benchmark(sys.argv[1],int(sys.argv[2]))
    raise SystemExit

import subprocess, tempfile, importlib.metadata
for name in ("qwenpaw","agentscope","fastapi","pydantic","mcp","openai","starlette"):
    print("VERSION",name,importlib.metadata.version(name))
orig=[x.read_bytes() for x in targets]
lazy="""from importlib import import_module
__all__ = ["BackupManager", "BackupOperationConflict", "list_backups", "get_backup", "delete_backups", "export_backup", "import_backup", "execute_restore"]
def __getattr__(name):
    if name not in __all__: raise AttributeError(name)
    mod=".manager" if name in ("BackupManager","BackupOperationConflict") else ".orchestration" if name=="execute_restore" else "._ops.storage"
    value=getattr(import_module(mod,__name__),name)
    globals()[name]=value
    return value
"""
routers=targets[1].read_text(encoding="utf8")
assert routers.count("router.include_router(auth_router)")==1
moved=routers.replace("router.include_router(auth_router)\n","").replace("router = APIRouter()\n","router = APIRouter()\nrouter.include_router(auth_router)\n")
def run(name,i):
    targets[0].write_bytes(lazy.encode() if name in "BD" else orig[0])
    targets[1].write_bytes(moved.encode() if name in "CD" else orig[1])
    for p in targets:
        for pyc in (p.parent/"__pycache__").glob('__init__.*.pyc'):pyc.unlink()
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        env={**os.environ,'PYTHONPATH':str(ROOT.parent),'QWENPAW_WORKING_DIR':str(root/'work'),'QWENPAW_SECRET_DIR':str(root/'secret'),
            'QWENPAW_DEPENDENCY_STATE_DIR':str(root/'state'),'QWENPAW_TELEMETRY_DISABLED':'true','QWENPAW_AUTH_ENABLED':'false'}
        subprocess.run([sys.executable,__file__,name,str(i)],check=True,env=env)
try:
    for name in "ABCD":run(name,0)
    for i in range(8):
        for name in ['ABDC','BCAD','CDBA','DACB'][i%4]:
            run(name,i+1)
    run("trace",0)
finally:
    for target,b in zip(targets,orig):target.write_bytes(b)
