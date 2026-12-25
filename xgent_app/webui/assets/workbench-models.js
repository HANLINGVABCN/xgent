/* V3 High-density Provider / Skill / MCP views (sub-tabs lifted into unified Category Header). */
import {el,button,message,empty,field,select,check,formData,wb,download,query,tag,inlineState} from './components.js';
import {toolbar,actions} from './ui.js';

function currentModelBadge(label,model,target){
  if(!model)return null;
  return el('span',{class:'wb-current-model','data-current-model':target},
    el('span',{class:'wb-tag good'},label),el('span',{class:'wb-current-model-name',title:model},model));
}
function currentProviderModels(boot,name){
  const chat=boot.settings.values.chat_model;
  const current=chat?.startsWith(name+'|')?currentModelBadge('对话',chat.slice(name.length+1),'chat'):null;
  const media=boot.media_model?.provider===name?currentModelBadge('媒体',boot.media_model.model,'media'):null;
  return current||media?el('span',{class:'wb-current-models'},current,media):null;
}
function formatProviderTestSummary(res){
  const parts=[`连接正常`,res.model,`${res.elapsed_ms} ms`];
  const u=res.usage||{};
  if(res.has_usage){
    const tok=[];
    if(u.input_tokens!=null)tok.push(`↑${u.input_tokens}`);
    if(u.output_tokens!=null)tok.push(`↓${u.output_tokens}`);
    if(u.cached_tokens)tok.push(`缓存 ${u.cached_tokens}`);
    if(u.reasoning_tokens)tok.push(`思考 ${u.reasoning_tokens}`);
    if(tok.length)parts.push(tok.join(' '));
  }else{
    parts.push('未返回 Token 统计');
  }
  if(res.reply_preview)parts.push(`回复：${res.reply_preview}`);
  return parts.join(' · ');
}
function uniqueCloneName(baseName,existingNames){
  const taken=new Set(existingNames||[]);
  let candidate=`${baseName}-copy`,idx=2;
  while(taken.has(candidate)){candidate=`${baseName}-copy-${idx++}`;}
  return candidate;
}

