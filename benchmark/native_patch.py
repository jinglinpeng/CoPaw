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
    local = threading.local()
    totals = {}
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
        stack = local.stack
        stack.append(0)
        start = time.perf_counter_ns()
        try:
            return original(name, import_)
        finally:
            elapsed = time.perf_counter_ns()-start
            own = elapsed - stack.pop()
            if stack:
                stack[-1] += elapsed
            if elapsed > 50000:
                prior = totals.get(name, (0,0))
                totals[name] = prior[0]+own, prior[1]+elapsed
    imp._find_and_load = load
    def dump():
        imp._find_and_load = original
        gc.callbacks.remove(callback)
        import sys
        with open(os.path.join(_root,"imports-%d.tsv" % os.getpid()),"w",encoding="utf-8") as f:
            f.write("modules\t%d\n" % len(sys.modules))
            f.write("gc_ns\t%d\t%d\t%d\n" % tuple(costs))
            for name,(own,total) in sorted(totals.items(),key=lambda item:-item[1][0]):
                f.write("%s\t%d\t%d\n" % (name,own,total))
    return dump
mark("packageStart")
finish = detail() if _root and os.getenv("QP_DETAILS")=="1" else lambda: None
'''
ast.parse(trace)
Path('src/qwenpaw/_qp_trace.py').write_text(trace, encoding='utf-8')
change('src/qwenpaw/__init__.py','import logging','from . import _qp_trace\nimport logging')
entry = 'src/qwenpaw/tauri/entry.py'
change(entry,'import click','from qwenpaw import _qp_trace as probe\nprobe.mark("entry")\nimport click')
def before(p, anchor, name, indent=4, ref='probe'):
    line = ' '*indent+anchor
    change(p, line,' '*indent+ref+'.mark("'+name+'")\n'+line)
before(entry,'mp.freeze_support()','main')
before(entry,'_install_desktop_runtime()','installRuntime')
before(entry,'import uvicorn','uvicorn')
before(entry,'from qwenpaw.app._app import app as fastapi_app','appImport')
before(entry,'config = uvicorn.Config(','appImported')
change(entry,'        instance.publish(port)','        probe.mark("publish")\n        probe.finish()\n        instance.publish(port)')
app='src/qwenpaw/app/_app.py'
change(app,'import asyncio','from qwenpaw import _qp_trace as _qp\nimport asyncio')
before(app,'app = FastAPI(','fastapi',0,'_qp')
before(app,'_bg_task = asyncio.create_task(_background_startup())','background',4,'_qp')
before(app,'startup_plugins_ready.set_result(None)','pluginsReady',12,'_qp')
before(app,'app.state.startup_ready.set()','agentsReady',16,'_qp')
before(app,'app.state.market_ready.set()','providersReady',12,'_qp')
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

# Swap complete functions at import time only in this CI checkout. The
# packaged reference is read from the pinned pre-change trial merge.
module=Path('src/qwenpaw/plugins/python_backend.py')
baseline=module.read_text(encoding='utf-8')
candidate=(Path('..')/module).read_text(encoding='utf-8')
assert candidate.split('def _missing_bundle_source')[0]==baseline.split('class _PathResolver')[0]
assert candidate.split('def _stdlib_modules')[1]==baseline.split('def _stdlib_modules')[1]
old=baseline[baseline.index('class _PathResolver'):baseline.index('def _stdlib_modules')]
for token in ('_PathResolver','_host_file_witness','_capture_host_module_facts','_is_within'):
    old=old.replace(token,'_ref'+token)
extra=r'''
from .. import _qp_trace as _qpt
import time as _qptime

_bench_mode = os.getenv('QP_PATH_MODE','B') if os.getenv('GITHUB_ACTIONS')=='true' else 'B'
if _bench_mode=='A':
    _selected_capture=_ref_capture_host_module_facts
else:
    _selected_capture=_capture_host_module_facts
if _bench_mode=='W':
    _PathResolver=_ref_PathResolver
if _bench_mode=='R':
    def _host_file_witness(origin, locations=(), directories=None):
        return _ref_host_file_witness(origin, locations)

def _capture_host_module_facts(code_root,loaded,known):
    reference=known.copy() if _bench_mode=='check' else None
    begin=_qptime.perf_counter_ns()
    facts=_selected_capture(code_root,loaded,known)
    us=(_qptime.perf_counter_ns()-begin)//1000
    _qpt.mark('paths:%s:%d:%d:%d'%( _bench_mode, len(loaded),len(facts),us))
    if reference is not None:
        other=_ref_capture_host_module_facts(code_root,loaded,reference)
        eq=(other==facts and reference==known)
        first=_PathResolver()
        second=_ref_PathResolver()
        diff=sum(first(Path(p))!=second(Path(p)) for _,_,p in loaded)
        count=sum(_missing_bundle_source(p) for _,_,p in loaded)
        _qpt.mark('verified:%d:%d:%d:%d'%(eq,diff,count,len(loaded)))
    return facts
'''
result=candidate+'\n\n'+old+extra
ast.parse(result)
module.write_text(result,encoding='utf-8')
