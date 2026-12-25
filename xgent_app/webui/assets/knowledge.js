import {el,button,field,select,check,wb,query,message,empty,tag} from './components.js';

const SCOPE_LABELS={global:'长期',project:'专项',ephemeral:'临时'};

function markdown(node,text,placeholder='暂无内容'){
  node.replaceChildren();
  if(!text){node.append(el('p',{class:'wb-note'},placeholder));return;}
  if(window.XGentChat?.render)node.innerHTML=window.XGentChat.render(text);
  else node.append(el('pre',{},text));
}

function sameDocument(ctx,kind,path){return ctx.state.detailDocument?.kind===kind&&ctx.state.detailDocument?.path===path;}

function openMemoryEditor(ctx,{item=null,defaultScope='global',onSaved}){
  const isEdit=Boolean(item);
  const title=isEdit?('编辑记忆 · '+(item.key||item.id)):'新增长期记忆';
  const box=el('div',{class:'knowledge-editor-content'});
  if(!ctx.detail(title,box))return;
  ctx.state.detailDocument={kind:'memories',path:isEdit?item.id:'__new__'};
  ctx.state.detailDirty=false;

  const scopeOpts=[
    {value:'global',label:'长期（通用记忆）'},
    {value:'project',label:'专项（特定事项/服务）'},
    {value:'ephemeral',label:'临时（可自动过期）'},
  ];
  const impOpts=[
    {value:'5',label:'P5 · 核心最高'},
    {value:'4',label:'P4 · 高'},
    {value:'3',label:'P3 · 标准'},
    {value:'2',label:'P2 · 较低'},
    {value:'1',label:'P1 · 低'},
  ];

  let baseline={
    key:item?.key||'',
    content:item?.content||'',
    scope:item?.scope||defaultScope||'global',
    importance:String(item?.importance||(isEdit?3:5)),
    tags:(item?.tags||[]).join(', '),
    pinned:isEdit?Boolean(item.pinned):true,
  };
  let previewMode=false,dirty=false,currentId=item?.id||null;

  const status=el('span',{class:'wb-note',role:'status'},isEdit?'已保存':'未保存');
  const error=el('div',{'aria-live':'polite'});
  const keyField=isEdit?null:field('稳定键名（可选）','key',baseline.key,'text','例如 persona_neko；同键名将自动覆盖更新，留空则自动生成 ID。');
  const scopeField=select('记忆分类','scope',scopeOpts,baseline.scope);
  const impField=select('重要度','importance',impOpts,baseline.importance);
  const tagsField=field('检索标签（逗号分隔，可选）','tags',baseline.tags,'text','用于 FTS5 全文搜索别名，例如：人设, 规则, 运维');
  const pinField=check('置顶为核心热记忆（排最前；开启预算裁剪时优先常驻）','pinned',baseline.pinned);
  const contentInput=el('textarea',{class:'knowledge-source knowledge-memory-text','aria-label':'记忆内容',rows:16,placeholder:'输入需要 AI 长期记住的内容（支持多行与 Markdown）…',spellcheck:'false'});
  contentInput.value=baseline.content;
  const previewPane=el('div',{class:'knowledge-markdown bubble',hidden:true});

  const keyInp=keyField?.querySelector('input');
  const scopeSel=scopeField.querySelector('select');
  const impSel=impField.querySelector('select');
  const tagsInp=tagsField.querySelector('input');
  const pinInp=pinField.querySelector('input');

  const snapshot=()=>({
    key:keyInp?keyInp.value.trim():baseline.key,
    content:contentInput.value,
    scope:scopeSel.value,
    importance:impSel.value,
    tags:tagsInp.value,
    pinned:Boolean(pinInp.checked),
  });

  const updateDirty=()=>{
    const cur=snapshot();
    dirty=!currentId
      ? Boolean(cur.content.trim())
      : (cur.content!==baseline.content||cur.scope!==baseline.scope||cur.importance!==baseline.importance||cur.tags!==baseline.tags||cur.pinned!==baseline.pinned);
    ctx.state.detailDirty=dirty;
    saveBtn.disabled=!dirty||ctx.state.detailSaving;
    status.textContent=dirty?'有未保存修改':(currentId?'已保存':'未保存');
  };

  [keyInp,scopeSel,impSel,tagsInp,pinInp,contentInput].filter(Boolean).forEach(node=>{
    node.addEventListener('input',updateDirty);
    node.addEventListener('change',updateDirty);
  });

  const toggleBtn=button('预览',()=>{
    previewMode=!previewMode;
    contentInput.hidden=previewMode;
    previewPane.hidden=!previewMode;
    toggleBtn.textContent=previewMode?'编辑内容':'预览';
    if(previewMode)markdown(previewPane,contentInput.value,'暂无内容');
    else contentInput.focus();
  });

  const saveBtn=button(isEdit?'保存修改':'保存记忆',async()=>{
    if(ctx.state.detailSaving)return;
    const cur=snapshot();
    const content=cur.content.trim();
    if(!content){error.replaceChildren(message('记忆内容不能为空'));contentInput.focus();return;}
    const tags=cur.tags.split(/[,，\s]+/).map(s=>s.trim()).filter(Boolean);
    const importance=Math.max(1,Math.min(5,Number(cur.importance)||3));
    const controls=[keyInp,scopeSel,impSel,tagsInp,pinInp,contentInput,toggleBtn,saveBtn].filter(Boolean);
    ctx.state.detailSaving=true;
    controls.forEach(c=>{c.disabled=true;});
    saveBtn.textContent='保存中…';
    error.replaceChildren();
    try{
      let savedItem;
      if(currentId){
        const res=await wb('memories/structured_update',{data:{
          id:currentId,
          content,
          scope:cur.scope,
          tags,
          pinned:cur.pinned,
          importance,
        }});
        savedItem=res.item;
      }else{
        const res=await wb('memories/structured_upsert',{data:{
          key:cur.key||null,
          content,
          scope:cur.scope,
          tags,
          pinned:cur.pinned,
          importance,
        }});
        savedItem=res.item;
        currentId=savedItem.id;
        ctx.state.detailDocument={kind:'memories',path:currentId};
        if(keyField)keyField.hidden=true;
      }
      baseline={
        key:savedItem.key||'',
        content:savedItem.content||'',
        scope:savedItem.scope||'global',
        importance:String(savedItem.importance||3),
        tags:(savedItem.tags||[]).join(', '),
        pinned:Boolean(savedItem.pinned),
      };
      contentInput.value=baseline.content;
      tagsInp.value=baseline.tags;
      scopeSel.value=baseline.scope;
      impSel.value=baseline.importance;
      pinInp.checked=baseline.pinned;
      if(previewMode)markdown(previewPane,baseline.content,'暂无内容');
      dirty=false;
      ctx.state.detailDirty=false;
      status.textContent='已保存，后续对话立即生效';
      await onSaved?.(savedItem);
    }catch(exc){
      error.replaceChildren(message(exc.message||'保存记忆失败'));
    }finally{
      ctx.state.detailSaving=false;
      controls.forEach(c=>{c.disabled=false;});
      saveBtn.textContent=currentId?'保存修改':'保存记忆';
      saveBtn.disabled=!dirty;
    }
  },'primary');
  saveBtn.disabled=true;

  const toolbarItems=[toggleBtn,currentId&&baseline.key?tag('key:'+baseline.key):null,saveBtn,status].filter(Boolean);
  const advBody=el('div',{class:'v3-stack'},
    ...[keyField,el('div',{class:'v3-two-col'},scopeField,impField),tagsField].filter(Boolean)
  );
  const advSummaryText=`高级属性（${SCOPE_LABELS[baseline.scope]||baseline.scope} · P${baseline.importance}${baseline.tags?' · '+baseline.tags:''}）`;
  const advDetails=el('details',{class:'wb-card wb-diagnostics'},
    el('summary',{},advSummaryText),
    el('div',{class:'v3-sheet-pad'},advBody)
  );

  box.replaceChildren(
    el('div',{class:'knowledge-editor-toolbar'},...toolbarItems),
    error,
    pinField,
    el('section',{class:'knowledge-section'},
      el('header',{},el('h3',{},'记忆正文')),
      contentInput,
      previewPane
    ),
    advDetails
  );
  requestAnimationFrame(()=>contentInput.focus());
}

