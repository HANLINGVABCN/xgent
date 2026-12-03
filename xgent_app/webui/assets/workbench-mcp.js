/* MCP client management view: stdio, Streamable HTTP, and legacy SSE servers. */
import {el,button,message,empty,field,select,check,formData,wb,download,tag,copyText,inlineState} from './components.js';
import {card,toolbar,actions} from './ui.js';

const TRANSPORT_OPTIONS = [
  {value:'stdio',label:'stdio（本地进程）'},
  {value:'streamable_http',label:'Streamable HTTP'},
  {value:'sse',label:'SSE（旧版）'},
];

function parseKvLines(text, sep, kindLabel) {
  const result = {};
  for (const rawLine of String(text || '').split('\n')) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const idx = line.indexOf(sep);
    if (idx <= 0) throw new Error(`${kindLabel}格式无效（需用「${sep}」分隔）：${line}`);
    const key = line.slice(0, idx).trim();
    const value = line.slice(idx + 1).trim();
    if (!key) throw new Error(`${kindLabel}缺少键名：${line}`);
    result[key] = value;
  }
  return result;
}

function targetSummary(srv) {
  if (srv.transport === 'stdio') {
    const args = (srv.args || []).join(' ');
    return args ? `${srv.command || ''} ${args}` : (srv.command || '');
  }
  return srv.url || '';
}

function transportBadge(transport) {
  const labels = {stdio:'stdio',streamable_http:'Streamable HTTP',sse:'SSE'};
  return el('span',{class:'wb-tag'},labels[transport] || transport || 'stdio');
}

