import {$, el, icon,installDialogDismissal} from './ui.js';
import {appLabels as names} from './navigation.js';
installDialogDismissal();
$('workspace-search-open')?.addEventListener('click', () => $('btn-search')?.click());
const searchShortcut=document.querySelector('.header-search kbd');
if(searchShortcut)searchShortcut.textContent=/Mac|iPhone|iPad/.test(navigator.platform)?'⌘ F':'Ctrl F';
document.querySelector('.skip-link')?.addEventListener('click',event=>{
  event.preventDefault();$(document.body.dataset.page==='chat'?'input':'settings-content')?.focus({preventScroll:true});
});

function updateRoute() {
  const route = document.body.dataset.page || 'chat';
  if ($('workspace-context')) $('workspace-context').textContent = names[route] || names.chat;
  for (const node of document.querySelectorAll('#workspace-settings')) {
    const active = (node.dataset.route || 'settings') === route;
    node.classList.toggle('active', active);
    if (active) node.setAttribute('aria-current', 'page'); else node.removeAttribute('aria-current');
  }
  const skip = document.querySelector('.skip-link');
  if (skip) skip.href = route === 'chat' ? '#input' : '#wb-page';
}
new MutationObserver(updateRoute).observe(document.body, {attributes: true, attributeFilter: ['data-page']});
updateRoute();

// Tooltips are one shared surface. They never observe or rebuild message content.
const touch=matchMedia('(hover: none) and (pointer: coarse)');
const tooltip = el('div', {id: 'workspace-tooltip', role: 'tooltip', hidden: true});
document.body.append(tooltip);
let tooltipTarget = null, tooltipTimer = null;
function hideTooltip() {
  clearTimeout(tooltipTimer);
  tooltip.hidden = true;
  if (tooltipTarget) {
    tooltipTarget.removeAttribute('aria-describedby');
    if (tooltipTarget.dataset.tooltipTitle) {
      tooltipTarget.title = tooltipTarget.dataset.tooltipTitle;
      delete tooltipTarget.dataset.tooltipTitle;
    }
  }
  tooltipTarget = null;
}
function queueTooltip(target) {
  if (!target?.title || target.disabled || touch.matches) return;
  hideTooltip();
  tooltipTarget = target;
  target.dataset.tooltipTitle = target.title;
  target.removeAttribute('title');
  tooltipTimer = setTimeout(() => {
    if (tooltipTarget !== target || !target.isConnected) return;
    tooltip.textContent = target.dataset.tooltipTitle;
    tooltip.hidden = false;
    const rect = target.getBoundingClientRect(), box = tooltip.getBoundingClientRect();
    const above = rect.top > box.height + 16;
    tooltip.style.top = (above ? rect.top - box.height - 8 : rect.bottom + 8) + 'px';
    tooltip.style.left = Math.max(8, Math.min(innerWidth - box.width - 8, rect.left + (rect.width - box.width) / 2)) + 'px';
    target.setAttribute('aria-describedby', 'workspace-tooltip');
  }, 500);
}
const tooltipSelector = '#header button[title],#composer button[title],.conv-icon-button[title]';
document.addEventListener('pointerover', event => {
  const target = event.target.closest(tooltipSelector);
  if (target && !target.contains(event.relatedTarget)) queueTooltip(target);
});
document.addEventListener('pointerout', event => {
  if (tooltipTarget?.contains(event.target) && !tooltipTarget.contains(event.relatedTarget)) hideTooltip();
});
document.addEventListener('focusin', event => { if (event.target.matches(tooltipSelector) && event.target.matches(':focus-visible')) queueTooltip(event.target); });
document.addEventListener('focusout', hideTooltip);
document.addEventListener('pointerdown', hideTooltip, {passive: true});
document.addEventListener('keydown', hideTooltip);
window.addEventListener('resize', hideTooltip);
window.addEventListener('hashchange', hideTooltip);

