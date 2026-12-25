/* Native Web ask-x form: optimistic zero-flicker draft sync, auto-saved inputs, collapsed answer summary. */
import {preventAutofill} from './input-policy.js';

const TYPE_LABELS = {single: '单选', multi: '多选', text: '文本', secret: '密钥'};
const STATUS_TITLES = {pending: '需要你的输入', submitted: '表单已提交', cancelled: '表单已取消', expired: '表单已失效'};

function mergeDraft(snapshot, current, dirtyFields) {
  const draft = structuredClone(snapshot.draft || {});
  for (const q of snapshot.questions) {
    if (q.type === 'secret' || !dirtyFields.has(q.id)) continue;
    draft[q.id] = structuredClone(current[q.id] || {});
  }
  return draft;
}

function questionAnswered(q, entry, secretValue = '') {
  if (q.type === 'secret') return Boolean(entry?.filled || String(secretValue || '').length > 0);
  if (q.type === 'text') return Boolean(String(entry?.custom || '').trim());
  const selected = entry?.selected || [];
  return selected.length > 0 || Boolean(String(entry?.custom || '').trim());
}

function formatQuestionSummary(q, entry) {
  if (q.type === 'secret') {
    return entry?.filled ? {text: `🔒 $${q.var}（已安全录入）`, muted: false} : {text: '未录入', muted: true};
  }
  if (q.type === 'text') {
    const text = String(entry?.custom || '').trim();
    return text ? {text, muted: false} : {text: '未填写', muted: true};
  }
  const parts = (entry?.selected || [])
    .filter(idx => Number.isInteger(idx) && idx >= 0 && idx < q.options.length)
    .map(idx => q.options[idx]);
  const custom = String(entry?.custom || '').trim();
  if (custom) parts.push(custom);
  return parts.length ? {text: parts.join('、'), muted: false} : {text: '未选择', muted: true};
}