export async function mcpSection(page, data, ctx) {
  const {state,filter,render,detail,confirmAction,dialog,closeDialog,submit,dirtyForm,showError,errorOr,localFilters} = ctx;
  const items = data.items || [];
  const summary = data.summary || {configured:items.length,enabled:0,connected:0,total_tools:0,enabled_tools:0};

  const searchInput = el('input',{
    type:'search',
    'aria-label':'搜索 MCP 服务器、地址、命令或工具',
    placeholder:'搜索 MCP 服务器、地址、命令或工具…',
  });
  searchInput.value = filter('mcpQuery') || '';
  const summaryNote = el('span',{class:'wb-note',role:'status'});

  page.append(toolbar(searchInput, summaryNote));

  const grid = el('div',{class:'wb-grid wb-provider-list wb-mcp-list'});

  function openToolsDetail(srv) {
    const box = el('div',{class:'wb-mcp-tools-detail'});
    const headerNote = el('p',{class:'wb-note'},
      `${srv.name} · ${srv.transport === 'stdio' ? 'stdio' : srv.transport} · ` +
      (srv.connected ? `已连接（协议 ${srv.protocol_version || 'MCP'}）` : '当前未连接（点击刷新连接以拉取最新工具）')
    );
    const refreshBtn = button('刷新工具列表', async () => {
      refreshBtn.disabled = true; refreshBtn.textContent = '正在连接…';
      try {
        const res = await wb('mcp/refresh', {data:{name:srv.name}});
        if (!res.ok) showError(box, new Error(res.error || '连接失败'));
        if (res.server) openToolsDetail(res.server);
        render();
      } catch (e) { showError(box, e); }
      finally { refreshBtn.disabled = false; refreshBtn.textContent = '刷新工具列表'; }
    });
    box.append(headerNote, actions(refreshBtn));

    if (srv.last_error) box.append(message(srv.last_error));

    const tools = srv.tools || [];
    if (!tools.length) {
      box.append(empty('暂无已发现工具', srv.enabled ? '点击上方「刷新工具列表」连接 MCP 服务器并发现可用工具。' : '该服务器已停用，启用后可拉取工具列表。'));
      detail(`MCP 工具 · ${srv.name}`, box);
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
          await wb('mcp/toggle', {data:{name:srv.name,tool:tool.name,enabled:checkbox.checked}});
          inlineState(row, checkbox.checked ? '已启用该工具' : '已禁用该工具');
          render();
        } catch (e) {
          checkbox.checked = !checkbox.checked;
          showError(row, e);
        } finally { checkbox.disabled = false; }
      };

      const wireCode = el('code',{class:'wb-mcp-wire-name',title:'点击复制 Tool call 完整名称',onclick:()=>copyText(tool.wire_name).then(()=>inlineState(row,'已复制工具名称')).catch(()=>{})}, tool.wire_name);
      row.append(
        el('div',{class:'wb-mcp-tool-head'}, toggleLabel, wireCode),
        tool.description ? el('p',{class:'wb-mcp-tool-desc'}, tool.description) : null,
        el('p',{class:'wb-note wb-mcp-tool-params'}, '参数：' + (tool.params_brief || '(无参数)')),
        el('details',{class:'wb-mcp-schema'},
          el('summary',{},'查看参数 Schema'),
          el('pre',{class:'wb-pre'}, JSON.stringify(tool.inputSchema || {}, null, 2))
        )
      );
      list.append(row);
    }

    filterInput.oninput = () => {
      const q = filterInput.value.trim().toLowerCase();
      for (const item of list.children) item.hidden = !item.dataset.toolSearch.includes(q);
    };
    box.append(filterInput, list);
    detail(`MCP 工具 · ${srv.name} (${tools.length})`, box);
  }

  for (const srv of items) {
    const target = targetSummary(srv);
    const secretBadges = [];
    if (srv.env_keys?.length) secretBadges.push(el('span',{class:'wb-tag'},`env: ${srv.env_keys.length} 项`));
    if (srv.header_keys?.length) secretBadges.push(el('span',{class:'wb-tag'},`headers: ${srv.header_keys.length} 项`));

    const cardNode = card(
      srv.name,
      el('p',{class:'wb-provider-url',title:target}, target || '(未配置目标)'),
      el('div',{class:'wb-provider-badges'},
        transportBadge(srv.transport),
        tag(srv.enabled ? 'enabled' : 'disabled'),
        srv.enabled ? tag(srv.status || 'idle') : null,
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
      refreshBtn.disabled = true; refreshBtn.textContent = '正在连接…';
      try {
        const res = await wb('mcp/refresh', {data:{name:srv.name}});
        if (!res.ok) throw new Error(res.error || '连接失败');
        inlineState(cardNode, `已连接，发现 ${res.server?.tool_count ?? 0} 个工具`);
        await render();
      } finally { refreshBtn.disabled = false; refreshBtn.textContent = '刷新工具'; }
    }));
    if (!srv.enabled) refreshBtn.disabled = true;

    const toggleBtn = button(srv.enabled ? '停用' : '启用', errorOr(cardNode, async () => {
      toggleBtn.disabled = true;
      try {
        await wb('mcp/toggle', {data:{name:srv.name,enabled:!srv.enabled}});
        await render();
      } finally { toggleBtn.disabled = false; }
    }));

    const toolsBtn = button(
      srv.tool_count ? `工具列表 (${srv.tool_count})` : '工具列表',
      () => openToolsDetail(srv)
    );

    cardNode.append(
      el('div',{class:'wb-provider-controls'}, actions(toggleBtn, refreshBtn, toolsBtn)),
      el('div',{class:'wb-card-footer'},
        button('编辑配置', () => mcpServerForm(srv, ctx)),
        button('删除', () => confirmAction(
          '删除 MCP 服务器',
          `删除「${srv.name}」后将断开其连接并移除保存的环境变量或请求头。确认删除？`,
          () => wb('mcp/delete', {data:{name:srv.name,confirm:true}})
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
      `${visible} / ${summary.configured} 个服务器 · 已启用 ${summary.enabled} · 已连接 ${summary.connected} · 可用工具 ${summary.enabled_tools}`;
  };
  searchInput.oninput = () => filterServers();
  filterServers(false);

  if (items.length) {
    page.append(grid);
  } else {
    page.append(empty(
      '连接第一个 MCP 服务器',
      '支持本地 stdio 进程、远程 Streamable HTTP 与旧版 SSE。配置并启用后，Tool call 与正则围栏模式均可调用其工具。',
      actions(
        button('添加 MCP 服务器', () => mcpServerForm(null, ctx), 'primary'),
        button('导入 mcpServers JSON', () => mcpImportExport(ctx))
      )
    ));
  }
  return page;
}

export function mcpServerForm(server, ctx) {
  const {state,render,dialog,closeDialog,submit,dirtyForm,showError} = ctx;
  const s = server || {
    name:'', transport:'stdio', enabled:true, timeout:60,
    command:'', args:[], cwd:'', url:'', env_keys:[], header_keys:[],
  };

  const nameField = field('服务器名称', 'name', s.name, 'text', '字母/数字开头，可含点、下划线和短横线，用于生成工具前缀。');
  const transportField = select('传输方式', 'transport', TRANSPORT_OPTIONS, s.transport || 'stdio');
  const timeoutField = field('调用超时（秒）', 'timeout', s.timeout ?? 60, 'number', '范围 5–600 秒。');
  const timeoutInput = timeoutField.querySelector('input');
  timeoutInput.min = '5'; timeoutInput.max = '600'; timeoutInput.step = '1';
  const enabledField = check('启用该 MCP 服务器', 'enabled', s.enabled !== false);

  // stdio section
  const cmdField = field('启动命令（command）', 'command', s.command || '', 'text', '例如：npx、uvx、python3 或可执行文件绝对路径。');
  const argsField = field('命令参数（每行一个）', 'args', (s.args || []).join('\n'), 'textarea', '按参数数组逐行传入，不经过 Shell 拼接。');
  const cwdField = field('工作目录（可选）', 'cwd', s.cwd || '', 'text', '留空使用默认工作目录。');
  const envExistingBox = el('div',{class:'wb-mcp-secret-keys'});
  const envRemoveSet = new Set();
  if (s.env_keys?.length) {
    envExistingBox.append(el('span',{class:'wb-note'},'已保存环境变量（不回显明文；勾选即在保存时移除）：'));
    const chips = el('div',{class:'wb-mcp-key-chips'});
    for (const k of s.env_keys) {
      const box = check(`移除 ${k}`, 'rm_env_' + k, false);
      box.querySelector('input').onchange = e => { if (e.target.checked) envRemoveSet.add(k); else envRemoveSet.delete(k); };
      chips.append(box);
    }
    envExistingBox.append(chips);
  }
  const envField = field(
    '新增 / 更新环境变量（每行 KEY=VALUE）',
    'env_text',
    '',
    'textarea',
    '仅写入服务器；未列出的已保存变量保持不变。'
  );
  const clearEnvField = check('清空全部已保存环境变量', 'clear_env', false);
  const stdioSection = el('div',{class:'wb-mcp-transport-section'}, cmdField, argsField, cwdField, envExistingBox, envField, clearEnvField);

  // remote (streamable_http / sse) section
  const urlField = field('远程 MCP 地址（URL）', 'url', s.url || '', 'url', '填写完整 http:// 或 https:// 端点地址。');
  const headerExistingBox = el('div',{class:'wb-mcp-secret-keys'});
  const headerRemoveSet = new Set();
  if (s.header_keys?.length) {
    headerExistingBox.append(el('span',{class:'wb-note'},'已保存请求头（不回显明文；勾选即在保存时移除）：'));
    const chips = el('div',{class:'wb-mcp-key-chips'});
    for (const k of s.header_keys) {
      const box = check(`移除 ${k}`, 'rm_hdr_' + k, false);
      box.querySelector('input').onchange = e => { if (e.target.checked) headerRemoveSet.add(k); else headerRemoveSet.delete(k); };
      chips.append(box);
    }
    headerExistingBox.append(chips);
  }
  const headersField = field(
    '新增 / 更新请求头（每行 Key: Value）',
    'headers_text',
    '',
    'textarea',
    '例如：Authorization: Bearer your-token。仅写入服务器；未列出的已保存请求头保持不变。'
  );
  const clearHeadersField = check('清空全部已保存请求头', 'clear_headers', false);
  const remoteSection = el('div',{class:'wb-mcp-transport-section'}, urlField, headerExistingBox, headersField, clearHeadersField);

  const form = el('form',{class:'wb-mcp-form'}, nameField, transportField, timeoutField, enabledField, stdioSection, remoteSection);

  function syncTransport() {
    const t = transportField.querySelector('select').value;
    stdioSection.hidden = t !== 'stdio';
    remoteSection.hidden = t === 'stdio';
  }
  transportField.querySelector('select').onchange = syncTransport;
  syncTransport();

  function buildPayload(d) {
    const transport = d.transport;
    const payload = {
      name: (d.name || '').trim(),
      transport,
      enabled: !!d.enabled,
      timeout: Number(d.timeout || 60),
    };
    if (transport === 'stdio') {
      payload.command = (d.command || '').trim();
      payload.args = String(d.args || '').split('\n').map(v => v.trim()).filter(Boolean);
      payload.cwd = (d.cwd || '').trim();
      payload.clear_env = !!d.clear_env;
      if (envRemoveSet.size) payload.remove_env_keys = [...envRemoveSet];
      const envMap = parseKvLines(d.env_text, '=', '环境变量');
      if (Object.keys(envMap).length) payload.env = envMap;
    } else {
      payload.url = (d.url || '').trim();
      payload.clear_headers = !!d.clear_headers;
      if (headerRemoveSet.size) payload.remove_header_keys = [...headerRemoveSet];
      const hdrMap = parseKvLines(d.headers_text, ':', '请求头');
      if (Object.keys(hdrMap).length) payload.headers = hdrMap;
    }
    return payload;
  }

  const testResultBox = el('div',{class:'wb-mcp-test-result'});
  const testBtn = button('测试连接并拉取工具', async () => {
    testBtn.disabled = true; testBtn.textContent = '正在连接…'; testResultBox.replaceChildren();
    try {
      const connection = buildPayload(formData(form));
      const res = await wb('mcp/test', {data:{name:server?.name, connection}});
      const serverTitle = res.server_info?.name
        ? `${res.server_info.name}${res.server_info.version ? ' ' + res.server_info.version : ''}`
        : 'MCP 服务器';
      testResultBox.append(
        message(`连接成功：${serverTitle} · 协议 ${res.protocol_version} · 发现 ${res.tools.length} 个工具（${res.elapsed_seconds}s）`, 'success')
      );
      if (res.tools.length) {
        const preview = el('ul',{class:'wb-mcp-preview-tools'});
        for (const t of res.tools.slice(0, 20)) {
          preview.append(el('li',{}, el('code',{}, t.name), t.description ? ` — ${t.description}` : ''));
        }
        if (res.tools.length > 20) preview.append(el('li',{class:'wb-note'}, `… 共 ${res.tools.length} 个工具`));
        testResultBox.append(preview);
      }
    } catch (e) { showError(testResultBox, e); }
    finally { testBtn.disabled = false; testBtn.textContent = '测试连接并拉取工具'; }
  });

  form.append(
    testBtn,
    testResultBox,
    el('p',{class:'wb-note'},'本地 stdio 进程将使用服务器运行账号的实际权限执行；请仅接入可信的 MCP 服务器。'),
    actions(button('取消', closeDialog), el('button',{class:'wb-btn primary',type:'submit'},'保存配置'))
  );

  dirtyForm(form);
  form.onsubmit = e => {
    e.preventDefault();
    submit(form, async d => {
      const payload = {
        ...buildPayload(d),
        create: !server,
        original_name: server?.name,
      };
      await wb('mcp/save', {data:payload});
      state.dirty = false;
      closeDialog();
      await render();
    });
  };
  dialog(server ? `编辑 MCP 服务器：${server.name}` : '添加 MCP 服务器', form);
}

export function mcpImportExport(ctx) {
  const {render,dialog,closeDialog} = ctx;
  const box = el('div',{},
    el('p',{class:'wb-note'},'兼容标准 mcpServers JSON 格式（Claude Desktop / Cursor / Antigravity 等）。导入时脱敏占位符不会覆盖已有密钥；默认导出不包含明文环境变量与请求头。')
  );
  const modeSelect = select('导入方式', 'mode', [
    {value:'merge',label:'合并导入（新增或覆盖同名服务器，保留其他项）'},
    {value:'replace',label:'覆盖导入（用导入内容替换全部 MCP 服务器）'},
  ], 'merge');
  const configField = field('粘贴 JSON 配置', 'config', '', 'textarea', '示例：{"mcpServers":{"demo":{"command":"npx","args":["-y","..."]}}}');
  const textarea = configField.querySelector('textarea');
  textarea.rows = 10;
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
            : '合并导入 MCP 配置并覆盖同名服务器？';
          if (!confirm(confirmMsg)) return;
          const res = await wb('mcp/import', {data:{config:parsed, mode, confirm:true}});
          textarea.value = '';
          closeDialog();
          await render();
          return res;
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
        try { download('xgent-mcp-servers-private.json', await wb('mcp/export', {data:{include_secrets:true,confirm:true}})); }
        catch (e) { errors.replaceChildren(message(e.message)); }
      }, 'danger')
    )
  );
  dialog('MCP 配置导入与导出', box);
}
