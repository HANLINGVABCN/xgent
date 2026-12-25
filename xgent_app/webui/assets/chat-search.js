import {escapeHtml} from './chat-view.js';

export const DEFAULT_COMMAND_GROUPS = [
  {
    group: "🚀 核心常用",
    items: [
      {cmd: "/start", desc: "打开主菜单与功能导航"},
      {cmd: "/skills", desc: "查看与管理 Agent 技能"},
      {cmd: "/status", desc: "查看当前状态与运行环境"},
      {cmd: "/show_chat_info", desc: "状态与记忆统计"},
      {cmd: "/clear", desc: "重置上下文，保留聊天历史"},
      {cmd: "/compress", desc: "压缩上下文并归档"}
    ]
  },
  {
    group: "🧩 技能与智能体",
    items: [
      {cmd: "/skills", desc: "管理与开关 Skill 技能列表"},
      {cmd: "/skill ", desc: "按名称快速查看指定技能（兼容 SKILL.md）"},
      {cmd: "/agent", desc: "开关 Agent 智能体自主模式"},
      {cmd: "/prompts", desc: "管理全局与角色提示词"}
    ]
  },
  {
    group: "⚙️ 对话参数",
    items: [
      {cmd: "/config", desc: "打开图形化设置面板"},
      {cmd: "/stream", desc: "开关流式输出模式"},
      {cmd: "/thinking", desc: "设置思考深度与推理等级"},
      {cmd: "/depth", desc: "设置全局记忆深度"},
      {cmd: "/params", desc: "调整生成温度与核采样"}
    ]
  },
  {
    group: "🤖 模型与渠道",
    items: [
      {cmd: "/models", desc: "选择默认模型"},
      {cmd: "/chat_model", desc: "选择对话主模型"},
      {cmd: "/media_model", desc: "选择媒体生成模型"},
      {cmd: "/providers", desc: "管理模型提供商"},
      {cmd: "/provider_config", desc: "导入导出渠道配置"}
    ]
  },
  {
    group: "📊 记忆与统计",
    items: [
      {cmd: "/export", desc: "导出完整记忆数据库"},
      {cmd: "/stats", desc: "Token 消耗与费用统计报表"}
    ]
  },
  {
    group: "🛠️ 系统运维",
    items: [
      {cmd: "/web", desc: "配置网页版服务与密码"},
      {cmd: "/blacklist", desc: "查看与管理命令黑名单"},
      {cmd: "/update", desc: "拉取 Git 源码热更新"},
      {cmd: "/restart", desc: "重启 XGent 服务进程"}
    ]
  }
];