export function createViews(context) {
  const {state,filter,render,showError,detail,closeDetail,confirmAction,dialog,closeDialog,submit,dirtyForm,errorOr,refreshBootstrap,chatControls,localFilters,managementModule}=context;

  async function modelPage(read){
    const mode=(['skills','mcp','prompts','tools','memories'].includes(state.tab))?state.tab:(filter('mode')||'providers');
    const page=el('div',{class:'wb-models-page','data-models-mode':mode});
    if(mode==='skills'){
      const [{knowledgePage}, data]=await Promise.all([managementModule('knowledge'), read('skills')]);
      await knowledgePage(page,data,'skills',{state,filter,localFilters,render,detail,closeDetail,confirmAction,dialog,closeDialog,submit,dirtyForm,refreshBootstrap,toolbar});
      return page;
    }
    if(mode==='memories'){
      const q=String(filter('memoryQuery')||'').trim();
      const scope=String(filter('memoryScope')||'').trim();
      const suffix=(q||scope)?query({q,scope}):'';
      const [{knowledgePage}, data]=await Promise.all([managementModule('knowledge'), read('memories'+suffix)]);
      await knowledgePage(page,data,'memories',{state,filter,localFilters,render,detail,closeDetail,confirmAction,dialog,closeDialog,submit,dirtyForm,refreshBootstrap,toolbar});
      return page;
    }
    if(mode==='mcp'){
      const [mcpMod, data]=await Promise.all([managementModule('workbench-mcp'), read('mcp')]);
      const mcpCtx={state,filter,render,detail,closeDetail,confirmAction,dialog,closeDialog,submit,dirtyForm,showError,errorOr,localFilters};
      return mcpMod.mcpSection(page,data,mcpCtx);
    }
    if(mode==='prompts'){
      const [promptsMod, data]=await Promise.all([managementModule('workbench-prompts'), read('prompts')]);
      const promptsCtx={state,filter,localFilters,render,confirmAction,showError,errorOr,toolbar};
      return promptsMod.promptsSection(page,data,promptsCtx);
    }
    if(mode==='tools'){
      const [toolsMod, data]=await Promise.all([managementModule('workbench-tools'), read('tools')]);
      const toolsCtx={state,filter,localFilters,render,confirmAction,showError,errorOr,toolbar};
      return toolsMod.toolsSection(page,data,toolsCtx);
    }

    const bootReady=state.boot&&Date.now()-state.bootUpdatedAt<60000;
    const [boot,data]=await Promise.all([bootReady?Promise.resolve(read.cached('bootstrap',state.boot)):read('bootstrap'),read('providers')]);
    if(!bootReady){state.boot=boot;state.bootUpdatedAt=Date.now();}
    chatControls();
    state.providerFormats=data.formats;

    const providerSearch=el('input',{type:'search','aria-label':'搜索提供商或模型',placeholder:'搜索提供商名称、地址或模型…'});
    providerSearch.value=filter('providerQuery')||'';
    const providerCounts=el('span',{class:'wb-note',role:'status'});
    page.append(toolbar(providerSearch,providerCounts,el('div',{class:'wb-toolbar-actions'},button('导入 / 导出',importExport),button('添加提供商',()=>providerForm(null),'primary'))));

    /* Compact high-density provider list rows (replaces bulky old card wall) */
    const list=el('div',{class:'v3-sheet v3-provider-rows wb-provider-list'});
    const existingNames=data.items.map(item=>item.name);
    for(const p of data.items){
      const currentBadges=currentProviderModels(state.boot,p.name);
      const current=state.boot.settings.values.chat_model?.split('|');
      const choices=el('select',{'aria-label':p.name+' 模型',class:'v3-provider-select'},p.models.map(m=>el('option',{value:m,selected:current?.[0]===p.name&&current?.[1]===m},m)));
      const row=el('article',{class:'v3-provider-row'});
      const testOut=el('div',{class:'v3-provider-test-result','aria-live':'polite'});
      const testBtn=button('测试',async()=>{
        if(!choices.value)return;
        testBtn.disabled=true;testBtn.textContent='测试中…';testOut.replaceChildren();
        try{
          const res=await wb('providers/test',{data:{name:p.name,model:choices.value}});
          testOut.replaceChildren(message(formatProviderTestSummary(res),'success'));
        }catch(e){showError(testOut,e);}
        finally{testBtn.disabled=!p.models.length;testBtn.textContent='测试';}
      });
      testBtn.title='向当前选中模型发送极短真实对话测试连通性与耗时';
      if(!p.models.length)testBtn.disabled=true;
      row.append(
        el('div',{class:'v3-provider-main'},
          el('div',{class:'v3-provider-title-line'},
            el('span',{class:'v3-status-dot'+(p.has_key?' is-ok':''),title:p.has_key?'已配置密钥':'未配置密钥'}),
            el('strong',{class:'v3-provider-name'},p.name),
            tag(p.api_format),
            el('span',{class:'wb-provider-count'},`${p.models.length} 模型`),
            currentBadges
          ),
          el('p',{class:'wb-provider-url',title:p.base_url},p.base_url)
        ),
        el('div',{class:'v3-provider-ops'},
          choices,
          testBtn,
          button('用于对话',errorOr(row,async()=>{await wb('providers/select',{data:{target:'chat',provider:p.name,model:choices.value}});await refreshBootstrap();inlineState(row,'已设为对话模型');render();})),
          button('用于媒体',errorOr(row,async()=>{await wb('providers/select',{data:{target:'media',provider:p.name,model:choices.value}});await refreshBootstrap();inlineState(row,'已设为媒体模型');render();})),
          button('复制',()=>providerForm(null,p,existingNames)),
          button('编辑',()=>providerForm(p)),
          button('删除',()=>confirmAction('删除提供商','删除后，依赖此提供商的默认模型需要重新选择。',()=>wb('providers/delete',{data:{name:p.name,confirm:true}})),'danger')
        ),
        testOut
      );
      row.dataset.providerSearch=[p.name,p.base_url,...p.models].join(' ').toLowerCase();
      if(!p.models.length)row.querySelectorAll('button').forEach(b=>{if(b.textContent.startsWith('用于'))b.disabled=true;});
      list.append(row);
    }

    const filterProviders=(save=true)=>{
      if(save)localFilters({providerQuery:providerSearch.value});
      let count=0;
      for(const row of list.children){
        row.hidden=!row.dataset.providerSearch.includes(providerSearch.value.trim().toLowerCase());
        if(!row.hidden)count++;
      }
      providerCounts.textContent=count+' / '+data.items.length+' 个提供商';
    };
    providerSearch.oninput=()=>filterProviders();
    filterProviders(false);
    page.append(data.items.length?list:empty('连接第一个模型','填写兼容接口地址和密钥后，就可以开始对话。密钥仅写入服务器，不会回传明文。',button('添加提供商',()=>providerForm(null),'primary')));

    /* ===== 多模型角色分流与故障自动切换备用链（全部默认关闭，手动掌控） ===== */
    if(data.items.length){
      const vals=state.boot?.settings?.values||{};
      const allOpts=(state.boot?.settings?.options?.chat_model||[]);
      const roleOpts=[{value:'',label:'跟随主对话模型'},...allOpts];
      const currentRoutes=vals.model_routes&&typeof vals.model_routes==='object'?vals.model_routes:{};
      const routeVal=r=>currentRoutes[r]?.provider&&currentRoutes[r]?.model?`${currentRoutes[r].provider}|${currentRoutes[r].model}`:'';
      let fallbackList=Array.isArray(vals.model_fallbacks)?vals.model_fallbacks.filter(x=>x?.provider&&x?.model).map(x=>({provider:x.provider,model:x.model})):[];

      const routeForm=el('form',{class:'v3-section wb-model-routing-section'});
      const fbToggle=check('故障自动切换备用模型','model_auto_fallback_enabled',Boolean(vals.model_auto_fallback_enabled));
      const roleToggle=check('按任务角色分流模型','model_role_routing_enabled',Boolean(vals.model_role_routing_enabled));
      const fbPicker=el('select',{'aria-label':'选择备用模型'},allOpts.map(o=>el('option',{value:o.value},o.label)));
      const fbListHost=el('div',{class:'wb-fallback-list'});
      const routeFeedback=el('div',{'aria-live':'polite'});

      const renderFallbackList=()=>{
        fbListHost.replaceChildren();
        if(!fallbackList.length){
          fbListHost.append(el('p',{class:'wb-note'},'尚未添加备用模型。未开启上方开关时，绝不会自动切换任何模型。'));
          return;
        }
        fallbackList.forEach((item,idx)=>{
          const up=button('↑',()=>{if(idx>0){[fallbackList[idx-1],fallbackList[idx]]=[fallbackList[idx],fallbackList[idx-1]];renderFallbackList();}});
          const down=button('↓',()=>{if(idx<fallbackList.length-1){[fallbackList[idx+1],fallbackList[idx]]=[fallbackList[idx],fallbackList[idx+1]];renderFallbackList();}});
          const del=button('移除',()=>{fallbackList.splice(idx,1);renderFallbackList();},'danger');
          up.disabled=idx===0;down.disabled=idx===fallbackList.length-1;
          fbListHost.append(el('div',{class:'v3-row'},
            el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},`${idx+1}. ${item.provider} / ${item.model}`)),
            el('div',{class:'v3-row-ctl is-auto'},actions(up,down,del))));
        });
      };
      const addFallbackBtn=button('加入备用链',()=>{
        const raw=fbPicker.value;if(!raw||!raw.includes('|'))return;
        const [p,m]=raw.split('|');
        if(!fallbackList.some(x=>x.provider===p&&x.model===m)){fallbackList.push({provider:p,model:m});renderFallbackList();}
      });
      renderFallbackList();

      const selCompression=select('上下文压缩模型','route_compression',roleOpts,routeVal('compression'));
      const selSubagent=select('子代理 / 后台任务模型','route_subagent',roleOpts,routeVal('subagent'));
      const selFast=select('轻量辅助 / 自动提炼记忆模型','route_fast',roleOpts,routeVal('fast'));

      const fbBodyRow=el('div',{class:'v3-row is-stacked'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'备用模型顺序链'),el('p',{class:'v3-row-desc'},'仅在开启「故障自动切换备用模型」且主模型尚未吐字即遇 429/5xx/超时时按序回退。')),
        el('div',{class:'v3-row-ctl'},actions(fbPicker,addFallbackBtn),fbListHost));
      const roleRows=[
        ['上下文压缩模型','开启角色分流后，/compress 与自动压缩优先使用此模型。',selCompression],
        ['子代理 / 后台任务模型','开启角色分流后，子对话代理任务优先使用此模型。',selSubagent],
        ['轻量辅助 / 记忆提炼模型','开启角色分流后，后台记忆提炼等轻量任务优先使用此模型。',selFast],
      ].map(([title,desc,ctl])=>el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},title),el('p',{class:'v3-row-desc'},desc)),
        el('div',{class:'v3-row-ctl'},ctl)));

      const syncMute=()=>{
        fbBodyRow.classList.toggle('is-muted',!fbToggle.querySelector('input')?.checked);
        const rOn=Boolean(roleToggle.querySelector('input')?.checked);
        roleRows.forEach(r=>r.classList.toggle('is-muted',!rOn));
      };
      fbToggle.addEventListener('change',syncMute);
      roleToggle.addEventListener('change',syncMute);
      syncMute();

      routeForm.append(
        el('div',{class:'v3-section-head'},
          el('h2',{},'多模型分流与备用自动切换（默认关闭）'),
          el('p',{},'默认全部关闭以保持完全可控；手动开启后才会启用故障自动切备选模型或按角色分流。')),
        el('div',{class:'v3-sheet'},
          el('div',{class:'v3-row'},
            el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'故障自动切换备用模型'),el('p',{class:'v3-row-desc'},'默认关闭。关闭时无论上游报错与否都只使用你当前选中的对话模型。')),
            el('div',{class:'v3-row-ctl is-toggle'},fbToggle)),
          fbBodyRow,
          el('div',{class:'v3-row'},
            el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'按任务角色分流模型'),el('p',{class:'v3-row-desc'},'默认关闭。关闭时压缩、子代理与辅助任务全部使用主对话模型。')),
            el('div',{class:'v3-row-ctl is-toggle'},roleToggle)),
          ...roleRows,
          el('div',{class:'v3-sheet-foot'},
            el('p',{class:'wb-note'},'保存后立即同步生效。'),
            el('button',{type:'submit',class:'wb-btn primary'},'保存路由设置'))
        ),
        routeFeedback
      );
      routeForm.onsubmit=e=>{
        e.preventDefault();
        submit(routeForm,async d=>{
          const routes={};
          for(const [role,fieldKey] of [['compression','route_compression'],['subagent','route_subagent'],['fast','route_fast']]){
            const raw=String(d[fieldKey]||'');
            if(raw.includes('|')){const [p,m]=raw.split('|');routes[role]={provider:p,model:m};}
          }
          const saved=await wb('settings',{data:{items:[
            {key:'model_auto_fallback_enabled',value:Boolean(d.model_auto_fallback_enabled)},
            {key:'model_fallbacks',value:fallbackList},
            {key:'model_role_routing_enabled',value:Boolean(d.model_role_routing_enabled)},
            {key:'model_routes',value:routes},
          ]}});
          if(state.boot&&saved?.values)state.boot={...state.boot,settings:saved};
          routeFeedback.replaceChildren(message('多模型路由与备用链设置已保存','success'));
        });
      };
      page.append(routeForm);
    }
    return page;
  }

  function providerForm(provider,template=null,existingNames=null) {
    const isClone=!provider&&!!template;
    const p=provider||(template?{name:uniqueCloneName(template.name,existingNames),base_url:template.base_url||'',models:[...(template.models||[])],api_format:template.api_format||'openai'}:{name:'',base_url:'',models:[],api_format:'openai'});
    const keyHint=provider?'留空保留已保存密钥；不会读取或回显明文。':isClone?'已复制基础配置与模型列表；出于安全原因不复制原密钥，请填入密钥。':'只写入服务器，不保存到浏览器。';
    const formatLabels={openai:'openai (Chat Completions)',openai_compatible:'openai_compatible (兼容)',openai_responses:'openai_responses (Responses API)',claude:'claude (Messages)',gemini:'gemini (原生)',vertex:'vertex (原生)'};
    const formatOptions=(state.providerFormats||['openai','openai_compatible','openai_responses','claude','gemini','vertex']).map(v=>({value:v,label:formatLabels[v]||v}));
    const form=el('form',{},field('提供商名称','name',p.name),field('接口地址','base_url',p.base_url,'url','填写 API 地址，不要把密钥放入地址中。'),
      select('接口格式','api_format',formatOptions,p.api_format),
      field('API Key','api_key','','password',keyHint),
      provider?check('清除已保存密钥','clear_key'):null,
      field('已保存模型（每行一个）','models',p.models.join('\n'),'textarea'));
    form.elements.api_key.autocomplete='new-password';
    const candidates=el('div',{class:'wb-model-candidates'});
    const formTestOut=el('div',{class:'v3-provider-test-result','aria-live':'polite'});
    let lastFetchedModels=null,lastFetchedSig='';
    let candidatePicker=null;
    const parseModels=raw=>String(raw||'').split('\n').map(s=>s.trim()).filter(Boolean);
    const getUnappliedCandidateDiff=()=>{
      if(!candidatePicker||!candidatePicker.touched)return null;
      const existing=parseModels(form.elements.models.value);
      const currentInCandidates=new Set(existing.filter(m=>candidatePicker.candidateSet.has(m)));
      const checked=[...candidatePicker.choices.querySelectorAll('input:checked')].map(i=>i.name);
      const checkedSet=new Set(checked);
      const added=checked.filter(m=>!currentInCandidates.has(m));
      const removed=[...currentInCandidates].filter(m=>!checkedSet.has(m));
      if(!added.length&&!removed.length)return null;
      return {added,removed,checked};
    };
    const syncApplyHighlight=()=>{
      if(!candidatePicker?.applyBtn)return;
      candidatePicker.applyBtn.classList.toggle('is-pending',Boolean(getUnappliedCandidateDiff()));
    };
    const promptUnappliedCandidates=diff=>new Promise(resolve=>{
      const parts=[];
      if(diff.added.length)parts.push(`新增勾选 ${diff.added.length} 个`);
      if(diff.removed.length)parts.push(`取消勾选 ${diff.removed.length} 个`);
      const modal=el('dialog',{class:'wb-subdialog','aria-labelledby':'wb-unapplied-title'});
      let settled=false;
      const finish=choice=>{
        if(settled)return;
        settled=true;
        modal.close();
        resolve(choice);
      };
      const cancelBtn=button('取消',()=>finish('cancel'));
      const saveAsIsBtn=button('不应用直接保存',()=>finish('skip'));
      const applySaveBtn=button('应用并保存',()=>finish('apply'),'primary');
      modal.append(
        el('header',{},el('h3',{id:'wb-unapplied-title'},'候选模型尚未应用到列表')),
        el('div',{class:'wb-subdialog-body'},
          el('p',{},`你修改了候选模型的勾选状态（${parts.join('，')}），但还没有点击「应用到列表」。保存配置前是否先应用这些勾选？`),
          el('p',{class:'wb-note'},'选择「应用并保存」会保留未在候选列表中的手动填写模型，并立即保存配置。'),
          actions(cancelBtn,saveAsIsBtn,applySaveBtn)
        )
      );
      modal.addEventListener('cancel',e=>{e.preventDefault();finish('cancel');});
      modal.addEventListener('click',e=>{if(e.target===modal)finish('cancel');});
      modal.addEventListener('close',()=>{modal.remove();if(!settled){settled=true;resolve('cancel');}},{once:true});
      document.body.append(modal);
      modal.showModal();
      applySaveBtn.focus();
    });
    const buildConnection=()=>{
      const values=formData(form);
      const connection={name:values.name.trim()||provider?.name||'新提供商',base_url:values.base_url,api_format:values.api_format,clear_key:!!values.clear_key};
      if(values.api_key.trim())connection.api_key=values.api_key.trim();
      if(!connection.base_url.trim())throw new Error('请先填写接口地址。');
      return {values,connection};
    };
    const fetchBtn=button('拉取候选模型',async()=>{
      fetchBtn.disabled=true;fetchBtn.textContent='正在连接…';candidates.replaceChildren();candidatePicker=null;
      try{
        const {connection}=buildConnection();
        const d=await wb('providers/fetch',{data:{name:provider?.name,connection}});
        if(Array.isArray(d.models)&&d.models.length){
          lastFetchedModels=[...d.models];
          lastFetchedSig=`${connection.base_url.trim()}|${connection.api_format}`;
        }
        const choices=el('div',{class:'wb-candidate-list'});const selected=new Set(parseModels(form.elements.models.value));
        const candidateSet=new Set(d.models);
        d.models.forEach(model=>choices.append(check(model,model,selected.has(model))));
        const heading=el('h3',{},`${d.models.length} 个候选模型`);
        const updateSummary=()=>{
          const total=choices.querySelectorAll('input').length;
          const visible=choices.querySelectorAll('label:not([hidden])').length;
          const checkedCount=choices.querySelectorAll('input:checked').length;
          heading.textContent=visible<total?`${visible} / ${total} 个候选模型（已选 ${checkedCount}）`:`${total} 个候选模型（已选 ${checkedCount}）`;
          syncApplyHighlight();
        };
        const applyCandidates=()=>{
          const existing=parseModels(form.elements.models.value);
          const manualOnly=existing.filter(m=>!candidateSet.has(m));
          const checked=[...choices.querySelectorAll('input:checked')].map(i=>i.name);
          form.elements.models.value=[...new Set([...manualOnly,...checked])].join('\n');state.dirty=true;
          if(candidatePicker)candidatePicker.touched=false;
          syncApplyHighlight();
          inlineState(candidates,manualOnly.length?`已应用 ${checked.length} 个候选模型（并保留 ${manualOnly.length} 个手动模型），保存配置后生效。`:`已应用 ${checked.length} 个模型到编辑列表，保存配置后生效。`);
        };
        const applyBtn=button('应用到列表',applyCandidates);
        candidatePicker={choices,candidateSet,touched:false,applyCandidates,applyBtn};
        choices.onchange=()=>{candidatePicker.touched=true;updateSummary();};
        const search=el('input',{type:'search',placeholder:'筛选候选模型','aria-label':'筛选候选模型'});
        search.oninput=()=>{choices.querySelectorAll('label').forEach(l=>l.hidden=!l.textContent.toLowerCase().includes(search.value.toLowerCase()));updateSummary();};
        updateSummary();
        candidates.append(heading,el('p',{class:'wb-note'},'使用当前表单的连接信息拉取。应用到列表会保留未在候选列表中的手动填写模型，保存配置生效。'),search,choices,
          actions(
            button('全选可见',()=>{choices.querySelectorAll('label:not([hidden]) input').forEach(i=>i.checked=true);candidatePicker.touched=true;state.dirty=true;updateSummary();}),
            button('取消可见',()=>{choices.querySelectorAll('label:not([hidden]) input').forEach(i=>i.checked=false);candidatePicker.touched=true;state.dirty=true;updateSummary();}),
            applyBtn
          ));
      }catch(e){showError(candidates,e);}finally{fetchBtn.disabled=false;fetchBtn.textContent='拉取候选模型';}});
    const formTestBtn=button('测试模型连通性',async()=>{
      formTestBtn.disabled=true;formTestOut.replaceChildren();
      try{
        const {values,connection}=buildConnection();
        const models=values.models.split('\n').map(s=>s.trim()).filter(Boolean);
        const targetModel=models[0]||candidates.querySelector('input:checked')?.name||'';
        if(!targetModel)throw new Error('请先在模型列表第 1 行填写或勾选一个模型，再测试连通性。');
        formTestBtn.textContent=`测试中（${targetModel.slice(0,24)}）…`;
        const res=await wb('providers/test',{data:{name:provider?.name,model:targetModel,connection:{...connection,models}}});
        formTestOut.replaceChildren(message(formatProviderTestSummary(res),'success'));
      }catch(e){showError(formTestOut,e);}
      finally{formTestBtn.disabled=false;formTestBtn.textContent='测试模型连通性';}
    });
    formTestBtn.title='使用当前表单连接和模型列表第 1 行发送真实短对话测速';
    form.append(actions(fetchBtn,formTestBtn),formTestOut,candidates);
    form.append(el('p',{class:'wb-note'},'删除当前正在使用的模型会清除对应默认选择，需要重新指定。'),actions(button('取消',closeDialog),el('button',{class:'wb-btn primary',type:'submit'},'保存配置')));
    form.elements.models.addEventListener('input',syncApplyHighlight);
    dirtyForm(form);if(isClone)state.dirty=true;form.onsubmit=async e=>{
      e.preventDefault();
      if(form.dataset.busy)return;
      const diff=getUnappliedCandidateDiff();
      if(diff){
        const choice=await promptUnappliedCandidates(diff);
        if(choice==='cancel')return;
        if(choice==='apply')candidatePicker?.applyCandidates();
      }
      submit(form,async d=>{
        const data={...d,create:!provider,original_name:provider?.name,models:parseModels(d.models)};
        if(!d.api_key)delete data.api_key;
        if(lastFetchedModels&&lastFetchedSig===`${(d.base_url||'').trim()}|${d.api_format}`)data.fetched_models=lastFetchedModels;
        await wb('providers/save',{data});form.elements.api_key.value='';state.dirty=false;closeDialog();await refreshBootstrap();await render();
      });
    };dialog(provider?'编辑提供商':isClone?`复制提供商 · ${template.name}`:'添加提供商',form);
  }

  function importExport(){
    const form=el('div',{},el('p',{class:'wb-note'},'导入会合并/覆盖同名提供商；脱敏配置不覆盖原有密钥。默认导出不包含任何密钥。'));
    const file=el('input',{type:'file',accept:'.json,application/json','aria-label':'选择配置文件'});const errors=el('div');
    form.append(field('粘贴 JSON 配置','config','','textarea'),file,errors);
    file.onchange=async()=>{if(file.files[0])form.querySelector('textarea').value=await file.files[0].text();};
    form.append(actions(button('确认导入',async()=>{try{const config=JSON.parse(form.querySelector('textarea').value);if(!confirm('合并导入配置并覆盖同名提供商？'))return;await wb('providers/import',{data:{config,confirm:true}});form.querySelector('textarea').value='';closeDialog();render();await refreshBootstrap();}catch(e){errors.replaceChildren(message(e.message));}},'primary'),button('导出脱敏配置',async()=>{try{download('xgent-providers.json',await wb('providers/export',{data:{include_secrets:false}}));}catch(e){errors.replaceChildren(message(e.message));}}),button('导出含密钥配置',async()=>{if(!confirm('导出的文件包含明文 API Key。确认下载并自行妥善保管？'))return;try{download('xgent-providers-private.json',await wb('providers/export',{data:{include_secrets:true,confirm:true}}));}catch(e){errors.replaceChildren(message(e.message));}},'danger')));
    dialog('配置导入与导出',form);
  }

  return {modelPage};
}
