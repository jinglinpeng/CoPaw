"""Exercise the unmodified QwenPaw installer using only the real desktop WebView2."""
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import urlopen, Request
from urllib.error import HTTPError

import psutil
from playwright.sync_api import sync_playwright, Error
import win32gui
import win32process
import win32con

root = Path(tempfile.mkdtemp(prefix="agent-4182-"))
work = root / "data"
cfg = work / "config.json"
evidence = Path("evidence")
evidence.mkdir(exist_ok=True)
result = []
app = page = None
custom = "PA_hai"
debug = "http://127.0.0.1:9222"
labels = {}
responses = []


def wait(name, check, timeout=90):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            value = check()
            if value:
                return value
        except (OSError, ValueError, KeyError, Error) as ex:
            last = ex
        if page and not page.is_closed():
            try:
                page.wait_for_timeout(300)
                continue
            except Error:
                pass
        time.sleep(.3)
    raise RuntimeError(f"Timed out waiting for {name}: {last}")


def get(url, data=None, agent=None):
    headers = {"Content-Type": "application/json"}
    if agent:
        headers["X-Agent-Id"] = agent
    req = Request(url, data=json.dumps(data).encode() if data else None, headers=headers)
    with urlopen(req, timeout=40 if data else 2) as resp:
        return json.load(resp)


def desktop_window():
    out = []
    def visit(h, _):
        if win32process.GetWindowThreadProcessId(h)[1] == app.pid and win32gui.IsWindowVisible(h) and "QwenPaw" in win32gui.GetWindowText(h):
            out.append(h)
    win32gui.EnumWindows(visit, None)
    return out[0] if out else None


def read_config():
    return json.loads(cfg.read_text(encoding="utf-8-sig"))


def configure(agent):
    assert app.poll() == 0 and not backend.is_running()
    config = read_config()
    assert agent in config["agents"]["profiles"]
    config["agents"]["active_agent"] = agent
    cfg.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    print("Changed only agents.active_agent while desktop and backend stopped:", agent)


def capture(resp):
    path = urlsplit(resp.url).path
    if not path.startswith("/api/") or resp.request.method != "GET":
        return
    agent = resp.request.headers.get("x-agent-id")
    if agent and resp.status == 200 and (path.startswith("/api/chats") or path.startswith("/api/models/active")):
        responses.append((path, agent, resp))


