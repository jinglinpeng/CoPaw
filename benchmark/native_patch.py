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
_old = gc.get_threshold()
def restore_gc():
    if _root and os.getenv("QP_STAGE_MODE") in ("G", "C", "H", "R"):
        gc.set_threshold(*_old)
        mark("gcRestore")
if _root and os.getenv("QP_STAGE_MODE") in ("G", "C", "H", "R"):
    gc.set_threshold(max(10000,_old[0]),*_old[1:])
    mark("gcRaise")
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
change(entry,'        instance.publish(port)','        probe.mark("publish")\n        probe.restore_gc()\n        probe.finish()\n        instance.publish(port)')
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

# This branch's existing virtual origin optimization is common to all arms.
backend='src/qwenpaw/plugins/python_backend.py'
Path(backend).write_bytes((Path('..')/backend).read_bytes())
context='src/qwenpaw/plugins/dependency_context.py'
loader='src/qwenpaw/plugins/loader.py'
bootstrap='src/qwenpaw/plugins/channel_bootstrap.py'
change(context,'@dataclass(frozen=True)\nclass DependencyEnvironmentContext:', '''def _plain_metadata(sites):
    """Only plain entries under canonical roots can skip link resolution."""
    import os
    import stat

    def linked(entry):
        if os.name == "nt":
            attrs = entry.stat(follow_symlinks=False).st_file_attributes
            return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return entry.is_symlink()

    for site in sites:
        if site.resolve() != site:
            return False
        with os.scandir(site) as entries:
            for entry in entries:
                if not os.path.normcase(entry.name).endswith(".dist-info"):
                    continue
                if linked(entry) or not entry.is_dir(follow_symlinks=False):
                    return False
                with os.scandir(entry.path) as files:
                    if any(linked(file) for file in files):
                        return False
    return True


@dataclass(frozen=True)
class DependencyEnvironmentContext:''')
change(context,'def from_runtime(cls, runtime):','def from_runtime(cls, runtime, *, read_only=False):')
change(context,'        return cls(\n            str(Path(runtime.python_executable).absolute()),','''        skip_fingerprint = False
        if read_only:
            try:
                skip_fingerprint = _plain_metadata(immutable)
            except OSError:
                pass
        return cls(
            str(Path(runtime.python_executable).absolute()),''')
change(context,'            if immutable\n            else None,','            if immutable and not skip_fingerprint\n            else None,')
change(loader,'def _dependency_environment(self, snapshot=None):','def _dependency_environment(self, snapshot=None, *, read_only=False):')
change(loader,'context = DependencyEnvironmentContext.from_runtime(runtime)','context = DependencyEnvironmentContext.from_runtime(runtime, read_only=read_only)')
change(backend,'        context = await run_sync_io(factory) if factory is not None else None','''        from qwenpaw import _qp_trace as _tt
        import time as _timer
        now = _timer.perf_counter_ns()
        fast = os.environ.get("QP_STAGE_MODE") in ("P","F","C","H")
        context = await run_sync_io(factory, read_only=fast) if factory is not None else None
        _tt.mark(f"admit:{int(fast)}:{(_timer.perf_counter_ns()-now)//1000}:{now}")''')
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

# Full snapshots should be compared, even when processing a partial batch.
change(backend,'                    for attempt in range(2):','''                    from qwenpaw import _qp_trace as _trace
                    import time as _clock
                    fix = os.environ.get("QP_STAGE_MODE") in ("T", "P", "R", "C")
                    pending = captured[1]
                    for attempt in range(2):
                        start_ns = _clock.perf_counter_ns()''')
change(backend,'                            captured[1],\n                            known,','                            pending,\n                            known,')
change(backend,'                        if not tail:\n                            return\n                        captured = (paths, tail)','''                        _trace.mark(f"batch:{attempt}:{len(pending)}:{len(tail)}:{(_clock.perf_counter_ns()-start_ns)//1000}:{start_ns}")
                        if not tail:
                            return
                        captured, pending = (after if fix else (paths,tail)), tail''')
change(backend,'                    valid = _host_paths(os.getcwd()) == progress.paths and all(','''                    from qwenpaw import _qp_trace as _trace
                    import time as _clock
                    start_ns = _clock.perf_counter_ns()
                    valid = _host_paths(os.getcwd()) == progress.paths and all(''')
