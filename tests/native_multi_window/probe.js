// Inspect the real WebView; type, click, hide and close through the Windows UI.
const id = crypto.randomUUID();
const editorSelector =
  '.qwenpaw-sender [role="textbox"][contenteditable="true"],textarea.qwenpaw-sender-input';
const visible = el => el?.getBoundingClientRect().width && el.getBoundingClientRect().height;
const find = selector => [...document.querySelectorAll(selector)].find(visible);
const center = el => {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return [r.x + r.width / 2, r.y + r.height / 2];
};
localStorage.setItem('qwenpaw.desktop-mode-hint.dismissed', '1');
let lastCommand;
async function tick() {
  try {
    const host = await window.__TAURI_INTERNALS__?.invoke('agent_host_state');
    const editor = find(editorSelector);
    const background = [...document.querySelectorAll('dialog[open] button')].find(
      button => button.textContent.trim() === 'Run in background',
    );
    const model = [...document.querySelectorAll('button[aria-controls][aria-expanded]')].find(
      button => button.textContent.includes('Mock Model') && visible(button),
    );
    const modelRegion = [...document.querySelectorAll('[role="region"][aria-label]')].find(
      region => region.getAttribute('aria-label') === 'Models' && visible(region),
    );
    const report = {
      id, phase: host?.phase, port: host?.port, ua: navigator.userAgent, path: location.pathname,
      editorPoint: center(editor), editorText: editor?.value ?? editor?.innerText,
      editorFocused: !!editor && (document.activeElement === editor || editor.contains(document.activeElement)),
      backgroundPoint: center(background), modelPoint: center(model),
      modelListVisible: !!modelRegion?.innerText.includes('Mock Model'),
      view: [innerWidth, innerHeight], body: document.body.innerText.slice(-1800),
    };
    const response = await fetch('/__multi_window_acceptance', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(report),
    });
    const command = await response.json();
    if (command === 'open-chat' && lastCommand !== command) {
      lastCommand = command;
      location.assign('/chat');
      return;
    }
  } catch (error) {
    console.error('native desktop observer', String(error));
  }
  setTimeout(tick, 250);
}
tick();
