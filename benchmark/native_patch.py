"""Apply only to the pinned throwaway Actions checkout, never to a release."""
from pathlib import Path
import ast

def change(path, old, new, count=1):
    p = Path(path)
    s = p.read_text(encoding="utf-8")
    assert old in s, (p, old)
    s = s.replace(old, new, count)
    if path.endswith('.py'):
        ast.parse(s)
    p.write_text(s, encoding="utf-8")

import subprocess
for patch in ['desktop-reference.patch','market-registration.patch']:
    content = subprocess.check_output(['git','-C','..','show','HEAD:benchmark/'+patch])
    subprocess.run(['git','apply','--index','-'],input=content,check=True)
subprocess.run(['git','diff','--cached','--check'],check=True)
subprocess.run(['git','diff','--cached','--stat'],check=True)
# CI-only native drive and measurement bridge; no server or debugging port.
lib = 'console/src-tauri/src/lib.rs'
change(lib, 'fn setup_desktop(app:', r'''
fn probe_dir() -> Option<std::path::PathBuf> {
    if std::env::var("GITHUB_ACTIONS").ok().as_deref() != Some("true") ||
       std::env::var("QP_TEST_WINDOW").ok().as_deref() != Some("1") {
        return None;
    }
    Some(std::path::PathBuf::from(std::env::var_os("RUNNER_TEMP")?).join("qp-probe"))
}
pub(crate) fn probe_mark(name: &str) {
    use std::io::Write;
    if let Some(dir) = probe_dir() {
        let ms = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default().as_millis();
        if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(dir.join("native.tsv")) {
            let _ = writeln!(f, "{}\t{}\t{}", std::process::id(), ms, name);
        }
    }
}

#[tauri::command]
fn probe_report(payload: serde_json::Value) -> Result<(), String> {
    use std::io::Write;
    let dir = probe_dir().ok_or("inactive")?;
    let mut f = std::fs::OpenOptions::new().create(true).append(true).open(dir.join("events.jsonl")).map_err(|e| e.to_string())?;
    writeln!(f, "{}", payload).map_err(|e| e.to_string())
}

fn setup_desktop(app:''')
change(lib,'            open_devtools,','            probe_report,\n            open_devtools,')
change(lib, '    tauri::WebviewWindowBuilder::from_config(app.handle(), config)?.build()?;',r'''    let mut builder = tauri::WebviewWindowBuilder::from_config(app.handle(), config)?;
    if let Some(dir) = probe_dir() {
        builder = builder.initialization_script(std::fs::read_to_string(dir.join("window.js"))?);
    }
    probe_mark("buildWindow");
    builder.build()?;
    probe_mark("windowBuilt");''')
change(lib, '    startup_diagnostics::init(startup_diagnostics::Mode::Desktop);', '    probe_mark("desktop");\n    startup_diagnostics::init(startup_diagnostics::Mode::Desktop);')
runtime='console/src-tauri/src/backend/runtime.rs'
change(runtime,'    let mut launched = false;', '''    let mut launched = false;
    let poll_ms = if crate::probe_dir().is_some() && std::env::var("QP_TEST_FAST").ok().as_deref() == Some("1") { 50 } else { 200 };
    crate::probe_mark(if poll_ms == 50 { "poll50" } else { "poll200" });''')
change(runtime,'tokio::time::sleep(Duration::from_millis(200)).await;', 'tokio::time::sleep(Duration::from_millis(poll_ms)).await;')
change(runtime,'return Ok((runtime, response));','crate::probe_mark("connected");\n                        return Ok((runtime, response));')
change('console/src-tauri/src/backend/daemon.rs','        let mut child = command.spawn()', '        crate::probe_mark("spawnBackend");\n        let mut child = command.spawn()')
desktop='console/src/tauri/DesktopClient.tsx'
change(desktop,'if (snapshot.phase === "ready") setConnected(true);','''if (snapshot.phase === "ready") {
        performance.mark("qp:ready");
        setConnected(true);
      }''')
change(desktop,'void loadConsole().catch(() => undefined);','''performance.mark("qp:consoleBegin");
        void loadConsole().then(() => performance.mark("qp:consoleLoaded"), () => undefined);
        if ((window as Window & { __qpEarly?: boolean }).__qpEarly) {
          performance.mark("qp:early");
          void import("../pages/Chat/index").then(
            () => performance.mark("qp:earlyDone"), () => performance.mark("qp:earlyError"),
          );
        }''')
change("console/src/pages/Chat/ChatRouteGate.tsx",'const loadChatPage = () => import("./index");','''const loadChatPage = async () => {
  performance.mark("qp:chatBegin");
  const chatModule = await import("./index");
  performance.mark("qp:chatLoaded");
  return chatModule;
};''')
change('console/src/App.tsx','    resolveBackendInfo()\n      .then((nextInfo) => {','''    performance.mark("qp:infoBegin");
    resolveBackendInfo()
      .then((nextInfo) => {
        performance.mark("qp:infoDone");''')

