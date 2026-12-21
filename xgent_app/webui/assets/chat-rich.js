/* Local KaTeX math rendering and on-demand Mermaid diagram cards unified with visual-page UI. */
import {svgIcon, escapeHtml, splitMathSegments} from './chat-view.js';

const MATH_SKIP_SELECTOR = 'pre, code, script, style, textarea, svg, math, .code-block-wrap, blockquote.pb, .token-hud, .visual-output-slot, .katex, .xg-math-src, .mermaid-stage, .literal-diagnostic';
const MERMAID_CACHE_MAX = 80;
const mermaidCache = new Map();
let mermaidLoader = null;
let mermaidSeq = 0;
let mermaidThemeApplied = '';
let previewDialog = null;

// Match visual-pages.js icon geometry while keeping concise labels readable at a glance.
const cardIcon = (path) =>
  '<svg class="icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' + path + '"/></svg>';
const CARD_EXPAND_ICON = cardIcon('M5 19 19 5M5 13v6h6M13 5h6v6');
const CARD_RESET_ICON = cardIcon('M3 10a9 9 0 1 1 2 8M3 4v6h6');

const MERMAID_HL_RE = new RegExp(
  '(%%[^\\n]*)' +
  '|("(?:[^"\\\\\\n]|\\\\.)*"|\'(?:[^\'\\\\\\n]|\\\\.)*\')' +
  '|(<-->|<==>|-.->|==>|--o|--x|-->|---|===|-\\.-|:::)' +
  '|\\b(flowchart|graph|sequenceDiagram|classDiagram|stateDiagram(?:-v2)?|erDiagram|gantt|pie|mindmap|timeline|gitGraph|journey|quadrantChart|xychart-beta|architecture-beta|subgraph|end|direction|participant|actor|activate|deactivate|loop|alt|else|opt|par|and|critical|option|break|rect|note|over|left of|right of|classDef|class|style|linkStyle|click|state|section|title|dateFormat|axisFormat|accTitle|accDescr|TD|TB|BT|RL|LR)\\b' +
  '|\\b(\\d+(?:\\.\\d+)?)\\b',
  'g'
);

function highlightMermaidCode(code) {
  const src = String(code || '');
  let out = '';
  let last = 0;
  let m;
  MERMAID_HL_RE.lastIndex = 0;
  while ((m = MERMAID_HL_RE.exec(src)) !== null) {
    out += escapeHtml(src.slice(last, m.index));
    const cls = m[1] ? 'mmd-cmt' : m[2] ? 'mmd-str' : m[3] ? 'mmd-op' : m[4] ? 'mmd-kwd' : 'mmd-num';
    out += '<span class="' + cls + '">' + escapeHtml(m[0]) + '</span>';
    last = m.index + m[0].length;
  }
  return out + escapeHtml(src.slice(last));
}

function detectMermaidTitle(code) {
  const lines = String(code || '').split(/\r?\n/);
  let inFrontmatter = false;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    if (line === '---') { inFrontmatter = !inFrontmatter; continue; }
    if (inFrontmatter) continue;
    if (line.startsWith('%%')) continue;
    if (/^(?:flowchart|graph)\b/i.test(line)) return '流程图';
    if (/^sequenceDiagram\b/i.test(line)) return '时序图';
    if (/^classDiagram\b/i.test(line)) return '类图';
    if (/^stateDiagram(?:-v2)?\b/i.test(line)) return '状态图';
    if (/^erDiagram\b/i.test(line)) return 'ER 图';
    if (/^gantt\b/i.test(line)) return '甘特图';
    if (/^pie\b/i.test(line)) return '饼图';
    if (/^mindmap\b/i.test(line)) return '思维导图';
    if (/^timeline\b/i.test(line)) return '时间线';
    if (/^gitGraph\b/i.test(line)) return 'Git 分支图';
    if (/^journey\b/i.test(line)) return '用户旅程图';
    if (/^quadrantChart\b/i.test(line)) return '象限图';
    if (/^xychart-beta\b/i.test(line)) return '图表';
    if (/^(?:architecture-beta|C4Context|C4Container|C4Component|C4Dynamic|C4Deployment)\b/i.test(line)) return '架构图';
    break;
  }
  return 'Mermaid 图表';
}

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

