/* Browser-native Web Speech API voice dictation (zero config, verbatim transcript). */

const VOICE_LANG_STORAGE_KEY = 'xgent-voice-lang';
const SUPPORTED_LANGS = [
  { code: 'zh-CN', label: '中文' },
  { code: 'en-US', label: 'EN' },
];

function getSpeechRecognitionCtor() {
  return window.SpeechRecognition || window.webkitSpeechRecognition || null;
}

function readSavedLang() {
  try {
    const saved = localStorage.getItem(VOICE_LANG_STORAGE_KEY);
    if (SUPPORTED_LANGS.some(item => item.code === saved)) return saved;
  } catch (e) {}
  return 'zh-CN';
}

function saveLang(code) {
  try { localStorage.setItem(VOICE_LANG_STORAGE_KEY, code); } catch (e) {}
}

function langLabel(code) {
  const found = SUPPORTED_LANGS.find(item => item.code === code);
  return found ? found.label : code;
}

const CJK_RE_CLASS = '\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\u3000-\u303F\uFF00-\uFFEF';
const CJK_SPACE_BETWEEN_RE = new RegExp('([' + CJK_RE_CLASS + '])[ \t\u00A0\u3000]+(?=[' + CJK_RE_CLASS + '])', 'g');
const CJK_ASCII_PUNCT_RE = new RegExp('([' + CJK_RE_CLASS + '])[ \t\u00A0\u3000]+([,.;:!?])', 'g');
const CJK_AFTER_ASCII_PUNCT_RE = new RegExp('([' + CJK_RE_CLASS + '][,.;:!?])[ \t\u00A0\u3000]+(?=[' + CJK_RE_CLASS + '])', 'g');
const CJK_END_RE = new RegExp('[' + CJK_RE_CLASS + ']$');
const CJK_LEAD_SPACE_RE = new RegExp('^[ \t\u00A0\u3000]+(?=[' + CJK_RE_CLASS + '])');
const CJK_TRAIL_SPACE_RE = new RegExp('([' + CJK_RE_CLASS + '])[ \t\u00A0\u3000]+$');

export function normalizeVoiceTranscript(text, options) {
  if (!text) return '';
  let out = String(text);
  out = out.replace(CJK_SPACE_BETWEEN_RE, '$1');
  out = out.replace(CJK_ASCII_PUNCT_RE, '$1$2');
  out = out.replace(CJK_AFTER_ASCII_PUNCT_RE, '$1');
  const opts = options || {};
  if (opts.stripLeadingBeforeCjk) {
    out = out.replace(CJK_LEAD_SPACE_RE, '');
  }
  if (opts.stripTrailingAfterCjk) {
    out = out.replace(CJK_TRAIL_SPACE_RE, '$1');
  }
  return out;
}

function friendlySpeechError(code) {
  switch (code) {
    case 'not-allowed':
    case 'service-not-allowed':
      return '未授予麦克风权限，请在浏览器地址栏允许麦克风访问。';
    case 'audio-capture':
      return '未检测到可用麦克风设备，请检查系统录音设置。';
    case 'network':
      return '浏览器内置语音服务连接失败（Chrome 需可访问 Google 语音服务，或改用 Edge）。';
    case 'no-speech':
      return '未检测到语音输入，请靠近麦克风说话。';
    case 'language-not-supported':
      return '当前浏览器不支持所选语音识别语言。';
    default:
      return '语音识别已中断：' + (code || '未知错误');
  }
}

