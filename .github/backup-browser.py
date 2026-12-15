"""Fork-only browser acceptance. No backup APIs are called directly."""
import contextlib, hashlib, json, os, re, shutil, socket, subprocess, sys, tempfile, threading, time, traceback, zipfile
from pathlib import Path
from http.server import ThreadingHTTPServer
import httpx
from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
repo = Path.cwd()
sys.path.insert(0, str(repo/"tests/integration"))
from helpers import MockLLMHandler, register_mock_provider

release = sys.argv[1]
root = Path(tempfile.mkdtemp(prefix="bkp-", dir=os.environ["RUNNER_TEMP"])).resolve()
proof = repo/"proof"/release
proof.mkdir(parents=True, exist_ok=True)
oldpy = str(repo/(".old-"+release)/("Scripts/python.exe" if os.name=="nt" else "bin/python"))
other = "parent" if release=="parent" else "official"
pys = {"fixed":sys.executable, "parent":sys.executable}
if other=="official": pys["official"]=oldpy
def digest_of(path):
    with path.open("rb") as f: return hashlib.file_digest(f,"sha256").hexdigest()
def large_workspace(profile,write=False):
    import random
    ws=root/profile/"work/workspaces/default"
    assert ws.is_dir(),ws
    rng=random.Random(4678)
    data=(b'{"note":"Sample workspace document to test a large backup"}\n'*200000)[:10*1024*1024]
    h=hashlib.sha256()
    for n in range(50):
        path=ws/f"document-{n}.bin"
        if write: path.write_bytes(rng.randbytes(6*1024*1024)+data)
        assert path.stat().st_size==16*1024*1024
        h.update(bytes.fromhex(digest_of(path)))
    report(f"{profile} 50 files totaling 800 MiB, SHA256 over all digests {h.hexdigest()}")
    return h.hexdigest()

model = ThreadingHTTPServer(("127.0.0.1",0),MockLLMHandler)
threading.Thread(target=model.serve_forever,daemon=True).start()
model_url = f"http://127.0.0.1:{model.server_port}/v1"
step_count = 0
def report(message):
    print("EVIDENCE",message,flush=True)
    with (proof/"results.txt").open("a",encoding="utf-8") as f: print(message,file=f)
def snapshot(page, label):
    global step_count
    step_count+=1
    page.screenshot(path=str(proof/f"{step_count:02}-{label}.png"),timeout=12000)
def request(verb,path,**kw):
    resp=httpx.request(verb,base+path,trust_env=False,timeout=kw.pop('timeout',60),**kw)
    if resp.is_error: print(verb,path,resp.status_code,resp.text[:300],flush=True)
    resp.raise_for_status()
    return resp
class API:
    api_request=staticmethod(request)
