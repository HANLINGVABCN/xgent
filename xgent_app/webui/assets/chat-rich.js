/* Local KaTeX math rendering and Mermaid cards sharing the exact .visual-page shell with HTML/SVG. */
import {escapeHtml, splitMathSegments} from './chat-view.js';

const MATH_SKIP_SELECTOR = 'pre, code, script, style, textarea, svg, math, .code-block-wrap, blockquote.pb, .token-hud, .visual-output-slot, .katex, .xg-math-src, .mermaid-stage, .literal-diagnostic';
const MERMAID_CACHE_MAX = 80;
const mermaidCache = new Map();
let mermaidLoader = null;
let mermaidSeq = 0;
let mermaidThemeApplied = '';

// Identical icon geometry to visual-pages.js so HTML, SVG, and Mermaid headers match pixel-for-pixel.
const vpIcon = (path) =>
  '<svg class="icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' + path + '"/></svg>';
const CODE_ICON = vpIcon('M8 6 2 12l6 6m8-12 6 6-6 6');
const PREVIEW_ICON = '<svg class="icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 12s3.5-6.5 9.5-6.5S21.5 12 21.5 12s-3.5 6.5-9.5 6.5S2.5 12 2.5 12Z"/><circle cx="12" cy="12" r="2.7"/></svg>';
const COPY_ICON = '<svg class="icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9.2" y="9.2" width="11.3" height="11.3" rx="2.8"/><path d="M5.6 14.8H5a2.5 2.5 0 0 1-2.5-2.5V5a2.5 2.5 0 0 1 2.5-2.5h7.3A2.5 2.5 0 0 1 14.8 5v.6"/></svg>';
const WRAP_ICON = vpIcon('M4 6h16M4 12h13a3 3 0 0 1 0 6H11m2-3-3 3 3 3M4 18h3');
const DOWNLOAD_ICON = vpIcon('M12 4.8v14.4M6 13.2l6 6 6-6');
const EXPAND_ICON = vpIcon('M5 19 19 5M5 13v6h6M13 5h6v6');
const COLLAPSE_ICON = vpIcon('m5 19 6-6M5 13h6v6m8-14-6 6M13 5v6h6');
const RESET_ICON = vpIcon('M3 10a9 9 0 1 1 2 8M3 4v6h6');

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
    const cls = m[1] ? 'vp-hl-cmt' : m[2] ? 'vp-hl-str' : m[3] ? 'vp-hl-op' : m[4] ? 'vp-hl-kwd' : 'vp-hl-num';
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
  const palette = document.documentElement.dataset.palette || 'neon';
  return (isDarkTheme() ? 'dark' : 'light') + ':' + palette;
}