change(backend, '                    usage.finish_host_module_observation(\n                        token,','''                    _trace.mark(f"settle:{len(progress.facts)}:{(_clock.perf_counter_ns()-start_ns)//1000}:{start_ns}")
                    usage.finish_host_module_observation(
                        token,''')
change(router,'    _qp_trace.mark("postConsole")','''    import gc as _gc
    _qp_trace.mark("postConsole")
    _qp_trace.mark("threshold:" + ":".join(map(str, _gc.get_threshold())))''')

# Directory experiment. The __file__ check remains live for every module.
# A speculative directory memo belongs to this capture only, never to the
# classification pass. Changed ancestor, link or metadata => retry unmodified.
change(backend, 'def _capture_host_module_facts(code_root, loaded, known):', '''class _ProbeDirectories(dict):
    def __init__(self, fast):
        super().__init__()
        self.fast = fast
        self.parents = {}
        self.hits = self.calls = self.parent_ns = self.witness_ns = 0

    def nearest(self, parent):
        from time import perf_counter_ns
        start = perf_counter_ns()
        self.calls += 1
        if self.fast and parent in self.parents:
            self.hits += 1
            result = self.parents[parent]
        else:
            result = _bundle_parent_witness(parent, self)
            if self.fast:
                self.parents[parent] = result
        self.parent_ns += perf_counter_ns() - start
        return result

    def stable(self):
        for parent, previous in self.parents.items():
            current = _bundle_parent_witness(parent, self)
            if current[0] != previous[0] or any(
                getattr(current[1], name) != getattr(previous[1], name)
                for name in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
            ):
                return False
        return True


def _capture_host_module_facts(code_root, loaded, known):
    from qwenpaw import _qp_trace as trace
    from time import perf_counter_ns
    mode = os.getenv("QP_SCAN_MODE", "base")
    if not hasattr(sys, "_MEIPASS") or mode not in ("fast", "verify"):
        return _probe_capture(code_root, loaded, known, False)
    trial = known.copy()
    result = _probe_capture(code_root, loaded, trial, True)
    if result is None:
        trace.mark(f"changed:{len(loaded)}:{perf_counter_ns()}")
    if result is None or mode == "verify":
        expected = _probe_capture(code_root, loaded, known, False)
        trace.mark(f"checked:{int(result == expected and trial == known)}:{len(loaded)}:{len(expected)}:{perf_counter_ns()}")
        return expected
    if len(trial) != len(known):
        known.update(trial)
    return result


def _probe_capture(code_root, loaded, known, fast):
    from qwenpaw import _qp_trace as trace
    from time import perf_counter_ns as clock
    t0 = clock()''')
change(backend,'''            path, stat = _bundle_parent_witness(
                os.path.dirname(value),
                directories,
            )''','''            parent = os.path.dirname(value)
            if isinstance(directories, _ProbeDirectories):
                path, stat = directories.nearest(parent)
            else:
                path, stat = _bundle_parent_witness(parent, directories)
        elif (isinstance(directories, _ProbeDirectories)
              and directories.fast and value in directories.parents):
            # Package __path__ exactly equal to an already witnessed parent.
            path, stat = directories.nearest(value)''')
change(backend,'    resolved = {\n        origin: Path(resolve(Path(origin)))','    t1 = clock()\n    resolved = {\n        origin: Path(resolve(Path(origin)))')
change(backend,'    standard = _stdlib_modules(origins, resolved)','    t2 = clock()\n    standard = _stdlib_modules(origins, resolved)\n    t3 = clock()')
change(backend,'    directories = {} if hasattr(sys, "_MEIPASS") else None','''    probe_dirs = _ProbeDirectories(fast)
    directories = probe_dirs if hasattr(sys, "_MEIPASS") else None
    def probe_witness(origin, locations, directories):
        begin = clock()
        result = _host_file_witness(origin, locations, directories)
        probe_dirs.witness_ns += clock() - begin
        return result''')