// Progressive Web App (PWA): register safe pass-through Service Worker and wire home-screen install action.
(function initPwa() {
  if ('serviceWorker' in navigator && window.isSecureContext) {
    navigator.serviceWorker.register('/sw.js', {scope: '/'}).catch(() => {});
  }
  const installBtn = $('btn-install-pwa');
  if (!installBtn) return;
  const isStandalone = () => Boolean(window.navigator.standalone) || matchMedia('(display-mode: standalone)').matches;
  const isIosSafari = /iPhone|iPad|iPod/i.test(navigator.userAgent || '') && !/CriOS|FxiOS|EdgiOS/i.test(navigator.userAgent || '');
  let deferredPrompt = null;

  function syncInstallButton() {
    if (isStandalone()) {
      installBtn.hidden = true;
      return;
    }
    installBtn.hidden = !deferredPrompt && !isIosSafari;
  }

  window.addEventListener('beforeinstallprompt', event => {
    event.preventDefault();
    deferredPrompt = event;
    syncInstallButton();
  });
  window.addEventListener('appinstalled', () => {
    deferredPrompt = null;
    installBtn.hidden = true;
  });

  installBtn.addEventListener('click', async () => {
    window.XGentWorkspaceMenu?.close(false);
    if (deferredPrompt) {
      const promptEvent = deferredPrompt;
      deferredPrompt = null;
      syncInstallButton();
      try {
        await promptEvent.prompt();
        await promptEvent.userChoice;
      } catch {}
      return;
    }
    if (isIosSafari) {
      const dialog = el('dialog', {class: 'conv-dialog', 'aria-label': '添加到主屏幕'});
      const ok = el('button', {type: 'button', class: 'conv-save'}, '知道了');
      ok.addEventListener('click', () => dialog.close());
      dialog.append(
        el('h2', {}, '安装到主屏幕'),
        el('p', {style: 'margin:10px 0 0;line-height:1.7;font-size:13px;color:var(--text-2)'},
          '在 Safari 中点击底部（或地址栏旁）的「分享」按钮，然后选择「添加到主屏幕」，即可作为独立应用全屏打开。'),
        el('div', {class: 'conv-dialog-actions'}, ok),
      );
      dialog.addEventListener('close', () => dialog.remove(), {once: true});
      document.body.append(dialog);
      dialog.showModal();
      ok.focus();
    }
  });
  syncInstallButton();
})();

