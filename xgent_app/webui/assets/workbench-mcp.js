/* MCP client management view: unified Form / JSON dual-mode authoring for stdio, HTTP, and SSE. */
import {el,button,message,empty,field,select,check,wb,download,tag,copyText,inlineState} from './components.js';
import {card,toolbar,actions} from './ui.js';

const REDACTED_SENTINEL = '__XGENT_REDACTED__';

const TRANSPORTS = [
  {value:'streamable_http', label:'远程 HTTP', sub:'Streamable HTTP'},
  {value:'sse', label:'远程 SSE', sub:'旧版 SSE'},
  {value:'stdio', label:'本地进程', sub:'stdio 命令'},
];

const TRANSPORT_ALIAS = {
  stdio: 'stdio',
  streamable_http: 'streamable_http',
  'streamable-http': 'streamable_http',
  streamablehttp: 'streamable_http',
  http: 'streamable_http',
  sse: 'sse',
};

function inferTransport(entry) {
  const raw = entry.transport ?? entry.type;
  if (raw != null && String(raw).trim()) {
    const mapped = TRANSPORT_ALIAS[String(raw).trim().toLowerCase()];
    if (!mapped) throw new Error(`不支持的传输方式：${raw}（仅支持 streamable_http / sse / stdio）`);
    return mapped;
  }
  if (entry.command) return 'stdio';
  if (entry.url) return 'streamable_http';
  return 'streamable_http';
}

function parseKvOrJson(text, sep, kindLabel) {
  const trimmed = String(text || '').trim();
  if (!trimmed) return {};
  if (trimmed.startsWith('{')) {
    let obj;
    try { obj = JSON.parse(trimmed); } catch (e) { throw new Error(`${kindLabel} JSON 格式错误：${e.message}`); }
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
      throw new Error(`${kindLabel}必须是 JSON 键值对对象`);
    }
    const out = {};
    for (const [k, v] of Object.entries(obj)) {
      const key = String(k || '').trim();
      if (!key) continue;
      if (v != null) out[key] = String(v);
    }
    return out;
  }
  const result = {};
  for (const rawLine of trimmed.split('\n')) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const idx = line.indexOf(sep);
    if (idx <= 0) throw new Error(`${kindLabel}格式无效（请用「${sep}」分隔，或直接粘贴 JSON 对象）：${line}`);
    const key = line.slice(0, idx).trim();
    const value = line.slice(idx + 1).trim();
    if (!key) throw new Error(`${kindLabel}缺少键名：${line}`);
    result[key] = value;
  }
  return result;
}

function parseFlexibleMcpJson(rawText, fallbackName = '') {
  let parsed;
  try { parsed = JSON.parse(String(rawText || '').trim()); }
  catch (e) { throw new Error(`JSON 格式无效：${e.message}`); }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('JSON 顶层必须是对象');
  }
  // 1. Standard {"mcpServers": {...}} or {"servers": {...}}
  if (parsed.mcpServers && typeof parsed.mcpServers === 'object' && !Array.isArray(parsed.mcpServers)) {
    const entries = Object.entries(parsed.mcpServers);
    if (!entries.length) throw new Error('mcpServers 不能为空');
    return {entries, wrapper: 'mcpServers'};
  }
  if (parsed.servers && typeof parsed.servers === 'object' && !Array.isArray(parsed.servers)) {
    const entries = Object.entries(parsed.servers);
    if (!entries.length) throw new Error('servers 不能为空');
    return {entries, wrapper: 'servers'};
  }
  // 2. Single server config object {"type":"sse","url":"..."}
  if ('command' in parsed || 'url' in parsed || 'transport' in parsed || 'type' in parsed) {
    const name = String(parsed.name || fallbackName || '').trim();
    return {entries: [[name, parsed]], wrapper: 'single'};
  }
  // 3. Bare map {"shellpilot": {"url": "..."}}
  const entries = Object.entries(parsed);
  if (entries.length && entries.every(([, v]) => v && typeof v === 'object' && !Array.isArray(v) && ('command' in v || 'url' in v || 'transport' in v || 'type' in v))) {
    return {entries, wrapper: 'map'};
  }
  throw new Error('未识别到 MCP 服务器配置，请提供 {"mcpServers": {...}} 或单个服务器 JSON 对象');
}

function targetSummary(srv) {
  if (srv.transport === 'stdio') {
    const args = (srv.args || []).join(' ');
    return args ? `${srv.command || ''} ${args}` : (srv.command || '');
  }
  return srv.url || '';
}

function transportLabel(transport) {
  return {stdio:'stdio', streamable_http:'Streamable HTTP', sse:'SSE'}[transport] || transport || 'stdio';
}

function schemaSampleJson(schema) {
  const props = schema && typeof schema === 'object' && schema.properties && typeof schema.properties === 'object'
    ? schema.properties : {};
  const required = new Set(Array.isArray(schema?.required) ? schema.required : []);
  const sample = {};
  const keys = Object.keys(props);
  const pickKeys = required.size ? keys.filter(k => required.has(k)) : keys.slice(0, 4);
  for (const key of pickKeys) {
    const def = props[key] || {};
    if ('default' in def) sample[key] = def.default;
    else if (Array.isArray(def.enum) && def.enum.length) sample[key] = def.enum[0];
    else if (def.type === 'number' || def.type === 'integer') sample[key] = 0;
    else if (def.type === 'boolean') sample[key] = false;
    else if (def.type === 'array') sample[key] = [];
    else if (def.type === 'object') sample[key] = {};
    else sample[key] = '';
  }
  return JSON.stringify(sample, null, 2);
}

