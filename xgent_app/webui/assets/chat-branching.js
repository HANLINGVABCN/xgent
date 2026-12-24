import {svgIcon} from './chat-view.js';

export function createChatBranching(ctx) {
  var log = ctx.log;
  var input = ctx.input;
  var getConversationId = ctx.getConversationId;
  var isBusy = ctx.isBusy;
  var setBusy = ctx.setBusy;
  var resetToLiveView = ctx.resetToLiveView;
  var api = ctx.api;
  var toast = ctx.toast;
  var copyText = ctx.copyText;
  var flashCopied = ctx.flashCopied;
  var messageCopyText = ctx.messageCopyText;
  var syncMessageChrome = ctx.syncMessageChrome;
  var queueRequestId = ctx.queueRequestId;
  var resync = ctx.resync;
  var restoreQueuedDraft = ctx.restoreQueuedDraft;
  var setServerDraft = ctx.setServerDraft;
  var syncSendState = ctx.syncSendState;
  var updateInputHeight = ctx.updateInputHeight || function () {};
  var actionNode = ctx.actionNode;
  var actionButton = ctx.actionButton;
  var actionMessage = ctx.actionMessage;
  var showAction = ctx.showAction;
  var closeAction = ctx.closeAction;

  var recentWithdrawRequests = new Set();

  function trackWithdrawRequest(requestId) {
    recentWithdrawRequests.add(requestId);
    if (recentWithdrawRequests.size > 50) {
      recentWithdrawRequests.delete(recentWithdrawRequests.values().next().value);
    }
  }

  function dialogSummary(title, lines) {
    var box = actionNode('div');
    box.append(actionNode('p', title));
    lines.filter(Boolean).forEach(line => box.append(actionNode('p', line, 'wb-note')));
    return box;
  }

  function conversationActionButton(iconName, title, handler) {
    var button = document.createElement('button');
    button.type = 'button';
    button.className = 'act-btn conversation-action';
    button.innerHTML = svgIcon(iconName);
    button.title = title;
    button.setAttribute('aria-label', title);
    button.addEventListener('click', function (event) {
      event.stopPropagation();
      handler().catch(error => toast(error.message, true));
    });
    return button;
  }

  function setConversationActions(entry, message) {
    if (message && message.id == null && Number.isSafeInteger(message.record_id)) {
      message = {...message, id: message.record_id};
    }
    if (!entry?.bubble || !message?.conversation_actions || !Number.isSafeInteger(message.id)) return;
    var bar = entry.bubble.querySelector('.msg-actions');
    if (!bar && entry.messageType === 'runtime_error') {
      bar = document.createElement('div');
      bar.className = 'msg-actions';
      var btnCp = document.createElement('button');
      btnCp.className = 'act-btn copy-message-action';
      btnCp.type = 'button';
      btnCp.title = '复制全文';
      btnCp.setAttribute('aria-label', '复制报错内容');
      btnCp.innerHTML = svgIcon('copy');
      btnCp.addEventListener('click', function (e) {
        e.stopPropagation();
        copyText(messageCopyText(entry))
          .then(function () { flashCopied(btnCp, false); })
          .catch(function () { toast('复制失败'); });
      });
      bar.appendChild(btnCp);
      entry.actions = bar;
      if (entry.footer) entry.footer.append(bar);
      else entry.bubble.appendChild(bar);
    }
    if (!bar) return;
    var actions = message.conversation_actions;
    entry.conversationActions = message;
    if (message.turn_id) entry.row.dataset.turnId = String(message.turn_id);
    if (actions.branch_mode === 'user' && message.turn_id) {
      var firstUser = log.querySelector(`.msg-row.user[data-turn-id="${CSS.escape(String(message.turn_id))}"]`);
      if (firstUser && firstUser !== entry.row) return;
    }
    if (actions.branch_mode === 'assistant' && message.turn_id) {
      var turnSelector = `.msg-row.ai[data-turn-id="${CSS.escape(String(message.turn_id))}"], .msg-row.sys[data-turn-id="${CSS.escape(String(message.turn_id))}"]`;
      log.querySelectorAll(turnSelector).forEach(row => {
        if (row !== entry.row) {
          row.querySelectorAll('.conversation-action').forEach(btn => btn.remove());
          if (row._chatEntry) syncMessageChrome(row._chatEntry);
        }
      });
    }
    bar.querySelectorAll('.conversation-action').forEach(button => button.remove());
    if (actions.retry && !window.XGentConversations?.archived) {
      log.querySelectorAll('.retry-message-action').forEach(btn => {
        var owner = btn.closest('.msg-row');
        btn.remove();
        if (owner && owner !== entry.row && owner._chatEntry) syncMessageChrome(owner._chatEntry);
      });
      var retry = conversationActionButton('rotate', '重试此回复', () => retryLastReply(message, retry));
      retry.classList.add('retry-message-action');
      retry.disabled = isBusy();
      bar.appendChild(retry);
    }
    if (actions.branch_mode && !window.XGentConversations?.archived) {
      var fork = conversationActionButton('fork-chat', '分支到新聊天', () => openBranchDialog(message, actions.branch_mode));
      fork.classList.add('branch-message-action');
      bar.appendChild(fork);
    }
    if (actions.withdraw) {
      const withdraw = conversationActionButton('undo', '撤回此消息及之后', () => openWithdrawDialog(message));
      withdraw.classList.add('secondary-action');
      bar.appendChild(withdraw);
    }
    syncMessageChrome(entry);
  }

  async function retryLastReply(message, button) {
    if (window.XGentConversations?.archived) { toast('归档对话不能重试，请先恢复。', true); return; }
    if (isBusy()) { toast('当前对话正在执行，请等待完成或停止后再重试。', true); return; }
    var cid = message.conversation_id || getConversationId();
    var requestId = queueRequestId();
    if (button) button.disabled = true;
    try {
      trackWithdrawRequest(requestId);
      await api('/api/workbench/conversations/retry', {
        method: 'POST',
        body: JSON.stringify({conversation_id: cid, record_id: message.id, request_id: requestId})
      });
      if (cid === getConversationId()) {
        resetToLiveView();
        setBusy(true);
        await resync(true, true);
      }
      toast('正在重新生成最后一条回复…');
    } catch (error) {
      recentWithdrawRequests.delete(requestId);
      if (button) button.disabled = isBusy();
      var stale = error && (error.status === 409 || /最后一条|不存在|已撤回/.test(String(error.message || '')));
      if (stale && cid === getConversationId()) {
        resetToLiveView();
        resync(true, true).catch(function () {});
      }
      toast(error.message || '重试失败，请稍后再试', true);
    }
  }

  async function openBranchDialog(message, mode) {
    if (window.XGentConversations?.archived) { toast('归档对话不能创建分支，请先恢复。', true); return; }
    var cid = message.conversation_id || getConversationId();
    var box = dialogSummary('正在检查分支点…', []);
    showAction('创建对话分支', box);
    try {
      var preview = await api('/api/workbench/conversations/branch/preview', {
        method: 'POST',
        body: JSON.stringify({conversation_id: cid, record_id: message.id, mode})
      });
      box.replaceChildren();
      box.append(actionNode('p', mode === 'user'
        ? '新分支会停在这条消息之前，并把原文字放回输入框。'
        : (message.msg_type === 'runtime_error' ? '新分支会保留到这条报错记录结束。' : '新分支会保留到这次完整回答结束。')));
      box.append(actionNode('p', '分支只复制对话记录，不复制或回滚任何本地文件。', 'wb-note'));
      if (preview.has_attachments) {
        box.append(actionNode('p', '原附件会作为不可变引用进入新分支草稿，不会覆盖来源附件。', 'wb-note'));
      }
      var controls = actionNode('div', null, 'wb-actions');
      var cancel = actionButton('取消', closeAction);
      var confirm = actionButton('创建分支', async () => {
        confirm.disabled = true;
        confirm.textContent = '正在创建分支…';
        try {
          var result = await api('/api/workbench/conversations/branch', {
            method: 'POST',
            body: JSON.stringify({conversation_id: cid, record_id: message.id, mode, request_id: queueRequestId()})
          });
          closeAction();
          await window.XGentConversations?.refresh();
          await window.XGentConversations?.select(result.conversation_id);
          if (result.draft?.text && !input.value) {
            input.value = result.draft.text;
            updateInputHeight(true);
            syncSendState();
            input.focus();
          }
          await loadConversationLineage();
          toast('已创建对话分支');
        } catch (error) {
          box.querySelector('.wb-error')?.remove();
          box.insertBefore(actionMessage(error.message || '创建分支失败，请重试', true), controls);
        } finally {
          confirm.disabled = false;
          confirm.textContent = '创建分支';
        }
      }, 'primary');
      controls.append(cancel, confirm);
      box.append(controls);
    } catch (error) {
      box.replaceChildren(actionMessage(error.message, true), actionButton('关闭', closeAction));
    }
  }

  async function openWithdrawDialog(message) {
    var cid = message.conversation_id || getConversationId();
    var box = dialogSummary('正在检查撤回范围…', []);
    showAction('撤回此消息及之后', box);
    try {
      var preview = await api('/api/workbench/conversations/withdraw/preview', {
        method: 'POST',
        body: JSON.stringify({conversation_id: cid, record_id: message.id})
      });
      box.replaceChildren();
      if (!preview.can_withdraw) {
        box.append(actionMessage(preview.reason, true));
        box.append(actionButton('关闭', closeAction));
        return;
      }
      box.append(actionNode('p', `将从对话中撤回 ${preview.message_count} 条消息，仅删除对话记录和 AI 上下文，不修改任何本地文件。`));
      (preview.warnings || []).forEach(text => box.append(actionNode('p', '⚠️ ' + text, 'wb-error')));
      if ((preview.warnings || []).length) {
        box.append(actionNode('p', '以上只是提醒，确认后仍会撤回。', 'wb-note'));
      }
      var controls = actionNode('div', null, 'wb-actions');
      var confirm = actionButton('确认撤回', async () => {
        confirm.disabled = true;
        try {
          var requestId = confirm.dataset.requestId || (confirm.dataset.requestId = queueRequestId());
          trackWithdrawRequest(requestId);
          var result = await api('/api/workbench/conversations/withdraw', {
            method: 'POST',
            body: JSON.stringify({
              conversation_id: cid,
              record_id: message.id,
              turn_id: preview.turn_id,
              current_digest: preview.current_digest,
              confirm: true,
              request_id: requestId
            })
          });
          restoreQueuedDraft(cid, result.draft?.text ?? message.content ?? message.text ?? '', 'withdraw:' + requestId);
          setServerDraft(cid, result.draft);
          closeAction();
          if (cid === getConversationId()) {
            resetToLiveView();
            await resync(true, true);
          }
          toast(result.telegram_sync_warning || '消息已撤回，原文已放回输入框', !!result.telegram_sync_warning);
        } catch (error) {
          recentWithdrawRequests.delete(confirm.dataset.requestId);
          var stale = error && (error.status === 409 || /不存在|已撤回/.test(String(error.message || '')));
          if (stale && cid === getConversationId()) {
            resetToLiveView();
            resync(true, true).catch(function () {});
          }
          box.replaceChildren(
            actionMessage(error.message || '撤回失败，请重试', true),
            ...(stale ? [actionNode('p', '已自动同步最新对话记录。', 'wb-note')] : []),
            actionButton('关闭', closeAction)
          );
        } finally {
          confirm.disabled = false;
        }
      }, 'danger');
      controls.append(actionButton('取消', closeAction), confirm);
      box.append(controls);
    } catch (error) {
      var stale = error && (error.status === 409 || /不存在|已撤回/.test(String(error.message || '')));
      if (stale && cid === getConversationId()) {
        resetToLiveView();
        resync(true, true).catch(function () {});
      }
      box.replaceChildren(
        actionMessage(error.message, true),
        ...(stale ? [actionNode('p', '检测到消息状态已变化，已自动同步最新对话记录。', 'wb-note')] : []),
        actionButton('关闭', closeAction)
      );
    }
  }

  async function openApplyBranchDialog() {
    var cid = getConversationId();
    var box = dialogSummary('正在比较来源与分支文件…', []);
    showAction('应用分支文件改动', box);
    try {
      var preview = await api('/api/workbench/conversations/branch/apply-preview', {
        method: 'POST',
        body: JSON.stringify({conversation_id: cid})
      });
      box.replaceChildren();
      if (preview.conflicts.length) {
        box.append(actionMessage(`发现 ${preview.conflicts.length} 个冲突，未修改任何文件。`, true));
        preview.conflicts.slice(0, 12).forEach(item => box.append(actionNode('code', item.path)));
        box.append(actionButton('关闭', closeAction));
        return;
      }
      box.append(actionNode('p', preview.changes.length ? `可安全应用 ${preview.changes.length} 项文件改动。` : '来源文件已经与分支一致。'));
      preview.changes.slice(0, 20).forEach(item => box.append(actionNode('code', `${item.action}  ${item.path}`)));
      var apply = actionButton('应用到来源目录', async () => {
        apply.disabled = true;
        try {
          await api('/api/workbench/conversations/branch/apply', {
            method: 'POST',
            body: JSON.stringify({
              conversation_id: cid,
              confirm: true,
              base_snapshot_id: preview.base_snapshot_id,
              source_digest: preview.source_digest,
              branch_digest: preview.branch_digest,
              request_id: queueRequestId()
            })
          });
          closeAction();
          toast('分支文件改动已应用到来源目录');
        } catch (error) {
          box.querySelector('.wb-error')?.remove();
          box.insertBefore(actionMessage(error.message || '应用分支改动失败，请重试', true), applyControls);
        } finally {
          apply.disabled = false;
        }
      }, 'primary');
      apply.disabled = !preview.changes.length;
      var applyControls = actionNode('div', null, 'wb-actions');
      applyControls.append(actionButton('取消', closeAction), apply);
      box.append(applyControls);
    } catch (error) {
      box.replaceChildren(actionMessage(error.message, true), actionButton('关闭', closeAction));
    }
  }

  async function loadConversationLineage() {
    var bar = document.getElementById('conversation-lineage');
    var optBtn = document.getElementById('composer-generation-options');
    var cid = getConversationId();
    if (!bar || !cid) {
      if (bar) bar.hidden = true;
      if (optBtn) optBtn.classList.remove('has-lineage');
      return;
    }
    try {
      var data = await api('/api/workbench/conversations/lineage?conversation_id=' + encodeURIComponent(cid));
      if (cid !== getConversationId()) return;
      bar.replaceChildren();
      if (data.parent) {
        var head = actionNode('div', null, 'lineage-head');
        var exact = data.branch_mode === 'exact';
        head.append(actionNode('strong', '分支'), actionNode('span', `来源：${data.parent.name}${exact ? ' · 旧版文件分支' : ''}`));
        var acts = actionNode('div', null, 'lineage-actions');
        acts.append(actionButton('打开来源', async () => {
          if (optBtn?.getAttribute('aria-expanded') === 'true') optBtn.click();
          const owner = window.XGentConversations.items.find(item => item.id === data.parent.id);
          if (owner?.archived) await window.XGentWorkbench?.revealArchive(data.parent.id);
          else await window.XGentConversations?.select(data.parent.id);
        }));
        if (exact) {
          acts.append(actionButton('查看并应用文件改动', () => {
            if (optBtn?.getAttribute('aria-expanded') === 'true') optBtn.click();
            openApplyBranchDialog();
          }));
        }
        bar.append(head, acts);
      }
      if (data.draft) {
        if (!input.value) { input.value = data.draft.text || ''; updateInputHeight(true); syncSendState(); }
        setServerDraft(cid, data.draft);
        var refs = [...(data.draft.metadata?.attachments || []), ...(data.draft.metadata?.server_uploads || [])];
        if (refs.length) {
          var files = actionNode('div', null, 'branch-draft-files');
          refs.forEach(ref => files.append(actionNode('span', '引用附件 · ' + (ref.name || '文件'), 'branch-draft-file')));
          bar.append(files);
        }
      } else {
        setServerDraft(cid, null);
      }
      var hasLineage = Boolean(bar.childNodes.length);
      if (optBtn) optBtn.classList.toggle('has-lineage', hasLineage);
      bar.hidden = !(hasLineage && optBtn?.getAttribute('aria-expanded') === 'true');
    } catch (error) {
      if (cid === getConversationId()) {
        bar.replaceChildren(actionNode('span', '分支信息暂时无法读取：' + error.message, 'lineage-warning'));
        if (optBtn) optBtn.classList.add('has-lineage');
        bar.hidden = optBtn?.getAttribute('aria-expanded') !== 'true';
      }
    }
  }

  return {
    setConversationActions,
    retryLastReply,
    openBranchDialog,
    openWithdrawDialog,
    openApplyBranchDialog,
    loadConversationLineage,
    hasRecentWithdrawRequest: requestId => recentWithdrawRequests.has(requestId)
  };
}
