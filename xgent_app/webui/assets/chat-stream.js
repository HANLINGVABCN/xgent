export function createChatStream(ctx) {
  var statusText = ctx.statusText;
  var isLoggedOut = ctx.isLoggedOut;
  var isHistoryReady = ctx.isHistoryReady;
  var setHistoryReady = ctx.setHistoryReady;
  var isConversationBusy = ctx.isConversationBusy;
  var getHistoryRequest = ctx.getHistoryRequest;
  var api = ctx.api;
  var toast = ctx.toast;
  var resync = ctx.resync;
  var cancelUploads = ctx.cancelUploads;
  var applyFrame = ctx.applyFrame;
  var updateSendAvailability = ctx.updateSendAvailability;
  var scheduleHistoryPrefetch = ctx.scheduleHistoryPrefetch;
  var refreshQueue = ctx.refreshQueue;
  var setReconcileAfterTurn = ctx.setReconcileAfterTurn;

  var evtSource = null;
  var reconnectTimer = null;
  var reconnectDelay = 1000;
  var streamWatchdog = null;
  var streamGeneration = 0;
  var streamEpoch = null;
  var streamCursor = null;
  var pollController = null;
  var liveStarted = false;
  var preferPolling = /(^|\.)trycloudflare\.com$/i.test(location.hostname);
  var currentConnState = "";
  var pendingFrames = [];
  var snapshotWatermark = null;

  function flushPending() {
    setHistoryReady(true);
    var queued = pendingFrames;
    pendingFrames = [];
    queued.forEach(function (event) {
      try { receiveEvent(event.epoch, event.id, event.frame); }
      catch (e) { console.error('消息渲染失败', e); }
    });
    updateSendAvailability();
    scheduleHistoryPrefetch();
    refreshQueue();
  }

  function setConnState(state) {
    var prev = currentConnState;
    currentConnState = state || "";
    var cls = "conn-dot" + (state ? " " + state : "");
    var busy = isConversationBusy();
    if (state === "connecting") statusText.innerHTML = '<span class="' + cls + '"></span> 连接中…';
    else if (state === "disconnected") statusText.innerHTML = '<span class="' + cls + '"></span> 已断开，重连中…';
    else if (busy) statusText.innerHTML = '<span class="conn-dot"></span> 思考与生成中…';
    else statusText.innerHTML = '<span class="' + cls + '"></span> 在线';
    statusText.classList.toggle("busy", busy && !state);
    updateSendAvailability();
    if (prev !== currentConnState) {
      window.dispatchEvent(new CustomEvent('xgent-live-state', {
        detail: { state: currentConnState, previous: prev, connected: currentConnState === '' }
      }));
    }
  }

  function stopLiveTransport() {
    streamGeneration++;
    if (evtSource) { evtSource.close(); evtSource = null; }
    if (pollController) { pollController.abort(); pollController = null; }
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    if (streamWatchdog) { clearTimeout(streamWatchdog); streamWatchdog = null; }
  }

  function receiveEvent(epoch, id, frame) {
    if (!isHistoryReady()) {
      if (frame && frame.type === 'conversation_state') window.XGentConversations?.accept(frame);
      pendingFrames.push({ epoch: epoch, id: id, frame: frame });
      if (pendingFrames.length > 2000) { pendingFrames = []; startPolling(); }
      return;
    }
    if (epoch !== streamEpoch) {
      if (snapshotWatermark && epoch === snapshotWatermark.epoch) return;
      pendingFrames.push({ epoch: epoch, id: id, frame: frame });
      resync().catch(function () {});
      return;
    }
    if (id <= streamCursor) return;
    if (id !== streamCursor + 1) { startPolling(); return; }
    streamCursor = id;
    applyFrame(frame);
  }

  function startPolling() {
    if (isLoggedOut()) return;
    stopLiveTransport();
    preferPolling = true;
    var generation = streamGeneration;
    setConnState("connecting");
    async function poll() {
      if (generation !== streamGeneration) return;
      var controller = new AbortController();
      pollController = controller;
      var timeout = setTimeout(function () { controller.abort(); }, 30000);
      try {
        if (!isHistoryReady() || streamCursor === null) await resync();
        if (generation !== streamGeneration) return;
        // A long poll waits for future changes, not initial readiness. Enable the
        // composer as soon as the authenticated snapshot is available.
        setConnState();
        var query = streamCursor === null ? "" : "?after=" + streamCursor + "&epoch=" + encodeURIComponent(streamEpoch) + "&wait=20";
        var data = await api("/api/events" + query, { cache: "no-store", signal: controller.signal });
        if (generation !== streamGeneration) return;
        if (!data.epoch || !Number.isSafeInteger(data.cursor) || !Array.isArray(data.events)) {
          throw new Error("实时更新响应无效");
        }
        var reset = !!data.reset || (streamEpoch !== null && data.epoch !== streamEpoch);
        var first = streamEpoch === null;
        if (first || reset) {
          pendingFrames = [];
          setConnState("connecting");
          if (reset) cancelUploads("连接已重新同步");
        }
        if (first || reset) {
          await resync();
          if (generation !== streamGeneration) return;
          if (streamEpoch === null || (reset && streamEpoch !== data.epoch)) {
            streamEpoch = data.epoch;
            streamCursor = data.cursor;
          }
          if (reset) toast("连接已恢复，已重新同步历史记录");
        }
        if (!first && !reset) {
          data.events.forEach(function (event) {
            if (generation === streamGeneration) receiveEvent(event.epoch, event.id, event.frame);
          });
          if (generation !== streamGeneration) return;
          streamCursor = Math.max(streamCursor, data.cursor);
        }
        setConnState(data.more ? "connecting" : "");
        reconnectDelay = 1000;
        reconnectTimer = setTimeout(poll, 0);
      } catch (err) {
        if (generation !== streamGeneration) return;
        setReconcileAfterTurn(true);
        cancelUploads("连接中断");
        setConnState("disconnected");
        reconnectTimer = setTimeout(poll, reconnectDelay);
        reconnectDelay = Math.min(reconnectDelay * 1.5, 30000);
      } finally {
        clearTimeout(timeout);
        if (pollController === controller) pollController = null;
      }
    }
    poll();
  }

  function connectStream() {
    if (isLoggedOut()) return;
    liveStarted = true;
    if (preferPolling || streamEpoch !== null || typeof EventSource === "undefined") { startPolling(); return; }
    stopLiveTransport();
    setConnState("connecting");
    var generation = streamGeneration;
    var source = evtSource = new EventSource("/api/stream");
    function watch(timeout) {
      if (streamWatchdog) clearTimeout(streamWatchdog);
      streamWatchdog = setTimeout(function () {
        if (generation === streamGeneration) startPolling();
      }, timeout);
    }
    // HTTP headers alone do not prove that a proxy forwards event bodies.
    watch(6000);
    source.addEventListener("ready", function (e) {
      if (generation !== streamGeneration) return;
      try {
        var data = JSON.parse(e.data);
        if (!data.epoch || !Number.isSafeInteger(data.cursor) || data.cursor < 0) {
          throw new Error("实时连接响应无效");
        }
        setConnState();
        reconnectDelay = 1000;
        var syncing = getHistoryRequest() || (!isHistoryReady() ? resync() : Promise.resolve());
        syncing.then(function () {
          if (generation !== streamGeneration) return;
          if (streamEpoch !== data.epoch || streamCursor < data.cursor) startPolling();
        }).catch(function () { if (generation === streamGeneration) startPolling(); });
        watch(25000);
      } catch (err) { startPolling(); }
    });
    source.addEventListener("ping", function () {
      if (generation === streamGeneration) watch(25000);
    });
    source.onmessage = function (e) {
      if (generation !== streamGeneration) return;
      try {
        var id = /^([a-f0-9]+):(\d+)$/.exec(e.lastEventId);
        if (!id) { startPolling(); return; }
        receiveEvent(id[1], Number(id[2]), JSON.parse(e.data));
        if (generation === streamGeneration) watch(25000);
      } catch (err) { startPolling(); }
    };
    source.onerror = function () {
      if (generation !== streamGeneration) return;
      if (navigator.onLine === false) disconnectStream(); else startPolling();
    };
  }

  function disconnectStream() {
    stopLiveTransport();
    setReconcileAfterTurn(true);
    // 实时通道重连不代表上传失败；HTTP 接收与本地预览继续保留。
    setConnState("disconnected");
    if (navigator.onLine !== false) {
      reconnectTimer = setTimeout(connectStream, reconnectDelay);
      reconnectDelay = Math.min(reconnectDelay * 1.5, 30000);
    }
  }

  function installListeners() {
    window.addEventListener("offline", function () { if (liveStarted) disconnectStream(); });
    window.addEventListener("online", function () {
      if (liveStarted && !isLoggedOut()) { reconnectDelay = 1000; connectStream(); }
    });
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && liveStarted && !isLoggedOut() && navigator.onLine !== false && (reconnectTimer || currentConnState === "disconnected")) {
        reconnectDelay = 1000;
        connectStream();
      }
    });
  }

  function resetForLogout() {
    stopLiveTransport();
    pendingFrames = [];
    streamEpoch = null;
    streamCursor = null;
  }

  return {
    getEpoch: function () { return streamEpoch; },
    setEpoch: function (value) { streamEpoch = value; },
    getCursor: function () { return streamCursor; },
    setCursor: function (value) { streamCursor = value; },
    getConnState: function () { return currentConnState; },
    setConnState: setConnState,
    setSnapshotWatermark: function (value) { snapshotWatermark = value; },
    clearPendingFrames: function () { pendingFrames = []; },
    flushPending: flushPending,
    stopLiveTransport: stopLiveTransport,
    receiveEvent: receiveEvent,
    startPolling: startPolling,
    connectStream: connectStream,
    disconnectStream: disconnectStream,
    installListeners: installListeners,
    resetForLogout: resetForLogout
  };
}