function serverToEditableJson(srv) {
  const transport = srv.transport || 'streamable_http';
  const body = {transport};
  if (transport === 'stdio') {
    body.command = srv.command || '';
    body.args = Array.isArray(srv.args) ? srv.args : [];
    if (srv.cwd) body.cwd = srv.cwd;
    const envObj = {};
    for (const k of (srv.env_keys || [])) envObj[k] = REDACTED_SENTINEL;
    if (srv.env && typeof srv.env === 'object') Object.assign(envObj, srv.env);
    if (Object.keys(envObj).length) body.env = envObj;
  } else {
    body.url = srv.url || '';
    const hdrObj = {};
    for (const k of (srv.header_keys || [])) hdrObj[k] = REDACTED_SENTINEL;
    if (srv.headers && typeof srv.headers === 'object') Object.assign(hdrObj, srv.headers);
    if (Object.keys(hdrObj).length) body.headers = hdrObj;
  }
  body.enabled = srv.enabled !== false;
  body.timeout = Number(srv.timeout || 60);
  if (Array.isArray(srv.disabled_tools) && srv.disabled_tools.length) {
    body.disabled_tools = srv.disabled_tools;
  }
  const name = srv.name || 'my-mcp';
  return JSON.stringify({mcpServers: {[name]: body}}, null, 2);
}

