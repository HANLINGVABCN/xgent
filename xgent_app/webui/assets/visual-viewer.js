const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
const CSP = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'";

const $ = id => document.getElementById(id);
const badge = $('viewer-badge');
const titleEl = $('viewer-title');
const zoomGroup = $('viewer-zoom-controls');
const btnZoomOut = $('btn-zoom-out');
const btnZoomReset = $('btn-zoom-reset');
const btnZoomIn = $('btn-zoom-in');
const btnSource = $('btn-source');
const btnCopy = $('btn-copy');
const btnDownload = $('btn-download');
const btnOpenChat = $('btn-open-chat');
const loadingEl = $('viewer-loading');
const errorEl = $('viewer-error');
const errorTextEl = $('viewer-error-text');
const btnRetry = $('btn-retry');
const frameWrap = $('viewer-frame-wrap');
const frameEl = $('viewer-frame');
const sourcePre = $('viewer-source');
const sourceCode = sourcePre.querySelector('code');
const loginOverlay = $('loginOverlay');
const loginForm = $('viewer-login-form');
const loginSub = $('login-sub');
const loginErr = $('login-err');
const pwInput = $('pw');
const otpInput = $('otp');
const loginBack = $('login-back');
const btnLogin = $('btn-login');
const toastEl = $('toast');

const query = new URLSearchParams(location.search);
const conversationId = (query.get('conversation') || '').trim();
const recordId = (query.get('record') || '').trim();
const pageIndex = (query.get('index') || '0').trim();
const pageKind = (query.get('kind') || '').trim().toLowerCase();

let currentPage = null;
let sourceMode = false;
let loginChallenge = null;
let svgScale = 1;
let frameToken = '';
let toastTimer = null;
let mermaidLoader = null;
let mermaidSeq = 0;

function esc(value) {
  return String(value).replace(/[&<>"']/g, ch => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

function showToast(msg) {
  toastEl.textContent = msg;
  toastEl.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toastEl.classList.remove('show'), 1800);
}

function applyTheme() {
  let theme = document.documentElement.dataset.theme || 'light';
  if (tg && (tg.colorScheme === 'dark' || tg.colorScheme === 'light')) {
    theme = tg.colorScheme;
    document.documentElement.dataset.theme = theme;
  }
  if (tg) {
    try {
      const bg = theme === 'dark' ? '#111725' : '#f5f6fb';
      const hdr = theme === 'dark' ? '#192133' : '#ffffff';
      tg.setHeaderColor?.(hdr);
      tg.setBackgroundColor?.(bg);
    } catch {}
  }
}

function applyViewportHeight() {
  if (tg && tg.viewportStableHeight > 0) {
    document.documentElement.style.setProperty('--viewer-vh', tg.viewportStableHeight + 'px');
  } else if (tg && tg.viewportHeight > 0) {
    document.documentElement.style.setProperty('--viewer-vh', tg.viewportHeight + 'px');
  } else {
    document.documentElement.style.removeProperty('--viewer-vh');
  }
}

function syncBackButton() {
  if (!tg || !tg.BackButton || !tg.initData) return;
  try {
    tg.BackButton.show();
  } catch {}
}

if (tg) {
  try {
    tg.ready();
    tg.expand();
  } catch {}
  applyTheme();
  applyViewportHeight();
  syncBackButton();
  try {
    tg.onEvent?.('themeChanged', applyTheme);
    tg.onEvent?.('viewportChanged', applyViewportHeight);
    if (tg.BackButton && tg.initData) {
      tg.BackButton.onClick(() => {
        if (sourceMode) {
          setSourceMode(false);
        } else {
          try { tg.close(); } catch {}
        }
      });
    }
  } catch {}
}

async function api(path, opts = {}) {
  const response = await fetch(path, {
    credentials: 'same-origin',
    cache: 'no-store',
    ...opts,
    headers: {
      'Content-Type': 'application/json',
      ...(opts.headers || {}),
    },
  });
  let payload = {};
  try {
    payload = await response.json();
  } catch {}
  if (!response.ok || payload.ok === false) {
    const err = new Error(payload.error || ('请求失败（' + response.status + '）'));
    err.status = response.status;
    throw err;
  }
  return payload;
}

function copyText(text) {
  const value = String(text ?? '');
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(value).catch(() => legacyCopy(value));
  }
  return legacyCopy(value);
}

function legacyCopy(text) {
  return new Promise((resolve, reject) => {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;border:0;padding:0;';
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, text.length);
      const ok = document.execCommand('copy');
      ta.remove();
      ok ? resolve() : reject(new Error('copy failed'));
    } catch (e) {
      reject(e);
    }
  });
}

