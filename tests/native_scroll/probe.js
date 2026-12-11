// The observer measures the real WKWebView. Mouse clicks, scrolling and typing use macOS input.
const id = crypto.randomUUID();
const editorSelector =
  '.qwenpaw-sender [role="textbox"][contenteditable="true"],textarea.qwenpaw-sender-input';
const messagesSelector = '[class*="chat-anywhere-message-list-bubble-scroll"]';
const visible = el => {
  const r = el?.getBoundingClientRect();
  return r?.width > 0 && r.height > 0 && getComputedStyle(el).visibility === 'visible';
};
const find = selector => [...document.querySelectorAll(selector)].find(visible);
const center = el => {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return [r.x + r.width / 2, r.y + r.height / 2];
};
let commandSerial;
let anchor;
const events = [];
window.addEventListener('wheel', event => {
  const scroller = event.target.closest?.(messagesSelector);
  if (scroller) events.push({type: 'wheel', trusted: event.isTrusted, delta: event.deltaY});
}, {capture: true, passive: true});
window.addEventListener('click', event => {
  if (event.target.closest?.('[aria-label="Scroll to bottom"]')) {
    events.push({type: 'latest', trusted: event.isTrusted});
  }
}, true);
localStorage.setItem('language', 'en');
localStorage.setItem('qwenpaw.desktop-mode-hint.dismissed', '1');
async function tick() {
  try {
    const host = await window.__TAURI_INTERNALS__?.invoke('agent_host_state');
    const editor = find(editorSelector);
    const scroller = find(messagesSelector);
    const box = scroller?.getBoundingClientRect();
    const paragraphs = [...scroller?.querySelectorAll('p') ?? []];
    const text = scroller?.textContent ?? '';
    const inReadingArea = element => {
      const r = element.getBoundingClientRect();
      return r.top > box.top + 28 && r.bottom < box.top + 200;
    };
    const candidate = paragraphs.find(p => /^History paragraph \d\d\.$/.test(p.textContent.trim())
      && inReadingArea(p));
    const anchored = paragraphs.find(p => p.textContent.trim() === anchor);
    const latest = find('[aria-label="Scroll to bottom"]');
    const live = paragraphs.find(p => p.textContent.trim() === 'Live final marker.');
    const liveBox = live?.getBoundingClientRect();
    const report = {
      id, phase:host?.phase, port:host?.port, ua:navigator.userAgent, path:location.pathname,
      view:[innerWidth,innerHeight], sample:performance.now(), editor:!!editor,
      editorFocused:!!editor && (document.activeElement===editor || editor.contains(document.activeElement)),
      editorText:editor?.value ?? editor?.innerText, scrollerPoint:center(scroller),
      top:scroller?.scrollTop, height:scroller?.scrollHeight,
      candidate:candidate?.textContent.trim(),
      anchor, offset:anchored ? anchored.getBoundingClientRect().top-box.top : null,
      latestPoint:center(latest), events:events.slice(-8),
      seed:paragraphs.some(p => p.textContent.trim()==='History paragraph 64.'),
      started:text.includes('Streaming start marker.'), grown:text.includes('Final growth marker.'),
      tool:text.includes('Completed 1 step') || text.includes('Get current time'),
      continued:text.includes('After the tool, the reply is continuing.'),
      liveVisible:!!liveBox && liveBox.top >= box.top && liveBox.bottom <= box.bottom,
      liveText:text.slice(0,550),
      body:document.body.innerText.slice(-500),
    };
    const response = await fetch('/__scroll_acceptance',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(report),
    });
    const command = await response.json();
    if (command.from === id && command.serial !== commandSerial) {
      commandSerial = command.serial;
      if (command.action === 'open-chat') { location.assign('/chat'); return; }
      if (command.action === 'focus-editor') editor?.focus();
      if (command.action === 'remember-anchor') anchor = command.marker;
    }
  } catch (error) {
    console.error('native scroll observer', String(error));
  }
  setTimeout(tick,150);
}
tick();