# Trace imports/GC only on extra diagnostic runs. Collect wall times so module
# totals are inclusive and must not be summed; self time subtracts nested calls.
trace = r'''
import os
import time

_root = os.getenv("QP_TRACE_DIR") if os.getenv("GITHUB_ACTIONS") == "true" else None
def mark(name):
    if _root:
        timestamp = time.time_ns() // 1000000
        with open(os.path.join(_root, "python-%d.tsv" % os.getpid()),"a",encoding="utf-8") as f:
            f.write("%d\t%s\n" % (timestamp, name))

def detail():
    import gc
    import importlib._bootstrap as imp
    import threading
    original = imp._find_and_load
    import sys
    loader_type = type(globals().get("__loader__"))
    underlying = getattr(loader_type, "get_code", None)
    code_times = {}
    if underlying is not None and 'Pyi' in loader_type.__name__:
        def timed_code(self, fullname):
            t = time.perf_counter_ns()
            try:
                return underlying(self, fullname)
            finally:
                code_times[fullname] = time.perf_counter_ns()-t
        loader_type.get_code = timed_code
    local = threading.local()
    totals = {}
    parents = {}
    costs = [0,0,0]
    ticks = {}
    def callback(phase, info):
        i = info["generation"]
        if phase == "start":
            ticks[i] = time.perf_counter_ns()
        elif i in ticks:
            costs[i] += time.perf_counter_ns() - ticks.pop(i)
    gc.callbacks.append(callback)
    def load(name, import_):
        if not hasattr(local, "stack"):
            local.stack = []
            local.names = []
        stack = local.stack
        stack.append(0)
        local.names.append(name)
        start = time.perf_counter_ns()
        try:
            return original(name, import_)
        finally:
            elapsed = time.perf_counter_ns()-start
            own = elapsed - stack.pop()
            local.names.pop()
            if elapsed > 50000 and name not in parents:
                parents[name] = local.names[-1] if local.names else "-"
            if stack:
                stack[-1] += elapsed
            if elapsed > 50000:
                prior = totals.get(name, (0,0))
                totals[name] = prior[0]+own, prior[1]+elapsed
    imp._find_and_load = load
    def dump():
        imp._find_and_load = original
        if code_times:
            loader_type.get_code = underlying
        mark(f"loaderCost:{len(code_times)}:{sum(code_times.values())//1000}")
        for pkg in ('qwenpaw','fastapi','pydantic','openai','mcp','agentscope','starlette','apscheduler','reme','email_validator'):
            group=[v for k,v in totals.items() if k.split('.')[0]==pkg]
            mark(f"profile-{pkg}:{len(group)}:{sum(x[0] for x in group)//1000}")
        gc.callbacks.remove(callback)
        import sys
        with open(os.path.join(_root,"imports-%d.tsv" % os.getpid()),"w",encoding="utf-8") as f:
            f.write("modules\t%d\n" % len(sys.modules))
            f.write("gc_ns\t%d\t%d\t%d\n" % tuple(costs))
            for name,(own,total) in sorted(totals.items(),key=lambda item:-item[1][0]):
                f.write("%s\t%d\t%d\t%s\n" % (name,own,total,parents[name]))
    return dump
mark("packageStart")
import gc
trial = os.getenv("QP_TRIAL","") if _root and os.environ.get("QP_TEST_WINDOW")=="1" else ""
baseline = False
_pending = None
def reset_after(stage):
    global _pending
    if _pending is not None and _pending[0] == stage:
        original = _pending[1]
        gc.set_threshold(*original)
        _pending = None
        mark("gcRestore")
        mark("restoreAt"+stage)
        mark("resumedThreshold:"+":".join(str(x) for x in gc.get_threshold()))
def restore_gc(original):
    snap_gc("publish")
    global _pending
    if original is not None:
        stage = 'phaseTwo' if 'B' in trial else 'agents' if 'C' in trial else 'publish'
        _pending = (stage,original)
        mark('initialThreshold:'+':'.join(map(str,original)))
        mark('importThreshold:'+':'.join(map(str,gc.get_threshold())))
        reset_after(stage)
    if gc.isenabled()==_gc_was_on:
        point("gcStateOK")
    snap_gc("resumed")
finish = detail() if _root and os.getenv("QP_DETAILS")=="1" else lambda: None
'''
ast.parse(trace)
Path('src/qwenpaw/_qp_trace.py').write_text(trace, encoding='utf-8')
change('src/qwenpaw/__init__.py','import logging','from . import _qp_trace\nimport logging')
entry = 'src/qwenpaw/tauri/entry.py'
change(entry,'from qwenpaw.shutdown import HTTP_DRAIN_SECONDS', '''from qwenpaw import _qp_trace as probe
probe.mark("entry")
if _STARTUP_GC is not None and gc.get_threshold()[0] >= 10000:
    probe.mark("gcRaise")
from qwenpaw.shutdown import HTTP_DRAIN_SECONDS''')
def before(p, anchor, name, indent=4, ref='probe'):
    line = ' '*indent+anchor
    change(p, line,' '*indent+ref+'.mark("'+name+'")\n'+line)