function setViewState(mode, errorMsg = '') {
  loadingEl.hidden = mode !== 'loading';
  errorEl.hidden = mode !== 'error';
  if (mode === 'error') {
    errorTextEl.textContent = errorMsg || '页面加载失败';
  }
  const ready = mode === 'ready';
  frameWrap.hidden = !ready || sourceMode;
  sourcePre.hidden = !ready || !sourceMode;
}

function setSourceMode(enabled) {
  sourceMode = Boolean(enabled);
  btnSource.setAttribute('aria-pressed', String(sourceMode));
  btnSource.textContent = sourceMode ? '预览' : '源码';
  if (currentPage) {
    frameWrap.hidden = sourceMode;
    sourcePre.hidden = !sourceMode;
    zoomGroup.hidden = sourceMode || (currentPage.format !== 'svg' && currentPage.format !== 'mermaid');
  }
}

function loadMermaid() {
  if (window.mermaid && typeof window.mermaid.render === 'function') {
    return Promise.resolve(window.mermaid);
  }
  if (mermaidLoader) return mermaidLoader;
  mermaidLoader = new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = '/vendor/mermaid.min.js';
    script.async = true;
    script.onload = () => (window.mermaid && typeof window.mermaid.render === 'function'
      ? resolve(window.mermaid)
      : reject(new Error('Mermaid 渲染库未就绪')));
    script.onerror = () => {
      mermaidLoader = null;
      reject(new Error('Mermaid 渲染库加载失败'));
    };
    document.head.appendChild(script);
  });
  return mermaidLoader;
}

async function renderMermaidToSvg(code) {
  const mermaid = await loadMermaid();
  const isDark = document.documentElement.dataset.theme === 'dark';
  mermaid.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    theme: isDark ? 'dark' : 'default',
    fontFamily: "'PingFang SC','Noto Sans CJK SC','Microsoft YaHei',system-ui,-apple-system,sans-serif",
  });
  const uid = 'xg-viewer-mmd-' + (++mermaidSeq);
  const sandbox = document.createElement('div');
  sandbox.style.cssText = 'position:fixed;left:-99999px;top:0;width:1200px;visibility:hidden;pointer-events:none;';
  document.body.appendChild(sandbox);
  try {
    const rendered = await mermaid.render(uid, String(code || ''), sandbox);
    return rendered && rendered.svg ? rendered.svg : '';
  } finally {
    sandbox.remove();
    const stray = document.getElementById('d' + uid);
    if (stray) stray.remove();
  }
}

