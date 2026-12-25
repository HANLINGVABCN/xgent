import {mediaKindFromName} from './chat-media.js';

export function createChatUploads(ctx) {
  var input = ctx.input;
  var btnSend = ctx.btnSend;
  var btnAttach = ctx.btnAttach;
  var fileInput = ctx.fileInput;
  var serverUploadInput = ctx.serverUploadInput;
  var pendingFilesEl = ctx.pendingFilesEl;
  var dropOverlay = ctx.dropOverlay;
  var conversationDrafts = ctx.conversationDrafts;
  var getConversationFiles = ctx.getConversationFiles;
  var getConversationId = ctx.getConversationId;
  var getUiGeneration = ctx.getUiGeneration;
  var getStreamEpoch = ctx.getStreamEpoch;
  var getByMessageId = ctx.getByMessageId;
  var isQueueEnabled = ctx.isQueueEnabled;
  var draftId = ctx.draftId;
  var draftKey = ctx.draftKey;
  var api = ctx.api;
  var toast = ctx.toast;
  var triggerHaptic = ctx.triggerHaptic;
  var makeBubble = ctx.makeBubble;
  var setBusy = ctx.setBusy;
  var syncSendState = ctx.syncSendState;
  var previewMedia = ctx.previewMedia;
  var localMessage = ctx.localMessage;
  var setLocalMessageState = ctx.setLocalMessageState;
  var putHistoryFrame = ctx.putHistoryFrame;
  var refreshQueue = ctx.refreshQueue;

  var pendingFiles = [];
  var pendingPreviews = new Map();
  var fileStatuses = new WeakMap();
  var fileModes = new WeakMap();
  var fileBatchKeys = new WeakMap();
  var serverDrafts = Object.create(null);
  var uploadQueue = null;
  var dragCounter = 0;

  function cancelUploads(reason) {
    if (!uploadQueue) return;
    uploadQueue.cancelled = true;
    if (reason && uploadQueue.finish) uploadQueue.finish(reason);
  }

  async function uploadFileChunks(batch, mode, modes, text, key, progress) {
    var pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
    async function control(path, payload){
      var last;
      for(var attempt=0;attempt<4;attempt++){
        var controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);
        try{return await api(path,payload===undefined?{signal:controller.signal}:{method:'POST',body:JSON.stringify(payload),signal:controller.signal});}
        catch(error){last=error;if(error.status===507||error.status&&error.status<500)throw error;}
        finally{clearTimeout(timer);}
        await pause(400*(attempt+1));
      }
      throw new Error('暂时无法确认传输状态，重试会从已接收位置继续：'+last.message);
    }
    var transfer=await control('/api/file-transfers/init',{
      idempotency_key:key,conversation_id:batch.conversation_id,mode:mode,text:text,modes:modes,queue:isQueueEnabled(),generation:batch.generation,
      ...(batch.new_conversation?{new_conversation:batch.new_conversation,group_id:batch.group_id}:{}),
      files:batch.files.map(file=>({filename:file.name,size:file.size}))
    });
    if(transfer.state==='accepted')return {...transfer,duplicate:true};
    var id=transfer.transfer_id,total=batch.files.reduce((sum,file)=>sum+file.size,0);
    var offsets=transfer.offsets.slice();
    function setProgress(extra){
      var received=offsets.reduce((sum,size)=>sum+size,0)+extra;
      progress.textContent=received>=total?'传输完成，正在保存…':'上传 '+Math.min(99,Math.floor(received/total*100))+'%';
    }
    for(var index=0;index<batch.files.length;index++){
      var file=batch.files[index],failures=0;
      while(offsets[index]<file.size){
        if(batch.cancelled)throw new Error('传输已暂停；重试将从已接收位置继续');
        var start=offsets[index],chunk=file.slice(start,start+transfer.chunk_bytes);
        try{
          var result=await new Promise(function(resolve,reject){
            var request=new XMLHttpRequest();
            request.open('POST','/api/file-transfers/chunk/'+id+'?index='+index+'&offset='+start);
            request.withCredentials=true;request.timeout=90000;
            request.setRequestHeader('Content-Type','application/octet-stream');
            request.upload.onprogress=event=>setProgress(event.loaded);
            request.onerror=()=>reject(new Error('分块网络中断'));
            request.ontimeout=()=>reject(new Error('分块响应超时'));
            request.onload=function(){
              var body;try{body=JSON.parse(request.responseText);}catch(error){body={};}
              if(request.status>=200&&request.status<300)resolve(body);
              else{var failure=new Error(body.error||'HTTP '+request.status);failure.status=request.status;reject(failure);}
            };
            request.send(chunk);
          });
          offsets[index]=result.offset;failures=0;setProgress(0);
        }catch(error){
          if(error.status===507||error.status&&error.status<500&&error.status!==409)throw error;
          progress.textContent='正在核对已接收分块…';
          var state=await control('/api/file-transfers/status/'+id);
          offsets=state.offsets;
          if(state.state==='accepted')return state;
          if(offsets[index]>start){failures=0;continue;}
          if(++failures>=4)throw new Error('连接暂时中断，已接收部分保留，重试可继续上传');
          await pause(500*failures);
        }
      }
    }
    progress.textContent='传输完成，正在保存…';
    await control('/api/file-transfers/complete/'+id,{});
    for(;;){
      var status=await control('/api/file-transfers/status/'+id);
      if(status.state==='accepted')return status;
      if(status.state==='failed')throw new Error(status.error||'服务器保存失败；已传数据保留，可重试');
      if(status.state==='receiving')throw new Error('服务已重启，已传数据保留，请重试确认');
      progress.textContent='传输完成，正在保存校验…';
      await pause(800);
    }
  }

  async function sendFiles(text, selected) {
    var cid = getConversationId();
    var queueEnabled = isQueueEnabled();
    var batch = { conversation_id:cid,generation:getUiGeneration(),
      new_conversation:cid?null:window.XGentConversations?.newToken,group_id:window.XGentConversations?.newGroup||'ungrouped',
      files: selected || pendingFiles.slice(), next: 0, cancelled: false, finish: null, awaitingTurn: false };
    uploadQueue = batch;
    if (selected) { pendingFiles=pendingFiles.filter(function(f){return selected.indexOf(f)<0;});renderPendingFiles(); }
    else clearPendingFiles();
    try {
      // Submit a whole selection once; per-file modes preserve attachment/upload intent.
      if (!batch.cancelled) {
        var f = batch.files[0];
        var modes = batch.files.map(file=>fileModes.get(file)||'attachment');
        var mode = modes.every(value=>value==='server_upload') ? 'server_upload' : 'attachment';
        batch.files.forEach(file=>fileStatuses.set(file,'上传中'));
        fileStatuses.set(f,"上传中");
        var caption = text;
        var signature = JSON.stringify([mode,text,modes,batch.generation,batch.new_conversation||batch.conversation_id,batch.files.map(file=>[file.name,file.size,file.lastModified])]);
        var previous = fileBatchKeys.get(f);
        var requestKey = previous?.signature===signature ? previous.key : (crypto.randomUUID?crypto.randomUUID():Date.now()+'-'+Math.random());
        const pending=localMessage('upload:'+requestKey,{cid:batch.conversation_id,token:batch.new_conversation,text,files:batch.files});
        var entry=batch.entry=pending.entry;
        queueEnabled = isQueueEnabled();
        if(!queueEnabled)setBusy(true);
        // HTTP 只确认接收，turn_end 才允许下一份上传进入对话核心。
        batch.awaitingTurn = !queueEnabled;
        batch.rejected = false;
        var turnDone = new Promise(function (resolve) { batch.finish = resolve; });
        var fd = new FormData();
        batch.files.forEach(file=>fd.append('file',file,file.name));
        fd.append("text", caption);
        fd.append('modes',JSON.stringify(modes));
        if(queueEnabled)fd.append('queue','1');
        if(batch.generation!==null)fd.append('generation',String(batch.generation));
        getByMessageId()['upload:'+requestKey]=entry;
        batch.files.forEach(file=>fileBatchKeys.set(file,{signature:signature,key:requestKey}));
        fd.append('idempotency_key',requestKey);
        if(batch.conversation_id)fd.append("conversation_id",batch.conversation_id);
        else if(batch.new_conversation){fd.append('new_conversation',batch.new_conversation);fd.append('group_id',batch.group_id);}
        try {
          var progress=document.createElement('small');progress.className='upload-progress';progress.textContent='正在上传…';
          entry.uploadProgress=progress;entry.bubble.insertBefore(progress,entry.footer||null);
          var body;
          if(batch.files.reduce((sum,file)=>sum+file.size,0)>8*1024*1024){
            body=await uploadFileChunks(batch,mode,modes,caption,requestKey,progress);
          }else{
          var response = await new Promise(function(resolve,reject){
            var request=new XMLHttpRequest();
            request.open('POST',mode==='server_upload'?'/api/server-uploads':'/api/attachments');
            request.withCredentials=true;
            request.timeout=120000;
            request.upload.onprogress=function(event){
              progress.textContent=event.lengthComputable?(event.loaded>=event.total?'传输完成，正在保存…':'上传 '+Math.round(event.loaded/event.total*100)+'%'):'正在上传…';
            };
            request.upload.onload=function(){progress.textContent='传输完成，正在保存…';};
            request.onerror=()=>reject(new Error('网络中断，文件仍保留，可重试本批文件'));
            request.ontimeout=()=>reject(new Error('上传确认超时，文件仍保留，可重试本批文件'));
            request.onload=()=>resolve({ok:request.status>=200&&request.status<300,status:request.status,
              json:async()=>{try{return JSON.parse(request.responseText);}catch(e){throw new Error('暂未收到完整的上传确认，请重试核对');}}});
            request.send(fd);
          });
          body = await response.json();
          if (!response.ok) throw new Error(body.error || (response.status===413?'反向代理拒绝了上传（HTTP 413），请调整代理请求体限制后重试。':response.status===524?'代理等待服务器响应超时（HTTP 524），请先核对历史；不要重复提交已确认文件。':"HTTP " + response.status));
          }
          if(!body||!body.ok&&!body.queued&&!Number.isSafeInteger(body.record_id))throw new Error('暂未收到完整的上传确认，可重试本批文件');
          if(body.queued){
            pending.recoverHistory=Number.isSafeInteger(body.record_id)&&!pending.earlyFrames?.length;
            if(body.conversation_id){pending.cid=body.conversation_id;pending.token=null;}
            if(body.id){pending.queueId=body.id;getByMessageId()['queue:'+body.id]=entry;}
            if(batch.new_conversation){batch.conversation_id=body.conversation_id;batch.generation=body.generation;window.XGentConversations?.materialize(body,batch.new_conversation,batch.group_id);}
            batch.next=batch.files.length;batch.awaitingTurn=false;
            const deferred=body.deferred!==false;
            pending.deferred=deferred;
            progress.textContent=deferred?'已保存到待发队列':'已接收，正在处理';setServerDraft(batch.conversation_id,null);
            progress.remove();entry.uploadProgress=null;
            if(!entry.durable){
              if(!deferred){
                pending.immediateUntil=Date.now()+1500;
                clearTimeout(pending.immediateTimer);
                pending.immediateTimer=setTimeout(async()=>{
                  if(pending.cancelled||pending.entry?.durable||pending.entry?.localMessage!==pending)return;
                  pending.immediateUntil=0;
                  const fresh=await refreshQueue(true);
                  if(pending.cancelled||pending.entry?.durable||pending.entry?.localMessage!==pending)return;
                  const stillQueued=fresh?.conversation_id===pending.cid&&fresh.items?.some(item=>item.id===pending.queueId);
                  if(stillQueued){
                    pending.deferred=true;
                    setLocalMessageState(pending,'queued');
                  }else{
                    setLocalMessageState(pending,'accepted');
                  }
                },1500);
              }else{
                setLocalMessageState(pending,'queued');
              }
            }
            batch.files.forEach(file=>fileBatchKeys.delete(file));
            if(deferred)await refreshQueue(true);
            return;
          }
          batch.awaitingTurn=true;
          progress.textContent='已接收，正在处理';
          progress.remove();entry.uploadProgress=null;
          if(!entry.durable)setLocalMessageState(pending,'accepted');
          if(body.message&&batch.conversation_id===getConversationId())putHistoryFrame(body.message,getStreamEpoch());
          else if(Number.isSafeInteger(body.record_id)&&!entry.durable&&batch.conversation_id===getConversationId()){
            const saved=await api('/api/workbench/history?presentation_ids='+body.record_id+'&conversation_id='+encodeURIComponent(batch.conversation_id));
            if(batch.conversation_id===getConversationId())for(const row of saved.messages||[])putHistoryFrame(row,getStreamEpoch());
          }
          if(body.ok||body.record_id)setServerDraft(batch.conversation_id,null);
          if(body.duplicate){batch.next=batch.files.length;batch.awaitingTurn=false;return;}
        } catch (err) {
          if(pending.entry?.durable){batch.next=batch.files.length;if(isQueueEnabled()){batch.awaitingTurn=false;return;}await turnDone;return;}
          batch.awaitingTurn = false;
          progress?.remove();entry.uploadProgress=null;
          setLocalMessageState(pending,'failed',err.message+'，文件已保留');
          batch.files.forEach(file=>fileStatuses.set(file,'上传失败：'+err.message));
          batch.error = f.name + " 上传失败：" + err.message;
          return;
        }
        if(batch.rejected){fileStatuses.set(f,'未提交：'+batch.error);return;}
        fileStatuses.set(f,"已接收，处理中");
        batch.next = batch.files.length;
        var turnError=await turnDone;
        if(batch.rejected){batch.next=0;fileStatuses.set(f,'未提交：'+batch.error);return;}
        if (turnError) return;
        batch.finish = null;
      }
    } catch(err) {
      batch.awaitingTurn=false;batch.error=err.message;
    } finally {
      var remaining = batch.files.slice(batch.next);
      var currentCid = getConversationId();
      if(batch.conversation_id!==currentCid){
        const key=draftId(batch.conversation_id);
        const convFiles = getConversationFiles();
        convFiles[key]=remaining.concat(convFiles[key]||[]);
        if(batch.next===0)conversationDrafts[key]=text;
        uploadQueue=null;
        return;
      }
      pendingFiles = remaining.concat(pendingFiles);
      if (remaining.length) {
        if (batch.next === 0 && !input.value) input.value = text;
        conversationDrafts[draftId(currentCid)]=input.value;
        try{sessionStorage.setItem(draftKey(),input.value);}catch{}
      }
      uploadQueue = null;
      renderPendingFiles();
      // Disconnecting the upload queue does not finish an accepted server-side turn.
      if (!batch.awaitingTurn&&!isQueueEnabled()) setBusy(false);
      if (batch.error) makeBubble("sys", "⚠️ " + batch.error);
      if (remaining.length) toast("尚未发送的 " + remaining.length + " 个文件已保留在输入区", true);
    }
  }

  function renderPendingFiles() {
    var currentCid = getConversationId();
    var convFiles = getConversationFiles();
    convFiles[draftId(currentCid)]=pendingFiles.slice();
    const retained=new Set([...pendingFiles,...Object.values(convFiles).flat(),...(uploadQueue?.files||[])]);
    pendingPreviews.forEach((value,file)=>{if(!retained.has(file)){URL.revokeObjectURL(value.url);pendingPreviews.delete(file);}});
    pendingFilesEl.innerHTML = "";
    pendingFiles.forEach(function (f, idx) {
      var chip = document.createElement("div");
      chip.className = "pending-file";
      const mode=fileModes.get(f)||'attachment';chip.dataset.mode=mode;
      const mediaKind=f.type.startsWith('image/')?'photo':f.type.startsWith('video/')?'video':mediaKindFromName(f.name);
      if(mediaKind==='photo'||mediaKind==='video'){
        let preview=pendingPreviews.get(f);
        if(!preview){preview={url:URL.createObjectURL(f)};pendingPreviews.set(f,preview);}
        const open=document.createElement('button');open.type='button';open.className='pending-media-preview';open.setAttribute('aria-label','预览 '+f.name);
        open.onclick=()=>previewMedia(preview.url,f.name,mediaKind);
        if(mediaKind==='photo'){const image=document.createElement('img');image.src=preview.url;image.alt=f.name;image.decoding='async';open.append(image);}
        else{
          const video=document.createElement('video');video.src=preview.url;video.preload='metadata';video.muted=true;video.playsInline=true;video.tabIndex=-1;video.setAttribute('aria-hidden','true');
          video.addEventListener('loadedmetadata',()=>{if(video.duration>0)video.currentTime=Math.min(.1,video.duration/2);},{once:true});
          const play=document.createElement('span');play.textContent='▶';open.append(video,play);
        }
        chip.appendChild(open);
      }
      var name = document.createElement("span");
      name.className='pending-file-name';
      name.textContent = (fileModes.get(f)==='server_upload'?'↑ 上传：':'📎 附件：') + f.name;
      var del = document.createElement("button");
      del.className = "pf-del";
      del.type = "button";
      del.textContent = "×";
      del.setAttribute('aria-label','移除 '+f.name);
      del.addEventListener("click", function () {
        pendingFiles.splice(idx, 1);
        renderPendingFiles();
      });
      chip.appendChild(name);
      chip.appendChild(del);
      var fileState=fileStatuses.get(f);
      if(fileState){var note=document.createElement('span');note.textContent=fileState;note.className='wb-upload-status';chip.appendChild(note);}
      if(fileState && fileState.indexOf('上传失败')===0){
        var retry=document.createElement('button');retry.type='button';retry.className='wb-btn';retry.textContent='重试本批文件';
        retry.onclick=function(){if(!uploadQueue&&!btnSend.disabled)sendFiles(input.value);};chip.appendChild(retry);
      }
      pendingFilesEl.appendChild(chip);
    });
    const serverDraft=serverDrafts[currentCid];
    for(const media of serverDraft?.media||[]){
      const chip=document.createElement('div');chip.className='pending-file server-draft-file';chip.dataset.mode=media.ingress_mode||'attachment';
      if(media.download_url&&(media.kind==='photo'||media.kind==='video')){
        const open=document.createElement('button');open.type='button';open.className='pending-media-preview';open.setAttribute('aria-label','预览 '+media.filename);
        open.onclick=()=>previewMedia(media.download_url,media.filename,media.kind);
        const preview=document.createElement(media.kind==='photo'?'img':'video');preview.src=media.download_url;
        if(media.kind==='photo'){preview.alt=media.filename;preview.decoding='async';}
        else{preview.preload='metadata';preview.muted=true;preview.playsInline=true;preview.tabIndex=-1;const play=document.createElement('span');play.textContent='▶';open.append(play);}
        open.append(preview);chip.append(open);
      }
      const name=document.createElement('span');name.className='pending-file-name';name.textContent=(media.ingress_mode==='server_upload'?'↑ 上传：':'📎 附件：')+media.filename;
      const remove=document.createElement('button');remove.type='button';remove.className='pf-del';remove.textContent='×';remove.setAttribute('aria-label','移除 '+media.filename);
      remove.onclick=async()=>{const cid=getConversationId();remove.disabled=true;try{
        const result=await api('/api/workbench/conversations/draft',{method:'POST',body:JSON.stringify({conversation_id:cid,source_record_id:serverDraft.source_record_id,revision:serverDraft.revision,
          keep:serverDraft.media.filter(item=>item.draft_key!==media.draft_key).map(item=>item.draft_key)})});setServerDraft(cid,result.draft);
      }catch(error){toast(error.message,true);}finally{remove.disabled=false;}};
      chip.append(name,remove);pendingFilesEl.append(chip);
    }
    pendingFilesEl.classList.toggle("hidden", pendingFiles.length === 0 && !serverDraft?.media?.length);
    syncSendState();
  }

  function setServerDraft(cid,draft){
    if(!cid)return;
    if(draft?.media?.length)serverDrafts[cid]=draft;else delete serverDrafts[cid];
    if(cid===getConversationId())renderPendingFiles();
  }

  function clearPendingFiles() {
    pendingFiles = [];
    renderPendingFiles();
  }

  function installListeners() {
    window.addEventListener("paste", function (e) {
      if (!e.clipboardData || !e.clipboardData.items) return;
      var items = e.clipboardData.items;
      var caught = false;
      for (var i = 0; i < items.length; i++) {
        if (items[i].type.indexOf("image") !== -1) {
          var file = items[i].getAsFile();
          if (file) {
            pendingFiles.push(file);
            caught = true;
          }
        }
      }
      if (caught) {
        renderPendingFiles();
        toast("已从剪贴板捕获图片截图");
        triggerHaptic();
      }
    });

    window.addEventListener("dragenter", function (e) {
      if (!Array.from(e.dataTransfer?.types || []).includes('Files')) return;
      e.preventDefault();
      dragCounter++;
      dropOverlay.classList.add("active");
    });
    window.addEventListener("dragleave", function (e) {
      if (!dragCounter) return;
      e.preventDefault();
      dragCounter--;
      if (dragCounter <= 0) {
        dragCounter = 0;
        dropOverlay.classList.remove("active");
      }
    });
    window.addEventListener("dragover", function (e) { if(Array.from(e.dataTransfer?.types || []).includes('Files'))e.preventDefault(); });
    window.addEventListener("drop", function (e) {
      if (!Array.from(e.dataTransfer?.types || []).includes('Files')) return;
      e.preventDefault();
      dragCounter = 0;
      dropOverlay.classList.remove("active");
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        for (var i = 0; i < e.dataTransfer.files.length; i++) {
          pendingFiles.push(e.dataTransfer.files[i]);
        }
        renderPendingFiles();
        toast("已添加 " + e.dataTransfer.files.length + " 个待发送文件");
        triggerHaptic();
      }
    });

    window.addEventListener("beforeunload", function (event) {
      if (!uploadQueue) return;
      event.preventDefault();
      event.returnValue = "";
    });

    btnAttach.addEventListener("click", function () { fileInput.click(); });
    document.getElementById('btn-server-upload').addEventListener('click',()=>serverUploadInput.click());
    serverUploadInput.addEventListener('change',function(){
      Array.from(serverUploadInput.files).forEach(file=>{fileModes.set(file,'server_upload');pendingFiles.push(file);});
      serverUploadInput.value='';renderPendingFiles();
    });
    fileInput.addEventListener("change", function () {
      for (var i = 0; i < fileInput.files.length; i++) pendingFiles.push(fileInput.files[i]);
      fileInput.value = "";
      renderPendingFiles();
    });
  }

  return {
    cancelUploads: cancelUploads,
    uploadFileChunks: uploadFileChunks,
    sendFiles: sendFiles,
    renderPendingFiles: renderPendingFiles,
    setServerDraft: setServerDraft,
    clearPendingFiles: clearPendingFiles,
    installListeners: installListeners,
    isUploading: function () { return !!uploadQueue; },
    getUploadQueue: function () { return uploadQueue; },
    getPendingFiles: function () { return pendingFiles; },
    setPendingFiles: function (files) { pendingFiles = files; },
    hasPendingFiles: function () { return pendingFiles.length > 0; },
    getFileMode: function (file) { return fileModes.get(file) || 'attachment'; },
    getServerDraft: function (cid) { return serverDrafts[cid]; },
    hasServerDraftMedia: function (cid) { return !!serverDrafts[cid]?.media?.length; },
    markCancelled: function () { if (uploadQueue) uploadQueue.cancelled = true; },
    onFrameRejected: function (rejectedCid, text) {
      if (uploadQueue && uploadQueue.conversation_id === rejectedCid && uploadQueue.finish) {
        uploadQueue.rejected = true;
        uploadQueue.error = text;
        uploadQueue.awaitingTurn = false;
        uploadQueue.finish(text);
      }
    },
    onOtherConversationTurnDone: function (cid, isError, text) {
      if (uploadQueue?.conversation_id === cid && uploadQueue.finish) {
        uploadQueue.awaitingTurn = false;
        uploadQueue.finish(isError ? text : null);
      }
    },
    onCurrentTurnDone: function (error) {
      var queuedTurn = uploadQueue;
      if (queuedTurn && queuedTurn.finish) {
        queuedTurn.awaitingTurn = false;
        if (error) queuedTurn.error = error;
        queuedTurn.finish(error);
      }
      return queuedTurn;
    },
    resetForLogout: function () {
      cancelUploads('已退出登录');
      clearPendingFiles();
      pendingPreviews.forEach(function (value) { URL.revokeObjectURL(value.url); });
      pendingPreviews.clear();
    }
  };
}