before(entry,'mp.freeze_support()','main')
before(entry,'_install_desktop_runtime()','installRuntime')
before(entry,'import uvicorn','uvicorn')
before(entry,'from qwenpaw.app._app import app as fastapi_app','appImport')
before(entry,'config = uvicorn.Config(','appImported')
change(entry,'        instance.publish(port)','        probe.mark("publish")\n        probe.restore_gc(_STARTUP_GC)\n        probe.finish()\n        instance.publish(port)')
app='src/qwenpaw/app/_app.py'
change(app,'import asyncio','from qwenpaw import _qp_trace as _qp\nimport asyncio')
before(app,'app = FastAPI(','fastapi',0,'_qp')
before(app,'_bg_task = asyncio.create_task(_background_startup())','background',4,'_qp')
before(app,'startup_plugins_ready.set_result(None)','pluginsReady',12,'_qp')
before(app,'app.state.startup_ready.set()','agentsReady',16,'_qp')
change(app,'    try:\n        yield\n    finally:\n        failures = []','    try:\n        _qp.mark("lifespanReady")\n        yield\n    finally:\n        failures = []')
router='src/qwenpaw/app/routers/console.py'
change(router,'    workspace = await get_agent_for_request(request)\n    console_channel =', '''    from qwenpaw import _qp_trace
    _qp_trace.mark("postConsole")
    workspace = await get_agent_for_request(request)
    _qp_trace.mark("workspace")
    console_channel =''')
workspace='src/qwenpaw/app/workspace/workspace.py'
change(workspace,'                await run_sync_io(acquire_lease)\n            await recorder.start()', '''                from qwenpaw import _qp_trace
                _qp_trace.mark("lease")
                await run_sync_io(acquire_lease)
                _qp_trace.mark("leaseDone")
            await recorder.start()''')
print("Prepared temporary native timing build")

backend='src/qwenpaw/plugins/python_backend.py'
bootstrap='src/qwenpaw/plugins/channel_bootstrap.py'
change(backend,'        context = (\n            await run_sync_io(factory, read_only=True)', '''        from qwenpaw import _qp_trace as _tt
        import time as _timer
        now = _timer.perf_counter_ns()
        context = (
            await run_sync_io(factory, read_only=True)''')
change(backend, '        async with _shared_observation(prepared.targets):','''        _tt.mark(f"admit:1:{(_timer.perf_counter_ns()-now)//1000}:{now}")
        async with _shared_observation(prepared.targets):''')
change(backend,'                    for attempt in range(2):','''                    from qwenpaw import _qp_trace as _trace
                    import time as _clock
                    for attempt in range(2):
                        start_ns = _clock.perf_counter_ns()''')
change(backend,'                        if not tail:', '''                        _trace.mark(f"batch:{attempt}:{len(pending)}:{len(tail)}:{(_clock.perf_counter_ns()-start_ns)//1000}:{start_ns}")
                        if not tail:''')
change(bootstrap,'    metadata = []\n    for index, site in enumerate(sites):','''    from qwenpaw import _qp_trace as _tt
    import time as _timer
    now = _timer.perf_counter_ns()
    metadata = []
    for index, site in enumerate(sites):''')
change(bootstrap,'    return _bundle_dependency_fingerprint(identity, tuple(metadata))','''    result = _bundle_dependency_fingerprint(identity, tuple(metadata))
    _tt.mark(f"fingerprint:{len(metadata)}:{(_timer.perf_counter_ns()-now)//1000}:{now}")
    return result''')