export async function mcpSection(page, data, ctx) {
  const {filter,render,detail,confirmAction,showError,errorOr,localFilters} = ctx;
  const items = data.items || [];
  const summary = data.summary || {configured:items.length,enabled:0,connected:0,total_tools:0,enabled_tools:0};

  const searchInput = el('input',{
    type:'search',
    'aria-label':'搜索 MCP 服务器、地址、命令或工具',
    placeholder:'搜索 MCP 服务器、地址、命令或工具…',
  });
  searchInput.value = filter('mcpQuery') || '';
  const summaryNote = el('span',{class:'wb-note',role:'status'});
  const pageFeedback = el('div');

  const refreshAllBtn = button('刷新全部', async () => {
    refreshAllBtn.disabled = true; refreshAllBtn.textContent = '刷新中…';
    pageFeedback.replaceChildren();
    try {
      await wb('mcp/refresh', {data:{}});
      await render();
    } catch (e) {
      pageFeedback.replaceChildren(message(e.message));
    } finally {
      refreshAllBtn.disabled = false; refreshAllBtn.textContent = '刷新全部';
    }
  });

  const actionGroup = el('div',{class:'wb-toolbar-actions'},
    items.length ? refreshAllBtn : null,
    button('导入 / 导出', () => mcpImportExport(ctx)),
    button('添加 MCP 服务器', () => mcpServerForm(null, ctx), 'primary')
  );

  page.append(toolbar(searchInput, summaryNote, actionGroup), pageFeedback);

  const grid = el('div',{class:'wb-grid wb-provider-list wb-mcp-list'});

  function openToolsDetail(initialSrv) {
    let currentSrv = initialSrv;
    const box = el('div',{class:'wb-mcp-tools-detail'});

    function paintDrawer(srv) {
      currentSrv = srv;
      box.replaceChildren();
      const tools = srv.tools || [];
      const enabledCount = tools.filter(t => t.enabled).length;
      const statusText = srv.connected
        ? `已连接（${srv.protocol_version || 'MCP'}）· 已启用 ${enabledCount} / ${tools.length} 个工具`
        : `未连接 · 已缓存 ${tools.length} 个工具`;

      const headerNote = el('p',{class:'wb-note'}, `${srv.name} · ${transportLabel(srv.transport)} · ${statusText}`);
      const feedback = el('div');

      const refreshBtn = button('刷新工具', async () => {
        refreshBtn.disabled = true; refreshBtn.textContent = '正在连接…';
        feedback.replaceChildren();
        try {
          const res = await wb('mcp/refresh', {data:{name:srv.name}});
          if (!res.ok) feedback.replaceChildren(message(res.error || '连接失败'));
          if (res.server) paintDrawer(res.server);
          render();
        } catch (e) { feedback.replaceChildren(message(e.message)); }
        finally { refreshBtn.disabled = false; refreshBtn.textContent = '刷新工具'; }
      });

      const batchToggle = (enableAll) => async () => {
        feedback.replaceChildren();
        try {
          const res = await wb('mcp/toggle', {data:{name:srv.name, all_tools:true, enabled:enableAll}});
          if (res.server) paintDrawer(res.server);
          render();
        } catch (e) { feedback.replaceChildren(message(e.message)); }
      };

      box.append(
        headerNote,
        actions(
          refreshBtn,
          tools.length ? button('全部启用', batchToggle(true)) : null,
          tools.length ? button('全部禁用', batchToggle(false)) : null,
        ),
        feedback
      );

      if (srv.last_error) box.append(message(srv.last_error));

      if (!tools.length) {
        box.append(empty(
          '暂无已发现工具',
          srv.enabled ? '点击上方「刷新工具」连接服务器并拉取工具列表。' : '该服务器已停用，启用后可拉取工具列表。'
        ));
        return;
      }

      const filterInput = el('input',{type:'search',placeholder:'筛选工具名称或说明…','aria-label':'筛选工具'});
      const list = el('div',{class:'wb-mcp-tool-items'});

      for (const tool of tools) {
        const row = el('div',{class:'wb-card wb-mcp-tool-item'});
        row.dataset.toolSearch = [tool.name, tool.wire_name, tool.description, tool.params_brief].join(' ').toLowerCase();

        const toggleLabel = check(tool.name, 'tool_' + tool.name, !!tool.enabled);
        const checkbox = toggleLabel.querySelector('input');
        checkbox.onchange = async () => {
          checkbox.disabled = true;
          try {
            const res = await wb('mcp/toggle', {data:{name:srv.name, tool:tool.name, enabled:checkbox.checked}});
            if (res.server) {
              currentSrv = res.server;
              const nowEnabled = (res.server.tools || []).filter(t => t.enabled).length;
              headerNote.textContent = `${res.server.name} · ${transportLabel(res.server.transport)} · ` +
                (res.server.connected ? `已连接（${res.server.protocol_version || 'MCP'}）· 已启用 ${nowEnabled} / ${tools.length} 个工具` : `已启用 ${nowEnabled} / ${tools.length} 个工具`);
            }
            inlineState(row, checkbox.checked ? '已启用该工具' : '已禁用该工具');
            render();
          } catch (e) {
            checkbox.checked = !checkbox.checked;
            showError(row, e);
          } finally { checkbox.disabled = false; }
        };

        const wireCode = el('code',{
          class:'wb-mcp-wire-name',
          title:'点击复制 Tool call 完整名称',
          onclick:()=>copyText(tool.wire_name).then(()=>inlineState(row,'已复制工具名称')).catch(()=>{}),
        }, tool.wire_name);

        // Online single-tool live tester
        const trySample = schemaSampleJson(tool.inputSchema);
        const tryArea = el('textarea',{
          class:'wb-mcp-try-args',
          rows:4,
          spellcheck:'false',
          'aria-label':`${tool.name} 试调 JSON 参数`,
        });
        tryArea.value = trySample;
        const tryOut = el('div',{class:'wb-mcp-try-result','aria-live':'polite'});
        const tryRunBtn = button('执行试调', async () => {
          let parsedArgs;
          try {
            const raw = tryArea.value.trim();
            parsedArgs = raw ? JSON.parse(raw) : {};
            if (!parsedArgs || typeof parsedArgs !== 'object' || Array.isArray(parsedArgs)) {
              throw new Error('参数必须是 JSON 对象，例如 {}');
            }
          } catch (e) {
            tryOut.replaceChildren(message('参数 JSON 无效：' + e.message));
            return;
          }
          tryRunBtn.disabled = true; tryRunBtn.textContent = '执行中…';
          tryOut.replaceChildren(message('正在调用 MCP 工具…', 'loading'));
          try {
            const res = await wb('mcp/call', {data:{name:srv.name, tool:tool.name, arguments:parsedArgs}});
            const badge = message(
              `${res.is_error ? '工具返回错误标记' : '调用成功'} · 耗时 ${res.elapsed_seconds}s`,
              res.is_error ? 'error' : 'success'
            );
            const blocks = [badge];
            if (res.text) {
              blocks.push(el('pre',{class:'wb-pre wb-mcp-try-output'}, res.text));
            }
            if (res.raw_json && (!res.text || res.raw_json !== res.text)) {
              blocks.push(el('details',{class:'wb-mcp-schema'},
                el('summary',{}, res.text ? '查看原始 JSON 返回' : '返回结果 (JSON)'),
                el('pre',{class:'wb-pre wb-mcp-try-output'}, res.raw_json)
              ));
            }
            tryOut.replaceChildren(...blocks);
          } catch (e) {
            tryOut.replaceChildren(message(e.message || '工具调用失败'));
          } finally {
            tryRunBtn.disabled = false; tryRunBtn.textContent = '执行试调';
          }
        }, 'primary');
        if (!srv.enabled || !tool.enabled) {
          tryRunBtn.title = !srv.enabled ? '服务器已停用，启用后可试调' : '工具已禁用，启用后可试调';
        }
        const tryDetails = el('details',{class:'wb-mcp-schema wb-mcp-try'},
          el('summary',{},'在线试调此工具'),
          el('div',{class:'wb-mcp-try-body'},
            el('p',{class:'wb-note'},'输入 JSON 参数对象后点击执行，会真实调用远端/本地 MCP 工具（结果自动脱敏）。'),
            tryArea,
            actions(tryRunBtn, button('重置示例参数', () => { tryArea.value = trySample; tryOut.replaceChildren(); })),
            tryOut
          )
        );

        row.append(
          el('div',{class:'wb-mcp-tool-head'}, toggleLabel, wireCode),
          tool.description ? el('p',{class:'wb-mcp-tool-desc'}, tool.description) : null,
          el('p',{class:'wb-note wb-mcp-tool-params'}, '参数：' + (tool.params_brief || '(无参数)')),
          el('details',{class:'wb-mcp-schema'},
            el('summary',{},'查看参数 Schema'),
            el('pre',{class:'wb-pre'}, JSON.stringify(tool.inputSchema || {}, null, 2))
          ),
          tryDetails
        );
        list.append(row);
      }

      filterInput.oninput = () => {
        const q = filterInput.value.trim().toLowerCase();
        for (const item of list.children) item.hidden = !item.dataset.toolSearch.includes(q);
      };
      box.append(filterInput, list);
    }

    paintDrawer(currentSrv);
    detail(`MCP 工具 · ${initialSrv.name}`, box);
  }

  for (const srv of items) {
    const target = targetSummary(srv);
    const secretBadges = [];
    if (srv.env_keys?.length) secretBadges.push(el('span',{class:'wb-tag'},`env: ${srv.env_keys.length} 项`));
    if (srv.header_keys?.length) secretBadges.push(el('span',{class:'wb-tag'},`headers: ${srv.header_keys.length} 项`));

    const cardNode = el('section',{class:'wb-card wb-mcp-card'});
    const switchWrap = check('', 'enabled', !!srv.enabled);
    switchWrap.classList.add('wb-mcp-card-switch');
    const switchInput = switchWrap.querySelector('input');
    switchInput.setAttribute('aria-label', `${srv.enabled ? '停用' : '启用'} ${srv.name}`);
    switchInput.onchange = async () => {
      switchInput.disabled = true;
      try {
        await wb('mcp/toggle', {data:{name:srv.name, enabled:switchInput.checked}});
        await render();
      } catch (e) {
        switchInput.checked = !switchInput.checked;
        showError(cardNode, e);
      } finally { switchInput.disabled = false; }
    };

    cardNode.append(
      el('div',{class:'wb-mcp-card-head'},
        el('h3',{}, srv.name),
        switchWrap
      ),
      el('p',{class:'wb-provider-url',title:target}, target || '(未配置目标)'),
      el('div',{class:'wb-provider-badges'},
        el('span',{class:'wb-tag'}, transportLabel(srv.transport)),
        srv.enabled ? tag(srv.status || 'idle') : tag('disabled'),
        ...secretBadges,
        el('span',{class:'wb-provider-count'},
          srv.tool_count ? `启用 ${srv.enabled_tool_count} / ${srv.tool_count} 个工具` : '尚未拉取工具'
        )
      )
    );

    if (srv.last_error) {
      cardNode.append(el('p',{class:'wb-note wb-mcp-error'}, '最近错误：' + srv.last_error));
    }

    const refreshBtn = button('刷新工具', errorOr(cardNode, async () => {
      refreshBtn.disabled = true; refreshBtn.textContent = '连接中…';
      try {
        const res = await wb('mcp/refresh', {data:{name:srv.name}});
        if (!res.ok) throw new Error(res.error || '连接失败');
        inlineState(cardNode, `已连接，发现 ${res.server?.tool_count ?? 0} 个工具`);
        await render();
      } finally { refreshBtn.disabled = false; refreshBtn.textContent = '刷新工具'; }
    }));
    if (!srv.enabled) refreshBtn.disabled = true;

    const toolsBtn = button(
      srv.tool_count ? `工具列表 (${srv.tool_count})` : '工具列表',
      () => openToolsDetail(srv)
    );

    cardNode.append(
      el('div',{class:'wb-provider-controls'}, actions(refreshBtn, toolsBtn)),
      el('div',{class:'wb-card-footer'},
        actions(
          button('编辑', () => mcpServerForm(srv, ctx, {initialTab:'form'})),
          button('编辑 JSON', () => mcpServerForm(srv, ctx, {initialTab:'json'})),
        ),
        button('删除', () => confirmAction(
          '删除 MCP 服务器',
          `删除「${srv.name}」后将断开其连接并移除保存的环境变量或请求头。确认删除？`,
          () => wb('mcp/delete', {data:{name:srv.name, confirm:true}})
        ), 'danger')
      )
    );

    cardNode.dataset.mcpSearch = [
      srv.name, srv.transport, target,
      ...(srv.tools || []).map(t => `${t.name} ${t.description || ''}`),
    ].join(' ').toLowerCase();
    grid.append(cardNode);
  }

  const filterServers = (save = true) => {
    if (save) localFilters({mcpQuery: searchInput.value});
    const q = searchInput.value.trim().toLowerCase();
    let visible = 0;
    for (const row of grid.children) {
      row.hidden = !row.dataset.mcpSearch.includes(q);
      if (!row.hidden) visible++;
    }
    summaryNote.textContent =
      `${visible} / ${summary.configured} 台 · 已连接 ${summary.connected} · 可用工具 ${summary.enabled_tools}`;
  };
  searchInput.oninput = () => filterServers();
  filterServers(false);

  if (items.length) {
    page.append(grid);
  } else {
    page.append(empty(
      '连接第一个 MCP 服务器',
      '支持直接粘贴标准 mcpServers JSON 配置，或按表单填写远程 HTTP／SSE 与本地 stdio 命令。',
      actions(
        button('粘贴 JSON 添加', () => mcpServerForm(null, ctx, {initialTab:'json'}), 'primary'),
        button('表单填写添加', () => mcpServerForm(null, ctx, {initialTab:'form'}))
      )
    ));
  }
  return page;
}

