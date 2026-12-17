"""Fresh interpreter study on a disposable checkout. No model, socket or lifespan."""
import os, sys, time, gc, json
from pathlib import Path
ROOT=Path("src/qwenpaw").resolve()
targets = (ROOT/"app/routers/__init__.py", ROOT/"app/routers/agent_scoped.py", ROOT/"app/_app.py")
counter=time.perf_counter_ns
def elapsed(t):
    return round((counter()-t)/1e6,2)

def benchmark(name,iteration):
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
    out["theme"]=match("/api/config/theme")
    out["auth"]=match("/api/auth/status")
    out["nextAuth"]=match("/api/auth/status")
    out["settings"]=match("/api/settings/language")
    out["agents"]=match("/api/agents")
    out["chat"]=match("/api/chats","POST")
    out["console"]=match("/api/console/chat","POST")
    out["frontend"]=match("/api/frontend_plugin")
    paths=["/api/remote-access/platform","/api/skills","/api/workspace/running-config","/api/loops","/api/coding-mode","/api/models/integ-mock-llm/model-info","/api/profile/avatars","/api/chats/thinking-default","/api/workspace/project-directory/dirs"]
    out["other"]=[match(path) for path in paths]
    out["otherTotal"]=sum(max(0,t) for t in out["other"])
    out["all"]=all_routes()
    out["allWarm"]=all_routes()
    out["throughChat"]=round(sum(out[k] for k in ["runtime","theme","auth","settings","agents","chat","console"] if out[k]>=0),2)
    out["throughAll"]=round(out["throughChat"]+out["frontend"]+out["otherTotal"]+out["all"],2)
    out["startup"]=round(total+out['throughChat']+out['frontend']+out['otherTotal'],2)
    out["combined"]=round(total+out['throughAll'],2)
    out["valid"]=all(out[k]>=0 for k in ('auth','chat','console'))
    assert out["valid"] and min(out[k] for k in ("agents","frontend","runtime"))>=0,out
    print("ATTR",json.dumps(out),flush=True)

if len(sys.argv)>1:
    benchmark(sys.argv[1],int(sys.argv[2]))
    raise SystemExit

import subprocess, tempfile, importlib.metadata
for name in ("qwenpaw","agentscope","fastapi","pydantic","mcp","openai","starlette"):
    print("VERSION",name,importlib.metadata.version(name))
orig=[x.read_bytes() for x in targets]
# Synthetic upper bound only; these routes must stay available in any real solution.
# Drop matching imports and include_router lines in the throwaway runner checkout.
deferred=set("""community community_connection community_report chatgpt cron mcp mcp_oauth
mcp_plugin market skills_stream tools envs token_usage files backup git
access_control mail_access_control provider_oauth pawapps checkpoints terminal portability_import""".split())
def reduced(raw,remove):
    saved=[]
    for line in raw.decode().splitlines(keepends=True):
        s=line.strip()
        if s.startswith("from ") and s.split()[-1] in remove:continue
        if s.startswith(("router.include_router(","app.include_router(")) and s.split("(",1)[1].split(",")[0].split(")")[0] in remove:continue
        saved.append(line)
    return "".join(saved).encode()
def run(name,i):
    for p,raw in zip(targets,orig):
        remove=set()
        if name in "BD" and p!=targets[2]:remove.update(k+"_router" for k in deferred)
        if name in "CD" and p==targets[2]:remove.add("voice_router")
        if remove:
            trimmed=reduced(raw,remove)
            assert len(trimmed)<len(raw)
            p.write_bytes(trimmed)
        else:p.write_bytes(raw)
    for p in targets:
        for pyc in (p.parent/"__pycache__").glob(p.stem+'.*.pyc'):pyc.unlink()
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

finally:
    for target,b in zip(targets,orig):target.write_bytes(b)