pkg='src/qwenpaw/__init__.py'
before(pkg,'from . import _compat as _compat_bootstrap','compatBegin',0,'_qp_trace')
before(pkg,'from .utils.logging import setup_logger','compatEnd',0,'_qp_trace')
before(pkg,'from .envs import load_envs_into_environ','envBegin',4,'_qp_trace')
before(pkg,'load_envs_into_environ()','envLoaded',4,'_qp_trace')
before(pkg,'_t0 = time.perf_counter()','envDone',0,'_qp_trace')
before(app, 'from fastapi import FastAPI, HTTPException, Request, Response','fastapiBegin',0,'_qp')
before(app, 'from ..__version__ import __version__','fastapiEnd',0,'_qp')
before(app, 'from .routers.runtime import router as runtime_router','routersBegin',0,'_qp')
before(app, 'logger = setup_logger(os.environ.get(LOG_LEVEL_ENV, "info"))','routersEnd',0,'_qp')
change('src/qwenpaw/app/routers/__init__.py','from fastapi import APIRouter','''from qwenpaw import _qp_trace
_qp_trace.mark("apiImports")
from fastapi import APIRouter''')
before('src/qwenpaw/app/routers/__init__.py','router = APIRouter()','apiInclude',0,'_qp_trace')
change('src/qwenpaw/app/routers/__init__.py','router.include_router(terminal_router)','router.include_router(terminal_router)\n_qp_trace.mark("apiIncluded")')

change(router,'    _qp_trace.mark("postConsole")','''    import gc as _gc
    _qp_trace.mark("postConsole")
    _qp_trace.mark("threshold:" + ":".join(map(str, _gc.get_threshold())))''')
probe='src/qwenpaw/_qp_trace.py'

# The shipped code is the default. Only control runs restore the original hub phase.
change('src/qwenpaw/app/mcp_plugin_upgrade.py','    await loader.load_all_plugins(\n        configs=_root_plugins(root),\n        types=["channel", "memory"],','''    from qwenpaw import _qp_trace
    await loader.load_all_plugins(
        configs=_root_plugins(root),
        types=["channel", "memory", "hub"] if _qp_trace.baseline else ["channel", "memory"],''')
change(app,'            def _mark_core_agents_ready(','''            _qp.mark("providersReady")
            if _qp.baseline:
                _qp.mark("marketReady")
                app.state.market_ready.set()

            def _mark_core_agents_ready(''')
change(app,'            app.state.market_ready.set()\n            app.state.pawapp_scan_pending = False','''            if not _qp.baseline:
                _qp.mark("marketReady")
                app.state.market_ready.set()
            app.state.pawapp_scan_pending = False''')
change(app,'                await load_upgraded_local_model(plugin_loader)','''                await load_upgraded_local_model(plugin_loader)
            _qp.mark("backgroundDone")''')
# Split the previously unattributed part of startup.
before(app,'channel_runtime = await asyncio.to_thread(','channelBegin',16,'_qp')
before(app,'plugin_loader = await PluginLoader.create(','loaderBegin',12,'_qp')
before(app,'await prepare_startup_plugins(','preparePlugins',12,'_qp')
before(app,'loaded_plugins = await plugin_loader.load_all_plugins(','phaseTwo',12,'_qp')
change(backend,'            captured = _host_dependency_state()','''            from qwenpaw import _qp_trace as _probe
            import time as _timer
            _obs_start = _timer.perf_counter_ns()
            captured = _host_dependency_state()''')
change(backend,'                    pending = captured[1]','''                    _probe.mark(f"observe:{(_timer.perf_counter_ns()-_obs_start)//1000}:{_obs_start}")
                    pending = captured[1]''')
# Stage study, enabled only by the isolated Actions driver.
# Buffer fine-grained timing until the post-reply API probe.
change(probe,'def restore_gc(original):',r'''
_samples = {}
_gc_us = [0, 0, 0]
_ticks = {}
_gc_was_on = gc.isenabled()
def _monitor(phase, info):
    i = info["generation"]
    t = time.perf_counter_ns()
    if phase == "start":
        _ticks[i] = t
    elif i in _ticks:
        us = (t - _ticks.pop(i)) // 1000
        _gc_us[i] += us
        if us >= 5000 and "reportSent" not in _samples:
            _samples[f"pause:{i}:{us}:{t}"] = time.time_ns()//1000000-us//1000

def point(key):
    if trial and key not in _samples:
        _samples[key] = time.time_ns() // 1000000

def snap_gc(key):
    if trial:
        point("cost:" + key + ":" + ":".join(map(str, _gc_us)))
        point("frozen:" + key + ":" + str(gc.get_freeze_count()))

if trial:
    gc.callbacks.append(_monitor)

def send_points():
    if not trial or "reportSent" in _samples:
        return
    snap_gc("query")
    point("reportSent")
    with open(os.path.join(_root, "python-%d.tsv" % os.getpid()),"a",encoding="utf-8") as out:
        for key, stamp in list(_samples.items()):
            out.write(f"{stamp}\t{key}\n")

route_names = {}
def watch_routes():
    if not trial:
        return
    import fastapi.routing as fr
    included = getattr(fr, "_IncludedRouter", None)
    if not included or not hasattr(included,"effective_candidates"):
        return
    previous = included.effective_candidates
    def measured(router):
        version = getattr(router, "_effective_candidates_version", None)
        if version is not None:
            return previous(router)
        ns = time.perf_counter_ns()
        at = time.time_ns() // 1000000
        before = sum(_gc_us)
        result = previous(router)
        if "reportSent" not in _samples:
            us = (time.perf_counter_ns()-ns)//1000
            _samples[f"routing:{us}:{len(result)}:{ns}"] = at
            for field in ("original_router","router","included_router","_router","_original_router"):
                label = route_names.get(id(getattr(router,field,None)))
                if label:
                    _samples[f"routerGroup:{label}:{us}:{ns}"] = at
                    _samples[f"routeGC:{label}:{sum(_gc_us)-before}:{ns}"] = at
                    break
            else:
                if not any(k.startswith("unknownRoute:") for k in _samples):
                    _samples["unknownRoute:"+','.join(k for k in dir(router) if "router" in k)] = at
        return result
    included.effective_candidates = measured
    point("routesWatched")

def work(key, fn):
    point(key + "Worker")
    try:
        return fn()
    finally:
        point(key + "End")
def restore_gc(original):''')
change(entry,'        instance.publish(port)','''        probe.watch_routes()
        instance.publish(port)
        probe.point("published")''')
