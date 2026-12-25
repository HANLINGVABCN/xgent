import {readHistory, canRetryHistory} from './history-loader.js';

export function createChatHistory(ctx) {
  var log = ctx.log;
  var input = ctx.input;
  var btnSend = ctx.btnSend;
  var scrollBtn = ctx.scrollBtn;
  var commandSeries = ctx.commandSeries;
  var initialAnchor = ctx.initialAnchor || null;
  var getConversationId = ctx.getConversationId;
  var setConversationId = ctx.setConversationId;
  var isLoggedOut = ctx.isLoggedOut;
  var getUiGeneration = ctx.getUiGeneration;
  var setUiGeneration = ctx.setUiGeneration;
  var getUiRevisions = ctx.getUiRevisions;
  var setUiRevisions = ctx.setUiRevisions;
  var getUiDeleted = ctx.getUiDeleted;
  var setUiDeleted = ctx.setUiDeleted;
  var getByMessageId = ctx.getByMessageId;
  var resetByMessageId = ctx.resetByMessageId;
  var getStreamEpoch = ctx.getStreamEpoch;
  var setStreamEpoch = ctx.setStreamEpoch;
  var getStreamCursor = ctx.getStreamCursor;
  var setStreamCursor = ctx.setStreamCursor;
  var setSnapshotWatermark = ctx.setSnapshotWatermark;
  var flushPending = ctx.flushPending;
  var setConnState = ctx.setConnState;
  var setQueueEnabled = ctx.setQueueEnabled;
  var resetMessageCounters = ctx.resetMessageCounters;
  var api = ctx.api;
  var toast = ctx.toast;
  var triggerHaptic = ctx.triggerHaptic;
  var draftKey = ctx.draftKey;
  var syncTurnAuthors = ctx.syncTurnAuthors;
  var syncSendState = ctx.syncSendState;
  var setBusy = ctx.setBusy;
  var showTyping = ctx.showTyping;
  var hideTyping = ctx.hideTyping;
  var updateEmptyState = ctx.updateEmptyState;
  var removeEntry = ctx.removeEntry;
  var retainLocalMessages = ctx.retainLocalMessages;
  var rememberRun = ctx.rememberRun;
  var putTextFrame = ctx.putTextFrame;
  var putHistoryFrame = ctx.putHistoryFrame;
  var applyAiGeneration = ctx.applyAiGeneration;
  var setConversationActions = ctx.setConversationActions;

  var historyReady = false;
  var historyGen = 0;
  var historyRequest = null;
  var renderingHistory = 0;
  var historyCursor = null;
  var historyLoading = false;
  var historyPageRequest = null;
  var historyLoadController = null;
  var historyPageVersion = 0;
  var historyError = null;
  var historyPrefetchScheduled = false;
  var unseenHistoryFrames = new Set();
  var historyAnchor = initialAnchor;
  var viewingPast = false;
  var newerAvailable = false;
  var historyForwardCursor = null;
  var keepLoadedHistory = false;
  var historyPreloads = new Map();
  var historyNetworkMs = 500;
  var historyVelocity = 0;
  var historyDirection = 0;
  var historyScrollAt = 0;
  var historyScrollTop = 0;
  var adjustedScrollTop = null;
  var historyInteraction = 0;
  var historyAnchorCleanup = null;
  var newFrames = 0;
  var presentationRequest = 0;
  var pendingActionReconcile = false;

  function noteScrollAdjustment() {
    historyScrollTop = log.scrollTop;
    historyScrollAt = 0;
    adjustedScrollTop = log.scrollTop;
    historyDirection = 0;
  }

  function setLogScrollTop(value) {
    var before = log.scrollTop;
    log.scrollTop = value;
    if (Math.abs(log.scrollTop - before) > 0.5) noteScrollAdjustment();
  }

  function hideScrollBtn() { scrollBtn.classList.remove("show"); }
  function showScrollBtn() { scrollBtn.classList.add("show"); }
  function scrollDown() { if (renderingHistory) return; setLogScrollTop(log.scrollHeight); hideScrollBtn(); }
  function isNearBottom() { return log.scrollHeight - log.scrollTop - log.clientHeight < 90; }

  function historyUrl(anchor) {
    var target = anchor === undefined ? historyAnchor : anchor;
    return "/api/workbench/history?limit=50" + (target ? "&anchor=" + encodeURIComponent(target) : "");
  }

  function edgeCursor(last) {
    var rows = Array.from(log.querySelectorAll('[data-history-cursor]'));
    return (last ? rows.at(-1) : rows[0])?.dataset.historyCursor;
  }

  function scrollAnchor() {
    var viewport = log.getBoundingClientRect();
    var row = Array.from(log.children).find(function (child) {
      var box = child.getBoundingClientRect();
      return box.height > 0 && box.bottom > viewport.top;
    });
    return row ? { row: row, top: row.getBoundingClientRect().top } : null;
  }

  function restoreScrollAnchor(anchor) {
    // Avatar deduplication changes row heights. Finish it before measuring the
    // restored position, rather than move the anchor in the next animation frame.
    syncTurnAuthors(log);
    if (anchor?.row.isConnected) {
      var box = anchor.row.getBoundingClientRect();
      if (box.height > 0 || anchor.row.classList.contains('command-series-control')) {
        setLogScrollTop(log.scrollTop + box.top - anchor.top);
      }
    }
  }

  async function stabilizeScrollAnchor(anchor, valid) {
    if (!anchor) return;
    var interaction = historyInteraction;
    var cid = getConversationId();
    var generation = historyGen;
    var top = log.scrollTop;
    for (var frame = 0; frame < 2; frame++) {
      await new Promise(requestAnimationFrame);
      if (historyInteraction !== interaction || cid !== getConversationId() || generation !== historyGen ||
        !anchor.row.isConnected || Math.abs(log.scrollTop - top) > 2 || (valid && !valid())) return;
      syncTurnAuthors(log);
      commandSeries.flush();
      restoreScrollAnchor(anchor);
      top = log.scrollTop;
    }
    historyAnchorCleanup?.();
    var queued = false;
    var stopped = false;
    var stop = function () {
      stopped = true;
      observer.disconnect();
      mutations.disconnect();
      clearTimeout(timer);
      if (historyAnchorCleanup === stop) historyAnchorCleanup = null;
    };
    var repair = function () {
      if (queued || stopped) return;
      queued = true;
      requestAnimationFrame(function () {
        queued = false;
        if (stopped) return;
        if (historyInteraction !== interaction || cid !== getConversationId() || generation !== historyGen ||
          !anchor.row.isConnected || Math.abs(log.scrollTop - top) > 2) { stop(); return; }
        restoreScrollAnchor(anchor);
        top = log.scrollTop;
      });
    };
    var observer = new ResizeObserver(repair);
    var mutations = new MutationObserver(repair);
    var root = anchor.row.closest('.msg-row') || anchor.row;
    var before = Array.from(log.children);
    var index = before.indexOf(root);
    before.slice(Math.max(0, index - 80), index + 1).forEach(row => observer.observe(row));
    mutations.observe(log, { childList: true, subtree: true, attributes: true, attributeFilter: ['class', 'style', 'hidden'] });
    var timer = setTimeout(stop, 1000);
    historyAnchorCleanup = stop;
  }

  function boundMessages(prepend) {
    commandSeries.flush();
    if (keepLoadedHistory) return;
    var byMessageId = getByMessageId();
    var anchor = scrollAnchor();
    var viewport = log.getBoundingClientRect();
    var selection = window.getSelection();
    var rows = Array.from(log.children).filter(row => row.classList.contains('msg-row'));
    var removedFront = false;
    var removedBack = false;
    var remaining = rows.length;
    while (remaining > 200 && rows.length) {
      var row = prepend ? rows.at(-1) : rows[0];
      var unit = commandSeries.members(row);
      var members = new Set(unit);
      if (unit.some(function (member) {
        var box = member.getBoundingClientRect();
        return !!member._chatEntry?.localMessage || (box.height > 0 && box.bottom > viewport.top && box.top < viewport.bottom) ||
          member.contains(document.activeElement) || commandSeries.focused(member) ||
          Array.from(member.querySelectorAll('video,audio')).some(media => !media.paused) ||
          (selection && !selection.isCollapsed && (member.contains(selection.anchorNode) || member.contains(selection.focusNode)));
      })) break;
      for (var member of unit) {
        var entry = member._chatEntry || Object.values(byMessageId).find(value => value.row === member);
        if (entry) removeEntry(entry); else member.remove();
      }
      rows = rows.filter(member => !members.has(member));
      remaining -= unit.length;
      if (prepend) { newerAvailable = true; viewingPast = true; removedBack = true; } else removedFront = true;
    }
    if (removedFront) historyCursor = edgeCursor(false) || historyCursor;
    if (removedBack) historyForwardCursor = edgeCursor(true) || historyForwardCursor;
    restoreScrollAnchor(anchor);
  }

  function displayedFrameEntry(frame) {
    var byMessageId = getByMessageId();
    var streamEpoch = getStreamEpoch();
    var keys = [
      frame.ui_message_id ? 'ui:' + frame.ui_message_id : null,
      frame.media_group_id,
      frame.record_id != null ? 'history:' + frame.record_id : null,
      frame.web_display?.reply_message_id,
      frame.message_id,
      frame.web_request_id ? 'send:' + frame.web_request_id : null,
      frame.upload_request_key ? 'upload:' + frame.upload_request_key : null,
      frame.queue_id ? 'queue:' + frame.queue_id : null,
      ...(frame.replace_message_ids || []),
      ...(frame.web_live?.epoch === streamEpoch ? frame.web_live.message_ids || [] : [])
    ];
    return keys.map(key => key != null ? byMessageId[key] : null).find(Boolean);
  }

  function cancelHistoryPage() {
    historyAnchorCleanup?.();
    historyPageVersion++;
    clearTimeout(historyPageRequest?.slowTimer);
    historyPageRequest?.controller.abort();
    historyPageRequest = null;
    historyLoading = false;
    historyError = null;
    historyPreloads.forEach(item => item.controller.abort());
    historyPreloads.clear();
    historyDirection = 0;
    historyVelocity = 0;
    historyScrollAt = 0;
  }

  function historyFetch(forward, cursor) {
    var cid = getConversationId();
    var key = historyGen + '|' + cid + '|' + forward + '|' + cursor;
    var cached = historyPreloads.get(key);
    var now = performance.now();
    if (cached?.error && now - cached.finished < 15000) return Promise.reject(cached.error);
    if (cached && (!cached.done || (!cached.dirty && now - cached.finished < 15000))) {
      historyPreloads.delete(key);
      historyPreloads.set(key, cached);
      return cached.promise;
    }
    if (cached) historyPreloads.delete(key);
    var item = { controller: new AbortController(), started: now, forward: forward, done: false, dirty: false, attempt: 0, retrying: false };
    item.promise = readHistory(signal => api('/api/workbench/history?limit=50&' + (forward ? 'after=' : 'before=') + encodeURIComponent(cursor), { signal, cache: 'no-store' }), {
      signal: item.controller.signal,
      onState: function (state) {
        Object.assign(item, state);
        if (historyPageRequest?.cacheKey === key && historyPreloads.get(key) === item) updateHistoryState();
      }
    }).then(function (data) {
      historyNetworkMs = Math.max(150, historyNetworkMs * 0.5 + (performance.now() - item.started) * 0.5);
      return data;
    }).catch(function (error) {
      item.error = error;
      throw error;
    }).finally(function () {
      item.done = true;
      item.finished = performance.now();
    });
    item.promise.catch(function () {});
    historyPreloads.set(key, item);
    if (historyPreloads.size > 8) {
      var active = historyPageRequest?.cacheKey;
      var oldest = [...historyPreloads].find(([id, value]) => id !== active && value.done)?.[0];
      if (oldest) historyPreloads.delete(oldest);
    }
    return item.promise;
  }

  function invalidateHistoryPreloads(forward) {
    historyPreloads.forEach(function (item, key) {
      if (item.forward === forward) {
        if (item.done) historyPreloads.delete(key); else item.dirty = true;
      }
    });
  }

  function primeHistory(forward, cursor, depth = 1) {
    if (!cursor) return;
    var generation = historyGen;
    var cid = getConversationId();
    historyFetch(forward, cursor).then(function (data) {
      if (depth > 0 && generation === historyGen && cid === getConversationId() && !data.reset) {
        var next = forward ? (data.next_cursor ? data.last_cursor : null) : data.next_cursor;
        if (next && next !== cursor) primeHistory(forward, next, depth - 1);
      }
    }).catch(function () {});
  }

  function scheduleHistoryPrefetch() {
    if (historyPrefetchScheduled) return;
    historyPrefetchScheduled = true;
    requestAnimationFrame(function () {
      historyPrefetchScheduled = false;
      if (!historyReady || isLoggedOut() || historyLoadController || historyError || !log.clientHeight) return;
      primeHistory(false, historyCursor);
      var forwardCursor = historyForwardCursor || edgeCursor(true);
      if (newerAvailable && viewingPast) primeHistory(true, forwardCursor);
      var lead = Math.min(10000, Math.max(1800, log.clientHeight * 3, historyVelocity * (historyNetworkMs + 600)));
      var nearTop = historyCursor && log.scrollTop <= lead;
      var nearBottom = newerAvailable && viewingPast && log.scrollHeight - log.scrollTop - log.clientHeight <= lead;
      if (!historyLoading) {
        if (nearBottom && historyDirection > 0) historyPage(true);
        else if (nearTop && historyDirection < 0) historyPage(false);
        else if (nearBottom && !historyCursor && historyDirection >= 0) historyPage(true);
      }
    });
  }

  function sortHistoryRows() {
    var rows = Array.from(log.children).filter(row => row._historyOrder);
    rows.sort((a, b) => a._historyOrder[0] - b._historyOrder[0] || a._historyOrder[1] - b._historyOrder[1] || a._historyOrder[2].localeCompare(b._historyOrder[2]));
    var next = log.firstElementChild;
    for (var row of rows) {
      if (row !== next) {
        if (log.moveBefore) log.moveBefore(row, next); else log.insertBefore(row, next);
      }
      next = row.nextElementSibling;
    }
    syncTurnAuthors(log);
  }

  function updateHistoryState() {
    document.getElementById('wb-chat').classList.toggle('history-past', viewingPast);
    document.getElementById('wb-chat').classList.toggle('history-top', log.scrollTop < 8 && !!historyCursor);
    document.getElementById('wb-chat').classList.toggle('history-error', !!historyError);
    var status = document.getElementById('history-loading-state');
    var loading = historyPageRequest || historyLoadController;
    var cached = historyPageRequest && historyPreloads.get(historyPageRequest.cacheKey);
    var retrying = !!(cached?.retrying || loading?.retrying);
    var slow = !!loading && (retrying || performance.now() - loading.started >= 1600);
    var forward = !!(historyPageRequest?.forward || historyError?.forward);
    status.hidden = !historyError && !loading;
    status.setAttribute('aria-busy', String(!!loading));
    status.dataset.state = historyError ? 'error' : retrying ? 'retrying' : slow ? 'slow' : 'loading';
    status.dataset.edge = forward ? 'bottom' : 'top';
    document.getElementById('history-retry').hidden = !historyError && !slow;
    document.getElementById('history-retry').textContent = historyError ? (historyError.baseline ? '重试加载' : forward ? '重试较新消息' : '重试加载历史') : '立即重试';
    document.getElementById('wb-history-state').textContent = historyError ? '加载失败：' + historyError.message :
      loading ? (retrying ? '网络较慢，正在重试…' : slow ? '正在等待历史记录…' : forward ? '正在加载较新消息…' : '正在加载历史记录…') : newFrames ? '有 ' + newFrames + ' 条新动态' : '';
  }

  function historyControls(data) {
    historyCursor = data.before ? (data.before.has_more ? data.before.cursor : null) : data.next_cursor || null;
    historyForwardCursor = data.after?.cursor || data.last_cursor || null;
    newerAvailable = data.after ? (!!data.after.has_more || !!historyAnchor) : !!historyAnchor;
    viewingPast = !!historyAnchor;
    newFrames = 0;
    unseenHistoryFrames.clear();
    updateHistoryState();
  }

  async function historyPage(forward) {
    var cursor = forward ? (historyForwardCursor || edgeCursor(true)) : historyCursor;
    if (!cursor || historyLoading || (forward && !newerAvailable)) return;
    var cid = getConversationId();
    var request = {
      controller: new AbortController(),
      version: ++historyPageVersion,
      generation: historyGen,
      cid: cid,
      cacheKey: historyGen + '|' + cid + '|' + forward + '|' + cursor,
      newFrames: newFrames,
      forward: forward,
      started: performance.now()
    };
    historyPageRequest = request;
    historyLoading = true;
    historyError = null;
    updateHistoryState();
    var current = function () {
      return historyPageRequest === request && request.version === historyPageVersion &&
        request.generation === historyGen && request.cid === getConversationId();
    };
    request.slowTimer = setTimeout(function () { if (current()) updateHistoryState(); }, 1600);
    try {
      var data = await historyFetch(forward, cursor);
      if (!current()) return;
      if (data.conversation_id && request.cid && data.conversation_id !== request.cid) {
        throw new Error('会话已变化，请重试加载历史');
      }
      var uiGen = getUiGeneration();
      if (data.reset || (Number.isSafeInteger(data.ui_generation) && uiGen !== null && data.ui_generation !== uiGen)) {
        historyAnchor = null;
        viewingPast = false;
        await resync(true, true);
        return;
      }
      var anchor = scrollAnchor();
      var first = log.firstChild;
      var byMessageId = getByMessageId();
      var uiRevisions = getUiRevisions();
      var uiDeleted = getUiDeleted();
      renderingHistory++;
      try {
        (data.messages || []).forEach(function (m) {
          var id = m.history_key || (m.ui_message_id ? 'ui:' + m.ui_message_id : 'history:' + m.id);
          if (byMessageId[id]) return;
          if (m.ui_message_id && (uiDeleted[m.ui_message_id] || m.revision < (uiRevisions[m.ui_message_id] || 0))) return;
          var entry = putHistoryFrame(m, getStreamEpoch(), { deferPlace: true });
          if (m.ui_message_id) uiRevisions[m.ui_message_id] = m.revision;
          if (!forward) {
            log.insertBefore(entry.row, first);
            (entry.mediaEntries || []).forEach(media => log.insertBefore(media.row, first));
          }
        });
        if (!forward && data.messages?.length) keepLoadedHistory = true;
        if (historyAnchor) sortHistoryRows();
        syncTurnAuthors(log);
        commandSeries.flush();
        restoreScrollAnchor(anchor);
        boundMessages(!forward);
        if (forward) {
          historyForwardCursor = data.last_cursor || historyForwardCursor;
          newerAvailable = !!data.next_cursor || newFrames > request.newFrames;
          historyCursor = edgeCursor(false) || historyCursor;
        } else {
          historyForwardCursor = edgeCursor(true) || historyForwardCursor;
          historyCursor = (data.messages?.length && data.next_cursor !== cursor) ? data.next_cursor || null : null;
        }
        updateHistoryState();
        restoreScrollAnchor(anchor);
        await stabilizeScrollAnchor(anchor, current);
      } finally {
        renderingHistory--;
      }
    } catch (err) {
      if (current() && err.name !== 'AbortError') {
        historyError = { forward: forward, message: err.message, retryable: canRetryHistory(err) };
      }
    } finally {
      clearTimeout(request.slowTimer);
      if (current()) {
        if (!historyError) historyPreloads.delete(request.cacheKey);
        historyPageRequest = null;
        historyLoading = false;
        historyScrollTop = log.scrollTop;
        updateHistoryState();
        scheduleHistoryPrefetch();
      }
    }
  }

  function retryHistory() {
    var baseline = !!historyError?.baseline || !!historyLoadController;
    var direction = !!(historyError?.forward || historyPageRequest?.forward);
    if (baseline) { resync(true).catch(function () {}); return; }
    cancelHistoryPage();
    historyPage(direction);
  }

  function beginHistoryLoad() {
    var controller = historyLoadController = new AbortController();
    controller.started = performance.now();
    controller.slowTimer = setTimeout(function () { if (historyLoadController === controller) updateHistoryState(); }, 1600);
    controller.signal.addEventListener('abort', () => clearTimeout(controller.slowTimer), { once: true });
    updateHistoryState();
    return controller;
  }

  function finishHistoryLoad(controller) {
    clearTimeout(controller.slowTimer);
    if (historyLoadController === controller) { historyLoadController = null; updateHistoryState(); }
  }

  function readHistorySnapshot(path, controller) {
    return readHistory(signal => api(path, { signal, cache: 'no-store' }), {
      signal: controller.signal,
      onState: function (state) {
        Object.assign(controller, state);
        if (historyLoadController === controller) updateHistoryState();
      }
    });
  }

  function returnToLatest() {
    if (location.hash.includes('?conversation=')) {
      history.replaceState(null, '', window.XGentConversations?.href(getConversationId()) || '#/chat');
      document.getElementById('source-navigation').hidden = true;
    }
    historyAnchor = null;
    viewingPast = false;
    newFrames = 0;
    resync(true, true).then(scrollDown).catch(function () {});
  }

  function loadHistory(replaceView = false) {
    if (!getConversationId()) {
      cancelHistoryPage();
      historyLoadController?.abort();
      historyGen++;
      var genEmpty = historyGen;
      var emptyController = beginHistoryLoad();
      return api('/api/events', { signal: emptyController.signal }).then(function (data) {
        if (genEmpty !== historyGen || getConversationId()) return;
        if (data.epoch && Number.isSafeInteger(data.cursor)) { setStreamEpoch(data.epoch); setStreamCursor(data.cursor); }
        setUiGeneration(null);
        setQueueEnabled(true);
        historyAnchor = null;
        historyControls({ messages: [] });
        var retained = new Set();
        retainLocalMessages(retained, null);
        Array.from(new Set(Object.values(getByMessageId()))).forEach(entry => { if (!retained.has(entry)) removeEntry(entry); });
        resetByMessageId();
        log.replaceChildren();
        resetMessageCounters();
        retainLocalMessages(retained, null);
        setBusy(false);
        hideTyping();
        updateEmptyState();
        updateHistoryState();
        syncSendState();
      }).finally(() => finishHistoryLoad(emptyController));
    }
    var visible = scrollAnchor();
    var row = visible?.row;
    var readingAnchor = !replaceView && (viewingPast || !isNearBottom()) &&
      (row?.dataset.uiMessageId ? 'ui:' + row.dataset.uiMessageId : row?.dataset.recordId ? 'history:' + row.dataset.recordId : null);
    var oldFirst = edgeCursor(false);
    var oldLast = edgeCursor(true);
    cancelHistoryPage();
    historyLoadController?.abort();
    var controller = beginHistoryLoad();
    historyGen++;
    var gen = historyGen;
    var requestedCid = getConversationId();
    var wasNearBottom = isNearBottom();
    var top = log.scrollTop;
    var unavailableAnchor = false;
    var response = readHistorySnapshot(historyUrl(readingAnchor || historyAnchor), controller).catch(async function (error) {
      if ([404, 409].includes(error.status) && window.XGentConversations) {
        await window.XGentConversations.refresh();
        if (controller.signal.aborted || gen !== historyGen || requestedCid !== getConversationId()) return;
      }
      if (!readingAnchor || error.status !== 404 || controller.signal.aborted || gen !== historyGen || requestedCid !== getConversationId()) throw error;
      unavailableAnchor = true;
      return readHistorySnapshot(historyUrl(null), controller);
    });
    return response.then(async function (data) {
      if (gen !== historyGen || requestedCid !== getConversationId()) return;
      if (data.conversation_id && requestedCid && data.conversation_id !== requestedCid) {
        throw new Error('会话已变化，请重新加载');
      }
      if (!getConversationId() && data.conversation_id) {
        setConversationId(data.conversation_id);
        if (!input.value) { try { input.value = sessionStorage.getItem(draftKey()) || ''; } catch (e) {} }
        syncSendState();
      }
      if (typeof data.queue_enabled === 'boolean') setQueueEnabled(data.queue_enabled);
      var currentUiGen = getUiGeneration();
      var sameGeneration = currentUiGen === null || data.ui_generation == null || currentUiGen === data.ui_generation;
      var preserveReading = !!readingAnchor && sameGeneration && !unavailableAnchor && !data.reset;
      var currentAnchor = preserveReading ? scrollAnchor() : null;
      if (unavailableAnchor || !sameGeneration) historyAnchor = null;
      if (!preserveReading) { historyControls(data); keepLoadedHistory = !!historyAnchor; }
      else keepLoadedHistory = true;
      if (!sameGeneration) { setUiRevisions({}); setUiDeleted({}); }
      setUiGeneration(Number.isSafeInteger(data.ui_generation) ? data.ui_generation : null);
      var uiRevisions = getUiRevisions();
      var uiDeleted = getUiDeleted();
      (data.ui_tombstones || []).forEach(function (item) { uiRevisions[item.ui_message_id] = item.revision; uiDeleted[item.ui_message_id] = true; });
      var byMessageId = getByMessageId();
      var retained = new Set();
      if (((historyAnchor && !replaceView) || preserveReading) && sameGeneration) {
        Object.values(byMessageId).forEach(entry => {
          if (entry?.row.isConnected && (entry.durable || entry.ui) && (!entry.ui || !uiDeleted[entry.ui.id])) retained.add(entry);
        });
      }
      (data.messages || []).forEach(function (m) {
        if (m.ui_message_id && uiDeleted[m.ui_message_id]) return;
        var entry = putHistoryFrame(m, data.live?.epoch, { deferPlace: true });
        if (m.ui_message_id) uiRevisions[m.ui_message_id] = m.revision;
        retained.add(entry);
        if (entry.row.parentNode !== log) log.appendChild(entry.row);
        (entry.mediaEntries || []).forEach(child => log.appendChild(child.row));
      });
      var live = data.live;
      if (live && Number.isSafeInteger(live.cursor) && live.epoch) {
        setSnapshotWatermark({ epoch: getStreamEpoch(), cursor: getStreamCursor() });
        setStreamEpoch(live.epoch);
        setStreamCursor(live.cursor);
        var activeCid = getConversationId();
        (live.frames || []).filter(frame => !frame.conversation_id || frame.conversation_id === activeCid).forEach(function (frame) {
          rememberRun(frame);
          if (preserveReading && !displayedFrameEntry(frame)) {
            var key = frame.record_id != null ? 'history:' + frame.record_id : frame.ui_message_id ? 'ui:' + frame.ui_message_id : frame.message_id;
            if (!unseenHistoryFrames.has(key)) { unseenHistoryFrames.add(key); newFrames++; }
            newerAvailable = true;
            viewingPast = true;
            return;
          }
          var entry = putTextFrame('ai', frame);
          retained.add(entry);
          log.appendChild(entry.row);
        });
      }
      retainLocalMessages(retained, requestedCid);
      Array.from(new Set(Object.values(byMessageId))).forEach(function (entry) {
        if (!retained.has(entry)) {
          removeEntry(entry);
          Object.keys(byMessageId).forEach(key => { if (byMessageId[key] === entry) delete byMessageId[key]; });
        }
      });
      var retainedRows = new Set();
      retained.forEach(entry => { retainedRows.add(entry.row); (entry.mediaEntries || []).forEach(child => retainedRows.add(child.row)); });
      Array.from(log.children).forEach(child => { if (!retainedRows.has(child)) child.remove(); });
      sortHistoryRows();
      if (preserveReading) {
        if (edgeCursor(false) !== oldFirst) historyCursor = data.before ? (data.before.has_more ? data.before.cursor : null) : data.next_cursor || null;
        if (edgeCursor(true) !== oldLast) { historyForwardCursor = data.after?.cursor || data.last_cursor || edgeCursor(true); newerAvailable = !!data.after?.has_more; }
      }
      if (typeof data.busy === 'boolean') setBusy(data.busy);
      if (data.busy && !(live?.frames || []).length && (!data.running || data.running.conversation_id === getConversationId())) showTyping(); else hideTyping();
      if (historyAnchor && !preserveReading) {
        var target = byMessageId[historyAnchor];
        if (target) { commandSeries.reveal(target.row); target.row.scrollIntoView({ block: 'center' }); }
      }
      updateEmptyState();
      if (preserveReading) restoreScrollAnchor(currentAnchor);
      boundMessages(!!historyAnchor || preserveReading);
      if (historyAnchor && !preserveReading) {
        var targetAfter = byMessageId[historyAnchor];
        if (targetAfter) { commandSeries.reveal(targetAfter.row); targetAfter.row.scrollIntoView({ block: 'center' }); }
      } else if (preserveReading) restoreScrollAnchor(currentAnchor);
      else if (wasNearBottom) scrollDown(); else setLogScrollTop(top);
      if (preserveReading) await stabilizeScrollAnchor(currentAnchor, () => gen === historyGen && requestedCid === getConversationId());
      updateHistoryState();
      if (historyAnchor) {
        var focusEntry = byMessageId[historyAnchor];
        if (focusEntry) {
          focusEntry.row.classList.add('wb-focus');
          setTimeout(() => focusEntry.row.classList.remove('wb-focus'), 2000);
        }
      }
    }).finally(function () { finishHistoryLoad(controller); });
  }

  function resync(force, replaceView = false) {
    if (historyRequest && !force && !replaceView) return historyRequest;
    historyReady = false;
    btnSend.disabled = true;
    var requestGeneration = historyGen + 1;
    var request = loadHistory(replaceView).then(function () {
      if (requestGeneration === historyGen) { flushPending(); updateEmptyState(); }
    }).catch(function (err) {
      if (requestGeneration !== historyGen) return;
      if (err.name === 'AbortError') return;
      historyError = { baseline: true, message: err.message, retryable: canRetryHistory(err) };
      updateHistoryState();
      toast('历史加载失败：' + err.message, true);
      setConnState('disconnected');
      throw err;
    }).finally(function () { if (historyRequest === request) historyRequest = null; });
    historyRequest = request;
    return request;
  }

  async function refreshPresentation(requestedIds) {
    var version = ++presentationRequest;
    var cid = getConversationId();
    var byMessageId = getByMessageId();
    var ids = Array.from(new Set([
      ...Object.values(byMessageId).map(e => Number(e.row.dataset.recordId)).filter(Number.isSafeInteger),
      ...(requestedIds || []).filter(Number.isSafeInteger)
    ]));
    if (!ids.length) return;
    var anchor = Array.from(log.children).find(r => r.classList.contains('msg-row') && r.getBoundingClientRect().bottom > log.getBoundingClientRect().top);
    var top = anchor?.getBoundingClientRect().top;
    var stick = isNearBottom();
    var results = [];
    for (var i = 0; i < ids.length; i += 100) {
      results.push(await api('/api/workbench/history?presentation_ids=' + ids.slice(i, i + 100).join(',') + '&conversation_id=' + encodeURIComponent(cid)));
      if (version !== presentationRequest || cid !== getConversationId()) return;
    }
    invalidateHistoryPreloads(false);
    invalidateHistoryPreloads(true);
    renderingHistory++;
    try {
      for (var data of results) {
        if (data.ui_generation !== getUiGeneration()) return;
        for (var m of data.messages) putHistoryFrame(m, getStreamEpoch(), { deferPlace: true });
      }
    } finally {
      renderingHistory--;
    }
    sortHistoryRows();
    updateEmptyState();
    if (stick) scrollDown(); else if (anchor?.isConnected) log.scrollTop += anchor.getBoundingClientRect().top - top;
  }

  function reconcileUnboundUserMessages() {
    var cid = getConversationId();
    if (isLoggedOut() || !cid) return;
    var rows = Array.from(log.querySelectorAll('.msg-row.user')).filter(row => !row.dataset.recordId || !row._chatEntry?.conversationActions);
    var errorRows = Array.from(log.querySelectorAll('.msg-row.sys[data-record-id]')).filter(row => row._chatEntry?.messageType === 'runtime_error' && !row._chatEntry?.conversationActions);
    var assistantRows = Array.from(log.querySelectorAll('.msg-row.ai, .msg-row.sys'))
      .filter(row => row.classList.contains('ai') || row._chatEntry?.messageType === 'runtime_error');
    var assistantTail = assistantRows.slice(-1);
    var unboundAssistant = assistantTail.some(row => !row.dataset.recordId);
    if (!rows.length && !errorRows.length && !assistantTail.length) return;
    var generation = historyGen;
    var ids = Array.from(new Set([...rows, ...errorRows, ...assistantTail].map(row => row.dataset.recordId).filter(Boolean)));
    var paths = [];
    if (rows.some(row => !row.dataset.recordId) || unboundAssistant) paths.push('/api/workbench/history?limit=50');
    for (var index = 0; index < ids.length; index += 100) paths.push('/api/workbench/history?presentation_ids=' + ids.slice(index, index + 100).join(','));
    Promise.all(paths.map(path => api(path + '&conversation_id=' + encodeURIComponent(cid)))).then(function (results) {
      if (cid !== getConversationId() || generation !== historyGen) return;
      var byMessageId = getByMessageId();
      var stillRunning = false;
      var appliedTailAction = false;
      for (var data of results) {
        if (data.running) stillRunning = true;
        for (var message of data.messages || []) {
          var existing = byMessageId['history:' + (message.record_id ?? message.id)];
          if (existing) {
            if (message.turn_id) existing.row.dataset.turnId = String(message.turn_id);
            if (message.reply_group_id) existing.row.dataset.replyGroupId = String(message.reply_group_id);
            if (message.ai_generation) applyAiGeneration(existing, message.timestamp, message.ai_generation);
            if (message.conversation_actions) {
              setConversationActions(existing, message);
              if (message.conversation_actions.retry) appliedTailAction = true;
            }
          } else if (message.role === 'user' || (unboundAssistant && (message.role === 'assistant' || message.msg_type === 'runtime_error'))) {
            putHistoryFrame(message, getStreamEpoch());
          }
        }
      }
      if (!stillRunning && (appliedTailAction || !assistantTail.length)) pendingActionReconcile = false;
      syncTurnAuthors(log);
    }).catch(function () {});
  }

  function noteHistoryIntent(direction) {
    if (!direction) return;
    historyInteraction++;
    historyDirection = Math.sign(direction);
    scheduleHistoryPrefetch();
  }

  function installListeners() {
    document.getElementById('history-retry').onclick = retryHistory;
    window.addEventListener('online', () => { if (historyError?.retryable && !isLoggedOut()) retryHistory(); });

    log.addEventListener("scroll", function () {
      var now = performance.now();
      var delta = log.scrollTop - historyScrollTop;
      var elapsed = now - historyScrollAt;
      var adjusted = adjustedScrollTop != null && Math.abs(log.scrollTop - adjustedScrollTop) < 2;
      adjustedScrollTop = null;
      if (!adjusted && Math.abs(delta) > 3) {
        historyInteraction++;
        historyDirection = Math.sign(delta);
        if (historyScrollAt && elapsed < 1500) historyVelocity = Math.abs(delta) / Math.max(16, elapsed);
      }
      historyScrollTop = log.scrollTop;
      historyScrollAt = now;
      document.getElementById('wb-chat').classList.toggle('history-top', log.scrollTop < 8 && !!historyCursor);
      if (isNearBottom()) hideScrollBtn(); else showScrollBtn();
      scheduleHistoryPrefetch();
    }, { passive: true });

    log.addEventListener('wheel', event => noteHistoryIntent(event.deltaY), { passive: true });
    var historyTouchY = null;
    log.addEventListener('touchstart', event => { historyInteraction++; historyTouchY = event.touches[0]?.clientY ?? null; }, { passive: true });
    log.addEventListener('pointerdown', () => historyInteraction++, { passive: true });
    log.addEventListener('touchmove', event => {
      var y = event.touches[0]?.clientY;
      if (historyTouchY != null && y != null) noteHistoryIntent(historyTouchY - y);
      historyTouchY = y ?? null;
    }, { passive: true });
    log.addEventListener('touchend', () => { historyTouchY = null; }, { passive: true });
    log.addEventListener('keydown', event => {
      if (event.target.closest('input,textarea,select,[contenteditable]')) return;
      if (['ArrowUp', 'PageUp', 'Home'].includes(event.key)) noteHistoryIntent(-1);
      if (['ArrowDown', 'PageDown', 'End'].includes(event.key)) noteHistoryIntent(1);
    });
    new ResizeObserver(scheduleHistoryPrefetch).observe(log);
    scrollBtn.addEventListener("click", function () {
      if (viewingPast || keepLoadedHistory) returnToLatest(); else scrollDown();
      triggerHaptic();
    });
  }

  function noteUnseenFrame(frame) {
    var newId = frame.web_display?.reply_message_id ?? frame.ui_message_id ?? frame.record_id ?? frame.message_id;
    if (newId == null || !unseenHistoryFrames.has(newId)) { newFrames++; unseenHistoryFrames.add(newId); }
    invalidateHistoryPreloads(true);
    newerAvailable = true;
    updateHistoryState();
  }

  function resetToLiveView(resetNewer) {
    historyAnchor = null;
    viewingPast = false;
    newFrames = 0;
    if (resetNewer) { newerAvailable = false; updateHistoryState(); }
  }

  function resetForMaterialized() {
    cancelHistoryPage();
    historyLoadController?.abort();
    historyGen++;
    historyCursor = null;
    historyForwardCursor = null;
    historyAnchor = null;
    viewingPast = false;
    newerAvailable = false;
    newFrames = 0;
  }

  function resetForConversationSwitch() {
    historyGen++;
    historyAnchor = null;
    historyCursor = null;
    viewingPast = false;
    keepLoadedHistory = false;
    newFrames = 0;
    newerAvailable = false;
  }

  function resetForLogout() {
    cancelHistoryPage();
    historyLoadController?.abort();
    historyGen++;
    historyReady = false;
  }

  return {
    isReady: function () { return historyReady; },
    setReady: function (v) { historyReady = !!v; },
    getGen: function () { return historyGen; },
    getRequest: function () { return historyRequest; },
    isRendering: function () { return renderingHistory > 0; },
    beginRender: function () { renderingHistory++; },
    endRender: function () { renderingHistory--; },
    isViewingPast: function () { return viewingPast; },
    setAnchor: function (v) { historyAnchor = v; },
    resetToLiveView: resetToLiveView,
    noteUnseenFrame: noteUnseenFrame,
    noteScrollAdjustment: noteScrollAdjustment,
    setLogScrollTop: setLogScrollTop,
    scrollDown: scrollDown,
    isNearBottom: isNearBottom,
    hideScrollBtn: hideScrollBtn,
    showScrollBtn: showScrollBtn,
    scrollAnchor: scrollAnchor,
    restoreScrollAnchor: restoreScrollAnchor,
    stabilizeScrollAnchor: stabilizeScrollAnchor,
    boundMessages: boundMessages,
    displayedFrameEntry: displayedFrameEntry,
    cancelHistoryPage: cancelHistoryPage,
    invalidateHistoryPreloads: invalidateHistoryPreloads,
    scheduleHistoryPrefetch: scheduleHistoryPrefetch,
    sortHistoryRows: sortHistoryRows,
    updateHistoryState: updateHistoryState,
    resync: resync,
    refreshPresentation: refreshPresentation,
    reconcileUnboundUserMessages: reconcileUnboundUserMessages,
    setPendingActionReconcile: function (v) { pendingActionReconcile = !!v; },
    isPendingActionReconcile: function () { return pendingActionReconcile; },
    resetForMaterialized: resetForMaterialized,
    resetForConversationSwitch: resetForConversationSwitch,
    resetForLogout: resetForLogout,
    installListeners: installListeners
  };
}
