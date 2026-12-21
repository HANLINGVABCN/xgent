import {el,icon,horizontalScroller} from './ui.js';
import {renderBrandLogo} from './branding.js';

/*
 * V3 Unified Settings Information Architecture:
 * 11 fragmented legacy pages consolidated into 5 clear top-level categories with focused sub-tabs.
 */
export const settingsCategories = [
  {
    id: 'general',
    label: '常规与外观',
    desc: '主题配色、明暗外观、品牌身份、排版字号与快捷键。',
    icon: 'M12 3a9 9 0 0 0 0 18h1.5a2.5 2.5 0 0 0 0-5H12a2 2 0 0 1 0-4h4.5A4.5 4.5 0 0 0 12 3ZM7.5 11.5h.01M9.5 7.5h.01M14.5 7.5h.01',
    tabs: [
      {id: 'theme', label: '界面与主题', route: 'settings', keywords: '主题 配色 明暗 浅色 深色 字号 字体 动效 宽度 theme palette font'},
      {id: 'brand', label: '品牌与身份', route: 'settings', keywords: '品牌 名称 头像 logo svg 上传 图片 branding avatar'},
      {id: 'shortcuts', label: '快捷键', route: 'settings', keywords: '快捷 键盘 组合键 shortcut key'},
    ],
  },
  {
    id: 'ai',
    label: '模型与智能',
    desc: '模型接口、提示词文件、内置工具与联网搜索、对话策略、Agent 权限、技能库、MCP 与共享记忆。',
    icon: 'm12 3 9 5v8l-9 5-9-5V8l9-5ZM3 8l9 5 9-5M12 13v8',
    tabs: [
      {id: 'providers', label: '模型提供商', route: 'models', keywords: '模型 提供商 接口 api key 对话模型 媒体模型 provider model'},
      {id: 'prompts', label: '提示词管理', route: 'models', keywords: '提示词 prompt system main global toolcall compression 系统提示词 模板 文件'},
      {id: 'tools', label: '工具与搜索', route: 'models', keywords: '工具 tool call 内置工具 联网 搜索 tavily api key 密钥 search_web fetch_urls'},
      {id: 'conversation', label: '对话与重试', route: 'settings', keywords: '对话 回复 流式 思考 拼接 记忆深度 超时 自动重试 报错 conversation retry'},
      {id: 'agent', label: 'Agent 与权限', route: 'settings', keywords: 'agent 工具 调用 迭代 超时 匹配 空闲 黑名单 权限 blacklist'},
      {id: 'skills', label: '技能库', route: 'models', keywords: '技能 skill 公共 私有 启用 隐藏 文档'},
      {id: 'mcp', label: 'MCP 服务器', route: 'models', keywords: 'mcp 工具 远程 http sse stdio 服务器 server'},
      {id: 'memories', label: '共享记忆', route: 'settings', keywords: '记忆 共享 跨对话 知识 memory'},
    ],
  },
  {
    id: 'assets',
    label: '任务与资产',
    desc: '定时与条件任务、文件附件与命令输出、Token 用量成本与归档对话。',
    icon: 'M4 5h16M4 12h16M4 19h10',
    tabs: [
      {id: 'tasks', label: '定时任务', route: 'tasks', keywords: '任务 定时 cron trigger 条件 触发 后台 调度 task'},
      {id: 'files', label: '文件与输出', route: 'files', keywords: '文件 附件 图片 视频 音频 命令 输出 日志 file artifact output'},
      {id: 'usage', label: '用量与成本', route: 'usage', keywords: '用量 成本 费用 token 统计 报表 价格 合并 usage cost'},
      {id: 'archive', label: '归档对话', route: 'archive', keywords: '归档 隐藏 历史 对话 恢复 archive'},
    ],
  },
  {
    id: 'security',
    label: '安全与访问',
    desc: 'Web 入口与端口、登录凭据与两步验证、在线设备与防爆破访问控制。',
    icon: 'M12 3 5 6v6c0 4.5 3 7.8 7 9 4-1.2 7-4.5 7-9V6l-7-3Z',
    tabs: [
      {id: 'entry', label: '入口与认证', route: 'settings', keywords: 'web 端口 终端 https 密码 2fa 两步验证 验证器 退出登录 password'},
      {id: 'devices', label: '登录与设备', route: 'settings', keywords: '设备 登录 有效期 续期 踢下线 会话 session device'},
      {id: 'protection', label: '防护与名单', route: 'settings', keywords: '防爆破 封禁 访问保护 代理 ip 黑名单 白名单 firewall'},
    ],
  },
  {
    id: 'system',
    label: '备份与运维',
    desc: '数据备份策略、压缩包恢复、在线版本更新与服务运行状态维护。',
    icon: 'M4 6c0 1.7 3.6 3 8 3s8-1.3 8-3-3.6-3-8-3-8 1.3-8 3Zm0 0v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6m-16 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6',
    tabs: [
      {id: 'backup', label: '备份配置', route: 'settings', keywords: '备份 压缩 定时 导出 zip zstd xz 目录 backup'},
      {id: 'restore', label: '压缩包与恢复', route: 'settings', keywords: '压缩包 恢复 导入 上传 扫描 下载 restore import'},
      {id: 'health', label: '更新与状态', route: 'settings', keywords: '更新 版本 健康 状态 通道 重启 诊断 维护 update health restart'},
    ],
  },
];

