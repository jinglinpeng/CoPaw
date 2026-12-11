"""Exercise the shared backend with two real Windows desktop windows."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

import httpx
import psutil
import pyautogui as keys
import win32con
import win32gui
import win32process

repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo / 'tests/integration'))
from helpers import MockLLMHandler, MOCK_LLM_PROVIDER_ID

temp = Path(tempfile.mkdtemp(prefix='qwenpaw-multi-window-'))
work = temp / 'work'
evidence = Path(__file__).parent / 'evidence'
evidence.mkdir(exist_ok=True)
reports, commands, messages = {}, {}, []
stage = 'setup'
first = 'Keep this Windows conversation'
followup = 'Continue after closing the second window'
first_reply = 'The original conversation is ready.'
second_reply = 'The original conversation still works.'
keys.PAUSE = .15


class Model(MockLLMHandler):
    def _read_body(self):
        body = super()._read_body()
        turns = [str(m['content']) for m in body.get('messages', []) if m['role'] == 'user']
        messages.append(turns)
        self.server.response_text = second_reply if turns and followup in turns[-1] else first_reply
        return body


class Observer(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != '/__multi_window_acceptance':
            self.send_error(404)
            return
        report = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        report['observed'] = time.monotonic()
        doc = report['id']
        reports[doc] = report
        body = json.dumps(commands.get(doc)).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def serve(stack, handler):
    server = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), handler))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    return f'http://127.0.0.1:{server.server_port}'


def wait(label, predicate, timeout=60):
    global stage
    stage = label
    print('WAIT', label, flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(.3)
    raise AssertionError(label)


def launch(stack, args, cwd, env, label):
    log = stack.enter_context((evidence / f'{label}.log').open('w', encoding='utf-8'))
    process = subprocess.Popen(args, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT)
    stack.callback(lambda: process.terminate() if process.poll() is None else None)
    return process


def request(method, path, **kwargs):
    response = httpx.request(method, origin + '/api' + path, timeout=12, **kwargs)
    response.raise_for_status()
    return response.json()


def runtime():
    try:
        record = json.loads((work / 'runtime/shared/runtime.json').read_text())
        if httpx.get(f'http://127.0.0.1:{record["port"]}/api/version', timeout=1).is_success:
            return record
    except (OSError, ValueError, KeyError, httpx.HTTPError):
        return None


def backend_pid(port):
    return next((c.pid for c in psutil.net_connections(kind='tcp')
                 if c.status == psutil.CONN_LISTEN and c.laddr.port == port and c.pid), None)


def registered_clients(record):
    try:
        return request('GET', '/runtime/clients', headers={
            'X-QwenPaw-Control-Token': record['token'],
        })['other_clients']
    except httpx.HTTPError:
        return -1


def configure(model):
    provider = MOCK_LLM_PROVIDER_ID
    request('POST', '/models/custom-providers', json={
        'id': provider, 'name': 'Window test model', 'default_base_url': model,
        'chat_model': 'OpenAIChatModel', 'models': [{'id': 'mock-model', 'name': 'Mock Model'}],
    })
    request('PUT', f'/models/{provider}/config', json={
        'api_key': 'runner-only', 'base_url': model, 'auto_discover': False,
    })
    request('PUT', '/models/active', json={
        'provider_id': provider, 'model': 'mock-model', 'scope': 'global',
    })
    (work / 'workspaces/default/BOOTSTRAP.md').unlink(missing_ok=True)


def window(pid):
    handles = []

    def collect(handle, _):
        if (win32gui.GetWindowText(handle) == 'QwenPaw Desktop'
                and win32process.GetWindowThreadProcessId(handle)[1] == pid):
            handles.append(handle)

    win32gui.EnumWindows(collect, None)
    return handles[0] if handles else None


def foreground(handle, top=True):
    win32gui.ShowWindow(handle, win32con.SW_MAXIMIZE)
    win32gui.SetWindowPos(
        handle, win32con.HWND_TOPMOST if top else win32con.HWND_NOTOPMOST, 0, 0, 0, 0,
        win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW,
    )
    time.sleep(1)


def click(handle, doc, point):
    report = reports[doc]
    x, y = report[point]
    w, h = report['view']
    cw, ch = win32gui.GetClientRect(handle)[2:]
    position = win32gui.ClientToScreen(handle, (round(x * cw / w), round(y * ch / h)))
    hit = win32gui.WindowFromPoint(position)
    assert win32gui.GetAncestor(hit, 2) == handle, (point, position, win32gui.GetClassName(hit))
    keys.click(*position)


def send(handle, doc, message):
    click(handle, doc, 'editorPoint')
    wait('native chat editor focused', lambda: reports[doc]['editorFocused'], 15)
    keys.write(message, .04)
    wait('message appears in native editor', lambda: message in (reports[doc].get('editorText') or ''), 15)
    keys.press('enter')


def main():
    global origin
    with ExitStack() as stack:
        observer = serve(stack, Observer)
        model = serve(stack, Model)
        env = {
            **os.environ, 'PROBE_ORIGIN': observer, 'QWENPAW_WORKING_DIR': str(work),
            'QWENPAW_SECRET_DIR': str(temp / 'secrets'), 'QWENPAW_AUTH_ENABLED': 'false',
            'QWENPAW_DEPENDENCY_STATE_DIR': str(temp / 'deps'), 'UV_NO_SYNC': '1',
        }
        vite = launch(stack, ['node', str(Path(__file__).with_name('serve.mjs').resolve())],
                      repo / 'console', env, 'vite')

        def vite_ready():
            assert vite.poll() is None, 'Vite quit before startup'
            try:
                return httpx.get('http://localhost:5173/tauri.html', timeout=2).is_success
            except httpx.HTTPError:
                return False

        wait('Tauri frontend ready', vite_ready)
        exe = repo / 'console/src-tauri/target/debug/qwenpaw-desktop.exe'
        a = launch(stack, [str(exe)], repo, env, 'window-a')
        record = wait('A starts shared backend', runtime, 180)
        port = record['port']
        origin = f'http://127.0.0.1:{port}'
        pid = wait('read original backend listening PID', lambda: backend_pid(port))
        start_time = psutil.Process(pid).create_time()

        def assert_same_backend():
            actual = runtime()
            assert actual and (actual['instance'], actual['port']) == (record['instance'], port)
            assert backend_pid(port) == pid and psutil.Process(pid).create_time() == start_time

        configure(model + '/v1')
        bootstrap = wait('A is attached in WebView2', lambda: next((
            doc for doc, report in reports.copy().items()
            if report['port'] == port and report['phase'] == 'ready' and 'Edg/' in report['ua']
        ), None), 150)
        commands[bootstrap] = 'open-chat'
        doc_a = wait('A displays the configured chat model', lambda: next((
            doc for doc, report in reports.copy().items()
            if doc != bootstrap and report['modelPoint'] and report['editorPoint'] and 'Mock Model' in report['body']
        ), None), 150)
        hwnd_a = wait('A native window exists', lambda: window(a.pid))
        foreground(hwnd_a)
        send(hwnd_a, doc_a, first)
        chat = wait('first response appears in saved conversation', lambda:
                    reports[doc_a]['path'] if '/chat/' in reports[doc_a]['path']
                    and first_reply in reports[doc_a]['body'] else None)
        chat_id = chat.split('/')[-1]
        wait('conversation is in chat history', lambda: any(
            row['id'] == chat_id for row in request('GET', '/chats')))
        wait('one desktop client registered', lambda: registered_clients(record) == 1)
        win32gui.PostMessage(hwnd_a, win32con.WM_CLOSE, 0, 0)
        wait('A shows Run in background', lambda: reports[doc_a]['backgroundPoint'])
        click(hwnd_a, doc_a, 'backgroundPoint')
        wait('A hidden to tray, process still alive', lambda: not win32gui.IsWindowVisible(hwnd_a) and a.poll() is None)

        before_b = set(reports)
        b = launch(stack, [str(exe)], repo, env, 'window-b')
        hwnd_b = wait('second launch opens a separate native window', lambda: window(b.pid), 120)
        assert b.pid != a.pid and hwnd_b != hwnd_a
        wait('A and B registered with same backend', lambda: registered_clients(record) == 2, 120)
        boot_b = wait('B WebView2 attaches to the original port', lambda: next((
            doc for doc, report in reports.copy().items()
            if doc not in before_b and report['port'] == port
            and report['phase'] == 'ready' and 'Edg/' in report['ua']
        ), None))
        commands[boot_b] = 'open-chat'
        doc_b = wait('B also loads its native chat workbench', lambda: next((
            doc for doc, report in reports.copy().items()
            if doc not in before_b and doc != boot_b and report['port'] == port
            and report['phase'] == 'ready' and report['editorPoint'] and 'Mock Model' in report['body']
        ), None), 90)
        assert_same_backend()
        print('SHARED', {'A': a.pid, 'B': b.pid, 'backendPid': pid, 'port': port}, flush=True)
        foreground(hwnd_b, top=False)
        # Route the native close request to B's HWND. With A still connected,
        # the title-bar close and tray Quit use the same exit path.
        win32gui.PostMessage(hwnd_b, win32con.WM_CLOSE, 0, 0)
        wait('B exits normally', lambda: b.poll() is not None, 45)
        assert b.returncode == 0, b.returncode
        wait('A is the only remaining backend client', lambda: registered_clients(record) == 1)
        assert_same_backend()
        assert a.poll() is None and not win32gui.IsWindowVisible(hwnd_a)

        foreground(hwnd_a)
        restored_at = time.monotonic()
        wait('restored A still shows its original chat and selected model', lambda:
             reports[doc_a]['observed'] > restored_at and reports[doc_a]['path'] == chat
             and first_reply in reports[doc_a]['body'] and 'Mock Model' in reports[doc_a]['body']
             and reports[doc_a]['modelPoint'])
        assert any(row['id'] == chat_id for row in request('GET', '/chats'))
        send(hwnd_a, doc_a, followup)
        wait('A renders the second reply in the same conversation', lambda:
             reports[doc_a]['path'] == chat and second_reply in reports[doc_a]['body']
             and first_reply in reports[doc_a]['body'])
        assert any(any(first in item for item in turn) and any(followup in item for item in turn)
                   for turn in messages), 'model did not receive both messages in one conversation'
        click(hwnd_a, doc_a, 'modelPoint')
        wait('A opens session model settings', lambda: reports[doc_a]['chooseModelPoint'], 15)
        click(hwnd_a, doc_a, 'chooseModelPoint')
        wait('A can still open the model list', lambda: reports[doc_a]['modelListVisible'], 20)
        assert_same_backend()
        proof = dict(a=a.pid, b=b.pid, backend=pid, port=port, backendInstance=record['instance'],
                     aDocument=doc_a, bDocument=doc_b, chat=chat, bExitCode=b.returncode,
                     bExitMethod='native window close', modelList=True, originalChat=True, secondReply=True)
        print('NATIVE PASS', json.dumps(proof), flush=True)
        (evidence / 'result.json').write_text(json.dumps(proof, indent=2), encoding='utf-8')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('FAILED', stage, list(reports.values())[-4:], flush=True)
        try:
            keys.screenshot().save(evidence / 'failure.png')
        except Exception:
            pass
        raise