change(app,'                    resolve_default_channel_runtime,\n                )','''                    _qp.work, "channel", resolve_default_channel_runtime,
                )''')
change(app,'await asyncio.to_thread(_warm_descriptor_caches)','await asyncio.to_thread(_qp.work, "warm", _warm_descriptor_caches)')
change(app,'await asyncio.to_thread(_process_local_tz)','await asyncio.to_thread(_qp.work, "zone", _process_local_tz)')
change(app,'            from .server_context import dependency_restart','''            _qp.point("loaderDone")
            from .server_context import dependency_restart''')
market='src/qwenpaw/app/routers/market.py'
change(market,'    ready = getattr(request.app.state, "market_ready", None)','''    from qwenpaw import _qp_trace
    _qp_trace.point("queryRequest")
    _qp_trace.snap_gc("beforeQuery")
    ready = getattr(request.app.state, "market_ready", None)''')
change(market,'    if getattr(request.app.state, "market_startup_failed", False):','''    _qp_trace.send_points()
    if getattr(request.app.state, "market_startup_failed", False):''')
change(router,'    _qp_trace.mark("postConsole")','''    _qp_trace.snap_gc("post")
    _qp_trace.mark("postConsole")''')
change(workspace,'            await recorder.start()\n            if (','''            await recorder.start()
            from qwenpaw import _qp_trace as _timer
            _timer.point("recorderReady")
            if (''')

# Each pair names a line from the pinned checkout. Only keep the first turn.
def stamp(path, points):
    path = Path("src/qwenpaw") / path
    src = path.read_text(encoding="utf-8")
    for key, anchor in points:
        if src.count(anchor) != 1:
            print('POINT_MISS',key,src.count(anchor)); continue
        base, line, _ = anchor.rsplit("\n",2)
        spaces = line[:len(line)-len(line.lstrip())]
        insert = spaces+"from qwenpaw import _qp_trace as _stage_clock\n"+spaces+f'_stage_clock.point("{key}")\n'
        src = src.replace(anchor,base+"\n"+insert+line+"\n",1)
    ast.parse(src)
    path.write_text(src,encoding="utf-8")