function openCreateSkillDialog(ctx,{onCreated}){
  const slugField=field('技能目录名','slug','','text','例如 my-skill；将创建 skill-private/<目录名>/SKILL.md 与 scripts/，新建私有技能默认关闭。');
  const inp=slugField.querySelector('input');
  if(inp){inp.placeholder='my-skill';inp.required=true;}
  const form=el('form',{},
    slugField,
    el('div',{class:'wb-actions'},
      button('取消',()=>ctx.closeDialog()),
      el('button',{type:'submit',class:'wb-btn primary'},'创建并编辑'))
  );
  ctx.dirtyForm?.(form);
  form.onsubmit=e=>{
    e.preventDefault();
    ctx.submit(form,async d=>{
      const slug=String(d.slug||'').trim();
      if(!slug)throw new Error('请输入技能目录名');
      const result=await wb('skills/create',{data:{slug}});
      ctx.state.dirty=false;
      ctx.closeDialog();
      await onCreated?.(result.item);
    });
  };
  ctx.dialog('新建技能（SKILL.md）',form);
}

async function renderMemoriesPage(page,data,ctx){
  page.classList.add('wb-memories-page');
  const smSearch=el('input',{type:'search',placeholder:'FTS5 全文检索长期记忆（关键词 / key / 标签）…','aria-label':'检索长期记忆'});
  smSearch.value=ctx.filter('memoryQuery')||'';
  const smScope=el('select',{'aria-label':'分类筛选'},
    el('option',{value:''},'全部分类'),
    el('option',{value:'global'},'长期（通用）'),
    el('option',{value:'project'},'专项（事项）'),
    el('option',{value:'ephemeral'},'临时'));
  smScope.value=ctx.filter('memoryScope')||'';
  const counts=el('span',{class:'wb-note',role:'status'});
  const smFeedback=el('div',{'aria-live':'polite'});
  const smList=el('div',{class:'v3-sheet'});

  const smAddBtn=button('新增记忆',()=>{
    openMemoryEditor(ctx,{
      defaultScope:smScope.value||'global',
      onSaved:async()=>{
        smFeedback.replaceChildren(message('记忆已保存到 FTS5 记忆库','success'));
        await loadStructured();
      },
    });
  },'primary');

  const renderItems=rows=>{
    const pinnedCount=rows.filter(r=>r.pinned).length;
    counts.textContent=`共 ${rows.length} 条记忆 · 置顶 ${pinnedCount} · 普通 ${rows.length-pinnedCount}`;
    smList.replaceChildren();
    if(!rows.length){
      smList.append(el('div',{class:'v3-sheet-pad'},empty('暂无匹配的长期记忆','点击「新增记忆」添加，或在对话中让 AI 通过 memory_upsert 记录。')));
      return;
    }
    for(const m of rows){
      const pinBtn=button(m.pinned?'取消置顶':'置顶',async()=>{
        await wb('memories/structured_update',{data:{id:m.id,pinned:!m.pinned}});
        await loadStructured();
      });
      const editBtn=button('查看 / 编辑',()=>{
        openMemoryEditor(ctx,{
          item:m,
          onSaved:async()=>{
            smFeedback.replaceChildren(message('记忆已更新','success'));
            await loadStructured();
          },
        });
      });
      const delBtn=button('删除',()=>ctx.confirmAction('删除长期记忆',`永久删除记忆「${m.key||m.id}」？此操作不可撤销。`,async()=>{
        await wb('memories/structured_delete',{data:{id:m.id,confirm:true}});
        if(sameDocument(ctx,'memories',m.id))ctx.closeDetail(true);
        smFeedback.replaceChildren(message('记忆已删除','success'));
      },null,()=>loadStructured()),'danger');
      const badges=el('div',{class:'wb-actions'},
        ...[
          m.pinned?tag('置顶'):null,
          m.scope&&m.scope!=='global'?tag(SCOPE_LABELS[m.scope]||m.scope):null,
          m.key?tag('key:'+m.key):null,
          tag('P'+(m.importance||3)),
          ...(Array.isArray(m.tags)?m.tags.slice(0,5).map(t=>tag('#'+t)):[]),
        ].filter(Boolean)
      );
      smList.append(el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},badges,el('p',{class:'v3-row-desc'},m.content)),
        el('div',{class:'v3-row-ctl is-auto'},el('div',{class:'wb-actions'},pinBtn,editBtn,delBtn))));
    }
  };

  let searchTimer=null,searchController=null;
  const loadStructured=async()=>{
    clearTimeout(searchTimer);
    searchController?.abort();
    const controller=searchController=new AbortController();
    ctx.localFilters({memoryQuery:smSearch.value,memoryScope:smScope.value});
    try{
      const res=await wb('memories/structured'+query({q:smSearch.value.trim(),scope:smScope.value}),{signal:controller.signal});
      if(controller.signal.aborted)return;
      smFeedback.replaceChildren();
      renderItems(res.items||[]);
    }catch(e){
      if(e?.name==='AbortError')return;
      smFeedback.replaceChildren(message('读取长期记忆库失败：'+e.message));
    }
  };

  smSearch.oninput=()=>{
    clearTimeout(searchTimer);
    searchTimer=setTimeout(()=>{if(smSearch.isConnected)loadStructured();},220);
  };
  smScope.onchange=()=>loadStructured();

  page.append(
    ctx.toolbar(smSearch,smScope,button('清除筛选',()=>{smSearch.value='';smScope.value='';loadStructured();}),smAddBtn),
    el('div',{class:'wb-memory-meta-row'},counts,el('span',{class:'wb-note'},'基于 SQLite WAL + FTS5 持久存储，所有对话共享；AI 可通过 memory_search / memory_upsert 检索与维护。')),
    smFeedback,
    el('section',{class:'v3-section wb-structured-memories'},smList)
  );

  if(Array.isArray(data?.items)){
    renderItems(data.items);
  }else{
    await loadStructured();
  }
}