function readCssToken(name, fallback) {
  const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return val || fallback;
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
  const dark = isDarkTheme();
  const bg = readCssToken('--bg', dark ? '#111215' : '#faf9f7');
  const surface = readCssToken('--surface', dark ? '#181a1f' : '#ffffff');
  const surface2 = readCssToken('--surface-2', dark ? '#1f2229' : '#f3f2ee');
  const text = readCssToken('--text', dark ? '#f0f1f4' : '#1a1918');
  const text2 = readCssToken('--text-2', dark ? '#9da3b0' : '#57544f');
  const line = readCssToken('--line', dark ? '#2a2e38' : '#e6e3dc');
  const line2 = readCssToken('--line-2', dark ? '#3a404e' : '#d5d1c8');
  const accent = readCssToken('--accent', dark ? '#818cf8' : '#4338ca');
  const accentSoft = readCssToken('--accent-soft', dark ? '#23263a' : '#eef0ff');

  mermaid.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    suppressErrorRendering: true,
    theme: 'base',
    themeVariables: {
      darkMode: dark,
      background: 'transparent',
      fontFamily: '"PingFang SC", "HarmonyOS Sans SC", "MiSans", "Noto Sans SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif',
      fontSize: '13.5px',
      primaryColor: surface,
      primaryTextColor: text,
      primaryBorderColor: line2,
      secondaryColor: surface2,
      secondaryTextColor: text,
      secondaryBorderColor: line2,
      tertiaryColor: dark ? bg : '#f8f7f4',
      tertiaryTextColor: text2,
      tertiaryBorderColor: line,
      lineColor: text2,
      textColor: text,
      mainBkg: surface,
      nodeBorder: line2,
      clusterBkg: dark ? bg : '#f6f5f1',
      clusterBorder: line2,
      defaultLinkColor: text2,
      titleColor: text,
      edgeLabelBackground: surface2,
      actorBkg: surface,
      actorBorder: line2,
      actorTextColor: text,
      actorLineColor: line2,
      signalColor: text2,
      signalTextColor: text,
      labelBoxBkgColor: surface,
      labelBoxBorderColor: line,
      labelTextColor: text,
      loopTextColor: text2,
      noteBkgColor: accentSoft,
      noteBorderColor: accent,
      noteTextColor: text,
      activationBkgColor: surface2,
      activationBorderColor: line2,
      sequenceNumberColor: dark ? '#111215' : '#ffffff',
      sectionBkgColor: dark ? '#181a1f' : '#ffffff',
      altSectionBkgColor: dark ? '#15171c' : '#f7f6f2',
      sectionBkgColor2: dark ? '#15171c' : '#f7f6f2',
      gridColor: line,
      todayLineColor: dark ? '#f87171' : '#e11d48',
      taskBkgColor: dark ? '#2d3350' : '#dbeafe',
      taskBorderColor: dark ? '#6366f1' : '#60a5fa',
      taskTextColor: text,
      taskTextDarkColor: text,
      taskTextOutsideColor: text,
      taskTextLightColor: dark ? '#f8fafc' : '#1e293b',
      activeTaskBkgColor: accentSoft,
      activeTaskBorderColor: accent,
      doneTaskBkgColor: dark ? '#262933' : '#e6e4de',
      doneTaskBorderColor: line2,
      critBkgColor: dark ? '#4c1d24' : '#fee2e2',
      critBorderColor: dark ? '#f87171' : '#ef4444',
    },
    flowchart: { useMaxWidth: false, curve: 'basis', padding: 14, nodeSpacing: 44, rankSpacing: 52 },
    sequence: { useMaxWidth: false, actorMargin: 56, boxMargin: 10, messageMargin: 36, mirrorActors: true },
    class: { useMaxWidth: false },
    state: { useMaxWidth: false },
    er: { useMaxWidth: false },
    gantt: {
      useMaxWidth: false,
      useWidth: 860,
      leftPadding: 115,
      rightPadding: 80,
      topPadding: 54,
      barHeight: 24,
      barGap: 6,
      fontSize: 12,
      sectionFontSize: 12,
      titleTopMargin: 22,
    },
    journey: { useMaxWidth: false },
    gitGraph: { useMaxWidth: false },
    pie: { useMaxWidth: false },
    timeline: { useMaxWidth: false },
    mindmap: { useMaxWidth: false },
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

function measureSvgNaturalSize(svgEl) {
  if (!svgEl) return { width: 0, height: 0 };
  const vb = (svgEl.getAttribute('viewBox') || '').trim().split(/[\s,]+/).map(Number);
  if (vb.length === 4 && Number.isFinite(vb[2]) && vb[2] > 0 && Number.isFinite(vb[3]) && vb[3] > 0) {
    return { width: vb[2], height: vb[3] };
  }
  const wAttr = svgEl.getAttribute('width') || '';
  const hAttr = svgEl.getAttribute('height') || '';
  const w = /%/.test(wAttr) ? NaN : parseFloat(wAttr);
  const h = /%/.test(hAttr) ? NaN : parseFloat(hAttr);
  if (Number.isFinite(w) && w > 0 && Number.isFinite(h) && h > 0) {
    return { width: w, height: h };
  }
  const rect = svgEl.getBoundingClientRect();
  return {
    width: rect && rect.width > 0 ? rect.width : 0,
    height: rect && rect.height > 0 ? rect.height : 0,
  };
}

export function createChatRich(ctx) {
  const toast = ctx.toast || function () {};

  function updateDownloadLink(wrap) {
    const dlLink = wrap.querySelector('.vp-download');
    if (!dlLink) return;
    const sourceMode = wrap.dataset.mermaidView === 'code';
    const ready = wrap.dataset.mermaidReady === '1';
    const content = (sourceMode || !ready) ? String(wrap._codeText || '') : String(wrap._mermaidSvg || '');
    const mime = (sourceMode || !ready) ? 'text/plain;charset=utf-8' : 'image/svg+xml;charset=utf-8';
    const filename = (sourceMode || !ready) ? 'diagram.mmd' : 'diagram.svg';
    const key = filename + ':' + content.length + ':' + (content.slice(0, 32));
    dlLink.download = filename;
    dlLink.title = (sourceMode || !ready) ? '下载 Mermaid 源码' : '下载 SVG 图像';
    dlLink.hidden = !content;
    if (wrap._dlKey !== key) {
      if (wrap._dlUrl) { URL.revokeObjectURL(wrap._dlUrl); wrap._dlUrl = null; }
      wrap._dlKey = key;
      if (content) {
        wrap._dlUrl = URL.createObjectURL(new Blob([content], { type: mime }));
        dlLink.href = wrap._dlUrl;
      } else {
        dlLink.removeAttribute('href');
      }
    }
  }

  function applyCardTransform(wrap) {
    const canvas = wrap.querySelector('.mermaid-canvas');
    const zoomReset = wrap.querySelector('.vp-zoom-reset');
    const zoomGroup = wrap.querySelector('.visual-zoom-group');
    const expanded = wrap.classList.contains('visual-page-expanded');
    const showDiagram = wrap.dataset.mermaidView !== 'code' && wrap.dataset.mermaidReady === '1';
    const zoom = wrap._mmdZoom || 1;
    const tx = wrap._mmdPanX || 0;
    const ty = wrap._mmdPanY || 0;
    if (zoomGroup) zoomGroup.hidden = !(expanded && showDiagram);
    if (zoomReset) zoomReset.textContent = Math.round(zoom * 100) + '%';
    if (canvas) {
      canvas.style.transform = expanded && showDiagram
        ? 'translate(' + tx + 'px,' + ty + 'px) scale(' + zoom + ')'
        : '';
    }
  }

  function resetZoom(wrap) {
    wrap._mmdZoom = 1;
    wrap._mmdPanX = 0;
    wrap._mmdPanY = 0;
    applyCardTransform(wrap);
  }

  function setZoom(wrap, next) {
    wrap._mmdZoom = Math.max(0.3, Math.min(4, Math.round(next * 100) / 100));
    applyCardTransform(wrap);
  }

  function syncCardLayout(wrap) {
    const expanded = wrap.classList.contains('visual-page-expanded');
    const sourceMode = wrap.dataset.mermaidView === 'code';
    const host = wrap.parentElement;
    const available = Math.max(260, (host && host.clientWidth) ? host.clientWidth : (innerWidth - 40));
    const stage = wrap.querySelector('.mermaid-stage');
    const svgEl = wrap.querySelector('.mermaid-canvas svg');
    const natW = wrap._naturalWidth || 0;
    const natH = wrap._naturalHeight || 0;
    const padX = 36;
    let effectiveWidth = available;

    if (!expanded) {
      if (sourceMode) {
        effectiveWidth = Math.min(available, 680);
        wrap.style.width = effectiveWidth + 'px';
      } else if (natW > 0 && natH > 0) {
        // Keep Mermaid text sharp at 1:1 natural scale (shrinking only if wider than bubble,
        // and gently lifting very small horizontal diagrams without over-stretching tall ones).
        const maxInlineW = Math.max(220, available - padX);
        const liftScale = (natW < 340 && natH < 240)
          ? Math.min(1.5, 360 / natW, 300 / natH)
          : 1;
        const autoTargetW = Math.min(maxInlineW, natW * liftScale);
        const cardW = wrap._mermaidWidth != null
          ? Math.round(Math.max(260, Math.min(available, wrap._mermaidWidth)))
          : Math.min(available, Math.max(Math.min(available, 260), Math.ceil(autoTargetW + padX)));
        effectiveWidth = cardW;
        wrap.style.width = cardW + 'px';
        if (svgEl) {
          const innerW = Math.max(160, cardW - padX);
          const svgW = wrap._mermaidWidth != null ? innerW : Math.min(innerW, autoTargetW);
          const svgH = Math.max(40, Math.round(svgW * (natH / natW)));
          svgEl.style.maxWidth = 'none';
          svgEl.style.width = Math.round(svgW) + 'px';
          svgEl.style.height = svgH + 'px';
        }
      } else {
        effectiveWidth = Math.min(available, 450);
        wrap.style.width = effectiveWidth + 'px';
      }
      if (stage) stage.title = '点击展开大图';
    } else {
      wrap.style.width = '';
      effectiveWidth = wrap.clientWidth || innerWidth;
      if (!sourceMode && svgEl && natW > 0 && natH > 0 && stage) {
        // Auto-fit Mermaid SVG to fill the fullscreen viewport cleanly, matching SVG/HTML fullscreen behavior.
        const stageW = Math.max(240, (stage.clientWidth || innerWidth) - 48);
        const stageH = Math.max(200, (stage.clientHeight || (innerHeight - 68)) - 48);
        const fitScale = Math.min(stageW / natW, stageH / natH);
        const fitW = Math.max(160, Math.round(natW * fitScale));
        const fitH = Math.max(80, Math.round(natH * fitScale));
        svgEl.style.maxWidth = 'none';
        svgEl.style.width = fitW + 'px';
        svgEl.style.height = fitH + 'px';
      }
      if (stage) stage.title = '滚轮缩放，拖拽平移，双击重置 100%';
    }
    const compactThreshold = expanded ? 580 : 0;
    wrap.classList.toggle('visual-page-compact-bar', expanded && effectiveWidth < compactThreshold);
  }

  function applyManualWidth(wrap, widthPx) {
    const resetBtn = wrap.querySelector('.btn-mermaid-reset');
    if (widthPx == null) {
      wrap._mermaidWidth = null;
      if (resetBtn) resetBtn.hidden = true;
      syncCardLayout(wrap);
      return;
    }
    const host = wrap.parentElement;
    const maxW = Math.max(260, (host && host.clientWidth) ? host.clientWidth : 900);
    wrap._mermaidWidth = Math.round(Math.max(240, Math.min(maxW, widthPx)));
    if (resetBtn) resetBtn.hidden = false;
    syncCardLayout(wrap);
  }

  function setMermaidMode(wrap, mode) {
    const ready = wrap.dataset.mermaidReady === '1';
    const showDiagram = mode !== 'code' && ready;
    const expanded = wrap.classList.contains('visual-page-expanded');
    wrap.dataset.mermaidView = showDiagram ? 'diagram' : 'code';
    wrap.classList.toggle('visual-source-mode', !showDiagram);

    const stage = wrap.querySelector('.mermaid-stage');
    const pre = wrap.querySelector('pre.mermaid-source');
    const modeBtn = wrap.querySelector('.btn-mermaid-mode');
    const wrapBtn = wrap.querySelector('.btn-wrap');
    const expandBtn = wrap.querySelector('.btn-mermaid-zoom');
    const resizeHandle = wrap.querySelector('.visual-page-resize');
    const resetBtn = wrap.querySelector('.btn-mermaid-reset');

    if (stage) stage.hidden = !showDiagram;
    if (pre) pre.hidden = showDiagram;
    if (wrapBtn) wrapBtn.hidden = showDiagram;
    if (expandBtn) expandBtn.hidden = !ready;
    if (resizeHandle) resizeHandle.hidden = !showDiagram || expanded;
    if (resetBtn) resetBtn.hidden = !showDiagram || expanded || wrap._mermaidWidth == null;
    if (modeBtn) {
      modeBtn.hidden = !ready;
      modeBtn.innerHTML = showDiagram
        ? CODE_ICON + '<span>源码</span>'
        : PREVIEW_ICON + '<span>预览</span>';
      modeBtn.title = showDiagram ? '查看源码' : '返回预览';
      modeBtn.setAttribute('aria-label', showDiagram ? '源码' : '预览');
      modeBtn.setAttribute('aria-pressed', String(!showDiagram));
    }
    updateDownloadLink(wrap);
    applyCardTransform(wrap);
    syncCardLayout(wrap);
  }

  function setExpanded(wrap, value, fromHistory = false) {
    if (value && wrap.dataset.mermaidReady !== '1') {
      toast('图表尚未渲染完成');
      return;
    }
    const next = !!value;
    if (wrap.classList.contains('visual-page-expanded') === next) return;
    wrap.classList.toggle('visual-page-expanded', next);
    wrap.setAttribute('role', next ? 'dialog' : 'region');
    wrap.setAttribute('aria-modal', String(next));
    const expandBtn = wrap.querySelector('.btn-mermaid-zoom');
    if (expandBtn) {
      expandBtn.innerHTML = next ? (COLLAPSE_ICON + '<span>关闭</span>') : (EXPAND_ICON + '<span>展开</span>');
      expandBtn.title = next ? '关闭页面' : '展开页面';
      expandBtn.setAttribute('aria-label', next ? '关闭页面' : '展开页面');
      expandBtn.setAttribute('aria-expanded', String(next));
    }
    if (next) {
      resetZoom(wrap);
      setMermaidMode(wrap, wrap.dataset.mermaidView === 'code' ? 'code' : 'diagram');
      requestAnimationFrame(() => syncCardLayout(wrap));
      wrap._prevFocus = document.activeElement;
      expandBtn?.focus({ preventScroll: true });
      if (fromHistory !== true && !wrap._modalHistoryId) {
        wrap._modalHistoryId = window.__xgentFullscreenBack?.push((viaBack) => setExpanded(wrap, false, viaBack === true)) || null;
      }
    } else {
      const mid = wrap._modalHistoryId;
      wrap._modalHistoryId = null;
      if (mid) window.__xgentFullscreenBack?.release(mid, fromHistory !== true);
      resetZoom(wrap);
      setMermaidMode(wrap, wrap.dataset.mermaidView === 'code' ? 'code' : 'diagram');
      wrap._prevFocus?.focus?.({ preventScroll: true });
      wrap._prevFocus = null;
    }
  }

  async function renderMermaidWrap(wrap, force) {
    if (!wrap || !wrap.isConnected) return;
    const code = String(wrap._codeText || '').trim();
    if (!code) return;
    const theme = currentMermaidTheme();
    const cacheKey = theme + '\n' + code;
    if (!force && wrap.dataset.mermaidKey === cacheKey && wrap.dataset.mermaidReady === '1') return;

    const seq = (wrap._mermaidSeq = (wrap._mermaidSeq || 0) + 1);
    const canvas = wrap.querySelector('.mermaid-canvas');
    const phase = wrap.querySelector('.visual-page-phase');

    const applySvg = (svg) => {
      wrap._mermaidSvg = svg;
      wrap.dataset.mermaidKey = cacheKey;
      wrap.dataset.mermaidReady = '1';
      wrap.classList.remove('visual-page-loading', 'visual-page-error');
      wrap.classList.add('visual-page-ready');
      wrap.setAttribute('aria-busy', 'false');
      if (canvas) {
        canvas.innerHTML = svg;
        const svgEl = canvas.querySelector('svg');
        const dims = measureSvgNaturalSize(svgEl);
        wrap._naturalWidth = dims.width;
        wrap._naturalHeight = dims.height;
      }
      if (phase) { phase.hidden = true; phase.textContent = ''; }
      setMermaidMode(wrap, wrap.dataset.mermaidView === 'code' ? 'code' : 'diagram');
    };

    const cached = mermaidCache.get(cacheKey);
    if (cached) {
      applySvg(cached);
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
      let sandbox = null;
      try {
        uid = 'xg-mmd-' + (++mermaidSeq);
        // Provide a generously sized offscreen container so container-width-driven
        // Mermaid diagrams (e.g. gantt, timeline, journey) never collapse into a narrow strip.
        sandbox = document.createElement('div');
        sandbox.style.cssText = 'position:fixed;left:-99999px;top:0;width:860px;visibility:hidden;pointer-events:none;';
        document.body.appendChild(sandbox);
        const rendered = await mermaid.render(uid, code, sandbox);
        cleanupStrayMermaidErrors(uid);
        if (seq !== wrap._mermaidSeq || !wrap.isConnected) return;
        const svg = rendered && typeof rendered.svg === 'string' ? rendered.svg : '';
        if (!svg) throw new Error('空 SVG 输出');

        rememberMermaidSvg(cacheKey, svg);
        applySvg(svg);
      } finally {
        if (sandbox && sandbox.parentNode) sandbox.remove();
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
      if (e.button !== 0 || wrap.dataset.mermaidView === 'code' || wrap.classList.contains('visual-page-expanded')) return;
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

  function installStageInteractions(wrap, stage) {
    let drag = null;
    stage.addEventListener('click', () => {
      if (wrap.classList.contains('visual-page-expanded')) return;
      if (String(window.getSelection() || '').length) return;
      setExpanded(wrap, true);
    });
    stage.addEventListener('dblclick', () => {
      if (wrap.classList.contains('visual-page-expanded')) resetZoom(wrap);
    });
    stage.addEventListener('wheel', (e) => {
      if (!wrap.classList.contains('visual-page-expanded')) return;
      e.preventDefault();
      const cur = wrap._mmdZoom || 1;
      setZoom(wrap, cur + (e.deltaY < 0 ? 0.15 : -0.15));
    }, { passive: false });
    stage.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || !wrap.classList.contains('visual-page-expanded')) return;
      e.preventDefault();
      drag = { id: e.pointerId, x: e.clientX - (wrap._mmdPanX || 0), y: e.clientY - (wrap._mmdPanY || 0) };
      stage.classList.add('dragging');
      stage.setPointerCapture(e.pointerId);
    });
    stage.addEventListener('pointermove', (e) => {
      if (!drag || e.pointerId !== drag.id) return;
      wrap._mmdPanX = e.clientX - drag.x;
      wrap._mmdPanY = e.clientY - drag.y;
      applyCardTransform(wrap);
    });
    const endDrag = (e) => {
      if (!drag || e.pointerId !== drag.id) return;
      drag = null;
      stage.classList.remove('dragging');
      if (stage.hasPointerCapture(e.pointerId)) stage.releasePointerCapture(e.pointerId);
    };
    stage.addEventListener('pointerup', endDrag);
    stage.addEventListener('pointercancel', endDrag);
    stage.addEventListener('lostpointercapture', endDrag);
  }

  function enhanceMermaidBlock(wrap, role) {
    if (!wrap || wrap.dataset.mermaidInit === '1') return;
    if (role === 'user' || role === 'token') return;
    if (wrap.closest && wrap.closest('.bubble.user, .msg-row.user, .literal-diagnostic')) return;
    wrap.dataset.mermaidInit = '1';
    wrap.classList.add('visual-page', 'visual-page-loading', 'mermaid-wrap');
    wrap.setAttribute('role', 'region');
    wrap.setAttribute('aria-busy', 'true');
    wrap._mmdZoom = 1;
    wrap._mmdPanX = 0;
    wrap._mmdPanY = 0;

    const rawCode = String(wrap._codeText || '');
    const titleText = detectMermaidTitle(rawCode);
    wrap._mermaidTitle = titleText;
    wrap.setAttribute('aria-label', titleText);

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
    controls.className = 'visual-page-actions';

    const zoomGroup = document.createElement('span');
    zoomGroup.className = 'visual-zoom-group';
    zoomGroup.hidden = true;
    const zoomOut = document.createElement('button');
    zoomOut.type = 'button';
    zoomOut.className = 'code-btn vp-btn vp-zoom-btn btn-mermaid-zoom-out';
    zoomOut.textContent = '−';
    zoomOut.title = '缩小';
    zoomOut.setAttribute('aria-label', '缩小');
    const zoomReset = document.createElement('button');
    zoomReset.type = 'button';
    zoomReset.className = 'code-btn vp-btn vp-zoom-reset btn-mermaid-zoom-reset';
    zoomReset.textContent = '100%';
    zoomReset.title = '重置缩放';
    zoomReset.setAttribute('aria-label', '重置缩放');
    const zoomIn = document.createElement('button');
    zoomIn.type = 'button';
    zoomIn.className = 'code-btn vp-btn vp-zoom-btn btn-mermaid-zoom-in';
    zoomIn.textContent = '+';
    zoomIn.title = '放大';
    zoomIn.setAttribute('aria-label', '放大');
    zoomGroup.append(zoomOut, zoomReset, zoomIn);

    const wrapBtn = document.createElement('button');
    wrapBtn.type = 'button';
    wrapBtn.className = 'code-btn vp-btn vp-wrap btn-wrap';
    wrapBtn.innerHTML = WRAP_ICON + '<span>换行</span>';
    wrapBtn.title = '切换自动换行';
    wrapBtn.setAttribute('aria-label', '自动换行');
    wrapBtn.hidden = true;

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'code-btn vp-btn vp-copy btn-copy';
    copyBtn.innerHTML = COPY_ICON + '<span>复制</span>';
    copyBtn.title = '复制源码';
    copyBtn.setAttribute('aria-label', '复制');

    const dlLink = document.createElement('a');
    dlLink.className = 'vp-btn vp-download';
    dlLink.innerHTML = DOWNLOAD_ICON + '<span>下载</span>';
    dlLink.title = '下载';
    dlLink.setAttribute('aria-label', '下载');
    dlLink.download = 'diagram.svg';

    const modeBtn = document.createElement('button');
    modeBtn.type = 'button';
    modeBtn.className = 'code-btn vp-btn vp-source btn-mermaid-mode';
    modeBtn.innerHTML = CODE_ICON + '<span>源码</span>';
    modeBtn.title = '查看源码';
    modeBtn.setAttribute('aria-label', '源码');
    modeBtn.setAttribute('aria-pressed', 'false');
    modeBtn.hidden = true;

    const resetBtn = document.createElement('button');
    resetBtn.type = 'button';
    resetBtn.className = 'code-btn vp-btn visual-page-icon vp-reset btn-mermaid-reset';
    resetBtn.innerHTML = RESET_ICON;
    resetBtn.title = '恢复自动大小';
    resetBtn.setAttribute('aria-label', '恢复自动大小');
    resetBtn.hidden = true;

    const expandBtn = document.createElement('button');
    expandBtn.type = 'button';
    expandBtn.className = 'code-btn vp-btn vp-expand btn-mermaid-zoom';
    expandBtn.innerHTML = EXPAND_ICON + '<span>展开</span>';
    expandBtn.title = '展开页面';
    expandBtn.setAttribute('aria-label', '展开页面');
    expandBtn.setAttribute('aria-expanded', 'false');
    expandBtn.hidden = true;

    controls.append(zoomGroup, wrapBtn, copyBtn, dlLink, modeBtn, resetBtn, expandBtn);
    header.append(identity, controls);

    const viewport = document.createElement('div');
    viewport.className = 'visual-page-viewport mermaid-viewport';

    const stage = document.createElement('div');
    stage.className = 'mermaid-stage';
    stage.hidden = true;
    stage.title = '点击展开大图';
    const canvas = document.createElement('div');
    canvas.className = 'mermaid-canvas';
    stage.appendChild(canvas);
    installStageInteractions(wrap, stage);

    let pre = wrap.querySelector(':scope > pre');
    if (!pre) {
      pre = document.createElement('pre');
      pre.dataset.enhanced = '1';
    }
    pre.classList.add('visual-page-source', 'mermaid-source');
    const codeEl = document.createElement('code');
    if (rawCode.length > 30000) codeEl.textContent = rawCode;
    else codeEl.innerHTML = highlightMermaidCode(rawCode);
    pre.replaceChildren(codeEl);

    const resizeHandle = document.createElement('div');
    resizeHandle.className = 'visual-page-resize';
    resizeHandle.setAttribute('role', 'separator');
    resizeHandle.setAttribute('aria-orientation', 'vertical');
    resizeHandle.tabIndex = 0;
    resizeHandle.title = '按住右侧边缘拖拽调整图表宽度，双击恢复自动大小';
    resizeHandle.setAttribute('aria-label', '拖拽等比例调整页面大小');
    resizeHandle.hidden = true;
    installResizeHandle(wrap, resizeHandle);

    viewport.append(stage, pre);
    wrap.replaceChildren(header, viewport, resizeHandle);

    // makeBubble / repaintBubble 会在 enhanceBubbleContent 之后同步将子树挂入 #log，
    // 用微任务延迟启动可保证渲染启动时节点已在活 DOM 中。
    queueMicrotask(() => {
      syncCardLayout(wrap);
      renderMermaidWrap(wrap, false);
    });
  }

  function handleRichClick(btn, wrap) {
    if (!btn || !wrap) return false;
    if (btn.classList.contains('btn-mermaid-mode')) {
      const next = wrap.dataset.mermaidView === 'code' ? 'diagram' : 'code';
      setMermaidMode(wrap, next);
      return true;
    }
    if (btn.classList.contains('btn-mermaid-zoom')) {
      setExpanded(wrap, !wrap.classList.contains('visual-page-expanded'));
      return true;
    }
    if (btn.classList.contains('btn-mermaid-zoom-in')) {
      setZoom(wrap, (wrap._mmdZoom || 1) + 0.25);
      return true;
    }
    if (btn.classList.contains('btn-mermaid-zoom-out')) {
      setZoom(wrap, (wrap._mmdZoom || 1) - 0.25);
      return true;
    }
    if (btn.classList.contains('btn-mermaid-zoom-reset')) {
      resetZoom(wrap);
      return true;
    }
    if (btn.classList.contains('btn-mermaid-reset')) {
      applyManualWidth(wrap, null);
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
  window.addEventListener('resize', () => {
    document.querySelectorAll('.mermaid-wrap').forEach((wrap) => syncCardLayout(wrap));
  });

  return {
    enhanceMath: enhanceMath,
    enhanceMermaidBlock: enhanceMermaidBlock,
    handleRichClick: handleRichClick,
    isModalOpen: function () { return !!document.querySelector('.visual-page-expanded.mermaid-wrap'); },
    closeModal: function () {
      document.querySelectorAll('.visual-page-expanded.mermaid-wrap').forEach((wrap) => setExpanded(wrap, false));
    },
  };
}

export {enhanceMath};
