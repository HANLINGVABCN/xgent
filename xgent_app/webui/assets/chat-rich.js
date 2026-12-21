/* Local KaTeX math rendering and on-demand Mermaid diagram rendering with zoom modal. */
import {svgIcon, escapeHtml, splitMathSegments} from './chat-view.js';

const MATH_SKIP_SELECTOR = 'pre, code, script, style, textarea, svg, math, .code-block-wrap, blockquote.pb, .token-hud, .visual-output-slot, .katex, .xg-math-src, .mermaid-stage, .literal-diagnostic';
const MERMAID_CACHE_MAX = 80;
const mermaidCache = new Map();
let mermaidLoader = null;
let mermaidSeq = 0;
let mermaidThemeApplied = '';
let previewDialog = null;

function isDarkTheme() {
  return document.body.classList.contains('dark') || document.documentElement.dataset.theme === 'dark';
}

function currentMermaidTheme() {
  return isDarkTheme() ? 'dark' : 'default';
}

function loadMermaid() {
  if (window.mermaid && typeof window.mermaid.render === 'function') {
    return Promise.resolve(window.mermaid);
  }
  if (mermaidLoader) return mermaidLoader;
  mermaidLoader = new Promise((resolve, reject) => {
    const existing = document.querySelector('script[data-xgent-vendor="mermaid"]');
    if (existing) {
      existing.addEventListener('load', () => window.mermaid ? resolve(window.mermaid) : reject(new Error('Mermaid 未就绪')), { once: true });
      existing.addEventListener('error', () => { mermaidLoader = null; reject(new Error('Mermaid 加载失败')); }, { once: true });
      return;
    }
    const script = document.createElement('script');
    script.src = '/vendor/mermaid.min.js';
    script.async = true;
    script.dataset.xgentVendor = 'mermaid';
    script.onload = () => {
      if (window.mermaid && typeof window.mermaid.render === 'function') {
        resolve(window.mermaid);
      } else {
        mermaidLoader = null;
        reject(new Error('Mermaid 全局对象缺失'));
      }
    };
    script.onerror = () => {
      mermaidLoader = null;
      reject(new Error('Mermaid 资源加载失败'));
    };
    document.head.appendChild(script);
  });
  return mermaidLoader;
}

function ensureMermaidTheme(mermaid) {
  const theme = currentMermaidTheme();
  if (mermaidThemeApplied === theme) return theme;
  mermaid.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    suppressErrorRendering: true,
    theme: theme,
    fontFamily: 'inherit',
  });
  mermaidThemeApplied = theme;
  return theme;
}

function rememberMermaidSvg(key, svg) {
  if (mermaidCache.has(key)) mermaidCache.delete(key);
  mermaidCache.set(key, svg);
  if (mermaidCache.size > MERMAID_CACHE_MAX) {
    mermaidCache.delete(mermaidCache.keys().next().value);
  }
}

function renderKatexNode(node, tex, displayMode) {
  if (!window.katex || typeof window.katex.render !== 'function') return false;
  try {
    window.katex.render(tex, node, {
      displayMode: !!displayMode,
      throwOnError: false,
      strict: 'ignore',
      trust: false,
      maxExpand: 1000,
    });
    node.dataset.katexDone = '1';
    node.dataset.tex = tex;
    node.classList.add('xg-math-rendered');
    return true;
  } catch (e) {
    node.textContent = tex;
    return false;
  }
}

function enhanceHtmlTextMath(container) {
  if (!window.katex || typeof window.katex.render !== 'function') return;
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const val = node.nodeValue || '';
      if (val.indexOf('$') < 0 && val.indexOf('\\(') < 0 && val.indexOf('\\[') < 0) {
        return NodeFilter.FILTER_REJECT;
      }
      const parent = node.parentElement;
      if (!parent || parent.closest(MATH_SKIP_SELECTOR)) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    }
  });
  const textNodes = [];
  let cur;
  while ((cur = walker.nextNode())) textNodes.push(cur);
  for (let i = 0; i < textNodes.length; i++) {
    const tn = textNodes[i];
    if (!tn.parentNode) continue;
    const segs = splitMathSegments(tn.nodeValue || '');
    if (!segs.some(s => s.kind === 'math')) continue;
    const frag = document.createDocumentFragment();
    for (let j = 0; j < segs.length; j++) {
      const seg = segs[j];
      if (seg.kind === 'text') {
        frag.appendChild(document.createTextNode(seg.text));
      } else {
        const host = document.createElement(seg.display ? 'div' : 'span');
        host.className = 'xg-math-src ' + (seg.display ? 'xg-math-display' : 'xg-math-inline');
        renderKatexNode(host, seg.tex, seg.display);
        frag.appendChild(host);
      }
    }
    tn.parentNode.replaceChild(frag, tn);
  }
}

