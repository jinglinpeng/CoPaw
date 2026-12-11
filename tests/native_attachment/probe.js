// Test-only observer inside the QwenPaw desktop window.
const endpoint = "/__attachment_acceptance";
const id = crypto.randomUUID();
const events = [];
const editorSelector = '.qwenpaw-sender [role="textbox"][contenteditable="true"],textarea.qwenpaw-sender-input';
const visible = (el) => el.getBoundingClientRect().width && el.getBoundingClientRect().height;
const find = selector => [...document.querySelectorAll(selector)].find(visible);
for (const evt of ['change', 'paste', 'click']) {
  window.addEventListener(evt, e => {
    const file = e.target?.type === 'file';
    const attach = e.target?.closest?.('[data-composer-tool="attach"]');
    if (file || attach || evt === 'paste') {
      events.push({evt, trusted:e.isTrusted, file, attach:!!attach,
        names:file?[...e.target.files].map(f=>f.name):[],
        formats:Array.from(e.clipboardData?.types??[]),files:e.clipboardData?.files.length,types:evt==='paste'?[...e.clipboardData.items].map(v=>v.type):[]});
    }
  }, true);
}
let last = '', host, lastImage, imageProof, currentAction='';
async function tick() {
  try {
    if (host?.phase !== 'ready') host = await window.__TAURI_INTERNALS__?.invoke('agent_host_state');
    const editor = find(editorSelector), attach = find('[data-composer-tool="attach"]');
    const geom=el=>{if(!el)return null;const r=el.getBoundingClientRect();let x=r.x+r.width/2,y=r.y+r.height/2;return [x,y,document.elementFromPoint(x,y)?.outerHTML.slice(0,100)]};
    const report = {view:[innerWidth,innerHeight,devicePixelRatio],attachPoint:geom(attach),editorPoint:geom(editor),doc:id, ua:navigator.userAgent, port:host?.port, phase:host?.phase,
      path:location.pathname, url:location.origin, editor:!!editor, attach:!!attach,
      attachFocused:!!attach && document.activeElement===attach, editorFocused:!!editor && (document.activeElement===editor||editor.contains(document.activeElement)),
      body:document.body.innerText.slice(-390), events:events.slice(-8), imageProof};
    const data=await (await fetch(endpoint,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(report)})).json();
    if(data.action==='reload' && data.from===id) {location.reload();return;}
    if(data.action==='open-chat' && data.from===id) {if(location.pathname==='/chat') location.reload(); else location.assign('/chat');return;}
    if(data.action==='focus-attach' && attach && last !== data.serial) {attach.focus();last=data.serial;}
    if(data.action==='focus-editor' && editor && last !== data.serial) {editor.focus();last=data.serial;}
    if(data.action==='history') {
      const img = [...document.querySelectorAll('img[src*="/files/preview/"]')].find(el=>el.complete && el.naturalWidth===17 && el.naturalHeight===9);
      if(!img) {
        const eye=find('[role="img"][aria-label="eye"]');
        if(eye && last!==data.serial) { eye.click();last=data.serial; }
      }
      if(img && img.currentSrc !== lastImage){
        const r=await fetch(img.currentSrc);
        const hash=await crypto.subtle.digest('SHA-256',await r.arrayBuffer());
        imageProof={status:r.status,width:img.naturalWidth,height:img.naturalHeight,sha256:Array.from(new Uint8Array(hash),v=>v.toString(16).padStart(2,'0')).join('')};
        lastImage=img.currentSrc;
      }
    }
  } catch(e) {console.error('native test observer',String(e));}
  setTimeout(tick,400);
}
localStorage.setItem('qwenpaw.desktop-mode-hint.dismissed','1');
tick();