def launch(stage, profile="normal"):
    global app, page, hwnd, base, backend, browser, responses
    page = None
    responses = []
    env = dict(os.environ, QWENPAW_WORKING_DIR=str(work), QWENPAW_SECRET_DIR=str(root/"secret"),
               WEBVIEW2_USER_DATA_FOLDER=str(root/profile),
               WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS="--remote-debugging-port=9222")
    (root/profile).mkdir(exist_ok=True)
    app = subprocess.Popen([os.environ["DESKTOP_EXE"]], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("Launch", stage, "profile", profile, "pid", app.pid)
    wait("native CDP", lambda: get(debug+"/json/version"))
    browser = pw.chromium.connect_over_cdp(debug, timeout=30000)
    context = browser.contexts[0]
    context.on("response", capture)
    page = wait("packaged WebView2", lambda: next((p for p in context.pages if p.evaluate("!!window.__TAURI_INTERNALS__")), None))
    page.set_default_timeout(18000)
    hwnd = wait("desktop window", desktop_window)
    win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
    ua = page.evaluate("navigator.userAgent")
    assert "Edg/" in ua, ua
    print("Native window", hwnd, "origin", page.evaluate("location.origin"), ua)
    def ready():
        h = page.evaluate("window.__TAURI_INTERNALS__.invoke('agent_host_state')")
        return h["port"] if h["phase"]=="ready" else None
    port = wait("Tauri backend ready", ready, 160)
    base = f"http://127.0.0.1:{port}/api"
    pid = wait("backend PID", lambda: next((c.pid for c in psutil.net_connections(kind="tcp") if c.status=="LISTEN" and c.laddr.port==port and c.pid), None))
    backend = psutil.Process(pid)
    print("Backend",pid,backend.name(),port,get(base+"/version"),"active_agent",read_config()["agents"].get("active_agent"))
    print("Page path",page.evaluate("location.pathname"))
    def selector():
        return page.locator('[class*="selectedAgentLabel"]:visible').count()
    def show_menu():
        if selector():
            return True
        expand=page.locator('button[aria-label="Expand sidebar"]:visible')
        if expand.count():
            expand.first.click(timeout=2000)
        return False
    wait("agent label", show_menu, 55)
    page.wait_for_timeout(1700)


def quit_desktop():
    global page
    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    button = page.locator('dialog[open] footer button').last
    button.wait_for(state="visible")
    print("Selected native window close action:",button.inner_text())
    try:
        button.click(timeout=15000)
    except Error:
        if app.poll() is None:
            app.wait(35)
    assert app.wait(70)==0
    page = None
    wait("backend exit", lambda: not backend.is_running(), 45)
    def cdp_down():
        try:
            get(debug+"/json/version")
        except OSError:
            return True
    wait("WebView2 closed",cdp_down,25)
    print("Fully quit",app.pid,backend.pid)
    time.sleep(1)


def label():
    return page.locator('[class*="selectedAgentLabel"]:visible').first.inner_text().strip()


def snapshot(stage):
    page.wait_for_timeout(1400)
    selected=label()
    stored=page.evaluate("""() => ({
      local: JSON.parse(localStorage.getItem('qwenpaw-agent-storage'))?.state?.selectedAgent,
      last: localStorage.getItem('qwenpaw-last-used-agent'),
      tab: JSON.parse(sessionStorage.getItem('qwenpaw-agent-storage'))?.state?.selectedAgent
    })""")
    row=dict(stage=stage,desktop=app.pid,backend=backend.pid,config=read_config()["agents"].get("active_agent"),
             label=selected,storage=stored,requests=sorted({(p,a) for p,a,_ in responses})[:14])
    row["markers"]= [a for a in ("default",custom) if "History4182-"+a in page.locator("body").inner_text()]
    result.append(row)
    print("SAMPLE",json.dumps(row,ensure_ascii=False))
    page.screenshot(path=str(evidence/f"{stage}.png"))
    (evidence/"result.json").write_text(json.dumps(result,indent=2),encoding="utf-8")
    return selected


def select(agent):
    print("Switch via UI to",agent)
    page.keyboard.press("Escape")
    page.locator('[class*="selectedAgentLabel"]:visible').first.click()
    opt=page.get_by_text("ID: "+agent, exact=True).first
    opt.wait_for(state="visible")
    responses.clear()
    opt.click()
    wait("selected "+agent,lambda: label()==labels[agent],20)
    page.wait_for_timeout(1500)


def setup():
    created=get(base+"/agents",{"id":custom,"name":custom,"language":"en"})
    assert created["id"]==custom,created.get("id")
    def both_ready():
        data=get(base+"/agents")["agents"]
        ids=[a["id"] for a in data if a.get("enabled") and a.get("startup_status") not in ("starting","pending")]
        return custom in ids and "default" in ids
    wait("two enabled agents",both_ready,100)
    for agent in ("default",custom):
        marker="History4182-"+agent
        get(base+"/chats",{"name":marker,"user_id":"default","session_id":"console:4182-"+agent,"channel":"console"},agent)
        assert marker in [c["name"] for c in get(base+"/chats",agent=agent)]
    print("Distinct chat markers created for both agents")


def test():
    print("OS",platform.platform())
    launch("setup")
    labels["default"]=snapshot("01_initial")
    labels[custom]=custom
    setup()
    quit_desktop()
    configure(custom)
    launch("config-only")
    current=snapshot("02_config_only")
    if current != custom:
        select(custom)
    snapshot("03_ui_custom")
    quit_desktop()
    configure("default")
    launch("reopen-custom")
    current=snapshot("04_reopen_custom")
    if current != labels["default"]:
        select("default")
    snapshot("05_ui_default")
    quit_desktop()
    launch("reopen-default")
    snapshot("06_reopen_default")
    quit_desktop()
    configure(custom)
    launch("fresh-webview","clean")
    snapshot("07_clean_profile")
    quit_desktop()
    for ix,agent in ((2,custom),(3,custom),(4,"default"),(5,"default")):
        row=result[ix]
        assert row["label"]==labels[agent],row
        assert any(a==agent and p.startswith("/api/chats") for p,a in row["requests"]) or row["markers"]==[agent],row
    print("PASS: UI selections survive full Windows desktop and backend shutdowns in both directions.")


with sync_playwright() as pw:
    try:
        test()
    except Exception:
        if page and not page.is_closed():
            try:
                print("Visible text",page.locator("body").inner_text(timeout=3500)[:950])
                print("Controls",page.evaluate("""() => Array.from(document.querySelectorAll('[role=combobox], [class*=AgentLabel], [aria-label]')).slice(0,28).map(x=>[x.getAttribute('class')?.slice(0,74),x.getAttribute('aria-label')])"""))
                page.screenshot(path=str(evidence/"error.png"),timeout=5000)
            except Error:
                pass
        raise
