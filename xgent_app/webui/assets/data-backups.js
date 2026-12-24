import {el,button,field,select,check,wb,message,bytes,requestId} from './components.js';

const FORMAT_DEFAULTS=[
  {id:'zip',label:'ZIP · 通用',description:'通用兼容，均衡压缩'},
  {id:'tar.zst',label:'Zstd · 快速',description:'快速流式压缩，优先速度'},
  {id:'tar.xz',label:'XZ · 高压缩',description:'高压缩级别，优先体积，耗时更长'}
];
const WEB_IMPORT_DISABLED_PARTS=new Set(['bot_connection','web_access','runtime_state']);
const WEB_IMPORT_DISABLED_REASONS={
  bot_connection:'会覆盖本机 BOT_TOKEN、授权用户 ID 与网络代理模式，可能导致 Bot 冲突或出站异常；仅限服务器终端导入。',
  web_access:'会覆盖 Web 监听端口、开关、登录密码、2FA 与 IP 规则，可能导致当前网页失联；仅限服务器终端导入。',
  runtime_state:'会覆盖当前 Web 登录会话与待发送队列，导致当前网页掉线并可能重发旧消息；仅限服务器终端导入。'
};
const LEGACY_PART_EXPANSION={
  secrets:['ai_providers','integration_keys','bot_connection','web_access'],
  ai_config:['ai_providers'],
  app_settings:['mcp_and_agent','bot_connection','web_access']
};
const PHASES={pending:'等待开始',snapshotting:'正在创建数据库快照',packing:'正在压缩',retrying:'文件发生变化，正在重试',verifying:'正在扫描并校验内容',verified:'扫描与校验通过',backing_up:'正在保存导入前自动备份',activating:'正在替换数据并清除旧内容',restarting:'正在切换并重启',starting:'正在启动服务',completed:'已完成',cancelled:'已取消扫描'};
const store=(key,value)=>{try{if(value)sessionStorage.setItem(key,value);else sessionStorage.removeItem(key);}catch{}};
const stored=key=>{try{return sessionStorage.getItem(key);}catch{return null;}};
const seconds=value=>value==null?'—':value<60?Number(value).toFixed(1)+' 秒':Math.floor(value/60)+' 分 '+Math.round(value%60)+' 秒';

function expandLegacyIds(ids){
  const out=[],seen=new Set();
  for(const id of ids||[]){
    const mapped=LEGACY_PART_EXPANSION[id]||[id];
    for(const item of mapped){
      if(item==='env'||item==='database'||item==='server_assets'||seen.has(item))continue;
      seen.add(item);
      out.push(item);
    }
  }
  return out;
}

function fileDetails(category,pending=false){
  if(pending)return el('div',{class:'wb-backup-file-details'},el('p',{class:'wb-note'},'正在统计文件清单…'));
  const rows=(category.files||[]).map(file=>el('li',{},el('code',{},file.name),el('span',{},bytes(file.size))));
  return el('div',{class:'wb-backup-file-details'},rows.length?el('ul',{},rows):el('p',{},'此类型没有可导出的文件。'),category.files_truncated?el('p',{class:'wb-note'},'仅展示前 200 个文件；压缩和校验仍处理全部文件。'):null);
}
function showProgress(container,job){
  container.replaceChildren(el('p',{},PHASES[job.phase]||job.phase||job.state));
  if(job.total_bytes)container.append(el('progress',{value:Math.min(job.completed_bytes||0,job.total_bytes),max:job.total_bytes}),el('small',{},bytes(job.completed_bytes||0)+' / '+bytes(job.total_bytes)));
  if(job.current_file)container.append(el('small',{class:'wb-file-path'},job.current_file));
}

