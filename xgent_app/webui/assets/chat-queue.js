export function createChatQueue(ctx) {
  var input = ctx.input;
  var conversationDrafts = ctx.conversationDrafts;
  var localMessages = ctx.localMessages;
  var getConversationId = ctx.getConversationId;
  var getUiGeneration = ctx.getUiGeneration;
  var isLoggedOut = ctx.isLoggedOut;
  var isHistoryReady = ctx.isHistoryReady;
  var isConversationBusy = ctx.isConversationBusy || function () { return false; };
  var getByMessageId = ctx.getByMessageId;
  var draftKey = ctx.draftKey;
  var scrollAnchor = ctx.scrollAnchor;
  var restoreScrollAnchor = ctx.restoreScrollAnchor;
  var syncLocalMessageVisibility = ctx.syncLocalMessageVisibility;
  var updateSendAvailability = ctx.updateSendAvailability;
  var syncSendState = ctx.syncSendState;
  var updateInputHeight = ctx.updateInputHeight;
  var api = ctx.api;
  var toast = ctx.toast;
  var triggerHaptic = ctx.triggerHaptic;
  var localMessage = ctx.localMessage;
  var setLocalMessageState = ctx.setLocalMessageState;
  var forgetLocalMessage = ctx.forgetLocalMessage;
  var setServerDraft = ctx.setServerDraft;

  var queueEnabled=false,queueState=null,queueController=null,queueVersion=0,queueExpanded=false,queueRefreshPending=false;
  var queueActions=new Map(),recoveredEdits=new Set(),textSubmitting=false,textSubmission=null;

  try{
    JSON.parse(sessionStorage.getItem('xgent_queue_edits')||'[]').forEach(saved=>queueActions.set(saved.item.id,{...saved,busy:false,error:'连接中断，正在核对消息'}));
    recoveredEdits=new Set(JSON.parse(sessionStorage.getItem('xgent_queue_recovered')||'[]'));
  }catch(e){}

  function queueRequestId(){return globalThis.crypto?.randomUUID?.()||('q'+Date.now().toString(36)+Math.random().toString(36).slice(2));}
  function queueReason(reason){return {waiting:'等待安全接入点',stopped:'已停止 · 手动继续',failed:'执行未完成 · 手动继续',restart:'来源进程已退出 · 手动继续',ask:'等待表单提交',ask_cancelled:'表单已取消 · 手动继续',generation:'上下文已改变 · 请取回重发',archived:'对话已归档'}[reason]||'排队中';}

  const IMMEDIATE_GRACE_MS = 1500;

  function isTransientImmediateItem(item, cid) {
    if (!item || item.status !== 'pending') return false;
    var now = Date.now();
    for (const pending of localMessages.values()) {
      if (pending.entry?.durable || pending.cancelled) continue;
      if (pending.cid && pending.cid !== cid) continue;
      var sameItem = (pending.queueId && pending.queueId === item.id) ||
        (item.request_id && (
          (pending.submission?.request_id && item.request_id === pending.submission.request_id) ||
          pending.key === 'send:' + item.request_id ||
          pending.key === 'upload:' + item.request_id
        ));
      if (!sameItem) continue;
      if (pending.deferred === false && now < (pending.immediateUntil || 0)) return true;
      if (pending.deferred === undefined && pending.expectedImmediate && (pending.phase === 'sending' || pending.phase === 'confirming')) return true;
    }
    return false;
  }

  function drawQueue(error){
    var panel=document.getElementById('message-queue');if(!panel)return;
    var selectedConversationId = getConversationId();
    var rawItems=queueState?.conversation_id===selectedConversationId?queueState.items:[];
    var items=(rawItems||[]).filter(item=>!isTransientImmediateItem(item,selectedConversationId));
    var recovering=Array.from(queueActions.values()).filter(p=>['cancel','edit'].includes(p.action)&&p.item?.conversation_id===selectedConversationId&&!items?.some(i=>i.id===p.item.id));
    var anchor=scrollAnchor();
    panel.replaceChildren();panel.hidden=!items?.length&&!error&&!recovering.length;
    for(const pending of localMessages.values())syncLocalMessageVisibility(pending);
    if(panel.hidden)return;
    var head=document.createElement('div');head.className='queue-head';
    var title=document.createElement('strong');title.textContent='待发消息 · '+(items?.length||0)+' 条';head.appendChild(title);
    function button(label,fn){var b=document.createElement('button');b.type='button';b.textContent=label;b.onclick=fn;return b;}
    if(items?.length&&queueState?.paused&&queueState.reason!=='ask')head.appendChild(button('继续发送',()=>changeQueue(null,'resume')));
    if(items?.length>3)head.appendChild(button(queueExpanded?'收起':'展开全部',()=>{queueExpanded=!queueExpanded;drawQueue();}));
    panel.appendChild(head);
    var list=document.createElement('div');list.className='queue-list';
    (queueExpanded?items:items?.slice(0,3)||[]).forEach(item=>{
      var row=document.createElement('div');row.className='queue-item';row.dataset.queueId=item.id;
      var preview=document.createElement('div');preview.className='queue-preview';
      var p=document.createElement('p');p.textContent=item.text;p.title=item.text;
      if(item.files?.length){const files=document.createElement('small');files.className='queue-files';files.textContent='📎 '+item.files.map(file=>file.filename).join(' · ');preview.append(files);}
      var reason=document.createElement('small');reason.textContent=queueReason(item.reason)+' · '+item.origin;
      preview.append(p,reason);row.appendChild(preview);
      var actions=document.createElement('div');actions.className='queue-actions';
      ['cancel','edit'].forEach(action=>{var b=button(action==='cancel'?'❌ 取消':'编辑',()=>changeQueue(item,action));b.disabled=!!queueActions.get(item.id)?.busy;actions.appendChild(b);});
      row.appendChild(actions);list.appendChild(row);
    });panel.appendChild(list);
    recovering.forEach(p=>{
      var row=document.createElement('div');row.className='queue-actions';
      var text=document.createElement('span');text.textContent=p.busy?'正在取回消息…':'尚未确认是否取回，请重试。';row.appendChild(text);
      var retry=button('重试取回',()=>changeQueue(p.item,p.action));retry.disabled=p.busy;row.appendChild(retry);panel.appendChild(row);
    });
    if(error){var note=document.createElement('p');note.className='queue-error';note.textContent=error;panel.append(note,button('刷新队列',()=>refreshQueue(true)));}
    restoreScrollAnchor(anchor);
  }

  async function refreshQueue(force){
    var selectedConversationId = getConversationId();
    if(isLoggedOut()||!selectedConversationId||!isHistoryReady())return;
    if(queueController&&!force){queueRefreshPending=true;return;}
    queueRefreshPending=false;
    queueController?.abort();var controller=queueController=new AbortController(),version=++queueVersion,cid=selectedConversationId;
    try{
      var response=await fetch('/api/queue?conversation_id='+encodeURIComponent(cid),{credentials:'same-origin',signal:controller.signal});
      if(response.status===404){queueEnabled=false;return;}
      var data=await response.json();if(!response.ok)throw new Error(data.error||'读取队列失败');
      if(version!==queueVersion||cid!==getConversationId()||data.conversation_id!==cid)return;
      queueEnabled=true;
      if(force||!queueState||JSON.stringify(queueState)!==JSON.stringify(data)){queueState=data;drawQueue();}
      await reconcileQueueEdits(cid);
      return queueState;
    }catch(e){if(e.name!=='AbortError'&&version===queueVersion)drawQueue(e.message);}
    finally{if(queueController===controller){queueController=null;if(queueRefreshPending)refreshQueue();}updateSendAvailability();}
  }

  async function reconcileQueueEdits(cid){
    for(const [key,p] of Array.from(queueActions)){
      if(p.busy||p.checking||p.item?.conversation_id!==cid||!['edit','cancel'].includes(p.action))continue;
      p.checking=true;
      try{
        const response=await fetch('/api/queue/status?'+new URLSearchParams({conversation_id:cid,id:p.item.id,request_id:p.request_id}),{credentials:'same-origin'});
        if(!response.ok)continue;
        const result=await response.json();
        if(result.state==='recovered'){restoreQueuedDraft(cid,result.item.text,p.request_id);await restoreQueuedFiles(cid,result.item);}
        if(['recovered','settled','already_started','unavailable','waiting'].includes(result.state)){
          queueActions.delete(key);persistQueueEdits();
          if(cid===getConversationId())drawQueue();
        }
      }catch{}finally{p.checking=false;}
    }
  }

  function restoreQueuedDraft(cid,text,key){
    if(recoveredEdits.has(key))return;
    recoveredEdits.add(key);
    var selectedConversationId = getConversationId();
    var draft=cid===selectedConversationId?input.value:conversationDrafts[cid]||'';
    var merged=text+(draft?'\n\n'+draft:'');conversationDrafts[cid]=merged;
    try{sessionStorage.setItem(draftKey(cid),merged);}catch(e){}
    try{sessionStorage.setItem('xgent_queue_recovered',JSON.stringify(Array.from(recoveredEdits).slice(-200)));}catch(e){}
    if(cid===selectedConversationId){input.value=merged;syncSendState();input.dispatchEvent(new Event('input'));input.focus();}
  }

  async function restoreQueuedFiles(cid,item){
    if(!item.files?.length)return;
    const lineage=await api('/api/workbench/conversations/lineage?conversation_id='+encodeURIComponent(cid));
    setServerDraft(cid,lineage.draft);
  }

  async function changeQueue(item,action){
    var selectedConversationId = getConversationId();
    var cid=item?.conversation_id||selectedConversationId,key=item?.id||('resume:'+cid),previous=queueActions.get(key);
    if(previous?.busy)return;
    var pending=previous?.action===action?previous:{action,request_id:queueRequestId(),item};pending.busy=true;queueActions.set(key,pending);persistQueueEdits();drawQueue();
    try{
      var data=await api('/api/queue/'+action,{method:'POST',body:JSON.stringify({conversation_id:cid,id:item?.id,
        generation:item?.generation??queueState.generation,revision:item?.revision??queueState.revision,request_id:pending.request_id})});
      if(action==='edit'||action==='cancel'){restoreQueuedDraft(cid,data.text,pending.request_id);await restoreQueuedFiles(cid,data);}
      if(action==='edit'||action==='cancel')for(const local of localMessages.values())if(local.queueId===item?.id)forgetLocalMessage(local,true);
      queueActions.delete(key);persistQueueEdits();await refreshQueue(true);drawQueue();
    }catch(e){pending.busy=false;pending.error=e.message;if(e.status===409){queueActions.delete(key);persistQueueEdits();await refreshQueue(true);toast(e.message,true);if(cid===getConversationId())drawQueue();}else if(cid===getConversationId())drawQueue(e.message);else toast(e.message,true);}
  }

  function persistQueueEdits(){
    try{sessionStorage.setItem('xgent_queue_edits',JSON.stringify(Array.from(queueActions.values()).filter(p=>['cancel','edit'].includes(p.action)).map(p=>({action:p.action,request_id:p.request_id,item:{id:p.item.id,conversation_id:p.item.conversation_id,generation:p.item.generation,revision:p.item.revision}}))));}catch(e){}
  }

  async function sendQueuedText(text,retrySubmission){
    var cid=getConversationId(),draft=input.value;
    const token=cid?null:window.XGentConversations?.newToken;
    if(token&&!textSubmission){try{const saved=JSON.parse(sessionStorage.getItem('xgent-new-chat-submission')||'null');if(saved?.token===token)textSubmission=saved;}catch{}}
    if(retrySubmission)textSubmission=retrySubmission;
    if(!textSubmission||textSubmission.cid!==cid||textSubmission.token!==token||textSubmission.text!==text){textSubmission={cid,token,text,group_id:window.XGentConversations?.newGroup||'ungrouped',generation:getUiGeneration(),request_id:queueRequestId()};}
    var submission=textSubmission;textSubmitting=true;updateSendAvailability();
    var hasVisibleQueue=!!(queueState?.conversation_id===cid&&((queueState.items?.length||0)>0||queueState.paused));
    const pending=localMessage('send:'+submission.request_id,{cid,token,text,submission,draft,expectedImmediate:!isConversationBusy()&&!hasVisibleQueue});
    setLocalMessageState(pending,'sending');
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);
    pending.controller=controller;
    const slowTimer=setTimeout(()=>setLocalMessageState(pending,'confirming'),1600);
    if(token){try{sessionStorage.setItem('xgent-new-chat-submission',JSON.stringify(submission));}catch{}}
    try{
      var result=await api('/api/chat',{method:'POST',signal:controller.signal,body:JSON.stringify({text,request_id:submission.request_id,
        ...(token?{new_conversation:token,group_id:submission.group_id}:{conversation_id:cid,generation:submission.generation})})});
      if(!result.ok&&!result.queued&&!result.management)throw new Error('暂未收到发送确认');
      clearTimeout(slowTimer);
      pending.management=!!result.management;
      pending.recoverHistory=Number.isSafeInteger(result.record_id)&&!pending.earlyFrames?.length;
      if(result.conversation_id){pending.cid=result.conversation_id;pending.token=null;}
      if(result.queued&&result.id){pending.queueId=result.id;getByMessageId()['queue:'+result.id]=pending.entry;}
      if(token){window.XGentConversations?.materialize(result,token,submission.group_id);cid=result.conversation_id;try{sessionStorage.removeItem('xgent-new-chat-submission');}catch{}}
      if(result.ok||result.queued||result.management)setServerDraft(cid,null);
      const clearDraft=draft.trim()===text||!draft.trim();
      if(clearDraft&&cid===getConversationId()&&input.value===draft){input.value='';updateInputHeight(true);conversationDrafts[cid]='';try{sessionStorage.removeItem(draftKey(cid));}catch(e){}}
      else if(clearDraft&&cid!==getConversationId()&&conversationDrafts[cid]===draft){conversationDrafts[cid]='';try{sessionStorage.removeItem(draftKey(cid));}catch(e){}}
      const deferred=result.deferred!==false;
      pending.deferred=deferred;
      if(result.management)forgetLocalMessage(pending,true);
      else if(!pending.entry?.durable){
        if(result.queued&&!deferred){
          pending.immediateUntil=Date.now()+IMMEDIATE_GRACE_MS;
          clearTimeout(pending.immediateTimer);
          pending.immediateTimer=setTimeout(async()=>{
            if(pending.cancelled||pending.entry?.durable||!localMessages.has(pending.key))return;
            pending.immediateUntil=0;
            await refreshQueue(true);
            if(pending.cancelled||pending.entry?.durable||!localMessages.has(pending.key))return;
            const stillQueued=queueState?.conversation_id===pending.cid&&queueState.items?.some(item=>item.id===pending.queueId);
            if(stillQueued){
              pending.deferred=true;
              setLocalMessageState(pending,'queued');
              drawQueue();
            }else{
              setLocalMessageState(pending,'accepted');
            }
          },IMMEDIATE_GRACE_MS);
        }else{
          setLocalMessageState(pending,result.queued?'queued':'accepted');
        }
      }
      textSubmission=null;
      if(!result.queued||deferred)await refreshQueue(true);
      triggerHaptic();
    }catch(e){
      clearTimeout(slowTimer);
      if(pending.cancelled)return;
      if(pending.entry?.durable){textSubmission=null;return;}
      if(e.status>=400&&e.status<500){textSubmission=null;pending.submission=null;if(token){try{sessionStorage.removeItem('xgent-new-chat-submission');}catch{}}}
      const error=e.name==='AbortError'?'发送确认超时':e instanceof TypeError?'网络连接中断':e.message;
      setLocalMessageState(pending,'failed',error+'，内容已保留');toast(e.message+'；内容已保留，可重试发送。',true);
    }
    finally{clearTimeout(timer);clearTimeout(slowTimer);textSubmitting=false;syncSendState();}
  }

  return {
    queueRequestId: queueRequestId,
    queueReason: queueReason,
    drawQueue: drawQueue,
    refreshQueue: refreshQueue,
    reconcileQueueEdits: reconcileQueueEdits,
    restoreQueuedDraft: restoreQueuedDraft,
    restoreQueuedFiles: restoreQueuedFiles,
    changeQueue: changeQueue,
    persistQueueEdits: persistQueueEdits,
    sendQueuedText: sendQueuedText,
    isEnabled: function () { return queueEnabled; },
    setEnabled: function (value) { queueEnabled = !!value; },
    isSubmitting: function () { return textSubmitting; },
    getState: function () { return queueState; },
    resetForConversation: function (collapse) {
      queueController?.abort();
      queueController = null;
      queueVersion++;
      queueState = null;
      if (collapse) queueExpanded = false;
      drawQueue();
    },
    resetForLogout: function () {
      queueController?.abort();
      queueController = null;
      queueVersion++;
      queueState = null;
      queueEnabled = false;
      queueActions.clear();
      recoveredEdits.clear();
      textSubmission = null;
      drawQueue();
      try {
        sessionStorage.removeItem('xgent_queue_edits');
        sessionStorage.removeItem('xgent_queue_recovered');
      } catch (e) {}
    },
    restoreNewChatSubmission: function () {
      try {
        const saved = JSON.parse(sessionStorage.getItem('xgent-new-chat-submission') || 'null');
        if (saved && saved.token === window.XGentConversations?.newToken) textSubmission = saved;
      } catch {}
    }
  };
}
