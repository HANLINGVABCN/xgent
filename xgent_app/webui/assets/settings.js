import {el,button,field,select,check,wb,api,message,tag,query,bytes,copyText,inlineState} from './components.js';
import {readPreference,writePreference} from './ui.js';
import {themePicker} from './theme-settings.js';
import {allowCredentialAutofill} from './input-policy.js';

window.addEventListener('xgent-response-mode-state',event=>{
  const sel=document.querySelector('#wb-page select[name="response_mode"]');
  if(!sel||sel.value!==sel.dataset.savedMode||!event.detail?.values?.response_mode)return;
  sel.value=event.detail.values.response_mode;sel.dataset.savedMode=sel.value;
});

function settingRow([key,label,type,wide],settings,notes){
  const control=type==='bool'?check(label,key,settings.values[key]):type==='select'?select(label,key,settings.options[key],settings.values[key]):field(label,key,settings.values[key],type);
  const input=control.querySelector('input,select');
  if(type==='number'&&input){
    input.min=(key==='global_depth'||key==='auto_retry_max_attempts')?'1':key==='memory_hot_budget_chars'?'200':'0';
    input.step='1';
    if(key==='smart_match_threshold')input.max='100';
    if(key==='auto_retry_max_attempts')input.max='20';
    if(key==='memory_hot_budget_chars')input.max='50000';
    if(key==='mcp_deferred_threshold')input.max='500';
  }
  if(key==='auto_retry_keywords'&&input)input.placeholder='429, 502, 503, RESOURCE_EXHAUSTED';
  return el('div',{class:'v3-row'+(wide?' is-stacked':'')},
    el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},label),el('p',{class:'v3-row-desc'},notes[key])),
    el('div',{class:'v3-row-ctl'+(type==='bool'?' is-toggle':type==='number'?' is-num':'')},control));
}

function sheetSection(title,subtitle,...children){
  return el('section',{class:'v3-section'},
    el('div',{class:'v3-section-head'},el('h2',{},title),subtitle?el('p',{},subtitle):null),
    el('div',{class:'v3-sheet'},...children));
}