function buildSvgZoomRuntime(token) {
  return `<script>(function(token){
    var scale=1;
    function fitSvg(){
      var svg=document.querySelector('svg');
      if(!svg)return;
      if(!svg.getAttribute('viewBox')){
        var w=parseFloat(svg.getAttribute('width'))||svg.getBoundingClientRect().width||800;
        var h=parseFloat(svg.getAttribute('height'))||svg.getBoundingClientRect().height||600;
        if(w>0&&h>0)svg.setAttribute('viewBox','0 0 '+w+' '+h);
      }
      var box=svg.viewBox&&svg.viewBox.baseVal;
      var natW=(box&&box.width>0)?box.width:(parseFloat(svg.getAttribute('width'))||800);
      var natH=(box&&box.height>0)?box.height:(parseFloat(svg.getAttribute('height'))||600);
      var pad=32;
      var maxW=Math.max(120,window.innerWidth-pad);
      var maxH=Math.max(120,window.innerHeight-pad);
      var fit=Math.min(maxW/natW,maxH/natH,2);
      var targetW=Math.max(40,Math.round(natW*fit*scale));
      var targetH=Math.max(40,Math.round(natH*fit*scale));
      svg.style.width=targetW+'px';
      svg.style.height=targetH+'px';
      svg.style.maxWidth='none';
      svg.style.maxHeight='none';
      svg.style.flexShrink='0';
      svg.style.display='block';
      document.body.style.justifyContent=targetW>window.innerWidth-16?'flex-start':'center';
      document.body.style.alignItems=targetH>window.innerHeight-16?'flex-start':'center';
    }
    window.addEventListener('message',function(ev){
      if(ev.source!==parent||!ev.data||ev.data.token!==token)return;
      if(ev.data.type==='xgent-viewer-zoom'){scale=Math.max(0.25,Math.min(6,Number(ev.data.scale)||1));fitSvg();}
    });
    window.addEventListener('resize',fitSvg);
    if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',fitSvg,{once:true});
    else fitSvg();
  })(${JSON.stringify(token)});</script>`;
}

function buildSrcdoc(page, svgBg = '#ffffff') {
  frameToken = (globalThis.crypto?.randomUUID?.() || String(Date.now()));
  const meta = `<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="${esc(CSP)}">`;
  if (page.format === 'svg') {
    const svgCss = `<style>html,body{margin:0;padding:16px;min-width:100%;min-height:100%;box-sizing:border-box;background:${svgBg};display:flex;align-items:center;justify-content:center;overflow:auto}</style>`;
    return `<!doctype html><html><head>${meta}${svgCss}</head><body>${page.source}${buildSvgZoomRuntime(frameToken)}</body></html>`;
  }
  const htmlCss = `<style>html,body{margin:0;min-height:100%;box-sizing:border-box}body{font-family:system-ui,-apple-system,sans-serif}</style>`;
  return `<!doctype html><html><head>${meta}${htmlCss}</head><body>${page.source}</body></html>`;
}

function updateSvgZoom(nextScale) {
  svgScale = Math.max(0.25, Math.min(6, nextScale));
  if (frameEl.contentWindow && frameToken) {
    frameEl.contentWindow.postMessage({ type: 'xgent-viewer-zoom', token: frameToken, scale: svgScale }, '*');
  }
}

async function renderPage(page) {
  currentPage = page;
  svgScale = 1;
  const fmt = (page.format || 'html').toUpperCase();
  badge.textContent = fmt;
  badge.hidden = false;
  titleEl.textContent = page.title || '渲染页面';
  document.title = (page.title || '页面预览') + ' · XGent';

  const params = new URLSearchParams({
    conversation_id: conversationId,
    record_id: recordId,
    index: pageIndex,
  });
  if (pageKind) params.set('kind', pageKind);
  btnDownload.href = '/api/workbench/visual/source?' + params.toString();
  btnDownload.download = page.format === 'mermaid' ? 'diagram.mmd' : ('page.' + (page.format || 'html'));
  btnDownload.hidden = false;

  const chatParams = new URLSearchParams({
    conversation: conversationId,
  });
  if (page.format !== 'mermaid') chatParams.set('visual', recordId);
  btnOpenChat.href = '/#/chat?' + chatParams.toString();

  sourceCode.textContent = page.source || '';
  if (page.format === 'mermaid') {
    try {
      const svg = await renderMermaidToSvg(page.source || '');
      if (!svg) throw new Error('图表渲染结果为空');
      const isDark = document.documentElement.dataset.theme === 'dark';
      frameEl.srcdoc = buildSrcdoc({ ...page, format: 'svg', source: svg }, isDark ? '#0f172a' : '#ffffff');
      zoomGroup.hidden = sourceMode;
      setViewState('ready');
    } catch (err) {
      setSourceMode(true);
      setViewState('ready');
      showToast('图表渲染失败，已切换至源码视图');
    }
    return;
  }
  frameEl.srcdoc = buildSrcdoc(page);
  zoomGroup.hidden = sourceMode || page.format !== 'svg';
  setViewState('ready');
}

