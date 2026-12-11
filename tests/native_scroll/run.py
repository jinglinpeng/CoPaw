"""Exercise the scroll regression with native input on macOS WKWebView."""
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
import pyautogui as keys
import Quartz

repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo / "tests/integration"))
from test_chat_scroll_acceptance import PROMPT, SEED, StagedModel, MOCK_LLM_PROVIDER_ID

temp = Path(tempfile.mkdtemp(prefix="native-scroll-"))
work = temp / "work"
evidence = Path(__file__).parent / "evidence"
evidence.mkdir(exist_ok=True)
shared = work / "runtime/shared/runtime.json"
state, action = {}, {}
stage = "starting"
last_size = None


class Observer(BaseHTTPRequestHandler):
    def do_POST(self):
        global state, last_size
        if self.path != "/__scroll_acceptance":
            self.send_error(404)
            return
        state = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        size = state.get("height")
        if size is not None and size != last_size and state.get("anchor"):
            last_size = size
            print("NATIVE UPDATE", size, state.get("top"), state.get("offset"),
                  state.get("liveText", "")[:300], flush=True)
        body = json.dumps(action).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def wait(label, condition, timeout=65):
    global stage
    stage = label
    print("WAIT", label, flush=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := condition():
            return result
        time.sleep(.2)
    raise AssertionError(label)


def serve(stack, handler):
    server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    return server, f"http://127.0.0.1:{server.server_port}"


def launch(stack, args, cwd, env, log):
    output = stack.enter_context((evidence / log).open("w", encoding="utf-8"))
    proc = subprocess.Popen(args, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT)
    stack.callback(lambda: proc.terminate() if proc.poll() is None else None)
    return proc


def native_port():
    try:
        port = json.loads(shared.read_text())["port"]
        if httpx.get(f"http://127.0.0.1:{port}/api/version", timeout=1).is_success:
            return port
    except (OSError, ValueError, KeyError, httpx.HTTPError):
        pass


def configure(port, model):
    def api(method, path, body):
        response = httpx.request(method, f"http://127.0.0.1:{port}/api{path}", json=body, timeout=20)
        response.raise_for_status()

    provider = MOCK_LLM_PROVIDER_ID
    api("POST", "/models/custom-providers", {
        "id": provider, "name": "Scroll acceptance", "default_base_url": model,
        "chat_model": "OpenAIChatModel", "models": [{"id": "mock-model", "name": "Mock Model"}],
    })
    api("PUT", f"/models/{provider}/config", {
        "api_key": "local-test-only", "base_url": model, "auto_discover": False,
    })
    api("PUT", "/models/active", {
        "provider_id": provider, "model": "mock-model", "scope": "global",
    })
    (work / "workspaces/default/BOOTSTRAP.md").unlink(missing_ok=True)


def command(op, **payload):
    global action
    action = {"action": op, "from": state["id"], "serial": time.monotonic(), **payload}


def coordinate(pid, point):
    x, y = state[point]
    width, height = state["view"]
    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID,
    )
    bounds = next(window["kCGWindowBounds"] for window in windows
                  if window["kCGWindowOwnerPID"] == pid and window["kCGWindowLayer"] == 0
                  and window["kCGWindowBounds"]["Width"] > 300)
    return (round(bounds["X"] + x * bounds["Width"] / width),
            round(bounds["Y"] + bounds["Height"] - height + y))


def send(text):
    command("focus-editor")
    wait("native editor focused", lambda: state.get("editorFocused"))
    keys.write(text, .035)
    wait("typed text appears in native editor", lambda: text in (state.get("editorText") or ""))
    keys.press("enter")