export async function settingsView({logout,boot,state,render,dialog,closeDialog,submit,dirtyForm,confirmAction,refreshBootstrap,chatControls,setTheme,filter,card,actions,read,localFilters,detail,closeDetail,toolbar,managementModule}) {
  const settings=boot.settings;
  const tab=state.tab||filter('section')||'theme';
  const page=el('div',{class:'v3-panel','data-v3-tab':tab});
  const epoch=state.authEpoch;
  const deferredTasks=[];

  function lazyInto(host,build,loadingLabel='正在读取…'){
    page.dataset.deferredPanels='1';
    const placeholder=el('div',{class:'v3-sheet v3-sheet-pad'},message(loadingLabel,'loading'));
    host.append(placeholder);
    const task=Promise.resolve().then(build).then(nodes=>{
      if(epoch!==state.authEpoch)return;
      const list=Array.isArray(nodes)?nodes:[nodes];
      placeholder.replaceWith(...list);
    }).catch(error=>{
      if(epoch!==state.authEpoch||error.name==='AbortError')return;
      placeholder.replaceChildren(message(error.message),actions(button('重试',render)));
    });
    deferredTasks.push(task);
    page.deferredPanelsReady=Promise.allSettled(deferredTasks);
  }

  /* ===== 1. 常规与外观 ===== */
  if(tab==='theme'||tab==='appearance'){
    const currentMode=readPreference('xgent-theme','system');
    const themeSelect=select('明暗模式','theme',[{value:'light',label:'浅色'},{value:'dark',label:'深色'},{value:'system',label:'跟随系统'}],currentMode);
    themeSelect.classList.add('sr-only');
    themeSelect.querySelector('select').onchange=e=>setTheme(e.target.value);

    const modeCards=el('div',{class:'v3-mode-cards theme-mode-seg',role:'group','aria-label':'明暗模式'},
      ...[['light','浅色','明亮纯净纸面','v3-mode-light'],['dark','深色','深邃低眩光暗面','v3-mode-dark'],['system','跟随系统','随操作系统自动切换','v3-mode-system']].map(([val,label,sub,cls])=>
        el('button',{type:'button',class:'v3-mode-card'+(currentMode===val?' active':''),'data-theme-mode':val,'aria-pressed':String(currentMode===val),onclick:()=>setTheme(val)},
          el('span',{class:'v3-mode-thumb '+cls,'aria-hidden':'true'}),
          el('span',{class:'v3-mode-meta'},el('strong',{},label),el('small',{},sub)))));

    const reduce=check('减少界面动效','reduce',readPreference('xgent-reduce-motion')==='1');
    reduce.onchange=e=>{writePreference('xgent-reduce-motion',e.target.checked?'1':'0');document.body.classList.toggle('wb-reduce-motion',e.target.checked);};

    const themeSec=el('section',{class:'v3-section theme-settings-card'},
      el('div',{class:'v3-section-head'},el('h2',{},'外观与配色'),el('p',{},'切换明暗模式与六套专属色板，即点即生效。')),
      el('div',{class:'v3-sheet v3-sheet-pad'},
        themeSelect,
        modeCards,
        el('div',{class:'v3-divider'}),
        themePicker(),
        el('div',{class:'v3-divider'}),
        el('div',{class:'v3-inline-prefs'},
          el('div',{class:'v3-inline-pref-item'},el('span',{},'减少过渡动画与微动效'),reduce),
          button('重置详情栏宽度',()=>{writePreference('xgent-detail-width',null);document.documentElement.style.setProperty('--detail-width','440px');})
        )
      )
    );

    const fonts=window.XGentAppearance, fontForm=el('form',{class:'font-settings'});
    const fontKeys=[['web_message_font_size','消息字号','控制对话正文与代码可读大小'],['web_ui_font_size','界面字号','控制侧栏、按钮与表单基准字号'],['web_terminal_font_size','终端字号','控制网页终端等宽字符大小']];
    const fontRows=el('div',{class:'v3-sheet'});
    for(const [key,label,desc] of fontKeys){
      const control=field(label+'（px）',key,fonts.state.values[key],'number');
      const input=control.querySelector('input');[input.min,input.max]=fonts.limits[key];input.step='1';
      const slider=el('input',{type:'range',min:input.min,max:input.max,step:'1','aria-label':label+'滑块','data-font-key':key});
      slider.value=input.value;
      slider.oninput=()=>input.value=slider.value;
      input.oninput=()=>{if(input.checkValidity())slider.value=input.value;};
      fontRows.append(el('div',{class:'v3-row v3-font-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},label),el('p',{class:'v3-row-desc'},desc)),
        el('div',{class:'v3-font-ctl'},slider,control)));
    }
    const preview=el('div',{class:'font-preview'},'实时预览：中文排版、English、12345。',el('code',{},'  const ok = true;'));
    const feedback=el('div');
    fontRows.append(
      el('div',{class:'v3-sheet-pad-sm'},preview,feedback),
      el('div',{class:'v3-sheet-foot'},
        actions(
          button('恢复默认',()=>{for(const [key] of fontKeys)fontForm.elements[key].value=fonts.defaults[key];fontForm.querySelectorAll('[data-font-key]').forEach(s=>s.value=fonts.defaults[s.dataset.fontKey]);state.dirty=true;fonts.preview(fonts.defaults);}),
          button('取消预览',()=>{fonts.cancelPreview();for(const [key] of fontKeys)fontForm.elements[key].value=fonts.state.values[key];fontForm.querySelectorAll('[data-font-key]').forEach(s=>s.value=fonts.state.values[s.dataset.fontKey]);state.dirty=false;})
        ),
        el('button',{class:'wb-btn primary',type:'submit'},'保存字号'))
    );
    dirtyForm(fontForm);
    fontForm.addEventListener('input',()=>{const values={};for(const [key] of fontKeys){const n=Number(fontForm.elements[key].value),[min,max]=fonts.limits[key];if(Number.isInteger(n)&&n>=min&&n<=max)values[key]=n;}fonts.preview(values);});
    fontForm.onsubmit=e=>{e.preventDefault();submit(fontForm,async d=>{await fonts.save(Object.fromEntries(fontKeys.map(([key])=>[key,Number(d[key])])));feedback.replaceChildren(message('字号已保存，所有网页设备同步生效。','success'));});};
    fontForm.append(fontRows);
    const fontSec=el('section',{class:'v3-section'},
      el('div',{class:'v3-section-head'},el('h2',{},'排版字号'),el('p',{},'拖动即时预览，保存后同步至全部登录设备。')),
      fontForm);
    page.append(themeSec,fontSec);
    return page;
  }

  if(tab==='brand'){
    lazyInto(page,async()=>{
      const {brandingCard}=await managementModule('branding-settings');
      if(!window.XGentBranding.state.ready)await window.XGentBranding.refresh();
      return brandingCard({card,actions,state,submit,dirtyForm});
    });
    return page;
  }

  if(tab==='shortcuts'){
    const list=[
      ['Ctrl / ⌘ K','打开命令菜单','快速触发内置斜杠命令'],
      ['Ctrl / ⌘ F','全局历史搜索','跨全部对话与归档检索消息'],
      ['Enter','发送消息','桌面端直接发送（触屏始终换行）'],
      ['Shift / Alt + Enter','输入换行','在消息输入框内插入新行'],
      ['Esc','关闭浮层','关闭侧边详情栏、搜索框或弹窗'],
    ];
    page.append(sheetSection('键盘快捷键','覆盖常用对话与导航操作；生成期间仍可编辑草稿。',
      ...list.map(([k,t,d])=>el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},t),el('p',{class:'v3-row-desc'},d)),
        el('div',{class:'v3-row-ctl is-auto'},el('kbd',{},k))))));
    return page;
  }

  /* ===== 2. 模型与智能（对话 / Agent / 共享记忆） ===== */
  if(tab==='conversation'||tab==='agent'){
    const bwrapNote=settings.values.bwrap_available?'当前宿主机已检测到 bubblewrap (bwrap)，可按需开启隔离。':'当前宿主机未检测到 bubblewrap (bwrap)；非严格模式下将自动回退普通执行。';
    const notes={
      "response_mode":"三端共用流式开关；非流式等待完整结果。",
      "thinking_level":"选择模型思考深度；随模型能力生效。",
      "text_stitch_mode":"控制连续回复的拼接方式。",
      "global_depth":"参与后续请求的历史深度，不删记录。",
      "stream_timeout":"等待回复超时秒数；0 为自动策略。",
      "auto_retry_enabled":"尚未产出正文前命中下方关键词时自动退避重试。",
      "auto_retry_max_attempts":"单次请求最多自动重试次数（1–20）。",
      "auto_retry_keywords":"逗号或换行分隔，大小写不敏感。如 429, 502, 503, RESOURCE_EXHAUSTED。",
      "auto_micro_compact":"默认关闭。开启后在接近上下文窗口 72% 时零模型开销折叠早期超大工具输出（保留原输出文件路径与近期轮次）。",
      "auto_full_compress":"默认关闭。开启后在接近模型窗口 85% 时自动静默摘要压缩上下文并续接；关闭时永不私自触发压缩。",
      "openai_prompt_cache":"默认关闭。开启后向 OpenAI Chat Completions 附加稳定 prompt_cache_key（不支持的代理会自动剥离重试）。",
      "memory_budget_enabled":"默认关闭（全量注入全部结构化长期记忆）。仅在记忆条数极多需省 Token 时手动开启上限裁剪。",
      "memory_hot_budget_chars":"仅在开启「热记忆字符上限裁剪」后生效（200–50000 字符），超出条目自动转为按需 memory_search 检索。",
      "auto_memory_extract":"默认关闭。开启后每轮对话结束将在后台静默提炼长期偏好写入结构化记忆（自动过滤密钥）。",
      "agent_mode":"允许 Agent 按现有权限执行工具。",
      "agent_call_mode":"Tool call / 正则围栏；下一次新请求生效。",
      "agent_max_iterations":"单轮请求允许的最大 Agent 迭代次数。",
      "agent_command_timeout":"单条命令等待超时时间（秒）。",
      "smart_match_threshold":"命令智能匹配阈值，范围 0–100%。",
      "idle_message_interval":"空闲状态提示的间隔时间（秒）。",
      "agent_permission_mode":"全自动沿用原有行为；选择「写入与命令需人工确认」将在高危/写操作前弹出交互确认；选择「仅允许只读」将拦截所有写与命令。",
      "sandbox_mode":"默认关闭。开启后通过 Linux bubblewrap (bwrap) 将系统根目录只读挂载、仅放开工作区可写。"+bwrapNote,
      "sandbox_strict":"默认关闭。开启后若选择了 bwrap 沙箱但系统缺少 bwrap 程序，将直接拒绝裸执行。",
      "parallel_read_tools":"同轮连续多个只读工具（read/search/grep/memory_search/load_skill 等）自动并发执行，写操作串行隔离。",
      "mcp_deferred_threshold":"已接入 MCP 工具超过该数量时自动启用延迟检索（mcp_search_tools + mcp_call_tool）节省 Token；填 0 表示关闭延迟加载。",
    };
    const g1=tab==='agent'
      ?[['agent_mode','Agent 模式','bool'],['agent_call_mode','工具调用方式','select'],['agent_max_iterations','最大迭代次数','number']]
      :[['response_mode','回复方式','select'],['thinking_level','思考深度','select'],['text_stitch_mode','文本拼接方式','select'],['global_depth','记忆深度','number'],['stream_timeout','流式超时（秒）','number']];
    const g2=tab==='agent'
      ?[['agent_command_timeout','命令等待时间（秒）','number'],['smart_match_threshold','智能匹配阈值','number'],['idle_message_interval','空闲提示间隔（秒）','number']]
      :[['auto_retry_enabled','报错自动重试','bool'],['auto_retry_max_attempts','自动重试次数','number'],['auto_retry_keywords','触发重试的报错关键词','text',true]];
    const g3=tab==='agent'
      ?[['agent_permission_mode','工具权限分级','select'],['sandbox_mode','Linux bwrap 沙箱','select'],['sandbox_strict','缺少 bwrap 时拒绝裸执行','bool'],['parallel_read_tools','只读工具并发执行','bool'],['mcp_deferred_threshold','MCP 延迟加载阈值','number']]
      :[['auto_micro_compact','自动微压缩旧工具输出','bool'],['auto_full_compress','超限自动全量压缩','bool'],['openai_prompt_cache','OpenAI 前缀缓存键','bool']];
    const g4=tab==='conversation'
      ?[['memory_budget_enabled','热记忆字符上限裁剪','bool'],['memory_hot_budget_chars','热记忆注入上限（字符）','number'],['auto_memory_extract','回合后自动提炼记忆','bool']]
      :[];
    const fields=[...g1,...g2,...g3,...g4];
    const form=el('form',{class:'v3-stack'});
    const feedback=el('div');
    const saveFoot=el('div',{class:'v3-sheet-foot'},
      el('p',{class:'wb-note'},'保存后立即生效，不会中断正在执行的任务；所有自动切换/自动压缩/自动提炼均默认关闭。'),
      el('button',{type:'submit',class:'wb-btn primary'},'保存设置'));
    if(tab==='agent'){
      form.append(
        sheetSection('执行控制',null,...g1.map(s=>settingRow(s,settings,notes))),
        sheetSection('超时与匹配',null,...g2.map(s=>settingRow(s,settings,notes))),
        sheetSection('权限分级、沙箱与并发控制','按需开启人工审批（HITL）或 Linux bwrap 隔离，默认保持原有全自动行为。',...g3.map(s=>settingRow(s,settings,notes)),saveFoot),
        feedback
      );
    }else{
      form.append(
        sheetSection('回复与上下文',null,...g1.map(s=>settingRow(s,settings,notes))),
        sheetSection('报错自动重试',null,...g2.map(s=>settingRow(s,settings,notes))),
        sheetSection('上下文压缩与缓存（默认关闭）','全部由你手动决定是否开启；关闭状态绝不会自动裁剪或自动压缩你的上下文。',...g3.map(s=>settingRow(s,settings,notes))),
        sheetSection('长期记忆控制（默认全量保留）','基于 SQLite + FTS5 结构化存储，默认全量注入不裁剪；按需可开启热记忆上限或自动提炼。',...g4.map(s=>settingRow(s,settings,notes)),saveFoot),
        feedback
      );
    }
    const responseSelect=form.querySelector('select[name="response_mode"]');
    if(responseSelect){responseSelect.dataset.savedMode=responseSelect.value;responseSelect.setAttribute('aria-label','回复方式');}
    if(tab==='conversation'){
      const retryToggle=form.querySelector('input[name="auto_retry_enabled"]');
      const dependentRows=['auto_retry_max_attempts','auto_retry_keywords']
        .map(k=>form.querySelector(`[name="${k}"]`)?.closest('.v3-row'))
        .filter(Boolean);
      const syncRetryRows=()=>{
        const enabled=retryToggle?retryToggle.checked:true;
        dependentRows.forEach(row=>row.classList.toggle('is-muted',!enabled));
      };
      retryToggle?.addEventListener('change',syncRetryRows);
      syncRetryRows();
      const budgetToggle=form.querySelector('input[name="memory_budget_enabled"]');
      const budgetRow=form.querySelector('[name="memory_hot_budget_chars"]')?.closest('.v3-row');
      const syncBudgetRow=()=>{budgetRow?.classList.toggle('is-muted',!(budgetToggle&&budgetToggle.checked));};
      budgetToggle?.addEventListener('change',syncBudgetRow);
      syncBudgetRow();
    }
    if(tab==='agent'){
      const sbSelect=form.querySelector('select[name="sandbox_mode"]');
      const strictRow=form.querySelector('[name="sandbox_strict"]')?.closest('.v3-row');
      const syncSandboxRow=()=>{strictRow?.classList.toggle('is-muted',(sbSelect?.value||'off')==='off');};
      sbSelect?.addEventListener('change',syncSandboxRow);
      syncSandboxRow();
    }
    form.addEventListener('input',()=>feedback.replaceChildren());
    form.addEventListener('change',()=>feedback.replaceChildren());
    dirtyForm(form);
    form.onsubmit=e=>{e.preventDefault();submit(form,async d=>{
      const saved=await wb('settings',{data:{items:fields.map(([key,,type])=>({key,value:type==='number'?Number(d[key]):d[key]}))}});
      if(state.boot&&saved?.values)state.boot={...state.boot,settings:saved};
      if(responseSelect&&saved?.values?.response_mode){responseSelect.value=saved.values.response_mode;responseSelect.dataset.savedMode=responseSelect.value;}
      chatControls?.();
      feedback.replaceChildren(message('设置已保存','success'));
    });};
    page.append(form);
    if(tab==='agent'){
      page.append(sheetSection('安全边界与命令黑名单','Agent 与网页终端使用服务运行账号实际权限，并非沙箱隔离。',
        el('div',{class:'v3-row'},
          el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'命令拦截黑名单'),el('p',{class:'v3-row-desc'},'命中黑名单片段的命令将被拦截，可随时编辑或追加推荐规则。')),
          el('div',{class:'v3-row-ctl is-auto'},button('管理命令黑名单',()=>blacklistEditor({dialog,submit,dirtyForm,actions}))))));
    }
    return page;
  }

  if(tab==='memories'){
    lazyInto(page,async()=>{
      const {knowledgePage}=await managementModule('knowledge');
      const container=el('div',{class:'wb-memories-page'});
      const data=await read('memories');
      await knowledgePage(container,data,'memories',{state,filter,localFilters,render,detail,closeDetail,confirmAction,dialog,closeDialog,submit,dirtyForm,refreshBootstrap,toolbar});
      return [container];
    });
    return page;
  }

  /* ===== 3. 安全与访问（拆成 3 个清爽子页签） ===== */
  if(tab==='entry'||tab==='web'){
    const values=boot.web||{};
    const form=el('form');
    const netSheet=sheetSection('服务入口','控制 Web 界面、网页终端开关与监听入口。',
      el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'启用 Web Chat'),el('p',{class:'v3-row-desc'},'关闭后将失去当前管理界面，需通过 CLI 或 Telegram 重新开启。')),
        el('div',{class:'v3-row-ctl is-toggle'},check('启用 Web Chat','web_enabled',values.web_enabled!==false))),
      el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'启用网页终端'),el('p',{class:'v3-row-desc'},'允许认证用户在网页内直接打开服务器终端。')),
        el('div',{class:'v3-row-ctl is-toggle'},check('启用网页终端','terminal_enabled',values.terminal_enabled))),
      el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'监听端口'),el('p',{class:'v3-row-desc'},'仅监听 127.0.0.1，修改端口后当前连接会断开。')),
        el('div',{class:'v3-row-ctl is-num'},(()=>{const ctl=field('监听端口','web_port',values.web_port||8790,'number');const inp=ctl.querySelector('input');if(inp){inp.min='1';inp.max='65535';inp.step='1';}return ctl;})())),
      el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'公开 HTTPS 地址'),el('p',{class:'v3-row-desc'},'用于 Telegram 网页入口；留空使用本地地址。')),
        el('div',{class:'v3-row-ctl is-wide'},field('公开 HTTPS 地址','web_public_url',values.web_public_url||'','url'))),
      el('div',{class:'v3-sheet-foot'},
        el('span',{class:'wb-note'},'修改端口或关闭入口需要二次确认。'),
        el('button',{type:'submit',class:'wb-btn primary'},'应用 Web 配置'))
    );
    form.append(netSheet);
    dirtyForm(form);
    form.onsubmit=e=>{e.preventDefault();if(!confirm('确认修改 Web 服务配置？端口改变或关闭功能可能让当前页面断线、关闭终端。'))return;submit(form,async d=>{const response=await wb('settings/web',{data:{...d,web_port:Number(d.web_port),confirm:true}});form.append(message(response.reconnect?'已保存，服务正在调整。请使用新的地址重新连接。':'配置已保存并同步。','success'));if(!response.reconnect)await refreshBootstrap();});};

    const accountSheet=sheetSection('登录凭据与两步验证','管理访问密码、当前登录状态与 TOTP 验证器。',
      el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'访问密码'),el('p',{class:'v3-row-desc'},'修改密码将撤销全部网页登录并关闭网页终端。')),
        el('div',{class:'v3-row-ctl is-auto'},
          button('修改访问密码',()=>{
            const f=el('form',{},field('新密码','password','','password','至少 6 位，建议使用长且唯一的密码。'),field('再次输入','repeat','','password'),check('我知道这会让全部浏览器下线并关闭终端','confirm'),el('div',{class:'wb-actions'},el('button',{type:'submit',class:'wb-btn primary'},'保存并重新登录')));
            f.querySelectorAll('input[type=password]').forEach(n=>allowCredentialAutofill(n,'new-password'));dirtyForm(f);
            f.onsubmit=e=>{e.preventDefault();submit(f,async d=>{if(d.password!==d.repeat)throw new Error('两次密码不一致');if(d.password.length<6)throw new Error('密码至少 6 位');await wb('password',{data:{password:d.password,confirm:d.confirm}});f.reset();state.dirty=false;sessionStorage.clear();f.append(message('已修改，正在撤销会话并重新登录…','success'));setTimeout(()=>location.reload(),1000);});};
            dialog('修改 Web 密码',f);
          })
        )),
      el('div',{class:'v3-row'},
        el('div',{class:'v3-row-info'},el('span',{class:'v3-row-title'},'当前登录会话'),el('p',{class:'v3-row-desc'},'退出当前浏览器的登录状态，下次访问需重新验证密码。')),
        el('div',{class:'v3-row-ctl is-auto'},button('退出登录',logout,'danger'))
      )
    );
    const twoFaHost=el('div',{class:'v3-twofa-host'});
    page.append(form,accountSheet,twoFaHost);
    lazyInto(twoFaHost,async()=>{const {twoFactorCard}=await managementModule('two-factor');return twoFactorCard({card,dialog,closeDialog,submit});});
    return page;
  }

  if(tab==='devices'){
    lazyInto(page,async()=>{const {accessSecurityCards}=await managementModule('access-security');return accessSecurityCards({card,dialog,closeDialog,submit,mode:'devices'});});
    return page;
  }

  if(tab==='protection'){
    const grid=el('div',{class:'v3-protection-grid'});
    page.append(grid);
    lazyInto(grid,async()=>{const {accessSecurityCards}=await managementModule('access-security');return accessSecurityCards({card,dialog,closeDialog,submit,mode:'protection'});});
    return page;
  }

  /* ===== 4. 备份与运维 ===== */
  if(tab==='backup'||tab==='data'||tab==='restore'){
    page.classList.add('wb-data-page');
    const host=el('div',{class:'wb-data-layout'});
    page.append(host);
    const viewMode=tab==='restore'?'restore':'config';
    lazyInto(host,async()=>{const {dataBackupCards}=await managementModule('data-backups');return dataBackupCards({page,card,state,dirtyForm,viewMode});});
    return page;
  }

  if(tab==='health'){
    const topHost=el('div',{class:'v3-stack'});
    const botGrid=el('div',{class:'v3-two-col'});
    const diagHost=el('div',{class:'v3-stack'});
    page.append(topHost,botGrid,diagHost);
    lazyInto(topHost,async()=>{const {updateCard}=await managementModule('settings-updates');return updateCard({card,confirmAction});});
    lazyInto(botGrid,async()=>{
      const health=await api('/api/health');
      const channelCard=el('section',{class:'wb-card wb-health-card'},
        el('div',{class:'wb-card-head'},el('h3',{},'通道运行状态'),button('刷新状态',render)),
        el('dl',{class:'wb-health-list'},...Object.entries(health.components||{}).map(([name,v])=>el('div',{class:'wb-detail-row'},el('dt',{},name),el('dd',{},tag(v.state),v.error?message(v.error):null))))
      );
      diagHost.replaceChildren(el('details',{class:'wb-card wb-diagnostics'},el('summary',{},'查看详细健康数据 (JSON)'),el('pre',{class:'wb-pre'},JSON.stringify(health,null,2))));
      return [channelCard];
    });
    const opsCard=card('服务维护',el('p',{},'重启服务会短暂断开当前网页与终端连接，服务恢复后将自动重连。'),actions(
      button('重启服务',()=>confirmAction('重启服务','当前连接和终端可能被关闭。确认重启？',async()=>{location.hash='/chat';window.XGentChat?.command('/restart');}),'danger')
    ));
    opsCard.classList.add('wb-ops-card');
    botGrid.append(opsCard);

    /* ===== 运行日志与模型报错追踪（只读、已脱敏） ===== */
    const logSource=el('select',{'aria-label':'日志来源'},
      el('option',{value:'server'},'服务运行日志 (xgent_server.log)'),
      el('option',{value:'trace_errors'},'模型报错追踪 (trace)'));
    const logLevel=el('select',{'aria-label':'日志级别'},
      el('option',{value:'all'},'全部级别'),
      el('option',{value:'warning'},'仅警告与错误'),
      el('option',{value:'error'},'仅错误'));
    const logLimit=el('select',{'aria-label':'显示行数'},
      el('option',{value:'100'},'最近 100 行'),
      el('option',{value:'200',selected:true},'最近 200 行'),
      el('option',{value:'500'},'最近 500 行'));
    const logSearch=el('input',{type:'search',placeholder:'筛选日志关键词…','aria-label':'筛选日志关键词'});
    const autoCheck=check('自动刷新 (5s)','auto_refresh',false);
    const autoInput=autoCheck.querySelector('input');
    const logMeta=el('p',{class:'wb-note wb-log-meta'},'正在读取日志…');
    const logPre=el('pre',{class:'wb-pre wb-log-viewer',tabindex:'0','aria-label':'实时运行日志'},'');
    const logFeedback=el('div',{'aria-live':'polite'});
    let lastLogText='',logTimer=null,logTimerActive=false;
    const stopLogTimer=()=>{if(logTimer){clearInterval(logTimer);logTimer=null;}logTimerActive=false;};
    async function loadLogs({silent=false}={}){
      if(!logPre.isConnected){stopLogTimer();return;}
      logLevel.hidden=logSource.value!=='server';
      if(!silent){logMeta.textContent='正在读取日志…';logFeedback.replaceChildren();}
      try{
        const res=await wb('system/logs'+query({source:logSource.value,level:logLevel.value,q:logSearch.value.trim(),lines:logLimit.value}));
        if(!logPre.isConnected)return;
        const lines=res.lines||[];
        lastLogText=lines.join('\n');
        logMeta.textContent=`${res.path} · ${bytes(res.file_size)} · 显示 ${lines.length} / 匹配 ${res.matched} 行（扫描尾部 ${res.total_scanned} 行，已自动脱敏）`;
        logPre.replaceChildren();
        if(!lines.length){
          logPre.textContent=logSource.value==='trace_errors'?'最近未检测到模型报错记录。':'没有匹配的日志行。';
        }else{
          const frag=document.createDocumentFragment();
          for(const line of lines){
            const span=document.createElement('span');
            span.className='wb-log-line'+((line.includes(' - ERROR - ')||line.includes(' - CRITICAL - ')||logSource.value==='trace_errors')?' is-err':line.includes(' - WARNING - ')?' is-warn':'');
            span.textContent=line+'\n';
            frag.append(span);
          }
          logPre.append(frag);
          logPre.scrollTop=logPre.scrollHeight;
        }
      }catch(err){
        if(!logPre.isConnected)return;
        logFeedback.replaceChildren(message(err.message||'读取日志失败'));
      }
    }
    const refreshLogsBtn=button('刷新日志',()=>loadLogs());
    const copyLogsBtn=button('复制当前日志',async()=>{
      if(!lastLogText)return;
      try{await copyText(lastLogText);inlineState(logFeedback,'已复制当前显示的日志片段');}
      catch(e){logFeedback.replaceChildren(message(e.message));}
    });
    const dlLogsBtn=button('下载日志片段',()=>{
      if(!lastLogText)return;
      const url=URL.createObjectURL(new Blob([lastLogText+'\n'],{type:'text/plain;charset=utf-8'}));
      const a=el('a',{href:url,download:`xgent-${logSource.value}.log`});
      document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),10000);
    });
    logSource.onchange=logLevel.onchange=logLimit.onchange=()=>loadLogs();
    let logSearchTimer=null;
    logSearch.oninput=()=>{clearTimeout(logSearchTimer);logSearchTimer=setTimeout(()=>loadLogs(),250);};
    autoInput.onchange=()=>{
      stopLogTimer();
      if(autoInput.checked){
        logTimerActive=true;
        logTimer=setInterval(()=>{if(!logPre.isConnected){stopLogTimer();return;}if(!document.hidden&&logTimerActive)loadLogs({silent:true});},5000);
      }
    };
    const logCard=el('section',{class:'wb-card wb-log-card'},
      el('div',{class:'wb-card-head'},el('h3',{},'运行日志与最近报错'),actions(autoCheck,refreshLogsBtn,copyLogsBtn,dlLogsBtn)),
      el('div',{class:'wb-log-controls'},logSource,logLevel,logLimit,logSearch),
      logMeta,logFeedback,logPre
    );
    page.insertBefore(logCard,diagHost);
    loadLogs();
    return page;
  }

  return page;
}