// Standard touch pull-to-refresh for standalone PWA and mobile web.
(function initPullToRefresh() {
  const shell = $('wb-shell');
  if (!shell) return;
  const ENGAGE_DY = 10;
  const MAX_PULL = 104;
  const DAMP_K = 165;
  const THRESHOLD = 52;
  const spinner = el('span', {class: 'ptr-spinner'}, icon('M20 12a8 8 0 1 1-2.34-5.66L20 8.7M20 4v4.7h-4.7', 'ptr-icon'));
  const indicator = el('div', {id: 'ptr-indicator', class: 'ptr-indicator', 'aria-hidden': 'true'}, spinner);
  const header = $('header');
  if (header && header.parentElement === shell) header.after(indicator);
  else shell.prepend(indicator);

  let state = 'idle'; // idle | armed | pulling | cancelled | refreshing
  let startX = 0;
  let startY = 0;
  let pullDist = 0;
  let wasReady = false;
  let pullCtx = null;
  let reloadTimer = null;
  let safetyTimer = null;

  function hasSelection() {
    try { return Boolean(window.getSelection?.()?.toString().trim()); } catch { return false; }
  }

  function hasBlockingOverlay() {
    if (document.querySelector('dialog[open]')) return true;
    if (document.body.classList.contains('conv-drawer-open')) return true;
    if ($('lightbox')?.classList.contains('open')) return true;
    if ($('terminal-modal')?.classList.contains('open')) return true;
    if ($('settings')?.classList.contains('open')) return true;
    if ($('drop-overlay')?.classList.contains('active')) return true;
    if ($('workspace-menu') && !$('workspace-menu').hidden) return true;
    if ($('conversation-item-menu') && !$('conversation-item-menu').hidden) return true;
    if ($('composer-options-popover') && !$('composer-options-popover').hidden) return true;
    if ($('composer-commands') && !$('composer-commands').hidden) return true;
    if ($('cmd-suggest') && !$('cmd-suggest').classList.contains('hidden')) return true;
    if (window.visualViewport && Math.abs(window.visualViewport.scale - 1) > 0.03) return true;
    if (hasSelection()) return true;
    return false;
  }

  function isHistoryLoadingTop() {
    const wbChat = $('wb-chat');
    return Boolean(wbChat?.classList.contains('history-top') && !wbChat.classList.contains('history-error'));
  }

  function canStartPull(target) {
    if (!shell.contains(target)) return null;
    if (target.closest('#wb-shell > footer, #wb-detail, #search-bar, input, textarea, select, [contenteditable="true"]')) return null;
    for (let node = target; node && node !== shell && node !== document.body; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (style.touchAction === 'none') return null;
      if (node.scrollTop > 1 && /auto|scroll|overlay/.test(style.overflowY)) return null;
    }
    if (target.closest('#header')) return {fromHeader: true, scroller: null};
    const page = document.body.dataset.page || 'chat';
    if (page === 'chat') {
      if (!target.closest('#wb-chat')) return null;
      if (isHistoryLoadingTop()) return null;
      const log = $('log');
      if (log && log.scrollTop > 1) return null;
      return {fromHeader: false, scroller: log};
    }
    if (!target.closest('#wb-page')) return null;
    const content = $('settings-content');
    if (target.closest('#settings-navigation')) return {fromHeader: false, scroller: null};
    if (content && content.scrollTop > 1) return null;
    return {fromHeader: false, scroller: content};
  }

  function renderPull(dist, ready) {
    const progress = Math.min(1, dist / THRESHOLD);
    const y = -40 + dist;
    const opacity = Math.min(1, Math.max(0, (dist - 6) / 26));
    const scale = ready ? 1.04 : 0.76 + 0.24 * progress;
    indicator.style.transform = `translate(-50%, ${y.toFixed(1)}px) scale(${scale.toFixed(3)})`;
    indicator.style.opacity = opacity.toFixed(3);
    spinner.style.transform = `rotate(${Math.round(dist * 4.2)}deg)`;
    indicator.classList.toggle('is-ready', ready);
  }

  function resetPull() {
    clearTimeout(reloadTimer);
    clearTimeout(safetyTimer);
    state = 'idle';
    pullDist = 0;
    wasReady = false;
    pullCtx = null;
    indicator.classList.remove('is-ready', 'is-refreshing');
    indicator.classList.add('is-settling');
    indicator.style.transform = '';
    indicator.style.opacity = '';
    spinner.style.transform = '';
  }

  shell.addEventListener('touchstart', event => {
    if (state === 'refreshing') return;
    if (event.touches.length !== 1 || hasBlockingOverlay()) {
      if (state === 'pulling') resetPull();
      else state = 'idle';
      return;
    }
    const target = event.target instanceof Element ? event.target : event.target?.parentElement;
    const ctx = target ? canStartPull(target) : null;
    if (!ctx) {
      state = 'idle';
      return;
    }
    const touch = event.touches[0];
    startX = touch.clientX;
    startY = touch.clientY;
    pullDist = 0;
    wasReady = false;
    pullCtx = ctx;
    state = 'armed';
  }, {passive: true});

  shell.addEventListener('touchmove', event => {
    if (state === 'idle' || state === 'cancelled' || state === 'refreshing') return;
    if (event.touches.length !== 1 || hasSelection()) {
      if (state === 'pulling') resetPull();
      state = 'cancelled';
      return;
    }
    const touch = event.touches[0];
    const dx = touch.clientX - startX;
    const dy = touch.clientY - startY;

    if (state === 'armed') {
      if (!pullCtx.fromHeader && pullCtx.scroller && pullCtx.scroller.scrollTop > 1) {
        state = 'cancelled';
        return;
      }
      if (dy < -4) {
        state = 'cancelled';
        return;
      }
      if (Math.abs(dx) > 8 && Math.abs(dx) >= Math.max(0, dy)) {
        state = 'cancelled';
        return;
      }
      if (dy < ENGAGE_DY) return;
      if (!pullCtx.fromHeader && (document.body.dataset.page || 'chat') === 'chat' && isHistoryLoadingTop()) {
        state = 'cancelled';
        return;
      }
      state = 'pulling';
      indicator.classList.remove('is-settling');
    }

    const effectiveDy = Math.max(0, dy - ENGAGE_DY);
    if (effectiveDy > 0 && event.cancelable) event.preventDefault();
    pullDist = MAX_PULL * (1 - Math.exp(-effectiveDy / DAMP_K));
    const ready = pullDist >= THRESHOLD;
    if (ready && !wasReady) {
      wasReady = true;
      try { navigator.vibrate?.(10); } catch {}
    } else if (!ready && wasReady) {
      wasReady = false;
    }
    renderPull(pullDist, ready);
  }, {passive: false});

  shell.addEventListener('touchend', () => {
    if (state !== 'pulling') {
      if (state !== 'refreshing') state = 'idle';
      return;
    }
    if (pullDist >= THRESHOLD) {
      state = 'refreshing';
      indicator.classList.add('is-settling', 'is-refreshing');
      indicator.classList.remove('is-ready');
      indicator.style.transform = '';
      indicator.style.opacity = '';
      spinner.style.transform = '';
      reloadTimer = setTimeout(() => { window.location.reload(); }, 120);
      safetyTimer = setTimeout(resetPull, 6000);
      return;
    }
    resetPull();
  }, {passive: true});

  shell.addEventListener('touchcancel', () => {
    if (state === 'pulling') resetPull();
    else if (state !== 'refreshing') state = 'idle';
  }, {passive: true});
})();