export function syncAskForm(entry, snapshot, options = {}) {
  if (!snapshot || snapshot.version !== 1) return;
  if (entry.askState?.snapshot.id === snapshot.id) {
    const state = entry.askState;
    if (snapshot.revision < state.snapshot.revision) return;
    const wasPending = state.snapshot.status === 'pending';
    state.snapshot = snapshot;
    if (snapshot.status !== 'pending') {
      state.dirtyFields.clear();
      state.missingIds.clear();
      if (wasPending) state.expanded = false;
      state.draft = structuredClone(snapshot.draft || {});
    } else if (!state.submitting) {
      state.draft = mergeDraft(snapshot, state.draft, state.dirtyFields);
      if (state.dirtyFields.size) state.saveLocal();
    }
    state.paint();
    return;
  }

  entry.askNode?.remove();
  entry.btns?.remove();
  entry.btns = null;
  entry.bubble?.classList.add('has-ask-form');

  const node = document.createElement('form');
  node.className = 'web-ask-form';
  node.setAttribute('aria-label', 'Agent 提问表单');
  node.noValidate = true;
  preventAutofill(node);

  const key = 'xgent-ask-draft:' + snapshot.conversation_id + ':' + snapshot.id;
  const state = {
    snapshot,
    draft: structuredClone(snapshot.draft || {}),
    dirtyFields: new Set(),
    fieldSerials: new Map(),
    missingIds: new Set(),
    saving: false,
    submitting: false,
    resaveQueued: false,
    timer: null,
    writes: Promise.resolve(),
    fields: [],
    settled: false,
    expanded: false,
    noticeText: '',
    noticeError: false,
  };
  entry.askState = state;
  entry.askNode = node;

  // Restore any local unsaved edits across page reload (secrets are never stored).
  try {
    const local = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (snapshot.status === 'pending' && local?.draft && typeof local.draft === 'object') {
      const savedDirty = Array.isArray(local.dirty_fields)
        ? local.dirty_fields
        : Array.isArray(local.unsaved_fields)
          ? local.unsaved_fields
          : (local.revision === snapshot.revision ? snapshot.questions.map(q => q.id) : []);
      for (const q of snapshot.questions) {
        if (q.type === 'secret') continue;
        if (savedDirty.includes(q.id) && local.draft[q.id]) {
          state.dirtyFields.add(q.id);
          state.fieldSerials.set(q.id, 1);
        }
      }
      if (state.dirtyFields.size) {
        state.draft = mergeDraft(snapshot, local.draft, state.dirtyFields);
      } else {
        sessionStorage.removeItem(key);
      }
    } else if (local) {
      sessionStorage.removeItem(key);
    }
  } catch {}

  const saveLocal = state.saveLocal = () => {
    const safe = {};
    for (const q of state.snapshot.questions) {
      if (q.type !== 'secret') safe[q.id] = state.draft[q.id] || {};
    }
    try {
      sessionStorage.setItem(key, JSON.stringify({
        revision: state.snapshot.revision,
        draft: safe,
        dirty_fields: [...state.dirtyFields],
      }));
    } catch {}
  };

  function buildDraftPayload() {
    const draft = {};
    for (const q of state.snapshot.questions) {
      if (q.type === 'secret') continue;
      const cur = state.draft[q.id] || {};
      const entryObj = {};
      if (q.type === 'single' || q.type === 'multi') {
        entryObj.selected = Array.isArray(cur.selected) ? [...cur.selected] : [];
      }
      if (q.type === 'text' || q.other) {
        entryObj.custom = typeof cur.custom === 'string' ? cur.custom : '';
      }
      if (q.type === 'single' && entryObj.selected?.length && String(entryObj.custom || '').trim()) {
        entryObj.selected = [];
      }
      draft[q.id] = entryObj;
    }
    return draft;
  }

  function collectSecrets() {
    const secrets = {};
    for (const field of state.fields) {
      if (field.q.type === 'secret' && field.input?.value) {
        secrets[field.q.id] = field.input.value;
      }
    }
    return secrets;
  }

  function getSecretValue(qid) {
    const field = state.fields.find(item => item.q.id === qid);
    return field?.q.type === 'secret' ? (field.input?.value || '') : '';
  }

  async function fetchLatest() {
    if (options.load) return await options.load();
    const res = await fetch(
      '/api/workbench/ask?id=' + encodeURIComponent(state.snapshot.id) +
      '&conversation_id=' + encodeURIComponent(state.snapshot.conversation_id),
      {credentials: 'same-origin'},
    );
    if (!res.ok) return null;
    return await res.json();
  }

  async function postAsk(payload) {
    if (options.request) return await options.request(payload);
    const response = await fetch('/api/workbench/ask', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    const data = await response.json();
    if (!response.ok) {
      const err = new Error(data.error || '表单保存失败');
      err.status = response.status;
      throw err;
    }
    return data;
  }

  function scheduleSilentSave(delayMs = 350) {
    clearTimeout(state.timer);
    if (state.snapshot.status !== 'pending' || state.submitting) return;
    state.timer = setTimeout(() => { flushSilentSave(); }, delayMs);
  }

  function flushSilentSave() {
    clearTimeout(state.timer);
    if (state.snapshot.status !== 'pending' || state.submitting || !state.dirtyFields.size) return state.writes;
    if (state.saving) {
      state.resaveQueued = true;
      return state.writes;
    }
    state.writes = state.writes.catch(() => {}).then(async () => {
      if (state.snapshot.status !== 'pending' || state.submitting || !state.dirtyFields.size) return;
      state.saving = true;
      state.resaveQueued = false;
      const sentSerials = new Map(state.fieldSerials);
      const draft = buildDraftPayload();
      try {
        let data;
        try {
          data = await postAsk({
            id: state.snapshot.id,
            conversation_id: state.snapshot.conversation_id,
            revision: state.snapshot.revision,
            action: 'save',
            draft,
            secrets: {},
          });
        } catch (err) {
          if (String(err?.message || '').includes('其他页面更新')) {
            const latest = await fetchLatest();
            if (latest) {
              state.snapshot = latest;
              if (latest.status !== 'pending') {
                state.dirtyFields.clear();
                state.draft = structuredClone(latest.draft || {});
                sessionStorage.removeItem(key);
                return;
              }
              state.draft = mergeDraft(latest, state.draft, state.dirtyFields);
              data = await postAsk({
                id: state.snapshot.id,
                conversation_id: state.snapshot.conversation_id,
                revision: state.snapshot.revision,
                action: 'save',
                draft: buildDraftPayload(),
                secrets: {},
              });
            } else {
              throw err;
            }
          } else {
            throw err;
          }
        }
        state.snapshot = data;
        for (const [qid, serial] of sentSerials) {
          if (state.fieldSerials.get(qid) === serial) state.dirtyFields.delete(qid);
        }
        state.draft = mergeDraft(data, state.draft, state.dirtyFields);
        if (state.dirtyFields.size) saveLocal();
        else sessionStorage.removeItem(key);
        if (!state.noticeError) {
          state.noticeText = data.status === 'pending' ? '已自动保存' : '';
        }
      } catch (error) {
        state.noticeError = true;
        state.noticeText = error.message || '草稿保存失败';
        try {
          const latest = await fetchLatest();
          if (latest) {
            state.snapshot = latest;
            if (latest.status !== 'pending') {
              state.dirtyFields.clear();
              state.draft = structuredClone(latest.draft || {});
              sessionStorage.removeItem(key);
            }
          }
        } catch {}
      } finally {
        state.saving = false;
        state.paint();
        if ((state.resaveQueued || state.dirtyFields.size) && !state.submitting && state.snapshot.status === 'pending') {
          state.resaveQueued = false;
          scheduleSilentSave(120);
        }
      }
    });
    return state.writes;
  }

  function settleAction(action) {
    clearTimeout(state.timer);
    if (state.snapshot.status !== 'pending' || state.submitting) return state.writes;
    if (action === 'submit') {
      const missing = state.snapshot.questions.filter(q => !q.optional && !questionAnswered(q, state.draft[q.id], getSecretValue(q.id)));
      if (missing.length) {
        state.missingIds = new Set(missing.map(q => q.id));
        const names = missing.map(q => q.label || ('Q' + (Number(q.id) + 1))).join('、');
        state.noticeError = true;
        state.noticeText = '请先完成必答题：' + names;
        state.paint();
        const firstField = state.fields.find(f => f.q.id === missing[0].id);
        if (firstField) {
          firstField.group.scrollIntoView({behavior: 'smooth', block: 'nearest'});
          (firstField.input || firstField.options[0]?.button)?.focus?.({preventScroll: true});
        }
        return state.writes;
      }
    }
    state.writes = state.writes.catch(() => {}).then(async () => {
      if (state.snapshot.status !== 'pending') return;
      state.submitting = true;
      state.missingIds.clear();
      state.noticeError = false;
      state.noticeText = action === 'submit' ? '正在提交…' : '正在取消…';
      state.paint();
      const secrets = action === 'submit' ? collectSecrets() : {};
      try {
        let data;
        try {
          data = await postAsk({
            id: state.snapshot.id,
            conversation_id: state.snapshot.conversation_id,
            revision: state.snapshot.revision,
            action,
            draft: buildDraftPayload(),
            secrets,
          });
        } catch (err) {
          if (String(err?.message || '').includes('其他页面更新')) {
            const latest = await fetchLatest();
            if (latest) {
              state.snapshot = latest;
              if (latest.status !== 'pending') {
                data = latest;
              } else {
                state.draft = mergeDraft(latest, state.draft, state.dirtyFields);
                data = await postAsk({
                  id: state.snapshot.id,
                  conversation_id: state.snapshot.conversation_id,
                  revision: state.snapshot.revision,
                  action,
                  draft: buildDraftPayload(),
                  secrets,
                });
              }
            } else {
              throw err;
            }
          } else {
            throw err;
          }
        }
        state.snapshot = data;
        state.dirtyFields.clear();
        state.draft = structuredClone(data.draft || {});
        if (data.status !== 'pending') {
          state.expanded = false;
          sessionStorage.removeItem(key);
          for (const field of state.fields) {
            if (field.q.type === 'secret' && field.input) field.input.value = '';
          }
          state.noticeText = data.status === 'submitted' ? '已提交' : data.status === 'cancelled' ? '已取消' : '已结束';
        }
      } catch (error) {
        state.noticeError = true;
        state.noticeText = error.message || '提交失败';
        try {
          const latest = await fetchLatest();
          if (latest) state.snapshot = latest;
        } catch {}
      } finally {
        state.submitting = false;
        state.paint();
        if (state.snapshot.status !== 'pending' && !state.settled) {
          state.settled = true;
          options.onSettled?.(state.snapshot);
        }
      }
    });
    return state.writes;
  }

  function markChanged(qid, delayMs = 350) {
    state.missingIds.delete(qid);
    state.noticeError = false;
    state.dirtyFields.add(qid);
    state.fieldSerials.set(qid, (state.fieldSerials.get(qid) || 0) + 1);
    saveLocal();
    state.paint();
    scheduleSilentSave(delayMs);
  }

  // Card header
  const head = document.createElement('div');
  head.className = 'web-ask-head';
  const headMain = document.createElement('div');
  headMain.className = 'web-ask-head-main';
  const dot = document.createElement('span');
  dot.className = 'web-ask-dot';
  dot.setAttribute('aria-hidden', 'true');
  const titleEl = document.createElement('span');
  titleEl.className = 'web-ask-title';
  headMain.append(dot, titleEl);

  const headSide = document.createElement('div');
  headSide.className = 'web-ask-head-side';
  const progressEl = document.createElement('span');
  progressEl.className = 'web-ask-progress';
  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'web-ask-toggle';
  toggleBtn.onclick = () => {
    state.expanded = !state.expanded;
    state.paint();
  };
  headSide.append(progressEl, toggleBtn);
  head.append(headMain, headSide);

  // Collapsed answer summary (shown when submitted/cancelled/expired)
  const summaryEl = document.createElement('div');
  summaryEl.className = 'web-ask-summary';

  // Interactive questions body
  const bodyEl = document.createElement('div');
  bodyEl.className = 'web-ask-body';

  for (const q of snapshot.questions) {
    const group = document.createElement('fieldset');
    group.className = 'web-ask-question';
    group.dataset.qid = q.id;

    const legend = document.createElement('legend');
    legend.className = 'web-ask-legend';
    const meta = document.createElement('span');
    meta.className = 'web-ask-q-meta';
    if (q.label) {
      const lbl = document.createElement('span');
      lbl.className = 'web-ask-q-label';
      lbl.textContent = q.label;
      meta.append(lbl);
    }
    const typeTag = document.createElement('span');
    typeTag.className = 'web-ask-q-type';
    typeTag.textContent = TYPE_LABELS[q.type] || q.type;
    meta.append(typeTag);
    if (q.optional) {
      const optTag = document.createElement('span');
      optTag.className = 'web-ask-q-optional';
      optTag.textContent = '选填';
      meta.append(optTag);
    }
    const promptEl = document.createElement('span');
    promptEl.className = 'web-ask-q-prompt';
    promptEl.textContent = q.prompt;
    legend.append(meta, promptEl);
    group.append(legend);

    const field = {q, group, typeTag, options: []};
    state.fields.push(field);

    if (q.type === 'single' || q.type === 'multi') {
      group.setAttribute('role', q.type === 'single' ? 'radiogroup' : 'group');
      group.setAttribute('aria-label', q.prompt);
      const list = document.createElement('div');
      list.className = 'web-ask-choices';
      q.options.forEach((text, index) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'web-ask-choice';
        button.setAttribute('role', q.type === 'single' ? 'radio' : 'checkbox');
        const mark = document.createElement('span');
        mark.className = 'web-ask-check';
        mark.setAttribute('aria-hidden', 'true');
        const label = document.createElement('span');
        label.className = 'web-ask-choice-text';
        label.textContent = text;
        button.append(mark, label);
        button.onclick = () => {
          if (state.snapshot.status !== 'pending' || state.submitting) return;
          const answer = state.draft[q.id] ||= {};
          const selected = new Set(answer.selected || []);
          if (q.type === 'single') {
            answer.selected = [index];
            answer.custom = '';
          } else {
            if (selected.has(index)) selected.delete(index);
            else selected.add(index);
            answer.selected = [...selected].sort((a, b) => a - b);
          }
          markChanged(q.id, 350);
        };
        field.options.push({button, mark, index});
        list.append(button);
      });
      group.append(list);
    }

    if (q.type === 'text' || q.type === 'secret' || q.other) {
      const label = document.createElement('label');
      label.className = 'web-ask-input';
      const title = document.createElement('span');
      title.className = 'web-ask-input-label';
      title.textContent = q.type === 'secret'
        ? '密钥 $' + q.var
        : q.type === 'text'
          ? (q.optional ? '填写答案（选填）' : '填写答案')
          : '自定义答案';
      const input = document.createElement(q.type === 'secret' ? 'input' : 'textarea');
      if (q.type === 'secret') {
        input.type = 'password';
        input.placeholder = '输入密钥（明文不会发给 AI）';
      } else {
        input.rows = 2;
        input.placeholder = q.other ? '或在此输入自定义答案…' : (q.optional ? '选填，可直接留空…' : '请输入内容…');
        input.value = state.draft[q.id]?.custom || '';
      }
      preventAutofill(input);
      input.setAttribute('aria-label', q.prompt + (q.other ? ' · 自定义答案' : ''));
      input.maxLength = 20000;
      input.oninput = () => {
        if (q.type === 'secret') {
          state.missingIds.delete(q.id);
          state.noticeError = false;
          state.paint();
          return;
        }
        const answer = state.draft[q.id] ||= {};
        answer.custom = input.value;
        if (q.type === 'single' && input.value.trim()) answer.selected = [];
        markChanged(q.id, 550);
      };
      if (q.type !== 'secret') {
        input.onblur = () => {
          if (state.dirtyFields.has(q.id)) flushSilentSave();
        };
      }
      input.onkeydown = event => {
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
          event.preventDefault();
          settleAction('submit');
        }
      };
      label.append(title, input);
      group.append(label);
      field.input = input;
    }

    bodyEl.append(group);
  }

  // Action bar
  const actions = document.createElement('div');
  actions.className = 'web-ask-actions';
  const submit = document.createElement('button');
  submit.type = 'submit';
  submit.className = 'web-ask-submit';
  submit.textContent = '提交';
  const cancel = document.createElement('button');
  cancel.type = 'button';
  cancel.className = 'web-ask-cancel';
  cancel.textContent = '取消';
  cancel.onclick = () => settleAction('cancel');
  const notice = document.createElement('span');
  notice.className = 'web-ask-notice';
  notice.setAttribute('role', 'status');
  notice.setAttribute('aria-live', 'polite');
  actions.append(submit, cancel, notice);

  node.append(head, summaryEl, bodyEl, actions);
  node.onsubmit = event => {
    event.preventDefault();
    settleAction('submit');
  };

  function renderSummary() {
    summaryEl.replaceChildren();
    const st = state.snapshot.status;
    if (st === 'submitted') {
      const list = document.createElement('dl');
      list.className = 'web-ask-summary-list';
      for (const q of state.snapshot.questions) {
        const item = document.createElement('div');
        item.className = 'web-ask-summary-item';
        const dt = document.createElement('dt');
        dt.textContent = (q.label ? q.label + ' · ' : '') + q.prompt;
        const dd = document.createElement('dd');
        const formatted = formatQuestionSummary(q, state.snapshot.draft[q.id]);
        dd.textContent = formatted.text;
        if (formatted.muted) dd.classList.add('is-muted');
        item.append(dt, dd);
        list.append(item);
      }
      summaryEl.append(list);
      return;
    }
    const p = document.createElement('p');
    p.className = 'web-ask-summary-note';
    p.textContent = st === 'cancelled'
      ? '已取消本次填写，未向 AI 提交答案。'
      : '表单已失效，如需继续请让 AI 重新发起。';
    summaryEl.append(p);
  }

  state.paint = () => {
    const st = state.snapshot.status;
    const closed = st !== 'pending';
    node.dataset.status = st;
    titleEl.textContent = STATUS_TITLES[st] || '表单已结束';

    if (closed) {
      progressEl.hidden = true;
      toggleBtn.hidden = false;
      toggleBtn.textContent = state.expanded ? '收起原表单' : '查看原表单';
      toggleBtn.setAttribute('aria-expanded', String(state.expanded));
      renderSummary();
      summaryEl.hidden = state.expanded;
      bodyEl.hidden = !state.expanded;
    } else {
      const reqQs = state.snapshot.questions.filter(q => !q.optional);
      const totalQs = state.snapshot.questions.length;
      const answeredReq = reqQs.filter(q => questionAnswered(q, state.draft[q.id], getSecretValue(q.id))).length;
      const answeredAll = state.snapshot.questions.filter(q => questionAnswered(q, state.draft[q.id], getSecretValue(q.id))).length;
      progressEl.hidden = false;
      progressEl.textContent = reqQs.length < totalQs
        ? `必答 ${answeredReq}/${reqQs.length}`
        : `已答 ${answeredAll}/${totalQs}`;
      toggleBtn.hidden = true;
      summaryEl.hidden = true;
      bodyEl.hidden = false;
    }

    for (const field of state.fields) {
      const q = field.q;
      const ans = state.draft[q.id] || {};
      field.group.disabled = closed;
      field.group.classList.toggle('is-missing', !closed && state.missingIds.has(q.id));

      if (q.type === 'multi') {
        const count = (ans.selected || []).length + (String(ans.custom || '').trim() ? 1 : 0);
        field.typeTag.textContent = count > 0 ? `多选 · 已选 ${count} 项` : '多选';
      }

      for (const option of field.options) {
        const checked = (ans.selected || []).includes(option.index);
        option.button.setAttribute('aria-checked', String(checked));
        option.mark.textContent = checked ? '✓' : '';
        // Never disable choices during silent background draft saves — zero flicker & zero swallowed clicks!
        option.button.disabled = closed || state.submitting;
      }

      if (field.input && q.type !== 'secret' && document.activeElement !== field.input) {
        field.input.value = ans.custom || '';
      }
      if (field.input && q.type === 'secret') {
        if (state.snapshot.draft[q.id]?.filled) field.input.placeholder = '✓ 已安全录入（留空保留原值）';
        else field.input.placeholder = '输入密钥（明文不会发给 AI）';
      }
    }

    actions.hidden = closed || Boolean(options.nativeButtons);
    submit.disabled = state.submitting;
    cancel.disabled = state.submitting;

    if (closed) {
      clearTimeout(state.timer);
      sessionStorage.removeItem(key);
      for (const field of state.fields) {
        if (field.q.type === 'secret' && field.input) field.input.value = '';
      }
    }

    notice.textContent = state.noticeText;
    notice.classList.toggle('is-error', Boolean(state.noticeError));
    options.onState?.(state);
  };

  state.submit = () => settleAction('submit');
  state.cancel = () => settleAction('cancel');
  entry.bubble.insertBefore(node, entry.footer || null);
  state.paint();

  // If restored local edits from sessionStorage are dirty, sync quietly to server.
  if (snapshot.status === 'pending' && state.dirtyFields.size) {
    scheduleSilentSave(200);
  }
}
