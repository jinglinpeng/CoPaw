"""Chromium acceptance of the scroll policy with a real app and a staged model."""
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time

import httpx
from playwright.sync_api import expect, sync_playwright

from helpers import MOCK_LLM_PROVIDER_ID, MockLLMHandler

SCROLLER = '[class*="chat-anywhere-message-list-bubble-scroll"]'
EDITOR = ('.qwenpaw-sender [role="textbox"][contenteditable="true"]:visible,'
          'textarea.qwenpaw-sender-input:visible')
SEED = "Seed the scroll test transcript"
PROMPT = "Verify reading position during this reply"
# Sub-line movement is distinct from losing the reading position.
OFFSET_TOLERANCE = 6


class StagedModel(MockLLMHandler):
    def _stream_completion(self):
        request = self._read_body()
        messages = request.get("messages", [])
        user = next((str(m["content"]) for m in reversed(messages) if m["role"] == "user"), "")
        if SEED in user:
            self._stream_text("\n\n".join(f"History paragraph {i:02d}." for i in range(1, 65)))
            return
        if PROMPT not in user:
            self._stream_text("Scroll test chat")
            return

        if any(message["role"] == "tool" for message in messages):
            self.server.tool_result_seen.set()
            self.start_stream()
            self.send_chunk({"role": "assistant", "content": "After the tool, the reply is continuing."})
            self.pause(self.server.follow)
            self.send_chunk({"content": "\n\n".join(
                [""] + [f"Live paragraph {i:02d}." for i in range(1, 17)]
            ) + "\n\nLive final marker."})
            self.pause(self.server.complete)
            self.finish_stream("stop")
            return

        tools = {tool["function"]["name"] for tool in request.get("tools", [])}
        assert "get_current_time" in tools, sorted(tools)
        self.start_stream()
        self.send_chunk({"role": "assistant", "content": "Streaming start marker."})
        self.pause(self.server.grow)
        for i in range(1, 19):
            self.send_chunk({"content": f"\n\nGrowing paragraph {i:02d}."})
            time.sleep(.11)
        self.send_chunk({"content": "\n\nFinal growth marker."})
        self.pause(self.server.add_tool)
        self.send_chunk({"tool_calls": [{
            "index": 0, "id": "call_scroll_check", "type": "function",
            "function": {"name": "get_current_time", "arguments": "{}"},
        }]})
        self.finish_stream("tool_calls")

    def pause(self, event):
        assert event.wait(timeout=50), "Browser did not advance the staged model"

    def start_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

    def send_chunk(self, delta, finish=None):
        data = {
            "id": "scroll-completion", "object": "chat.completion.chunk",
            "created": 1700000000, "model": "mock-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def finish_stream(self, reason):
        self.send_chunk({}, reason)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def request(app, method, path, **kwargs):
    result = app.api_request(method, "/api" + path, **kwargs)
    assert result.is_success, (result.status_code, result.text)
    return result.json()


def configure(app, model_url):
    provider = MOCK_LLM_PROVIDER_ID
    request(app, "POST", "/models/custom-providers", json={
        "id": provider, "name": "Scroll test model", "default_base_url": model_url,
        "chat_model": "OpenAIChatModel", "models": [{"id": "mock-model", "name": "Mock Model"}],
    })
    request(app, "PUT", f"/models/{provider}/config", json={
        "api_key": "local-only", "base_url": model_url, "auto_discover": False,
    })
    request(app, "PUT", "/models/active", json={
        "provider_id": provider, "model": "mock-model", "scope": "global",
    })
    (app.working_dir / "workspaces/default/BOOTSTRAP.md").unlink(missing_ok=True)


def start_frontend(stack, app, tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    script = """
        import {createServer} from 'vite';
        const server = await createServer({server: {
          host: '127.0.0.1', port: Number(process.env.SCROLL_PORT), strictPort: true,
          proxy: {'/api': {target: process.env.SCROLL_BACKEND}},
        }});
        await server.listen();
    """
    log_path = tmp_path / "vite.log"
    log = stack.enter_context(log_path.open("w", encoding="utf-8"))
    process = subprocess.Popen(
        ["node", "--input-type=module", "-e", script],
        cwd=Path(__file__).resolve().parents[2] / "console",
        env={**os.environ, "SCROLL_PORT": str(port), "SCROLL_BACKEND": app.base_url},
        stdout=log, stderr=subprocess.STDOUT,
    )

    def stop():
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    stack.callback(stop)
    for _ in range(120):
        assert process.poll() is None, log_path.read_text(encoding="utf-8")
        try:
            if httpx.get(origin + "/api/healthz", timeout=1).is_success:
                return origin
        except httpx.HTTPError:
            pass
        time.sleep(.25)
    raise AssertionError(log_path.read_text(encoding="utf-8"))


def send(editor, text):
    editor.fill(text)
    editor.press("Enter")


def measure(scroller, marker=None):
    return scroller.evaluate(
        """(el, marker) => {
          const box = el.getBoundingClientRect();
          const match = [...el.querySelectorAll("p")].find(p =>
            marker ? p.textContent.trim() === marker :
              /^History paragraph [0-9]{2}\\.$/.test(p.textContent.trim()) &&
              p.getBoundingClientRect().top >= box.top + 30 &&
              p.getBoundingClientRect().bottom <= box.top + 200);
          return {
            marker: match?.textContent.trim(), offset: match && match.getBoundingClientRect().top - box.top,
            top: el.scrollTop, height: el.scrollHeight, children: el.children.length,
          };
        }""",
        marker,
    )


def ensure_same_position(label, scroller, anchor):
    # Let ResizeObserver and the browser's layout settle before measuring.
    scroller.page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    position = measure(scroller, anchor["marker"])
    print(label, position, flush=True)
    return position


def test_scroll_during_real_streaming_turn(app_server, tmp_path):
    evidence = Path(os.environ.get("SCROLL_EVIDENCE", str(tmp_path)))
    with ExitStack() as stack:
        model = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), StagedModel))
        model.grow = threading.Event()
        model.add_tool = threading.Event()
        model.tool_result_seen = threading.Event()
        model.follow = threading.Event()
        model.complete = threading.Event()
        threading.Thread(target=model.serve_forever, daemon=True).start()
        stack.callback(model.shutdown)
        configure(app_server, f"http://127.0.0.1:{model.server_port}/v1")
        origin = start_frontend(stack, app_server, tmp_path)
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch()
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1366, "height": 760}, locale="en-US")
        page.set_default_timeout(25_000)
        expect.set_options(timeout=25_000)
        page.add_init_script(
            "localStorage.setItem('language','en');"
            "localStorage.setItem('qwenpaw.desktop-mode-hint.dismissed','1');"
        )

        try:
            page.goto(origin + "/chat", wait_until="domcontentloaded")
            editor = page.locator(EDITOR).first
            expect(editor).to_be_editable(timeout=60_000)
            send(editor, SEED)
            expect(page.get_by_text("History paragraph 64.", exact=True)).to_be_attached(timeout=90_000)
            expect(page).to_have_url(re.compile(r"/chat/[^/]+$"))
            stop = page.get_by_role("button", name="Stop generating")
            expect(stop).to_be_hidden()
            scroller = page.locator(SCROLLER)
            send(editor, PROMPT)
            expect(page.get_by_text("Streaming start marker.", exact=True)).to_be_attached(timeout=35_000)
            expect(scroller).to_have_js_property("scrollTop", 0)
            scroller.hover()
            page.mouse.wheel(0, -720)
            page.wait_for_function("el => el.scrollTop < -500", arg=scroller.element_handle())
            scroller.evaluate("""el => new Promise(resolve => {
              let previous = el.scrollTop, stable = 0;
              function frame() {
                const top = el.scrollTop;
                stable = top === previous ? stable + 1 : 0;
                previous = top;
                if (stable === 6) resolve(); else requestAnimationFrame(frame);
              }
              requestAnimationFrame(frame);
            })""")
            anchor = measure(scroller)
            print("ANCHOR", anchor, flush=True)
            assert anchor.get("marker"), anchor

            model.grow.set()
            expect(page.get_by_text("Final growth marker.", exact=True)).to_be_attached()
            grown = ensure_same_position("AFTER TEXT GROWTH", scroller, anchor)
            assert grown["height"] > anchor["height"] + 200, (anchor, grown)

            model.add_tool.set()
            # The expanded tool card can collapse after the tool returns.
            expect(page.get_by_text(re.compile(r"^Completed 1 steps?$"))).to_be_attached()
            expect(page.get_by_text("After the tool, the reply is continuing.", exact=True)).to_be_attached()
            assert model.tool_result_seen.is_set()
            after_tool = ensure_same_position("AFTER TOOL AND TOOL RESULT", scroller, anchor)
            # The renderer can insert the tool card inside the turn's bubble.
            assert after_tool["height"] > grown["height"], (grown, after_tool)

            latest = page.get_by_role("button", name="Scroll to bottom")
            expect(latest).to_be_visible()
            page.screenshot(path=evidence / "reading-old-message.png")
            latest.click()
            expect(scroller).to_have_js_property("scrollTop", 0)
            model.follow.set()
            final = page.get_by_text("Live final marker.", exact=True)
            expect(final).to_be_in_viewport()
            expect(scroller).to_have_js_property("scrollTop", 0)
            print("FOLLOW DURING STREAM", measure(scroller), flush=True)
            expect(latest).to_be_hidden()
            page.screenshot(path=evidence / "following-live.png")
            model.complete.set()
            expect(stop).to_be_hidden()
            for stage, position in (("text growth", grown), ("tool result", after_tool)):
                assert position.get("offset") is not None, (stage, anchor, position)
                drift = round(position["offset"] - anchor["offset"], 3)
                print("READING POSITION", stage, drift, "px", flush=True)
                assert abs(drift) <= OFFSET_TOLERANCE, (stage, anchor, position)
            print("PASS: reading position preserved and live follow resumes", flush=True)
        except Exception:
            page.screenshot(path=evidence / "failure.png")
            print("PAGE", page.url, page.locator("body").inner_text()[-1200:], flush=True)
            print("APP LOG", app_server.logs_tail()[-5000:], flush=True)
            raise
        finally:
            for gate in (model.grow, model.add_tool, model.follow, model.complete):
                gate.set()
