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
            let line = format!("{}\t{}\t{}\n", std::process::id(), ms, name);
            let _ = f.write_all(line.as_bytes());
        }
    }
}

fn setup_desktop(app:''')
change(lib, '    tauri::WebviewWindowBuilder::from_config(app.handle(), config)?.build()?;',r'''    let mut builder = tauri::WebviewWindowBuilder::from_config(app.handle(), config)?;
    if let Some(dir) = probe_dir() {
        builder = builder.initialization_script(std::fs::read_to_string(dir.join("window.js"))?);
    }
    probe_mark("buildWindow");
    builder.build()?;
    probe_mark("windowBuilt");''')
change(lib, '    startup_diagnostics::init(startup_diagnostics::Mode::Desktop);', '    probe_mark("desktop");\n    startup_diagnostics::init(startup_diagnostics::Mode::Desktop);')
runtime='console/src-tauri/src/backend/runtime.rs'
change(runtime,'return Ok((runtime, response));','crate::probe_mark("connected");\n                        return Ok((runtime, response));')
change('console/src-tauri/src/backend/daemon.rs','        let mut child = command.spawn()', '        crate::probe_mark("spawnBackend");\n        let mut child = command.spawn()')

# Use identical lightweight timestamp marks in both copies. Leave polling,
# plugin discovery, router loading, frontend modules and GC untouched.
change('src/qwenpaw/__init__.py', 'import time\n', r'''import time

def _ab_mark(key):
    directory = os.environ.get("QP_TRACE_DIR")
    if directory and os.getenv("GITHUB_ACTIONS") == "true":
        stamp = time.time_ns() // 1000000
        with open(os.path.join(directory, "backend.tsv"), "a", encoding="utf8") as f:
            f.write(f"{os.getpid()}\t{stamp}\t{key}\n")

_ab_mark("package")
''')
entry = 'src/qwenpaw/tauri/entry.py'
app = 'src/qwenpaw/app/_app.py'
for path, target, key in [
    (entry, '    from qwenpaw.app._app import app as fastapi_app', 'appImport'),
    (entry, '        instance.publish(port)', 'publish'),
    (app, '    app.state.startup_ready = asyncio.Event()', 'lifespan'),
    (app, '            await prepare_startup_plugins(', 'phaseOne'),
    (app, '                app.state.startup_ready.set()', 'agents'),
    (app, '                app.state.market_ready.set()', 'earlyMarket'),
]:
    space = target[:len(target) - len(target.lstrip())]
    change(path, '\n' + target,
           f'\n{space}from qwenpaw import _ab_mark\n{space}_ab_mark("{key}")\n' + target)
change(app, '\n            app.state.market_ready.set()\n            app.state.pawapp_scan_pending = False', '''
            from qwenpaw import _ab_mark
            _ab_mark("pluginsDone")
            if not app.state.market_ready.is_set():
                _ab_mark("market")
            app.state.market_ready.set()
            app.state.pawapp_scan_pending = False''')
change(app, '                _ab_mark("earlyMarket")', '                _ab_mark("earlyMarket")\n                _ab_mark("market")')
