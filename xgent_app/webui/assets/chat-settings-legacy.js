import {svgIcon} from './chat-view.js';
import {preventAutofill} from './input-policy.js';

var SETTING_FIELDS = [
  { key: "thinking_level", label: "思考深度 / 推理等级", type: "select" },
  { key: "stream_mode", label: "打字机流式输出", type: "bool" },
  { key: "agent_mode", label: "Agent 智能体模式", type: "bool" },
  { key: "text_stitch_mode", label: "文字拼接模式", type: "select" },
  { key: "global_depth", label: "全局记忆轮数", type: "number", min: 1 },
  { key: "agent_max_iterations", label: "Agent 最大迭代轮数", type: "number", min: 1 },
  { key: "auto_retry_enabled", label: "报错自动重试", type: "bool" },
  { key: "auto_retry_max_attempts", label: "自动重试次数", type: "number", min: 1 },
  { key: "auto_retry_keywords", label: "触发重试关键词", type: "text" },
  { key: "stream_timeout", label: "流式回复超时(秒, 0=不限)", type: "number", min: 0 },
  { key: "agent_command_timeout", label: "命令等待超时(秒)", type: "number", min: 5 },
  { key: "idle_message_interval", label: "空闲提醒间隔(秒, 0=关闭)", type: "number", min: 0 },
  { key: "smart_match_threshold", label: "智能匹配阈值(%)", type: "number", min: 0 },
  { key: "chat_model", label: "默认对话模型 (🟢 有效 / 🔴 失效)", type: "select" },
  { key: "disabled_skills", label: "Skill 插件管理", type: "skills" },
  { key: "stats_auto_merge", label: "统计：相同模型自动合并", type: "bool" },
  { key: "stats_metric", label: "统计：默认指标", type: "select" },
  { key: "model_price_table", label: "💵 模型价格表 (每百万 Token / USD)", type: "price_table" },
  { key: "model_merge_map", label: "🔗 手动模型合并表", type: "merge_map" }
];