export function mcpServerForm(server, ctx, {initialTab = 'form'} = {}) {
  const {state,render,dialog,closeDialog,submit,dirtyForm,showError} = ctx;
  const isEdit = !!server;
  const s = server || {
    name:'', transport:'streamable_http', enabled:true, timeout:60,
    command:'', args:[], cwd:'', url:'', env_keys:[], header_keys:[], disabled_tools:[],
  };

  let activeTab = initialTab === 'json' ? 'json' : 'form';
  let currentTransport = s.transport || 'streamable_http';
  const envRemoveSet = new Set();
  const headerRemoveSet = new Set();

  // --- Top mode switcher: 表单 vs JSON / 配置文件 ---
  const tabFormBtn = el('button',{type:'button',class:'wb-mcp-seg-btn',role:'tab'}, isEdit ? '表单编辑' : '表单填写');
  const tabJsonBtn = el('button',{type:'button',class:'wb-mcp-seg-btn',role:'tab'}, isEdit ? '编辑 JSON 文件' : '粘贴 JSON / 文件');
  const modeBar = el('div',{class:'wb-mcp-seg',role:'tablist','aria-label':'配置录入方式'}, tabFormBtn, tabJsonBtn);

  // --- Form Panel ---
  // 1. Transport picker FIRST ("先选方式")
  const transportBtns = new Map();
  const transportGrid = el('div',{class:'wb-mcp-transport-grid',role:'radiogroup','aria-label':'连接方式'});
  const hiddenTransport = el('input',{type:'hidden',name:'transport',value:currentTransport});
  for (const opt of TRANSPORTS) {
    const btn = el('button',{
      type:'button',
      class:'wb-mcp-transport-btn',
      role:'radio',
      'data-transport':opt.value,
      onclick:() => { setTransport(opt.value); form.dispatchEvent(new Event('input',{bubbles:true})); },
    }, el('strong',{}, opt.label), el('span',{}, opt.sub));
    transportBtns.set(opt.value, btn);
    transportGrid.append(btn);
  }

  // 2. Basic row: Name + Enabled switch
  const nameField = field('服务器名称', 'name', s.name, 'text');
  nameField.querySelector('input').placeholder = '如 shellpilot、github、filesystem';
  const enabledField = check('启用', 'enabled', s.enabled !== false);
  enabledField.classList.add('wb-mcp-inline-switch');
  const basicRow = el('div',{class:'wb-mcp-basic-row'}, nameField, enabledField);

  // 3. Secret key chip builders
  function buildKeyChips(keys, removeSet, labelText) {
    if (!keys || !keys.length) return null;
    const chips = el('div',{class:'wb-mcp-key-chips'});
    for (const k of keys) {
      const chip = el('button',{
        type:'button',
        class:'wb-mcp-chip',
        title:'点击标记移除，再次点击取消',
        onclick:() => {
          if (removeSet.has(k)) { removeSet.delete(k); chip.classList.remove('is-removed'); }
          else { removeSet.add(k); chip.classList.add('is-removed'); }
          state.dirty = true;
        },
      }, el('span',{}, k), el('span',{class:'wb-mcp-chip-x','aria-hidden':'true'}, '×'));
      chips.append(chip);
    }
    return el('div',{class:'wb-mcp-secret-keys'}, el('span',{class:'wb-note'}, labelText), chips);
  }

  // 4. Remote (streamable_http / sse) fields
  const urlField = field('服务地址（URL）', 'url', s.url || '', 'url', '同时支持 https:// 与 http://（遇到 301/302 自动保持 POST）');
  urlField.querySelector('input').placeholder = 'https://example.com/mcp';
  const headerChips = buildKeyChips(s.header_keys, headerRemoveSet, '已保存请求头（不回显明文；点 × 标记移除）：');
  const headersField = field(
    s.header_keys?.length ? '新增 / 更新请求头' : '请求头（可选）',
    'headers_text',
    '',
    'textarea',
    '每行 Key: Value（如 Authorization: Bearer xxx），或直接粘贴 JSON 对象；未列出的已保存项保持不变。'
  );
  headersField.querySelector('textarea').rows = 3;
  headersField.querySelector('textarea').placeholder = 'Authorization: Bearer your-token';
  const remoteSection = el('div',{class:'wb-mcp-transport-section'}, urlField, headerChips, headersField);

  // 5. Stdio fields
  const cmdField = field('启动命令（command）', 'command', s.command || '', 'text');
  cmdField.querySelector('input').placeholder = '如 npx、uvx、python3 或可执行文件路径';
  const argsField = field('命令参数（每行一个）', 'args', (s.args || []).join('\n'), 'textarea', '按参数数组直接启动，不经过 Shell 拼接。');
  argsField.querySelector('textarea').rows = 3;
  argsField.querySelector('textarea').placeholder = '-y\n@modelcontextprotocol/server-filesystem\n/path';
  const envChips = buildKeyChips(s.env_keys, envRemoveSet, '已保存环境变量（不回显明文；点 × 标记移除）：');
  const envField = field(
    s.env_keys?.length ? '新增 / 更新环境变量' : '环境变量（可选）',
    'env_text',
    '',
    'textarea',
    '每行 KEY=VALUE，或直接粘贴 JSON 对象；未列出的已保存项保持不变。'
  );
  envField.querySelector('textarea').rows = 3;
  envField.querySelector('textarea').placeholder = 'API_KEY=your-secret';
  const stdioSection = el('div',{class:'wb-mcp-transport-section'}, cmdField, argsField, envChips, envField);

  // 6. Collapsible advanced options
  const timeoutField = field('调用超时（秒）', 'timeout', s.timeout ?? 60, 'number', '范围 5–600 秒');
  const timeoutInput = timeoutField.querySelector('input');
  timeoutInput.min = '5'; timeoutInput.max = '600'; timeoutInput.step = '1';
  const cwdField = field('工作目录（cwd，可选）', 'cwd', s.cwd || '', 'text', '留空使用默认工作目录');
  const clearHeadersField = s.header_keys?.length ? check('清空全部已保存请求头', 'clear_headers', false) : null;
  const clearEnvField = s.env_keys?.length ? check('清空全部已保存环境变量', 'clear_env', false) : null;
  const advBody = el('div',{class:'wb-mcp-adv-body'}, timeoutField, cwdField, clearHeadersField, clearEnvField);
  const advDetails = el('details',{class:'wb-mcp-adv'}, el('summary',{},'高级选项（超时 / 目录 / 清空密钥）'), advBody);

  const securityNote = el('p',{class:'wb-note wb-mcp-security-note'});

  const formPanel = el('div',{class:'wb-mcp-panel'},
    el('div',{class:'wb-mcp-section-label'}, '连接方式'),
    transportGrid,
    hiddenTransport,
    basicRow,
    remoteSection,
    stdioSection,
    advDetails,
    securityNote
  );

  // --- JSON / File Panel ---
  const jsonFileInput = el('input',{type:'file',accept:'.json,application/json',hidden:true});
  const jsonArea = el('textarea',{
    name:'json_config',
    class:'wb-mcp-json-editor',
    rows:11,
    spellcheck:'false',
    placeholder:'{\n  "mcpServers": {\n    "shellpilot": {\n      "type": "sse",\n      "url": "https://example.com/sse",\n      "headers": {\n        "Authorization": "Bearer your-token"\n      }\n    }\n  }\n}',
  });
  const jsonStatus = el('p',{class:'wb-note wb-mcp-json-status'});
  const jsonToolsBar = el('div',{class:'wb-mcp-json-bar'},
    button('从 .json 文件载入', () => jsonFileInput.click()),
    button('格式化', () => {
      try {
        const obj = JSON.parse(jsonArea.value);
        jsonArea.value = JSON.stringify(obj, null, 2);
        updateJsonPreview();
      } catch (e) { jsonStatus.textContent = '⚠️ JSON 格式无效：' + e.message; }
    }),
    button('复制 JSON', () => copyText(jsonArea.value).then(() => { jsonStatus.textContent = '已复制到剪贴板'; }).catch(() => {})),
    isEdit ? button('下载脱敏配置', () => {
      try { download(`${s.name || 'mcp'}.json`, JSON.parse(jsonArea.value)); }
      catch { jsonStatus.textContent = '⚠️ 当前 JSON 格式有误，无法下载'; }
    }) : null
  );
  jsonFileInput.onchange = async () => {
    if (!jsonFileInput.files[0]) return;
    jsonArea.value = await jsonFileInput.files[0].text();
    jsonFileInput.value = '';
    state.dirty = true;
    updateJsonPreview();
  };
  const jsonHint = el('p',{class:'wb-note'},
    isEdit
      ? `编辑配置文件模式：保留 "${REDACTED_SENTINEL}" 会原样保留已保存密钥；修改为新值会更新密钥；删除该键会移除对应密钥。`
      : '支持直接粘贴标准 mcpServers JSON（单台或多台）或单个服务器对象；切回「表单填写」可可视化微调。'
  );
  const jsonPanel = el('div',{class:'wb-mcp-panel'}, jsonFileInput, jsonToolsBar, jsonArea, jsonStatus, jsonHint);

  // --- Shared test result + footer ---
  const testResultBox = el('div',{class:'wb-mcp-test-result'});
  const testBtn = button('测试连接并拉取工具', () => runTest());
  const submitBtn = el('button',{class:'wb-btn primary',type:'submit'}, '保存配置');
  const form = el('form',{class:'wb-mcp-form'},
    modeBar,
    formPanel,
    jsonPanel,
    testResultBox,
    el('div',{class:'wb-mcp-dialog-footer'},
      testBtn,
      el('div',{class:'wb-actions'}, button('取消', closeDialog), submitBtn)
    )
  );

  function setTransport(value) {
    currentTransport = value;
    hiddenTransport.value = value;
    for (const [k, btn] of transportBtns.entries()) {
      const active = k === value;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-checked', String(active));
    }
    const isStdio = value === 'stdio';
    stdioSection.hidden = !isStdio;
    remoteSection.hidden = isStdio;
    cwdField.hidden = !isStdio;
    if (clearEnvField) clearEnvField.hidden = !isStdio;
    if (clearHeadersField) clearHeadersField.hidden = isStdio;
    securityNote.textContent = isStdio
      ? '本地 stdio 进程将使用服务器运行账号的实际权限执行，不提供沙箱；请仅接入可信命令。'
      : '远程 HTTP／SSE 同时支持 https:// 与 http://；请求头密钥仅写入服务器，不会明文回显。';
  }

  function buildFormPayload() {
    const transport = currentTransport;
    const payload = {
      name: (nameField.querySelector('input').value || '').trim(),
      transport,
      enabled: !!enabledField.querySelector('input').checked,
      timeout: Number(timeoutInput.value || 60),
    };
    if (transport === 'stdio') {
      payload.command = (cmdField.querySelector('input').value || '').trim();
      payload.args = String(argsField.querySelector('textarea').value || '').split('\n').map(v => v.trim()).filter(Boolean);
      payload.cwd = (cwdField.querySelector('input').value || '').trim();
      payload.clear_env = !!(clearEnvField && clearEnvField.querySelector('input').checked);
      if (envRemoveSet.size) payload.remove_env_keys = [...envRemoveSet];
      const envMap = parseKvOrJson(envField.querySelector('textarea').value, '=', '环境变量');
      if (Object.keys(envMap).length) payload.env = envMap;
    } else {
      payload.url = (urlField.querySelector('input').value || '').trim();
      payload.clear_headers = !!(clearHeadersField && clearHeadersField.querySelector('input').checked);
      if (headerRemoveSet.size) payload.remove_header_keys = [...headerRemoveSet];
      const hdrMap = parseKvOrJson(headersField.querySelector('textarea').value, ':', '请求头');
      if (Object.keys(hdrMap).length) payload.headers = hdrMap;
    }
    return payload;
  }

  function syncFormToJson() {
    let payload;
    try { payload = buildFormPayload(); }
    catch {
      payload = {
        name: (nameField.querySelector('input').value || s.name || '').trim(),
        transport: currentTransport,
        enabled: !!enabledField.querySelector('input').checked,
        timeout: Number(timeoutInput.value || 60),
        command: (cmdField.querySelector('input').value || '').trim(),
        args: String(argsField.querySelector('textarea').value || '').split('\n').map(v => v.trim()).filter(Boolean),
        cwd: (cwdField.querySelector('input').value || '').trim(),
        url: (urlField.querySelector('input').value || '').trim(),
      };
    }
    const keptEnvKeys = (s.env_keys || []).filter(k => !envRemoveSet.has(k) && !payload.clear_env);
    const keptHdrKeys = (s.header_keys || []).filter(k => !headerRemoveSet.has(k) && !payload.clear_headers);
    jsonArea.value = serverToEditableJson({
      ...s,
      ...payload,
      env_keys: keptEnvKeys,
      header_keys: keptHdrKeys,
    });
    updateJsonPreview();
  }

  function applyJsonEntryToForm(entryName, entry) {
    const t = inferTransport(entry);
    setTransport(t);
    if (entryName) nameField.querySelector('input').value = entryName;
    if ('enabled' in entry) enabledField.querySelector('input').checked = entry.enabled !== false;
    if (entry.timeout != null) timeoutInput.value = String(entry.timeout);
    if (t === 'stdio') {
      cmdField.querySelector('input').value = entry.command || '';
      argsField.querySelector('textarea').value = Array.isArray(entry.args) ? entry.args.join('\n') : '';
      cwdField.querySelector('input').value = entry.cwd || '';
      const env = entry.env && typeof entry.env === 'object' ? entry.env : {};
      const newLines = [];
      for (const [k, v] of Object.entries(env)) {
        if (String(v) !== REDACTED_SENTINEL) newLines.push(`${k}=${v}`);
      }
      envField.querySelector('textarea').value = newLines.join('\n');
      envRemoveSet.clear();
      for (const k of (s.env_keys || [])) {
        if (!(k in env)) envRemoveSet.add(k);
      }
    } else {
      urlField.querySelector('input').value = entry.url || '';
      const headers = entry.headers && typeof entry.headers === 'object' ? entry.headers : {};
      const newLines = [];
      for (const [k, v] of Object.entries(headers)) {
        if (String(v) !== REDACTED_SENTINEL) newLines.push(`${k}: ${v}`);
      }
      headersField.querySelector('textarea').value = newLines.join('\n');
      headerRemoveSet.clear();
      for (const k of (s.header_keys || [])) {
        if (!(k in headers)) headerRemoveSet.add(k);
      }
    }
    // Sync chip visual states
    formPanel.querySelectorAll('.wb-mcp-chip').forEach(chip => {
      const key = chip.firstChild?.textContent;
      const removed = envRemoveSet.has(key) || headerRemoveSet.has(key);
      chip.classList.toggle('is-removed', removed);
    });
  }

  function buildPayloadFromSingleJson(entryName, entry) {
    const t = inferTransport(entry);
    const name = String(entryName || s.name || '').trim();
    const payload = {
      name,
      transport: t,
      enabled: entry.enabled !== undefined ? !!entry.enabled : s.enabled !== false,
      timeout: Number(entry.timeout ?? s.timeout ?? 60),
    };
    if (Array.isArray(entry.disabled_tools)) payload.disabled_tools = entry.disabled_tools;
    if (t === 'stdio') {
      payload.command = String(entry.command || '').trim();
      payload.args = Array.isArray(entry.args) ? entry.args.map(String) : [];
      payload.cwd = String(entry.cwd || '').trim();
      const env = entry.env && typeof entry.env === 'object' ? entry.env : {};
      payload.env = env;
      if (isEdit && s.env_keys?.length) {
        payload.remove_env_keys = s.env_keys.filter(k => !(k in env));
      }
    } else {
      payload.url = String(entry.url || '').trim();
      const headers = entry.headers && typeof entry.headers === 'object' ? entry.headers : {};
      payload.headers = headers;
      if (isEdit && s.header_keys?.length) {
        payload.remove_header_keys = s.header_keys.filter(k => !(k in headers));
      }
    }
    return payload;
  }

  function updateJsonPreview() {
    if (activeTab !== 'json') return;
    const raw = jsonArea.value.trim();
    if (!raw) {
      jsonStatus.textContent = '粘贴标准 mcpServers JSON 或点击上方「从 .json 文件载入」。';
      testBtn.disabled = false;
      submitBtn.textContent = '保存配置';
      return;
    }
    try {
      const {entries} = parseFlexibleMcpJson(raw, s.name || nameField.querySelector('input').value);
      if (entries.length === 1) {
        const [ename, entry] = entries[0];
        const t = inferTransport(entry);
        const target = t === 'stdio' ? (entry.command || '(未填 command)') : (entry.url || '(未填 url)');
        jsonStatus.textContent = `已识别 1 台服务器：${ename || '（请在 JSON 中补全名称）'} · ${transportLabel(t)} · ${target}`;
        testBtn.disabled = false;
        submitBtn.textContent = '保存配置';
      } else if (isEdit) {
        jsonStatus.textContent = `⚠️ 编辑单台服务器时，JSON 只能包含 1 个服务器对象（当前检测到 ${entries.length} 个）。`;
        testBtn.disabled = true;
        submitBtn.textContent = '保存配置';
      } else {
        const names = entries.map(([n]) => n).slice(0, 4).join('、') + (entries.length > 4 ? '…' : '');
        jsonStatus.textContent = `已识别 ${entries.length} 台服务器（${names}）— 保存将合并导入全部配置。`;
        testBtn.disabled = true;
        submitBtn.textContent = `导入 ${entries.length} 台服务器`;
      }
    } catch (e) {
      jsonStatus.textContent = '⚠️ ' + e.message;
      testBtn.disabled = false;
      submitBtn.textContent = '保存配置';
    }
  }
  jsonArea.oninput = updateJsonPreview;

  function switchTab(nextTab) {
    if (nextTab === activeTab) return;
    testResultBox.replaceChildren();
    if (nextTab === 'json') {
      // Sync current form inputs into JSON editor unless adding fresh with empty form & existing JSON
      const hasFormInput = isEdit || nameField.querySelector('input').value.trim() || urlField.querySelector('input').value.trim() || cmdField.querySelector('input').value.trim();
      if (hasFormInput || !jsonArea.value.trim()) {
        if (hasFormInput) syncFormToJson();
      }
    } else {
      // Switching JSON -> Form: if JSON has 1 valid server, populate form cleanly!
      if (jsonArea.value.trim()) {
        try {
          const {entries} = parseFlexibleMcpJson(jsonArea.value, s.name || nameField.querySelector('input').value);
          if (entries.length === 1) applyJsonEntryToForm(entries[0][0], entries[0][1]);
        } catch {
          // Keep existing form fields untouched if JSON is half-typed
        }
      }
    }
    activeTab = nextTab;
    paintTabVisibility();
  }

  function paintTabVisibility() {
    const isJson = activeTab === 'json';
    tabFormBtn.classList.toggle('active', !isJson);
    tabFormBtn.setAttribute('aria-selected', String(!isJson));
    tabJsonBtn.classList.toggle('active', isJson);
    tabJsonBtn.setAttribute('aria-selected', String(isJson));
    formPanel.hidden = isJson;
    jsonPanel.hidden = !isJson;
    if (isJson) {
      updateJsonPreview();
    } else {
      testBtn.disabled = false;
      submitBtn.textContent = '保存配置';
    }
  }

  tabFormBtn.onclick = () => switchTab('form');
  tabJsonBtn.onclick = () => switchTab('json');

  async function runTest() {
    testBtn.disabled = true; testBtn.textContent = '正在连接…'; testResultBox.replaceChildren();
    try {
      let connection;
      if (activeTab === 'json') {
        const {entries} = parseFlexibleMcpJson(jsonArea.value, s.name || nameField.querySelector('input').value);
        if (entries.length !== 1) throw new Error('多服务器批量 JSON 请直接保存导入后再逐台刷新测试');
        connection = buildPayloadFromSingleJson(entries[0][0], entries[0][1]);
      } else {
        connection = buildFormPayload();
      }
      const res = await wb('mcp/test', {data:{name:server?.name, connection}});
      const serverTitle = res.server_info?.name
        ? `${res.server_info.name}${res.server_info.version ? ' ' + res.server_info.version : ''}`
        : 'MCP 服务器';
      testResultBox.append(
        message(`连接成功：${serverTitle} · 协议 ${res.protocol_version} · 发现 ${res.tools.length} 个工具（${res.elapsed_seconds}s）`, 'success')
      );
      if (res.tools.length) {
        const preview = el('ul',{class:'wb-mcp-preview-tools'});
        for (const t of res.tools.slice(0, 15)) {
          preview.append(el('li',{}, el('code',{}, t.name), t.description ? ` — ${t.description}` : ''));
        }
        if (res.tools.length > 15) preview.append(el('li',{class:'wb-note'}, `… 共 ${res.tools.length} 个工具`));
        testResultBox.append(preview);
      }
    } catch (e) {
      showError(testResultBox, e);
    } finally {
      testBtn.disabled = false;
      testBtn.textContent = '测试连接并拉取工具';
    }
  }

  // Initialize state
  setTransport(currentTransport);
  if (isEdit) jsonArea.value = serverToEditableJson(s);
  paintTabVisibility();

  dirtyForm(form);
  form.onsubmit = e => {
    e.preventDefault();
    submit(form, async () => {
      if (activeTab === 'json') {
        const {entries} = parseFlexibleMcpJson(jsonArea.value, s.name || nameField.querySelector('input').value);
        if (entries.length > 1) {
          if (isEdit) throw new Error('编辑单台服务器时，JSON 只能包含 1 个服务器');
          const configObj = {mcpServers: Object.fromEntries(entries)};
          await wb('mcp/import', {data:{config:configObj, mode:'merge', confirm:true}});
        } else {
          const [ename, entry] = entries[0];
          const payload = buildPayloadFromSingleJson(ename, entry);
          if (!payload.name) throw new Error('请在 JSON 中提供服务器名称（例如 {"mcpServers": {"my-mcp": {...}}}）');
          await wb('mcp/save', {data:{...payload, create:!isEdit, original_name:server?.name}});
        }
      } else {
        const payload = buildFormPayload();
        await wb('mcp/save', {data:{...payload, create:!isEdit, original_name:server?.name}});
      }
      state.dirty = false;
      closeDialog();
      await render();
    });
  };

  dialog(isEdit ? `编辑 MCP：${server.name}` : '添加 MCP 服务器', form);
}