function downloadBlob(text, mime, filename) {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function createChatRich(ctx) {
  const toast = ctx.toast || function () {};
  const copyText = ctx.copyText;
  const flashCopied = ctx.flashCopied || function () {};

  function applyManualWidth(wrap, widthPx) {
    const resetBtn = wrap.querySelector('.btn-mermaid-reset');
    if (widthPx == null) {
      wrap._mermaidWidth = null;
      wrap.style.width = '';
      if (resetBtn) resetBtn.hidden = true;
      return;
    }
    const host = wrap.parentElement;
    const maxW = Math.max(280, (host && host.clientWidth) ? host.clientWidth : 900);
    const clamped = Math.round(Math.max(260, Math.min(maxW, widthPx)));
    wrap._mermaidWidth = clamped;
    wrap.style.width = clamped + 'px';
    if (resetBtn) resetBtn.hidden = false;
  }

  function setMermaidMode(wrap, mode) {
    const ready = wrap.dataset.mermaidReady === '1';
    const showDiagram = mode !== 'code' && ready;
    wrap.dataset.mermaidView = showDiagram ? 'diagram' : 'code';
    wrap.classList.toggle('visual-source-mode', !showDiagram);

    const stage = wrap.querySelector('.mermaid-stage');
    const pre = wrap.querySelector('pre.mermaid-source');
    const modeBtn = wrap.querySelector('.btn-mermaid-mode');
    const wrapBtn = wrap.querySelector('.btn-wrap');
    const dlBtn = wrap.querySelector('.btn-mermaid-dl');
    const zoomBtn = wrap.querySelector('.btn-mermaid-zoom');
    const resizeHandle = wrap.querySelector('.visual-page-resize');
    const resetBtn = wrap.querySelector('.btn-mermaid-reset');

    if (stage) stage.hidden = !showDiagram;
    if (pre) pre.hidden = showDiagram;
    if (wrapBtn) wrapBtn.hidden = showDiagram;
    if (dlBtn) dlBtn.hidden = showDiagram;
    if (zoomBtn) zoomBtn.hidden = !ready;
    if (resizeHandle) resizeHandle.hidden = !showDiagram;
    if (resetBtn) resetBtn.hidden = !showDiagram || wrap._mermaidWidth == null;
    if (!showDiagram) {
      wrap.style.width = '';
    } else if (wrap._mermaidWidth != null) {
      applyManualWidth(wrap, wrap._mermaidWidth);
    }
    if (modeBtn) {
      modeBtn.hidden = !ready;
      modeBtn.innerHTML = showDiagram
        ? svgIcon('code') + '<span>源码</span>'
        : svgIcon('diagram') + '<span>预览</span>';
      modeBtn.title = showDiagram ? '查看 Mermaid 源码' : '返回图表预览';
      modeBtn.setAttribute('aria-label', showDiagram ? '源码' : '预览');
      modeBtn.setAttribute('aria-pressed', String(!showDiagram));
    }
  }

  function openMermaidModal(wrap) {
    const svgHtml = wrap._mermaidSvg;
    if (!svgHtml) {
      toast('图表尚未渲染完成');
      return;
    }
    const diagramTitle = wrap._mermaidTitle || 'Mermaid 图表';
    if (previewDialog && previewDialog.open) previewDialog.close();
    if (!previewDialog) {
      previewDialog = document.createElement('dialog');
      previewDialog.id = 'mermaid-preview-dialog';
      previewDialog.className = 'mermaid-modal';
      previewDialog.setAttribute('aria-label', '图表预览');
      previewDialog.innerHTML =
        '<div class="mermaid-modal-bar">' +
          '<strong class="mermaid-modal-title">Mermaid 图表</strong>' +
          '<div class="mermaid-modal-tools">' +
            '<button type="button" class="mermaid-modal-btn" data-act="out" title="缩小" aria-label="缩小">−</button>' +
            '<span class="mermaid-modal-zoom" aria-live="polite">100%</span>' +
            '<button type="button" class="mermaid-modal-btn" data-act="in" title="放大" aria-label="放大">+</button>' +
            '<button type="button" class="mermaid-modal-btn" data-act="reset" title="重置视图" aria-label="重置视图">1:1</button>' +
            '<button type="button" class="mermaid-modal-btn" data-act="copy" title="复制 SVG" aria-label="复制 SVG">' + svgIcon('copy') + '<span>复制 SVG</span></button>' +
            '<button type="button" class="mermaid-modal-btn" data-act="dl" title="下载 SVG" aria-label="下载 SVG">' + svgIcon('down') + '<span>下载 SVG</span></button>' +
            '<button type="button" class="mermaid-modal-btn mermaid-modal-close" data-act="close" title="关闭 (Esc)" aria-label="关闭">' + svgIcon('close') + '</button>' +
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
          downloadBlob(raw, 'image/svg+xml;charset=utf-8', 'diagram.svg');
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
    const titleEl = previewDialog.querySelector('.mermaid-modal-title');
    if (titleEl) titleEl.textContent = diagramTitle;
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
    const phase = wrap.querySelector('.visual-page-phase');

    const cached = mermaidCache.get(cacheKey);
    if (cached) {
      wrap._mermaidSvg = cached;
      wrap.dataset.mermaidKey = cacheKey;
      wrap.dataset.mermaidReady = '1';
      wrap.classList.remove('visual-page-loading', 'visual-page-error');
      wrap.classList.add('visual-page-ready');
      wrap.setAttribute('aria-busy', 'false');
      if (stage) stage.innerHTML = cached;
      if (phase) { phase.hidden = true; phase.textContent = ''; }
      setMermaidMode(wrap, wrap.dataset.mermaidView === 'code' ? 'code' : 'diagram');
      return;
    }

    wrap.classList.add('visual-page-loading');
    wrap.classList.remove('visual-page-error');
    wrap.setAttribute('aria-busy', 'true');
    if (phase) {
      phase.textContent = '渲染中…';
      phase.hidden = false;
    }

    try {
      const mermaid = await loadMermaid();
      if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
      ensureMermaidTheme(mermaid);

      // 流式输出尚未闭合或语法不合法时先静默保留高亮源码，不弹破坏排版的报错图。
      if (typeof mermaid.parse === 'function') {
        const ok = await mermaid.parse(code, { suppressErrors: true });
        if (!ok) {
          if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
          wrap.dataset.mermaidReady = '0';
          wrap.classList.remove('visual-page-loading', 'visual-page-ready');
          wrap.classList.add('visual-page-error');
          wrap.setAttribute('aria-busy', 'false');
          if (phase) {
            phase.textContent = '语法未完成 · 已显示源码';
            phase.hidden = false;
          }
          setMermaidMode(wrap, 'code');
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
        wrap.classList.remove('visual-page-loading', 'visual-page-error');
        wrap.classList.add('visual-page-ready');
        wrap.setAttribute('aria-busy', 'false');
        if (stage) stage.innerHTML = svg;
        if (phase) { phase.hidden = true; phase.textContent = ''; }
        setMermaidMode(wrap, wrap.dataset.mermaidView === 'code' ? 'code' : 'diagram');
      } finally {
        if (uid) cleanupStrayMermaidErrors(uid);
      }
    } catch (err) {
      if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
      wrap.dataset.mermaidReady = '0';
      wrap.classList.remove('visual-page-loading', 'visual-page-ready');
      wrap.classList.add('visual-page-error');
      wrap.setAttribute('aria-busy', 'false');
      if (phase) {
        phase.textContent = '渲染失败 · 已显示源码';
        phase.hidden = false;
      }
      setMermaidMode(wrap, 'code');
    }
  }

  function installResizeHandle(wrap, handle) {
    let drag = null;
    handle.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || wrap.dataset.mermaidView === 'code') return;
      e.preventDefault();
      drag = { id: e.pointerId, startX: e.clientX, startW: wrap.getBoundingClientRect().width };
      wrap.classList.add('visual-page-resizing');
      handle.setPointerCapture(e.pointerId);
    });
    handle.addEventListener('pointermove', (e) => {
      if (!drag || e.pointerId !== drag.id) return;
      e.preventDefault();
      applyManualWidth(wrap, drag.startW + (e.clientX - drag.startX));
    });
    const endDrag = (e) => {
      if (!drag || e.pointerId !== drag.id) return;
      drag = null;
      wrap.classList.remove('visual-page-resizing');
      if (handle.hasPointerCapture(e.pointerId)) handle.releasePointerCapture(e.pointerId);
    };
    handle.addEventListener('pointerup', endDrag);
    handle.addEventListener('pointercancel', endDrag);
    handle.addEventListener('lostpointercapture', endDrag);
    handle.addEventListener('dblclick', () => applyManualWidth(wrap, null));
    handle.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        e.preventDefault();
        const curW = wrap.getBoundingClientRect().width;
        applyManualWidth(wrap, curW + (e.key === 'ArrowRight' ? 40 : -40));
      } else if (e.key === 'Home') {
        e.preventDefault();
        applyManualWidth(wrap, null);
      }
    });
  }

  function enhanceMermaidBlock(wrap, role) {
    if (!wrap || wrap.dataset.mermaidInit === '1') return;
    if (role === 'user' || role === 'token') return;
    if (wrap.closest && wrap.closest('.bubble.user, .msg-row.user, .literal-diagnostic')) return;
    wrap.dataset.mermaidInit = '1';
    wrap.classList.add('visual-page', 'visual-page-loading', 'mermaid-wrap');
    wrap.setAttribute('role', 'region');
    wrap.setAttribute('aria-busy', 'true');

    const rawCode = String(wrap._codeText || '');
    const titleText = detectMermaidTitle(rawCode);
    wrap._mermaidTitle = titleText;
    wrap.setAttribute('aria-label', titleText);

    // Replace dark code-header with unified visual-page card header + clear labeled actions.
    const oldHeader = wrap.querySelector(':scope > .code-header');
    if (oldHeader) oldHeader.remove();

    const header = document.createElement('header');
    const identity = document.createElement('span');
    identity.className = 'visual-page-identity';
    const title = document.createElement('strong');
    title.textContent = titleText;
    const phase = document.createElement('span');
    phase.className = 'visual-page-phase';
    phase.setAttribute('role', 'status');
    phase.textContent = '渲染中…';
    identity.append(title, phase);

    const controls = document.createElement('div');
    controls.className = 'mermaid-controls';

    const wrapBtn = document.createElement('button');
    wrapBtn.type = 'button';
    wrapBtn.className = 'code-btn btn-wrap';
    wrapBtn.innerHTML = svgIcon('wrap') + '<span>换行</span>';
    wrapBtn.title = '切换自动换行';
    wrapBtn.setAttribute('aria-label', '切换自动换行');
    wrapBtn.hidden = true;

    const dlBtn = document.createElement('button');
    dlBtn.type = 'button';
    dlBtn.className = 'code-btn btn-mermaid-dl';
    dlBtn.innerHTML = svgIcon('down') + '<span>下载</span>';
    dlBtn.title = '下载 Mermaid 源码';
    dlBtn.setAttribute('aria-label', '下载源码');
    dlBtn.hidden = true;

    const modeBtn = document.createElement('button');
    modeBtn.type = 'button';
    modeBtn.className = 'code-btn btn-mermaid-mode';
    modeBtn.innerHTML = svgIcon('code') + '<span>源码</span>';
    modeBtn.title = '查看 Mermaid 源码';
    modeBtn.setAttribute('aria-label', '源码');
    modeBtn.setAttribute('aria-pressed', 'false');
    modeBtn.hidden = true;

    // Copy stays visible in both diagram and source modes so copying is always one click away.
    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'code-btn btn-copy';
    copyBtn.innerHTML = svgIcon('copy') + '<span>复制</span>';
    copyBtn.title = '复制 Mermaid 源码';
    copyBtn.setAttribute('aria-label', '复制源码');

    const resetBtn = document.createElement('button');
    resetBtn.type = 'button';
    resetBtn.className = 'code-btn visual-page-icon btn-mermaid-reset';
    resetBtn.innerHTML = CARD_RESET_ICON;
    resetBtn.title = '恢复自动宽度';
    resetBtn.setAttribute('aria-label', '恢复自动宽度');
    resetBtn.hidden = true;

    const zoomBtn = document.createElement('button');
    zoomBtn.type = 'button';
    zoomBtn.className = 'code-btn btn-mermaid-zoom';
    zoomBtn.innerHTML = CARD_EXPAND_ICON + '<span>展开</span>';
    zoomBtn.title = '展开大图预览';
    zoomBtn.setAttribute('aria-label', '展开预览');
    zoomBtn.hidden = true;

    controls.append(wrapBtn, dlBtn, modeBtn, copyBtn, resetBtn, zoomBtn);
    header.append(identity, controls);

    const viewport = document.createElement('div');
    viewport.className = 'visual-page-viewport mermaid-viewport';

    const stage = document.createElement('div');
    stage.className = 'mermaid-stage';
    stage.hidden = true;
    stage.title = '双击展开大图';
    stage.addEventListener('dblclick', () => openMermaidModal(wrap));

    let pre = wrap.querySelector(':scope > pre');
    if (!pre) {
      pre = document.createElement('pre');
      pre.dataset.enhanced = '1';
    }
    pre.classList.add('visual-page-source', 'mermaid-source');
    const codeEl = document.createElement('code');
    if (rawCode.length > 20000) codeEl.textContent = rawCode;
    else codeEl.innerHTML = highlightMermaidCode(rawCode);
    pre.replaceChildren(codeEl);

    const resizeHandle = document.createElement('div');
    resizeHandle.className = 'visual-page-resize';
    resizeHandle.setAttribute('role', 'separator');
    resizeHandle.setAttribute('aria-orientation', 'vertical');
    resizeHandle.tabIndex = 0;
    resizeHandle.title = '按住右侧边缘拖拽调整图表宽度，双击恢复自动宽度';
    resizeHandle.setAttribute('aria-label', '拖拽调整图表宽度');
    resizeHandle.hidden = true;
    installResizeHandle(wrap, resizeHandle);

    viewport.append(stage, pre);
    wrap.replaceChildren(header, viewport, resizeHandle);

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
    if (btn.classList.contains('btn-mermaid-reset')) {
      applyManualWidth(wrap, null);
      return true;
    }
    if (btn.classList.contains('btn-mermaid-dl')) {
      const raw = String(wrap._codeText || '');
      if (raw) downloadBlob(raw, 'text/plain;charset=utf-8', 'diagram.mmd');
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
