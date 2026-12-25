/* V3 Tools & Web Search management view: all built-in tools + MCP tools + Tavily API key setup & live test. */
import {el,button,message,empty,wb,tag,inlineState,fmt} from './components.js';
import {toolbar,actions} from './ui.js';

const CATEGORY_ORDER = ['全部', '终端与命令', '文件与代码', '联网与搜索', '记忆与知识', '外部扩展', '子代理编排', '交付与交互', 'MCP 工具'];

function callModeLabel(mode) {
  return mode === 'toolcall' ? 'Tool call' : '正则围栏';
}

export function toolsSection(page, data, ctx) {
  const {state, filter, localFilters, confirmAction, showError} = ctx;
  const builtin = Array.isArray(data?.builtin) ? data.builtin : [];
  const mcpTools = Array.isArray(data?.mcp_tools) ? data.mcp_tools : [];
  const mcpSummary = data?.mcp_summary || {servers: 0, enabled_servers: 0, total_tools: 0, enabled_tools: 0};
  let searchState = {...(data?.search || {provider: 'Tavily', configured: false, masked_key: '未配置'})};
  const agentMode = !!data?.agent_mode;
  const callMode = data?.agent_call_mode || 'fence';
  const mediaModel = data?.media_model || {configured: false, provider: '', model: ''};

  // --- 1. Top KPI Overview Strip ---
  const searchMetricVal = el('strong', {class: 'v3-tool-kpi-val'});
  const searchMetricSub = el('span', {class: 'v3-tool-kpi-sub'});

  const kpiStrip = el('div', {class: 'v3-tools-kpis'},
    el('div', {class: 'v3-sheet v3-tool-kpi'},
      el('span', {class: 'v3-tool-kpi-label'}, '内置工具'),
      el('strong', {class: 'v3-tool-kpi-val'}, `${fmt(builtin.length)} 个`),
      el('span', {class: 'v3-tool-kpi-sub'},
        el('span', {class: 'v3-status-dot' + (agentMode ? ' is-ok' : '')}),
        agentMode ? 'Agent 已开启' : 'Agent 未开启'
      )
    ),
    el('div', {class: 'v3-sheet v3-tool-kpi'},
      el('span', {class: 'v3-tool-kpi-label'}, 'MCP 扩展工具'),
      el('strong', {class: 'v3-tool-kpi-val'}, `${fmt(mcpSummary.enabled_tools)} / ${fmt(mcpSummary.total_tools)}`),
      el('span', {class: 'v3-tool-kpi-sub'},
        `${fmt(mcpSummary.enabled_servers)} / ${fmt(mcpSummary.servers)} 台服务器 · `,
        el('button', {
          type: 'button', class: 'v3-inline-link',
          onclick: () => window.XGentWorkbench?.showSettingsPanel('mcp'),
        }, '管理 MCP')
      )
    ),
    el('div', {class: 'v3-sheet v3-tool-kpi'},
      el('span', {class: 'v3-tool-kpi-label'}, '联网搜索 (Tavily)'),
      searchMetricVal,
      searchMetricSub
    ),
    el('div', {class: 'v3-sheet v3-tool-kpi'},
      el('span', {class: 'v3-tool-kpi-label'}, '当前调用协议'),
      el('strong', {class: 'v3-tool-kpi-val'}, callModeLabel(callMode)),
      el('span', {class: 'v3-tool-kpi-sub'},
        '共可用 ', fmt(builtin.length + mcpSummary.enabled_tools), ' 项 · ',
        el('button', {
          type: 'button', class: 'v3-inline-link',
          onclick: () => window.XGentWorkbench?.showSettingsPanel('agent'),
        }, '调整权限')
      )
    )
  );

  // --- 2. Tavily Web Search API Key Sheet ---
  const searchStatusTagHost = el('span', {class: 'v3-search-status-host'});
  const searchMaskEl = el('code', {class: 'v3-search-mask'});
  const searchFeedback = el('div', {class: 'v3-search-feedback'});
  const keyInput = el('input', {
    type: 'password',
    name: 'tavily_api_key',
    class: 'v3-search-key-input',
    autocomplete: 'new-password',
    spellcheck: 'false',
    placeholder: '输入 Tavily API Key（通常以 tvly- 开头）',
    'aria-label': 'Tavily 搜索 API Key',
  });
  const saveKeyBtn = el('button', {type: 'submit', class: 'wb-btn primary'}, '保存密钥');
  const testKeyBtn = button('测试搜索', async () => {
    testKeyBtn.disabled = true;
    const prev = testKeyBtn.textContent;
    testKeyBtn.textContent = '正在测试…';
    searchFeedback.replaceChildren();
    try {
      const res = await wb('tools/search-test', {data: {}});
      inlineState(searchFeedback, res.message || '搜索测试通过');
    } catch (err) {
      showError(searchFeedback, err);
    } finally {
      testKeyBtn.textContent = prev;
      syncSearchUi();
    }
  });
  const clearKeyBtn = button('清除密钥', () => {
    confirmAction(
      '清除 Tavily 搜索密钥',
      '清除后 Agent 将无法通过 search_web 联网搜索，直到重新配置密钥。',
      async () => {
        const res = await wb('tools/search-key', {data: {action: 'clear', confirm: true}});
        searchState = res.search || {provider: 'Tavily', configured: false, masked_key: '未配置'};
      },
      null,
      async () => {
        keyInput.value = '';
        syncSearchUi();
        renderToolList();
        inlineState(searchFeedback, '已清除 Tavily 搜索 API Key');
      }
    );
  }, 'danger');

  const keyForm = el('form', {class: 'v3-search-key-form'},
    keyInput,
    actions(saveKeyBtn, testKeyBtn, clearKeyBtn)
  );
  keyForm.onsubmit = async e => {
    e.preventDefault();
    const raw = keyInput.value.trim();
    if (!raw) {
      showError(searchFeedback, new Error('请先输入 Tavily API Key'));
      keyInput.focus();
      return;
    }
    saveKeyBtn.disabled = true;
    testKeyBtn.disabled = true;
    clearKeyBtn.disabled = true;
    searchFeedback.replaceChildren();
    try {
      const res = await wb('tools/search-key', {data: {action: 'set', api_key: raw}});
      searchState = res.search || {provider: 'Tavily', configured: true, masked_key: '已配置'};
      keyInput.value = '';
      state.dirty = false;
      syncSearchUi();
      renderToolList();
      inlineState(searchFeedback, `Tavily 搜索密钥已写入 .env 并立即生效（当前：${searchState.masked_key}）`);
    } catch (err) {
      showError(searchFeedback, err);
    } finally {
      syncSearchUi();
    }
  };

  function syncSearchUi() {
    const ok = !!searchState.configured;
    searchMetricVal.textContent = ok ? '已就绪' : '未配置';
    searchMetricSub.replaceChildren(
      el('span', {class: 'v3-status-dot' + (ok ? ' is-ok' : '')}),
      ok ? (searchState.masked_key || '已配置') : '需填写 Tavily Key'
    );
    searchStatusTagHost.replaceChildren(
      el('span', {class: 'wb-tag ' + (ok ? 'good' : '')}, ok ? '已配置' : '未配置')
    );
    searchMaskEl.textContent = ok ? searchState.masked_key : '未配置';
    saveKeyBtn.disabled = false;
    testKeyBtn.disabled = !ok;
    clearKeyBtn.disabled = !ok;
  }

  const searchCard = el('section', {class: 'v3-section'},
    el('div', {class: 'v3-section-head'},
      el('h2', {}, '联网搜索配置 (Tavily)'),
      el('p', {}, '为 search_web 工具提供实时联网搜索能力；密钥写入服务器 .env 即刻生效，不回传明文。')
    ),
    el('div', {class: 'v3-sheet v3-sheet-pad v3-search-key-sheet'},
      el('div', {class: 'v3-search-key-head'},
        el('div', {class: 'v3-search-key-meta'},
          searchStatusTagHost,
          el('span', {class: 'wb-note'}, '当前密钥：'),
          searchMaskEl
        ),
        el('span', {class: 'wb-note'}, '免费额度 1000 次/月 · 获取地址：tavily.com')
      ),
      keyForm,
      searchFeedback
    )
  );

  // --- 3. Full Tools Catalog (16 Built-in + MCP Tools) ---
  let activeCategory = filter('toolCategory') || '全部';
  if (!CATEGORY_ORDER.includes(activeCategory)) activeCategory = '全部';
  const searchInput = el('input', {
    type: 'search',
    placeholder: '搜索工具名、协议名、中文标签或功能说明…',
    'aria-label': '搜索工具清单',
  });
  searchInput.value = filter('toolQuery') || '';
  const countEl = el('span', {class: 'wb-note', role: 'status'});

  const catBar = el('div', {class: 'v3-tool-cats', role: 'tablist', 'aria-label': '工具分类筛选'});
  const listHost = el('div', {class: 'v3-sheet v3-tools-list'});

  function renderCategoryBar() {
    catBar.replaceChildren();
    for (const cat of CATEGORY_ORDER) {
      const count = cat === '全部'
        ? builtin.length + mcpTools.length
        : cat === 'MCP 工具'
          ? mcpTools.length
          : builtin.filter(t => t.category === cat).length;
      const active = activeCategory === cat;
      catBar.append(el('button', {
        type: 'button',
        role: 'tab',
        'aria-selected': String(active),
        class: 'v3-tool-cat-btn' + (active ? ' active' : ''),
        onclick: () => {
          activeCategory = cat;
          localFilters({toolCategory: cat});
          renderCategoryBar();
          renderToolList();
        },
      }, cat, el('span', {class: 'v3-tool-cat-count'}, String(count))));
    }
  }

  function buildBuiltinRow(tool) {
    let statusBadge = null;
    if (tool.kind === 'search') {
      statusBadge = el('span', {class: 'wb-tag ' + (searchState.configured ? 'good' : '')},
        searchState.configured ? 'Tavily 已就绪' : '需配置密钥');
    } else if (tool.kind === 'media') {
      statusBadge = mediaModel.configured
        ? el('span', {class: 'wb-tag good', title: `${mediaModel.provider} / ${mediaModel.model}`}, `媒体模型：${mediaModel.model}`)
        : el('button', {
            type: 'button', class: 'wb-tag v3-tag-link',
            title: '前往模型提供商设置媒体模型',
            onclick: () => window.XGentWorkbench?.showSettingsPanel('providers'),
          }, '未设置媒体模型 →');
    }

    const reqTags = (tool.required || []).map(p => el('code', {class: 'v3-tool-param-chip'}, p));
    const schemaDetails = el('details', {class: 'v3-tool-schema'},
      el('summary', {}, '查看参数 Schema (JSON)'),
      el('pre', {class: 'wb-pre'}, JSON.stringify(tool.parameters || {}, null, 2))
    );

    return el('article', {class: 'v3-tool-row'},
      el('div', {class: 'v3-tool-row-head'},
        el('div', {class: 'v3-tool-ident'},
          el('span', {class: 'v3-tool-icon', 'aria-hidden': 'true'}, tool.icon || '🔧'),
          el('code', {class: 'v3-tool-name'}, tool.name),
          el('span', {class: 'v3-tool-label'}, tool.label),
          el('code', {class: 'v3-tool-proto', title: '正则围栏协议名'}, tool.protocol),
          el('span', {class: 'v3-tool-cat-pill'}, tool.category),
          statusBadge
        ),
        reqTags.length ? el('div', {class: 'v3-tool-params'}, el('span', {class: 'wb-note'}, '必填：'), ...reqTags) : null
      ),
      el('p', {class: 'v3-tool-desc'}, tool.description || '—'),
      schemaDetails
    );
  }

  function buildMcpRow(tool) {
    const schemaDetails = el('details', {class: 'v3-tool-schema'},
      el('summary', {}, '查看参数 Schema (JSON)'),
      el('pre', {class: 'wb-pre'}, JSON.stringify(tool.parameters || {}, null, 2))
    );
    return el('article', {class: 'v3-tool-row v3-tool-row-mcp'},
      el('div', {class: 'v3-tool-row-head'},
        el('div', {class: 'v3-tool-ident'},
          el('span', {class: 'v3-tool-icon', 'aria-hidden': 'true'}, '🔌'),
          el('code', {class: 'v3-tool-name'}, tool.wire_name || tool.name),
          el('span', {class: 'v3-tool-label'}, `${tool.server} / ${tool.name}`),
          el('span', {class: 'v3-tool-cat-pill'}, 'MCP'),
          tag(tool.active ? 'enabled' : 'disabled')
        )
      ),
      el('p', {class: 'v3-tool-desc'}, tool.description || '（该 MCP 工具未提供描述）'),
      schemaDetails
    );
  }

  function renderToolList() {
    const q = searchInput.value.trim().toLowerCase();
    const matchedBuiltin = (activeCategory === 'MCP 工具') ? [] : builtin.filter(t => {
      if (activeCategory !== '全部' && t.category !== activeCategory) return false;
      if (!q) return true;
      return `${t.name} ${t.protocol} ${t.label} ${t.category} ${t.description}`.toLowerCase().includes(q);
    });
    const matchedMcp = (activeCategory === '全部' || activeCategory === 'MCP 工具') ? mcpTools.filter(t => {
      if (!q) return true;
      return `${t.name} ${t.wire_name} ${t.server} ${t.description}`.toLowerCase().includes(q);
    }) : [];

    const totalShown = matchedBuiltin.length + matchedMcp.length;
    countEl.textContent = `显示 ${fmt(totalShown)} / ${fmt(builtin.length + mcpTools.length)} 项工具`;

    listHost.replaceChildren();
    if (!totalShown) {
      if (activeCategory === 'MCP 工具' && !mcpTools.length) {
        listHost.append(empty(
          '暂无已发现的 MCP 工具',
          '前往「MCP 服务器」添加并连接远程 HTTP / SSE 或本地 stdio 服务器后，其工具会自动汇入此处。',
          button('前往 MCP 服务器', () => window.XGentWorkbench?.showSettingsPanel('mcp'), 'primary')
        ));
      } else {
        listHost.append(empty('没有匹配的工具', '尝试清空搜索词或切换其他工具分类。'));
      }
      return;
    }

    for (const t of matchedBuiltin) listHost.append(buildBuiltinRow(t));
    for (const t of matchedMcp) listHost.append(buildMcpRow(t));
  }

  searchInput.oninput = () => {
    localFilters({toolQuery: searchInput.value});
    renderToolList();
  };

  syncSearchUi();
  renderCategoryBar();
  renderToolList();

  const catalogSection = el('section', {class: 'v3-section'},
    el('div', {class: 'v3-section-head'},
      el('h2', {}, '全部工具清单'),
      el('p', {}, '模型在 Agent 开启时按当前调用协议看到以下工具及其 JSON Schema 参数定义。')
    ),
    toolbar(searchInput, countEl),
    catBar,
    listHost
  );

  page.append(kpiStrip, searchCard, catalogSection);
  return page;
}