export const categoryById = Object.fromEntries(settingsCategories.map(c => [c.id, c]));

// Map any legacy panel/route/section identifier cleanly to {category, tab}
const LEGACY_MAP = {
  appearance: {category: 'general', tab: 'theme'},
  theme: {category: 'general', tab: 'theme'},
  brand: {category: 'general', tab: 'brand'},
  shortcuts: {category: 'general', tab: 'shortcuts'},
  models: {category: 'ai', tab: 'providers'},
  providers: {category: 'ai', tab: 'providers'},
  prompts: {category: 'ai', tab: 'prompts'},
  tools: {category: 'ai', tab: 'tools'},
  conversation: {category: 'ai', tab: 'conversation'},
  agent: {category: 'ai', tab: 'agent'},
  skills: {category: 'ai', tab: 'skills'},
  mcp: {category: 'ai', tab: 'mcp'},
  memories: {category: 'ai', tab: 'memories'},
  tasks: {category: 'assets', tab: 'tasks'},
  files: {category: 'assets', tab: 'files'},
  usage: {category: 'assets', tab: 'usage'},
  archive: {category: 'assets', tab: 'archive'},
  web: {category: 'security', tab: 'entry'},
  entry: {category: 'security', tab: 'entry'},
  devices: {category: 'security', tab: 'devices'},
  protection: {category: 'security', tab: 'protection'},
  data: {category: 'system', tab: 'backup'},
  backup: {category: 'system', tab: 'backup'},
  restore: {category: 'system', tab: 'restore'},
  health: {category: 'system', tab: 'health'},
  general: {category: 'general', tab: 'theme'},
  ai: {category: 'ai', tab: 'providers'},
  assets: {category: 'assets', tab: 'tasks'},
  security: {category: 'security', tab: 'entry'},
  system: {category: 'system', tab: 'backup'},
};

export function resolveSettingsTarget(panelOrCategory, preferredTab = null) {
  const cat = categoryById[panelOrCategory];
  if (cat) {
    const validTab = preferredTab && cat.tabs.some(t => t.id === preferredTab) ? preferredTab : cat.tabs[0].id;
    return {category: cat.id, tab: validTab};
  }
  const mapped = LEGACY_MAP[panelOrCategory];
  if (mapped) return {...mapped};
  return {category: 'general', tab: 'theme'};
}

export function getTabMeta(categoryId, tabId) {
  const cat = categoryById[categoryId] || settingsCategories[0];
  const tab = cat.tabs.find(t => t.id === tabId) || cat.tabs[0];
  return {cat, tab};
}

// Compatibility exports used by workspace-shell / workbench
export const settingsSections = settingsCategories.map(c => [c.id, c.label]);
export const settingsPanels = settingsCategories.map(c => [c.id, c.label]);
export const panelNames = Object.fromEntries(settingsPanels);
export const appLabels = {chat: '对话', settings: '设置'};
export const appPages = [
  ['chat', '对话', 'M4 4h16v12H8l-4 4V4'],
  ['tasks', '定时任务', 'M8 5h12M8 12h12M8 19h12M3 5h1M3 12h1M3 19h1'],
  ['files', '文件与输出', 'M3 5h7l2 3h9v12H3V5'],
  ['models', '模型与智能', 'M12 3l9 5v8l-9 5-9-5V8l9-5M3 8l9 5 9-5M12 13v8'],
  ['usage', '用量与成本', 'M4 20V10M10 20V4M16 20v-8M22 20H2'],
  ['settings', '设置', 'M4 6h16M4 12h16M4 18h16M9 3v6M16 9v6M8 15v6'],
  ['archive', '归档对话', 'M4 8h16v12H4zM3 4h18v4H3zM10 12h4'],
];