export async function knowledgePage(page,data,kind,ctx){
  if(kind!=='skills'){
    await renderMemoriesPage(page,data,ctx);
    return;
  }
  const items=data.items||[];
  page.classList.add('wb-skills-page');
  const search=el('input',{type:'search',placeholder:'搜索技能名称、路径或简介','aria-label':'搜索技能名称、路径或简介'});
  search.value=ctx.filter('q')||'';
  const states=el('select',{'aria-label':'技能状态筛选'},[{value:'',label:'全部状态'},...['enabled','disabled','hidden'].map(value=>({value,label:tag(value).textContent}))].map(o=>el('option',{value:o.value},o.label)));
  states.value=ctx.filter('skillState')||'';
  const sources=el('select',{'aria-label':'技能来源筛选'},el('option',{value:''},'全部来源'),el('option',{value:'public'},'公共技能'),el('option',{value:'private'},'私有技能'));
  sources.value=ctx.filter('source')||'';
  const sortOptions=[{value:'name',label:'按名称排序'},{value:'source',label:'按来源排序'}];
  const sort=el('select',{'aria-label':'技能排序'},sortOptions.map(o=>el('option',{value:o.value},o.label)));
  const savedSort=ctx.filter('skillSort');
  sort.value=sortOptions.some(o=>o.value===savedSort)?savedSort:'name';
  const counts=el('span',{class:'wb-note',role:'status'}),feedback=el('div',{'aria-live':'polite'}),grid=el('div',{class:'wb-grid wb-skill-grid'}),cards=[];
  const noMatch=empty('没有匹配的技能','换一个关键词或筛选条件试试。',button('清除筛选',()=>{search.value='';states.value='';sources.value='';applyFilters();}));

  function applyFilters(save=true){
    if(save)ctx.localFilters({q:search.value,skillState:states.value,source:sources.value});
    const q=search.value.trim().toLocaleLowerCase();let visible=0;
    for(const [item,card] of cards){card.hidden=!((!q||[item.name,item.path,item.summary,item.preview].join(' ').toLocaleLowerCase().includes(q))&&(!states.value||states.value===item.state)&&(!sources.value||sources.value===item.source));if(!card.hidden)visible++;}
    const ordered=cards.slice().sort(([a],[b])=>String(sort.value==='source'?(a.source||a.path):a.name).localeCompare(String(sort.value==='source'?(b.source||b.path):b.name),'zh-CN'));
    for(const [,card] of ordered)grid.append(card);
    noMatch.hidden=visible>0;counts.textContent=visible+' / '+items.length+' 个技能 · 已启用 '+items.filter(item=>item.state==='enabled').length;
  }
  search.oninput=()=>applyFilters();states.onchange=()=>applyFilters();sources.onchange=()=>applyFilters();sort.onchange=()=>{ctx.localFilters({skillSort:sort.value});applyFilters();};

  const create=button('新建技能',()=>{
    openCreateSkillDialog(ctx,{
      onCreated:async created=>{
        ctx.localFilters({q:'',skillState:'',source:''});
        await ctx.render();
        const fresh=Array.from(document.querySelectorAll('.knowledge-card')).find(card=>card.dataset.skillPath===created.path);
        await documentEditor(created,'skills',ctx,{isNew:true,onSaved:fresh?._updateKnowledge});
      },
    });
  },'primary');

  page.append(
    ctx.toolbar(search,states,sources,sort,button('清除筛选',()=>{search.value='';states.value='';sources.value='';applyFilters();}),create),
    el('div',{class:'wb-memory-meta-row'},counts,el('span',{class:'wb-note'},'标准 <目录>/SKILL.md 技能包（含同级 scripts/）；可通过 load_skill 或 /skill <名称> 按需加载，新建私有技能默认关闭。')),
    feedback,grid,noMatch
  );

  for(const item of items){
    const card=el('section',{class:'wb-card wb-skill-card knowledge-card','data-skill-path':item.path});
    const name=el('h3',{},item.name),badge=el('span'),result=el('div',{'aria-live':'polite'}),pathText=el('p',{class:'wb-skill-path',title:item.path},item.path);
    const preview=el('p',{class:'knowledge-card-preview'},item.summary||item.preview||'空白技能，点击管理填写 YAML frontmatter 与正文。');
    const renameArea=el('div',{hidden:true,class:'knowledge-rename-area'});
    const rename=button('✎',()=>{
      if(sameDocument(ctx,'skills',item.path)&&!ctx.closeDetail())return;
      const input=field('技能目录名','filename',item.slug||item.filename);
      const form=el('form',{class:'knowledge-rename'},input);
      const close=()=>{renameArea.hidden=true;renameArea.replaceChildren();ctx.state.dirty=false;rename.focus();};
      const save=el('button',{type:'submit',class:'wb-btn primary'},'保存名称'),cancel=button('取消',close);
      form.append(el('div',{class:'wb-actions'},save,cancel));renameArea.replaceChildren(form);renameArea.hidden=false;
      form.addEventListener('input',()=>ctx.state.dirty=true);
      form.addEventListener('keydown',event=>{if(event.key==='Escape'){event.preventDefault();close();}});
      form.onsubmit=async event=>{
        event.preventDefault();if(save.disabled)return;save.disabled=cancel.disabled=true;result.replaceChildren();
        try{
          const changed=await wb('skills/rename',{data:{path:item.path,revision:item.revision,name:form.elements.filename.value}});
          updateCard(changed.item);
          close();applyFilters(false);result.replaceChildren(message('技能目录名已修改','success'));
        }catch(error){result.replaceChildren(message(error.message));}
        finally{save.disabled=cancel.disabled=false;}
      };
      input.querySelector('input').focus();input.querySelector('input').select();
    });rename.classList.add('knowledge-rename-trigger');rename.setAttribute('aria-label','重命名技能 '+item.name);rename.title='修改技能目录名';rename.disabled=!!item.readonly;

    const choices=el('div',{class:'wb-skill-switch',role:'group','aria-label':item.name+' 状态'}),controls=[];
    const paint=()=>{badge.replaceChildren(tag(item.state));for(const [value,control] of controls){control.classList.toggle('active',value===item.state);control.setAttribute('aria-pressed',String(value===item.state));}};
    for(const [value,label] of [['enabled','启用'],['disabled','关闭'],['hidden','隐藏']]){
      const control=button(label,async()=>{
        if(value===item.state)return;
        choices.setAttribute('aria-busy','true');controls.forEach(([,b])=>b.disabled=true);
        try{await wb('skills/state',{data:{path:item.path,state:value}});item.state=value;paint();result.replaceChildren(message('已保存，后续上下文按新状态读取','success'));feedback.replaceChildren(message(item.name+'：'+tag(value).textContent,'success'));applyFilters(false);if(card.hidden)search.focus({preventScroll:true});}
        catch(error){result.replaceChildren(message('未能确认保存结果：'+error.message+'。可刷新查看服务器状态。'));}
        finally{choices.removeAttribute('aria-busy');controls.forEach(([,b])=>b.disabled=false);}
      });controls.push([value,control]);choices.append(control);
    }
    const footerNote=el('span',{class:'wb-note'},(item.source==='private'?'私有技能':'公共技能')+' · SKILL.md');
    const updateCard=updated=>{Object.assign(item,updated);name.textContent=item.name;pathText.textContent=pathText.title=item.path;card.dataset.skillPath=item.path;rename.setAttribute('aria-label','重命名技能 '+item.name);preview.textContent=item.summary||item.preview||'空白技能，点击管理填写 YAML frontmatter 与正文。';paint();applyFilters(false);};
    card._updateKnowledge=updateCard;
    const manage=button('管理',()=>documentEditor(item,'skills',ctx,{onSaved:updateCard}));
    const remove=button('删除',()=>ctx.confirmAction('删除技能','永久删除技能目录「'+(item.slug||item.name)+'」（含 SKILL.md 与 scripts/）？'+(item.source==='public'?'公共技能可能随代码更新恢复；新建的私有技能不受代码更新影响。':'此操作不可撤销。'),async()=>{
      const response=await wb('skills/delete',{data:{path:item.path,revision:item.revision,confirm:true}});
      if(sameDocument(ctx,'skills',item.path))ctx.closeDetail(true);
      card.remove();const index=items.indexOf(item);if(index>=0)items.splice(index,1);const pair=cards.findIndex(([,node])=>node===card);if(pair>=0)cards.splice(pair,1);applyFilters(false);
      feedback.replaceChildren(message(response.warning||'技能已删除',response.warning?'error':'success'));
    },null,()=>{ctx.state.dirty=!!page.querySelector('.knowledge-rename-area:not([hidden])');}),'danger');remove.disabled=!!item.readonly;
    card.append(el('div',{class:'wb-skill-heading'},name,rename,badge),pathText,renameArea,preview,choices,result,
      el('div',{class:'wb-card-footer'},footerNote,el('div',{class:'wb-actions'},manage,remove)));
    paint();cards.push([item,card]);grid.append(card);
  }
  applyFilters(false);
}

