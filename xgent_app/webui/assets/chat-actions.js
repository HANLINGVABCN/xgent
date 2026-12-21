export function createChatActions(ctx) {
  var tg = ctx.tg;
  var IS_TOUCH = ctx.IS_TOUCH;
  var loginDlg = ctx.loginDlg;
  var loginErr = ctx.loginErr;
  var loginSub = ctx.loginSub;
  var api = ctx.api;
  var toast = ctx.toast;
  var hideSuggest = ctx.hideSuggest;
  var setConnState = ctx.setConnState;
  var onBoot = ctx.onBoot;

  var actionDialog = document.getElementById('wb-dialog');
  var actionReturn = null;
  var actionRequest = null;
  var actionRequestPath = null;
  var commandPanel = document.getElementById('composer-commands');
  var commandTrigger = null;
  var commandSequence = 0;
  var loggingOut = false;
  var loginChallenge = null;
  var workspaceMenu = document.getElementById('workspace-menu');
  var workspaceTrigger = document.getElementById('workspace-settings');

  function actionNode(tag, text, cls) {
    var node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function actionButton(text, fn, cls) {
    var node = actionNode('button', text, 'wb-btn ' + (cls || ''));
    node.type = 'button';
    node.addEventListener('click', fn);
    return node;
  }

  function actionMessage(text, error) {
    var node = actionNode('div', text, error ? 'wb-error' : 'wb-loading');
    node.setAttribute('role', error ? 'alert' : 'status');
    return node;
  }

  function showAction(title, content) {
    closeCommands(false);
    hideSuggest();
    if (window.XGentWorkbench) { window.XGentWorkbench.dialog(title, content); return; }
    actionReturn = document.activeElement;
    actionDialog.dataset.chatFallback = '1';
    document.getElementById('wb-dialog-title').textContent = title;
    document.getElementById('wb-dialog-body').replaceChildren(content);
    if (!actionDialog.open) actionDialog.showModal();
    requestAnimationFrame(() => content.querySelector('input,button')?.focus());
  }

  function closeAction() {
    if (actionRequest) { actionRequest.abort(); actionRequest = null; }
    if (actionDialog.dataset.chatFallback) {
      delete actionDialog.dataset.chatFallback;
      actionDialog.close();
      document.getElementById('wb-dialog-body').replaceChildren();
      actionReturn?.focus();
    } else if (window.XGentWorkbench) {
      window.XGentWorkbench.closeDialog();
    }
  }

  async function actionApi(path, options) {
    if (actionRequest) actionRequest.abort();
    var controller = new AbortController();
    actionRequest = controller;
    actionRequestPath = path;
    var timedOut = false;
    var timer = setTimeout(() => { timedOut = true; controller.abort(); }, 12000);
    try {
      return await api(path, Object.assign({}, options, { signal: controller.signal }));
    } catch (err) {
      if (timedOut) throw new Error('请求超时，请检查连接后重试。');
      throw err;
    } finally {
      clearTimeout(timer);
      if (actionRequest === controller) { actionRequest = null; actionRequestPath = null; }
    }
  }

  async function logoutAction() {
    if (loggingOut) return;
    if (window.XGentWorkbench && !window.XGentWorkbench.beforeLogout()) return;
    loggingOut = true;
    var box = actionNode('div');
    box.append(actionMessage('正在退出当前登录…'));
    try {
      showAction('退出登录', box);
      await actionApi('/api/logout', { method: 'POST' });
      closeAction();
      window.dispatchEvent(new Event('xgent-auth-expired'));
      // Chat still owns login if the optional workbench did not load.
      if (!loginDlg.open) loginDlg.showModal();
    } catch (err) {
      if (err.name !== 'AbortError') {
        if (box.isConnected) box.replaceChildren(actionMessage('退出失败：' + err.message, true), actionButton('重试退出', logoutAction));
        else toast('退出失败：' + err.message, true);
      }
    } finally {
      loggingOut = false;
    }
  }

  function closeCommands(restoreFocus) {
    if (!commandPanel || commandPanel.hidden) return;
    commandSequence++;
    commandPanel.hidden = true;
    if (actionRequestPath === '/api/workbench/bootstrap' && actionRequest) {
      actionRequest.abort();
      actionRequest = null;
      actionRequestPath = null;
    }
    ['btn-composer-menu'].forEach(id => document.getElementById(id)?.setAttribute('aria-expanded', 'false'));
    if (restoreFocus && commandTrigger?.isConnected) commandTrigger.focus({ preventScroll: true });
  }

  function positionCommands() {
    if (!commandPanel || commandPanel.hidden) return;
    var viewport = window.visualViewport;
    var top = viewport ? viewport.offsetTop : 0;
    var available = document.getElementById('composer').getBoundingClientRect().top - Math.max(top + 8, document.getElementById('header').getBoundingClientRect().bottom + 8) - 8;
    commandPanel.style.maxHeight = Math.max(0, Math.min(320, available)) + 'px';
  }

  async function openCommands() {
    if (!commandPanel.hidden) { closeCommands(true); return; }
    if (actionDialog.open) return;
    commandTrigger = document.activeElement;
    if (window.XGentWorkbench) {
      if (!await window.XGentWorkbench.prepareChat()) return;
    } else {
      document.body.dataset.page = 'chat';
      if (!/^#\/?chat(?:\?|$)/.test(location.hash) && location.hash) {
        location.hash = window.XGentConversations?.href(window.XGentConversations.current) || '#/chat';
      }
    }
    hideSuggest();
    const sequence = ++commandSequence;
    commandPanel.hidden = false;
    ['btn-composer-menu'].forEach(id => document.getElementById(id)?.setAttribute('aria-expanded', 'true'));
    var list = actionNode('div', null, 'composer-command-list');
    var feedback = actionNode('div');
    feedback.setAttribute('aria-live', 'polite');
    var header = actionNode('div', null, 'composer-command-head');
    var dismiss = actionButton('×', () => closeCommands(true));
    dismiss.id = 'composer-commands-close';
    dismiss.setAttribute('aria-label', '收起命令列表');
    header.append(actionNode('span', '命令'), dismiss);
    commandPanel.replaceChildren(header, feedback, list);
    positionCommands();
    var commands = window.XGentWorkbench?.commands() || null;

    function execute(cmd) {
      var error = window.XGentChat.commandError();
      if (error) { feedback.replaceChildren(actionMessage(error, true)); return; }
      closeCommands(false);
      if (['/clear', '/clear_memory', '/restart', '/update'].includes(cmd)) {
        if (window.XGentWorkbench) { window.XGentWorkbench.confirmCommand(cmd); return; }
        if (!confirm('此命令可能改变共享数据或重启服务，是否执行 ' + cmd + '？')) return;
      }
      window.XGentChat.command(cmd);
    }

    function draw() {
      var items = (commands || []).filter(c => c && typeof c.cmd === 'string' && typeof c.desc === 'string').slice()
        .sort((a, b) => a.cmd === '/start' ? -1 : b.cmd === '/start' ? 1 : 0);
      list.replaceChildren();
      items.forEach(c => {
        var btn = actionButton('', () => execute(c.cmd));
        btn.className = 'composer-command';
        btn.append(actionNode('strong', c.cmd), actionNode('span', c.desc));
        list.append(btn);
      });
      if (!items.length) list.append(actionMessage('服务端暂时没有可用命令。'));
      if (!IS_TOUCH) list.querySelector('button')?.focus({ preventScroll: true });
    }

    async function load() {
      list.replaceChildren(actionMessage('正在读取命令列表…'));
      try {
        var data = await actionApi('/api/workbench/bootstrap');
        if (!Array.isArray(data.commands)) throw new Error('服务未返回命令注册表');
        commands = data.commands;
        if (sequence === commandSequence && !commandPanel.hidden) draw();
      } catch (err) {
        if (err.name !== 'AbortError' && sequence === commandSequence && !commandPanel.hidden) {
          list.replaceChildren(actionMessage('命令列表读取失败：' + err.message, true), actionButton('重新读取', load));
        }
      }
    }

    if (commands) draw(); else await load();
  }

  function resetLoginFactor() {
    loginChallenge = null;
    document.getElementById('login-code').value = '';
    document.getElementById('login-code').hidden = true;
    document.getElementById('password').value = '';
    document.getElementById('password').hidden = false;
    document.getElementById('login-back').hidden = true;
    document.getElementById('btn-login').textContent = '登 录';
    loginSub.textContent = '请输入访问密码以继续使用 ' + (window.XGentBranding?.name || 'XGent') + ' Web';
  }

  function tryLogin(payload) {
    return api('/api/login', { method: 'POST', body: JSON.stringify(payload) }).then(function (data) {
      if (data.requires_2fa) {
        loginChallenge = data.challenge_id;
        document.getElementById('password').value = '';
        document.getElementById('password').hidden = true;
        document.getElementById('login-code').hidden = false;
        document.getElementById('login-back').hidden = false;
        document.getElementById('btn-login').textContent = '验证并登录';
        loginSub.textContent = '请输入验证器动态验证码，或使用一次性恢复码';
        if (!loginDlg.open) loginDlg.showModal();
        document.getElementById('login-code').focus();
        return false;
      }
      resetLoginFactor();
      onBoot();
      return true;
    });
  }

  function checkLoginSession() {
    api("/api/session").then(function (data) {
      if (data.authenticated) { onBoot(); return; }
      var initData = tg && tg.initData ? tg.initData : "";
      if (initData) {
        return tryLogin({ init_data: initData }).catch(function (error) {
          if (!error.status || error.status >= 500) throw error;
          loginErr.textContent = "Telegram 免密登录失败，请输入访问密码";
          if (!loginDlg.open) loginDlg.showModal();
        });
      }
      loginSub.textContent = '请输入访问密码以继续使用 ' + (window.XGentBranding?.name || 'XGent') + ' Web';
      loginDlg.showModal();
    }).catch(function (error) {
      if (!error.status || error.status >= 500) { setConnState('connecting'); setTimeout(checkLoginSession, 1500); return; }
      if (!loginDlg.open) loginDlg.showModal();
    });
  }

  function positionWorkspaceMenu() {
    var box = workspaceTrigger.getBoundingClientRect();
    var viewport = window.visualViewport;
    var top = viewport?.offsetTop || 0;
    workspaceMenu.style.left = Math.max(8, Math.min(box.left, innerWidth - 268)) + 'px';
    workspaceMenu.style.bottom = Math.max(8, innerHeight - box.top + 6) + 'px';
    workspaceMenu.style.maxHeight = Math.max(100, box.top - top - 16) + 'px';
  }

  function closeWorkspaceMenu(restore) {
    workspaceMenu.hidden = true;
    workspaceTrigger.setAttribute('aria-expanded', 'false');
    if (restore) workspaceTrigger.focus();
  }

  function installListeners() {
    document.getElementById('login-back').onclick = resetLoginFactor;
    document.getElementById("btn-login").addEventListener("click", function () {
      loginErr.textContent = "";
      var payload = loginChallenge
        ? { challenge_id: loginChallenge, code: document.getElementById('login-code').value }
        : { password: document.getElementById('password').value };
      var button = document.getElementById('btn-login');
      button.disabled = true;
      tryLogin(payload).catch(function (err) {
        loginErr.textContent = err.message;
        if (err.status === 410) resetLoginFactor();
      }).finally(function () { button.disabled = false; });
    });
    document.getElementById("password").addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); document.getElementById("btn-login").click(); }
    });
    document.getElementById('login-code').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); document.getElementById('btn-login').click(); }
    });
    document.getElementById('login-credentials').addEventListener('submit', event => {
      event.preventDefault();
      document.getElementById('btn-login').click();
    });

    document.addEventListener('pointerdown', function (e) {
      if (commandPanel.hidden || commandPanel.contains(e.target) || e.target.closest('#btn-composer-menu')) return;
      closeCommands(false);
    }, true);
    document.addEventListener('keydown', function (e) {
      if (commandPanel.hidden || e.isComposing) return;
      if (e.key === 'Escape') { e.preventDefault(); e.stopImmediatePropagation(); closeCommands(true); return; }
      if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key) && commandPanel.contains(document.activeElement)) {
        var buttons = Array.from(commandPanel.querySelectorAll('.composer-command'));
        if (!buttons.length) return;
        e.preventDefault();
        var i = buttons.indexOf(document.activeElement);
        i = e.key === 'Home' ? 0 : e.key === 'End' ? buttons.length - 1 : Math.max(0, Math.min(buttons.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1)));
        buttons[i].focus({ preventScroll: true });
        buttons[i].scrollIntoView({ block: 'nearest' });
      }
    }, true);
    window.addEventListener('hashchange', () => {
      if (location.hash && !/^#\/?chat(?:\?|$)/.test(location.hash)) closeCommands(false);
    });
    window.addEventListener('resize', positionCommands);
    window.visualViewport?.addEventListener('resize', positionCommands);
    window.visualViewport?.addEventListener('scroll', positionCommands);
    if (window.ResizeObserver) new ResizeObserver(positionCommands).observe(document.getElementById('composer'));
    ['btn-composer-menu'].forEach(id => document.getElementById(id)?.addEventListener('click', function (e) {
      e.preventDefault();
      e.stopImmediatePropagation();
      openCommands().catch(err => toast('菜单打开失败：' + err.message, true));
    }, true));
    ['wb-logout', 'btn-logout'].forEach(id => document.getElementById(id)?.addEventListener('click', function (e) {
      e.preventDefault();
      e.stopImmediatePropagation();
      logoutAction().catch(err => toast('退出失败：' + err.message, true));
    }, true));
    document.getElementById('wb-dialog-close').addEventListener('click', function (e) {
      if (actionDialog.dataset.chatFallback) { e.preventDefault(); e.stopImmediatePropagation(); closeAction(); }
    }, true);
    actionDialog.addEventListener('cancel', function (e) {
      if (actionDialog.dataset.chatFallback) { e.preventDefault(); e.stopImmediatePropagation(); closeAction(); }
    }, true);
    document.addEventListener('keydown', function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        openCommands().catch(err => toast(err.message, true));
      }
    });

    document.getElementById("btn-terminal").addEventListener("click", function () {
      var modal = document.getElementById("terminal-modal");
      var iframe = document.getElementById("terminal-iframe");
      if (iframe.dataset.loaded !== "1") {
        iframe.src = "/terminal";
        iframe.dataset.loaded = "1";
      }
      modal.classList.add("open");
    });
    document.getElementById("btn-close-terminal").addEventListener("click", function () {
      document.getElementById("terminal-modal").classList.remove("open");
    });
    window.addEventListener("message", function (event) {
      if (event.origin === location.origin && event.data && event.data.type === "xgent-close-terminal") {
        document.getElementById("terminal-modal").classList.remove("open");
      }
    });

    workspaceTrigger.addEventListener('click', () => {
      if (!workspaceMenu.hidden) { closeWorkspaceMenu(true); return; }
      workspaceMenu.hidden = false;
      workspaceTrigger.setAttribute('aria-expanded', 'true');
      positionWorkspaceMenu();
      workspaceMenu.querySelector('a,button')?.focus();
    });
    document.addEventListener('click', event => {
      if (!workspaceMenu.hidden && !workspaceMenu.contains(event.target) && !workspaceTrigger.contains(event.target)) closeWorkspaceMenu(false);
    });
    workspaceMenu.addEventListener('click', event => {
      if (event.target.closest('a,button')) closeWorkspaceMenu(false);
    });
    workspaceMenu.addEventListener('keydown', event => {
      const items = Array.from(workspaceMenu.querySelectorAll('a,button')).filter(node => !node.hidden && !node.disabled);
      let at = items.indexOf(document.activeElement);
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        closeWorkspaceMenu(true);
      } else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
        event.preventDefault();
        at = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : (at + (event.key === 'ArrowUp' ? -1 : 1) + items.length) % items.length;
        items[at]?.focus();
      }
    });
    window.addEventListener('resize', () => { if (!workspaceMenu.hidden) positionWorkspaceMenu(); });
    window.addEventListener('hashchange', () => closeWorkspaceMenu(false));
    window.addEventListener('xgent-auth-expired', () => closeWorkspaceMenu(false));
    window.XGentWorkspaceMenu = { close: restore => closeWorkspaceMenu(!!restore) };
  }

  function resetForLogout() {
    closeCommands(false);
    if (actionRequest) { actionRequest.abort(); actionRequest = null; }
    if (actionDialog.open) closeAction();
  }

  return {
    actionNode: actionNode,
    actionButton: actionButton,
    actionMessage: actionMessage,
    showAction: showAction,
    closeAction: closeAction,
    logoutAction: logoutAction,
    closeCommands: closeCommands,
    openCommands: openCommands,
    checkLoginSession: checkLoginSession,
    installListeners: installListeners,
    resetForLogout: resetForLogout
  };
}
