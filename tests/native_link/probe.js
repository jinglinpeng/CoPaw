// Observe the real app and locate controls. Link activation and text input come from the OS.
const id = crypto.randomUUID();
const events = [];
let last = 0;
let host;
const editorSelector = '.qwenpaw-sender [role="textbox"][contenteditable="true"],textarea.qwenpaw-sender-input';
const visible = el => el && el.getBoundingClientRect().width && el.getBoundingClientRect().height;
const find = selector => [...document.querySelectorAll(selector)].find(visible);
const center = el => {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return [r.x + r.width / 2, r.y + r.height / 2];
};
window.addEventListener('click', e => {
  const a = e.target?.closest?.('a[href]');
  if (a) events.push({href:a.href, trusted:e.isTrusted, detail:e.detail});
}, true);
localStorage.setItem('qwenpaw.desktop-mode-hint.dismissed','1');
async function tick() {
  try {
    if (host?.phase !== 'ready') host = await window.__TAURI_INTERNALS__?.invoke('agent_host_state');
    const editor = find(editorSelector);
    const link = [...document.querySelectorAll('a[href]')].find(a => a.textContent.trim() === 'Open acceptance page' && visible(a));
    const report = {doc:id, port:host?.port, phase:host?.phase, ua:navigator.userAgent, path:location.pathname,
      body:document.body.innerText.slice(-900), editor:!!editor, editorPoint:center(editor),
      editorText:editor?.value ?? editor?.innerText, editorFocused:!!editor && (document.activeElement===editor || editor.contains(document.activeElement)),
      link:link?.href, target:link?.target, linkPoint:center(link), view:[innerWidth,innerHeight], events:events.slice(-5)};
    const command = await (await fetch('/__link_acceptance',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(report)})).json();
    if (command.from === id && command.serial !== last) {
      last = command.serial;
      if (command.action === 'open-chat') { location.assign('/chat'); return; }
      if (command.action === 'focus-editor') editor?.focus();
      if (command.action === 'show-link') link?.scrollIntoView({block:'center'});
    }
  } catch(e) {console.error('native test observer',String(e));}
  setTimeout(tick,250);
}
tick();
