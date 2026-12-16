"""Measure installed QwenPaw Linux Tauri windows on an isolated Actions runner."""
import base64
from contextlib import contextmanager, suppress
import fcntl
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import statistics
import subprocess
import sys
import threading
import time

import httpx

sys.path.insert(0, str(Path.cwd()))
from tests.integration.helpers import MockLLMHandler, register_mock_provider

ROOT = Path(os.environ['RUNNER_TEMP']) / 'desktop'
HOME = ROOT / 'profile'
WORK = HOME / '.qwenpaw'
RUNTIME = WORK / 'runtime/shared/runtime.json'
OUT = Path.cwd() / 'results-ab'
OUT.mkdir(exist_ok=True)
TRIALS = int(os.environ.get('PAIRS', '8'))
PROMPT = 'Hi DesktopPing'
URL = 'http://127.0.0.1:9515'
ENV = {
    **os.environ,
    'HOME': str(HOME),
    'XDG_DATA_HOME': str(HOME / '.local/share'),
    'XDG_CONFIG_HOME': str(HOME / '.config'),
    'XDG_CACHE_HOME': str(HOME / '.cache'),
    'QWENPAW_WORKING_DIR': str(WORK),
    'QWENPAW_SECRET_DIR': str(HOME / '.qwenpaw.secret'),
    'QWENPAW_DEPENDENCY_STATE_DIR': str(HOME / 'dependency'),
    'QWENPAW_BACKUP_DIR': str(HOME / 'backup'),
    'QWENPAW_TELEMETRY_DISABLED': 'true',
    'QWENPAW_AUTH_ENABLED': 'false',
    'TAURI_WEBVIEW_AUTOMATION': 'true',
    'WEBKIT_DISABLE_COMPOSITING_MODE': '1',
    'WEBKIT_DISABLE_DMABUF_RENDERER': '1',
    'NO_PROXY': 'localhost,127.0.0.1',
}
def ms():
    return time.time_ns() // 1000000

class Model(MockLLMHandler):
    def _read_body(self):
        now = ms()
        body = super()._read_body()
        msgs = json.dumps(body.get('messages', []))
        self.dialog = PROMPT in msgs and 'You generate short titles for chat sessions' not in msgs
        if self.dialog:
            self.server.requests.append(now)
        return body

    def _stream_text(self, text):
        super()._stream_text(self.server.reply if self.dialog else 'Desktop Test')

model = ThreadingHTTPServer(('127.0.0.1', 0), Model)
threading.Thread(target=model.serve_forever, daemon=True).start()

def runtime():
    return json.loads(RUNTIME.read_text())

def base():
    return 'http://127.0.0.1:' + str(runtime()['port'])

class Api:
    def api_request(self, method, path, **kwargs):
        r = httpx.request(method, base()+path, trust_env=False, **kwargs)
        r.raise_for_status()
        return r

def ensure_ready():
    for _ in range(200):
        try:
            if httpx.get(base()+'/api/healthz', trust_env=False).status_code == 200:
                return
        except (httpx.HTTPError, FileNotFoundError):
            pass
        time.sleep(0.2)
    raise RuntimeError('host not healthy')

def stop():
    for _ in range(60):
        r = httpx.post(base()+'/api/runtime/shutdown', trust_env=False,
                       headers={'X-QwenPaw-Control-Token': runtime()['token']})
        if r.status_code == 200:
            break
        assert r.status_code == 409, r.status_code
        time.sleep(0.25)
    else:
        raise RuntimeError('window did not detach')
    with RUNTIME.with_name('daemon.lock').open('r') as lock:
        for _ in range(600):
            if not RUNTIME.exists():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return
                except BlockingIOError:
                    pass
            time.sleep(.1)
    raise RuntimeError('host did not exit')