stamp("app/_app.py",[
    ("life","\n    startup_start_time = time.time()\n"),
    ("restored","\n    from .mcp_plugin_upgrade import read_startup_migration\n"),
    ("migrationRead","\n    auto_register_from_env()\n"),
    ("legacy","\n    migrate_legacy_workspace_to_default_agent()\n"),
    ("defaultSetup","\n    ensure_default_agent_exists()\n"),
    ("poolMigrate","\n    migrate_legacy_skills_to_skill_pool()\n"),
    ("qaSetup","\n    ensure_qa_agent_exists()\n"),
    ("importRecovery","\n    from ..config.utils import get_agent_dirs\n"),
    ("providerBegin","\n    provider_manager = await asyncio.to_thread(ProviderManager.get_instance)\n"),
    ("servicesBegin","\n    app_services = None\n"),
    ("servicesReady","\n        workspace_registry = WorkspaceRegistry(\n"),
    ("factory","\n        factory_kwargs = WorkspaceBootstrapFactory.build_bootstrap_kwargs(\n"),
    ("backupBegin","\n    backup_manager = BackupManager()\n"),
    ("browserBegin","\n    app.state.startup_ready = asyncio.Event()\n"),
    ("fastEnd","\n    fast_elapsed = time.time() - startup_start_time\n"),
])
stamp("runtime/runtime.py",[
    ("contextBegin","\n        ctx = self._build_context(request)\n"),
    ("dispatch","\n            r = await hooks.run(Phase.PRE_DISPATCH, ctx)\n"),
    ("dispatched","\n                r = await hooks.run(Phase.POST_DISPATCH, ctx)\n"),
    ("preBuild","\n                r = await hooks.run(Phase.PRE_AGENT_BUILD, ctx)\n"),
    ("builder","\n                builder = AgentBuilder(\n"),
    ("built","\n                await self._start_modes(ctx)\n"),
    ("preExec","\n                r = await hooks.run(Phase.PRE_EXECUTE, ctx)\n"),
    ("exec","\n                self._apply_context_injections(ctx)\n"),
    ("activity","\n                await record_agent_activity()\n"),
    ("inference","\n                exhausted = object()\n"),
])
stamp("runtime/builder.py",[
    ("skillLoad","\n        skills = await run_sync_io(\n"),
    ("skillPreload","\n        preload_skill_names = await run_sync_io(\n"),
    ("buildImports","\n        from agentscope.agent import ReActConfig\n"),
    ("thinking","\n        agent_config = await apply_session_thinking(ctx, agent_config)\n"),
    ("skillsStart","\n            )\n\n        workspace_dir = getattr(ctx, \"workspace_dir\", None)\n"),
    ("skillsInit","\n        channel_name = request_context.get(\"channel\", \"console\")\n"),
    ("skillsResolved","\n        subagent_skills = request_context.get(\"subagent_skills\")\n"),
    ("governor","\n        governor = await run_sync_io(\n"),
    ("governed","\n        # wrap tools with PolicyGuardedTool.\n        local_ws = self._get_local_workspace(ctx) if ctx else None\n"),
    ("modelBuild","\n        model, _formatter = await run_sync_io(\n"),
    ("modelBuilt","\n        resolved_slot = _resolved_model_slot(model)\n"),
    ("scroll","\n        scroll = await self._build_scroll_components(\n"),
    ("toolkit","\n        memory_manager = self._get_memory_manager(ctx)\n"),
    ("sysPrompt","\n        sys_prompt = await run_sync_io(\n"),
    ("middleware","\n        middlewares = self._build_middlewares(\n"),
    ("agentNew","\n        agent = QwenPawAgent(\n"),
    ("agentDone","\n        return agent\n"),
])
stamp("checkpoints/hooks.py",[
    ("checkpoint","\n                engine = await RUNTIME.get_for_workspace_async(ctx.workspace)\n"),
    ("checkpointOpen","\n                task = asyncio.current_task()\n"),
    ("gate","\n                    await engine.query_gate.wait()\n"),
    ("gateDone","\n            logger.exception(\"Checkpoint query gate failed\")\n        return HookResult()\n"),
])
change(app, '            await asyncio.to_thread(_qp.work, "warm", _warm_descriptor_caches)', '''            _qp.point("warm")
            await asyncio.to_thread(_qp.work, "warm", _warm_descriptor_caches)
            _qp.point("warmed")''')
change(app, '        await asyncio.to_thread(_qp.work, "zone", _process_local_tz)', '''        _qp.point("zone")
        await asyncio.to_thread(_qp.work, "zone", _process_local_tz)
        _qp.point("zoned")''')

