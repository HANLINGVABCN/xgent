// Unified execution trace header: live summary while running, borderless inline toggle when expanded/collapsed.
// Supports both pure-command multi-round series AND inline command folding inside mixed prose+command rounds.
const CHEVRON_SVG='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg>';

export function installCommandSeries(log, {conversation, currentRun, captureAnchor, restoreAnchor, restoreAfterLayout, scrollAdjusted}) {
  const controls=new Map(),inlineControls=new Map(),completed=new Set();
  const commandCounts=new WeakMap();
  const memberships=new WeakMap();
  const inlineMemberships=new WeakMap();
  let queued=false,positionQueued=false;
  let pointer=null;
  const touchControls=window.matchMedia('(hover: none) and (pointer: coarse)');
  const measuredRows=new Set();
  const resizeObserver=new ResizeObserver(position);
  resizeObserver.observe(log);
  let preferences={};
  try{preferences=JSON.parse(sessionStorage.getItem('xgent-command-series')||'{}');}catch{}
  const entry=row=>row._chatEntry;
  const owner=row=>(row.dataset.presentationConversationId||conversation()||'global_memory')+':'+
    (row.dataset.replyGroupId||row.dataset.runId||row.dataset.turnId||'legacy');
  const runKey=row=>row.dataset.runId?(row.dataset.presentationConversationId||conversation()||'global_memory')+':'+row.dataset.runId:null;
  const rows=()=>Array.from(log.children).filter(node=>node.classList.contains('msg-row')&&!node.classList.contains('command-result-attached'));
  const commands=row=>{
    const value=entry(row),segments=value?.webDisplay?.segments;
    if(value?.messageType!=='ai_reply'||!Array.isArray(segments))return 0;
    const cached=commandCounts.get(value);if(cached?.display===value.webDisplay)return cached.count;
    let count=0;
    for(const part of segments){
      if(part.footer||part.terminal_notice)continue;
      if(!part.text?.trim())continue;
      if(part.kind==='markdown')return 0;
      if(part.kind!=='html')return 0;
      const parsed=document.createElement('template');parsed.innerHTML=part.text;
      const blocks=parsed.content.querySelectorAll('blockquote[data-protocol]');
      if(!blocks.length)return 0;
      // An HTML segment can contain prose beside a command card. Finding a
      // command is insufficient: only command-only replies may join a series.
      blocks.forEach(block=>block.remove());
      if(parsed.content.textContent.trim()||parsed.content.querySelector('img,video,audio,pre,code,table,button,input,hr'))return 0;
      count+=blocks.length;
    }
    commandCounts.set(value,{display:value.webDisplay,count});return count;
  };
  function save(key,collapsed){
    preferences[key]=collapsed;
    const keys=Object.keys(preferences);for(const old of keys.slice(0,Math.max(0,keys.length-200)))delete preferences[old];
    try{sessionStorage.setItem('xgent-command-series',JSON.stringify(preferences));}catch{}
  }
  function clearMemberClasses(row){
    row.classList.remove('command-series-collapsed','command-series-anchor','command-series-member','command-series-last');
  }
  function clearInlineBlockClasses(block){
    block.classList.remove('inline-command-member','inline-command-collapsed','inline-command-last');
  }
  function setCollapsed(control,collapsed){
    control.collapsed=collapsed;
    control.button.hidden=false;
    if(collapsed)control.close.hidden=true;
    control.button.setAttribute('aria-expanded',String(!collapsed));
    control.button.setAttribute('aria-label',control.label.textContent+(collapsed?'，点击展开':'，点击收起'));
    control.node.classList.toggle('series-open',!collapsed);
    const last=control.members.at(-1);
    for(const row of control.members){
      row.classList.add('command-series-member');
      row.classList.toggle('command-series-anchor',row===control.members[0]);
      row.classList.toggle('command-series-last',row===last);
      row.classList.toggle('command-series-collapsed',collapsed);
    }
    position();
  }
  function setInlineCollapsed(control,collapsed){
    control.collapsed=collapsed;
    control.button.hidden=false;
    if(collapsed)control.close.hidden=true;
    control.button.setAttribute('aria-expanded',String(!collapsed));
    control.button.setAttribute('aria-label',control.label.textContent+(collapsed?'，点击展开':'，点击收起'));
    control.node.classList.toggle('series-open',!collapsed);
    const lastBlock=control.blocks.at(-1);
    for(const block of control.blocks){
      block.classList.add('inline-command-member');
      block.classList.toggle('inline-command-last',block===lastBlock);
      block.classList.toggle('inline-command-collapsed',collapsed);
    }
    for(const row of control.trailing){
      row.classList.toggle('command-series-collapsed',collapsed);
    }
    position();
  }
  function collectInlineGroups(body){
    const groups=[];
    let current=null;
    const isWhitespaceText=node=>node.nodeType===3&&!node.textContent.trim();
    const walk=parent=>{
      for(const child of Array.from(parent.childNodes)){
        if(child.nodeType===1&&child.classList.contains('inline-command-control'))continue;
        if(child.nodeType===1&&child.matches('blockquote[data-protocol]')){
          if(!current||current.parent!==parent){current={parent,blocks:[]};groups.push(current);}
          current.blocks.push(child);
        }else if(isWhitespaceText(child)){
          continue;
        }else{
          current=null;
          if(child.nodeType===1&&child.querySelector('blockquote[data-protocol]'))walk(child);
        }
      }
      current=null;
    };
    walk(body);
    return groups;
  }
  function parseBlockDuration(block){
    const label=block.querySelector('.execution-label')?.textContent||'';
    const match=/·\s*(\d+(?:\.\d+)?)s\b/.exec(label);
    return match?parseFloat(match[1]):null;
  }
  function position(){
    if(positionQueued)return;positionQueued=true;
    requestAnimationFrame(()=>{
      positionQueued=false;
      const viewport=log.getBoundingClientRect();
      const right=viewport.left+log.clientLeft+log.clientWidth;
      const placeClose=(control,bottomEl,leftEl,focusTargets)=>{
        if(control.collapsed||!control.node.isConnected||!log.getClientRects().length){control.close.hidden=true;return;}
        const origin=control.node.getBoundingClientRect().bottom;
        const bottom=bottomEl?.getBoundingClientRect().bottom??origin;
        const left=leftEl?.getBoundingClientRect().left??viewport.left;
        const top=Math.max(origin,viewport.top+6),end=Math.min(bottom,viewport.bottom-6);
        const hovered=pointer&&pointer.x>=left&&pointer.x<=right&&pointer.y>=top&&pointer.y<=end;
        const focused=document.activeElement?.matches(':focus-visible')&&
          (document.activeElement===control.close||focusTargets.some(el=>el?.contains(document.activeElement)));
        if(end-top<24||!touchControls.matches&&!hovered&&!focused){control.close.hidden=true;return;}
        control.close.hidden=false;
        const width=control.close.offsetWidth,height=control.close.offsetHeight;
        control.close.style.left=Math.max(viewport.left+4,right-width-8)+'px';
        control.close.style.top=Math.round(top+(end-top-height)/2)+'px';
      };
      for(const control of controls.values()){
        placeClose(control,control.members.at(-1),entry(control.members[0])?.bubble,control.members);
      }
      for(const control of inlineControls.values()){
        placeClose(control,control.blocks.at(-1),control.blocks[0],control.blocks);
      }
    });
  }
  log.addEventListener('scroll',position,{passive:true});window.addEventListener('resize',position);
  document.addEventListener('pointermove',event=>{if(event.pointerType!=='touch'){pointer={x:event.clientX,y:event.clientY};position();}},{passive:true});
  document.addEventListener('pointerout',event=>{if(!event.relatedTarget){pointer=null;position();}},{passive:true});
  document.addEventListener('focusin',position);document.addEventListener('focusout',position);
  window.addEventListener('blur',()=>{pointer=null;position();});
  window.addEventListener('xgent-conversation-changed',()=>{pointer=null;position();});
  touchControls.addEventListener('change',position);
  function stopNotices(messages){
    const byRun=new Map();
    for(const row of messages){
      row.classList.remove('duplicate-stop-notice');
      row.querySelectorAll('.stop-notice').forEach(node=>node.hidden=false);
      const info=entry(row)?.webDisplay?.terminal_notice;
      if(info?.state!=='stopped')continue;
      if(!row.dataset.runId&&!row.dataset.replyGroupId)continue;
      const key=(row.dataset.presentationConversationId||conversation())+':'+(row.dataset.runId||row.dataset.replyGroupId);
      if(!byRun.has(key))byRun.set(key,[]);byRun.get(key).push(row);
    }
    for(const group of byRun.values()){
      const canonical=group.filter(row=>entry(row).webDisplay.terminal_notice.only).at(-1)||group[0];
      for(const row of group){
        if(row===canonical)continue;
        if(entry(row).webDisplay.terminal_notice.only)row.classList.add('duplicate-stop-notice');
        else row.querySelectorAll('.stop-notice').forEach(node=>node.hidden=true);
      }
    }
  }
  function createTriggerDom(extraClass){
    const node=document.createElement('div');node.className='command-series-control'+(extraClass?' '+extraClass:'');
    const button=document.createElement('button');button.type='button';button.className='command-series-toggle'+(extraClass?' inline-command-toggle':'');
    const dot=document.createElement('span');dot.className='command-series-dot';dot.setAttribute('aria-hidden','true');
    const label=document.createElement('em');
    const chevron=document.createElement('span');chevron.className='command-series-chevron';chevron.setAttribute('aria-hidden','true');chevron.innerHTML=CHEVRON_SVG;
    button.append(dot,label,chevron);
    const close=document.createElement('button');close.type='button';close.className='command-series-close';close.textContent='收起';
    close.hidden=true;close.title='收起这段命令';close.setAttribute('aria-label','收起这段命令');
    node.append(button);document.body.append(close);
    return {node,button,label,close};
  }
  function repaint(){
    queued=false;
    const anchor=captureAnchor?.();
    for(const control of controls.values())for(const row of control.members)memberships.delete(row);
    for(const control of inlineControls.values()){
      inlineMemberships.delete(control.row);
      for(const row of control.trailing)inlineMemberships.delete(row);
    }
    const messages=rows();stopNotices(messages);
    const ended=new Set(completed),waiting=new Set(),summaries=new Map();
    for(const row of messages){
      const value=entry(row),key=owner(row);
      if(value?.replyComplete===true&&value?.loadedFromHistory){
        ended.add(key);completed.add(key);
        if(runKey(row))completed.add(runKey(row));
      }
      if(completed.has(runKey(row)))ended.add(key);
      if(value?.askState?.snapshot?.status==='pending'){waiting.add(key);if(runKey(row))waiting.add(runKey(row));}
      if(value?.executionSummary)summaries.set(key,value.executionSummary.items||[]);
    }
    while(completed.size>1000)completed.delete(completed.values().next().value);
    const sequences=[];let sequence=null;
    const mixedRows=[];
    function finish(){if(sequence&&sequence.replies.length>=1)sequences.push(sequence);sequence=null;}
    for(let i=0;i<messages.length;i++){
      const row=messages[i];
      if(row.classList.contains('presentation-hidden'))continue;
      const value=entry(row),key=owner(row),count=commands(row);
      const boundary=value?.askState||value?.ui||value?.messageType==='ui_message'||value?.messagePolicy?.purpose==='menu'||
        value?.messageType==='runtime_error'||row.querySelector('.has-media')||
        value?.webDisplay?.terminal_notice?.only||row.classList.contains('user');
      if(boundary){finish();continue;}
      if(count){
        if(sequence&&sequence.owner!==key)finish();
        if(!sequence)sequence={owner:key,members:[],replies:[],count:0};
        sequence.members.push(row);sequence.replies.push(row);sequence.count+=count;
      }else if(sequence&&(row.classList.contains('cmd')||row.classList.contains('sys')||row.classList.contains('token'))&&
          (key===sequence.owner||!row.dataset.replyGroupId&&!row.dataset.runId)){
        sequence.members.push(row);
      }else{
        finish();
        if(value?.messageType==='ai_reply'&&value.body){
          const inlineGroups=collectInlineGroups(value.body);
          if(inlineGroups.length){
            const trailing=[];
            let j=i+1;
            while(j<messages.length){
              const next=messages[j];
              if(next.classList.contains('presentation-hidden')){j++;continue;}
              const nv=entry(next),nk=owner(next);
              const nextBoundary=nv?.askState||nv?.ui||nv?.messageType==='ui_message'||nv?.messageType==='runtime_error'||
                next.querySelector('.has-media')||nv?.webDisplay?.terminal_notice?.only||next.classList.contains('user');
              if(nextBoundary)break;
              if((next.classList.contains('cmd')||next.classList.contains('agent-round-message'))&&
                  (nk===key||!next.dataset.replyGroupId&&!next.dataset.runId)){
                trailing.push(next);j++;
              }else break;
            }
            mixedRows.push({row,owner:key,groups:inlineGroups,trailing});
          }
        }
      }
    }
    finish();
    const running=currentRun();
    const retained=new Set();
    for(const group of sequences){
      const isWaiting=waiting.has(group.owner)||group.members.some(row=>waiting.has(runKey(row)));
      const isCurrent=!!(running&&group.members.some(row=>row.dataset.runId===running.run_id));
      const isDone=ended.has(group.owner)&&!isWaiting&&
        !(isCurrent&&!completed.has((running.conversation_id||conversation()||'global_memory')+':'+running.run_id));
      const isLive=!isDone&&!isWaiting&&(isCurrent||!entry(group.replies[0])?.loadedFromHistory);
      if(!isLive&&!isDone)continue;
      const first=group.replies[0];
      const key=group.owner+':'+(first.dataset.recordId||first.dataset.runId||first.dataset.turnId||group.replies.indexOf(first));
      let control=controls.get(key);
      if(!control){
        const overlap=Array.from(controls.values()).find(value=>value.owner===group.owner&&
          !retained.has(value.key)&&value.members.some(row=>group.members.includes(row)));
        if(overlap){
          controls.delete(overlap.key);control=overlap;control.key=key;controls.set(key,control);
          if(overlap.key in preferences)save(key,control.collapsed);
        }
      }
      retained.add(key);
      if(!control){
        const dom=createTriggerDom('');
        const hasPref=Object.prototype.hasOwnProperty.call(preferences,key);
        const initialCollapsed=isLive?(hasPref?preferences[key]===true:false):(hasPref?preferences[key]!==false:true);
        control={...dom,key,owner:group.owner,members:[],collapsed:initialCollapsed,wasLive:isLive};
        controls.set(key,control);
        dom.button.onclick=()=>{
          const nextCollapsed=!control.collapsed;
          const top=control.node.getBoundingClientRect().top,viewport=log.getBoundingClientRect();
          save(control.key,nextCollapsed);setCollapsed(control,nextCollapsed);
          if(top>=viewport.top&&top<=viewport.bottom){
            const snap={row:control.node,top};
            restoreAnchor?.(snap);
            restoreAfterLayout?.(snap);
          }else{control.node.scrollIntoView({block:'nearest'});scrollAdjusted?.();}
        };
        dom.close.onclick=()=>{
          const top=control.node.getBoundingClientRect().top,viewport=log.getBoundingClientRect();
          save(control.key,true);setCollapsed(control,true);
          if(top>=viewport.top&&top<=viewport.bottom)restoreAnchor?.({row:control.node,top});
          else{control.node.scrollIntoView({block:'nearest'});scrollAdjusted?.();}
          control.button.focus({preventScroll:true});
        };
      }else if(control.wasLive&&!isLive){
        control.wasLive=false;
        if(!Object.prototype.hasOwnProperty.call(preferences,control.key))control.collapsed=true;
      }else if(isLive){
        control.wasLive=true;
      }
      for(const old of control.members)if(!group.members.includes(old))clearMemberClasses(old);
      control.members=group.members;
      for(const row of control.members)memberships.set(row,control);
      const bubble=entry(first).bubble,head=entry(first).head;
      const before=head?head.nextSibling:bubble.firstChild;
      if(before!==control.node)bubble.insertBefore(control.node,before);
      const ids=new Set(group.replies.map(row=>String(row.dataset.recordId)));
      const summary=summaries.get(group.owner);
      const operations=summary?.filter(item=>ids.has(String(item.reply_record_id)));
      const fallback=group.replies.flatMap(row=>entry(row)?.executionMetrics?.operations||[]);
      const unique=new Map((operations||fallback).map(item=>[item.sequence,item]));
      const count=summary?unique.size:unique.size||group.count;
      const response=group.replies.map(row=>entry(row)?.executionMetrics?.response_seconds);
      const times=[...response,...Array.from(unique.values(),item=>item.elapsed_seconds)];
      const knownTimes=times.filter(value=>typeof value==='number'&&Number.isFinite(value)&&value>=0);
      const allKnown=times.length>0&&knownTimes.length===times.length;
      const duration=allKnown?knownTimes.reduce((a,b)=>a+b,0):null;
      const partialDuration=knownTimes.length?knownTimes.reduce((a,b)=>a+b,0):null;
      control.node.classList.toggle('is-live',isLive);
      if(isLive){
        const liveTime=partialDuration!=null&&partialDuration>0?(' · '+(partialDuration<10?partialDuration.toFixed(1):Math.round(partialDuration))+'s'):'';
        control.label.textContent='正在执行 · '+group.replies.length+' 轮，'+count+' 个操作'+liveTime;
      }else{
        const time=duration==null?'总耗时未记录':'总耗时约 '+(duration<10?duration.toFixed(1):Math.round(duration))+' 秒';
        control.label.textContent='共执行 '+group.replies.length+' 轮，'+count+' 个操作 · '+time;
      }
      setCollapsed(control,control.collapsed);
    }
    for(const [key,control] of controls)if(!retained.has(key)){
      control.members.forEach(clearMemberClasses);
      control.node.remove();control.close.remove();controls.delete(key);
    }

    // Inline command folding for mixed prose + command rounds (prose stays visible, only commands fold)
    const retainedInline=new Set();
    for(const mixed of mixedRows){
      const row=mixed.row;
      const isWaiting=waiting.has(mixed.owner)||waiting.has(runKey(row));
      const isCurrent=!!(running&&row.dataset.runId===running.run_id);
      const isDone=(ended.has(mixed.owner)||!!entry(row)?.loadedFromHistory)&&!isWaiting&&
        !(isCurrent&&!completed.has((running.conversation_id||conversation()||'global_memory')+':'+running.run_id));
      const hasRunningBlock=mixed.groups.some(g=>g.blocks.some(b=>b.dataset.state==='running'||b.dataset.state==='generating'));
      const isLive=!isDone&&!isWaiting&&(isCurrent||!entry(row)?.loadedFromHistory||hasRunningBlock);
      if(!isLive&&!isDone)continue;
      const rowKey=mixed.owner+':inline:'+(row.dataset.recordId||row.dataset.runId||row.dataset.turnId||'0');
      row.classList.add('has-inline-command-fold');
      mixed.groups.forEach((grp,idx)=>{
        const key=rowKey+':'+idx;
        const trailing=idx===mixed.groups.length-1?mixed.trailing:[];
        retainedInline.add(key);
        let control=inlineControls.get(key);
        if(!control){
          const dom=createTriggerDom('inline-command-control');
          const hasPref=Object.prototype.hasOwnProperty.call(preferences,key);
          const initialCollapsed=isLive?(hasPref?preferences[key]===true:false):(hasPref?preferences[key]!==false:true);
          control={...dom,key,row,blocks:[],trailing:[],collapsed:initialCollapsed,wasLive:isLive};
          inlineControls.set(key,control);
          dom.button.onclick=()=>{
            const nextCollapsed=!control.collapsed;
            const top=control.node.getBoundingClientRect().top,viewport=log.getBoundingClientRect();
            save(control.key,nextCollapsed);setInlineCollapsed(control,nextCollapsed);
            if(top>=viewport.top&&top<=viewport.bottom){
              const snap={row:control.node,top};
              restoreAnchor?.(snap);
              restoreAfterLayout?.(snap);
            }else{control.node.scrollIntoView({block:'nearest'});scrollAdjusted?.();}
          };
          dom.close.onclick=()=>{
            const top=control.node.getBoundingClientRect().top,viewport=log.getBoundingClientRect();
            save(control.key,true);setInlineCollapsed(control,true);
            if(top>=viewport.top&&top<=viewport.bottom)restoreAnchor?.({row:control.node,top});
            else{control.node.scrollIntoView({block:'nearest'});scrollAdjusted?.();}
            control.button.focus({preventScroll:true});
          };
        }else if(control.wasLive&&!isLive){
          control.wasLive=false;
          if(!Object.prototype.hasOwnProperty.call(preferences,control.key))control.collapsed=true;
        }else if(isLive){
          control.wasLive=true;
        }
        for(const old of control.blocks)if(!grp.blocks.includes(old))clearInlineBlockClasses(old);
        for(const old of control.trailing)if(!trailing.includes(old))old.classList.remove('command-series-collapsed');
        control.row=row;control.blocks=grp.blocks;control.trailing=trailing;
        if(!inlineMemberships.has(row))inlineMemberships.set(row,[]);
        inlineMemberships.get(row).push(control);
        for(const t of trailing){
          if(!inlineMemberships.has(t))inlineMemberships.set(t,[]);
          inlineMemberships.get(t).push(control);
        }
        const firstBlock=grp.blocks[0];
        if(firstBlock.previousSibling!==control.node)grp.parent.insertBefore(control.node,firstBlock);
        const blockTimes=grp.blocks.map(parseBlockDuration).filter(v=>typeof v==='number'&&Number.isFinite(v)&&v>=0);
        const opDuration=blockTimes.length?blockTimes.reduce((a,b)=>a+b,0):null;
        const count=grp.blocks.length;
        control.node.classList.toggle('is-live',isLive);
        if(isLive){
          const liveTime=opDuration!=null&&opDuration>0?(' · '+(opDuration<10?opDuration.toFixed(1):Math.round(opDuration))+'s'):'';
          control.label.textContent='正在执行 · '+count+' 个操作'+liveTime;
        }else{
          const timeText=opDuration!=null&&opDuration>=0.05?(' · '+(opDuration<10?opDuration.toFixed(1)+'s':'约 '+Math.round(opDuration)+' 秒')):'';
          control.label.textContent='已执行 '+count+' 个操作'+timeText;
        }
        setInlineCollapsed(control,control.collapsed);
      });
    }
    for(const [key,control] of inlineControls)if(!retainedInline.has(key)){
      control.blocks.forEach(clearInlineBlockClasses);
      control.trailing.forEach(r=>r.classList.remove('command-series-collapsed'));
      control.row?.classList.remove('has-inline-command-fold');
      control.node.remove();control.close.remove();inlineControls.delete(key);
    }

    const members=new Set([
      ...Array.from(controls.values()).flatMap(control=>control.members),
      ...Array.from(inlineControls.values()).map(control=>control.row).filter(Boolean),
    ]);
    for(const row of measuredRows)if(!members.has(row)){resizeObserver.unobserve(row);measuredRows.delete(row);}
    for(const row of members)if(!measuredRows.has(row)){resizeObserver.observe(row);measuredRows.add(row);}
    position();
    restoreAnchor?.(anchor);
  }
  function changed(){if(!queued){queued=true;queueMicrotask(()=>{if(queued)repaint();});}}
  function finished(frame){
    if(frame.reply_complete===true||frame.type==='turn_error'&&!frame.interaction_id){
      const prefix=(frame.conversation_id||conversation()||'global_memory')+':';
      if(frame.reply_group_id)completed.add(prefix+frame.reply_group_id);
      if(frame.run_id)completed.add(prefix+frame.run_id);
      if(completed.size>1000)completed.delete(completed.values().next().value);
    }
    changed();
  }
  new MutationObserver(changed).observe(log,{childList:true});
  return {changed,finished,flush:()=>{if(queued)repaint();},
    reveal:row=>{
      if(queued)repaint();
      const control=memberships.get(row);
      if(control?.collapsed){save(control.key,false);setCollapsed(control,false);}
      const inlines=inlineMemberships.get(row);
      if(inlines)for(const ic of inlines)if(ic.collapsed){save(ic.key,false);setInlineCollapsed(ic,false);}
    },
    members:row=>{
      const m=memberships.get(row)?.members;
      if(m)return m.filter(member=>member.parentNode===log);
      const inlines=inlineMemberships.get(row);
      if(inlines?.length){
        const set=new Set([inlines[0].row,...inlines.flatMap(ic=>ic.trailing)]);
        return Array.from(set).filter(member=>member.parentNode===log);
      }
      return [row].filter(member=>member.parentNode===log);
    },
    focused:row=>{
      const c=memberships.get(row);
      if(c&&(c.close===document.activeElement||c.button===document.activeElement))return true;
      const inlines=inlineMemberships.get(row);
      return !!(inlines&&inlines.some(ic=>ic.close===document.activeElement||ic.button===document.activeElement));
    }};
}