# Install once, on the first script execution inside the actual Tauri document.
# Mark the animation frame with visible assistant text, not the user bubble or a spinner.
SCRIPT = r"""
if (!window.__TAURI_INTERNALS__) return null;
if (window.__desktopMarks) return window.__desktopMarks;
const [prompt, response, send] = arguments;
const t = window.__desktopMarks = {attached: Date.now(), tours:0};
const visible = el => {
  if (!el || document.visibilityState === 'hidden') return false;
  const r = el.getBoundingClientRect(), css = getComputedStyle(el);
  if (!r.width || !r.height || r.top >= innerHeight || r.bottom <= 0 ||
      r.right <= 0 || r.left >= innerWidth || css.visibility !== 'visible') return false;
  for (let a=el; a; a=a.parentElement)
    if (getComputedStyle(a).opacity==='0') return false;
  return true;
};
const find = selector => Array.from(document.querySelectorAll(selector)).find(visible);
const host = () => window.__TAURI_INTERNALS__.invoke('agent_host_state').then(s => {
  if(s.phase==='ready'){t.ready=Date.now();t.port=s.port;}
  else setTimeout(host,50);
}, () => setTimeout(host,50));
host();
let lastTour = 0;
function inspect(){
  const tick = Date.now();
  if (t.send) {
    const bubble = Array.from(document.querySelectorAll('.qwenpaw-bubble.qwenpaw-bubble-start'))
      .find(el => visible(el) && el.innerText.includes(response));
    if (bubble) {t.reply=Date.now();return;}
  } else {
    const tour = find('button.qwenpaw-tour-next-btn');
    const input = find('.qwenpaw-sender [role="textbox"][contenteditable="true"], textarea.qwenpaw-sender-input');
    if (input && !t.input) t.input=tick;
    if(tour) {
      if(tick-lastTour>250 && t.tours<12) {lastTour=tick;t.tours++;tour.click();}
    } else if (input && t.ready) {
      if (!send) {t.configured=tick;return;}
      if (!t.filled && !input.disabled && tick>t.input) {
        if(find('.qwenpaw-bubble.qwenpaw-bubble-end')) {t.invalid='prior conversation';return;}
        input.focus();
        document.execCommand('insertText',false,prompt);
        if((input.value||input.innerText||'').trim()===prompt) t.filled=Date.now();
      } else if (t.filled){
        const btn = find('button.qwenpaw-sender-actions-btn.qwenpaw-btn-primary');
        if(btn && !btn.disabled && btn.getAttribute('aria-disabled')!=='true' && !btn.classList.contains('qwenpaw-btn-disabled')){
          t.send=Date.now(); btn.click();
        }
      }
    }
  }
  requestAnimationFrame(inspect);
}
requestAnimationFrame(inspect);
return t;
"""

def diagnostics():
    for f in [ROOT / 'driver.log', RUNTIME.with_name('launcher.log'), WORK / 'desktop.log']:
        if f.exists():
            lines = f.read_text(errors='replace').splitlines()
            print(f.name,'lines',len(lines))
            for line in lines[-14:]:
                if not any(k in line.lower() for k in ['token','secret','password','api_key','authorization','bearer']):
                    print(line[:180])


@contextmanager
def window(label, send=False, capture=False):
    print('Opening', label, flush=True)
    model.requests = []
    model.reply = 'DesktopAck' + secrets.token_hex(4)
    with (ROOT/'driver.log').open('w') as log, httpx.Client(base_url=URL, trust_env=False) as client:
        driver = subprocess.Popen(['WebKitWebDriver','--host=127.0.0.1','--port=9515'],
                                  env=ENV, stdout=log, stderr=log)
        session = ''
        def command(method, path, body=None, timeout=15):
            r = client.request(method, path, json=body, timeout=timeout)
            if r.status_code != 200:
                raise RuntimeError(f'{path}: {r.status_code} {r.text[:250]}')
            return r.json()['value']

        def js(code, args=None):
            return command('POST', session+'/execute/sync', {'script':code,'args':args or []})

        def screenshot():
            data = command('GET', session+'/screenshot')
            (OUT/(label+'.png')).write_bytes(base64.b64decode(data))

        marks = None
        try:
            for _ in range(100):
                assert driver.poll() is None, 'driver exited'
                try:
                    command('GET','/status', timeout=1)
                    break
                except (RuntimeError, httpx.HTTPError):
                    time.sleep(.05)
            else:
                raise RuntimeError('driver unavailable')
            caps = {'webkitgtk:browserOptions':{'binary':'/usr/bin/qwenpaw-desktop'}}
            started = ms()
            s = command('POST','/session',{'capabilities':{'alwaysMatch':caps}},timeout=180)
            session = '/session/'+s['sessionId']
            launched = ms()
            deadline = time.monotonic()+120
            last_error = None
            published = None
            while time.monotonic()<deadline:
                if not published and RUNTIME.exists():
                    published = RUNTIME.stat().st_mtime_ns // 1000000
                try:
                    marks = js(SCRIPT, [PROMPT,model.reply,send])
                except (RuntimeError, httpx.HTTPError) as e:
                    last_error = str(e)
                    time.sleep(.05)
                    continue
                if marks and marks.get('invalid'):
                    raise RuntimeError(marks['invalid'])
                if marks and marks.get('reply' if send else 'configured'):
                    break
                if marks and marks.get('input') and ms()-marks['input'] > 24000:
                    raise RuntimeError('input appeared but flow stalled')
                time.sleep(.05 if not marks else .1)
            else:
                raise RuntimeError(f'window did not become ready: {last_error}')
            assert marks['port'] == runtime()['port'], 'wrong backend'
            if send:
                assert len(model.requests)==1, model.requests
                marks['model'] = model.requests[0]
                assert started <= marks['input'] <= marks['send'] <= marks['model'] <= marks['reply'], marks
            row = {k:v-started for k,v in marks.items() if k not in ('port','tours')}
            row.update(driver=launched-started, tours=marks['tours'])
            if published and published >= started:
                row['published'] = published-started
            if send:
                row.update(sendReply=marks['reply']-marks['send'], sendModel=marks['model']-marks['send'],
                           render=marks['reply']-marks['model'], inputSend=marks['send']-marks['input'])
            if capture:
                screenshot()
            yield row
        except Exception:
            print('marks',marks,'dialog requests',len(model.requests))
            if session:
                with suppress(Exception):
                    print('view',js("return [document.visibilityState,document.body.innerText.slice(-650),Array.from(document.querySelectorAll('button')).slice(-5).map(b=>b.className)];"))
                    screenshot()
            diagnostics()
            raise
        finally:
            if session:
                with suppress(Exception):
                    js("setTimeout(()=>window.__TAURI_INTERNALS__.invoke('quit_app'),0); return true;")
                time.sleep(.4)
                with suppress(Exception):
                    command('DELETE', session, timeout=4)
            driver.terminate()
            try:
                driver.wait(5)
            except subprocess.TimeoutExpired:
                driver.kill()
                driver.wait()
            time.sleep(.25)

