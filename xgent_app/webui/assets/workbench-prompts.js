/* V3 Prompt files management view: real PromptFileManager files + live assembled system prompt preview. */
import {el,button,message,empty,wb,tag,copyText,inlineState,fmt} from './components.js';
import {toolbar,actions} from './ui.js';

function downloadTextFile(filename, text) {
  const safeName = String(filename || 'prompt.txt').split('/').pop() || 'prompt.txt';
  const url = URL.createObjectURL(new Blob([String(text ?? '')], {type: 'text/plain;charset=utf-8'}));
  const a = el('a', {href: url, download: safeName});
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function callModeLabel(mode) {
  return mode === 'toolcall' ? 'Tool call' : '正则围栏';
}

export function promptsSection(page, data, ctx) {
  const {state, filter, localFilters, render, confirmAction, showError} = ctx;
  const items = Array.isArray(data?.items) ? data.items.map(it => ({...it})) : [];
  let previewData = data?.preview ? {...data.preview} : {};

  if (!items.length) {
    page.append(empty('暂无提示词文件', '未检测到可管理的提示词文件，请检查 prompts/ 目录。'));
    return page;
  }

  let selectedKey = filter('promptKey');
  if (!items.some(it => it.key === selectedKey)) {
    selectedKey = items[0].key;
  }
  let previewMode = previewData.current_agent_mode ? 'on' : 'off';
  let saving = false;

  const feedbackHost = el('div', {class: 'v3-prompt-feedback'});
  const topNote = el('span', {class: 'wb-note'});
  const updateTopNote = () => {
    const modeText = callModeLabel(previewData.current_call_mode);
    const agentText = previewData.current_agent_mode ? 'Agent 已开启' : 'Agent 未开启';
    topNote.textContent = `共 ${items.length} 个文件 · ${agentText} · 调用协议：${modeText} · 修改直接写入 prompts/ 并立即生效`;
  };
  updateTopNote();

  const reloadBtn = button('从磁盘重载全部', async () => {
    if (state.dirty && !confirm('当前有未保存的提示词修改，重载将丢弃这些未保存内容，确定继续？')) return;
    reloadBtn.disabled = true;
    try {
      await wb('prompts/reload', {data: {}});
      state.dirty = false;
      await render();
    } catch (err) {
      showError(feedbackHost, err);
    } finally {
      reloadBtn.disabled = false;
    }
  });

  page.append(
    toolbar(topNote, el('div', {class: 'wb-toolbar-actions'}, reloadBtn)),
    feedbackHost
  );

  // Master-Detail container
  const layout = el('div', {class: 'v3-sheet v3-prompt-layout'});
  const rail = el('aside', {class: 'v3-prompt-rail', 'aria-label': '提示词文件列表'});
  const editorPane = el('section', {class: 'v3-prompt-editor', 'aria-label': '提示词编辑器'});
  layout.append(rail, editorPane);

  // Assembled system prompt preview drawer
  const previewWrap = el('details', {class: 'v3-sheet v3-prompt-preview'});
  const previewSummaryText = el('span', {class: 'v3-prompt-preview-meta'});
  const previewBody = el('div', {class: 'v3-prompt-preview-body'});
  const btnPrevOn = el('button', {type: 'button', class: 'wb-btn'}, 'Agent 开启态');
  const btnPrevOff = el('button', {type: 'button', class: 'wb-btn'}, 'Agent 关闭态');
  const btnPrevCopy = button('复制完整提示词', async () => {
    const text = previewMode === 'on' ? (previewData.agent_on || '') : (previewData.agent_off || '');
    if (!text) return;
    try {
      await copyText(text);
      inlineState(previewBody, '已复制完整组装后的系统提示词');
    } catch (err) {
      showError(previewBody, err);
    }
  });
  const previewPre = el('pre', {class: 'wb-pre v3-prompt-preview-pre'});
  const previewErrBox = el('div');

  function renderPreview() {
    btnPrevOn.classList.toggle('primary', previewMode === 'on');
    btnPrevOff.classList.toggle('primary', previewMode === 'off');
    const text = previewMode === 'on' ? (previewData.agent_on || '') : (previewData.agent_off || '');
    const err = previewMode === 'on' ? (previewData.agent_on_error || '') : (previewData.agent_off_error || '');
    const chars = text.length;
    previewSummaryText.textContent = `当前实际：${previewData.current_agent_mode ? 'Agent 开启' : 'Agent 关闭'}（${callModeLabel(previewData.current_call_mode)}）· 预览 ${fmt(chars)} 字`;
    previewErrBox.replaceChildren();
    if (err) {
      previewErrBox.append(message('组装预览异常：' + err));
      previewPre.hidden = true;
      btnPrevCopy.disabled = true;
    } else {
      previewPre.textContent = text || '（空）';
      previewPre.hidden = false;
      btnPrevCopy.disabled = !text;
    }
  }

  btnPrevOn.onclick = () => { previewMode = 'on'; renderPreview(); };
  btnPrevOff.onclick = () => { previewMode = 'off'; renderPreview(); };

  previewWrap.append(
    el('summary', {class: 'v3-prompt-preview-summary'},
      el('strong', {}, '最终系统提示词组装预览'),
      previewSummaryText
    ),
    previewBody
  );
  previewBody.append(
    el('div', {class: 'v3-prompt-preview-bar'},
      el('div', {class: 'wb-actions'}, btnPrevOn, btnPrevOff),
      btnPrevCopy
    ),
    previewErrBox,
    previewPre
  );

  // Editor state & rendering
  let textarea = null;
  let dirtyBadge = null;
  let statsEl = null;
  let saveBtn = null;
  let revertBtn = null;
  let editorStatus = null;

  function currentItem() {
    return items.find(it => it.key === selectedKey) || items[0];
  }

  function isEditorDirty() {
    const item = currentItem();
    return !!textarea && textarea.value !== item.content;
  }

  function syncDirtyUi() {
    const dirty = isEditorDirty();
    state.dirty = dirty;
    if (dirtyBadge) dirtyBadge.hidden = !dirty;
    if (revertBtn) revertBtn.disabled = !dirty || saving;
    if (saveBtn) saveBtn.disabled = !dirty || saving;
    if (statsEl && textarea) {
      const val = textarea.value;
      const lines = val ? val.split('\n').length : 0;
      statsEl.textContent = `${fmt(val.length)} 字 · ${fmt(lines)} 行`;
    }
    rail.querySelectorAll('.v3-prompt-item').forEach(btn => {
      const isCurrent = btn.dataset.promptKey === selectedKey;
      btn.classList.toggle('active', isCurrent);
      btn.classList.toggle('is-dirty', isCurrent && dirty);
    });
  }

  function renderRail() {
    rail.replaceChildren();
    const groups = [
      {id: 'core', label: '核心对话提示词'},
      {id: 'extras', label: '辅助提示词 (extras/)'},
    ];
    for (const grp of groups) {
      const groupItems = items.filter(it => (it.group || 'extras') === grp.id);
      if (!groupItems.length) continue;
      rail.append(el('div', {class: 'v3-prompt-group-label'}, grp.label));
      for (const item of groupItems) {
        const badge = item.has_default
          ? el('span', {class: 'v3-prompt-badge' + (item.is_default ? '' : ' is-custom')}, item.is_default ? '原版' : '已改')
          : null;
        const btn = el('button', {
          type: 'button',
          class: 'v3-prompt-item' + (item.key === selectedKey ? ' active' : ''),
          'data-prompt-key': item.key,
          onclick: () => {
            if (item.key === selectedKey) return;
            if (isEditorDirty() && !confirm('当前提示词有未保存修改，确定放弃并切换？')) return;
            state.dirty = false;
            selectedKey = item.key;
            localFilters({promptKey: selectedKey});
            renderRail();
            renderEditor();
          },
        },
          el('div', {class: 'v3-prompt-item-top'},
            el('span', {class: 'v3-prompt-item-title'}, item.label),
            badge
          ),
          el('div', {class: 'v3-prompt-item-sub'},
            el('code', {}, item.filename),
            el('span', {}, `${fmt(item.chars)} 字`)
          )
        );
        rail.append(btn);
      }
    }
  }

  async function doSave() {
    const item = currentItem();
    if (!textarea || saving) return;
    if (!isEditorDirty()) return;
    saving = true;
    syncDirtyUi();
    editorStatus.replaceChildren();
    try {
      const res = await wb('prompts/save', {
        data: {key: item.key, content: textarea.value, revision: item.revision},
      });
      Object.assign(item, res.item);
      if (res.preview) previewData = res.preview;
      textarea.value = item.content;
      state.dirty = false;
      updateTopNote();
      renderRail();
      renderPreview();
      syncDirtyUi();
      inlineState(editorStatus, `已保存 ${item.label}（${fmt(item.chars)} 字），已同步写入文件并生效`);
    } catch (err) {
      showError(editorStatus, err);
    } finally {
      saving = false;
      syncDirtyUi();
    }
  }

  function renderEditor() {
    const item = currentItem();
    editorPane.replaceChildren();
    dirtyBadge = el('span', {class: 'wb-tag v3-prompt-dirty-tag', hidden: true}, '未保存');
    statsEl = el('span', {class: 'wb-note'}, `${fmt(item.chars)} 字 · ${fmt(item.lines)} 行`);
    editorStatus = el('div', {class: 'v3-prompt-status'});

    const head = el('div', {class: 'v3-prompt-editor-head'},
      el('div', {class: 'v3-prompt-editor-title-wrap'},
        el('div', {class: 'v3-prompt-editor-title-row'},
          el('h3', {}, item.label),
          el('code', {class: 'v3-prompt-file-pill'}, item.filename),
          item.required ? tag('核心必需') : null,
          dirtyBadge
        ),
        item.description ? el('p', {class: 'v3-prompt-editor-desc'}, item.description) : null,
        el('p', {class: 'v3-prompt-editor-path', title: item.path}, '磁盘路径：', el('code', {}, item.path))
      )
    );

    textarea = el('textarea', {
      class: 'v3-prompt-textarea',
      'aria-label': item.label + '内容',
      spellcheck: 'false',
      rows: 18,
    });
    textarea.value = item.content;
    textarea.addEventListener('input', syncDirtyUi);
    textarea.addEventListener('keydown', e => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        e.preventDefault();
        doSave();
      }
    });

    const dlBtn = button('下载 .txt', () => downloadTextFile(item.filename, textarea.value));
    revertBtn = button('撤销修改', () => {
      textarea.value = item.content;
      editorStatus.replaceChildren();
      syncDirtyUi();
    });
    saveBtn = button('保存修改 (Ctrl+S)', () => doSave(), 'primary');

    const resetBtn = item.has_default ? button('恢复原版默认', () => {
      confirmAction(
        `恢复「${item.label}」原版默认`,
        `将用随程序附带的默认模板覆盖 ${item.filename}。此操作会立即生效。`,
        async () => {
          const res = await wb('prompts/reset', {data: {key: item.key, confirm: true}});
          Object.assign(item, res.item);
          if (res.preview) previewData = res.preview;
          textarea.value = item.content;
          state.dirty = false;
        },
        null,
        async () => {
          updateTopNote();
          renderRail();
          renderPreview();
          syncDirtyUi();
          inlineState(editorStatus, `已将「${item.label}」恢复为原版默认模板`);
        }
      );
    }) : null;
    if (resetBtn && item.is_default) resetBtn.disabled = true;

    const foot = el('div', {class: 'v3-sheet-foot v3-prompt-foot'},
      el('div', {class: 'v3-prompt-foot-left'}, statsEl),
      actions(dlBtn, resetBtn, revertBtn, saveBtn)
    );

    editorPane.append(head, textarea, editorStatus, foot);
    syncDirtyUi();
  }

  renderRail();
  renderEditor();
  renderPreview();
  page.append(layout, previewWrap);
  return page;
}