@contextlib.contextmanager
def server(version,profile):
    global base
    user=root/profile
    user.mkdir(exist_ok=True)
    env=os.environ.copy()
    env.update(PYTHONUTF8="1",QWENPAW_AUTH_ENABLED="false",QWENPAW_TELEMETRY_DISABLED="1",
               QWENPAW_WORKING_DIR=str(user/"work"),QWENPAW_SECRET_DIR=str(user/"secrets"),
               QWENPAW_BACKUP_DIR=str(user/"backups"),QWENPAW_DEPENDENCY_STATE_DIR=str(user/"deps"),
               HOME=str(user),USERPROFILE=str(user),PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    env.pop("PYTHONPATH",None)
    env.pop("QWENPAW_CONSOLE_STATIC_DIR",None)
    if version in ("fixed","parent"):
        src=repo/".before/src" if version=="parent" else repo/"src"
        env.update(PYTHONPATH=str(src),QWENPAW_CONSOLE_STATIC_DIR=str(repo/"console/dist"))
        check=subprocess.check_output([pys[version],"-c","import qwenpaw; print(qwenpaw.__file__)"],env=env,cwd=user,text=True).strip().splitlines()[-1]
        assert Path(check).resolve().is_relative_to(src.resolve()),check
        print("Source:",version,check)
    py=pys[version]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0)); port=sock.getsockname()[1]
    base=f"http://127.0.0.1:{port}"
    log=user/f"server-{port}.log"
    with log.open("wb") as out:
        proc=None
        try:
            if not (user/"work/config.json").exists():
                subprocess.run([py,"-m","qwenpaw","init","--defaults","--accept-security"],cwd=user,env=env,stdout=out,stderr=subprocess.STDOUT,timeout=240,check=True)
            proc=subprocess.Popen([py,"-m","qwenpaw","app","--host","127.0.0.1","--port",str(port)],
                    cwd=user,env=env,stdout=out,stderr=subprocess.STDOUT)
            end=time.monotonic()+150
            with httpx.Client(trust_env=False, timeout=8) as client:
                while time.monotonic()<end:
                    if proc.poll() is not None: raise RuntimeError("server exited")
                    try:
                        if client.get(base+"/api/agents").is_success and client.get(base+"/api/chats").is_success: break
                    except httpx.HTTPError: pass
                    time.sleep(1)
                else: raise RuntimeError("server not ready")
            print("READY",version,profile,flush=True)
            yield
        except BaseException:
            lines=log.read_text(encoding="utf-8",errors="replace").splitlines()
            print("App diagnostics:",'\n'.join(l[:350] for l in lines[-26:] if "secret" not in l.lower() and "key" not in l.lower()),flush=True)
            raise
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=25)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait()
@contextlib.contextmanager
def tab(browser,label):
    ctx=browser.new_context(locale='en-US',viewport={'width':1550,'height':980},accept_downloads=True)
    page=ctx.new_page()
    page.set_default_timeout(45000)
    page.add_init_script("localStorage.setItem('language','en');localStorage.setItem('qwenpaw.desktop-mode-hint.dismissed','1')")
    page.on('response',lambda r: print("HTTP",r.request.method,r.url.split('?')[0],r.status,flush=True) if '/api/backups' in r.url or r.status>=400 and '/api/' in r.url else None)
    page.on('pageerror',lambda err: print('UI error',str(err)[:220],flush=True))
    try: yield page
    except BaseException:
        with contextlib.suppress(Exception):
            print("UI state",label,page.url,page.locator('body').inner_text(timeout=2000)[-1700:],flush=True)
            snapshot(page,"failure-"+label)
        raise
    finally: ctx.close()
def go(page,path):
    page.goto(base+path,wait_until='domcontentloaded',timeout=90000)