# First-turn diagnostics. Skip a point on source drift, reporting the missing marker.
stamp("app/workspace/bootstrap_factory.py",[["bfStart","\n        kwargs: dict[str, Any] = {}\n"],["bfTool","\n            kwargs[\"builtin_tool_funcs\"] = discover_builtin_tool_funcs()\n"],["bfCmd","\n            from ...runtime.builtin_commands import (\n"],["bfSpecs","\n            kwargs[\"builtin_command_specs\"] = collect_builtin_command_specs()\n"],["bfHooks","\n            from ...hooks.bootstrap.bootstrap_hook import BootstrapHook\n"],["bfTracing","\n            from ...hooks.observability.langfuse_hook import (\n"],["bfPrompt","\n            from ...runtime.prompt_contributors import _ALL_CONTRIBUTORS\n"],["bfModes","\n            from ...modes.advisor import AdvisorMode\n"],["bfEnd","\n        return kwargs\n"]])
stamp("app/chats/transcript_catalog.py",[["dbLook","\n            row = self._ensure_catalog_session(\n"],["dbTarget","\n            target = self._store_path(storage_id)\n"],["dbStage","\n            with staging as directory:\n"],["dbCreate","\n                store = TranscriptStore(path, storage_id=storage_id)\n"],["dbId","\n                    if initialize_migration:\n"],["dbClose","\n                        )\n                finally:\n                    store.close()\n"],["dbMove","\n                if directory:\n"],["dbCommit","\n            resolved_storage_id = None\n"],["dbOpen","\n                    handle = _SessionHandle(\n"],["dbRecover","\n                    try:\n                        if initialize_identity:\n"],["dbActive","\n                    self._handles[resolved_storage_id] = handle\n"]])
stamp("app/chats/transcript.py",[["sqlCreate","\n        self._conn = sqlite3.connect(\n"],["sqlSchema","\n            initialize_database(self._conn)\n"],["sqlDone","\n            self._conn.execute(\"PRAGMA journal_mode=WAL\")\n            if storage_id is None:\n"],["sqlWal","\n            self._conn.execute(\"PRAGMA journal_mode=WAL\")\n"]])
stamp("checkpoints/repository.py",[["ckGit","\n        ensure_git_available()\n"],["ckFs","\n        self.workspace_dir = Path(workspace_dir).expanduser().resolve()\n"],["ckConfig","\n        self.state_dir.mkdir(parents=True, exist_ok=True)\n"],["ckBegin","\n                subprocess.run(\n"],["ckEnd","\n        info_dir = self.git_dir / \"info\"\n"]])
stamp("checkpoints/runtime.py",[["ckRepo","\n        repository = CheckpointRepository(key)\n"],["ckPolicy","\n        return repository, CheckpointPolicy(repository.config_file)\n"],["ckService","\n        # Construct asyncio primitives on the application event loop.\n        return CheckpointService(\n"]])
stamp("governance/resource_governor.py",[["govLoad","\n            self._policy = load_governance_policy(\n"],["govSave","\n                save_governance_policy(\n"],["govProbe","\n        self._sandbox_capability = probe_sandbox_support()\n"],["govDone","\n        self._sandbox_available = self._sandbox_capability.supported\n"]])
change('src/qwenpaw/app/routers/__init__.py','router = APIRouter()', '''_qp_trace.route_names.update({id(r):name for name,r in list(globals().items()) if isinstance(r,APIRouter)})
router = APIRouter()''')

# Small, independent experiments on the same application build. No SDK edits.
change(entry,'        gc.set_threshold(10_000, *_STARTUP_GC[1:])','''        _study = os.environ.get("QP_TRIAL","") if os.environ.get("GITHUB_ACTIONS") == "true" else ""
        gc.set_threshold(30_000 if "N" in _study else 10_000, *_STARTUP_GC[1:])''')
change(entry,'        if _STARTUP_GC is not None:\n            gc.set_threshold(*_STARTUP_GC)\n        probe.mark("publish")','''        probe.mark("publish")''')
change(app,'                app.state.startup_ready.set()', '''                app.state.startup_ready.set()
                _qp.reset_after("agents")''')
change(app,'            if not _qp.baseline:\n                _qp.mark("marketReady")','''            _qp.reset_after("phaseTwo")
            if not _qp.baseline:
                _qp.mark("marketReady")''')
change(app,'            if not startup_plugins_ready.done():','''            _qp.reset_after("agents")
            _qp.reset_after("phaseTwo")
            if not startup_plugins_ready.done():''')
# Use ordinary include_router calls in both modes. Do not remove, recreate
# or modify the individual routes, their dependencies or agent-scoped copies.
from textwrap import indent
routers='src/qwenpaw/app/routers/__init__.py'
source=Path(routers).read_text(encoding='utf8')
begin=source.index("router.include_router(community_router)")
end=source.index("\n\n\ndef create_agent_scoped_router",begin)
orig=source[begin:end].strip()
lines=[x for x in orig.splitlines() if x]
groups=['auth','config','settings','agents','console','runner','avatars','remote_access','frontend_plugin','workspace','project_directory','skills','providers']
hot=['router.include_router('+g+'_router)' for g in groups]
assert all(x in lines for x in hot)
reordered=hot+[x for x in lines if x not in hot]
assert sorted(lines)==sorted(reordered)
change(routers,orig,'if "Q" in _qp_trace.trial:\n    _qp_trace.mark("prioritized")\n'+indent('\n'.join(reordered),'    ')+'\nelse:\n'+indent(orig,'    '))
early=['app.include_router('+name+'_router, prefix="/api")' for name in ['tool_calls','coding_mode','loops']]
for row in early:
    change(app,row,'if "Q" not in _qp.trial:\n    '+row)
anchor='app.include_router(api_router, prefix="/api")'
change(app,anchor,'if "Q" in _qp.trial:\n'+indent('\n'.join(early),'    ')+'\n'+anchor)