// Streamlined 5-category Settings Rail — search at top, clean groups in middle, Return to Chat anchored at bottom
export function settingsNavigation({onSelect, onBack, onLogout}) {
  const filterInput = el('input', {type: 'search', class: 'wb-nav-filter-input', placeholder: '直达任意设置项…', 'aria-label': '直达任意设置项', autocomplete: 'off', spellcheck: 'false'});
  const filterClear = el('button', {type: 'button', class: 'wb-nav-filter-clear', 'aria-label': '清除搜索', hidden: true, onclick: () => { filterInput.value = ''; applyFilter(); filterInput.focus(); }}, icon('close'));
  const filterBox = el('div', {class: 'wb-nav-filter'}, icon('search'), filterInput, filterClear);
  const quickHits = el('div', {class: 'wb-nav-quick-hits', hidden: true, role: 'listbox', 'aria-label': '匹配的设置子项'});
  const railHead = el('div', {class: 'wb-settings-rail-head'}, filterBox, quickHits);

  const nav = el('nav', {class: 'wb-settings-nav', 'aria-label': '设置分类'});
  const groups = [
    {label: '偏好与智能', ids: ['general', 'ai']},
    {label: '资产与系统', ids: ['assets', 'security', 'system']},
  ];
  for (const group of groups) {
    nav.append(el('div', {class: 'wb-nav-group-label'}, group.label));
    for (const id of group.ids) {
      const cat = categoryById[id];
      if (!cat) continue;
      const btn = el('button', {
        type: 'button',
        class: 'wb-nav-item wb-cat-item',
        'data-panel': cat.id,
        'data-category': cat.id,
        'aria-controls': 'settings-content',
        onclick: event => onSelect(cat.id, null, event.detail === 0),
      },
        icon(cat.icon),
        el('span', {class: 'wb-cat-label'}, cat.label),
        el('span', {class: 'wb-cat-count'}, String(cat.tabs.length))
      );
      nav.append(btn);
    }
  }

  nav.append(
    el('div', {class: 'wb-nav-sep wb-nav-sep-bottom', role: 'separator', 'aria-hidden': 'true'}),
    el('div', {class: 'wb-nav-util'},
      el('button', {type: 'button', class: 'wb-nav-item wb-settings-back', 'data-action': 'back-chat', 'aria-label': '返回对话', onclick: () => onBack?.()},
        icon('M15 18l-6-6 6-6'), el('span', {}, '返回对话')),
      el('button', {type: 'button', class: 'wb-nav-item', 'data-action': 'logout', 'aria-label': '退出登录', onclick: () => onLogout?.()},
        icon('M10 4H4v16h6M14 8l4 4-4 4M8 12h10'), el('span', {}, '退出登录'))
    )
  );

  const navScroll = horizontalScroller(nav, {
    className: 'wb-settings-nav-scroll',
    activeSelector: '.wb-nav-item.active',
    label: '设置分类',
  });
  function syncNavVisibility(hidden) {
    navScroll.hidden = hidden;
    nav.hidden = hidden;
    if (!hidden) requestAnimationFrame(() => navScroll.syncScroll(true));
  }
  function applyFilter() {
    const q = filterInput.value.trim().toLowerCase();
    filterClear.hidden = !q;
    if (!q) {
      quickHits.hidden = true;
      quickHits.replaceChildren();
      syncNavVisibility(false);
      return;
    }
    const matches = [];
    for (const cat of settingsCategories) {
      for (const tab of cat.tabs) {
        const hay = `${cat.label} ${tab.label} ${tab.keywords}`.toLowerCase();
        if (hay.includes(q)) matches.push({cat, tab});
      }
    }
    quickHits.replaceChildren();
    if (!matches.length) {
      quickHits.append(el('p', {class: 'wb-nav-empty'}, '没有找到匹配的设置项'));
    } else {
      for (const {cat, tab} of matches) {
        quickHits.append(el('button', {
          type: 'button',
          class: 'wb-nav-hit',
          onclick: () => {
            filterInput.value = '';
            applyFilter();
            onSelect(cat.id, tab.id, false);
          },
        }, el('strong', {}, tab.label), el('span', {}, cat.label)));
      }
    }
    quickHits.hidden = false;
    syncNavVisibility(true);
  }

  filterInput.addEventListener('input', applyFilter);
  filterInput.addEventListener('keydown', event => {
    if (event.key === 'Escape' && filterInput.value) { event.preventDefault(); filterInput.value = ''; applyFilter(); }
    else if (event.key === 'Enter') {
      const first = quickHits.querySelector('button.wb-nav-hit');
      if (first) { event.preventDefault(); first.click(); }
    }
  });

  nav.addEventListener('keydown', event => {
    if (!['ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    const items = [...nav.querySelectorAll('button:not([hidden])')], current = items.indexOf(document.activeElement);
    if (current < 0) return;
    event.preventDefault();
    const index = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : (current + (['ArrowUp', 'ArrowLeft'].includes(event.key) ? -1 : 1) + items.length) % items.length;
    items[index].focus();
    items[index].scrollIntoView({block: 'nearest', inline: 'nearest'});
  });

  return el('aside', {class: 'wb-settings-side'}, railHead, navScroll);
}