def btn(target,pattern):
    return target.locator('button:visible').filter(has_text=re.compile(r'^\s*(?:'+pattern+r')\s*
def modal(page):
    return page.locator('[role="dialog"]:visible, [role="alertdialog"]:visible').last
def wait_history(page,question,answer):
    page.get_by_text(question).last.wait_for(timeout=60000)
    page.locator('[data-role=assistant], .qwenpaw-bubble-content, [class*="bubble-content"], p').filter(has_text=answer).last.wait_for(timeout=60000)
def capture(browser,version):
    name="Backup UI "+release+" "+version
    question="Please remember the library code Cedar "+version+" 4678"
    answer="The library code is Cedar "+version+" 4678"
    model.response_text=answer
    with server(version,"source-"+version),tab(browser,"source-"+version) as page:
        register_mock_provider(API(),model_url)
        go(page,"/chat")
        editor=page.locator('.qwenpaw-sender [role="textbox"][contenteditable="true"]:visible,textarea.qwenpaw-sender-input:visible, [contenteditable="true"][role="textbox"]:visible, textarea[placeholder]:visible').first
        editor.wait_for(timeout=75000)
        editor.click(); page.keyboard.insert_text(question); editor.press('Enter')
        wait_history(page,question,answer)
        page.wait_for_url(re.compile(r"/chat/[^/?#]+"), timeout=30000)
        route=page.url[len(base):]
        page.reload(wait_until="domcontentloaded")
        wait_history(page,question,answer)
        snapshot(page,"before-"+version)
        report(f"{version} saved real chat and re-opened it at {route}")
        files=large_workspace("source-"+version,True) if release=="parent" else None
        go(page,"/backups")
        btn(page,'Create Backup').click()
        dialog=modal(page)
        field=dialog.get_by_placeholder('Enter backup name')
        field.wait_for()
        page.wait_for_timeout(550)
        field.fill(name)
        start=time.monotonic()
        btn(dialog,"Create Backup|Confirm|OK").click()
        row=page.get_by_role("row").filter(has_text=name).first
        row.wait_for(timeout=300000)
        report(f"{version} UI creation until visible in backup list {time.monotonic()-start:.2f}s")
        snapshot(page,"created-"+version)
        btn(row,"Export").click()
        with page.expect_download(timeout=300000) as download:
            btn(modal(page),'Confirm Export|Export backup|Export|Confirm').click()
        path=root/(version+'.zip')
        download.value.save_as(str(path))
        digest=digest_of(path)
        with zipfile.ZipFile(path) as z:
            assert z.testzip() is None
            assert z.namelist().count("meta.json")==1
            meta=json.loads(z.read("meta.json"))
            if version=="official": assert meta["qwenpaw_version"]==release,meta["qwenpaw_version"]
            assert meta["signature"] and meta["agent_count"]>0 and all(meta["scope"].values()),meta['scope']
            assert any(x.startswith("data/workspaces/default/") for x in z.namelist())
            assert "data/config.json" in z.namelist()
            report(f"{version} in ZIP: legacy JSON sessions={sum('/sessions/' in n and n.endswith('.json') for n in z.namelist())}, SQLite transcripts={sum('/transcripts/' in n and n.endswith('.db') for n in z.namelist())}")
            report(f"Browser downloaded {version} v{meta['qwenpaw_version']} full backup, {path.stat().st_size} bytes, {len(z.namelist())} entries, SHA256={digest}")
        return name,path,digest,route,question,answer,files
def recover(browser,version,origin,package):
    name,path,digest,route,question,answer,files=package
    label=origin+"-to-"+version
    target="fresh-"+label
    with server(version,target),tab(browser,label) as page:
        assert not any(c.get('id') in route for c in request('GET','/api/chats').json() if c.get('id'))
        go(page,'/backups')
        with page.expect_file_chooser() as fc: btn(page,"Import").click()
        fc.value.set_files(str(path))
        modal(page).get_by_text(re.compile("Trust this backup",re.I)).first.wait_for(timeout=150000)
        snapshot(page,"foreign-trust-"+label)
        btn(modal(page),"Trust and import|Confirm|OK").click()
        row=page.get_by_role("row").filter(has_text=name).first
        row.wait_for(timeout=300000)
        btn(row,"Restore").click()
        btn(modal(page),"Skip backup|No, restore directly").click()
        confirm=page.get_by_text("I confirm that I want to restore this backup",exact=True).last
        confirm.click()
        page.wait_for_timeout(450)
        snapshot(page,"restore-"+label)
        with page.expect_response(lambda r:r.request.method=="POST" and "/api/backups/" in r.url and r.url.endswith("/restore"),timeout=180000) as response:
            btn(modal(page),"Restore selected data|Confirm|Restore|OK").click()
        r=response.value
        assert r.ok and r.json().get("ok"),(r.status,r.text()[:350])
        data=r.request.post_data_json
        assert data["mode"]=="full" and "default" in data["agent_ids"] and all(data[k] for k in ["include_agents","include_global_config","include_secrets","include_skill_pool"]),data
        report(label+" confirmed foreign trust, full restore via UI HTTP "+str(r.status))
        page.wait_for_timeout(1600)
        assert digest_of(path)==digest
    with server(version,target),tab(browser,"restart-"+label) as page:
        go(page,route)
        if version=="official":
            try:
                page.get_by_text(question).last.wait_for(timeout=25000)
            except BrowserTimeout:
                body=page.locator("body").inner_text()
                ws=root/target/"work/workspaces/default"
                db=list((ws/"transcripts").glob("*.db"))
                legacy=list((ws/"sessions").rglob("*.json"))
                with zipfile.ZipFile(path) as z:
                    saved=[n for n in z.namelist() if '/transcripts/' in n and n.endswith('.db')]
                report(f"DOWNGRADE {label} user text missing, title={answer in body}, DBs in archive={len(saved)}, restored DBs={len(db)}, JSON sessions={len(legacy)}")
                snapshot(page,"downgrade-"+label)
                assert question not in body and len(saved)==len(db)>0 and not legacy
                assert any(c.get('id') in route for c in request('GET','/api/chats').json() if c.get('id'))
                return "messages missing on downgrade"
        wait_history(page,question,answer)
        if files: assert large_workspace(target)==files
        snapshot(page,"restored-"+label)
        report("PASS "+label+": same user message and assistant reply visible after a clean server and browser restart")
        return "messages visible"
with sync_playwright() as pw:
    browser=pw.chromium.launch()
    try:
        a=capture(browser,other)
        b=capture(browser,"fixed")
        if other=="official": control=capture(browser,"parent")
        for version in pys:
            (root/("source-"+version)).rename(root/("offline-"+version))
        report("Original profiles offline. Only downloaded archives available for import")
        recover(browser,"fixed",other,a)
        if other=="official":
            before=recover(browser,"official","parent",control)
            after=recover(browser,"official","fixed",b)
            report(f"Downgrade to {release}: unmodified parent={before}, patch={after}")
            assert before==after
            if "missing" in after:
                print("::warning::Downgrade has no visible chat messages on both unmodified parent and patch. Upgrade passed.")
        else:
            recover(browser,other,"fixed",b)
    finally:
        browser.close()
        model.shutdown()
,re.I)).first
def modal(page):
    return page.locator('[role="dialog"]:visible, [role="alertdialog"]:visible').last