import os
if os.environ.get('QP_BUILD_UI') == '1':
    chat='console/src/pages/Chat/index.tsx'
    change(chat,"export default function ChatPage() {","// Test-only flags are frozen at document creation by the Actions driver.\nconst uiTrial = (window as unknown as { __qpUiTrial?: {\n  flags: string;\n  note: (kind: string) => void;\n}}).__qpUiTrial;\nconst measureFlags = uiTrial?.flags || \"\";\nconst emptyBackendItems: never[] = [];\nconst useAgentFields = measureFlags.includes(\"s\")\n  ? function useNarrowAgentFields() {\n      const selectedAgent = useAgentStore((state) => state.selectedAgent);\n      const agents = useAgentStore((state) => state.agents);\n      return { selectedAgent, agents };\n    }\n  : function useAgentState() { return useAgentStore(); };\nconst useAgentActions = measureFlags.includes(\"s\")\n  ? function useNarrowAgentActions() {\n      const setLastChatId = useAgentStore((state) => state.setLastChatId);\n      const removeLastChatId = useAgentStore((state) => state.removeLastChatId);\n      const getLastChatId = useAgentStore((state) => state.getLastChatId);\n      return { setLastChatId, removeLastChatId, getLastChatId };\n    }\n  : function useAgentMethods() { return useAgentStore(); };\n\nexport default function ChatPage() {\n  uiTrial?.note(\"page\");")
    change(chat,"const { selectedAgent, agents } = useAgentStore();","const { selectedAgent, agents } = useAgentFields();")
    change(chat,"const { setLastChatId, getLastChatId, removeLastChatId } = useAgentStore();","const { setLastChatId, getLastChatId, removeLastChatId } = useAgentActions();")
    change(chat,"const backendCommands = backendCapabilities?.commands ?? [];","const backendCommands = backendCapabilities?.commands ?? (measureFlags.includes(\"a\") ? emptyBackendItems : []);")
    change(chat,"const approvalPresets = backendCapabilities?.approval_presets ?? [];","const approvalPresets = backendCapabilities?.approval_presets ?? (measureFlags.includes(\"a\") ? emptyBackendItems : []);")
    change(chat,"  const options = useMemo(() => {","  const options = useMemo(() => {\n    uiTrial?.note(\"options\");")
    change(chat,"  const filesDrawerClass =","  const stableChatView = useMemo(() => {\n    if (!measureFlags.includes(\"m\")) return null;\n    uiTrial?.note(\"view\");\n    return <AgentScopeRuntimeWebUI ref={chatRef} key={refreshKey} options={options} />;\n  }, [refreshKey, options]);\n\n  const filesDrawerClass =")
    change(chat,"                  {!isAgentTransition && (\n                    <AgentScopeRuntimeWebUI\n                      ref={chatRef}\n                      key={refreshKey}\n                      options={options}\n                    />\n                  )}","                  {!isAgentTransition && (stableChatView ?? (\n                    <AgentScopeRuntimeWebUI\n                      ref={chatRef}\n                      key={refreshKey}\n                      options={options}\n                    />\n                  ))}")
    change(chat,"      // Measure a non-interactive DOM copy, never the visible toolbar.","      uiTrial?.note(\"clone\");\n      // Measure a non-interactive DOM copy, never the visible toolbar.")
    change(chat,"        measurement.remove();\n      }\n    };\n    const observer = new ResizeObserver(measure);\n    observer.observe(root);\n    const mutationObserver = new MutationObserver(measure);","        measurement.remove();\n        uiTrial?.note(\"measured\");\n      }\n    };\n    let pendingMeasure = 0;\n    const scheduled = measureFlags.includes(\"o\") ? () => {\n      if (!pendingMeasure) pendingMeasure = requestAnimationFrame(() => {\n        pendingMeasure = 0;\n        measure();\n      });\n    } : measure;\n    const observer = new ResizeObserver(scheduled);\n    observer.observe(root);\n    const mutationObserver = new MutationObserver(scheduled);")
    change(chat,"      if (bottom === observedBottom) return;","      if (bottom === observedBottom) return;\n      if (pendingMeasure) cancelAnimationFrame(pendingMeasure);\n      pendingMeasure = 0;")
    change(chat,"      mountObserver.disconnect();\n      observer.disconnect();\n      mutationObserver.disconnect();","      if (pendingMeasure) cancelAnimationFrame(pendingMeasure);\n      mountObserver.disconnect();\n      observer.disconnect();\n      mutationObserver.disconnect();")
    change('console/vite.config.ts',"      react(),","      react(),\n      {\n        name: \"desktop-optional-react-timings\",\n        enforce: \"pre\",\n        transform(code, id) {\n          if (!desktop || !id.replaceAll(\"\\\\\", \"/\").endsWith(\"/react-dom/index.js\")) return;\n          const anchor = \"module.exports = require('./cjs/react-dom.production.min.js');\";\n          if (!code.includes(anchor)) return;\n          return code.replace(anchor, \"if(globalThis.__qpProfiler){module.exports=require('./cjs/react-dom.profiling.min.js')}else{\" + anchor + \"}\");\n        },\n      },")