export function mcpImportExport(ctx) {
  const {render,dialog,closeDialog} = ctx;
  const box = el('div',{},
    el('p',{class:'wb-note'},'兼容标准 mcpServers JSON 格式（Claude Desktop / Cursor / Antigravity / ShellPilot 等）。合并导入时脱敏占位符不会覆盖已有密钥；默认导出不含明文密钥。')
  );
  const modeSelect = select('导入方式', 'mode', [
    {value:'merge',label:'合并导入（新增或更新同名服务器，保留其他项）'},
    {value:'replace',label:'覆盖导入（替换全部 MCP 服务器）'},
  ], 'merge');
  const configField = field('粘贴 JSON 配置', 'config', '', 'textarea', '示例：{"mcpServers":{"demo":{"type":"sse","url":"https://..."}}}');
  const textarea = configField.querySelector('textarea');
  textarea.rows = 9;
  textarea.spellcheck = false;
  const fileInput = el('input',{type:'file',accept:'.json,application/json','aria-label':'选择 MCP JSON 配置文件'});
  fileInput.onchange = async () => {
    if (fileInput.files[0]) textarea.value = await fileInput.files[0].text();
  };
  const errors = el('div');

  box.append(
    modeSelect,
    configField,
    fileInput,
    errors,
    actions(
      button('确认导入', async () => {
        errors.replaceChildren();
        try {
          const parsed = JSON.parse(textarea.value);
          const mode = modeSelect.querySelector('select').value;
          const confirmMsg = mode === 'replace'
            ? '覆盖导入会移除未包含在 JSON 中的现有 MCP 服务器，确认继续？'
            : '合并导入 MCP 配置并更新同名服务器？';
          if (!confirm(confirmMsg)) return;
          await wb('mcp/import', {data:{config:parsed, mode, confirm:true}});
          textarea.value = '';
          closeDialog();
          await render();
        } catch (e) { errors.replaceChildren(message(e.message)); }
      }, 'primary'),
      button('导出脱敏配置', async () => {
        errors.replaceChildren();
        try { download('xgent-mcp-servers.json', await wb('mcp/export', {data:{include_secrets:false}})); }
        catch (e) { errors.replaceChildren(message(e.message)); }
      }),
      button('导出含密钥配置', async () => {
        errors.replaceChildren();
        if (!confirm('导出的文件包含明文环境变量和请求头（可能含 API Token）。确认下载并妥善保管？')) return;
        try { download('xgent-mcp-servers-private.json', await wb('mcp/export', {data:{include_secrets:true, confirm:true}})); }
        catch (e) { errors.replaceChildren(message(e.message)); }
      }, 'danger')
    )
  );
  dialog('MCP 批量导入与导出', box);
}