def wait_history(page,question,answer):
    page.get_by_text(question).last.wait_for(timeout=60000)
    page.locator('[data-role=assistant], .qwenpaw-bubble-content, [class*="bubble-content"], p').filter(has_text=answer).last.wait_for(timeout=60000)
def capture(browser,version):
    name="Backup UI "+release+" "+version
    question="Please remember the library code Cedar "+version+" 4678"
    answer="The library code is Cedar "+version+" 4678"
    model.response_text=answer
    with server(version,"source-"+version),tab(browser,"source-"+version) as page:
        register_mock_provider(API(),model_url)
        go(page,"/chat")
        editor=page.locator('.qwenpaw-sender [role="textbox"][contenteditable="true"]:visible,textarea.qwenpaw-sender-input:visible, [contenteditable="true"][role="textbox"]:visible, textarea[placeholder]:visible').first
        editor.wait_for(timeout=75000)
        editor.click(); page.keyboard.insert_text(question); editor.press('Enter')
        wait_history(page,question,answer)
        page.wait_for_url(re.compile(r"/chat/[^/?#]+"), timeout=30000)
        route=page.url[len(base):]
        page.reload(wait_until="domcontentloaded")
        wait_history(page,question,answer)
        snapshot(page,"before-"+version)
        report(f"{version} saved real chat and re-opened it at {route}")
        files=large_workspace("source-"+version,True) if release=="parent" else None
        go(page,"/backups")
        btn(page,'Create Backup').click()
        dialog=modal(page)
        field=dialog.get_by_placeholder('Enter backup name')
        field.wait_for()
        page.wait_for_timeout(550)
        field.fill(name)
        start=time.monotonic()
        btn(dialog,"Create Backup|Confirm|OK").click()
        row=page.get_by_role("row").filter(has_text=name).first
        row.wait_for(timeout=300000)
        report(f"{version} UI creation until visible in backup list {time.monotonic()-start:.2f}s")
        snapshot(page,"created-"+version)
        btn(row,"Export").click()
        with page.expect_download(timeout=300000) as download:
            btn(modal(page),'Confirm Export|Export backup|Export|Confirm').click()
        path=root/(version+'.zip')
        download.value.save_as(str(path))
        digest=digest_of(path)
        with zipfile.ZipFile(path) as z:
            assert z.testzip() is None
            assert z.namelist().count("meta.json")==1
            meta=json.loads(z.read("meta.json"))
            if version=="official": assert meta["qwenpaw_version"]==release,meta["qwenpaw_version"]
            assert meta["signature"] and meta["agent_count"]>0 and all(meta["scope"].values()),meta['scope']
            assert any(x.startswith("data/workspaces/default/") for x in z.namelist())
            assert "data/config.json" in z.namelist()
            report(f"{version} in ZIP: legacy JSON sessions={sum('/sessions/' in n and n.endswith('.json') for n in z.namelist())}, SQLite transcripts={sum('/transcripts/' in n and n.endswith('.db') for n in z.namelist())}")
            report(f"Browser downloaded {version} v{meta['qwenpaw_version']} full backup, {path.stat().st_size} bytes, {len(z.namelist())} entries, SHA256={digest}")
        return name,path,digest,route,question,answer,files
