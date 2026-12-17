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

# Cold path factorial study. Only the Actions test harness passes QP_TRIAL.
probe='src/qwenpaw/_qp_trace.py'
change(probe,'def detail():','''trial = os.getenv("QP_TRIAL","") if _root and os.environ.get("QP_TEST_WINDOW")=="1" else ""
slim = "R" in trial
later = "T" in trial or "H" in trial
demand = "H" in trial
def count(name):
    import sys
    mark(f"size:{name}:{len(sys.modules)}")
def detail():''')
# One opt-in diagnostic for third-party schema generation only. Do not change
# application model config, FastAPI or the Pydantic defaults on disk.
change(pkg,'from . import _compat as _compat_bootstrap','''if "D" in _qp_trace.trial:
    from pydantic._internal._config import ConfigWrapper as _Wrapper
    _prior_for_model = _Wrapper.for_model
    _deferred_count = 0
    def _defer_sdk(cls, bases, namespace, *args, **kwargs):
        global _deferred_count
        cfg = _prior_for_model(bases, namespace, *args, **kwargs)
        if namespace.get("__module__", "").startswith(("mcp.", "openai.types.")):
            cfg.config_dict["defer_build"] = True
            _deferred_count += 1
        return cfg
    _Wrapper.for_model = classmethod(_defer_sdk)
from . import _compat as _compat_bootstrap''')
change(entry,'        probe.mark("publish")','''        if "D" in probe.trial:
            import qwenpaw as _package
            _package._Wrapper.for_model = classmethod(_package._prior_for_model.__func__)
            probe.mark(f"deferred:{_package._deferred_count}")
        probe.count("publish")
        probe.mark("publish")''')
change(router,'    _qp_trace.mark("postConsole")','    _qp_trace.count("post")\n    _qp_trace.mark("postConsole")')
# R retains the complete hot router, market and routers with lifespan. On
# an API miss, build the other routes once. Experimental, not for OpenAPI.
optional=set("""community community_connection community_report chatgpt cron mcp mcp_oauth
mcp_plugin skills_stream tools envs token_usage files backup git access_control
mail_access_control provider_oauth pawapps checkpoints portability_import""".split())
def delay_routes(path,scoped):
    path=Path(path)
    deferred=[]
    output=['from qwenpaw import _qp_trace as _probe_flags\n'] if not scoped else []
    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        s=line.strip()
        name=s.split()[-1] if s.startswith("from ") else s.split("(")[1].split(")")[0] if s.startswith("router.include_router(") else ""
        if name.endswith("_router") and name[:-7] in optional:
            deferred.append(s)
            output.append(line[:-len(line.lstrip())]+'if not _probe_flags.slim:\n    '+line)
        else:
            output.append(line)
    assert len(deferred)>=10, deferred
    if scoped:
        output.insert(0,'from qwenpaw import _qp_trace as _probe_flags\n')
    output.append('\n\ndef _make_probe_extras():\n    router = APIRouter(' + ('prefix="/agents/{agentId}"' if scoped else '') + ')\n')
    for s in deferred:
        output.append('    '+s+'\n')
    output.append('    return router\n')
    body=''.join(output)
    ast.parse(body)
    path.write_text(body,encoding='utf-8')
delay_routes('src/qwenpaw/app/routers/__init__.py',False)
delay_routes('src/qwenpaw/app/routers/agent_scoped.py',True)
change(app,'from .routers.voice import voice_router','if not _qp.slim:\n    from .routers.voice import voice_router')
change(app,'app.include_router(voice_router, tags=["voice"])','if not _qp.slim:\n    app.include_router(voice_router, tags=["voice"])')
change(app,'# Keep the Console SPA fallback after the API routes.', '''if _qp.slim:
    from starlette.routing import BaseRoute, Match
    from fastapi import APIRouter
    _qp.mark("slim")
    class _OtherAPIs(BaseRoute):
        extra = None
        def matches(self, scope):
            if scope["type"] not in ("http","websocket") or not scope.get("path","").startswith(("/api/","/voice/")):
                return Match.NONE, {}
            if self.extra is None:
                _qp.mark("extrasBegin")
                from .routers import _make_probe_extras
                from .routers.agent_scoped import _make_probe_extras as scoped
                from .routers.voice import voice_router as voice
                extra = APIRouter()
                extra.include_router(_make_probe_extras(),prefix="/api")
                extra.include_router(scoped(),prefix="/api")
                extra.include_router(voice)
                self.extra = extra
                _qp.mark("extrasEnd")
            return Match.FULL, {}
        async def handle(self, scope, receive, send):
            await self.extra(scope, receive, send)
        def url_path_for(self, name, **params):
            from starlette.routing import NoMatchFound
            raise NoMatchFound(name, params)
    app.router.routes.append(_OtherAPIs())

# Keep the Console SPA fallback after the API routes.''')
# T registers hubs in phase 2. H waits until the first market request.
# Complete the readiness event only *after* registration; leave startup
# exception handling in place. Never edit or rename a plug-in manifest.
change('src/qwenpaw/app/mcp_plugin_upgrade.py','        types=["channel", "memory", "hub"],','        types=["channel", "memory"] if _qp.later else ["channel", "memory", "hub"],')
change('src/qwenpaw/app/mcp_plugin_upgrade.py','import asyncio','import asyncio\nfrom qwenpaw import _qp_trace as _qp')
change(app,'    app.state.market_ready = asyncio.Event()','''    app.state.market_ready = asyncio.Event()
    app.state.need_hubs = asyncio.Event()''')
