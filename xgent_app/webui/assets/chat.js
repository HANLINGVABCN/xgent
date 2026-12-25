import {svgIcon,escapeHtml,sanitizeHtml,htmlWithLineBreaks,renderMarkdown,renderText,renderBubbleBody} from './chat-view.js';
import {syncAskForm} from './ask-form.js';
import {installCommandSeries} from './command-series.js';
import {decorateBrandAuthor} from './branding.js';
import {initializeTheme} from './theme.js';
import {preventAutofill} from './input-policy.js';
import {syncVisualPage,syncReplyPages} from './visual-pages.js';
import {installCommandResults,updateCommandCards} from './command-output.js';
import {installViewportFit} from './viewport.js';
import {createChatMedia,mediaKindFromName} from './chat-media.js';
import {createChatSearch} from './chat-search.js';
import {createLegacySettings} from './chat-settings-legacy.js';
import {createChatBranching} from './chat-branching.js';
import {createChatRender} from './chat-render.js';
import {createChatVoice} from './chat-voice.js';
import {createChatUploads} from './chat-uploads.js';
import {createChatQueue} from './chat-queue.js';
import {createChatStream} from './chat-stream.js';
import {createChatHistory} from './chat-history.js';
import {createChatActions} from './chat-actions.js';
(function () {
  "use strict";

  var tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }

  // 触屏判定用媒体查询，不用 UA 嗅探 / 屏宽：能正确区分"窄窗口的桌面浏览器"
  // （仍然回车发送）和"接了实体键盘的平板"。触屏上回车一律换行，只有发送按钮能发。
  var IS_TOUCH = !!(window.matchMedia && window.matchMedia("(hover: none) and (pointer: coarse)").matches);

  var log = document.getElementById("log");
  const commandResults=installCommandResults(log,{placeButtons:placeReplyButtons});
  var input = document.getElementById("input");
  const composerResize=document.getElementById('composer-resize'),composerCard=input.closest('.composer-card');
  let editorHeight=null,editorDrag=null,lastEditorText=null,lastEditorHeight=undefined;
  try{const stored=Number(localStorage.getItem('xgent-composer-height'));if(Number.isFinite(stored)&&stored>=28&&stored<=1000)editorHeight=stored;}catch{}
  function editorLimits(){
    const vh=window.visualViewport?.height||innerHeight;
    const max=Math.max(80,Math.min(440,vh*.45));
    return {
      min:Math.ceil(parseFloat(getComputedStyle(input).fontSize)*1.5+4),
      max,
      autoMax:Math.min(max,Math.max(120,Math.min(320,Math.round(vh*.36))))
    };
  }
  function updateInputHeight(force=false){
    const limits=editorLimits();composerCard.classList.toggle('manual-height',editorHeight!==null);
    if(!force&&lastEditorText===input.value&&lastEditorHeight===editorHeight)return;
    lastEditorText=input.value;lastEditorHeight=editorHeight;
    const baseHeight=editorHeight!==null?Math.max(limits.min,Math.min(limits.max,editorHeight)):0;
    const maxGrow=Math.min(limits.max,Math.max(limits.autoMax,baseHeight));
    input.style.height='auto';
    const naturalHeight=input.scrollHeight;
    const nextHeight=Math.min(maxGrow,Math.max(baseHeight,naturalHeight));
    input.style.height=nextHeight+'px';
    input.style.overflowY=naturalHeight>nextHeight?'auto':'hidden';
  }
  if (typeof ResizeObserver === 'function' && input.parentElement) {
    let lastWrapWidth = 0;
    new ResizeObserver(entries => {
      const width = Math.round(entries[0]?.contentRect?.width || 0);
      if (width && width !== lastWrapWidth) {
        lastWrapWidth = width;
        updateInputHeight(true);
      }
    }).observe(input.parentElement);
  }
  function saveEditorHeight(){try{if(editorHeight===null)localStorage.removeItem('xgent-composer-height');else localStorage.setItem('xgent-composer-height',String(editorHeight));}catch{}}
  function resetEditorHeight(){editorHeight=null;saveEditorHeight();updateInputHeight(true);}
  composerResize.addEventListener('pointerdown',event=>{
    if(event.button!==0)return;event.preventDefault();editorDrag={id:event.pointerId,y:event.clientY,height:input.getBoundingClientRect().height,moved:false};
    composerCard.classList.add('resizing');composerResize.setPointerCapture(event.pointerId);
  });
  composerResize.addEventListener('pointermove',event=>{
    if(!editorDrag||event.pointerId!==editorDrag.id)return;event.preventDefault();
    if(!editorDrag.moved&&Math.abs(event.clientY-editorDrag.y)<3)return;
    editorDrag.moved=true;
    const limits=editorLimits();
    editorHeight=Math.max(limits.min,Math.min(limits.max,editorDrag.height+editorDrag.y-event.clientY));updateInputHeight(true);
  });
  function finishEditorResize(event){if(!editorDrag||event.pointerId!==editorDrag.id)return;const moved=editorDrag.moved;editorDrag=null;composerCard.classList.remove('resizing');if(moved)saveEditorHeight();if(composerResize.hasPointerCapture(event.pointerId))composerResize.releasePointerCapture(event.pointerId);}
  composerResize.addEventListener('pointerup',finishEditorResize);composerResize.addEventListener('pointercancel',finishEditorResize);composerResize.addEventListener('lostpointercapture',finishEditorResize);
  composerResize.addEventListener('dblclick',resetEditorHeight);
  composerResize.addEventListener('keydown',event=>{
    if(['ArrowUp','ArrowDown'].includes(event.key)){event.preventDefault();const limits=editorLimits();editorHeight=Math.max(limits.min,Math.min(limits.max,input.getBoundingClientRect().height+(event.key==='ArrowUp'?20:-20)));saveEditorHeight();updateInputHeight(true);}
    else if(event.key==='Home'){event.preventDefault();resetEditorHeight();}
  });
  window.addEventListener('resize',()=>updateInputHeight(true));window.visualViewport?.addEventListener('resize',()=>updateInputHeight(true));
  installViewportFit({resizeEditor:()=>updateInputHeight(true)});
  var initialConversationParams = new URLSearchParams(location.hash.split('?')[1] || '');
  var selectedConversationId = initialConversationParams.has('message') ? null : initialConversationParams.get('conversation');
  const commandSeries=installCommandSeries(log,{conversation:()=>selectedConversationId,currentRun,
    captureAnchor:()=>chatHistory.scrollAnchor(),restoreAnchor:a=>chatHistory.restoreScrollAnchor(a),
    restoreAfterLayout:(a,v)=>chatHistory.stabilizeScrollAnchor(a,v),scrollAdjusted:()=>chatHistory.noteScrollAdjustment()});
  var conversationDrafts = Object.create(null);
  var conversationFiles = Object.create(null);
  const seenAccessNotices = new Set();
  function draftId(cid) { return cid || 'new'; }
  function draftKey(cid=selectedConversationId) { return 'xgent-draft:' + draftId(cid); }

  var btnSend = document.getElementById("btn-send");
  var btnStop = document.getElementById("btn-stop");
  var btnVoice = document.getElementById("btn-voice");
  var voiceStatus = document.getElementById("voice-status");
  var btnAttach = document.getElementById("btn-attach");
  var fileInput = document.getElementById("file-input");
  var serverUploadInput = document.getElementById('server-upload-input');
  var pendingFilesEl = document.getElementById("pending-files");
  var dropOverlay = document.getElementById("drop-overlay");
  var typing = document.getElementById("typing");
  var statusText = document.getElementById("status-text");
  var loginDlg = document.getElementById("login");
  var loginErr = document.getElementById("login-err");
  var loginSub = document.getElementById("login-sub");
  var settings = document.getElementById("settings");
  var settingsRows = document.getElementById("settings-rows");
  var suggest = document.getElementById("cmd-suggest");
  var toastEl = document.getElementById("toast");
  var scrollBtn = document.getElementById("scroll-bottom");
  var emptyState = document.getElementById("empty-state");
  var btnTheme = document.getElementById("btn-theme");
  var botAvatar = document.getElementById("bot-avatar");

  var byMessageId = {};
  var uiGeneration = null;
  var uiRevisions = {};
  var uiDeleted = {};
  var loggedOut = false;
  var reconcileAfterTurn = false;
  var msgCount = 0;
  const localMessages=new Map();
  const observedRuns=new Map(),finishedRuns=new Set();
  function currentRun(){
    const cid=selectedConversationId||window.XGentConversations?.current;
    if(!cid)return null;
    const run=observedRuns.get(cid)||window.XGentConversations?.running;
    return run&&run.conversation_id===cid&&!finishedRuns.has(run.run_id)?run:null;
  }
  function rememberRun(frame){
    if(!frame?.run_id||!frame.conversation_id||finishedRuns.has(frame.run_id))return;
    observedRuns.set(frame.conversation_id,{...observedRuns.get(frame.conversation_id),
      conversation_id:frame.conversation_id,run_id:frame.run_id});
  }
  function finishRun(frame){
    if(!frame.run_id)return;
    finishedRuns.add(frame.run_id);
    if(finishedRuns.size>1000)finishedRuns.delete(finishedRuns.values().next().value);
    if(observedRuns.get(frame.conversation_id)?.run_id===frame.run_id)observedRuns.delete(frame.conversation_id);
  }

  function triggerHaptic(type) {
    try {
      if (tg && tg.HapticFeedback) {
        if (type === "success") tg.HapticFeedback.notificationOccurred("success");
        else if (type === "warning") tg.HapticFeedback.notificationOccurred("warning");
        else tg.HapticFeedback.impactOccurred("light");
      }
    } catch (e) {}
  }

  initializeTheme({telegram:tg,toggle:btnTheme,onToggle:triggerHaptic});

  var chatStream = createChatStream({
    statusText: statusText,
    isLoggedOut: function () { return loggedOut; },
    isHistoryReady: function () { return chatHistory.isReady(); },
    setHistoryReady: function (v) { chatHistory.setReady(v); },
    isConversationBusy: function () { return conversationBusy; },
    getHistoryRequest: function () { return chatHistory.getRequest(); },
    api: api,
    toast: toast,
    resync: function (force, replaceView) { return chatHistory.resync(force, replaceView); },
    cancelUploads: function (reason) { cancelUploads(reason); },
    applyFrame: function (frame) { handleFrame(frame); },
    updateSendAvailability: function () { updateSendAvailability(); },
    scheduleHistoryPrefetch: function () { chatHistory.scheduleHistoryPrefetch(); },
    refreshQueue: function (force) { return chatQueue.refreshQueue(force); },
    setReconcileAfterTurn: function (v) { reconcileAfterTurn = !!v; }
  });
  var setConnState = chatStream.setConnState;
  var connectStream = chatStream.connectStream;
  chatStream.installListeners();

  var chatHistory = createChatHistory({
    log: log,
    input: input,
    btnSend: btnSend,
    scrollBtn: scrollBtn,
    commandSeries: commandSeries,
    initialAnchor: /^\d+$/.test(initialConversationParams.get('visual')||'')?'history:'+initialConversationParams.get('visual'):null,
    getConversationId: function () { return selectedConversationId; },
    setConversationId: function (cid) { selectedConversationId = cid; },
    isLoggedOut: function () { return loggedOut; },
    getUiGeneration: function () { return uiGeneration; },
    setUiGeneration: function (v) { uiGeneration = v; },
    getUiRevisions: function () { return uiRevisions; },
    setUiRevisions: function (v) { uiRevisions = v; },
    getUiDeleted: function () { return uiDeleted; },
    setUiDeleted: function (v) { uiDeleted = v; },
    getByMessageId: function () { return byMessageId; },
    resetByMessageId: function () { byMessageId = {}; },
    getStreamEpoch: function () { return chatStream.getEpoch(); },
    setStreamEpoch: function (v) { chatStream.setEpoch(v); },
    getStreamCursor: function () { return chatStream.getCursor(); },
    setStreamCursor: function (v) { chatStream.setCursor(v); },
    setSnapshotWatermark: function (v) { chatStream.setSnapshotWatermark(v); },
    flushPending: function () { chatStream.flushPending(); },
    setConnState: setConnState,
    setQueueEnabled: function (v) { chatQueue.setEnabled(v); },
    resetMessageCounters: function () { msgCount = 0; lastStreamEntry = null; },
    api: api,
    toast: toast,
    triggerHaptic: triggerHaptic,
    draftKey: draftKey,
    syncTurnAuthors: syncTurnAuthors,
    syncSendState: function () { syncSendState(); },
    setBusy: function (v) { setBusy(v); },
    showTyping: showTyping,
    hideTyping: hideTyping,
    updateEmptyState: updateEmptyState,
    removeEntry: removeEntry,
    retainLocalMessages: retainLocalMessages,
    rememberRun: rememberRun,
    putTextFrame: putTextFrame,
    putHistoryFrame: putHistoryFrame,
    applyAiGeneration: applyAiGeneration,
    setConversationActions: function (entry, msg) { setConversationActions(entry, msg); }
  });
  var noteScrollAdjustment = chatHistory.noteScrollAdjustment;
  var scrollDown = chatHistory.scrollDown;
  var isNearBottom = chatHistory.isNearBottom;
  var scrollAnchor = chatHistory.scrollAnchor;
  var restoreScrollAnchor = chatHistory.restoreScrollAnchor;
  var boundMessages = chatHistory.boundMessages;
  var displayedFrameEntry = chatHistory.displayedFrameEntry;
  var resync = chatHistory.resync;
  var refreshPresentation = chatHistory.refreshPresentation;
  var reconcileUnboundUserMessages = chatHistory.reconcileUnboundUserMessages;

  var chatActions = createChatActions({
    tg: tg,
    IS_TOUCH: IS_TOUCH,
    loginDlg: loginDlg,
    loginErr: loginErr,
    loginSub: loginSub,
    api: api,
    toast: toast,
    hideSuggest: function () { hideSuggest(); },
    setConnState: setConnState,
    onBoot: function () { boot(); }
  });
  var actionNode = chatActions.actionNode;
  var actionButton = chatActions.actionButton;
  var actionMessage = chatActions.actionMessage;
  var showAction = chatActions.showAction;
  var closeAction = chatActions.closeAction;
  var logoutAction = chatActions.logoutAction;
  var openCommands = chatActions.openCommands;

  var chatMedia = createChatMedia({
    api: api,
    toast: toast,
    copyText: copyText,
    isNearBottom: isNearBottom,
    scrollDown: scrollDown,
    makeBubble: makeBubble,
    actionNode: actionNode,
    actionButton: actionButton,
    actionMessage: actionMessage,
    showAction: showAction,
    getConversationId: function () { return selectedConversationId; }
  });
  var closeLightbox = chatMedia.closeLightbox;
  var previewMedia = chatMedia.previewMedia;
  var setInlineMedia = chatMedia.setInlineMedia;
  var makeMediaBubble = chatMedia.makeMediaBubble;

  var chatRender = createChatRender({
    api: api,
    toast: toast,
    copyText: copyText,
    flashCopied: flashCopied,
    saveFoldState: saveFoldState,
    triggerHaptic: triggerHaptic
  });
  var paintProtocolBody = chatRender.paintProtocolBody;
  var enhanceBubbleContent = chatRender.enhanceBubbleContent;
  var bindContentClicks = chatRender.bindContentClicks;

  var chatVoice = createChatVoice({
    input: input,
    btnVoice: btnVoice,
    statusEl: voiceStatus,
    toast: toast,
    syncSendState: function () { syncSendState(); },
    updateInputHeight: function () { updateInputHeight(true); },
    saveDraft: function (val) {
      try {
        if (val) sessionStorage.setItem(draftKey(), val);
        else sessionStorage.removeItem(draftKey());
      } catch (e) {}
    },
    triggerHaptic: triggerHaptic
  });

  var chatUploads = createChatUploads({
    input: input,
    btnSend: btnSend,
    btnAttach: btnAttach,
    fileInput: fileInput,
    serverUploadInput: serverUploadInput,
    pendingFilesEl: pendingFilesEl,
    dropOverlay: dropOverlay,
    conversationDrafts: conversationDrafts,
    getConversationFiles: function () { return conversationFiles; },
    getConversationId: function () { return selectedConversationId; },
    getUiGeneration: function () { return uiGeneration; },
    getStreamEpoch: function () { return chatStream.getEpoch(); },
    getByMessageId: function () { return byMessageId; },
    isQueueEnabled: function () { return chatQueue.isEnabled(); },
    draftId: draftId,
    draftKey: draftKey,
    api: api,
    toast: toast,
    triggerHaptic: triggerHaptic,
    makeBubble: makeBubble,
    setBusy: setBusy,
    syncSendState: syncSendState,
    previewMedia: previewMedia,
    localMessage: localMessage,
    setLocalMessageState: setLocalMessageState,
    putHistoryFrame: putHistoryFrame,
    refreshQueue: function (force) { return chatQueue.refreshQueue(force); }
  });
  var cancelUploads = chatUploads.cancelUploads;
  var sendFiles = chatUploads.sendFiles;
  var renderPendingFiles = chatUploads.renderPendingFiles;
  var setServerDraft = chatUploads.setServerDraft;
  var clearPendingFiles = chatUploads.clearPendingFiles;

  var chatQueue = createChatQueue({
    input: input,
    conversationDrafts: conversationDrafts,
    localMessages: localMessages,
    getConversationId: function () { return selectedConversationId; },
    getUiGeneration: function () { return uiGeneration; },
    isLoggedOut: function () { return loggedOut; },
    isHistoryReady: function () { return chatHistory.isReady(); },
    isConversationBusy: function () { return !!conversationBusy; },
    getByMessageId: function () { return byMessageId; },
    draftKey: draftKey,
    scrollAnchor: scrollAnchor,
    restoreScrollAnchor: restoreScrollAnchor,
    syncLocalMessageVisibility: syncLocalMessageVisibility,
    updateSendAvailability: updateSendAvailability,
    syncSendState: syncSendState,
    updateInputHeight: updateInputHeight,
    api: api,
    toast: toast,
    triggerHaptic: triggerHaptic,
    localMessage: localMessage,
    setLocalMessageState: setLocalMessageState,
    forgetLocalMessage: forgetLocalMessage,
    setServerDraft: setServerDraft
  });
  var queueRequestId = chatQueue.queueRequestId;
  var drawQueue = chatQueue.drawQueue;
  var refreshQueue = chatQueue.refreshQueue;
  var restoreQueuedDraft = chatQueue.restoreQueuedDraft;
  var sendQueuedText = chatQueue.sendQueuedText;

  var chatSearch = createChatSearch({
    log: log,
    input: input,
    suggest: suggest,
    updateInputHeight: updateInputHeight,
    syncSendState: syncSendState,
    send: send
  });
  var showSuggest = chatSearch.showSuggest;
  var hideSuggest = chatSearch.hideSuggest;
  var handleSuggestKeydown = chatSearch.handleSuggestKeydown;
  var toggleSearch = chatSearch.toggleSearch;
  var closeSearch = chatSearch.closeSearch;

  var legacySettings = createLegacySettings({
    settings: settings,
    settingsRows: settingsRows,
    api: api,
    toast: toast,
    triggerHaptic: triggerHaptic
  });
  var loadSettings = legacySettings.loadSettings;

  var chatBranching = createChatBranching({
    log: log,
    input: input,
    getConversationId: function () { return selectedConversationId; },
    isBusy: function () { return conversationBusy; },
    setBusy: setBusy,
    resetToLiveView: function () { chatHistory.resetToLiveView(false); },
    api: api,
    toast: toast,
    copyText: copyText,
    flashCopied: flashCopied,
    messageCopyText: messageCopyText,
    syncMessageChrome: syncMessageChrome,
    queueRequestId: queueRequestId,
    resync: resync,
    restoreQueuedDraft: restoreQueuedDraft,
    setServerDraft: setServerDraft,
    syncSendState: syncSendState,
    updateInputHeight: updateInputHeight,
    actionNode: actionNode,
    actionButton: actionButton,
    actionMessage: actionMessage,
    showAction: showAction,
    closeAction: closeAction
  });
  var setConversationActions = chatBranching.setConversationActions;
  var loadConversationLineage = chatBranching.loadConversationLineage;

  function api(path, options) {
    options = options || {};
    var requestPath = path;
    var cid = selectedConversationId || window.XGentConversations?.current;
    if (cid && ['history','search','tasks','artifacts'].some(name=>path.startsWith('/api/workbench/'+name))) requestPath += (path.includes('?')?'&':'?') + 'conversation_id=' + encodeURIComponent(cid);
    if (cid && options.method === 'POST' && ['/api/chat','/api/command','/api/callback','/api/stop'].includes(path)) {
      var payload = options.body ? JSON.parse(options.body) : {};
      if(path === '/api/stop') {
        var running = currentRun();
        payload = {conversation_id:running?.conversation_id || cid, run_id:running?.run_id, ...payload};
      } else payload = {conversation_id:cid, ...payload};
      options.body = JSON.stringify(payload);
    }
    var notifyWorkbench = function(){
      if(options.method === 'POST' && path === '/api/config')window.dispatchEvent(new CustomEvent('xgent-workbench-change',{detail:{pages:['settings','models','usage']}}));
    };
    options.credentials = "same-origin";
    options.headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    notifyWorkbench();
    return fetch(requestPath, options).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (body) {
        if (!r.ok) { if(r.status===401&&path!=='/api/login')window.dispatchEvent(new Event('xgent-auth-expired'));var error=new Error(body.error || ("HTTP " + r.status));error.status=r.status;throw error; }
        return body;
      });
    }).finally(notifyWorkbench);
  }

  function copyText(text) {
    text = String(text == null ? "" : text);
    return new Promise(function (resolve, reject) {
      function legacy() {
        try {
          var ta = preventAutofill(document.createElement("textarea"));
          ta.value = text;
          ta.setAttribute("readonly", "");
          ta.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;padding:0;border:0;opacity:0;";
          document.body.appendChild(ta);
          var sel = document.getSelection();
          var prev = sel && sel.rangeCount ? sel.getRangeAt(0) : null;
          ta.focus();
          ta.select();
          ta.setSelectionRange(0, ta.value.length);
          var ok = document.execCommand("copy");
          document.body.removeChild(ta);
          if (prev && sel) { sel.removeAllRanges(); sel.addRange(prev); }
          ok ? resolve() : reject(new Error("copy failed"));
        } catch (e) { reject(e); }
      }
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(resolve, legacy);
      } else {
        legacy();
      }
    });
  }

  function repaintBubble(entry, html) {
    var next=document.createElement('div');next.innerHTML=html;
    var oldBlocks=Array.from(entry.body.querySelectorAll('blockquote[expandable]'));
    next.querySelectorAll('blockquote[expandable]').forEach(function(block){
      var key=block.getAttribute('data-raw'),path=block.getAttribute('data-output-path');
      var text=block.querySelector('pre')?.textContent||'';
      var index=oldBlocks.findIndex(old=>block.dataset.commandKey?
        old.dataset.commandKey===block.dataset.commandKey:
        old.getAttribute('data-compact')===block.getAttribute('data-compact') &&
        (key ? old.getAttribute('data-raw')===key : old.getAttribute('data-output-path')===path && old._pbText===text));
      if(index>=0){
        const old=oldBlocks.splice(index,1)[0];
        const same=['data-state','data-operation-details','data-protocol'].every(key=>old.getAttribute(key)===block.getAttribute(key));
        if(old.dataset.commandKey&&old.dataset.commandKey===block.dataset.commandKey){old.dataset.state=block.dataset.state;block.replaceWith(old);old._commandUI?.updateSource(text,key);}
        else if(same)block.replaceWith(old);else block.classList.toggle('expanded',old.classList.contains('expanded'));
      }
    });
    oldBlocks.forEach(block=>{clearTimeout(block._ft);block._outputRequest?.abort();});
    var oldCode=Array.from(entry.body.querySelectorAll('.code-block-wrap'));
    next.querySelectorAll('pre').forEach(function(pre){
      if(pre.closest('blockquote[expandable],.code-block-wrap'))return;
      var code=pre.querySelector('code'),text=(code||pre).textContent;
      var lang=/language-([a-zA-Z0-9_+#.-]+)/.exec(code?.className||'')?.[1]||'CODE';
      var index=oldCode.findIndex(wrap=>wrap._codeText===text && wrap._codeLang===lang);
      if(index>=0)pre.replaceWith(oldCode.splice(index,1)[0]);
    });
    enhanceBubbleContent(next, entry.role);
    entry.footerMeta?.querySelectorAll('.token-hud').forEach(node=>node.remove());
    const slots=Array.from(entry.body.querySelectorAll('.visual-output-slot'));
    if(slots.length&&entry.body.moveBefore){
      next.style.cssText='position:fixed;left:-99999px;top:0;visibility:hidden;pointer-events:none;width:'+(entry.body.clientWidth||760)+'px;';
      entry.bubble.append(next);
      for(const slot of slots){const target=next.querySelector('[data-visual-index="'+slot.dataset.visualIndex+'"]');
        if(target){const title=slot.querySelector('.visual-page-loading strong'),updated=target.querySelector('strong');
          if(title&&updated)title.textContent=updated.textContent;
          target.parentNode.moveBefore(slot,target);target.remove();}}
      entry.body.replaceChildren();
      while(next.firstChild)entry.body.moveBefore(next.firstChild,null);
      next.remove();
    }else entry.body.replaceChildren(...next.childNodes);
    syncMessageChrome(entry);
  }

  function foldStateKey(block){
    const row=block.closest('[data-record-id]');
    if(!row)return null;
    const blocks=Array.from(row.querySelectorAll('blockquote[expandable]'));
    return (row.dataset.presentationConversationId||String(selectedConversationId))+':'+row.dataset.recordId+':folded:'+blocks.indexOf(block);
  }
  function saveFoldState(block){
    const key=foldStateKey(block);if(!key)return;
    try{const values=JSON.parse(sessionStorage.getItem('xgent-fold-state')||'{}');values[key]=block.classList.contains('expanded');const keys=Object.keys(values);for(const old of keys.slice(0,Math.max(0,keys.length-1000)))delete values[old];sessionStorage.setItem('xgent-fold-state',JSON.stringify(values));}catch(e){}
  }
  function restoreFoldStates(entry){
    try{const values=JSON.parse(sessionStorage.getItem('xgent-fold-state')||'{}');entry.body.querySelectorAll('blockquote[expandable]').forEach(block=>{const key=foldStateKey(block);if(key&&key in values&&!block.classList.contains('pb-short')){block.classList.toggle('expanded',values[key]);paintProtocolBody(block);}});}catch(e){}
  }

  function nowTime(timestamp) {
    var d = timestamp == null ? new Date() : new Date(Number(timestamp) * 1000);
    if (isNaN(d.getTime())) d = new Date();
    return (d.getHours() < 10 ? "0" : "") + d.getHours() + ":" + (d.getMinutes() < 10 ? "0" : "") + d.getMinutes();
  }

  function detailedTime(timestamp) {
    var d = timestamp == null ? new Date() : new Date(Number(timestamp) * 1000);
    if (isNaN(d.getTime())) d = new Date();
    return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, '0') + "-" +
      String(d.getDate()).padStart(2, '0') + " " + String(d.getHours()).padStart(2, '0') + ":" +
      String(d.getMinutes()).padStart(2, '0');
  }

  function applyAiGeneration(entry, timestamp, generation) {
    if (!entry || entry.role !== 'ai' && !entry.modelError || !entry.aiMeta) return;
    entry.aiGeneration = generation || entry.aiGeneration || null;
    if(timestamp!=null)entry.timestamp=timestamp;
    var provider = entry.aiGeneration?.provider || '', model = entry.aiGeneration?.model || '';
    entry.aiMeta.textContent = provider&&model?provider+' / '+model:provider||model;
    entry.aiMeta.hidden=!entry.aiMeta.textContent;
    entry.aiMeta.title=entry.aiMeta.textContent?'模型：'+entry.aiMeta.textContent:'';
    var modelKey=(provider||model)?(provider+'|'+model):'';
    if(modelKey)entry.row.dataset.aiModelKey=modelKey;
  }

  function syncTurnAuthors(root){
    if(!root)return;
    const relationships=new Map(Array.from(root.children,row=>[row,new Set()]));
    let seenReply=false,turnId=null,runId=null,groupId=null,lastModelKey=null,conversationId=null,previous=null;
    for(const row of root.children){
      if(!row.classList.contains('msg-row')||row.classList.contains('presentation-hidden')||row.classList.contains('command-result-attached'))continue;
      const cid=row.dataset.presentationConversationId||null,id=row.dataset.turnId||null,run=row.dataset.runId||null;
      const group=row.dataset.replyGroupId||null,modelKey=row.dataset.aiModelKey||null;
      if(cid&&conversationId&&cid!==conversationId){seenReply=false;turnId=null;runId=null;groupId=null;lastModelKey=null;previous=null;}
      const sameTurn=!!id&&id===turnId,sameRun=!!run&&run===runId,sameGroup=!!group&&group===groupId;
      const changed=!sameTurn&&!sameRun&&!sameGroup&&((id&&turnId&&id!==turnId)||(run&&runId&&run!==runId)||(group&&groupId&&group!==groupId));
      if(changed)previous=null;
      if(cid)conversationId=cid;
      if(row.classList.contains('user')){
        // A queued message or form answer can belong to the same logical turn.
        // Old records without turn IDs fall back to user-message boundaries.
        if(!sameTurn&&!sameRun&&!sameGroup){seenReply=false;groupId=null;lastModelKey=null;}
        turnId=id;runId=run;if(group)groupId=group;
      }else if(row.classList.contains('ai')||row.classList.contains('model-error')){
        const groupChanged=!!(group&&groupId&&group!==groupId);
        const modelChanged=!sameGroup&&!sameRun&&!!(modelKey&&lastModelKey&&modelKey!==lastModelKey);
        if(changed||groupChanged||modelChanged){seenReply=false;turnId=null;runId=null;groupId=null;lastModelKey=null;}
        if(id)turnId=id;
        if(run)runId=run;
        if(group)groupId=group;
        if(modelKey&&row._chatEntry?.messageType!=='media_reply')lastModelKey=modelKey;
        row.classList.toggle('turn-continuation',seenReply);
        seenReply=true;
      }
      if(row.classList.contains('cmd')&&previous?.matches('.ai,.cmd')){
        relationships.get(row).add('attached-output');relationships.get(previous).add('followed-by-output');
      }
      if(row.classList.contains('agent-round-message')&&previous?.classList.contains('cmd'))relationships.get(previous).add('followed-by-round');
      if(row.classList.contains('ai')&&previous?.classList.contains('agent-round-message'))relationships.get(row).add('round-followup');
      previous=row;
    }
    for(const [row,flags] of relationships)for(const name of ['followed-by-output','attached-output','followed-by-round','round-followup']){
      if(row.classList.contains(name)!==flags.has(name))row.classList.toggle(name,flags.has(name));
    }
  }
  // Paging, pruning and live-to-durable adoption can change the first visible
  // reply. Coalesce rapid childList mutations into one microtask pass.
  let turnAuthorsQueued=false;
  new MutationObserver(()=>{
    if(turnAuthorsQueued)return;
    turnAuthorsQueued=true;
    queueMicrotask(()=>{turnAuthorsQueued=false;syncTurnAuthors(log);});
  }).observe(log,{childList:true});

  function toast(msg, alert) {
    if (!msg) return;
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastEl._t);
    toastEl._t = setTimeout(function () { toastEl.classList.remove("show"); }, alert ? 2600 : 1800);
  }

  var cardRequests = new Map(), cardScrollIntent = null;
  function finishCardRequest(id) {const pending=cardRequests.get(id);if(pending){clearTimeout(pending.timer);pending.button.disabled=false;pending.button.classList.remove('loading');cardRequests.delete(id);}}
  function cancelCardFollow(){cardScrollIntent=null;}
  for(const kind of ['wheel','touchstart','pointerdown'])log.addEventListener(kind,cancelCardFollow,{passive:true});
  log.addEventListener('keydown',event=>{if(['PageUp','PageDown','Home','End','ArrowUp','ArrowDown'].includes(event.key))cancelCardFollow();});
  async function finishCardScroll(frame){
    const intent=cardScrollIntent;finishCardRequest(frame.interaction_id);
    if(!intent||intent.id!==frame.interaction_id||intent.cid!==selectedConversationId)return;
    if(frame.appended){
      if(chatHistory.isViewingPast()){chatHistory.resetToLiveView(false);await resync(false,true);}
      if(cardScrollIntent===intent&&intent.cid===selectedConversationId)scrollDown();
    }else{
      const entry=byMessageId[frame.edited_message_id]||byMessageId[intent.messageId];
      if(entry&&cardScrollIntent===intent)entry.row.scrollIntoView({block:'nearest'});
    }
    if(cardScrollIntent===intent)cardScrollIntent=null;
  }
  function updateEmptyState() {
    var loadingExisting = !!selectedConversationId && !chatHistory.isReady();
    emptyState.classList.toggle("hidden", loadingExisting || !!log.querySelector(".msg-row:not(.presentation-hidden)"));
  }

  function flashCopied(btn, label) {
    var old = btn.innerHTML;
    if(btn.closest('.execution-code'))label=false;
    btn.innerHTML = svgIcon("check") + (label ? "<span>已复制</span>" : "");
    btn.classList.add("done");
    triggerHaptic("success");
    clearTimeout(btn._t);
    btn._t = setTimeout(function () { btn.innerHTML = old; btn.classList.remove("done"); }, 1400);
  }

  function isTokenUsageText(text) {
    return typeof text === "string" && /tokens\/s/.test(text) &&
      text.indexOf("↑") >= 0 && text.indexOf("↓") >= 0;
  }

  var messageActionMenu=null,messageActionTrigger=null;
  function closeMessageActions(){if(messageActionMenu)messageActionMenu.remove();messageActionMenu=null;if(messageActionTrigger)messageActionTrigger.setAttribute('aria-expanded','false');messageActionTrigger=null;}
  function showMessageActions(entry,trigger){
    if(messageActionTrigger===trigger){closeMessageActions();return;}closeMessageActions();
    messageActionTrigger=trigger;trigger.setAttribute('aria-expanded','true');
    const menu=document.createElement('div');menu.className='message-action-menu';menu.setAttribute('role','menu');
    for(const original of entry.actions.querySelectorAll('.secondary-action')){
      const item=document.createElement('button');item.type='button';item.setAttribute('role','menuitem');item.disabled=original.disabled;
      item.innerHTML=original.innerHTML;item.append(document.createTextNode(original.getAttribute('aria-label')||original.title));
      item.onclick=()=>{closeMessageActions();original.click();};menu.append(item);
    }
    document.body.append(menu);messageActionMenu=menu;
    const box=trigger.getBoundingClientRect(),bounds=menu.getBoundingClientRect();
    menu.style.left=Math.max(8,Math.min(innerWidth-bounds.width-8,box.right-bounds.width))+'px';
    menu.style.top=Math.max(8,box.top-bounds.height-5)+'px';menu.querySelector('button')?.focus();
  }
  document.addEventListener('click',event=>{if(messageActionMenu&&!messageActionMenu.contains(event.target)&&!messageActionTrigger?.contains(event.target))closeMessageActions();});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&messageActionMenu){const trigger=messageActionTrigger;closeMessageActions();trigger?.focus();}});
  window.addEventListener('resize',closeMessageActions);window.addEventListener('xgent-conversation-changed',closeMessageActions);
  log.addEventListener('scroll',closeMessageActions,{passive:true});

  function syncMessageChrome(entry){
    if(!entry?.body||entry.role==='token')return;
    entry.row._chatEntry=entry;commandSeries.changed();
    entry.row.classList.toggle('agent-round-message',entry.role==='sys'&&entry.messageType==='agent_status'&&
      /^Agent 第 \d+ 轮(?: · \d+ 个操作)?$/.test(String(entry.rawText||'').trim()));
    if(!entry.footer){
      entry.footer=document.createElement('div');entry.footer.className='message-footer';
      entry.footerMeta=document.createElement('div');entry.footerMeta.className='footer-meta';entry.footer.append(entry.footerMeta);
      entry.actions=entry.bubble.querySelector('.msg-actions');
      if(entry.actions)entry.footer.append(entry.actions);
      entry.bubble.insertBefore(entry.footer,entry.btns?.parentNode===entry.bubble?entry.btns:null);
    }
    const huds=entry.body.querySelectorAll('.token-hud');
    if(huds.length){entry.footerMeta.querySelectorAll('.token-hud').forEach(node=>node.remove());huds.forEach(node=>entry.footerMeta.append(node));}
    const display=entry.webDisplay;
    const hasUsageDetails=!!(display&&(display.usage_details||display.task_details)&&['ai','user'].includes(entry.role));
    const openUsageDetails=()=>{const content=actionNode('pre',[entry.webDisplay?.usage_details,entry.webDisplay?.task_details].filter(Boolean).join('\n\n'),'plain-details');showAction('用量与汇总',content);};
    entry.footerMeta.querySelectorAll('.token-hud').forEach(node=>{
      node.classList.toggle('is-interactive',hasUsageDetails);
      if(hasUsageDetails){
        node.setAttribute('role','button');node.tabIndex=0;node.title='点击查看本轮完整 Token、思考量与速率明细';
        node.onclick=openUsageDetails;
        node.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();openUsageDetails();}};
      }else{
        node.removeAttribute('role');node.removeAttribute('tabindex');node.removeAttribute('title');
        node.onclick=null;node.onkeydown=null;
      }
    });
    const unifiedUsage=!!entry.footerMeta.querySelector('[data-usage-version="2"]');
    const ts=entry.bubble.querySelector('.ts');if(ts&&!entry.footerMeta.contains(ts))entry.footerMeta.prepend(ts);
    if(entry.aiMeta&&entry.head&&!entry.head.contains(entry.aiMeta))entry.head.append(entry.aiMeta);
    if(entry.aiMeta)entry.aiMeta.hidden=!entry.aiMeta.textContent;
    if(entry.replyTime){
      entry.replyTime.textContent=!unifiedUsage&&entry.durable&&entry.timestamp!=null?
        detailedTime(entry.aiGeneration?.generated_at??entry.timestamp):'';
      entry.replyTime.hidden=!entry.replyTime.textContent;
      if(!entry.footerMeta.contains(entry.replyTime))entry.footerMeta.prepend(entry.replyTime);
    }
    const hasFooterText=!!entry.footerMeta.querySelector('.token-hud')||
      entry.role==='ai'&&!!entry.replyTime?.textContent||entry.role==='user'&&!!ts?.textContent;
    if(entry.actions){
      let info=entry.actions.querySelector('.usage-action');
      if(hasUsageDetails){
        if(!info){info=document.createElement('button');info.type='button';info.className='act-btn usage-action secondary-action';info.innerHTML=svgIcon('info');info.title='用量与汇总';info.setAttribute('aria-label','用量与汇总');info.onclick=openUsageDetails;entry.actions.append(info);}
      }else info?.remove();
      let more=entry.actions.querySelector('.more-message-actions');
      if(!more&&entry.actions.querySelector('.secondary-action')){more=document.createElement('button');more.type='button';more.className='act-btn more-message-actions';more.innerHTML=svgIcon('more');more.title='更多消息操作';more.setAttribute('aria-label','更多消息操作');more.setAttribute('aria-haspopup','menu');more.setAttribute('aria-expanded','false');more.onclick=event=>{event.stopPropagation();showMessageActions(entry,more);};entry.actions.append(more);}
      if(more)entry.actions.append(more);
      entry.footer.hidden=!hasFooterText&&!entry.actions.childElementCount;
    }else entry.footer.hidden=!hasFooterText;
    entry.row.dataset.presentationMode='folded';
    if(!chatHistory.isRendering())syncTurnAuthors(entry.row.parentNode);
  }

  function messageCopyText(entry){
    if(entry.role==='user')return entry.body.innerText;
    if(entry.webDisplay?.version===1){
      return entry.webDisplay.segments.filter(part=>!part.footer).map(part=>{
        if(part.kind==='markdown')return part.text;
        const content=document.createElement('template');content.innerHTML=sanitizeHtml(part.text);
        const block=content.content.querySelector('blockquote[expandable]');
        return block?(block.getAttribute('data-raw')||block.querySelector('pre')?.textContent||block.textContent):content.content.textContent;
      }).join('\n');
    }
    return entry.rawText&&entry.parseMode!=='HTML'?entry.rawText:entry.body.textContent;
  }

  function classifyMessageText(role, text, messageType, policy) {
    if(policy){
      if(policy.version!==1)return 'sys';
      if(policy.purpose==='usage')return 'token';
      return {user:'user',assistant:'ai',system:'sys',tool:'cmd'}[policy.speaker]||'sys';
    }
    if (messageType === "token_usage") return "token";
    if (messageType === "agent_status" || messageType === "system_op" || messageType === "runtime_error" || messageType === 'ui_message') return "sys";
    if (messageType === "agent_result") return "cmd";
    return role;
  }

  function syncErrorAuthor(entry, frame) {
    const modelError=entry.messageType==='runtime_error'&&
      (frame.model_error===true||frame.web_display?.model_error===true||entry.modelError===true);
    entry.modelError=modelError;entry.row.classList.toggle('model-error',modelError);
    if(!modelError||!entry.head)return;
    if(!entry.head.dataset.modelError){
      entry.head.dataset.modelError='true';
      const author=entry.head.querySelector('.bubble-author');
      author.replaceChildren();
      decorateBrandAuthor(author);
      if(!entry.aiMeta){entry.aiMeta=document.createElement('span');entry.aiMeta.className='ai-generation-meta';entry.head.append(entry.aiMeta);}
    }
  }

  function speakText(text, btn) {
    if (!window.speechSynthesis) { toast("当前浏览器不支持语音朗读"); return; }
    if (window.speechSynthesis.speaking) {
      window.speechSynthesis.cancel();
      if (btn) btn.classList.remove("done");
      return;
    }
    var clean = text.replace(/<[^>]+>/g, "").replace(/https?:\/\/[^\s]+/g, "链接");
    var u = new SpeechSynthesisUtterance(clean);
    u.lang = "zh-CN";
    u.rate = 1.05;
    u.onend = function () { if (btn) btn.classList.remove("done"); };
    u.onerror = function () { if (btn) btn.classList.remove("done"); };
    if (btn) btn.classList.add("done");
    window.speechSynthesis.speak(u);
  }

  var lastStreamEntry = null;
  function isDeferredLocalRow(node) {
    const local = node?._chatEntry?.localMessage;
    return Boolean(local && !node._chatEntry?.durable && (node.hidden || local.phase === 'queued' || local.expectedImmediate === false));
  }
  function appendLiveRow(targetLog, row, isLocalUser = false) {
    if (targetLog === log && !isLocalUser) {
      for (const child of log.children) {
        if (isDeferredLocalRow(child)) {
          targetLog.insertBefore(row, child);
          return;
        }
      }
    }
    targetLog.appendChild(row);
  }
  function moveBeforeDeferredLocal(row) {
    if (!row || row.parentNode !== log) return;
    let before = null;
    for (const child of log.children) {
      if (child === row) continue;
      if (isDeferredLocalRow(child)) { before = child; break; }
    }
    if (row === before || row.nextSibling === before) return;
    if (log.moveBefore) log.moveBefore(row, before);
    else log.insertBefore(row, before);
  }
  function compareHistoryOrder(a, b) {
    return a[0] - b[0] || a[1] - b[1] || a[2].localeCompare(b[2]);
  }
  function placeHistoryRow(entry) {
    const row = entry?.row;
    if (!row || row.parentNode !== log || !row._historyOrder) return;
    const mediaRows = (entry.mediaEntries || []).map(item => item?.row).filter(node => node && node.parentNode === log);
    const owned = new Set([row, ...mediaRows]);
    const moveNode = (node, before) => {
      if (node === before || node.nextSibling === before) return;
      if (log.moveBefore) log.moveBefore(node, before);
      else log.insertBefore(node, before);
    };
    let seenSelf = false;
    let firstGreaterBefore = null;
    let lastSmallerAfter = null;
    for (const child of log.children) {
      if (child === row) { seenSelf = true; continue; }
      if (owned.has(child) || !child._historyOrder) continue;
      const cmp = compareHistoryOrder(row._historyOrder, child._historyOrder);
      if (!seenSelf && cmp < 0 && !firstGreaterBefore) {
        firstGreaterBefore = child;
      } else if (seenSelf && cmp > 0) {
        lastSmallerAfter = child;
      }
    }
    let targetBefore = null;
    let shouldMove = false;
    if (firstGreaterBefore) {
      targetBefore = firstGreaterBefore;
      shouldMove = true;
    } else if (lastSmallerAfter) {
      let anchor = lastSmallerAfter;
      const ownerMedia = new Set((lastSmallerAfter._chatEntry?.mediaEntries || []).map(item => item?.row).filter(Boolean));
      const ownerRun = lastSmallerAfter.dataset.runId || lastSmallerAfter.dataset.replyGroupId || '';
      while (anchor.nextElementSibling) {
        const nxt = anchor.nextElementSibling;
        if (owned.has(nxt) || nxt._historyOrder || isDeferredLocalRow(nxt)) break;
        const sameOwner = ownerMedia.has(nxt) || (ownerRun && (nxt.dataset.runId === ownerRun || nxt.dataset.replyGroupId === ownerRun));
        if (!sameOwner) break;
        anchor = nxt;
      }
      targetBefore = anchor.nextSibling;
      shouldMove = true;
    }
    if (shouldMove) {
      moveNode(row, targetBefore);
      let after = row;
      for (const mRow of mediaRows) {
        moveNode(mRow, after.nextSibling);
        after = mRow;
      }
    }
  }
  function makeBubble(role, text, messageId, parseMode, markup, messageType, timestamp, webDisplay, aiGeneration, renderTarget, policy) {
    var targetLog=renderTarget||log;
    var stick = !renderTarget && isNearBottom();
    if(!renderTarget){msgCount++;updateEmptyState();}

    role = classifyMessageText(role, text, messageType, policy);

    var row = document.createElement("div");
    row.className = "msg-row " + role;

    if (role === "token") {
      var pill = document.createElement("div");
      pill.className = "token-pill";
      pill.innerHTML = renderText(text, parseMode);
      enhanceBubbleContent(pill, 'token');
      row.appendChild(pill);
      appendLiveRow(targetLog, row, false);
      if (stick) scrollDown();
      var tEntry = { row: row, body: pill, bubble: pill, head: null, btns: null, rawText: text, role: role };
      if (messageId != null) byMessageId[messageId] = tEntry;
      return tEntry;
    }

    var bubble = document.createElement("div");
    bubble.className = "bubble " + role;

    var head = null;
    if (role === "ai" || role === "cmd" || role === "sys" || role === "user") {
      head = document.createElement("div");
      head.className = "bubble-header";
      var iconCls = role === "ai" ? "" : (" " + role);
      var iconText = role === "ai" ? "X" : "◇";
      var authorName = role === "ai" ? "XGent" : role === "user" ? "你" : (role === "cmd" ? "工具结果" : "系统");
      head.innerHTML = '<div class="bubble-author"><span class="bubble-author-icon' + iconCls + '">' + iconText + '</span> ' + authorName + '</div>';
      if(role==='ai')decorateBrandAuthor(head.querySelector('.bubble-author'));
      if (role === "ai") {
        var aiMeta = document.createElement("span");
        aiMeta.className = "ai-generation-meta";
        head.appendChild(aiMeta);
        head._aiMeta = aiMeta;
      }
      bubble.appendChild(head);
    }

    var body = document.createElement("div");
    body.className = "body";
    body.innerHTML = renderBubbleBody(role, text, parseMode, webDisplay);
    enhanceBubbleContent(body, role);

    var ts = document.createElement("span");
    ts.className = "ts";
    ts.textContent = nowTime(timestamp);
    if (timestamp != null) ts.title = new Date(Number(timestamp) * 1000).toLocaleString();

    bubble.appendChild(body);
    bubble.appendChild(ts);

    // 将快捷操作栏直接挂在气泡右上角，确保绝对对齐且目标精准
    var actBar = document.createElement("div");
    actBar.className = "msg-actions";

    var btnCp = document.createElement("button");
    btnCp.className = "act-btn";
    btnCp.type = "button";
    btnCp.title = "复制全文";
    btnCp.setAttribute('aria-label', role==='user'?'复制用户消息':role==='ai'?'复制 AI 回复':'复制'+authorName);
    btnCp.innerHTML = svgIcon("copy");
    btnCp.addEventListener("click", function (e) {
      e.stopPropagation();
    copyText(messageCopyText(entry)).then(function () { flashCopied(btnCp, false); })
                              .catch(function () { toast("复制失败"); });
    });
    btnCp.classList.add('copy-message-action');
    if(role==='ai'||role==='user')actBar.appendChild(btnCp);

    if (role === "ai") {
      var btnQt = document.createElement("button");
      btnQt.className = "act-btn";
      btnQt.classList.add('secondary-action');
      btnQt.type = "button";
      btnQt.title = "引用回复";
      btnQt.setAttribute('aria-label','引用'+authorName+'回复');
      btnQt.innerHTML = svgIcon("quote");
      btnQt.addEventListener("click", function (e) {
        e.stopPropagation();
        var lines = body.innerText.split("\n").map(function (line) { return line.trimEnd(); });
        while (lines.length && !lines[0].trim()) lines.shift();
        var quoted = lines.slice(0, 3).map(function (line) { return "> " + line; }).join("\n");
        if (!quoted) return;
        var prefix = quoted + "\n\n";
        input.value = prefix + input.value;
        updateInputHeight(true);
        input.focus();
        input.setSelectionRange(prefix.length, prefix.length);
        syncSendState();
      });

      var btnSpk = document.createElement("button");
      btnSpk.className = "act-btn";
      btnSpk.classList.add('secondary-action');
      btnSpk.type = "button";
      btnSpk.title = "朗读消息";
      btnSpk.setAttribute('aria-label','朗读'+authorName+'消息');
      btnSpk.innerHTML = svgIcon("speaker");
      btnSpk.addEventListener("click", function (e) {
        e.stopPropagation();
        speakText(body.innerText, btnSpk);
      });

      actBar.appendChild(btnQt);
      actBar.appendChild(btnSpk);
    }
    if(role==='ai'||role==='user')bubble.appendChild(actBar);

    var btns = null;
    markup=platformPresentationButtons(markup);
    if (markup && markup.length) {
      btns = renderButtons(markup, messageId);
      if (btns) bubble.appendChild(btns);
    }

    row.appendChild(bubble);
    appendLiveRow(targetLog, row, !renderTarget && role === "user" && messageId == null);
    if (stick) scrollDown();

    var entry = { row: row, body: body, bubble: bubble, head: head, btns: btns, rawText: text, parseMode: parseMode, role: role, messageType:messageType, messagePolicy:policy, webDisplay:webDisplay, aiGeneration: aiGeneration || null };
    entry.aiMeta = head && head._aiMeta;
    syncErrorAuthor(entry,{web_display:webDisplay});
    if(role==='ai'){entry.replyTime=document.createElement('span');entry.replyTime.className='reply-timestamp';}
    applyAiGeneration(entry, timestamp, aiGeneration);
    syncMessageChrome(entry);
    placeReplyButtons(entry);
    if (messageId != null) byMessageId[messageId] = entry;
    else if (!renderTarget && role === "user") row._optimisticEntry = entry;
    if (!renderTarget && (role === "ai" || role === "cmd" || role === "sys")) lastStreamEntry = entry;
    return entry;
  }

  function renderButtons(rows, messageId, ui) {
    const owner=selectedConversationId;
    var container = document.createElement("div");
    container.className = "inline-keyboard";
    rows.forEach(function (row) {
      var rowEl = document.createElement("div");
      rowEl.className = "ik-row";
      row.forEach(function (btn) {
        if (btn.url && /^(https?:|tg:)/i.test(btn.url)) {
          var link = document.createElement("a");
          link.className = "ik-btn";
          link.textContent = btn.text;
          link.href = btn.url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          rowEl.appendChild(link);
          return;
        }
        if (!btn.callback_data && !btn.unavailable) return;
        var b = document.createElement("button");
        b.className = "ik-btn";
        const stopAction=/^act_stop_generation(?::([^:]+)(?::([^:]+))?)?$/.exec(String(btn.callback_action||btn.callback_data||''));
        const stopLabel='❌ 停止回答';
        b.textContent = stopAction ? stopLabel : btn.text;
        if(stopAction){b.dataset.stopGeneration='1';b.dataset.stopRun=stopAction[1]||'';b.dataset.stopPhase=stopAction[2]||'';}
        b.disabled = !!btn.unavailable;
        if (btn.unavailable) b.title = "菜单已失效，请重新打开";
        b.addEventListener("click", function () {
          if (b.disabled) return;
          b.disabled = true; b.classList.add("loading");
          triggerHaptic();
          if(stopAction){
            api('/api/stop',{method:'POST',body:JSON.stringify({conversation_id:owner,
              run_id:stopAction[1]||currentRun()?.run_id,phase_ref:stopAction[2]})})
              .catch(err=>{b.disabled=false;b.classList.remove('loading');toast(stopLabel+'失败：'+err.message,true);});
            return;
          }
          var payload = ui ? {ui_message_id: ui.id, revision: ui.revision, button_id: btn.button_id} :
            {callback_data: btn.callback_data, message_id: messageId};
          var requestId=crypto.randomUUID?crypto.randomUUID():Date.now().toString(36)+Math.random().toString(36).slice(2);
          payload.request_id=requestId;
          cardScrollIntent={id:requestId,cid:selectedConversationId,messageId:ui?'ui:'+ui.id:messageId};
          cardRequests.set(requestId,{button:b,timer:setTimeout(()=>{finishCardRequest(requestId);if(cardScrollIntent?.id===requestId)cardScrollIntent=null;},180000)});
          api("/api/callback", { method: "POST", body: JSON.stringify(payload) })
            .catch(function (err) { finishCardRequest(requestId);if(cardScrollIntent?.id===requestId)cardScrollIntent=null;toast(err.message); });
        });
        rowEl.appendChild(b);
      });
      if (rowEl.childNodes.length) container.appendChild(rowEl);
    });
    return container.childNodes.length ? container : null;
  }

  function platformPresentationButtons(rows){
    return rows?.map(row=>row.filter(button=>!String(button.callback_action||button.callback_data||'').startsWith('present_')&&!['用量详情','收起用量详情','完整输出'].includes(button.text))).filter(row=>row.length);
  }

  function placeReplyButtons(entry,owner=entry){
    if(!entry?.btns||!owner?.bubble)return;
    entry.buttonOwner=owner;
    const isRunControl=!!entry.btns.querySelector('[data-stop-generation]');
    let host=owner.bubble;
    if(isRunControl){
      if(!owner.runControls){owner.runControls=document.createElement('div');owner.runControls.className='reply-run-controls';}
      host=owner.runControls;
      if(host.parentNode!==owner.bubble||host!==owner.bubble.lastElementChild)owner.bubble.append(host);
    }
    if(entry.btns.parentNode!==host)host.append(entry.btns);
  }

  function setButtons(entry, markup, messageId) {
    if(entry.askState)return;
    markup=platformPresentationButtons(markup);
    if (entry.btns && entry.btns.parentNode) entry.btns.parentNode.removeChild(entry.btns);
    entry.btns = null;
    if (markup && markup.length) {
      entry.btns = renderButtons(markup, messageId, entry.ui);
      placeReplyButtons(entry);
    }
    commandResults.reconcile();
  }

  var conversationBusy = false;
  function setBusy(busy) {
    conversationBusy = !!busy;
    updateSendAvailability();
    btnStop.classList.toggle("hidden", !busy);
    botAvatar.classList.toggle("pulsing", busy);
    log.querySelectorAll('.retry-message-action').forEach(btn => { btn.disabled = conversationBusy; });
    setConnState(chatStream.getConnState());
    var running=window.XGentConversations?.running;
    if (busy && (!running || running.conversation_id===selectedConversationId)) showTyping(); else hideTyping();
  }
  function showTyping() { typing.classList.remove("hidden"); if (isNearBottom()) scrollDown(); }
  function hideTyping() { typing.classList.add("hidden"); }

  function removeEntry(entry) {
    commandResults.remove(entry);
    if(entry?.visualPage){entry.visualPage.destroy();entry.visualPage=null;}
    if(entry?.visualPages){entry.visualPages.forEach(child=>child.visualPage?.destroy());entry.visualPages.clear();}
    if (!entry) return;
    entry.disposed=true;
    Object.keys(byMessageId).forEach(function (id) {
      if (byMessageId[id] === entry) delete byMessageId[id];
    });
    (entry.mediaEntries || []).forEach(removeEntry);
    (entry.objectUrls || []).forEach(function (url) { URL.revokeObjectURL(url); });
    if (entry.row && entry.row.parentNode) {
      entry.row.parentNode.removeChild(entry.row);
      msgCount = Math.max(0, msgCount - 1);
    }
    if (lastStreamEntry === entry) lastStreamEntry = null;
    updateEmptyState();
  }

  function localMessage(key,values){
    let pending=localMessages.get(key);
    if(!pending){
      const previous=[...localMessages.values()].find(item=>item.phase==='failed'&&item.cid===values.cid&&
        item.token===values.token&&item.text===values.text&&!!item.files===!!values.files);
      if(previous){localMessages.delete(previous.key);delete byMessageId[previous.key];pending=previous;}
      else pending={expectedImmediate:!conversationBusy,...values,started:Date.now()/1000};
      Object.assign(pending,values,{key});localMessages.set(key,pending);
    }
    showLocalMessage(pending);return pending;
  }
  function showLocalMessage(pending){
    if(pending.cid!==selectedConversationId||!pending.cid&&pending.token!==window.XGentConversations?.newToken)return;
    let entry=pending.entry;
    if(entry&&!entry.disposed&&!entry.row.isConnected)log.appendChild(entry.row);
    if(!entry?.row.isConnected){
      entry=pending.entry=makeBubble('user',pending.text,null,null,null,null,pending.started);
      if(pending.files){
        entry.objectUrls=[];
        setInlineMedia(entry,pending.files.map(file=>{
          const url=URL.createObjectURL(file);entry.objectUrls.push(url);
          return {kind:file.type.startsWith('image/')?'photo':mediaKindFromName(file.name),filename:file.name,
            download_url:url,local_preview:true,ingress_mode:chatUploads.getFileMode(file)};
        }));
      }
    }
    entry.localMessage=pending;entry.row.dataset.localRequest=pending.key;byMessageId[pending.key]=entry;
    if(pending.queueId)byMessageId['queue:'+pending.queueId]=entry;
    if(pending.phase)setLocalMessageState(pending,pending.phase,pending.error);
  }
  function setLocalMessageState(pending,phase,error){
    pending.phase=phase;pending.error=error||'';
    const entry=pending.entry;if(!entry?.row.isConnected||entry.durable)return;
    if(!entry.sendState){
      entry.sendState=document.createElement('small');entry.sendState.className='message-send-state';
      entry.sendState.setAttribute('role','status');entry.bubble.appendChild(entry.sendState);
    }
    entry.sendState.dataset.state=phase;
    entry.sendState.replaceChildren();
    const label=document.createElement('span');
    label.textContent=error||({sending:'发送中…',confirming:'正在确认发送…',queued:'排队中',accepted:'已发送，等待同步…'}[phase]||'');
    entry.sendState.append(label);
    if(phase==='failed'){
      const retry=document.createElement('button');retry.type='button';retry.textContent='重试';retry.setAttribute('aria-label','重试发送此消息');
      retry.onclick=()=>{
        if(chatQueue.isSubmitting()||chatUploads.isUploading()||!chatHistory.isReady()||chatStream.getConnState())return;
        if(pending.files)sendFiles(pending.text,pending.files);
        else sendQueuedText(pending.text,pending.submission);
      };
      entry.sendState.append(retry);
    }
    syncLocalMessageVisibility(pending);
  }
  function syncLocalMessageVisibility(pending){
    const entry=pending.entry;if(!entry?.row.isConnected||entry.durable)return;
    const qState=chatQueue.getState();
    const queued=pending.phase==='queued'&&qState?.conversation_id===pending.cid&&qState.items?.some(item=>item.id===pending.queueId);
    const wasHidden=entry.row.hidden;
    // 队列卡片还在时只显示一份；交接时保留原气泡并挪回未持久队列之前，直到持久记录接替它。
    entry.row.hidden=!!queued;entry.row.classList.toggle('msg-row',!queued);
    if(wasHidden&&!queued)moveBeforeDeferredLocal(entry.row);
  }
  function forgetLocalMessage(pending,remove=false){
    if(!pending)return;
    clearTimeout(pending.immediateTimer);
    pending.immediateTimer=null;
    if(!remove&&pending.entry?.durable&&pending.submission&&pending.cid===selectedConversationId&&input.value===pending.draft){
      input.value='';conversationDrafts[draftId(pending.cid)]='';
      try{sessionStorage.removeItem(draftKey(pending.cid));}catch{}
      updateInputHeight(true);
      syncSendState();
    }
    localMessages.delete(pending.key);
    const entry=pending.entry;
    if(entry){entry.sendState?.remove();entry.sendState=null;delete entry.localMessage;delete entry.row.dataset.localRequest;entry.row.hidden=false;entry.row.classList.add('msg-row');}
    if(remove)removeEntry(entry);
  }
  function cancelLocalMessages(cid){
    for(const pending of localMessages.values())if(cid===undefined||pending.cid===cid){
      pending.cancelled=true;pending.controller?.abort();forgetLocalMessage(pending,true);
    }
  }
  function retainLocalMessages(retained,cid){
    for(const pending of localMessages.values())if(pending.cid===cid&&(cid||pending.token===window.XGentConversations?.newToken)){
      showLocalMessage(pending);
      if(pending.entry?.row.isConnected){retained.add(pending.entry);log.appendChild(pending.entry.row);}
    }
  }

  const thinkingStates=new Map();
  function syncThinking(entry,value){
    if(!entry||typeof value?.text!=='string'||!value.text.trim()||value.version!==1)return;
    if(entry.thinking&&value.capture_id===entry.thinking.capture_id&&value.revision<entry.thinking.revision)return;
    const finished=value.status!=='running',wasRunning=entry.thinking?.status==='running';
    entry.thinking=value;
    if(!entry.thinkingBlock){
      const block=entry.thinkingBlock=document.createElement('div');block.className='thinking-block';
      const head=document.createElement('div');head.className='thinking-head';head.tabIndex=0;head.setAttribute('role','button');
      const caret=document.createElement('span');caret.className='thinking-caret';caret.setAttribute('aria-hidden','true');caret.innerHTML=svgIcon('chev');
      const label=document.createElement('span');label.className='thinking-label';
      const preview=document.createElement('span');preview.className='thinking-preview';
      const body=document.createElement('pre');body.className='thinking-body';body.hidden=true;
      head.append(caret,label,preview);block.append(head,body);entry.bubble.insertBefore(block,entry.body);
      let timer;function toggle(event){clearTimeout(timer);if(event.detail>1||getSelection()?.toString())return;const apply=()=>{if(getSelection()?.toString())return;body.hidden=!body.hidden;head.setAttribute('aria-expanded',String(!body.hidden));};if(event.type==='keydown')apply();else timer=setTimeout(apply,240);}
      head.onclick=toggle;body.onclick=toggle;head.ondblclick=body.ondblclick=()=>clearTimeout(timer);head.onkeydown=event=>{if(['Enter',' '].includes(event.key)){event.preventDefault();toggle(event);}};
      head.setAttribute('aria-expanded','false');
    }
    const block=entry.thinkingBlock,body=block.querySelector('.thinking-body'),head=block.querySelector('.thinking-head');
    const elapsed=value.elapsed_seconds;
    const time=elapsed==null?'0 秒':elapsed<1?'不足1秒':'约 '+Math.round(elapsed)+' 秒';
    head.title=elapsed==null?'提供商未提供独立思考耗时，按 0 秒显示。':'思考阶段耗时。';
    block.querySelector('.thinking-label').textContent=({running:'思考中',completed:'思考',stopped:'思考已停止',failed:'思考未完成'}[value.status]||'思考')+' · '+time;
    block.querySelector('.thinking-preview').textContent=finished?'':value.text.split('\n').filter(line=>line.trim()).at(-1)||'';
    body.textContent=value.text;
    if(finished&&wasRunning){body.hidden=true;head.setAttribute('aria-expanded','false');}
  }

  function ownsTransportAlias(entry,frame){
    if(!entry)return false;
    const cid=entry.row.dataset.presentationConversationId;
    if(cid&&frame.conversation_id&&cid!==frame.conversation_id)return false;
    if(entry.durable)return frame.record_id!=null&&entry.row.dataset.recordId===String(frame.record_id);
    if(entry.ui)return entry.ui.id===frame.ui_message_id;
    return !entry.row.dataset.runId||!frame.run_id||entry.row.dataset.runId===frame.run_id;
  }

  function putTextFrame(role, frame) {
    var id = frame.ui_message_id ? "ui:" + frame.ui_message_id :
      (frame.media_group_id || (frame.record_id != null ? "history:" + frame.record_id :
        (frame.web_display?.reply_message_id ?? frame.message_id)));
    var entry = id != null ? byMessageId[id] : null;
    if(!entry&&frame.record_id!=null&&frame.message_id!=null&&!frame.ui_message_id){
      const live=byMessageId[frame.message_id];
      if(live&&(!live.durable||live.row.dataset.recordId===String(frame.record_id))){
        entry=live;byMessageId[id]=entry;
      }
    }
    if(!entry){
      entry=(frame.replace_message_ids||[]).map(previousId=>byMessageId[previousId]).find(candidate=>ownsTransportAlias(candidate,frame));
      if(entry&&id!=null)byMessageId[id]=entry;
    }
    // An already saved reply must not regress to a delayed transport fragment.
    if(entry?.durable && frame.record_id==null && !frame.ui_message_id)return entry;
    (frame.replace_message_ids || []).forEach(function (previousId) {
      const duplicate=byMessageId[previousId];
      if (duplicate!==entry&&ownsTransportAlias(duplicate,frame))removeEntry(duplicate);
    });
    if (!entry && frame.type === "edit" && id == null) entry = lastStreamEntry;
    if((frame.msg_type??entry?.messageType)==='runtime_error'&&typeof frame.web_display?.plain_text!=='string'){
      let plain=String(frame.text||'');
      if(String(frame.parse_mode||'').toLowerCase().includes('html')&&/^\s*<pre>([\s\S]*)<\/pre>\s*$/.test(plain)){
        const wrapper=document.createElement('template');wrapper.innerHTML=plain;
        plain=wrapper.content.textContent;
      }
      frame={...frame,web_display:{version:1,plain_text:plain,
        segments:[{kind:'html',text:escapeHtml(plain).replace(/\n/g,'<br>')}]}};
    }
    var newRole = classifyMessageText(role, frame.text, frame.msg_type??entry?.messageType, frame.message_policy??entry?.messagePolicy);
    // The page component owns source/status updates. New tokens in SVG/HTML
    // must not rebuild the surrounding reply or detach the reader's selection.
    var displayKey=JSON.stringify(Array.isArray(frame.web_display?.segments)?{...frame.web_display,segments:frame.web_display.segments.map(part=>
      part&&Number.isSafeInteger(part.visual_index)&&part.visual_index>=0&&part.visual_index<4?
        {kind:'visual',index:part.visual_index}:part)}:frame.web_display||null);
    if(entry)entry.webDisplay=frame.web_display;
    if (entry && entry.rawText !== undefined && entry.role === newRole) {
      if(entry.displayKey!==displayKey || (!frame.web_display &&
          (entry.rawText!==frame.text || entry.parseMode!==frame.parse_mode))){
        const hasVisual = !!(frame.visual_pages || frame.web_display?.segments?.some(s => Number.isSafeInteger(s.visual_index)));
        const streamEdit = frame.type === 'edit' && frame.record_id == null && !frame.reply_complete && !hasVisual;
        if (streamEdit && typeof requestAnimationFrame === 'function') {
          entry._pendingPaint = {role: newRole, text: frame.text, parseMode: frame.parse_mode, webDisplay: frame.web_display};
          if (!entry._paintRaf) {
            entry._paintRaf = requestAnimationFrame(() => {
              entry._paintRaf = 0;
              const pending = entry._pendingPaint;
              entry._pendingPaint = null;
              if (pending && entry.row.isConnected) {
                repaintBubble(entry, renderBubbleBody(pending.role, pending.text, pending.parseMode, pending.webDisplay));
              }
            });
          }
        } else {
          if (entry._paintRaf) { cancelAnimationFrame(entry._paintRaf); entry._paintRaf = 0; }
          entry._pendingPaint = null;
          repaintBubble(entry,renderBubbleBody(newRole, frame.text, frame.parse_mode, frame.web_display));
        }
      }
    } else {
      var next = entry && entry.row.nextSibling;
      removeEntry(entry);
      entry = makeBubble(role, frame.text, id, frame.parse_mode, null, frame.msg_type, frame.timestamp || frame.ts, frame.web_display, frame.ai_generation, null, frame.message_policy);
      if (next && next.parentNode === log) log.insertBefore(entry.row, next);
    }
    entry.rawText=frame.text;entry.parseMode=frame.parse_mode;entry.displayKey=displayKey;
    entry.messageType=frame.msg_type??entry.messageType;
    entry.messagePolicy=frame.message_policy??entry.messagePolicy;
    entry.webDisplay=frame.web_display;
    if(frame.reply_complete!==undefined)entry.replyComplete=frame.reply_complete;
    if(frame.execution_metrics)entry.executionMetrics=frame.execution_metrics;
    if(frame.execution_summary)entry.executionSummary=frame.execution_summary;
    if(frame.turn_id)entry.row.dataset.turnId=String(frame.turn_id);
    if(frame.run_id)entry.row.dataset.runId=String(frame.run_id);
    if(frame.reply_group_id)entry.row.dataset.replyGroupId=String(frame.reply_group_id);
    if(frame.conversation_id)entry.row.dataset.presentationConversationId=frame.conversation_id;
    syncErrorAuthor(entry,frame);
    if(frame.record_id!=null&&!frame.ui_message_id){
      entry.durable=true;entry.row.dataset.recordId=String(frame.record_id);
      if(!entry.row._historyOrder&&(frame.timestamp!=null||frame.ts!=null)){
        entry.row._historyOrder=[Number(frame.timestamp??frame.ts)||0,0,String(frame.record_id).padStart(20,'0')];
      }
    }
    applyAiGeneration(entry, frame.timestamp??frame.ts, frame.ai_generation);
    syncMessageChrome(entry);
    syncThinking(entry,frame.thinking||thinkingStates.get(frame.message_id));
    const hidden=!!frame.hidden||!!entry.messagePolicy&&
      (entry.messagePolicy.version!==1||!entry.messagePolicy.audience?.includes('web'));
    entry.row.classList.toggle('presentation-hidden',hidden);entry.row.classList.toggle('msg-row',!hidden);
    updateEmptyState();
    if(frame.timestamp!=null){
      var ts=entry.row.querySelector('.ts');
      if(ts){ts.textContent=nowTime(frame.timestamp);ts.title=new Date(Number(frame.timestamp)*1000).toLocaleString();}
    }
    bindUiMessage(entry, frame);
    if (frame.reply_markup !== undefined) {
      if(!frame.ask_form&&!entry.askState)setButtons(entry, frame.reply_markup, frame.message_id != null ? frame.message_id : (frame.record_id || 0));
    }
    if(frame.ask_form)syncAskForm(entry,frame.ask_form);
    if(frame.record_id!=null){
      entry.durable=true;
      if(frame.message_id!=null)byMessageId[frame.message_id]=entry;
    }
    if (frame.media) appendHistoryMedia(entry, frame, role);
    if(frame.visual_page){entry.row.classList.add('visual-message');syncVisualPage(entry,frame.visual_page,frame.record_id??frame.id);}
    if(frame.visual_pages||frame.web_display?.segments?.some(s=>Number.isSafeInteger(s.visual_index)))
      syncReplyPages(entry,frame.visual_pages||[],frame.record_id??frame.id,frame.web_display);
    if(frame.conversation_actions)setConversationActions(entry,{...frame,id:frame.record_id??frame.id});
    commandResults.sync(entry,frame);
    if (frame.message_id != null && !frame.ui_message_id) byMessageId[frame.message_id] = entry;
    return entry;
  }

  function putHistoryFrame(message, epoch, options) {
    var role=message.role==='user'?'user':(message.role==='assistant'?'ai':'sys');
    var id=message.ui_message_id?'ui:'+message.ui_message_id:
      (message.media_group_id||'history:'+(message.record_id??message.id));
    var aliases=message.replace_message_ids||[];
    if(message.upload_request_key)aliases=aliases.concat('upload:'+message.upload_request_key);
    if(message.web_request_id)aliases=aliases.concat('send:'+message.web_request_id);
    if(message.queue_id)aliases=aliases.concat('queue:'+message.queue_id);
    if(message.web_live&&message.web_live.epoch===epoch)aliases=aliases.concat(message.web_live.message_ids||[]);
    var existing=byMessageId[id];
    // Adopt the existing live bubble rather than throw away expanded blocks and
    // selections merely to replace a transport ID with the durable record ID.
    if(!existing){
      existing=aliases.map(mid=>byMessageId[mid]).find(candidate=>ownsTransportAlias(candidate,{...message,record_id:message.record_id??message.id}));
      if(existing)byMessageId[id]=existing;
    }
    if(!existing&&role==='user'){
      var unbound=Array.from(log.querySelectorAll('.msg-row.user:not([data-record-id])')).find(
        r=>r._optimisticEntry&&r._optimisticEntry.rawText===(message.content??message.text)
      );
      if(unbound){
        existing=unbound._optimisticEntry;
        delete unbound._optimisticEntry;
        byMessageId[id]=existing;
      }
    }
    var frame={...message,type:'message',text:message.content??message.text,
      record_id:message.record_id??message.id,replace_message_ids:aliases};
    var entry=putTextFrame(role,frame);
    if(message.type!=='record_snapshot')entry.loadedFromHistory=true;
    const hidden=!!message.hidden||!!entry.messagePolicy&&
      (entry.messagePolicy.version!==1||!entry.messagePolicy.audience?.includes('web'));
    entry.row.classList.toggle('presentation-hidden',hidden);
    if(hidden)entry.row.classList.remove('msg-row');else entry.row.classList.add('msg-row');
    updateEmptyState();
    if(message.file_message&&entry.uploadProgress){entry.uploadProgress.remove();entry.uploadProgress=null;}
    entry.durable=!message.ui_message_id;
    if(entry.durable&&entry.localMessage)forgetLocalMessage(entry.localMessage);
    aliases.forEach(function(mid){byMessageId[mid]=entry;});
    entry.row.dataset.historyCursor=message.history_cursor||entry.row.dataset.historyCursor||'';
    entry.row._historyOrder=[Number(message.timestamp)||0,message.ui_message_id?1:0,String(message.ui_message_id||message.record_id||message.id||'').padStart(20,'0')];
    if(frame.record_id!=null&&!message.ui_message_id){entry.row.dataset.recordId=String(frame.record_id);delete entry.row._optimisticEntry;}
    entry.row.dataset.presentationConversationId=message.conversation_id||selectedConversationId||'global_memory';
    restoreFoldStates(entry);
    if(message.turn_id)entry.row.dataset.turnId=String(message.turn_id);
    setConversationActions(entry,message);
    if(!options?.deferPlace)placeHistoryRow(entry);
    return entry;
  }

  function bindUiMessage(entry, frame) {
    if (!frame.ui_message_id) return;
    entry.ui = {id: frame.ui_message_id, revision: frame.revision, generation: frame.ui_generation};
    entry.row.dataset.uiMessageId = frame.ui_message_id;
    entry.row.dataset.uiRevision = String(frame.revision);
  }

  function acceptUiFrame(frame) {
    if (!frame.ui_message_id) return true;
    if (!Number.isSafeInteger(frame.ui_generation) || !Number.isSafeInteger(frame.revision)) return false;
    if (uiGeneration !== null && frame.ui_generation < uiGeneration) return false;
    if (uiGeneration !== null && frame.ui_generation > uiGeneration) {
      // UI frames are persisted before delivery. Fetch their new generation;
      // never put an unsequenced raw frame into the transport replay queue.
      resync(true,true).catch(function(){});
      return false;
    }
    uiGeneration = frame.ui_generation;
    var id = frame.ui_message_id;
    if (uiDeleted[id] || frame.revision <= (uiRevisions[id] || 0)) return false;
    uiRevisions[id] = frame.revision;
    if (frame.type === "delete") uiDeleted[id] = true;
    return true;
  }

  function refreshMenus() {
    if(!selectedConversationId)return Promise.resolve();
    var generation = chatHistory.getGen();
    return api("/api/workbench/history?limit=50").then(function (data) {
      if (!chatHistory.isReady() || generation !== chatHistory.getGen()) return;
      if (Number.isSafeInteger(data.ui_generation) && data.ui_generation !== uiGeneration) {
        if (uiGeneration === null || data.ui_generation > uiGeneration) return resync(false,true);
        return;
      }
      (data.ui_tombstones || []).forEach(function (item) {
        handleFrame(Object.assign({}, item, {type: "delete"}));
      });
      (data.messages || []).forEach(function (item) {
        if (item.ui_message_id) handleFrame(Object.assign({}, item, {type: "message", text: item.content}));
      });
    }).catch(function (err) { toast("菜单同步失败：" + err.message); });
  }

  function handleFrame(frame) {
    if(!['message','edit','edit_markup','delete','user_message','document','photo','notice','record_snapshot','attachment_changed'].includes(frame.type)){
      handleFrameContent(frame);return;
    }
    var anchor=scrollAnchor(),follow=isNearBottom()&&!chatHistory.isViewingPast();
    chatHistory.beginRender();
    try{handleFrameContent(frame);}finally{
      chatHistory.endRender();if(!chatHistory.isRendering())syncTurnAuthors(log);
      if(follow)scrollDown();else restoreScrollAnchor(anchor);
    }
  }

  function handleFrameContent(frame) {
    window.XGentConversations?.observeRun(frame);
    if(['generation_end','turn_end','turn_error'].includes(frame.type))window.XGentConversations?.completion(frame);
    if(frame.type==='attachment_changed'){
      window.dispatchEvent(new CustomEvent('xgent-attachment-changed',{detail:frame}));
      if(frame.conversation_id===selectedConversationId&&frame.generation===uiGeneration){
        var existing=byMessageId['history:'+frame.record_id];
        if(existing&&frame.message)putHistoryFrame(frame.message,chatStream.getEpoch());
      }
      return;
    }
    if(frame.type==='thinking_state'){
      if(frame.conversation_id!==selectedConversationId||finishedRuns.has(frame.run_id)||frame.ui_generation!=null&&frame.ui_generation!==uiGeneration)return;
      const old=thinkingStates.get(frame.message_id);if(old&&old.capture_id===frame.thinking.capture_id&&old.revision>=frame.thinking.revision)return;
      thinkingStates.set(frame.message_id,frame.thinking);if(thinkingStates.size>1000)thinkingStates.delete(thinkingStates.keys().next().value);
      syncThinking(byMessageId[frame.message_id],frame.thinking);return;
    }
    if(frame.type==='withdrawal_sync'){toast(frame.text,true);return;}
    if(frame.type==='access_notice'){
      if(!seenAccessNotices.has(frame.notice_id)){
        seenAccessNotices.add(frame.notice_id);if(seenAccessNotices.size>1000)seenAccessNotices.delete(seenAccessNotices.values().next().value);
        if(!frame.conversation_id||frame.conversation_id!==selectedConversationId)toast(frame.text,true);
      }
      return;
    }
    if(frame.type==='queue_state'){refreshQueue();return;}
    if(frame.queue_id)refreshQueue();
    if(frame.type==='settings_state'){window.XGentAppearance?.accept(frame);if(typeof frame.values?.stream_mode==='boolean')window.dispatchEvent(new CustomEvent('xgent-response-mode-state',{detail:frame}));return;}
    if(frame.type==='knowledge_state'){window.dispatchEvent(new CustomEvent('xgent-workbench-change',{detail:{pages:['models','settings']}}));return;}
    if(frame.type==='conversation_deleted'){window.dispatchEvent(new CustomEvent('xgent-conversation-deleted',{detail:frame}));window.XGentConversations?.refresh();return;}
    if(frame.interaction_id&&['callback_done','turn_error'].includes(frame.type))finishCardRequest(frame.interaction_id);
    if(frame.type === 'conversation_state') {
      var wasBusy=conversationBusy,prevRun=currentRun();
      window.XGentConversations?.accept(frame);
      var nowRun=currentRun();
      setBusy(!!nowRun);
      if(!nowRun&&(wasBusy||prevRun||chatHistory.isPendingActionReconcile())){
        chatHistory.setPendingActionReconcile(false);
        reconcileUnboundUserMessages();
      }
      return;
    }
    if(frame.type === 'turn_rejected') {
      var rejectedCid=frame.conversation_id || selectedConversationId;
      if(frame.rejected_text) {
        conversationDrafts[rejectedCid]=frame.rejected_text;
        try{sessionStorage.setItem(draftKey(rejectedCid),frame.rejected_text);}catch(e){}
        if(rejectedCid===selectedConversationId&&!input.value){input.value=frame.rejected_text;updateInputHeight(true);}
      }
      chatUploads.onFrameRejected(rejectedCid,frame.text);
      toast(frame.text||'请求未提交',true);
      setBusy(!!window.XGentConversations?.running);
      return;
    }
    if(frame.type==='presentation_changed'){
      // Ignore obsolete mode-switch notifications from older clients.
      return;
    }
    if(frame.conversation_id && frame.conversation_id !== selectedConversationId) {
      // 首次发送的确认可能晚于实时消息；按本次请求保留它们，建链后原样接续。
      const firstSend=[...localMessages.values()].find(pending=>!pending.cid&&pending.token&&
        (pending.earlyConversation===frame.conversation_id||
         pending.key==='upload:'+frame.upload_request_key||pending.key==='send:'+frame.web_request_id));
      if(firstSend){
        firstSend.earlyConversation=frame.conversation_id;
        const frames=firstSend.earlyFrames||=[];
        if(frames.length<2000)frames.push(frame);else firstSend.replayOverflow=true;
        return;
      }
      if(['generation_end','turn_end','turn_error'].includes(frame.type))finishRun(frame);
      if(['turn_end','turn_error'].includes(frame.type)){
        chatUploads.onOtherConversationTurnDone(frame.conversation_id,frame.type==='turn_error',frame.text);
      }
      return;
    }
    if(!selectedConversationId&&window.XGentConversations?.isNew)return;
    if(frame.generation!=null && uiGeneration!=null && frame.generation<uiGeneration)return;
    var running=currentRun();
    var completion=['turn_end','turn_error','generation_end'].includes(frame.type)||(frame.type==='compression_state'&&!frame.busy);
    if(completion&&running&&(!frame.run_id||frame.run_id!==running.run_id)){
      if(!frame.run_id&&frame.type==='turn_error'&&frame.text)toast(frame.text,true);
      return;
    }
    if(completion)finishRun(frame);
    if(completion)commandSeries.finished(frame);
    else if(frame.run_id&&!frame.ui_message_id&&['message','edit','chat_action','compression_state'].includes(frame.type)){
      rememberRun(frame);setBusy(!!currentRun());
    }
    if(frame.type==='turn_end'||frame.type==='turn_error')window.dispatchEvent(new Event('xgent-turn-finished'));
    if(chatHistory.isViewingPast() && ['message','edit','edit_markup','user_message','document','photo','notice','record_snapshot'].includes(frame.type) &&
       (!frame.ui_generation || frame.ui_generation===uiGeneration) && !displayedFrameEntry(frame)) {
      chatHistory.noteUnseenFrame(frame);return;
    }
    if (isNearBottom()) requestAnimationFrame(function(){boundMessages(false);});
    if (!acceptUiFrame(frame)) return;
    if(frame.type==='record_snapshot'){
      if(frame.presentation_mode&&frame.presentation_mode!=='folded'){
        refreshPresentation([frame.record_id]).catch(()=>{});return;
      }
      if(Number.isSafeInteger(frame.ui_generation)&&uiGeneration!==null&&frame.ui_generation!==uiGeneration){
        if(frame.ui_generation>uiGeneration)resync(true,true).catch(function(){});
        return;
      }
      var anchor=Array.from(log.children).find(row=>row.getBoundingClientRect().bottom>log.getBoundingClientRect().top);
      var top=anchor?.getBoundingClientRect().top,stick=isNearBottom();
      putHistoryFrame(frame,chatStream.getEpoch());
      if(stick)scrollDown();else if(anchor?.isConnected)log.scrollTop+=anchor.getBoundingClientRect().top-top;
    } else if (frame.type === "message") {
      putTextFrame("ai", frame);
      hideTyping();
    } else if (frame.type === "edit") {
      putTextFrame("ai", frame);
      hideTyping();
    } else if (frame.type === "edit_markup") {
      if (frame.ui_message_id) {
        putTextFrame("ai", frame);
      } else {
        var em = byMessageId[frame.message_id];
        if (em) setButtons(em, frame.reply_markup, frame.message_id);
      }
    } else if (frame.type === "delete") {
      if(frame.web_display?.reply_message_id!=null&&frame.message_id!==frame.web_display.reply_message_id){
        delete byMessageId[frame.message_id];return;
      }
      var deletedId = frame.ui_message_id ? "ui:" + frame.ui_message_id : frame.message_id;
      var d = byMessageId[deletedId];
      if(d?.durable&&!frame.ui_message_id)return;
      removeEntry(d);
      delete byMessageId[deletedId];
    } else if (frame.type === "user_message") {
      log.querySelectorAll('.retry-message-action').forEach(btn=>btn.remove());
      putTextFrame("user", frame);
      hideTyping();
    } else if (frame.type === "notice") {
      putTextFrame("sys", frame);
    } else if (frame.type === "document" || frame.type === "photo") {
      hideTyping();
      var oldMedia = byMessageId[frame.message_id];
      var nextMedia = oldMedia && oldMedia.row.nextSibling;
      removeEntry(oldMedia);
      var mediaKind = frame.type === "photo" ? "photo" : mediaKindFromName(frame.filename);
      var mediaEntry = makeMediaBubble(mediaKind, frame.filename, frame.caption, frame.download_url, frame.message_id, "ai", frame.timestamp || frame.ts);
      if (nextMedia && nextMedia.parentNode === log) log.insertBefore(mediaEntry.row, nextMedia);
    } else if (frame.type === "chat_action") {
      if (frame.action === "typing") showTyping(); else hideTyping();
    } else if (frame.type === "callback_answer") {
      toast(frame.text, frame.show_alert);
    } else if (frame.type === "callback_done") {
      const refreshed=frame.resync?refreshMenus():Promise.resolve();
      Promise.resolve(refreshed).then(()=>finishCardScroll(frame)).catch(()=>finishCardRequest(frame.interaction_id));
    } else if (frame.type === "generation_end") {
      setBusy(false);hideTyping();
      chatHistory.setPendingActionReconcile(true);
      reconcileUnboundUserMessages();
    } else if (frame.type === "turn_end" || frame.type === "turn_error") {
      setBusy(false);
      chatHistory.setPendingActionReconcile(true);
      reconcileUnboundUserMessages();
      var error = frame.type === "turn_error" ? (frame.text || "处理失败") : null;
      var queuedTurn = chatUploads.onCurrentTurnDone(error);
      var completed = Promise.resolve();
      // A completed turn is already represented by send/edit/delete frames.
      // Re-reading DB here used to erase the live placeholder and rebuild every bubble.
      reconcileAfterTurn = false;
      if (error && !queuedTurn) completed.then(function () {
        var text = error.indexOf('⚠️ ') === 0 ? error : '⚠️ ' + error;
        if (frame.record_id != null) {
          putTextFrame('sys', {type:'message', record_id:frame.record_id,
            text:text, msg_type:'runtime_error', parse_mode:null});
          reconcileUnboundUserMessages();
        } else makeBubble('sys', text);
      });
    } else if (frame.type === "compression_state") {
      setBusy(!!frame.busy);
      if (!frame.busy) {
        reconcileAfterTurn = false;
        // Restore failures and retry controls are durable after the archive switch.
        if (frame.committed) resync(true,true).catch(function(){});
      }
    } else if (frame.type === "conversation_withdrawn") {
      if (frame.request_id && chatBranching.hasRecentWithdrawRequest(frame.request_id)) return;
      if (!frame.conversation_id || frame.conversation_id === selectedConversationId) {
        chatHistory.resetToLiveView(false);
        chatStream.clearPendingFrames();
        resync(true, true).catch(function () {});
      }
    } else if (frame.type === "history_reset" || frame.type === "context_reset") {
      cancelUploads("记忆已清空");
      cancelLocalMessages(frame.conversation_id||selectedConversationId);
      chatStream.clearPendingFrames();
      // An earlier baseline may be resolving and flushing this very event.
      // Invalidation must replace it, not coalesce into that stale request.
      resync(true,true).catch(function(){});
    }
  }

  function appendHistoryMedia(entry, message, role) {
    syncThinking(entry,message.thinking);
    var previousMedia=entry.mediaEntries||[];
    entry.mediaEntries = [];
    if (role === 'user' || message.file_message || message.media_group_id || message.msg_type === "ai_reply" || message.msg_type === "media_reply") {
      previousMedia.forEach(removeEntry);
      setInlineMedia(entry, (message.media || []).map(item=>({...item,conversation_id:item.conversation_id||message.conversation_id||selectedConversationId})));
    } else {
      var after = entry.row;
      (message.media || []).forEach(function (item,index) {
        item={...item,conversation_id:item.conversation_id||message.conversation_id||selectedConversationId};
        var card = previousMedia[index];
        if(card)setInlineMedia(card,[item]);
        else card=makeMediaBubble(item.kind, item.filename, item.path, item.download_url,
          null, role === "user" ? "user" : "ai", message.timestamp, item.error,item);
        log.insertBefore(card.row, after.nextSibling);
        after = card.row;
        entry.mediaEntries.push(card);
      });
      previousMedia.slice(entry.mediaEntries.length).forEach(removeEntry);
    }
    if (entry.mediaWarning) entry.mediaWarning.remove();
    entry.mediaWarning = null;
    if (message.media_error) {
      var warning = document.createElement("div");
      warning.className = "media-error";
      warning.textContent = message.media_error;
      entry.body.appendChild(warning);
      entry.mediaWarning = warning;
    }
  }

  function syncSendState() {
    updateInputHeight();
    btnSend.classList.toggle("ready", input.value.trim().length > 0 || chatUploads.hasPendingFiles() || chatUploads.hasServerDraftMedia(selectedConversationId));
    updateSendAvailability();
  }

  function updateSendAvailability(){
    var qEnabled=chatQueue.isEnabled();
    var queueable=qEnabled&&(chatUploads.hasPendingFiles()||!input.value.trim().startsWith('/'));
    btnSend.disabled=chatQueue.isSubmitting()||chatUploads.isUploading()||!chatHistory.isReady()||!!chatStream.getConnState()||!!window.XGentConversations?.readOnly||(conversationBusy&&!queueable);
    btnSend.classList.toggle('hidden',conversationBusy&&!qEnabled);
    btnSend.title=conversationBusy&&queueable?'加入待发队列 (Enter)':'发送消息 (Enter)';
  }

  function send() {
    if (chatVoice.isRecording()) chatVoice.stop(false);
    var hasFiles = chatUploads.hasPendingFiles();
    var qEnabled = chatQueue.isEnabled();
    if(!selectedConversationId&&!hasFiles){const text=input.value.trim();if(text&&!btnSend.disabled)sendQueuedText(text);return;}
    if(qEnabled&&!hasFiles&&!input.value.trim().startsWith('/')){
      var queuedText=input.value.trim()||chatUploads.getServerDraft(selectedConversationId)?.send_text||'';if(!queuedText||btnSend.disabled)return;
      sendQueuedText(queuedText);return;
    }
    if(chatHistory.isViewingPast()){chatHistory.resetToLiveView(true);}
    var text = input.value.trim()||chatUploads.getServerDraft(selectedConversationId)?.send_text||'';
    if ((!text && !hasFiles) || btnSend.disabled) return;

    if (!hasFiles) makeBubble("user", text);
    input.value = "";
    try { sessionStorage.removeItem(draftKey()); } catch(e) {}
    updateInputHeight(true);
    syncSendState();
    hideSuggest();
    if(!hasFiles||!qEnabled)setBusy(true);
    triggerHaptic();

    if (hasFiles) {
      sendFiles(text);
      return;
    }

    var isCmd = text.charAt(0) === "/";
    var path = isCmd ? "/api/command" : "/api/chat";
    var submittedCid=selectedConversationId;
    var body = isCmd ? { command: text, conversation_id:submittedCid } : { text: text, conversation_id:submittedCid };
    api(path, { method: "POST", body: JSON.stringify(body) }).then(function(){setServerDraft(submittedCid,null);}).catch(function (err) {
      if(submittedCid!==selectedConversationId){
        conversationDrafts[submittedCid]=text;
        try{sessionStorage.setItem(draftKey(submittedCid),text);}catch(e){}
        toast(err.message,true);return;
      }
      makeBubble("sys", "⚠️ " + err.message);
      if (!input.value) { input.value = text; if(!text.startsWith('/')){try { sessionStorage.setItem(draftKey(), text); } catch(e) {}} updateInputHeight(true); }
      syncSendState(); setBusy(false);
    });
  }

  function boot() {
    loggedOut=false;
    window.dispatchEvent(new CustomEvent("xgent-authenticated"));
    loginDlg.close();
    resync().then(()=>loadConversationLineage()).catch(function(){});
    connectStream();
  }
  chatHistory.installListeners();
  chatActions.installListeners();
  chatVoice.installListeners();
  chatActions.checkLoginSession();

  btnSend.addEventListener("click", send);
  bindContentClicks(log);
  if (IS_TOUCH) {
    input.setAttribute("enterkeyhint", "enter");   // 软键盘显示"换行"而不是"发送/前往"
    btnSend.title = "发送消息";                     // 桌面文案是"发送消息 (Enter)"，触屏上不成立
  }
  input.addEventListener("keydown", function (e) {
    if(e.key === 'Enter' && e.altKey && !e.isComposing) {
      e.preventDefault(); input.setRangeText('\n',input.selectionStart,input.selectionEnd,'end');
      input.dispatchEvent(new Event('input',{bubbles:true}));return;
    }
    if (!handleSuggestKeydown(e)) {
      if (e.key === "Enter" && !e.shiftKey && !e.altKey && !IS_TOUCH && !e.isComposing) { e.preventDefault(); send(); }
    }
  });

  input.addEventListener("input", function () {
    updateInputHeight();
    syncSendState();
    var val = input.value;
    var slash = val.lastIndexOf("/");
    if (slash === 0 && !/\s/.test(val)) showSuggest(val);
    else hideSuggest();
  });
  syncSendState();

  btnStop.addEventListener("click", async function () {
    if(btnStop.disabled)return;
    const run=currentRun();
    triggerHaptic("warning");
    cancelUploads();
    btnStop.disabled=true;
    try{await api('/api/stop',{method:'POST',body:JSON.stringify({
      conversation_id:run?.conversation_id||selectedConversationId,run_id:run?.run_id})});}
    catch(err){toast('打断失败：'+err.message,true);}
    finally{btnStop.disabled=false;}
  });
  chatUploads.installListeners();

  var chips = document.querySelectorAll("#empty-state .chip");
  Array.prototype.forEach.call(chips, function (chip) {
    chip.addEventListener("click", function () {
      input.value = chip.dataset.cmd + " ";
      updateInputHeight(true);
      input.focus();
      syncSendState();
      triggerHaptic();
    });
  });

  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f") {
      e.preventDefault();
      toggleSearch();
      return;
    }
    if (e.key === "Escape") {
      if (chatRender.isRichModalOpen()) {
        chatRender.closeRichModal();
      } else if (chatVoice.isRecording()) {
        chatVoice.stop(true);
      } else if (chatMedia.isLightboxOpen()) {
        closeLightbox();
      } else if (chatSearch.isSearchOpen()) {
        closeSearch();
      } else if (document.getElementById("terminal-modal").classList.contains("open")) {
        document.getElementById("terminal-modal").classList.remove("open");
      } else if (legacySettings.isOpen()) {
        legacySettings.close();
      }
    }
  });
  window.addEventListener('xgent-conversation-state',()=>{
    for(const entry of new Set(Object.values(byMessageId))){
      if(window.XGentConversations?.archived)entry.bubble?.querySelectorAll('.branch-message-action').forEach(node=>node.remove());
      else if(entry.conversationActions)setConversationActions(entry,entry.conversationActions);
    }
  });
  window.addEventListener('xgent-conversation-changed',function(event){
    cancelCardFollow();
    var next=event.detail.conversation_id;
    if(next===selectedConversationId)return;
    if(event.detail.materialized){
      const firstSend=[...localMessages.values()].find(pending=>pending.cid===next&&!pending.management);
      selectedConversationId=next;uiGeneration=event.detail.generation;
      chatQueue.resetForConversation(false);
      if(!loggedOut){
        if(firstSend&&!firstSend.replayOverflow&&!firstSend.recoverHistory){
          chatHistory.resetForMaterialized();
          const frames=firstSend.earlyFrames||[];firstSend.earlyFrames=[];
          chatHistory.setReady(true);frames.forEach(handleFrame);chatStream.flushPending();chatHistory.updateHistoryState();
        }else resync(true).catch(function(){});
        loadConversationLineage().catch(function(){});
      }
      return;
    }
    {
      const key=draftId(selectedConversationId);conversationDrafts[key]=input.value;
      conversationFiles[key]=chatUploads.getPendingFiles().slice();
      try{sessionStorage.setItem(draftKey(),input.value);}catch(e){}
    }
    chatUploads.markCancelled();
    selectedConversationId=next;
    setBusy(!!currentRun());
    chatQueue.resetForConversation(true);
    input.value=conversationDrafts[draftId(next)]||'';
    try{input.value=input.value||sessionStorage.getItem(draftKey(next))||'';}catch(e){}
    updateInputHeight(true);
    chatUploads.setPendingFiles((conversationFiles[draftId(next)]||[]).slice());renderPendingFiles();
    chatHistory.resetForConversationSwitch();
    uiGeneration=null;uiRevisions={};uiDeleted={};chatStream.clearPendingFrames();
    Array.from(new Set(Object.values(byMessageId))).forEach(removeEntry);
    byMessageId={};log.replaceChildren();msgCount=0;lastStreamEntry=null;
    updateEmptyState();syncSendState();
    if(!loggedOut){resync(true).catch(function(){});loadConversationLineage().catch(function(){});}
  });
  window.addEventListener('xgent-conversation-materialized',event=>{
    const {conversation_id:cid,adopted}=event.detail;
    conversationDrafts[cid]=adopted?input.value:conversationDrafts.new||'';
    conversationFiles[cid]=adopted?chatUploads.getPendingFiles().slice():conversationFiles.new||[];
    delete conversationDrafts.new;delete conversationFiles.new;
    try{sessionStorage.setItem(draftKey(cid),conversationDrafts[cid]);sessionStorage.removeItem(draftKey(null));}catch{}
  });
  window.addEventListener('xgent-new-conversation',()=>{if(!selectedConversationId&&!loggedOut)resync(true,true).catch(()=>{});});
  window.addEventListener('xgent-conversation-state',function(event){
    const state=event.detail;
    if(state.runs){
      for(const [cid,run] of observedRuns)if(!state.runs[cid]||state.runs[cid].run_id!==run.run_id)observedRuns.delete(cid);
      Object.values(state.runs).forEach(rememberRun);
    }else if(state.running)rememberRun(state.running);
    setBusy(!!currentRun());
    syncSendState();
  });
  window.addEventListener('xgent-conversation-deleted',function(event){
    cancelLocalMessages(event.detail.conversation_id);
    const cid=event.detail.conversation_id;delete conversationDrafts[cid];try{sessionStorage.removeItem(draftKey(cid));}catch{}
    if(cardScrollIntent?.cid===cid)cancelCardFollow();
  });
  window.XGentChat = {
    attachmentChanged: frame=>handleFrame({...frame,type:'attachment_changed'}),
    openCommands:openCommands,logout:logoutAction,
    commandError: function(){
      if(conversationBusy||chatUploads.isUploading())return '当前正在生成或上传，请先停止或等待完成后再执行命令。';
      if(!chatHistory.isReady()||chatStream.getConnState())return '连接或历史同步尚未完成，请稍后再试。';
      if(chatUploads.hasPendingFiles())return '请先发送或移除待上传附件，再执行命令。';
      return '';
    },
    command: function(command) {
      const error=window.XGentChat.commandError();if(error){toast(error,true);return false;}
      input.value=command;syncSendState();send();return true;
    },
    reload: function(){chatHistory.resetToLiveView(false);return resync(false,true);},
    locate: async function(key){
      if(document.body.dataset.page!=='chat')location.hash='/chat';
      const cid=selectedConversationId;
      if(key&&!byMessageId[key]){chatHistory.setAnchor(key);await resync(true,true);}
      const entry=cid===selectedConversationId&&key&&byMessageId[key];
      if(entry){commandSeries.reveal(entry.row);entry.row.classList.add('source-target');entry.row.scrollIntoView({block:'center'});noteScrollAdjustment();setTimeout(()=>entry.row.classList.remove('source-target'),3500);}
    },
    dismissLocation: function(){
      log.querySelectorAll('.source-target,.wb-focus').forEach(row=>row.classList.remove('source-target','wb-focus'));
      // Do not reload the conversation or change drafts/scroll position.
    },
    renderRecord: function(message,target){
      const role=message.role==='user'?'user':message.role==='assistant'?'ai':'sys';
      const entry=makeBubble(role,message.content,null,message.parse_mode,null,message.msg_type,message.timestamp,message.web_display,message.ai_generation,target,message.message_policy);
      if(message.turn_id)entry.row.dataset.turnId=String(message.turn_id);
      if(message.run_id)entry.row.dataset.runId=String(message.run_id);
      if(message.reply_group_id)entry.row.dataset.replyGroupId=String(message.reply_group_id);
      if(message.conversation_id)entry.row.dataset.presentationConversationId=message.conversation_id;
      if(message.media?.length)setInlineMedia(entry,message.media);
      if(message.visual_page){entry.row.classList.add('visual-message');syncVisualPage(entry,message.visual_page,message.id);}
      if(message.visual_pages)syncReplyPages(entry,message.visual_pages,message.id,message.web_display);
      updateCommandCards(entry,message);
      if(message.ask_form)syncAskForm(entry,message.ask_form);
      entry.row.dataset.sourceMessage=message.history_key||'history:'+message.id;
      syncTurnAuthors(target);
      return entry.row;
    },
    bindContent: bindContentClicks,
    previewMedia: previewMedia,
    settings: function(){return loadSettings();},
    commands: function(commands){
      chatSearch.setCommands(commands);
    },
    terminal: function(){document.getElementById("btn-terminal").click();},
    render: function(text,mode,webDisplay){return renderBubbleBody('ai',text,mode,webDisplay);},
    enhance: enhanceBubbleContent
  };
  try { input.value=sessionStorage.getItem(draftKey())||""; updateInputHeight(true); syncSendState(); } catch(e) {}
  chatQueue.restoreNewChatSubmission();
  input.addEventListener("input",function(){try{sessionStorage.setItem(draftKey(),input.value);}catch(e){}});
  window.addEventListener('xgent-auth-expired',function(){
    cancelLocalMessages();
    chatActions.resetForLogout();
    loggedOut=true;chatStream.resetForLogout();chatHistory.resetForLogout();
    chatQueue.resetForLogout();
    observedRuns.clear();finishedRuns.clear();
    document.getElementById('media-preview-dialog')?.close();
    cancelUploads('已退出登录');conversationFiles=Object.create(null);chatUploads.resetForLogout();input.value='';updateInputHeight(true);try { sessionStorage.removeItem(draftKey()); } catch(e) {}
    Array.from(new Set(Object.values(byMessageId))).forEach(removeEntry);
    log.replaceChildren();byMessageId={};uiRevisions={};uiDeleted={};uiGeneration=null;
    hideSuggest();setBusy(false);document.getElementById('terminal-iframe').src='about:blank';
    delete document.getElementById('terminal-iframe').dataset.loaded;
    document.getElementById('terminal-modal').classList.remove('open');
    if(!loginDlg.open)loginDlg.showModal();
  });
  window.dispatchEvent(new CustomEvent("xgent-chat-ready"));
})();