def recover(browser,version,origin,package):
    name,path,digest,route,question,answer,files=package
    label=origin+"-to-"+version
    target="fresh-"+label
    with server(version,target),tab(browser,label) as page:
        assert not any(c.get('id') in route for c in request('GET','/api/chats').json() if c.get('id'))
        go(page,'/backups')
        with page.expect_file_chooser() as fc: btn(page,"Import").click()
        fc.value.set_files(str(path))
        modal(page).get_by_text(re.compile("Trust this backup",re.I)).first.wait_for(timeout=150000)
        snapshot(page,"foreign-trust-"+label)
        btn(modal(page),"Trust and import|Confirm|OK").click()
        row=page.get_by_role("row").filter(has_text=name).first
        row.wait_for(timeout=300000)
        btn(row,"Restore").click()
        btn(modal(page),"Skip backup|No, restore directly").click()
        confirm=page.get_by_text("I confirm that I want to restore this backup",exact=True).last
        confirm.click()
        page.wait_for_timeout(450)
        snapshot(page,"restore-"+label)
        with page.expect_response(lambda r:r.request.method=="POST" and "/api/backups/" in r.url and r.url.endswith("/restore"),timeout=180000) as response:
            btn(modal(page),"Restore selected data|Confirm|Restore|OK").click()
        r=response.value
        assert r.ok and r.json().get("ok"),(r.status,r.text()[:350])
        data=r.request.post_data_json
        assert data["mode"]=="full" and "default" in data["agent_ids"] and all(data[k] for k in ["include_agents","include_global_config","include_secrets","include_skill_pool"]),data
        report(label+" confirmed foreign trust, full restore via UI HTTP "+str(r.status))
        page.wait_for_timeout(1600)
        assert digest_of(path)==digest
    with server(version,target),tab(browser,"restart-"+label) as page:
        go(page,route)
        if version=="official":
            try:
                page.get_by_text(question).last.wait_for(timeout=25000)
            except BrowserTimeout:
                body=page.locator("body").inner_text()
                ws=root/target/"work/workspaces/default"
                db=list((ws/"transcripts").glob("*.db"))
                legacy=list((ws/"sessions").rglob("*.json"))
                with zipfile.ZipFile(path) as z:
                    saved=[n for n in z.namelist() if '/transcripts/' in n and n.endswith('.db')]
                report(f"DOWNGRADE {label} user text missing, title={answer in body}, DBs in archive={len(saved)}, restored DBs={len(db)}, JSON sessions={len(legacy)}")
                snapshot(page,"downgrade-"+label)
                assert question not in body and len(saved)==len(db)>0 and not legacy
                assert any(c.get('id') in route for c in request('GET','/api/chats').json() if c.get('id'))
                return "messages missing on downgrade"
        wait_history(page,question,answer)
        if files: assert large_workspace(target)==files
        snapshot(page,"restored-"+label)
        report("PASS "+label+": same user message and assistant reply visible after a clean server and browser restart")
        return "messages visible"
with sync_playwright() as pw:
    browser=pw.chromium.launch()
    try:
        a=capture(browser,other)
        b=capture(browser,"fixed")
        if other=="official": control=capture(browser,"parent")
        for version in pys:
            (root/("source-"+version)).rename(root/("offline-"+version))
        report("Original profiles offline. Only downloaded archives available for import")
        recover(browser,"fixed",other,a)
        if other=="official":
            before=recover(browser,"official","parent",control)
            after=recover(browser,"official","fixed",b)
            report(f"Downgrade to {release}: unmodified parent={before}, patch={after}")
            assert before==after
            if "missing" in after:
                print("::warning::Downgrade has no visible chat messages on both unmodified parent and patch. Upgrade passed.")
        else:
            recover(browser,other,"fixed",b)
    finally:
        browser.close()
        model.shutdown()