change('src/qwenpaw/app/routers/market.py','    ready = getattr(request.app.state, "market_ready", None)','''    needed = getattr(request.app.state, "need_hubs", None)
    if needed is not None:
        needed.set()
    ready = getattr(request.app.state, "market_ready", None)''')
change(app,'            app.state.market_ready.set()\n\n            def _mark_core_agents_ready','''            if not _qp.later:
                _qp.mark("marketReady")
                app.state.market_ready.set()

            def _mark_core_agents_ready''')
change(loader,'        for manifest, plugin_dir in discovered:','''        from qwenpaw import _qp_trace as _qp
        for manifest, plugin_dir in discovered:
            if _qp.demand and types is None and manifest.plugin_type == "hub":
                continue''')
change(app,'            app.state.pawapp_scan_pending = False','''            if _qp.later and not _qp.demand:
                _qp.mark("marketReady")
                app.state.market_ready.set()
            app.state.pawapp_scan_pending = False''')
change(app,'                await load_upgraded_local_model(plugin_loader)','''                await load_upgraded_local_model(plugin_loader)
            _qp.mark("backgroundDone")
            if _qp.demand:
                try:
                    await asyncio.wait_for(app.state.need_hubs.wait(), timeout=20.0)
                except asyncio.TimeoutError:
                    pass
                _qp.mark("marketStart")
                await plugin_loader.load_all_plugins(
                    configs=load_config(get_config_path()).plugins,
                    types=["hub"], activate=True,
                )
                _qp.mark("marketReady")
                app.state.market_ready.set()''')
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
# Existing desktop coordination must always precede backend discovery.
change(lib,'    startup_diagnostics::record("Create main window", "label=main");','''    let parallel = probe_dir().is_some() && std::env::var("QP_TRIAL").unwrap_or_default().contains('W');
    if parallel {
        probe_mark("parallel");
        updates::coordination::setup(app.handle())?;
        backend::setup(app)?;
    }
    startup_diagnostics::record("Create main window", "label=main");''')
change(lib,'    startup_diagnostics::record("Initialize installation coordination", "started");','''    if !parallel {
    startup_diagnostics::record("Initialize installation coordination", "started");''')
change(lib,'    backend::setup(app)?;\n    startup_diagnostics::record("Initialize system tray"', '    backend::setup(app)?;\n    }\n    startup_diagnostics::record("Initialize system tray"')

# Stage study, enabled only by the isolated Actions driver.
# Buffer fine-grained timing until the post-reply API probe.
change(probe,'def restore_gc():',r'''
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
        _gc_us[i] += (t - _ticks.pop(i)) // 1000

def point(key):
    if trial and key not in _samples:
        _samples[key] = time.time_ns() // 1000000

def snap_gc(key):
    if trial:
        point("cost:" + key + ":" + ":".join(map(str, _gc_us)))
        point("frozen:" + key + ":" + str(gc.get_freeze_count()))

if trial:
    gc.callbacks.append(_monitor)
    if "G" in trial or "F" in trial:
        gc.disable()
        point("disabledGC")

def send_points():
    if not trial or "reportSent" in _samples:
        return
    snap_gc("query")
    point("reportSent")
    with open(os.path.join(_root, "python-%d.tsv" % os.getpid()),"a",encoding="utf-8") as out:
        for key, stamp in list(_samples.items()):
            out.write(f"{stamp}\t{key}\n")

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
        result = previous(router)
        if "reportSent" not in _samples:
            us = (time.perf_counter_ns()-ns)//1000
            _samples[f"routing:{us}:{len(result)}:{ns}"] = at
        return result
    included.effective_candidates = measured
    point("routesWatched")

def work(key, fn):
    point(key + "Worker")
    try:
        return fn()
    finally:
        point(key + "End")
def restore_gc():''')
change(probe,'        gc.set_threshold(*_old)','''        snap_gc("publish")
        if "F" in trial:
            gc.freeze()
        gc.set_threshold(*_old)
        if _gc_was_on and not gc.isenabled():
            gc.enable()
        if gc.isenabled() == _gc_was_on:
            point("gcStateOK")
        snap_gc("resumed")''')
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
change(market,'    needed = getattr(request.app.state, "need_hubs", None)','''    from qwenpaw import _qp_trace
    _qp_trace.point("queryRequest")
    _qp_trace.snap_gc("beforeQuery")
    needed = getattr(request.app.state, "need_hubs", None)''')
change(market,'    if getattr(request.app.state, "market_startup_failed", False):','''    _qp_trace.send_points()
    if getattr(request.app.state, "market_startup_failed", False):''')
# Both direct install paths must obey the market gate even if the caller
# never opened the marketplace. Preserve the original behavior in baseline.
skills='src/qwenpaw/app/routers/skills.py'
change(skills,'    workspace_dir = await _request_workspace_dir(request)\n    task = HubInstallTask(','''    from qwenpaw import _qp_trace
    if _qp_trace.later:
        from .market import _wait_for_market_ready
        await _wait_for_market_ready(request)
    workspace_dir = await _request_workspace_dir(request)
    task = HubInstallTask(''')
change(skills,'async def import_skill_pool_from_hub(\n    body: HubInstallRequest,\n) -> dict[str, Any]:\n    try:', '''async def import_skill_pool_from_hub(
    body: HubInstallRequest,
    request: Request,
) -> dict[str, Any]:
    from qwenpaw import _qp_trace
    if _qp_trace.later:
        from .market import _wait_for_market_ready
        await _wait_for_market_ready(request)
    try:''')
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
        assert src.count(anchor) == 1, (key,anchor,src.count(anchor))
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
