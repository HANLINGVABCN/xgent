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