async function blacklistEditor({dialog,submit,dirtyForm,actions}){
  const box=el('div',{},message('正在读取黑名单…','loading'));dialog('命令黑名单',box);
  try{
    let state=await wb('settings/blacklist');
    const form=el('form',{class:'wb-blacklist-form'},field('禁止片段（每行一条）','patterns',state.patterns.join('\n'),'textarea','命令包含这些片段时会被现有黑名单机制拦截；这不是沙箱。'));
    const input=form.querySelector('textarea');input.rows=10;input.setAttribute('aria-label','禁止片段（每行一条）');
    const recommended=el('details',{class:'wb-card'},el('summary',{},'推荐规则（不会自动启用）'),el('pre',{class:'wb-pre'},state.recommended.join('\n')),actions(button('追加推荐规则',()=>{input.value=Array.from(new Set([...input.value.split('\n').filter(Boolean),...state.recommended])).join('\n');input.dispatchEvent(new Event('input',{bubbles:true}));})));
    const feedback=el('div');form.append(recommended,feedback,actions(el('button',{type:'submit',class:'wb-btn primary'},'保存黑名单')));dirtyForm(form);
    form.onsubmit=e=>{e.preventDefault();const patterns=input.value.split('\n').map(s=>s.trim()).filter(Boolean);if(!patterns.length&&state.patterns.length&&!confirm('确认清空所有命令黑名单规则？'))return;submit(form,async()=>{state=await wb('settings/blacklist',{data:{patterns,revision:state.revision,confirm_clear:!patterns.length}});input.value=state.patterns.join('\n');feedback.replaceChildren(message('黑名单已保存','success'));});};box.replaceChildren(form);
  }catch(error){box.replaceChildren(message(error.message));}
}