change(backend,'            _host_file_witness(origin, locations, directories),','            probe_witness(origin, locations, directories),')
change(backend,'    return tuple(facts)\n\n\ndef _stdlib_modules','''    t4 = clock()
    valid = probe_dirs.stable()
    t5 = clock()
    if len(loaded) >= 100:
        fields = (int(fast), len(loaded), len(origins), len(standard), len(facts),
                  (t1-t0)//1000, (t2-t1)//1000, (t3-t2)//1000,
                  (t4-t3-probe_dirs.witness_ns)//1000, probe_dirs.witness_ns//1000,
                  probe_dirs.parent_ns//1000, (t5-t4)//1000, probe_dirs.calls,
                  probe_dirs.hits, len(probe_dirs.parents), t0)
        trace.mark("scan:" + ":".join(map(str, fields)))
    return tuple(facts) if valid else None


def _stdlib_modules''')
change(backend,'                        usage.record_host_modules(\n                            token,','''                        captured_ns = _clock.perf_counter_ns()
                        usage.record_host_modules(
                            token,''')
change(backend,'                        after = _host_dependency_state()','''                        recorded_ns = _clock.perf_counter_ns()
                        after = _host_dependency_state()
                        copied_ns = _clock.perf_counter_ns()''')
change(backend,'                        _trace.mark(f"batch:', '''                        end_ns = _clock.perf_counter_ns()
                        _trace.mark(f"compare:{attempt}:{len(pending)}:{(captured_ns-start_ns)//1000}:{(recorded_ns-captured_ns)//1000}:{(copied_ns-recorded_ns)//1000}:{(end_ns-copied_ns)//1000}:{start_ns}")
                        _trace.mark(f"batch:''')

# One-shot optimistic read for just-created conversations in the test binary.
sessions = 'console/src/pages/Chat/sessionApi/index.ts'
chat = 'console/src/pages/Chat/index.tsx'
change(sessions, 'export interface SessionOwnerToken {','''import { loadSessionModel as probeLoad, readPendingModel as probePending } from "../../../features/session-settings/sessionModel";
export interface SessionOwnerToken {''')
change(sessions,'  private creationVisit = 0;', '''  private creationVisit = 0;
  probeFirstModel?: {
    owner: SessionOwnerToken; id: string; at: number;
    request: Promise<Awaited<ReturnType<typeof probeLoad>> | null>;
  };''')
change(sessions,'    this.creationVisit++;','    this.creationVisit++;\n    this.probeFirstModel = undefined;')
change(sessions,'          this.pendingCreatedSessions.add(chat.id);','''          this.pendingCreatedSessions.add(chat.id);
          if ((window as Window & { __qpParallel?: boolean }).__qpParallel &&
              !probePending(owner.agentId, "new") && !probePending(owner.agentId, chat.id)) {
            performance.mark("qp:modelStart");
            this.probeFirstModel = { owner, id: chat.id, at: performance.now(),
              request: probeLoad(owner.agentId, { sessionId: chat.id, chatId: chat.id })
                .then(result => { performance.mark("qp:modelDone"); return result; })
                .catch(() => null) };
          }''')
change(chat,'import { loadSessionModel } from "../../features/session-settings/sessionModel";',
       'import { loadSessionModel, readPendingModel as probePending } from "../../features/session-settings/sessionModel";')
change(chat,'''        const activeModels = await loadSessionModel(entrySnapshot.agentId, {
          sessionId: fallbackLocalChatId || "new",
          chatId: resolveBackendChatId(fallbackLocalChatId || undefined),
        }).catch(() => null);''','''        performance.mark("qp:validate");
        const scope = {
          sessionId: fallbackLocalChatId || "new",
          chatId: resolveBackendChatId(fallbackLocalChatId || undefined),
        };
        const saved = sessionApi.probeFirstModel;
        sessionApi.probeFirstModel = undefined;
        let prefetched = null;
        if (saved && saved.owner === sessionApi.getActiveOwner() &&
            saved.owner.agentId === entrySnapshot.agentId &&
            saved.id === scope.chatId && saved.id === scope.sessionId &&
            performance.now() - saved.at < 2000 &&
            !probePending(saved.owner.agentId, "new") &&
            !probePending(saved.owner.agentId, saved.id)) {
          prefetched = await saved.request;
          if (prefetched) performance.mark("qp:used");
        }
        const activeModels = prefetched ?? await loadSessionModel(entrySnapshot.agentId, scope).catch(() => null);
        performance.mark("qp:validated");''')