def main():
    with ExitStack() as stack:
        _, observer = serve(stack, Observer)
        llm, model = serve(stack, StagedModel)
        llm.grow = threading.Event()
        llm.add_tool = threading.Event()
        llm.tool_result_seen = threading.Event()
        llm.follow = threading.Event()
        llm.complete = threading.Event()
        stack.callback(lambda: [gate.set() for gate in (llm.grow, llm.add_tool, llm.follow, llm.complete)])
        env = {
            **os.environ, "PROBE_ORIGIN": observer, "QWENPAW_WORKING_DIR": str(work),
            "QWENPAW_SECRET_DIR": str(temp / "secrets"), "QWENPAW_AUTH_ENABLED": "false",
            "QWENPAW_DEPENDENCY_STATE_DIR": str(temp / "deps"), "UV_NO_SYNC": "1",
            "QWENPAW_LLM_STREAM_IDLE_TIMEOUT": "110",
        }
        vite = launch(stack, ["node", str(Path(__file__).with_name("serve.mjs").resolve())],
                      repo / "console", env, "vite.log")

        def frontend_ready():
            assert vite.poll() is None, "Vite exited"
            try:
                return httpx.get("http://localhost:5173/tauri.html", timeout=2).is_success
            except httpx.HTTPError:
                return False

        wait("desktop frontend", frontend_ready)
        debug = repo / "console/src-tauri/target/debug"
        app = launch(stack, [str(debug / "qwenpaw-desktop")], repo, env, "desktop.log")
        port = wait("native backend ready", native_port, 150)
        configure(port, model + "/v1")
        wait("WKWebView receives native runtime state", lambda: state.get("phase") == "ready" and state.get("port") == port, 140)
        ua = state["ua"]
        assert "AppleWebKit/" in ua and "Chrome/" not in ua, ua
        initial = state["id"]
        command("open-chat")
        wait("real native chat editor", lambda: state.get("id") != initial and state.get("editor") and "Mock Model" in state.get("body", ""))
        subprocess.run(["open", "-a", str(debug / "dev-bundle/QwenPaw Desktop.app")], check=True)
        time.sleep(1)
        send(SEED)
        wait("history seeded", lambda: state.get("seed") and "/chat/" in state.get("path", ""))
        time.sleep(1)
        send(PROMPT)
        wait("model begins streaming with scroller at bottom", lambda: state.get("started") and abs(state.get("top", 999)) <= 1)
        point = coordinate(app.pid, "scrollerPoint")
        keys.moveTo(*point)
        event = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitPixel, 1, 720)
        Quartz.CGEventSetLocation(event, point)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        wait("trusted macOS scroll moves viewport up", lambda: state.get("top", 0) < -400 and state.get("candidate")
             and any(e["trusted"] and e["type"] == "wheel" for e in state.get("events", [])), 18)
        time.sleep(.65)
        marker = state["candidate"]
        command("remember-anchor", marker=marker)
        initial = wait("old paragraph anchor measured", lambda: state if state.get("anchor") == marker and state.get("offset") is not None else None)
        print("ANCHOR", marker, initial["offset"], initial["top"], flush=True)

        llm.grow.set()
        wait("all text deltas reach the native transcript", lambda: state.get("grown"), 30)
        time.sleep(.5)
        grown = state
        # WKWebView can defer layout for the offscreen reply while its text
        # accumulates. Verify the output itself and the visible reading anchor.
        assert "Growing paragraph 18." in grown["liveText"], grown
        llm.add_tool.set()
        wait("tool result and following text render", lambda: state.get("tool") and state.get("continued"), 30)
        assert llm.tool_result_seen.is_set()
        time.sleep(.5)
        tool = state
        measurements = {}
        for label, measured in (("text growth", grown), ("tool result", tool)):
            offset = measured["offset"]
            measurements[label] = None if offset is None else round(offset - initial["offset"], 3)
            print("READING POSITION", label, measurements[label], "px, scrollTop", measured["top"], flush=True)
        keys.screenshot().save(evidence / "reading-old-message.png")

        wait("return-to-latest button visible", lambda: state.get("latestPoint"))
        keys.click(*coordinate(app.pid, "latestPoint"))
        wait("trusted click takes the native scroller to the live bottom", lambda: abs(state.get("top", 999)) <= 1
             and any(e["trusted"] and e["type"] == "latest" for e in state.get("events", [])), 18)
        llm.follow.set()
        wait("new streamed content remains in view at the bottom", lambda: state.get("liveVisible") and abs(state.get("top", 999)) <= 1)
        assert not llm.complete.is_set()
        keys.screenshot().save(evidence / "following-live.png")
        llm.complete.set()
        assert state["id"] == initial["id"] and state["path"] == initial["path"]
        proof = {
            "webview": ua, "driftPx": measurements, "streamingScrollTop": state["top"],
            "scrollHeight": [initial["height"], grown["height"], tool["height"], state["height"]],
            "input": state["events"],
        }
        (evidence / "result.json").write_text(json.dumps(proof, indent=2), encoding="utf-8")
        assert all(value is not None and abs(value) <= 6 for value in measurements.values()), proof
        print("NATIVE PASS", json.dumps(proof), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("FAILED", stage, state, flush=True)
        try:
            keys.screenshot().save(evidence / "failure.png")
        except Exception:
            pass
        for log in (evidence / "desktop.log", evidence / "vite.log", shared.parent / "launcher.log"):
            if log.exists():
                print(log.name, log.read_text(encoding="utf-8", errors="replace")[-3500:], flush=True)
        raise
