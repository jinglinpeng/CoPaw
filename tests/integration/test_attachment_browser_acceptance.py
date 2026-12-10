"""Fork-only acceptance runner for PR 9189. Only the inference service is a test double."""
import base64
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from io import BytesIO
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

import httpx
from PIL import Image
from playwright.sync_api import sync_playwright, expect
from helpers import MockLLMHandler, MOCK_LLM_PROVIDER_ID, MOCK_LLM_RESPONSE


class CaptureModel(MockLLMHandler):
    def _read_body(self):
        body = super()._read_body()
        self.server.bodies.append(body)
        return body


def check(response):
    assert response.is_success, (response.status_code, response.text[:1200])
    return response.json()


def main_api(app, verb, path, **kw):
    return check(app.api_request(verb, "/api" + path, **kw))


def test_clipboard_to_model_and_reloaded_history(app_server, tmp_path):
    app = app_server
    repo = Path(__file__).resolve().parents[2]
    media = app.working_dir / "media #1 literal%20"
    media.mkdir(exist_ok=True)
    media_root = str(media)
    if os.name == "nt":
        media_root = "\\\\?\\" + media_root.removeprefix("\\\\?\\")
    main_api(app, "PUT", "/config/security/file-guard",
             json={"allow_preview_outside_workspace": False})
    cfg = main_api(app, "GET", "/config/channels/console")
    main_api(
        app, "PUT", "/config/channels/console", json={**cfg, "media_dir": media_root}
    )
    # The config watcher replaces the running channel asynchronously.
    for _ in range(30):
        probe = app.client.post(
            app.base_url + "/api/console/upload",
            files={"file": ("ready.txt", b"ready", "text/plain")},
        )
        if (
            probe.is_success
            and Path(probe.json()["url"]).parent == media
        ):
            break
        time.sleep(1)
    else:
        raise AssertionError(
            f"Console did not use configured media directory: {media_root}: {probe.text}"
        )

    with ExitStack() as stack:
        model = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), CaptureModel))
        model.bodies = []
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        stack.callback(model.shutdown)
        url = f"http://127.0.0.1:{model.server_port}/v1"
        pid = MOCK_LLM_PROVIDER_ID
        main_api(
            app,
            "POST",
            "/models/custom-providers",
            json={
                "id": pid,
                "name": "Attachment acceptance",
                "default_base_url": url,
                "chat_model": "OpenAIChatModel",
                "models": [
                    {
                        "id": "mock-model",
                        "name": "Mock Model",
                        "supports_image": True,
                        "supports_multimodal": True,
                    }
                ],
            },
        )
        main_api(
            app,
            "PUT",
            f"/models/{pid}/config",
            json={
                "api_key": "local-test-only",
                "base_url": url,
                "auto_discover": False,
            },
        )
        main_api(
            app,
            "PUT",
            "/models/active",
            json={"provider_id": pid, "model": "mock-model", "scope": "global"},
        )

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        node = """import {createServer} from 'vite';
        const v=await createServer({server:{host:'127.0.0.1',port:Number(process.env.ACCEPT_PORT),strictPort:true,proxy:{'/api':{target:process.env.ACCEPT_BACKEND}}}});await v.listen();"""
        log = stack.enter_context((tmp_path / "vite.log").open("w", encoding="utf-8"))
        proc = subprocess.Popen(
            ["node", "--input-type=module", "-e", node],
            cwd=repo / "console",
            env={
                **os.environ,
                "ACCEPT_PORT": str(port),
                "ACCEPT_BACKEND": app.base_url,
            },
            stdout=log,
            stderr=log,
        )

        def stop():
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

        stack.callback(stop)
        for _ in range(60):
            try:
                if httpx.get(origin + "/api/healthz", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            raise AssertionError((tmp_path / "vite.log").read_text()[-1400:])
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch()
        stack.callback(browser.close)
        context = browser.new_context(
            permissions=["clipboard-read", "clipboard-write"], locale="en-US"
        )
        page = context.new_page()
        page.set_default_timeout(60000)
        page.add_init_script(
            "localStorage.setItem('qwenpaw.desktop-mode-hint.dismissed','1')"
        )
        page.goto(origin + "/chat", wait_until="domcontentloaded")
        editor = page.locator(
            '.qwenpaw-sender [role="textbox"][contenteditable="true"]:visible,textarea.qwenpaw-sender-input:visible'
        ).first
        editor.wait_for()
        # Chromium can transcode a PNG when putting it onto the system clipboard.
        image = Image.new("RGB", (17, 9), (17, 131, 211))
        buf = BytesIO()
        image.save(buf, format="PNG")
        page.evaluate(
            """async b64=>{const image=await (await fetch('data:image/png;base64,'+b64)).blob();await navigator.clipboard.write([new ClipboardItem({'image/png':image})]);}""",
            base64.b64encode(buf.getvalue()).decode(),
        )
        editor.click()
        with page.expect_response(
            lambda r: r.request.method == "POST"
            and r.url.split("?")[0].endswith("/console/upload")
        ) as uploaded:
            page.keyboard.press("Control+v")
        res = uploaded.value
        assert res.ok, res.status
        source = res.json()["url"]
        print("UPLOAD", source, flush=True)
        assert Path(source).parent == media
        if os.name == "nt":
            assert not source.startswith("\\\\?\\")
        saved = Path(source).read_bytes()
        assert Image.open(BytesIO(saved)).convert("RGB").tobytes() == image.tobytes()
        editor.press("End")
        page.keyboard.insert_text("Describe the pasted test image")
        sent = []
        page.on(
            "request",
            lambda r: sent.append(r.post_data_json)
            if r.method == "POST" and r.url.split("?")[0].endswith("/console/chat")
            else None,
        )
        editor.press("Enter")
        expect(page.get_by_text(MOCK_LLM_RESPONSE, exact=True).first).to_be_visible(
            timeout=120000
        )
        assert any(
            p.get("image_url") == source
            for body in sent
            for m in body.get("input", [])
            for p in m.get("content", [])
        ), [r.get("input") for r in sent]
        contents = [
            p
            for request in model.bodies
            for m in request.get("messages", [])
            if m["role"] == "user" and isinstance(m.get("content"), list)
            for p in m["content"]
        ]
        urls = [p["image_url"]["url"] for p in contents if p.get("type") == "image_url"]
        assert any(
            u.startswith("data:image/png;base64,")
            and base64.b64decode(u.split(",", 1)[1]) == saved
            for u in urls
        ), f"model image count={len(urls)}, user text={[p.get('text','')[:350] for p in contents if p.get('type')=='text']}"
        print("MODEL received exact uploaded PNG bytes:", len(saved), flush=True)
        # Reopen the same persisted chat, observe an actual network image response.
        assert "/chat/" in page.url, page.url
        matches = []

        def preview(resp):
            if (
                "/files/preview/" in resp.url
                and resp.ok
                and "image/png" in resp.headers.get("content-type", "")
            ):
                matches.append(resp)

        page.on("response", preview)
        page.reload(wait_until="domcontentloaded")
        page.locator('img[src*="/files/preview/"]').first.wait_for(state="attached")
        pic = page.locator('img[src*="/files/preview/"]:visible').first
        if not pic.count():
            page.get_by_role("img", name="eye", exact=True).last.click()
        expect(pic).to_be_visible(timeout=60000)
        assert pic.evaluate(
            "img=>img.decode().then(()=>[img.naturalWidth,img.naturalHeight])"
        ) == [17, 9]
        assert any(r.body() == saved for r in matches)
        print(
            "RELOAD preview HTTP 200, image dimensions 17x9, bytes identical",
            flush=True,
        )

        if os.name == "posix" and source.startswith("/tmp/"):
            # A UNC file://tmp/<share>/... URI also names this actual file
            # on POSIX via //tmp/<share>/... . No patching of file reads.
            from uuid import uuid4

            alt = "\\\\?\\UNC\\" + source.lstrip("/").replace("/", "\\")
            model.bodies.clear()
            ident = str(uuid4())
            body = {
                "session_id": ident,
                "user_id": "attachment-unc",
                "channel": "console",
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Read this second image."},
                            {"type": "image", "image_url": alt},
                        ],
                    }
                ],
            }
            res = app.client.post(
                app.base_url + "/api/console/chat", json=body, timeout=90
            )
            assert res.status_code == 200 and MOCK_LLM_RESPONSE in res.text, res.text[
                -1500:
            ]
            parts = [
                p
                for request in model.bodies
                for m in request.get("messages", [])
                if m["role"] == "user" and isinstance(m.get("content"), list)
                for p in m["content"]
            ]
            urls = [
                p["image_url"]["url"] for p in parts if p.get("type") == "image_url"
            ]
            print(
                "UNC replay: user image blocks",
                len(urls),
                "matching upload",
                any(
                    u.startswith("data:image/png;base64,")
                    and base64.b64decode(u.split(",", 1)[1]) == saved
                    for u in urls
                ),
                flush=True,
            )
            assert any(
                u.startswith("data:image/png;base64,")
                and base64.b64decode(u.split(",", 1)[1]) == saved
                for u in urls
            ), str(parts)[:650]