export async function documentEditor(item,kind,ctx,{isNew=false,onSaved=null}={}){
  const box=el('div',{},message('读取技能…','loading'));
  if(!ctx.detail('管理技能 · '+item.name,box))return;
  ctx.state.detailDocument={kind:'skills',path:item.path};
  const signal=ctx.state.detailRequest.signal;
  let doc,sourceDraft='',previewMode=false,dirty=false;
  let sourceInput,previewPane,save,status,toggleBtn;

  function changed(){
    dirty=sourceDraft!==doc.content;
    ctx.state.detailDirty=dirty;
    save.disabled=!dirty||ctx.state.detailSaving;
    status.textContent=dirty?'有未保存修改':'已保存';
  }

  function build(data){
    doc=data;sourceDraft=data.content;previewMode=false;dirty=false;
    ctx.state.detailDirty=false;ctx.state.detailDocument={kind:'skills',path:doc.path};
    status=el('span',{class:'wb-note',role:'status'},'已保存');
    const error=el('div',{'aria-live':'polite'});
    sourceInput=el('textarea',{class:'knowledge-source','aria-label':'SKILL.md 源码',spellcheck:'false'});
    sourceInput.value=sourceDraft;
    sourceInput.oninput=()=>{sourceDraft=sourceInput.value;changed();};
    previewPane=el('div',{class:'knowledge-markdown bubble',hidden:true});
    toggleBtn=button('预览',()=>{
      previewMode=!previewMode;
      sourceInput.hidden=previewMode;
      previewPane.hidden=!previewMode;
      toggleBtn.textContent=previewMode?'编辑源码':'预览';
      if(previewMode)markdown(previewPane,sourceDraft,'暂无内容');
      else sourceInput.focus();
    });
    save=button('保存修改',async()=>{
      if(ctx.state.detailSaving)return;
      const content=sourceDraft;ctx.state.detailSaving=true;save.disabled=true;toggleBtn.disabled=true;save.textContent='保存中…';sourceInput.disabled=true;reload.disabled=true;error.replaceChildren();
      try{
        const result=await wb('skills/update',{data:{path:doc.path,revision:doc.revision,content},signal});
        doc=result.item;sourceDraft=doc.content;sourceInput.value=sourceDraft;
        if(previewMode)markdown(previewPane,sourceDraft,'暂无内容');
        dirty=false;ctx.state.detailDirty=false;status.textContent='已保存，后续对话生效';
        Object.assign(item,doc);if(onSaved)onSaved(doc);
      }catch(exc){if(exc.name!=='AbortError')error.replaceChildren(message(exc.message),button('重新读取',load));}
      finally{ctx.state.detailSaving=false;toggleBtn.disabled=false;sourceInput.disabled=false;reload.disabled=false;save.textContent='保存修改';save.disabled=!dirty;}
    },'primary');save.disabled=true;
    const reload=button('重新读取',load);
    box.replaceChildren(
      el('div',{class:'knowledge-editor-toolbar'},toggleBtn,tag(doc.state),tag('SKILL.md'),save,reload,status),
      error,
      el('p',{class:'wb-skill-path'},doc.path),
      ...(doc.source==='public'?[el('p',{class:'wb-note'},'公共技能的修改可能随代码更新被覆盖；自定义内容建议保存在新建的私有技能中。')]:[]),
      el('p',{class:'wb-note'},'顶部 --- YAML frontmatter --- 中的 description 会写入技能索引；正文与 scripts/ 按需通过 load_skill 或 /skill 加载。'),
      sourceInput,previewPane
    );
    if(isNew){isNew=false;sourceInput.focus();}
  }

  async function load(){
    if(ctx.state.detailSaving)return;
    try{
      const fresh=await wb('skills'+query({path:item.path}),{signal});
      build(fresh);
    }catch(exc){
      if(exc.name!=='AbortError')box.replaceChildren(message('读取失败：'+exc.message),button('重试',load));
    }
  }
  await load();
}