export function createChatSearch(ctx) {
  var log = ctx.log;
  var input = ctx.input;
  var suggest = ctx.suggest;
  var updateInputHeight = ctx.updateInputHeight;
  var syncSendState = ctx.syncSendState;
  var send = ctx.send;

  var flatCommands = [];
  DEFAULT_COMMAND_GROUPS.forEach(function (g) {
    g.items.forEach(function (it) { flatCommands.push(it); });
  });
  var suggestIndex = -1;
  var suggestMatches = [];

  function setCommands(commands) {
    if (!commands || !commands.length) return;
    flatCommands = commands.slice();
  }

  function markActive() {
    var items = suggest.querySelectorAll(".cmd-item");
    Array.prototype.forEach.call(items, function (it, i) {
      it.classList.toggle("active", i === suggestIndex);
    });
  }

  function hideSuggest() {
    suggest.classList.add("hidden");
    suggestIndex = -1;
    suggestMatches = [];
  }

  function showSuggest(q) {
    var prefix = q.toLowerCase();
    var matches = flatCommands.filter(function (c) {
      return c.cmd.toLowerCase().indexOf(prefix) === 0;
    });
    if (!matches.length) { hideSuggest(); return; }
    suggest.innerHTML = "";
    suggestMatches = matches.slice(0, 6);
    suggestMatches.forEach(function (c, i) {
      var item = document.createElement("div");
      item.className = "cmd-item";
      item.innerHTML = '<span class="c-cmd">' + escapeHtml(c.cmd) + '</span><span class="c-desc">' + escapeHtml(c.desc) + '</span>';
      item.addEventListener("click", function () {
        input.value = c.cmd + " ";
        input.focus();
        hideSuggest();
        updateInputHeight(true);
        syncSendState();
      });
      item.addEventListener("mouseenter", function () {
        suggestIndex = i;
        markActive();
      });
      suggest.appendChild(item);
    });
    suggestIndex = 0;
    markActive();
    var foot = document.createElement("div");
    foot.className = "cmd-foot";
    foot.innerHTML = '<span>↑↓ 选择 · Tab 补全 · Enter 执行</span><span>Esc 关闭</span>';
    suggest.appendChild(foot);
    suggest.classList.remove("hidden");
  }

  function handleSuggestKeydown(e) {
    if (suggest.classList.contains("hidden")) return false;
    var items = suggest.querySelectorAll(".cmd-item");
    if (e.key === "ArrowDown") {
      e.preventDefault();
      suggestIndex = Math.min(suggestIndex + 1, items.length - 1);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      suggestIndex = Math.max(suggestIndex - 1, 0);
    } else if (e.key === "Tab") {
      e.preventDefault();
      if (suggestIndex >= 0 && items[suggestIndex]) items[suggestIndex].click();
    } else if (e.key === "Enter") {
      // 明确的 /命令选择：桌面/触屏回车都直接执行当前候选。
      // Shift/Alt+Enter 和 IME 确认仍不触发发送；普通触屏正文回车仍换行。
      if (e.shiftKey || e.altKey || e.isComposing) { hideSuggest(); return true; }
      e.preventDefault();
      var selected = suggestMatches[suggestIndex >= 0 ? suggestIndex : 0];
      if (selected) input.value = selected.cmd;
      hideSuggest();
      syncSendState();
      send();
      return true;
    } else if (e.key === "Escape") {
      hideSuggest();
      return true;
    }
    markActive();
    return true;
  }

  var searchBar = document.getElementById("search-bar");
  var searchInput = document.getElementById("search-input");
  var searchCount = document.getElementById("search-count");
  var searchMatches = [];
  var currentMatchIdx = -1;

  function clearSearchHighlights() {
    var marks = log.querySelectorAll(".highlight-match");
    Array.prototype.forEach.call(marks, function (m) {
      var parent = m.parentNode;
      if (parent) {
        parent.replaceChild(document.createTextNode(m.textContent), m);
        parent.normalize();
      }
    });
  }

  function jumpToMatch(idx) {
    if (!searchMatches.length) return;
    if (currentMatchIdx >= 0 && searchMatches[currentMatchIdx]) {
      searchMatches[currentMatchIdx].classList.remove("current");
    }
    currentMatchIdx = (idx + searchMatches.length) % searchMatches.length;
    var target = searchMatches[currentMatchIdx];
    target.classList.add("current");
    searchCount.textContent = (currentMatchIdx + 1) + "/" + searchMatches.length;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
  }

  function runSearch() {
    clearSearchHighlights();
    searchMatches = [];
    currentMatchIdx = -1;
    if (!searchBar.classList.contains('open')) { searchCount.textContent = '0/0'; return; }
    var q = searchInput.value.trim();
    if (!q) { searchCount.textContent = "0/0"; return; }

    var walker = document.createTreeWalker(log, NodeFilter.SHOW_TEXT, null, false);
    var textNodes = [];
    while (walker.nextNode()) textNodes.push(walker.currentNode);

    var regex = new RegExp("(" + q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + ")", "gi");
    textNodes.forEach(function (node) {
      regex.lastIndex = 0;
      if (!node.nodeValue || !regex.test(node.nodeValue)) return;
      if (node.parentNode && (node.parentNode.classList.contains("ts") || node.parentNode.tagName === "BUTTON")) return;
      var frag = document.createDocumentFragment();
      var last = 0, match;
      regex.lastIndex = 0;
      while ((match = regex.exec(node.nodeValue)) !== null) {
        frag.appendChild(document.createTextNode(node.nodeValue.slice(last, match.index)));
        var mark = document.createElement("mark");
        mark.className = "highlight-match";
        mark.textContent = match[0];
        frag.appendChild(mark);
        last = match.index + match[0].length;
      }
      frag.appendChild(document.createTextNode(node.nodeValue.slice(last)));
      node.parentNode.replaceChild(frag, node);
    });

    searchMatches = Array.prototype.slice.call(log.querySelectorAll(".highlight-match"));
    searchCount.textContent = searchMatches.length ? "1/" + searchMatches.length : "0/0";
    if (searchMatches.length) jumpToMatch(0);
  }

  function closeSearch() {
    searchBar.classList.remove("open");
    document.getElementById("btn-search").classList.remove("active");
    clearSearchHighlights();
    searchInput.value = '';
    searchMatches = [];
    currentMatchIdx = -1;
    searchCount.textContent = "0/0";
  }

  function toggleSearch() {
    var isOpen = searchBar.classList.contains("open");
    if (isOpen) {
      closeSearch();
    } else {
      searchBar.classList.add("open");
      document.getElementById("btn-search").classList.add("active");
      searchInput.value = '';
      searchInput.focus();
    }
  }

  document.getElementById("btn-search").addEventListener("click", toggleSearch);
  document.getElementById("search-close").addEventListener("click", closeSearch);
  document.getElementById("search-prev").addEventListener("click", function () { jumpToMatch(currentMatchIdx - 1); });
  document.getElementById("search-next").addEventListener("click", function () { jumpToMatch(currentMatchIdx + 1); });
  window.addEventListener('xgent-conversation-changed', closeSearch);
  searchInput.addEventListener("input", runSearch);
  searchInput.addEventListener("keydown", function (e) {
    if (e.key === "Enter") {
      e.preventDefault();
      if (e.shiftKey) jumpToMatch(currentMatchIdx - 1);
      else jumpToMatch(currentMatchIdx + 1);
    } else if (e.key === "Escape") {
      closeSearch();
    }
  });

  return {
    showSuggest,
    hideSuggest,
    handleSuggestKeydown,
    setCommands,
    toggleSearch,
    closeSearch,
    isSearchOpen: () => searchBar.classList.contains("open")
  };
}