export function createLegacySettings(ctx) {
  var settings = ctx.settings;
  var settingsRows = ctx.settingsRows;
  var api = ctx.api;
  var toast = ctx.toast;
  var triggerHaptic = ctx.triggerHaptic;
  var settingsRequest = 0;

  function saveSetting(key, value) {
    return api("/api/config", { method: "POST", body: JSON.stringify({ key: key, value: value }) })
      .then(function () { toast("设置已保存"); triggerHaptic("success"); })
      .catch(function (err) { toast("保存失败：" + err.message); loadSettings(); });
  }

  function renderPriceTableEditor(initData) {
    var draft = {};
    if (initData && typeof initData === "object") {
      Object.keys(initData).forEach(function (k) {
        var v = initData[k] || {};
        draft[k] = { input: Number(v.input || 0), output: Number(v.output || 0), cached: Number(v.cached || 0) };
      });
    }
    var box = document.createElement("div");
    box.className = "ptable";
    box.style.cssText = "border:1px solid var(--line);border-radius:var(--r-sm);padding:10px;margin-top:6px;width:100%;";

    function refresh() {
      box.innerHTML = "";
      var keys = Object.keys(draft).sort();
      if (!keys.length) {
        var empty = document.createElement("div");
        empty.style.cssText = "color:var(--text-3);font-size:13px;padding:4px 0;";
        empty.textContent = "（未配置独立价格，按 default 计费）";
        box.appendChild(empty);
      } else {
        var tbl = document.createElement("table");
        tbl.style.cssText = "width:100%;border-collapse:collapse;font-size:13px;";
        tbl.innerHTML = '<thead><tr style="color:var(--text-3);border-bottom:1px solid var(--line);">' +
          '<th style="text-align:left;padding:6px 4px;">模型</th><th>输入($)</th><th>输出($)</th><th>缓存($)</th><th></th></tr></thead>';
        var tbody = document.createElement("tbody");
        keys.forEach(function (k) {
          var tr = document.createElement("tr");
          tr.style.borderBottom = "1px solid var(--line)";
          var tdName = document.createElement("td");
          tdName.style.cssText = "padding:6px 4px;font-weight:600;";
          tdName.textContent = k;
          tr.appendChild(tdName);
          ["input", "output", "cached"].forEach(function (f) {
            var td = document.createElement("td");
            td.style.textAlign = "center";
            var inp = preventAutofill(document.createElement("input"));
            inp.type = "number"; inp.step = "0.01"; inp.min = "0";
            inp.value = draft[k][f];
            inp.style.cssText = "width:64px;padding:4px;border:1px solid var(--line);border-radius:4px;background:var(--surface-2);color:var(--text);text-align:right;";
            inp.addEventListener("change", function () {
              var v = Number(inp.value);
              draft[k][f] = (isNaN(v) || v < 0) ? 0 : v;
            });
            td.appendChild(inp);
            tr.appendChild(td);
          });
          var tdDel = document.createElement("td");
          tdDel.style.textAlign = "right";
          var del = document.createElement("button");
          del.type = "button"; del.textContent = "✕";
          del.style.cssText = "background:var(--danger-soft);border:none;color:var(--danger);border-radius:4px;padding:3px 7px;cursor:pointer;";
          del.addEventListener("click", function () { delete draft[k]; refresh(); });
          tdDel.appendChild(del);
          tr.appendChild(tdDel);
          tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        box.appendChild(tbl);
      }

      var add = document.createElement("div");
      add.style.cssText = "display:flex;gap:6px;margin-top:10px;flex-wrap:wrap;align-items:center;";
      var nameInp = preventAutofill(document.createElement("input"));
      nameInp.type = "text"; nameInp.placeholder = "模型名 (如 gemini-2.5 或 default)";
      nameInp.style.cssText = "flex:1;min-width:160px;padding:6px 10px;border:1px solid var(--line);border-radius:var(--r-xs);background:var(--surface-2);color:var(--text);";
      var inInp = preventAutofill(document.createElement("input"));
      inInp.type = "number"; inInp.step = "0.01"; inInp.placeholder = "输入"; inInp.style.cssText = "width:60px;padding:6px;border:1px solid var(--line);border-radius:var(--r-xs);background:var(--surface-2);color:var(--text);";
      var outInp = preventAutofill(document.createElement("input"));
      outInp.type = "number"; outInp.step = "0.01"; outInp.placeholder = "输出"; outInp.style.cssText = "width:60px;padding:6px;border:1px solid var(--line);border-radius:var(--r-xs);background:var(--surface-2);color:var(--text);";
      var cacheInp = preventAutofill(document.createElement("input"));
      cacheInp.type = "number"; cacheInp.step = "0.01"; cacheInp.placeholder = "缓存"; cacheInp.style.cssText = "width:60px;padding:6px;border:1px solid var(--line);border-radius:var(--r-xs);background:var(--surface-2);color:var(--text);";
      var addBtn = document.createElement("button");
      addBtn.type = "button"; addBtn.textContent = "+ 添加";
      addBtn.style.cssText = "padding:6px 12px;border:none;border-radius:var(--r-xs);background:var(--accent);color:#fff;font-weight:600;cursor:pointer;";
      addBtn.addEventListener("click", function () {
        var name = nameInp.value.trim();
        if (!name) { toast("请填写模型名称"); return; }
        draft[name] = { input: Number(inInp.value) || 0, output: Number(outInp.value) || 0, cached: Number(cacheInp.value) || 0 };
        refresh();
      });
      add.appendChild(nameInp); add.appendChild(inInp); add.appendChild(outInp); add.appendChild(cacheInp); add.appendChild(addBtn);
      box.appendChild(add);

      var save = document.createElement("button");
      save.type = "button"; save.textContent = "💾 保存价格表配置";
      save.style.cssText = "margin-top:12px;padding:8px 16px;border:none;border-radius:var(--r-sm);background:var(--ok);color:#fff;font-weight:600;cursor:pointer;";
      save.addEventListener("click", function () {
        save.disabled = true; save.textContent = "保存中…";
        saveSetting("model_price_table", draft).finally(function () {
          save.textContent = "💾 保存价格表配置"; save.disabled = false;
        });
      });
      box.appendChild(save);
    }
    refresh();
    return box;
  }

  function renderMergeMapEditor(initData) {
    var draft = {};
    if (initData && typeof initData === "object") {
      Object.keys(initData).forEach(function (k) {
        var v = initData[k];
        if (Array.isArray(v)) draft[k] = v.map(String);
      });
    }
    var box = document.createElement("div");
    box.className = "mmap";
    box.style.cssText = "border:1px solid var(--line);border-radius:var(--r-sm);padding:10px;margin-top:6px;width:100%;";

    function refresh() {
      box.innerHTML = "";
      var keys = Object.keys(draft).sort();
      if (!keys.length) {
        var empty = document.createElement("div");
        empty.style.cssText = "color:var(--text-3);font-size:13px;padding:4px 0;";
        empty.textContent = "（空。手动合并映射优先于自动交集合并）";
        box.appendChild(empty);
      } else {
        var tbl = document.createElement("table");
        tbl.style.cssText = "width:100%;border-collapse:collapse;font-size:13px;";
        tbl.innerHTML = '<thead><tr style="color:var(--text-3);border-bottom:1px solid var(--line);"><th style="text-align:left;padding:6px 4px;">规范模型名</th><th style="text-align:left;">合并成员 (逗号分隔)</th><th></th></tr></thead>';
        var tbody = document.createElement("tbody");
        keys.forEach(function (k) {
          var tr = document.createElement("tr");
          tr.style.borderBottom = "1px solid var(--line)";
          var tdName = document.createElement("td");
          tdName.style.padding = "6px 4px";
          var nameInp = preventAutofill(document.createElement("input"));
          nameInp.type = "text"; nameInp.value = k;
          nameInp.style.cssText = "width:100%;padding:4px;border:1px solid var(--line);border-radius:4px;background:var(--surface-2);color:var(--text);";
          var oldName = k;
          nameInp.addEventListener("change", function () {
            var nn = nameInp.value.trim();
            if (!nn || nn === oldName) return;
            draft[nn] = draft[oldName];
            delete draft[oldName];
            oldName = nn;
          });
          tdName.appendChild(nameInp);
          tr.appendChild(tdName);

          var tdMem = document.createElement("td");
          tdMem.style.padding = "6px 4px";
          var memInp = preventAutofill(document.createElement("input"));
          memInp.type = "text"; memInp.value = (draft[k] || []).join(", ");
          memInp.style.cssText = "width:100%;padding:4px;border:1px solid var(--line);border-radius:4px;background:var(--surface-2);color:var(--text);";
          memInp.addEventListener("change", function () {
            draft[oldName] = memInp.value.split(",").map(function (s) { return s.trim(); }).filter(Boolean);
          });
          tdMem.appendChild(memInp);
          tr.appendChild(tdMem);

          var tdDel = document.createElement("td");
          tdDel.style.textAlign = "right";
          var del = document.createElement("button");
          del.type = "button"; del.textContent = "✕";
          del.style.cssText = "background:var(--danger-soft);border:none;color:var(--danger);border-radius:4px;padding:3px 7px;cursor:pointer;";
          del.addEventListener("click", function () { delete draft[oldName]; refresh(); });
          tdDel.appendChild(del);
          tr.appendChild(tdDel);
          tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        box.appendChild(tbl);
      }

      var add = document.createElement("div");
      add.style.cssText = "display:flex;gap:6px;margin-top:10px;flex-wrap:wrap;";
      var nameInp = preventAutofill(document.createElement("input"));
      nameInp.type = "text"; nameInp.placeholder = "规范名 (如 claude-3-7)";
      nameInp.style.cssText = "flex:1;min-width:140px;padding:6px 10px;border:1px solid var(--line);border-radius:var(--r-xs);background:var(--surface-2);color:var(--text);";
      var memInp = preventAutofill(document.createElement("input"));
      memInp.type = "text"; memInp.placeholder = "成员 (如 1-claude-3-7, 2-claude-3-7)";
      memInp.style.cssText = "flex:2;min-width:200px;padding:6px 10px;border:1px solid var(--line);border-radius:var(--r-xs);background:var(--surface-2);color:var(--text);";
      var addBtn = document.createElement("button");
      addBtn.type = "button"; addBtn.textContent = "+ 添加";
      addBtn.style.cssText = "padding:6px 12px;border:none;border-radius:var(--r-xs);background:var(--accent);color:#fff;font-weight:600;cursor:pointer;";
      addBtn.addEventListener("click", function () {
        var name = nameInp.value.trim();
        var parts = memInp.value.split(",").map(function (s) { return s.trim(); }).filter(Boolean);
        if (!name || !parts.length) { toast("请填写规范名和至少一个成员"); return; }
        draft[name] = parts;
        refresh();
      });
      add.appendChild(nameInp); add.appendChild(memInp); add.appendChild(addBtn);
      box.appendChild(add);

      var save = document.createElement("button");
      save.type = "button"; save.textContent = "💾 保存合并映射";
      save.style.cssText = "margin-top:12px;padding:8px 16px;border:none;border-radius:var(--r-sm);background:var(--ok);color:#fff;font-weight:600;cursor:pointer;";
      save.addEventListener("click", function () {
        save.disabled = true; save.textContent = "保存中…";
        saveSetting("model_merge_map", draft).finally(function () {
          save.textContent = "💾 保存合并映射"; save.disabled = false;
        });
      });
      box.appendChild(save);
    }
    refresh();
    return box;
  }

  function loadSettings() {
    const version = ++settingsRequest;
    return api("/api/config").then(function (data) {
      if (version !== settingsRequest) return data;
      settingsRows.innerHTML = "";
      SETTING_FIELDS.forEach(function (field) {
        if (!(field.key in data.values)) return;
        var row = document.createElement("div");
        row.className = "row";
        var label = document.createElement("label");
        label.textContent = field.label;
        row.appendChild(label);

        if (field.type === "bool") {
          var sw = document.createElement("button");
          sw.type = "button"; sw.className = "switch";
          sw.setAttribute("role", "switch");
          sw.innerHTML = '<span class="knob"></span>';
          var on = !!data.values[field.key];
          sw.classList.toggle("on", on);
          sw.setAttribute("aria-checked", on ? "true" : "false");
          sw.addEventListener("click", function () {
            var next = !sw.classList.contains("on");
            sw.classList.toggle("on", next);
            sw.setAttribute("aria-checked", next ? "true" : "false");
            saveSetting(field.key, next);
          });
          row.appendChild(sw);
        } else if (field.type === "select") {
          var wrap = document.createElement("div");
          wrap.className = "select-wrap";
          var sel = document.createElement("select");
          (data.options[field.key] || []).forEach(function (opt) {
            var o = document.createElement("option"); o.value = opt.value; o.textContent = opt.label; sel.appendChild(o);
          });
          sel.value = String(data.values[field.key]);
          sel.addEventListener("change", function () {
            saveSetting(field.key, sel.value);
            if (field.key === "chat_model") {
              var selOpt = sel.options[sel.selectedIndex];
              if (selOpt) document.getElementById("model-pill").textContent = selOpt.textContent;
            }
          });
          wrap.appendChild(sel);
          wrap.insertAdjacentHTML("beforeend", svgIcon("chev"));
          row.appendChild(wrap);
        } else if (field.type === "skills") {
          row.classList.add("skill-settings-row");
          var skills = data.options.skill_list || [];
          var disabled = data.values.disabled_skills || [];
          var disabledSet = {};
          disabled.forEach(function (p) { disabledSet[p] = true; });
          var hiddenSet = {};
          (data.values.hidden_skills || []).forEach(function (p) { hiddenSet[p] = true; });
          var skillBox = document.createElement("div");
          skillBox.className = "skill-list";
          skills.forEach(function (sk) {
            var item = document.createElement("div");
            item.className = "skill-item";
            var name = document.createElement("span");
            name.className = "skill-name";
            name.textContent = (sk.source === "private" ? "🔒 " : "📦 ") + sk.label;
            item.dataset.path = sk.path;
            item.appendChild(name);
            var stateButton = document.createElement("button");
            stateButton.type = "button";
            stateButton.className = "skill-state";
            var states = {
              enabled: { label: "启用", next: "disabled", hint: "关闭后保留名字和路径" },
              disabled: { label: "已关闭", next: "hidden", hint: "彻底隐藏该技能条目" },
              hidden: { label: "已隐藏", next: "enabled", hint: "启用该技能" }
            };
            function showState(state) {
              stateButton.dataset.state = state;
              stateButton.innerHTML = '<span class="skill-state-dot" aria-hidden="true"></span><span>' + states[state].label + '</span>';
              stateButton.title = states[state].hint;
              stateButton.setAttribute("aria-label", sk.label + "：" + states[state].label + "；" + states[state].hint);
            }
            showState(hiddenSet[sk.path] ? "hidden" : (disabledSet[sk.path] ? "disabled" : "enabled"));
            stateButton.addEventListener("click", function () {
              var next = states[stateButton.dataset.state].next;
              stateButton.disabled = true;
              api("/api/config", { method: "POST", body: JSON.stringify({
                key: "skill_state", value: { path: sk.path, state: next }
              }) }).then(function () { showState(next); toast("已保存"); })
                .catch(function (err) { toast("保存失败：" + err.message); })
                .finally(function () { stateButton.disabled = false; });
            });
            item.appendChild(stateButton);
            skillBox.appendChild(item);
          });
          if (!skills.length) skillBox.textContent = "暂无安装的 Skill 插件";
          row.appendChild(skillBox);
        } else if (field.type === "price_table") {
          row.appendChild(renderPriceTableEditor(data.values[field.key] || {}));
        } else if (field.type === "merge_map") {
          row.appendChild(renderMergeMapEditor(data.values[field.key] || {}));
        } else if (field.type === "text") {
          var txt = preventAutofill(document.createElement("input"));
          txt.type = "text";
          txt.value = data.values[field.key] ?? "";
          txt.addEventListener("change", function () { saveSetting(field.key, txt.value); });
          row.appendChild(txt);
        } else {
          var num = preventAutofill(document.createElement("input"));
          num.type = "number";
          if (field.min != null) num.min = field.min;
          if (field.max != null) num.max = field.max;
          num.value = data.values[field.key];
          num.addEventListener("change", function () { saveSetting(field.key, Number(num.value)); });
          row.appendChild(num);
        }
        settingsRows.appendChild(row);
      });
    });
  }

  window.addEventListener('xgent-workbench-change', event => {
    if (event.detail?.pages?.includes('settings')) loadSettings().catch(() => {});
  });
  document.getElementById("btn-settings").addEventListener("click", function () {
    location.hash = "/settings";
    loadSettings().catch(function (err) { toast("读取配置失败：" + err.message); });
  });
  document.getElementById("btn-close-settings").addEventListener("click", function () {
    settings.classList.remove("open");
  });

  return {
    loadSettings,
    isOpen: () => settings.classList.contains("open"),
    close: () => settings.classList.remove("open")
  };
}
