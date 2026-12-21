// Loaded by the test-only binary at document creation in an isolated runner.
(() => {
  if (window.top !== window || !['localhost','tauri.localhost','127.0.0.1'].includes(location.hostname)) return;
  const cfg = __QP_CONFIG__;
  const t = {document:Date.now()}, requests = [], long = [];
  let sent = false, finished = false, port = null, lastTour = 0, tourCount = 0;
  const query = (s) => Array.from(document.querySelectorAll(s));
  const has = (s) => query(s).find(visible);
  const visible = el => {
    if (!el || document.visibilityState === 'hidden') return false;
    const r = el.getBoundingClientRect();
    if(!r.width || !r.height || r.top >= innerHeight || r.bottom <= 0 ||
       r.right <= 0 || r.left >= innerWidth || getComputedStyle(el).visibility !== 'visible') return false;
    for (let a=el; a; a=a.parentElement) if(getComputedStyle(a).opacity==='0') return false;
    return true;
  };
  const invoke = (cmd,args) => window.__TAURI_INTERNALS__.invoke(cmd,args);
  const report = async payload => {
    const post=()=>nativeFetch.call(window,cfg.sink,{
      method:'POST',headers:{'Content-Type':'text/plain'},body:JSON.stringify(payload),
      credentials:'omit',mode:'no-cors',cache:'no-store'
    });
    try {await post();} catch {await new Promise(r=>setTimeout(r,100));await post();}
  };
  const nativeFetch = window.fetch;
  window.fetch = function(url, opts){
    const started=Date.now(), result=nativeFetch.apply(this,arguments);
    try {
      const path=new URL(typeof url==='string'?url:(url.url||String(url)),location.href).pathname;
      if (path.includes('/api/') && requests.length<100) {
        const label=path.replace(/[a-z0-9_-]{20,}/gi,'_');
        const entry=[label,(opts&&opts.method)||url.method||'GET',started];
        requests.push(entry);
        result.then(r=>entry.push(Date.now(),r.status),()=>entry.push(Date.now(),0));
      }
    }catch{}
    return result;
  };
  if (cfg.profile) {
    try { new PerformanceObserver(list=>{for (const e of list.getEntries()) long.push(Math.round(e.duration));}).observe({entryTypes:['longtask']}); }catch{}
  }
  const marks = () => {
    const start=performance.timeOrigin || (Date.now()-performance.now());
    const v={};
    for (const m of performance.getEntriesByType('mark')){
      if (m.name.startsWith('qp:') && !v[m.name.slice(3)]) v[m.name.slice(3)]=Math.round(start+m.startTime);
    }
    return v;
  };
  const snapshot = () => ({id:cfg.id, times:{...t,...marks()},port,tourCount,visibility:document.visibilityState,
    frames:query('.qwenpaw-bubble.qwenpaw-bubble-start').length, hasInput:!!has(cfg.input),
    controls:query('button').length, chatPath:/\/chat\/[^/]+/.test(location.pathname)?location.pathname:null});
  const quit = () => invoke('quit_app').catch(()=>{});
  const done = async error => {
    if(finished)return;
    finished=true;
    try{
      const state=await invoke('agent_host_state');
      port = state.port;
      const resources=performance.getEntriesByType('resource');
      await report({...snapshot(),complete:true,error,requests,long,resources:resources.length,
        scripts:resources.filter(e=>e.name.split('?')[0].endsWith('.js')).length});
    } finally {
      setTimeout(quit,cfg.init?850:650);
    }
  };
  const inspect = () => {
    if(finished)return;
    try{
      const now=Date.now();
      if (sent || cfg.history) {
        const bubble=query('.qwenpaw-bubble.qwenpaw-bubble-start').find(el=>visible(el)&&el.innerText.includes(cfg.reply));
        if(bubble) {
          t.reply=Date.now();
          if(cfg.next && !t.nextSend){
            if(t.firstReply===undefined){ t.firstReply=t.reply;delete t.reply; }
            if(now-t.firstReply>1200){
              const input=has(cfg.input);
              if(input && !t.nextFill){
                input.focus();document.execCommand('insertText',false,cfg.prompt);
                if((input.value||input.innerText||'').trim()===cfg.prompt)t.nextFill=Date.now();
              } else if(t.nextFill){
                const button=has(cfg.button);
                if(button&&!button.disabled){ t.nextSend=Date.now(); button.click(); cfg.reply+='N'; }
              }
            }
          } else {void done(null);return;}
        }
      } else {
        const tour=has('button.qwenpaw-tour-next-btn');
        const input=has(cfg.input);
        if(input&&!t.input)t.input=now;
        if(tour){
          if(now-lastTour>250 && tourCount<12){lastTour=now;tourCount++;tour.click();}
        } else if(input && now>t.input+cfg.pause) {
          if(cfg.marketOnly) {
            (async () => {
              const host=await invoke('agent_host_state');
              t.listStart=Date.now();
              const r=await window.fetch('http://127.0.0.1:'+host.port+'/api/market/providers');
              const keys=(await r.json()).map(v=>v.key).sort();
              t.listEnd=Date.now();
              if(!r.ok || keys.join(',')!=='aliyun,clawhub,modelscope,qwenpaw') throw Error('Incomplete market');
              await done(null);
            })().catch(e=>done(String(e).slice(0,130)));
            return;
          }
          if(cfg.init){void done(null);return;}
          if(!t.filled && !input.disabled){
            if(has('.qwenpaw-bubble.qwenpaw-bubble-end')){void done("prior chat visible");return;}
            input.focus();
            document.execCommand('insertText',false,cfg.prompt);
            if((input.value||input.innerText||'').trim()===cfg.prompt)t.filled=Date.now();
          } else if(t.filled){
            const btn=has(cfg.button);
            if(btn && !btn.disabled && btn.getAttribute('aria-disabled')!=='true' && !btn.classList.contains('qwenpaw-btn-disabled')){
              t.send=Date.now();sent=true;btn.click();
            }
          }
        }
      }
    }catch(e){void done(String(e).slice(0,130));return;}
    requestAnimationFrame(inspect);
  };
  const boot = () => {
    if(!window.__TAURI_INTERNALS__){setTimeout(boot,20);return;}
    if(!cfg.history && !cfg.init) {
      try {sessionStorage.removeItem('qwenpaw_pending_new_chat');}catch{}
    }
    if(cfg.history && cfg.path){
      try{window.history.replaceState({},'',cfg.path);}catch{}
    }
    report({id:cfg.id,started:true,webview:navigator.userAgent.slice(0,160)}).catch(()=>{});
    requestAnimationFrame(inspect);
    setTimeout(()=>{if(!finished)report(snapshot()).catch(()=>{});},15000);
    setTimeout(()=>{if(!finished)void done('native UI deadline');},45000);
  };
  boot();
})();