export function createChatVoice(ctx) {
  const input = ctx.input;
  const btnVoice = ctx.btnVoice;
  const statusEl = ctx.statusEl;
  const toast = ctx.toast || function () {};
  const syncSendState = ctx.syncSendState || function () {};
  const updateInputHeight = ctx.updateInputHeight || function () {};
  const saveDraft = ctx.saveDraft || function () {};
  const triggerHaptic = ctx.triggerHaptic || function () {};

  let recognition = null;
  let recording = false;
  let manualStop = false;
  let restartForLang = false;
  let internalWrite = false;
  let currentLang = readSavedLang();

  // 光标锚点：将语音转写原样插入当前光标处，若有选中文本则直接覆盖选区。
  let anchorPrefix = '';
  let anchorSuffix = '';
  let committed = '';
  let interim = '';
  let pendingSelection = null;
  let resultOffset = 0;
  let lastFinalIndex = 0;
  let lastCaret = null;

  function syncButtonUI() {
    if (!btnVoice) return;
    btnVoice.classList.toggle('recording', recording);
    btnVoice.setAttribute('aria-pressed', String(recording));
    btnVoice.title = recording
      ? '停止语音输入 (Esc)'
      : '语音输入（浏览器内置识别 · ' + langLabel(currentLang) + '）';
  }

  function renderStatusBar() {
    if (!statusEl) return;
    if (!recording) {
      statusEl.hidden = true;
      statusEl.replaceChildren();
      return;
    }
    statusEl.hidden = false;
    let dot = statusEl.querySelector('.voice-dot');
    let textNode = statusEl.querySelector('.voice-text');
    let langBtn = statusEl.querySelector('.voice-lang-btn');
    let stopBtn = statusEl.querySelector('.voice-stop-btn');
    if (!dot) {
      statusEl.replaceChildren();
      dot = document.createElement('span');
      dot.className = 'voice-dot';
      dot.setAttribute('aria-hidden', 'true');

      textNode = document.createElement('span');
      textNode.className = 'voice-text';

      const controls = document.createElement('span');
      controls.className = 'voice-controls';

      langBtn = document.createElement('button');
      langBtn.type = 'button';
      langBtn.className = 'voice-mini-btn voice-lang-btn';
      langBtn.title = '切换语音识别语言（中文 / 英文）';
      langBtn.addEventListener('mousedown', function (e) {
        if (e.button === 0) {
          rememberSelection();
          e.preventDefault();
        }
      });
      langBtn.addEventListener('click', toggleLang);

      stopBtn = document.createElement('button');
      stopBtn.type = 'button';
      stopBtn.className = 'voice-mini-btn voice-stop-btn';
      stopBtn.textContent = '停止';
      stopBtn.addEventListener('mousedown', function (e) {
        if (e.button === 0) e.preventDefault();
      });
      stopBtn.addEventListener('click', () => stop(true));

      controls.append(langBtn, stopBtn);
      statusEl.append(dot, textNode, controls);
    }
    const preview = interim.trim();
    textNode.textContent = preview ? '正在听写：' + preview : '正在听写（' + langLabel(currentLang) + '）… 直接说话即可逐字填入';
    langBtn.textContent = langLabel(currentLang);
  }

  function rememberSelection() {
    if (!input) return;
    const val = input.value || '';
    const start = typeof input.selectionStart === 'number' ? input.selectionStart : val.length;
    const end = typeof input.selectionEnd === 'number' ? input.selectionEnd : start;
    pendingSelection = { start: start, end: end, value: val };
  }

  function applyTranscriptToInput(nextCommitted, nextInterim, finalizing) {
    const stripLead = !anchorPrefix || CJK_END_RE.test(anchorPrefix);
    const isZh = String(currentLang || '').toLowerCase().startsWith('zh');
    committed = normalizeVoiceTranscript(nextCommitted, {
      stripLeadingBeforeCjk: stripLead,
      stripTrailingAfterCjk: Boolean(finalizing && isZh && !nextInterim),
    });
    interim = normalizeVoiceTranscript(nextInterim, {
      stripLeadingBeforeCjk: !committed ? stripLead : CJK_END_RE.test(committed),
    });
    const inserted = normalizeVoiceTranscript(committed + interim, {
      stripLeadingBeforeCjk: stripLead,
      stripTrailingAfterCjk: Boolean(finalizing && isZh),
    });
    const nextValue = anchorPrefix + inserted + anchorSuffix;
    const caret = anchorPrefix.length + inserted.length;
    lastCaret = caret;
    internalWrite = true;
    try {
      input.value = nextValue;
      try { input.setSelectionRange(caret, caret); } catch (e) {}
      updateInputHeight();
      syncSendState();
      saveDraft(nextValue);
    } finally {
      internalWrite = false;
    }
    renderStatusBar();
  }

  function captureAnchor(usePending) {
    const val = input.value || '';
    let start = typeof input.selectionStart === 'number' ? input.selectionStart : val.length;
    let end = typeof input.selectionEnd === 'number' ? input.selectionEnd : start;
    if (usePending && pendingSelection && pendingSelection.value === val) {
      start = Math.max(0, Math.min(val.length, pendingSelection.start));
      end = Math.max(start, Math.min(val.length, pendingSelection.end));
    }
    anchorPrefix = val.slice(0, start);
    anchorSuffix = val.slice(end);
    committed = '';
    interim = '';
    lastCaret = start === end ? start : null;
    return { start: start, end: end };
  }

  function reanchorDuringRecording() {
    if (!recording || internalWrite) return;
    resultOffset = lastFinalIndex;
    captureAnchor(false);
  }

  function start() {
    if (recording) return;
    const Ctor = getSpeechRecognitionCtor();
    if (!Ctor) {
      toast('当前浏览器不支持内置语音识别，建议使用 Chrome 或 Edge。', true);
      return;
    }
    if (window.isSecureContext === false) {
      toast('浏览器要求在 HTTPS（如 CF 隧道）或 localhost 下才能使用语音输入。', true);
      return;
    }

    const range = captureAnchor(true);
    pendingSelection = null;
    resultOffset = 0;
    lastFinalIndex = 0;
    manualStop = false;
    restartForLang = false;

    if (input) {
      internalWrite = true;
      try {
        input.focus({ preventScroll: true });
        input.setSelectionRange(range.start, range.end);
      } catch (e) {
      } finally {
        internalWrite = false;
      }
    }

    const rec = new Ctor();
    rec.continuous = true;
    rec.interimResults = true;
    rec.maxAlternatives = 1;
    rec.lang = currentLang;

    rec.onstart = function () {
      if (recognition !== rec) return;
      recording = true;
      syncButtonUI();
      renderStatusBar();
      triggerHaptic();
    };

    rec.onresult = function (event) {
      if (recognition !== rec) return;
      let finalChunk = '';
      let interimChunk = '';
      for (let i = resultOffset; i < event.results.length; i++) {
        const res = event.results[i];
        const transcript = res && res[0] && typeof res[0].transcript === 'string' ? res[0].transcript : '';
        if (!transcript) continue;
        if (res.isFinal) {
          finalChunk += transcript;
          lastFinalIndex = i + 1;
        } else {
          interimChunk += transcript;
        }
      }
      if (!finalChunk && !interimChunk) return;
      applyTranscriptToInput(finalChunk, interimChunk);
    };

    rec.onerror = function (event) {
      if (recognition !== rec) return;
      const errCode = event && event.error ? String(event.error) : '';
      if (errCode === 'aborted' && (manualStop || restartForLang)) return;
      if (errCode === 'no-speech') {
        if (statusEl && !statusEl.hidden) {
          const textNode = statusEl.querySelector('.voice-text');
          if (textNode) textNode.textContent = '未检测到声音，请继续说话或点击停止';
        }
        return;
      }
      toast(friendlySpeechError(errCode), true);
    };

    rec.onend = function () {
      if (recognition !== rec) return;
      recognition = null;
      // 结束时将已有未定稿文本保留在输入框内，避免丢失最后半句话。
      if (interim || committed) {
        applyTranscriptToInput(committed + interim, '', true);
      }
      recording = false;
      syncButtonUI();
      renderStatusBar();
      if (restartForLang) {
        restartForLang = false;
        start();
      }
    };

    recognition = rec;
    try {
      rec.start();
    } catch (err) {
      recognition = null;
      recording = false;
      syncButtonUI();
      renderStatusBar();
      toast('无法启动语音识别：' + (err && err.message ? err.message : '请重试'), true);
    }
  }

  function stop(focusInput) {
    if (!recognition && !recording) return;
    manualStop = true;
    restartForLang = false;
    const rec = recognition;
    // 立即冻结当前可见文本，防止点击发送时丢失未定稿尾字。
    if (interim || committed) {
      applyTranscriptToInput(committed + interim, '', true);
    }
    recording = false;
    recognition = null;
    syncButtonUI();
    renderStatusBar();
    if (rec) {
      try { rec.stop(); } catch (e) {}
    }
    if (focusInput && input) input.focus({ preventScroll: true });
  }

  function toggle() {
    if (recording || recognition) stop(true);
    else start();
  }

  function toggleLang() {
    const idx = SUPPORTED_LANGS.findIndex(item => item.code === currentLang);
    const next = SUPPORTED_LANGS[(idx + 1) % SUPPORTED_LANGS.length];
    currentLang = next.code;
    saveLang(currentLang);
    syncButtonUI();
    if (recording && recognition) {
      rememberSelection();
      restartForLang = true;
      manualStop = false;
      const rec = recognition;
      if (interim || committed) applyTranscriptToInput(committed + interim, '', true);
      try { rec.stop(); } catch (e) { restartForLang = false; }
    } else {
      toast('语音识别语言已切换为：' + next.label);
    }
  }

  function installListeners() {
    if (!btnVoice) return;
    syncButtonUI();
    // 阻止点击麦克风抢走输入框焦点，保留用户当前选中文本与高亮，方便语音直接覆盖。
    btnVoice.addEventListener('mousedown', function (e) {
      if (e.button === 0) {
        rememberSelection();
        e.preventDefault();
      }
    });
    btnVoice.addEventListener('pointerdown', rememberSelection);
    btnVoice.addEventListener('touchstart', rememberSelection, { passive: true });
    btnVoice.addEventListener('click', toggle);
    // 右键麦克风也可快速切换中/英文识别，不占额外工具栏宽度。
    btnVoice.addEventListener('contextmenu', function (e) {
      e.preventDefault();
      toggleLang();
    });
    // 听写过程中若用户手动改字或重新框选文本，同步刷新锚点防止覆写或错位。
    input.addEventListener('input', reanchorDuringRecording);
    input.addEventListener('select', reanchorDuringRecording);
    input.addEventListener('mouseup', function () {
      if (!recording || internalWrite) return;
      if (input.selectionStart !== input.selectionEnd || (lastCaret !== null && input.selectionStart !== lastCaret)) {
        reanchorDuringRecording();
      }
    });
    input.addEventListener('keyup', function () {
      if (!recording || internalWrite) return;
      if (input.selectionStart !== input.selectionEnd || (lastCaret !== null && input.selectionStart !== lastCaret)) {
        reanchorDuringRecording();
      }
    });
    window.addEventListener('xgent-conversation-changed', function () {
      if (recording || recognition) stop(false);
    });
    window.addEventListener('xgent-auth-expired', function () {
      if (recording || recognition) stop(false);
    });
  }

  return {
    start: start,
    stop: stop,
    toggle: toggle,
    isRecording: function () { return recording; },
    installListeners: installListeners,
  };
}