function enhanceMath(container, role) {
  if (!container || role === 'user' || role === 'token') return;
  if (!window.katex || typeof window.katex.render !== 'function') return;
  if (container.closest && container.closest('.bubble.user, .msg-row.user, .literal-diagnostic')) return;
  const nodes = container.querySelectorAll('.xg-math-src');
  for (let i = 0; i < nodes.length; i++) {
    const el = nodes[i];
    if (el.dataset.katexDone === '1') continue;
    const tex = el.textContent || '';
    const display = el.classList.contains('xg-math-display');
    renderKatexNode(el, tex, display);
  }
  enhanceHtmlTextMath(container);
}

function cleanupStrayMermaidErrors(id) {
  const stray = document.getElementById('d' + id) || document.getElementById(id);
  if (stray && stray.parentNode === document.body) stray.remove();
}

export function createChatRich(ctx) {
  const toast = ctx.toast || function () {};
  const copyText = ctx.copyText;
  const flashCopied = ctx.flashCopied || function () {};

  function setMermaidMode(wrap, mode) {
    wrap.dataset.mermaidView = mode;
    const stage = wrap.querySelector('.mermaid-stage');
    const pre = wrap.querySelector('pre');
    const btn = wrap.querySelector('.btn-mermaid-mode');
    const showDiagram = mode !== 'code' && wrap.dataset.mermaidReady === '1';
    if (stage) stage.hidden = !showDiagram;
    if (pre) pre.hidden = showDiagram;
    if (btn) {
      btn.innerHTML = showDiagram
        ? svgIcon('code') + '<span>源码</span>'
        : svgIcon('diagram') + '<span>图表</span>';
      btn.title = showDiagram ? '查看 Mermaid 源码' : '查看渲染图表';
      btn.setAttribute('aria-pressed', String(!showDiagram));
    }
  }

  function openMermaidModal(wrap) {
    const svgHtml = wrap._mermaidSvg;
    if (!svgHtml) {
      toast('图表尚未渲染完成');
      return;
    }
    if (previewDialog && previewDialog.open) previewDialog.close();
    if (!previewDialog) {
      previewDialog = document.createElement('dialog');
      previewDialog.id = 'mermaid-preview-dialog';
      previewDialog.className = 'mermaid-modal';
      previewDialog.setAttribute('aria-label', 'Mermaid 图表预览');
      previewDialog.innerHTML =
        '<div class="mermaid-modal-bar">' +
          '<strong class="mermaid-modal-title">Mermaid 图表预览</strong>' +
          '<div class="mermaid-modal-tools">' +
            '<button type="button" class="mermaid-modal-btn" data-act="out" title="缩小" aria-label="缩小">−</button>' +
            '<span class="mermaid-modal-zoom" aria-live="polite">100%</span>' +
            '<button type="button" class="mermaid-modal-btn" data-act="in" title="放大" aria-label="放大">+</button>' +
            '<button type="button" class="mermaid-modal-btn" data-act="reset" title="重置视图" aria-label="重置视图">1:1</button>' +
            '<button type="button" class="mermaid-modal-btn" data-act="copy" title="复制 SVG" aria-label="复制 SVG">' + svgIcon('copy') + '<span>复制 SVG</span></button>' +
            '<button type="button" class="mermaid-modal-btn" data-act="dl" title="下载 SVG" aria-label="下载 SVG">' + svgIcon('down') + '<span>下载</span></button>' +
            '<button type="button" class="mermaid-modal-btn" data-act="close" title="关闭 (Esc)" aria-label="关闭">' + svgIcon('close') + '</button>' +
          '</div>' +
        '</div>' +
        '<div class="mermaid-modal-viewport"><div class="mermaid-modal-canvas"></div></div>';
      document.body.appendChild(previewDialog);

      let zoom = 1, tx = 0, ty = 0, drag = null;
      const viewport = previewDialog.querySelector('.mermaid-modal-viewport');
      const canvas = previewDialog.querySelector('.mermaid-modal-canvas');
      const zoomLabel = previewDialog.querySelector('.mermaid-modal-zoom');

      function applyTransform() {
        canvas.style.transform = 'translate(' + tx + 'px,' + ty + 'px) scale(' + zoom + ')';
        zoomLabel.textContent = Math.round(zoom * 100) + '%';
      }
      previewDialog._resetView = function () { zoom = 1; tx = 0; ty = 0; applyTransform(); };

      previewDialog.querySelector('.mermaid-modal-tools').addEventListener('click', (e) => {
        const btn = e.target.closest('.mermaid-modal-btn');
        if (!btn) return;
        const act = btn.dataset.act;
        if (act === 'in') { zoom = Math.min(4, Math.round((zoom + 0.25) * 100) / 100); applyTransform(); }
        else if (act === 'out') { zoom = Math.max(0.3, Math.round((zoom - 0.25) * 100) / 100); applyTransform(); }
        else if (act === 'reset') { previewDialog._resetView(); }
        else if (act === 'copy') {
          const raw = previewDialog._svg || '';
          if (raw && copyText) {
            copyText(raw).then(() => flashCopied(btn, true)).catch(() => toast('复制失败', true));
          }
        } else if (act === 'dl') {
          const raw = previewDialog._svg || '';
          if (!raw) return;
          const blob = new Blob([raw], { type: 'image/svg+xml;charset=utf-8' });
          const url = URL.createObjectURL(blob);
          const a = document.createElement('a');
          a.href = url;
          a.download = 'diagram.svg';
          a.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } else if (act === 'close') {
          previewDialog.close();
        }
      });

      viewport.addEventListener('wheel', (e) => {
        e.preventDefault();
        const delta = e.deltaY < 0 ? 0.15 : -0.15;
        zoom = Math.max(0.3, Math.min(4, Math.round((zoom + delta) * 100) / 100));
        applyTransform();
      }, { passive: false });

      viewport.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        drag = { id: e.pointerId, x: e.clientX - tx, y: e.clientY - ty };
        viewport.classList.add('dragging');
        viewport.setPointerCapture(e.pointerId);
      });
      viewport.addEventListener('pointermove', (e) => {
        if (!drag || e.pointerId !== drag.id) return;
        tx = e.clientX - drag.x;
        ty = e.clientY - drag.y;
        applyTransform();
      });
      const endDrag = (e) => {
        if (!drag || e.pointerId !== drag.id) return;
        drag = null;
        viewport.classList.remove('dragging');
        if (viewport.hasPointerCapture(e.pointerId)) viewport.releasePointerCapture(e.pointerId);
      };
      viewport.addEventListener('pointerup', endDrag);
      viewport.addEventListener('pointercancel', endDrag);
      previewDialog.addEventListener('click', (e) => {
        if (e.target === previewDialog) previewDialog.close();
      });
    }

    previewDialog._svg = svgHtml;
    const canvas = previewDialog.querySelector('.mermaid-modal-canvas');
    canvas.innerHTML = svgHtml;
    previewDialog._resetView();
    previewDialog.showModal();
  }

  async function renderMermaidWrap(wrap, force) {
    if (!wrap || !wrap.isConnected) return;
    const code = String(wrap._codeText || '').trim();
    if (!code) return;
    const theme = currentMermaidTheme();
    const cacheKey = theme + '\n' + code;
    if (!force && wrap.dataset.mermaidKey === cacheKey && wrap.dataset.mermaidReady === '1') return;

    const seq = (wrap._mermaidSeq = (wrap._mermaidSeq || 0) + 1);
    const stage = wrap.querySelector('.mermaid-stage');
    const note = wrap.querySelector('.mermaid-note');
    const zoomBtn = wrap.querySelector('.btn-mermaid-zoom');
    const modeBtn = wrap.querySelector('.btn-mermaid-mode');

    const cached = mermaidCache.get(cacheKey);
    if (cached) {
      wrap._mermaidSvg = cached;
      wrap.dataset.mermaidKey = cacheKey;
      wrap.dataset.mermaidReady = '1';
      if (stage) stage.innerHTML = cached;
      if (note) { note.hidden = true; note.textContent = ''; }
      if (zoomBtn) zoomBtn.hidden = false;
      if (modeBtn) modeBtn.hidden = false;
      setMermaidMode(wrap, wrap.dataset.mermaidView === 'code' ? 'code' : 'diagram');
      return;
    }

    if (note) {
      note.textContent = '正在渲染 Mermaid 图表…';
      note.hidden = false;
    }

    try {
      const mermaid = await loadMermaid();
      if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
      ensureMermaidTheme(mermaid);

      // 流式输出尚未闭合或语法不合法时先静默保留源码，不弹破坏排版的报错图。
      if (typeof mermaid.parse === 'function') {
        const ok = await mermaid.parse(code, { suppressErrors: true });
        if (!ok) {
          if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
          wrap.dataset.mermaidReady = '0';
          if (stage) stage.hidden = true;
          const pre = wrap.querySelector('pre');
          if (pre) pre.hidden = false;
          if (zoomBtn) zoomBtn.hidden = true;
          if (modeBtn) modeBtn.hidden = true;
          if (note) {
            note.textContent = 'Mermaid 语法未完成或解析失败，已保留源码';
            note.hidden = false;
          }
          return;
        }
      }

      let uid = '';
      try {
        uid = 'xg-mmd-' + (++mermaidSeq);
        const rendered = await mermaid.render(uid, code);
        cleanupStrayMermaidErrors(uid);
        if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
        const svg = rendered && typeof rendered.svg === 'string' ? rendered.svg : '';
        if (!svg) throw new Error('空 SVG 输出');

        rememberMermaidSvg(cacheKey, svg);
        wrap._mermaidSvg = svg;
        wrap.dataset.mermaidKey = cacheKey;
        wrap.dataset.mermaidReady = '1';
        if (stage) stage.innerHTML = svg;
        if (note) { note.hidden = true; note.textContent = ''; }
        if (zoomBtn) zoomBtn.hidden = false;
        if (modeBtn) modeBtn.hidden = false;
        setMermaidMode(wrap, wrap.dataset.mermaidView === 'code' ? 'code' : 'diagram');
      } finally {
        if (uid) cleanupStrayMermaidErrors(uid);
      }
    } catch (err) {
      if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
      wrap.dataset.mermaidReady = '0';
      if (stage) stage.hidden = true;
      const pre = wrap.querySelector('pre');
      if (pre) pre.hidden = false;
      if (zoomBtn) zoomBtn.hidden = true;
      if (modeBtn) modeBtn.hidden = true;
      if (note) {
        note.textContent = 'Mermaid 图表渲染失败，已保留源码';
        note.hidden = false;
      }
    }
  }

  function enhanceMermaidBlock(wrap, role) {
    if (!wrap || wrap.dataset.mermaidInit === '1') return;
    if (role === 'user' || role === 'token') return;
    if (wrap.closest && wrap.closest('.bubble.user, .msg-row.user, .literal-diagnostic')) return;
    wrap.dataset.mermaidInit = '1';
    wrap.classList.add('mermaid-wrap');

    const actions = wrap.querySelector('.code-actions');
    if (actions) {
      const modeBtn = document.createElement('button');
      modeBtn.className = 'code-btn btn-mermaid-mode';
      modeBtn.type = 'button';
      modeBtn.hidden = true;
      modeBtn.title = '查看 Mermaid 源码';
      modeBtn.innerHTML = svgIcon('code') + '<span>源码</span>';

      const zoomBtn = document.createElement('button');
      zoomBtn.className = 'code-btn btn-mermaid-zoom';
      zoomBtn.type = 'button';
      zoomBtn.hidden = true;
      zoomBtn.title = '放大查看图表';
      zoomBtn.innerHTML = svgIcon('zoom-in') + '<span>放大</span>';

      actions.insertBefore(zoomBtn, actions.firstChild);
      actions.insertBefore(modeBtn, actions.firstChild);
    }

    const stage = document.createElement('div');
    stage.className = 'mermaid-stage';
    stage.hidden = true;
    stage.title = '双击放大查看图表';
    stage.addEventListener('dblclick', () => openMermaidModal(wrap));

    const note = document.createElement('div');
    note.className = 'mermaid-note';
    note.hidden = true;

    const pre = wrap.querySelector('pre');
    if (pre) {
      wrap.insertBefore(stage, pre);
      wrap.insertBefore(note, pre);
    } else {
      wrap.append(stage, note);
    }

    // makeBubble / repaintBubble 会在 enhanceBubbleContent 之后同步将子树挂入 #log，
    // 用微任务延迟启动可保证渲染启动时节点已在活 DOM 中。
    queueMicrotask(() => renderMermaidWrap(wrap, false));
  }

  function handleRichClick(btn, wrap) {
    if (!btn || !wrap) return false;
    if (btn.classList.contains('btn-mermaid-mode')) {
      const next = wrap.dataset.mermaidView === 'code' ? 'diagram' : 'code';
      setMermaidMode(wrap, next);
      return true;
    }
    if (btn.classList.contains('btn-mermaid-zoom')) {
      openMermaidModal(wrap);
      return true;
    }
    return false;
  }

  function rerenderAllMermaidForTheme() {
    const wraps = document.querySelectorAll('.mermaid-wrap');
    if (!wraps.length) return;
    wraps.forEach((wrap) => renderMermaidWrap(wrap, true));
  }

  window.addEventListener('xgent-theme-applied', rerenderAllMermaidForTheme);

  return {
    enhanceMath: enhanceMath,
    enhanceMermaidBlock: enhanceMermaidBlock,
    handleRichClick: handleRichClick,
    openMermaidModal: openMermaidModal,
    isModalOpen: function () { return !!(previewDialog && previewDialog.open); },
    closeModal: function () { if (previewDialog && previewDialog.open) previewDialog.close(); },
  };
}

export {enhanceMath};