async function loadVisual() {
  if (!conversationId || !/^\d+$/.test(recordId) || !/^\d+$/.test(pageIndex)) {
    setViewState('error', '链接缺少有效的会话或页面参数。');
    return;
  }
  setViewState('loading');
  try {
    const params = new URLSearchParams({
      conversation_id: conversationId,
      record_id: recordId,
      index: pageIndex,
    });
    if (pageKind) params.set('kind', pageKind);
    const page = await api('/api/workbench/visual?' + params.toString());
    if (page.version !== 2 || typeof page.source !== 'string') {
      throw new Error('页面数据格式无效');
    }
    await renderPage(page);
  } catch (err) {
    if (err.status === 401) {
      showLogin();
      return;
    }
    setViewState('error', err.message || '页面读取失败');
  }
}

function resetLoginState() {
  loginChallenge = null;
  otpInput.value = '';
  otpInput.hidden = true;
  pwInput.hidden = false;
  loginBack.hidden = true;
  btnLogin.textContent = '登录并打开';
}

function showLogin(hint = '') {
  loginErr.textContent = hint;
  loginOverlay.hidden = false;
  setTimeout(() => (otpInput.hidden ? pwInput : otpInput).focus(), 50);
}

function hideLogin() {
  loginOverlay.hidden = true;
  resetLoginState();
}

async function ensureAuthAndLoad() {
  setViewState('loading');
  try {
    const session = await api('/api/session');
    if (session.authenticated) {
      hideLogin();
      await loadVisual();
      return;
    }
    const initData = tg && tg.initData ? tg.initData : '';
    if (initData) {
      try {
        await api('/api/login', {
          method: 'POST',
          body: JSON.stringify({ init_data: initData }),
        });
        hideLogin();
        await loadVisual();
        return;
      } catch (err) {
        if (!err.status || err.status >= 500) throw err;
        showLogin('Telegram 免密登录失败，请输入访问密码');
        return;
      }
    }
    loginSub.textContent = '请输入访问密码以查看页面';
    showLogin();
  } catch (err) {
    if (!err.status || err.status >= 500) {
      setTimeout(ensureAuthAndLoad, 1500);
      return;
    }
    setViewState('error', err.message || '认证状态检查失败');
  }
}

loginForm.addEventListener('submit', async event => {
  event.preventDefault();
  loginErr.textContent = '';
  const payload = loginChallenge
    ? { challenge_id: loginChallenge, code: otpInput.value }
    : { password: pwInput.value };
  if (!loginChallenge && !pwInput.value) {
    loginErr.textContent = '请输入访问密码';
    return;
  }
  btnLogin.disabled = true;
  try {
    const data = await api('/api/login', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    if (data.requires_2fa) {
      loginChallenge = data.challenge_id;
      pwInput.value = '';
      pwInput.hidden = true;
      otpInput.hidden = false;
      loginBack.hidden = false;
      btnLogin.textContent = '验证并打开';
      loginSub.textContent = '请输入验证器动态验证码或恢复码';
      otpInput.focus();
      return;
    }
    hideLogin();
    await loadVisual();
  } catch (err) {
    loginErr.textContent = err.message || '登录失败';
    if (err.status === 410) resetLoginState();
  } finally {
    btnLogin.disabled = false;
  }
});

loginBack.addEventListener('click', () => {
  resetLoginState();
  loginErr.textContent = '';
  pwInput.focus();
});

btnSource.addEventListener('click', () => setSourceMode(!sourceMode));
btnCopy.addEventListener('click', () => {
  if (!currentPage?.source) {
    showToast('暂无可复制的源码');
    return;
  }
  copyText(currentPage.source)
    .then(() => showToast('已复制源码'))
    .catch(() => showToast('复制失败，请手动在源码视图复制'));
});
btnRetry.addEventListener('click', ensureAuthAndLoad);
btnZoomOut.addEventListener('click', () => updateSvgZoom(svgScale / 1.25));
btnZoomIn.addEventListener('click', () => updateSvgZoom(svgScale * 1.25));
btnZoomReset.addEventListener('click', () => updateSvgZoom(1));

ensureAuthAndLoad();