def activate(variant):
    assert not RUNTIME.exists(), 'previous process did not stop'
    link = ROOT/'next'
    link.symlink_to('/opt/qwen-'+variant, target_is_directory=True)
    os.replace(link,ROOT/'current')
    assert Path('/usr/bin/qwenpaw-desktop').resolve().is_relative_to('/opt/qwen-'+variant)
    if HOME.exists():
        shutil.rmtree(HOME)
    fixture = ROOT/('fixture-'+variant)
    if fixture.exists():
        shutil.copytree(fixture,HOME,symlinks=True)
    else:
        HOME.mkdir()
    assert not RUNTIME.exists()

def configure(variant):
    activate(variant)
    with window('init-'+variant):
        ensure_ready()
        register_mock_provider(Api(),f'http://127.0.0.1:{model.server_port}/v1')
        (WORK/'workspaces/default/BOOTSTRAP.md').unlink(missing_ok=True)
        time.sleep(.8)
    stop()
    shutil.copytree(HOME,ROOT/('fixture-'+variant),symlinks=True,
                    ignore=shutil.ignore_patterns('Singleton*','*.sock','*.socket'))

def trial(variant, pair, mode):
    label = f'{pair}-{mode}-{variant}'
    activate(variant)
    running = None
    if mode=='warm':
        with window('prime-'+label):
            ensure_ready()
            running = runtime()['instance']
        time.sleep(.75)
        assert runtime()['instance'] == running
    else:
        assert not RUNTIME.exists()
    with window(label,send=True,capture=pair==1) as row:
        assert (runtime()['instance']==running)==(mode=='warm')
        row.update(pair=pair,mode=mode,variant=variant)
        print('RESULT', json.dumps(row), flush=True)
        with (OUT/'measurements.jsonl').open('a') as f:
            print(json.dumps(row),file=f)
        time.sleep(.6)
    stop()
    return row

def summarize(rows):
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as out:
        print('### Linux Tauri · duration in ms · paired trials, excluding pair 0',file=out)
        print('|Mode|Metric|main median|merged median|median paired saving|pairs faster|',file=out)
        print('|---|---|---:|---:|---:|---:|',file=out)
        for mode in ('cold','warm'):
            for key in ('ready','input','send','model','reply','sendReply','sendModel','render'):
                a,b = [[r[key] for r in rows if r['mode']==mode and r['variant']==v] for v in variants]
                d = [x-y for x,y in zip(a,b)]
                print(mode,key,statistics.median(a),statistics.median(b),statistics.median(d),
                      f'{sum(x>0 for x in d)}/{len(d)}','',sep='|',file=out)
        print('\nTiming starts at WebKitWebDriver native session launch, with the driver already running. '
              'The packaged application loads its own window, starts or reconnects to its own agent host, '
              'and uses the test model on this runner. The end marker is a visible, unique assistant text '
              'in an animation frame. The ready marker samples host IPC at 50 ms, not a health probe.',file=out)

variants = ['main','merged']
for variant in variants:
    configure(variant)
rows = []
for pair in range(TRIALS+1):
    for mode in ('cold','warm'):
        for variant in (variants if (pair%2==1)==(mode=='cold') else variants[::-1]):
            row = trial(variant,pair,mode)
            if pair:
                rows.append(row)
summarize(rows)