export async function dataBackupCards({page,card,state={},dirtyForm=()=>{},viewMode='all'}){
  const wantConfig=viewMode!=='restore',wantRestore=viewMode!=='config';
  const [initialRules,initialCatalog]=await Promise.all([
    wantConfig?wb('data/backup-settings'):Promise.resolve(null),
    wantRestore?wb('data/backups'):Promise.resolve(null),
  ]);
  const staticSpecs=(initialRules?.group_specs||initialCatalog?.group_specs||[]);
  const staticPartSpecs=new Map((initialRules?.category_specs||initialCatalog?.category_specs||[]).map(item=>[item.id,item]));
  const staticLabels=initialRules?.category_labels||initialCatalog?.category_labels||{};
  let estimate={
    groups:staticSpecs,
    categories:[],
    formats:[],
    recommended_categories:initialRules?.recommended_categories||initialCatalog?.recommended_categories||[],
    recommended_groups:initialRules?.recommended_groups||initialCatalog?.recommended_groups||[]
  };
  let estimateLoaded=false;
  let rules=initialRules||{},catalog=initialCatalog||{directory:'',items:[]};
  let categories=staticSpecs.slice();
  const isWebBlocked=id=>WEB_IMPORT_DISABLED_PARTS.has(id)||!!staticPartSpecs.get(id)?.web_import_disabled;
  const webBlockedReason=id=>staticPartSpecs.get(id)?.web_import_disabled_reason||WEB_IMPORT_DISABLED_REASONS[id]||'会影响当前网页访问，仅限服务器终端导入。';

  const allCatalogPartIds=()=>[...new Set(categories.flatMap(g=>g.categories||[]))];
  const fallbackRecommendedParts=()=>allCatalogPartIds().filter(id=>{
    const spec=staticPartSpecs.get(id);
    return id!=='command_outputs'&&id!=='runtime_state'&&!spec?.advanced;
  });
  const initialChosenParts=(()=>{
    if(Array.isArray(rules.categories)&&rules.categories.length){
      const expanded=expandLegacyIds(rules.categories);
      if(expanded.length)return expanded;
    }
    if(Array.isArray(rules.recommended_categories)&&rules.recommended_categories.length){
      return expandLegacyIds(rules.recommended_categories);
    }
    if(Array.isArray(rules.selected_groups)&&rules.selected_groups.length){
      const gset=new Set(rules.selected_groups);
      return categories.filter(g=>gset.has(g.id)).flatMap(g=>g.categories||[]).filter(id=>id!=='command_outputs'&&id!=='runtime_state');
    }
    return fallbackRecommendedParts();
  })();
  const chosenParts=new Set(initialChosenParts);
  const selectedParts=()=>{
    const ordered=allCatalogPartIds().filter(id=>chosenParts.has(id));
    if(ordered.length)return ordered;
    return [...chosenParts];
  };

  let format=rules.archive_format==='tar.gz'?'tar.zst':rules.archive_format||'zip',exportBusy=false,activating=false,deleting=false;
  let estimateSerial=0,estimateTimer=null,estimateAbort=null,selectionSerial=0,reconnectErrors=0;
  let exportTimer=null,importTimer=null,importId=null,selectedName=null,currentSource='';
  const deleteNames=new Set();

  let configCard=null,split=null;
  let listBox=null,listFeedback=null,importProgress=null,previewBox=null,sourceText=null,file=null;
  let renderCatalog=()=>{},refreshCatalog=async()=>{},beginSelection=async()=>null,pollImport=async()=>{},pollExport=async()=>{},setExportBusy=()=>{};

  if(wantConfig){
    const form=el('form',{class:'wb-backup-config-form'}),formFields=el('fieldset',{class:'wb-backup-config-fields'});
    const feedback=el('div',{class:'wb-backup-rule-feedback'}),exportProgress=el('div',{class:'wb-data-progress',role:'status','aria-live':'polite'});
    const totalText=el('strong',{class:'wb-backup-total'}),forecast=el('span',{class:'wb-backup-forecast'});
    const exportGroupsBox=el('div',{class:'wb-import-content-groups wb-export-content-groups'});
    const sectionHeading=el('h4',{},'备份内容');
    const groupInputs=new Map(),partInputs=new Map(),formatLabels=new Map(),groupRefs=new Map(),partRefs=new Map();
    const estimateNote=el('p',{class:'wb-note'},'时间与压缩大小为抽样估算，不是保证值。');
    const exportPartMeta=id=>{
      const live=(estimate.categories||[]).find(c=>c.id===id);
      return live||staticPartSpecs.get(id)||{id,label:staticLabels[id]||id,description:'',paths:[],size:0,file_count:0,files:[]};
    };

    function paintExportGroups(groups,pending){
      const allPartsCount=groups.reduce((n,g)=>n+(g.categories||[]).length,0);
      sectionHeading.textContent='备份内容 · '+groups.length+' 组 · '+allPartsCount+' 项';
      const partById=new Map((estimate.categories||[]).map(item=>[item.id,item]));
      const allSize=groups.reduce((total,item)=>total+(item.size||0),0);

      if(!exportGroupsBox.childElementCount){
        for(const item of groups){
          const groupInput=el('input',{type:'checkbox',name:'category_'+item.id,'data-category':item.id,'aria-label':'导出 '+item.label});
          groupInputs.set(item.id,groupInput);
          groupInput.onchange=()=>{
            const checkAll=groupInput.checked;
            for(const pid of item.categories||[]){
              if(checkAll)chosenParts.add(pid);
              else chosenParts.delete(pid);
            }
            syncExportCheckboxes();
            form.dispatchEvent(new Event('input',{bubbles:true}));
            changedSelection();
          };

          const availNode=el('span',{class:'wb-import-availability'},pending?'统计中…':'');
          const meter=el('span',{class:'wb-backup-size-fill'});
          meter.style.width=(!pending&&allSize?Math.min(100,(item.size||0)/allSize*100):0)+'%';
          const groupHead=el('div',{class:'wb-import-group-head'},
            el('div',{class:'wb-import-group-title'},
              el('strong',{},item.label),
              item.sensitive?el('span',{class:'wb-backup-sensitive'},'含敏感信息'):null,
              item.web_import_disabled?el('span',{class:'wb-tag'},'仅限终端导入'):null),
            availNode);

          const memberList=el('div',{class:'wb-import-members'});
          for(const pid of item.categories||[]){
            const meta=partById.get(pid)||staticPartSpecs.get(pid)||{id:pid,label:staticLabels[pid]||pid,description:'',paths:[],size:0,file_count:0,files:[]};
            const pInput=el('input',{type:'checkbox',checked:chosenParts.has(pid),'data-export-part-checkbox':pid,'aria-label':'导出 '+meta.label});
            partInputs.set(pid,pInput);
            pInput.onchange=()=>{
              if(pInput.checked)chosenParts.add(pid);
              else chosenParts.delete(pid);
              syncExportCheckboxes();
              form.dispatchEvent(new Event('input',{bubbles:true}));
              changedSelection();
            };
            const metaNode=el('span',{class:'wb-import-member-meta'},pending?'统计中…':((meta.size_is_estimate?'约 ':'')+bytes(meta.size||0)+' · '+(meta.file_count||0)+' 个文件'));
            const detailsBody=fileDetails(meta,pending);
            const pathsNode=meta.paths?.length?el('small',{class:'wb-file-path'},meta.paths.join(' · ')):null;
            const partDetails=el('details',{class:'wb-import-part-details'},
              el('summary',{},'查看包含文件'),
              pathsNode,
              detailsBody);
            const memberRow=el('div',{class:'wb-import-member'+(chosenParts.has(pid)?' is-selected':''),'data-export-part':pid},
              el('div',{class:'wb-import-member-head'},
                el('label',{class:'wb-import-member-toggle'},
                  pInput,
                  el('span',{class:'wb-import-member-label'},meta.label),
                  meta.sensitive?el('span',{class:'wb-backup-sensitive'},'敏感'):null,
                  isWebBlocked(pid)?el('span',{class:'wb-tag'},'仅限终端导入'):null),
                el('div',{class:'wb-import-member-right'},metaNode)),
              meta.description?el('p',{class:'wb-note wb-import-member-desc'},meta.description):null,
              partDetails);
            memberList.append(memberRow);
            partRefs.set(pid,{memberRow,metaNode,detailsBody,pathsNode,partDetails});
          }

          const cardBox=el('div',{class:'wb-import-content-group'},
            groupHead,
            el('span',{class:'wb-backup-size-meter','aria-hidden':'true'},meter),
            item.description?el('p',{class:'wb-note wb-import-group-desc'},item.description):null,
            memberList);
          const row=el('div',{class:'wb-import-select-row wb-export-select-row','data-export-category':item.id},groupInput,cardBox);
          exportGroupsBox.append(row);
          groupRefs.set(item.id,{row,availNode,meter,item});
        }
        syncExportCheckboxes();
        return;
      }

      for(const item of groups){
        const ref=groupRefs.get(item.id);
        if(!ref)continue;
        ref.item=item;
        ref.meter.style.width=(allSize?Math.min(100,(item.size||0)/allSize*100):0)+'%';
        for(const pid of item.categories||[]){
          const pRef=partRefs.get(pid);
          const live=partById.get(pid);
          if(!pRef||!live)continue;
          pRef.metaNode.textContent=(live.size_is_estimate?'约 ':'')+bytes(live.size||0)+' · '+(live.file_count||0)+' 个文件'+(live.item_count!=null?' · '+live.item_count+' 条记录':'');
          const nextDetails=fileDetails(live,false);
          pRef.detailsBody.replaceWith(nextDetails);
          pRef.detailsBody=nextDetails;
          if(live.paths?.length){
            if(pRef.pathsNode)pRef.pathsNode.textContent=live.paths.join(' · ');
            else{
              pRef.pathsNode=el('small',{class:'wb-file-path'},live.paths.join(' · '));
              pRef.detailsBody.before(pRef.pathsNode);
            }
          }
        }
      }
      syncExportCheckboxes();
    }

    function syncExportCheckboxes(){
      const partById=new Map((estimate.categories||[]).map(item=>[item.id,item]));
      for(const item of categories){
        const ref=groupRefs.get(item.id);
        const gInput=groupInputs.get(item.id);
        if(!ref||!gInput)continue;
        const memberIds=item.categories||[];
        const checkedIds=memberIds.filter(pid=>chosenParts.has(pid));
        const allChecked=memberIds.length>0&&checkedIds.length===memberIds.length;
        const partial=checkedIds.length>0&&checkedIds.length<memberIds.length;
        gInput.checked=allChecked;
        gInput.indeterminate=partial;
        ref.row.classList.toggle('is-selected',checkedIds.length>0);
        ref.row.classList.toggle('is-partial',partial);
        if(estimateLoaded){
          const liveItem=ref.item||item;
          const totalBytes=memberIds.reduce((s,pid)=>s+(partById.get(pid)?.size||0),0);
          const totalFiles=memberIds.reduce((s,pid)=>s+(partById.get(pid)?.file_count||0),0);
          ref.availNode.textContent='已选 '+checkedIds.length+'/'+memberIds.length+' 项 · '+(liveItem.size_is_estimate?'约 ':'')+bytes(totalBytes)+' · '+totalFiles+' 个文件';
        }else{
          ref.availNode.textContent='已选 '+checkedIds.length+'/'+memberIds.length+' 项 · 统计中…';
        }
        for(const pid of memberIds){
          const pInput=partInputs.get(pid);
          const pRef=partRefs.get(pid);
          if(pInput)pInput.checked=chosenParts.has(pid);
          if(pRef)pRef.memberRow.classList.toggle('is-selected',chosenParts.has(pid));
        }
      }
    }

    paintExportGroups(categories,true);

    const setChoices=ids=>{
      chosenParts.clear();
      expandLegacyIds(ids).forEach(id=>chosenParts.add(id));
      syncExportCheckboxes();
      form.dispatchEvent(new Event('input',{bubbles:true}));
      changedSelection();
    };
    const defaultExportIds=()=>{
      if(Array.isArray(estimate.recommended_categories)&&estimate.recommended_categories.length)return estimate.recommended_categories;
      return fallbackRecommendedParts();
    };
    const contents=el('section',{class:'wb-backup-contents'},
      el('div',{class:'wb-backup-section-head'},
        sectionHeading,
        el('div',{class:'wb-actions'},
          button('全选',()=>setChoices(allCatalogPartIds())),
          button('全不选',()=>setChoices([])),
          button('默认选择',()=>setChoices(defaultExportIds())))),
      el('p',{class:'wb-note'},'大类可一键全选/取消，也可逐个勾选下方小类。含“仅限终端导入”标签的本机部署凭据照常可备份导出。源码、公共技能和缓存不导出。'),
      exportGroupsBox);

    const enabled=check('开启自动压缩','enabled',rules.enabled);
    const presets=[{value:'30m',label:'每 30 分钟'},{value:'1h',label:'每小时'},{value:'6h',label:'每 6 小时'},{value:'12h',label:'每 12 小时'},{value:'1d',label:'每天'},{value:'7d',label:'每周'},{value:'custom',label:'自定义间隔'}];
    const frequencyValue=rules.frequency||'1d';
    const frequency=select('压缩频率','frequency_preset',presets,presets.some(item=>item.value===frequencyValue)?frequencyValue:'custom');
    const customFrequency=field('自定义间隔','frequency',frequencyValue,'text','支持 30m、6h、1d；最低 1 分钟。');
    const mode=select('保存方式','mode',[{value:'accumulate',label:'累计保留，自动清理最老压缩包'},{value:'overwrite',label:'覆盖同格式上一份压缩包'}],rules.mode||'accumulate');
    mode.classList.add('wb-field-wide');
    const limit=field('最多保留份数','max_backups',rules.max_backups||7,'number');limit.querySelector('input').min='1';limit.querySelector('input').step='1';
    const directory=field('服务器压缩包目录','backup_directory',rules.backup_directory,'text','项目目录之外的绝对路径。');
    directory.classList.add('wb-field-wide');
    frequency.querySelector('select').setAttribute('aria-label','压缩频率');
    customFrequency.querySelector('input').setAttribute('aria-label','自定义间隔');
    mode.querySelector('select').setAttribute('aria-label','保存方式');
    limit.querySelector('input').setAttribute('aria-label','最多保留份数');
    const directoryInput=directory.querySelector('input');directoryInput.setAttribute('aria-label','服务器压缩包目录');
    const syncFrequency=()=>{customFrequency.hidden=frequency.querySelector('select').value!=='custom';};frequency.onchange=syncFrequency;syncFrequency();
    const syncMode=()=>{limit.querySelector('input').disabled=exportBusy||mode.querySelector('select').value==='overwrite';};mode.onchange=syncMode;syncMode();
    const schedule=el('section',{class:'wb-backup-schedule'},el('h4',{},'压缩机制'),enabled,frequency,customFrequency,mode,limit,directory,button('使用默认目录',()=>{directoryInput.value=rules.default_backup_directory;form.dispatchEvent(new Event('input',{bubbles:true}));}),el('p',{class:'wb-note'},'自动压缩使用下方相同的内容与格式；配置与安装脚本共享，保存后约 15 秒内生效。'));
    const formatBox=el('div',{class:'wb-backup-formats',role:'radiogroup','aria-label':'压缩格式'});
    for(const spec of FORMAT_DEFAULTS){
      const input=el('input',{type:'radio',name:'archive_format',value:spec.id,checked:format===spec.id});
      const prediction=el('strong',{class:'wb-backup-format-estimate'},'正在估算…');
      const label=el('label',{class:'wb-backup-format'+(format===spec.id?' is-selected':'')},el('span',{class:'wb-backup-format-title'},input,el('strong',{},spec.label)),el('small',{},spec.description),prediction);
      input.onchange=()=>{format=spec.id;for(const [id,value] of formatLabels)value.label.classList.toggle('is-selected',id===format);updateSummary();};
      formatLabels.set(spec.id,{label,prediction,input});formatBox.append(label);
    }
    const formatSection=el('section',{class:'wb-backup-format-section'},el('h4',{},'压缩方法'),formatBox,estimateNote);
    formFields.append(el('div',{class:'wb-backup-config-grid'},contents,schedule),formatSection);
    const saveButton=el('button',{type:'submit',class:'wb-btn'},'保存配置');
    const exportButton=button('立即压缩',startExport,'primary');
    form.append(formFields,el('div',{class:'wb-backup-config-footer'},el('div',{class:'wb-backup-selection-summary',role:'status','aria-live':'polite'},totalText,forecast),el('div',{class:'wb-actions'},saveButton,exportButton)),el('p',{class:'wb-note'},'立即压缩会先保存当前配置；后台压缩，不停服、不重启。导入则需要另行确认。'),feedback,exportProgress);
    dirtyForm(form);
    form.onsubmit=async event=>{event.preventDefault();saveButton.disabled=true;try{await saveRules();feedback.replaceChildren(message('压缩配置已保存。','success'));}catch(error){feedback.replaceChildren(message(error.message));}finally{updateSummary();}};

    function updateSummary(){
      const parts=selectedParts();
      const touchedGroups=categories.filter(g=>(g.categories||[]).some(pid=>chosenParts.has(pid))).length;
      const partById=new Map((estimate.categories||[]).map(item=>[item.id,item]));
      const totalFiles=parts.reduce((sum,id)=>sum+(partById.get(id)?.file_count||0),0);
      const totalBytes=parts.reduce((sum,id)=>sum+(partById.get(id)?.size||0),0);
      totalText.textContent=estimateLoaded
        ?('已选 '+parts.length+' 项（'+touchedGroups+' 组） · '+totalFiles+' 个文件 · 原始 '+bytes(totalBytes))
        :('已选 '+parts.length+' 项（'+touchedGroups+' 组） · 正在统计文件与大小…');
      const prediction=(estimate.formats||[]).find(item=>item.id===format);
      forecast.textContent=parts.length?(prediction?'预计 '+seconds(prediction.estimated_seconds)+' · 压缩后约 '+bytes(prediction.estimated_size):'正在更新估算…'):'请选择至少一种数据类型';
      saveButton.disabled=exportBusy||!parts.length;exportButton.disabled=exportBusy||!parts.length;
      for(const spec of FORMAT_DEFAULTS){const value=(estimate.formats||[]).find(item=>item.id===spec.id);formatLabels.get(spec.id).prediction.textContent=!parts.length?'请选择内容':value?'预计 '+seconds(value.estimated_seconds)+' · 约 '+bytes(value.estimated_size):'正在估算…';}
    }
    function changedSelection(){estimate={...estimate,formats:[]};updateSummary();clearTimeout(estimateTimer);estimateTimer=setTimeout(refreshEstimate,180);}
    async function refreshEstimate(){
      const serial=++estimateSerial;estimateAbort?.abort();
      const parts=selectedParts();
      if(!parts.length)return;
      estimateAbort=new AbortController();
      try{
        const value=await wb('data/estimate?categories='+encodeURIComponent(parts.join(',')),{signal:estimateAbort.signal});
        if(serial!==estimateSerial)return;
        estimate=value;
        estimateLoaded=true;
        if(Array.isArray(value.groups)&&value.groups.length){
          categories=value.groups;
          if(!chosenParts.size&&!exportGroupsBox.childElementCount){
            (value.recommended_categories||[]).forEach(id=>chosenParts.add(id));
          }
          paintExportGroups(categories,false);
        }
        if(value.estimate_note)estimateNote.textContent=value.estimate_note;
        updateSummary();
      }catch(error){
        if(error.name!=='AbortError'&&serial===estimateSerial){
          feedback.replaceChildren(message('估算未完成：'+error.message));
          for(const value of formatLabels.values())value.prediction.textContent='估算不可用';
          forecast.textContent='估算不可用，仍可压缩';
        }
      }
    }
    function settingsData(){
      const parts=selectedParts();
      return {backup_directory:directoryInput.value.trim(),enabled:enabled.querySelector('input').checked,
        frequency:frequency.querySelector('select').value==='custom'?customFrequency.querySelector('input').value.trim():frequency.querySelector('select').value,
        mode:mode.querySelector('select').value,max_backups:Number(limit.querySelector('input').value),categories:parts,archive_format:format,include_command_outputs:chosenParts.has('command_outputs')};
    }
    async function saveRules(){
      if(!selectedParts().length)throw new Error('请至少选择一种数据类型。');
      rules=await wb('data/backup-settings',{data:settingsData()});
      directoryInput.value=rules.backup_directory;
      state.dirty=false;
      if(wantRestore)await refreshCatalog();
      return rules;
    }
    setExportBusy=value=>{exportBusy=value;formFields.disabled=value;syncMode();updateSummary();};
    async function startExport(){
      const parts=selectedParts();
      if(exportBusy||!parts.length)return;
      const hasSensitive=parts.some(id=>exportPartMeta(id)?.sensitive);
      if(hasSensitive&&!confirm('所选内容包含 API 密钥、凭据或本机接入配置。确认压缩并妥善保管？'))return;
      setExportBusy(true);feedback.replaceChildren();exportProgress.replaceChildren(message('正在保存配置并开始压缩…','loading'));
      try{await saveRules();const job=await wb('data/export',{data:{request_id:requestId(),categories:parts,archive_format:format,include_command_outputs:chosenParts.has('command_outputs'),confirm_secrets:true}});store('xgent-data-export-job',job.id);pollExport(job.id);}
      catch(error){exportProgress.replaceChildren(message(error.message));setExportBusy(false);}
    }
    pollExport=async id=>{
      clearTimeout(exportTimer);
      try{const job=await wb('data/status?id='+encodeURIComponent(id));showProgress(exportProgress,job);
        if(job.state==='completed'){store('xgent-data-export-job',null);setExportBusy(false);exportProgress.append(message('压缩完成 · '+bytes(job.result?.size),'success'),el('a',{class:'wb-btn primary',href:job.download_url,download:''},'下载压缩包'));if(wantRestore)await refreshCatalog();else window.dispatchEvent(new CustomEvent('xgent-workbench-change',{detail:{pages:['settings']}}));return;}
        if(job.state==='failed'){store('xgent-data-export-job',null);setExportBusy(false);exportProgress.append(message(job.error||'压缩失败，旧压缩包保留。'));return;}
        exportTimer=setTimeout(()=>pollExport(id),800);
      }catch(error){exportProgress.replaceChildren(message('状态读取失败：'+error.message),button('重试读取状态',()=>pollExport(id)));setExportBusy(false);}
    };

    configCard=card('压缩配置',el('p',{},'按大类或小类自由选择导出内容、压缩频率和格式。预计时间与大小会随所选内容更新。'),form);
    configCard.classList.add('wb-backup-config-card');
    updateSummary();
    refreshEstimate();
  }

  if(wantRestore){
    listBox=el('div',{class:'wb-backup-list'});listFeedback=el('div');
    importProgress=el('div',{class:'wb-data-progress',role:'status','aria-live':'polite'});previewBox=el('div',{class:'wb-import-preview'});
    sourceText=el('p',{class:'wb-import-source'});
    file=el('input',{type:'file',accept:'.zip,.tar.zst,.tar.gz,.tar.xz,application/zip,application/zstd,application/gzip,application/x-xz','aria-label':'上传压缩包以扫描内容'});
    const dropzone=el('div',{class:'wb-backup-dropzone'},el('strong',{},'上传压缩包'),el('p',{},'拖放 ZIP、TAR.GZ、TAR.XZ，或选择文件。选择后立即上传并扫描，不会直接导入。'),file);
    file.onchange=()=>{if(file.files[0])uploadFile(file.files[0]);};
    dropzone.ondragover=event=>{event.preventDefault();if(!activating)dropzone.classList.add('dragover');};
    dropzone.ondragleave=()=>dropzone.classList.remove('dragover');
    dropzone.ondrop=event=>{event.preventDefault();dropzone.classList.remove('dragover');if(activating)return;const files=[...event.dataTransfer.files];if(files.length!==1){importProgress.replaceChildren(message('请一次上传一个压缩包。'));return;}uploadFile(files[0]);};
    const listCard=card('压缩包',el('p',{},'点击名称，右侧立即扫描内容；勾选框仅用于批量删除。'),el('div',{class:'wb-actions'},button('上传压缩包',()=>file.click()),button('刷新列表',async()=>{try{await refreshCatalog();}catch(error){listFeedback.replaceChildren(message(error.message));}})),listFeedback,listBox);
    listCard.classList.add('wb-backup-catalog-card');
    const importCard=card('导入',dropzone,sourceText,importProgress,previewBox);importCard.classList.add('wb-backup-import-card');
    split=el('div',{class:'wb-backup-split'},listCard,importCard);
    previewBox.replaceChildren(el('div',{class:'wb-empty'},el('h4',{},'选择一个压缩包'),el('p',{},'点击左侧名称或上传文件，扫描通过后显示包含内容与覆盖范围。')));

    renderCatalog=next=>{
      catalog=next;const entries=el('div',{class:'wb-backup-entries'});
      const available=new Set((catalog.items||[]).map(item=>item.name));
      for(const name of deleteNames)if(!available.has(name))deleteNames.delete(name);
      const selectionCount=el('span',{class:'wb-backup-delete-summary','aria-live':'polite'});
      for(const item of catalog.items||[]){
        const box=el('input',{type:'checkbox',checked:deleteNames.has(item.name),'data-backup-name':item.name,'aria-label':'删除选择 '+item.name});
        box.onchange=()=>{if(box.checked)deleteNames.add(item.name);else deleteNames.delete(item.name);syncDeleteSelection();};
        const choose=el('button',{type:'button',class:'wb-backup-entry-select',title:item.name,onclick:()=>selectStored(item.name)},
          el('strong',{class:'wb-backup-entry-name'},item.name),
          el('span',{class:'wb-backup-entry-meta'},el('span',{},item.label),el('span',{},bytes(item.size)),
            el('span',{},new Date(item.created_at*1000).toLocaleString('zh-CN',{hour12:false}))),
          el('span',{class:'wb-backup-entry-meta'},el('span',{},item.file_count==null?'文件数未知':item.file_count+' 个文件'),
            el('span',{},(item.archive_format||'ZIP').toUpperCase())),
          (item.categories||[]).length?el('span',{class:'wb-backup-entry-types'},(item.categories||[]).slice(0,4).map(category=>el('span',{class:'wb-tag'},category.label)),
            (item.categories||[]).length>4?el('span',{class:'wb-tag'},'+'+(item.categories.length-4)+' 类'):null):null);
        choose.setAttribute('aria-pressed',String(selectedName===item.name));
        entries.append(el('article',{class:'wb-backup-entry'+(selectedName===item.name?' is-selected':''),'data-archive-name':item.name},box,choose,
          el('a',{class:'wb-btn wb-backup-download',href:'/api/workbench/data/backup-download?name='+encodeURIComponent(item.name),download:'','aria-label':'下载 '+item.name},'下载')));
      }
      const remove=button('删除选中压缩包',async()=>{if(activating||deleting)return;const names=[...deleteNames];if(!names.length)return;if(!confirm('永久删除 '+names.length+' 个压缩包？此操作不可撤销。'))return;deleting=true;syncDeleteSelection();try{if(names.includes(selectedName))await beginSelection('');renderCatalog(await wb('data/backups/delete',{data:{names,confirm:true}}));listFeedback.replaceChildren(message('压缩包已删除。','success'));}catch(error){listFeedback.replaceChildren(message(error.message));}finally{deleting=false;renderCatalog(catalog);}},'danger');
      function syncDeleteSelection(){selectionCount.textContent='已选 '+deleteNames.size+' / '+available.size+' 个';remove.disabled=activating||deleting||!deleteNames.size;selectAll.disabled=selectNone.disabled=activating||deleting||!available.size;for(const box of entries.querySelectorAll('[data-backup-name]'))box.disabled=activating||deleting;}
      const selectAll=button('全选压缩包',()=>{for(const name of available)deleteNames.add(name);for(const box of entries.querySelectorAll('[data-backup-name]'))box.checked=true;syncDeleteSelection();});
      const selectNone=button('全不选压缩包',()=>{deleteNames.clear();for(const box of entries.querySelectorAll('[data-backup-name]'))box.checked=false;syncDeleteSelection();});
      selectAll.disabled=selectNone.disabled=!available.size;
      listBox.replaceChildren(el('p',{class:'wb-file-path'},'目录：',el('code',{},catalog.directory)),el('div',{class:'wb-actions'},selectAll,selectNone,selectionCount),entries.childElementCount?entries:el('div',{class:'wb-empty'},el('h4',{},'还没有压缩包'),el('p',{},'立即压缩、自动压缩及导入前自动备份会显示在这里。')),el('div',{class:'wb-actions'},remove));
      syncDeleteSelection();
    };
    refreshCatalog=async()=>{renderCatalog(await wb('data/backups'));};
    async function cancelScan(id){if(!id)return;try{await wb('data/import/cancel',{data:{id}});}catch{}}
    beginSelection=async(source,name=null)=>{
      if(activating)return null;
      const serial=++selectionSerial,previous=importId;importId=null;clearTimeout(importTimer);store('xgent-data-import-job',null);selectedName=name;currentSource=source;sourceText.textContent=source?'当前压缩包：'+source:'';
      for(const row of listBox.querySelectorAll('[data-archive-name]')){const selected=row.dataset.archiveName===name;row.classList.toggle('is-selected',selected);row.querySelector('.wb-backup-entry-select').setAttribute('aria-pressed',String(selected));}
      previewBox.replaceChildren();importProgress.replaceChildren(source?message('正在扫描 '+source+'…','loading'):message('请选择压缩包。','loading'));await cancelScan(previous);return serial;
    };
    async function selectStored(name){
      const serial=await beginSelection(name,name);if(serial==null)return;
      try{const job=await wb('data/import-stored',{data:{name,request_id:requestId()}});if(serial!==selectionSerial){await cancelScan(job.id);return;}importId=job.id;store('xgent-data-import-job',job.id);pollImport(job.id,serial);}
      catch(error){if(serial===selectionSerial)importProgress.replaceChildren(message(error.message));}
    }
    async function uploadFile(uploaded){
      const serial=await beginSelection(uploaded.name);if(serial==null)return;
      if(!/\.(zip|tar\.zst|tar\.gz|tar\.xz)$/i.test(uploaded.name)){importProgress.replaceChildren(message('请选择 ZIP、Zstd、XZ 或旧 TAR.GZ 压缩包。'));return;}
      const data=new FormData();data.append('file',uploaded);data.append('text','scan-instance-backup');data.append('idempotency_key',requestId());
      const xhr=new XMLHttpRequest();xhr.open('POST','/api/workbench/data/import');
      xhr.upload.onprogress=event=>{if(serial!==selectionSerial||!event.lengthComputable)return;importProgress.replaceChildren(el('p',{},'正在上传 · '+Math.floor(event.loaded/event.total*100)+'%'),el('progress',{max:event.total,value:event.loaded}));};
      xhr.onload=async()=>{let result={};try{result=JSON.parse(xhr.responseText);}catch{}if(serial!==selectionSerial){if(result.id)await cancelScan(result.id);return;}if(xhr.status!==200){importProgress.replaceChildren(message(result.error||'上传失败；当前数据未修改。'));return;}importId=result.id;store('xgent-data-import-job',result.id);pollImport(result.id,serial);};
      xhr.onerror=()=>{if(serial===selectionSerial)importProgress.replaceChildren(message('上传连接失败；当前数据未修改。'));};xhr.send(data);
    }
    function renderPreview(job){
      const preview=job.preview;if(!preview){previewBox.replaceChildren(message('此任务没有内容预览，请重新选择压缩包。'));return;}
      currentSource=currentSource||job.source_name;sourceText.textContent='当前压缩包：'+currentSource;
      const availableGroupsById=new Map((preview.groups||[]).map(item=>[item.id,item]));
      const availablePartById=new Map((preview.categories||[]).filter(item=>item.id!=='env'&&item.id!=='database').map(item=>[item.id,{...item,available:item.available!==false}]));
      const partNames=new Map(Object.entries(staticLabels));
      const estimatePartById=new Map((estimate.categories||[]).map(item=>[item.id,item]));
      for(const [id,item] of estimatePartById)partNames.set(id,item.label);
      for(const [id,item] of staticPartSpecs)partNames.set(id,item.label);
      for(const [id,item] of availablePartById)partNames.set(id,item.label);
      const getPartMeta=id=>availablePartById.get(id)||staticPartSpecs.get(id)||estimatePartById.get(id)||{id,label:partNames.get(id)||id,description:'',paths:[]};

      const specList=categories.length?categories:(catalog.group_specs||[]);
      const assignedPartIds=new Set();
      const buildRow=(base,allCats)=>{
        allCats.forEach(id=>assignedPartIds.add(id));
        const availParts=allCats.map(id=>availablePartById.get(id)).filter(Boolean);
        const selectableParts=availParts.filter(p=>!isWebBlocked(p.id));
        const blockedParts=availParts.filter(p=>isWebBlocked(p.id));
        return {
          ...base,
          all_categories:allCats,
          available_parts:availParts,
          selectable_parts:selectableParts,
          blocked_parts:blockedParts,
          categories:selectableParts.map(p=>p.id),
          available:availParts.length>0,
          selectable:selectableParts.length>0,
          file_count:availParts.reduce((s,p)=>s+(p.file_count||0),0),
          size:availParts.reduce((s,p)=>s+(p.size||0),0),
        };
      };
      const rows=specList.map(spec=>{
        const included=availableGroupsById.get(spec.id);availableGroupsById.delete(spec.id);
        return buildRow({...spec,...(included||{})},(spec.categories||[]).slice());
      });
      for(const extra of availableGroupsById.values()){
        const allCats=(extra.categories||[]).filter(id=>id!=='env'&&id!=='database');
        rows.push(buildRow(extra,allCats));
      }
      for(const [id,part] of availablePartById){
        if(assignedPartIds.has(id))continue;
        rows.push(buildRow({id,label:part.label||id,description:part.description||'',sensitive:!!part.sensitive},[id]));
      }

      const availableRows=rows.filter(item=>item.available);
      const selectableRows=rows.filter(item=>item.selectable);
      const allSelectableParts=selectableRows.flatMap(item=>item.selectable_parts);
      const allBlockedParts=availableRows.flatMap(item=>item.blocked_parts);
      const selectablePartIds=new Set(allSelectableParts.map(p=>p.id));
      const initialRec=(Array.isArray(preview.recommended_categories)&&preview.recommended_categories.length)
        ?expandLegacyIds(preview.recommended_categories).filter(id=>selectablePartIds.has(id))
        :(preview.recommended_groups||[]).flatMap(gid=>{const g=selectableRows.find(r=>r.id===gid);return g?g.selectable_parts.map(p=>p.id):[];});
      const defaultSelected=new Set(initialRec.length?initialRec:allSelectableParts.filter(p=>!p.advanced).map(p=>p.id));
      const selectedImportParts=new Set(defaultSelected);

      const groupInputs=new Map(),partInputs=new Map(),groupAvailNodes=new Map();
      const selectionSummary=el('strong',{class:'wb-import-selected-summary'}),warningText=el('p');
      const warning=el('div',{class:'wb-backup-overwrite-warning',role:'note'},
        el('strong',{},'只覆盖勾选的小类；被导入分类中的旧内容会删除，未勾选的内容全部保留。'),
        warningText,
        el('p',{},'可按大类一键全选，也可单独勾选任意可导入小类；标有“不可选 · 仅限终端”的项无法在网页导入。切换前自动备份；失败会尝试回滚。'));

      function partDetailBlock(part){
        const hasCurrent=part.current_item_count!=null||part.current_file_count!=null||part.current_size!=null;
        return el('details',{class:'wb-import-part-details'},
          el('summary',{},'查看覆盖范围与文件'),
          hasCurrent?el('p',{class:'wb-import-replacement'},
            '当前 '+(part.current_item_count!=null?part.current_item_count+' 条记录':(part.current_file_count||0)+' 个文件')+' / '+bytes(part.current_size||0)+
            ' → 导入 '+(part.file_count||0)+' 个文件 / '+bytes(part.size||0)+(part.item_count!=null?' ('+part.item_count+' 条记录)':'')):null,
          (part.replace_paths?.length||part.paths?.length)?el('p',{class:'wb-file-path'},'覆盖范围：'+(part.replace_paths||part.paths||[]).join(' · ')):null,
          part.entry_names?.length?el('p',{class:'wb-note'},'条目名称（不显示密钥值）：'+part.entry_names.join('、')):null,
          fileDetails(part));
      }

      const groups=el('div',{class:'wb-import-content-groups'});
      for(const item of rows){
        const groupInput=el('input',{type:'checkbox',disabled:!item.selectable,'data-import-category':item.id,'aria-label':'导入 '+item.label});
        groupInputs.set(item.id,groupInput);
        groupInput.onchange=()=>{
          if(!item.selectable)return;
          const checkAll=groupInput.checked;
          for(const p of item.selectable_parts){
            if(checkAll)selectedImportParts.add(p.id);
            else selectedImportParts.delete(p.id);
          }
          syncImport();
        };

        const availNode=el('span',{class:'wb-import-availability'},item.selectable?'':(item.available?'网页不可选（仅限终端导入）':'压缩包未包含'));
        groupAvailNodes.set(item.id,availNode);
        const groupHead=el('div',{class:'wb-import-group-head'},
          el('div',{class:'wb-import-group-title'},
            el('strong',{},item.label),
            item.sensitive&&item.selectable?el('span',{class:'wb-backup-sensitive'},'含敏感信息'):null),
          availNode);

        const isSingleSamePart=item.all_categories.length===1&&(getPartMeta(item.all_categories[0]).label===item.label);
        const cardChildren=[groupHead];
        if(item.description)cardChildren.push(el('p',{class:'wb-note wb-import-group-desc'},item.description));

        if(isSingleSamePart){
          const pid=item.all_categories[0],part=availablePartById.get(pid),blocked=isWebBlocked(pid);
          if(part&&blocked){
            cardChildren.push(el('div',{class:'wb-import-single-part','data-import-part':pid,'data-web-blocked':'true'},
              el('p',{class:'wb-note wb-import-blocked-note'},'网页端不可选：'+webBlockedReason(pid)+' 请在服务器终端运行 ./install.sh（菜单 12 数据迁移）。'),
              partDetailBlock(part)));
          }else if(part){
            cardChildren.push(el('div',{class:'wb-import-single-part','data-import-part':pid},partDetailBlock(part)));
          }else{
            cardChildren.push(el('p',{class:'wb-note wb-import-group-desc','data-import-part':pid},'此压缩包未包含此项，无法选择导入。'));
          }
        }else{
          const memberList=el('div',{class:'wb-import-members'});
          for(const pid of item.all_categories){
            const part=availablePartById.get(pid);
            const included=!!part;
            const blocked=isWebBlocked(pid);
            const canSelect=included&&!blocked;
            const meta=part||getPartMeta(pid);
            const partInput=el('input',{type:'checkbox',checked:canSelect&&selectedImportParts.has(pid),disabled:!canSelect,'data-import-part-checkbox':pid,'aria-label':'导入 '+meta.label});
            partInputs.set(pid,partInput);
            partInput.onchange=()=>{
              if(canSelect&&partInput.checked)selectedImportParts.add(pid);
              else selectedImportParts.delete(pid);
              syncImport();
            };
            const metaSummary=included
              ?((part.file_count||0)+' 个文件 · '+bytes(part.size||0)+(part.item_count!=null?' · '+part.item_count+' 条记录':''))
              :'';
            const stateLabel=blocked
              ?(included?'网页不可选':'未包含 · 仅限终端')
              :(included?'已包含':'未包含');
            const memberHead=el('div',{class:'wb-import-member-head'},
              el('label',{class:'wb-import-member-toggle'},
                partInput,
                el('span',{class:'wb-import-member-label'},meta.label),
                blocked?el('span',{class:'wb-import-web-blocked-badge'},'不可选 · 仅限终端')
                  :(meta.sensitive&&included?el('span',{class:'wb-backup-sensitive'},'敏感'):null)),
              el('div',{class:'wb-import-member-right'},
                metaSummary?el('span',{class:'wb-import-member-meta'},metaSummary):null,
                el('span',{class:'wb-import-member-state'+(blocked?' is-blocked':'')},stateLabel)));
            const memberClass='wb-import-member'+(blocked?' is-web-blocked':(included?'':' is-unavailable'));
            const descNode=blocked
              ?el('p',{class:'wb-note wb-import-member-desc wb-import-blocked-note'},
                  '网页端不可选：'+webBlockedReason(pid)+' 如需恢复，请在服务器终端运行 ./install.sh（菜单 12 数据迁移）。')
              :(meta.description&&included?el('p',{class:'wb-note wb-import-member-desc'},meta.description):null);
            const memberRow=el('div',{class:memberClass,'data-import-part':pid,'data-web-blocked':blocked?'true':'false','aria-disabled':String(!canSelect)},
              memberHead,
              descNode,
              included?partDetailBlock(part):null);
            memberList.append(memberRow);
          }
          if(item.available){
            cardChildren.push(memberList);
          }else{
            cardChildren.push(el('details',{class:'wb-import-group-details'},
              el('summary',{},'查看未包含的 '+item.all_categories.length+' 个小类'),
              memberList));
          }
        }

        const cardBox=el('div',{class:'wb-import-content-group'},...cardChildren);
        const rowClass='wb-import-select-row'+(item.selectable?'':(item.available?' is-web-blocked':' is-unavailable'));
        groups.append(el('div',{class:rowClass,'data-import-row':item.id,'aria-disabled':String(!item.selectable)},groupInput,cardBox));
      }

      const activate=button('确认覆盖并导入',async()=>{
        if(activating||importId!==job.id)return;
        const effective=effectiveSelection();
        if(!effective.length)return;
        const labels=allSelectableParts.filter(p=>selectedImportParts.has(p.id)).map(p=>p.label).join('、');
        if(!confirm('将停止服务，并覆盖 '+labels+'。这些分类中的旧内容会删除，不会合并。切换前会自动备份旧数据，随后重启服务（约 15～40 秒）。确认导入？'))return;
        activating=true;reconnectErrors=0;activate.disabled=true;file.disabled=true;
        for(const input of groupInputs.values())input.disabled=true;
        for(const input of partInputs.values())input.disabled=true;
        try{await wb('data/activate',{data:{id:job.id,categories:effective,confirm_replace:true}});previewBox.replaceChildren();pollImport(job.id,selectionSerial);}
        catch(error){activating=false;file.disabled=false;importProgress.replaceChildren(message(error.message));syncImport();}
      },'danger');

      function effectiveSelection(){return allSelectableParts.filter(p=>selectedImportParts.has(p.id)).map(p=>p.id);}
      function syncImport(){
        const selectedList=allSelectableParts.filter(p=>selectedImportParts.has(p.id));
        let touchedGroups=0;
        for(const item of rows){
          const gInput=groupInputs.get(item.id);
          const row=groups.querySelector('[data-import-row="'+item.id+'"]');
          const availNode=groupAvailNodes.get(item.id);
          const total=item.selectable_parts.length;
          const blockedCount=item.blocked_parts.length;
          const checkedCount=item.selectable_parts.filter(p=>selectedImportParts.has(p.id)).length;
          if(checkedCount>0)touchedGroups++;
          const allChecked=total>0&&checkedCount===total;
          const partial=checkedCount>0&&checkedCount<total;
          gInput.checked=allChecked;
          gInput.indeterminate=partial;
          gInput.disabled=activating||!item.selectable;
          row.classList.toggle('is-selected',checkedCount>0);
          row.classList.toggle('is-partial',partial);
          if(item.selectable){
            const selFiles=item.selectable_parts.reduce((s,p)=>s+(p.file_count||0),0);
            const selSize=item.selectable_parts.reduce((s,p)=>s+(p.size||0),0);
            const sizeText=selFiles+' 个文件 · '+bytes(selSize);
            if(blockedCount>0){
              availNode.textContent='已选 '+checkedCount+'/'+total+' 项（'+blockedCount+' 项网页不可选） · '+sizeText;
            }else{
              availNode.textContent=item.all_categories.length>1
                ?('已选 '+checkedCount+'/'+total+' 项 · '+sizeText)
                :sizeText;
            }
          }else if(item.available&&blockedCount>0){
            availNode.textContent='网页不可选（仅限终端导入）';
          }else{
            availNode.textContent='压缩包未包含';
          }
          for(const pid of item.all_categories){
            const pInput=partInputs.get(pid);
            if(!pInput)continue;
            const canSelect=availablePartById.has(pid)&&!isWebBlocked(pid);
            pInput.checked=canSelect&&selectedImportParts.has(pid);
            pInput.disabled=activating||!canSelect;
            const mRow=row.querySelector('[data-import-part="'+pid+'"]');
            if(mRow)mRow.classList.toggle('is-selected',pInput.checked);
          }
        }
        selectionSummary.textContent='已选导入 '+selectedList.length+' 项（'+touchedGroups+' 组） / 网页可导入 '+allSelectableParts.length+' 项 · '+bytes(selectedList.reduce((sum,p)=>sum+(p.size||0),0));
        warningText.textContent=selectedList.length
          ?('将覆盖：'+selectedList.map(p=>p.label).join('、'))
          :(allSelectableParts.length?'尚未选择导入部分；当前数据不会修改。':'此压缩包中的可用内容均仅限终端导入，无法在网页端导入；请在服务器终端运行 ./install.sh（菜单 12）。');
        activate.disabled=activating||!selectedList.length;
      }

      const chooseAll=()=>{if(activating)return;selectedImportParts.clear();allSelectableParts.forEach(p=>selectedImportParts.add(p.id));syncImport();};
      const chooseNone=()=>{if(activating)return;selectedImportParts.clear();syncImport();};
      const chooseDefault=()=>{if(activating)return;selectedImportParts.clear();defaultSelected.forEach(id=>selectedImportParts.add(id));syncImport();};

      const summaryTitle=allBlockedParts.length
        ?('网页可导入 '+allSelectableParts.length+' 项（'+selectableRows.length+' / '+rows.length+' 组）· '+allBlockedParts.length+' 项仅限终端 · 压缩包 '+bytes(preview.size))
        :('可导入 '+allSelectableParts.length+' 项（'+selectableRows.length+' / '+rows.length+' 组） · 压缩包 '+bytes(preview.size));
      const helperNote=allBlockedParts.length
        ?'大类可一键全选/取消，也可逐个勾选下方小类；未包含的项置灰不可选；本机部署凭据与运行会话在网页端锁定不可选，如需恢复请在服务器终端执行 ./install.sh（菜单 12）。'
        :'大类可一键全选/取消，也可逐个勾选下方小类；压缩包未包含的项置灰且不可选。';

      previewBox.replaceChildren(
        el('div',{class:'wb-import-summary'},
          el('strong',{},summaryTitle),
          el('span',{class:'wb-tag'},(preview.archive_format||'ZIP').toUpperCase())),
        warning,
        el('div',{class:'wb-backup-section-head'},
          el('h4',{},'选择需要导入的内容'),
          el('div',{class:'wb-actions'},
            button('全选可导入部分',chooseAll),
            button('全不选导入部分',chooseNone),
            button('默认选择',chooseDefault))),
        el('p',{class:'wb-note'},helperNote),
        groups,
        selectionSummary,
        activate);
      syncImport();
    }
    pollImport=async(id,serial)=>{
      clearTimeout(importTimer);if(serial!==selectionSerial)return;
      try{const job=await wb('data/status?id='+encodeURIComponent(id));if(serial!==selectionSerial)return;reconnectErrors=0;showProgress(importProgress,job);
        if(job.state==='ready'){renderPreview(job);return;}
        if(job.state==='failed'){activating=false;file.disabled=false;previewBox.replaceChildren();importProgress.append(message(job.error||'扫描或导入失败，原数据仍保留。'));return;}
        if(job.state==='cancelled'){store('xgent-data-import-job',null);return;}
        if(job.state==='completed'){activating=false;file.disabled=false;store('xgent-data-import-job',null);previewBox.replaceChildren(message('导入完成，所覆盖的旧内容已清理。','success'));await refreshCatalog();return;}
        importTimer=setTimeout(()=>pollImport(id,serial),800);
      }catch(error){
        if(activating){
          const msg=String(error?.message||'');
          if(/401|未登录|登录|unauthorized/i.test(msg)){
            activating=false;file.disabled=false;
            importProgress.replaceChildren(message('服务已重启，请刷新页面重新登录以查看结果。','success'),button('刷新页面',()=>window.location.reload(),'primary'));
            return;
          }
          reconnectErrors++;
          if(reconnectErrors<45){
            importProgress.replaceChildren(message('服务正在切换数据并重启（通常需要 15～40 秒），请勿关闭页面，就绪后自动更新…','loading'));
            importTimer=setTimeout(()=>pollImport(id,serial),2000);
            return;
          }
        }
        importProgress.replaceChildren(message('状态读取失败：'+error.message),button('重试读取状态',()=>pollImport(id,serial)));
        if(activating)importTimer=setTimeout(()=>pollImport(id,serial),3000);
      }
    };
    renderCatalog(catalog);
  }

  if(wantConfig){
    const pendingExport=stored('xgent-data-export-job');
    if(pendingExport){setExportBusy(true);setTimeout(()=>pollExport(pendingExport),0);}
  }
  if(wantRestore){
    const pendingImport=stored('xgent-data-import-job');
    if(pendingImport){importId=pendingImport;setTimeout(()=>pollImport(pendingImport,selectionSerial),0);}
  }
  const legacy=stored('xgent-data-job');
  if(legacy){
    store('xgent-data-job',null);
    wb('data/status?id='+encodeURIComponent(legacy)).then(job=>{
      if(job.kind==='export'&&wantConfig){store('xgent-data-export-job',legacy);setExportBusy(true);pollExport(legacy);}
      else if(job.kind!=='export'&&wantRestore){importId=legacy;store('xgent-data-import-job',legacy);pollImport(legacy,selectionSerial);}
    }).catch(()=>{});
  }
  if(viewMode==='config')return [configCard];
  if(viewMode==='restore')return [split];
  return [configCard,split];
}
