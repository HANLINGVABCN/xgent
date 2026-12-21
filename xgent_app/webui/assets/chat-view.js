/* Pure message presentation, shared by history and incremental updates. */
function svgIcon(name, cls) {
  return '<svg class="icon' + (cls ? " " + cls : "") + '" viewBox="0 0 24 24"><use href="#i-' + name + '"/></svg>';
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}

// 高亮词法片段。用正则字面量 + .source 拼装，避免 new RegExp 里的双重转义。
var HL_STR_RE = /"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`/;
var HL_KWD_RE = /\b(?:def|class|return|import|from|if|elif|else|for|while|try|except|finally|async|await|with|as|lambda|yield|pass|raise|assert|function|const|let|var|export|switch|case|break|continue|default|new|throw|typeof|instanceof|interface|type|enum|public|private|protected|static|readonly|final|override|void|int|string|bool|true|false|null|undefined|True|False|None|func|package|defer|go|chan|struct|impl|fn|mut|pub|match|SELECT|FROM|WHERE|INSERT|UPDATE|DELETE|JOIN|GROUP|ORDER|BY|LIMIT|CREATE|TABLE)\b/;
var HL_NUM_RE = /\b\d+(?:\.\d+)?\b/;
var HL_HASH_LANGS = /^(?:py|python|bash|sh|shell|zsh|fish|yaml|yml|rb|ruby|toml|ini|conf|dockerfile|makefile|powershell|ps1|perl|nix)$/;

function hlRegex(commentRe) {
  return new RegExp(
    "(" + HL_STR_RE.source + ")|(" + commentRe.source + ")|(" +
    HL_KWD_RE.source + ")|(" + HL_NUM_RE.source + ")", "g");
}
var HL_RE_HASH = hlRegex(/#[^\n]*/);
var HL_RE_SLASH = hlRegex(/\/\/[^\n]*|\/\*[\s\S]*?\*\//);

// 单遍扫描"原始源码"，只在拼接时对叶子文本转义。
// 旧实现是先整体 escapeHtml、再对结果反复 replace，于是自己注入的
// <span class="hl-str"> 会被关键字表里的 class 再匹配一次（产出
// <span <span class="hl-kwd">class</span>="hl-str">），转义出来的 &#39;
// 里的 39 也会被数字规则吃掉。扫原文就没有这两类自噬。
function highlightCode(code, lang) {
  lang = (lang || "").toLowerCase().trim();
  var re = HL_HASH_LANGS.test(lang) ? HL_RE_HASH : HL_RE_SLASH;
  var out = "", last = 0, m;
  re.lastIndex = 0;   // 模块级 /g 正则跨调用复用，必须重置
  while ((m = re.exec(code)) !== null) {
    out += escapeHtml(code.slice(last, m.index));
    var cls = m[1] ? "hl-str" : m[2] ? "hl-cmt" : m[3] ? "hl-kwd" : "hl-num";
    out += '<span class="' + cls + '">' + escapeHtml(m[0]) + "</span>";
    last = m.index + m[0].length;
  }
  return out + escapeHtml(code.slice(last));
}

var ALLOWED = {
  B:1, STRONG:1, I:1, EM:1, U:1, INS:1, S:1, STRIKE:1, DEL:1, CODE:1, PRE:1, BR:1, A:1, BLOCKQUOTE:1,
  TABLE:1, THEAD:1, TBODY:1, TR:1, TH:1, TD:1, DIV:1, SPAN:1, P:1,
  H1:1, H2:1, H3:1, H4:1, H5:1, H6:1, UL:1, OL:1, LI:1, HR:1,
  DETAILS:1, SUMMARY:1, RUBY:1, RT:1, RP:1,
  // Telegram 原生剧透 / 自定义 emoji：渲染器当前不产出，但模型可能原样输出。
  // 收进白名单后剧透文字才不会被“拆标签”直接摊开（配合 CSS 模糊 + 点击揭示）；
  // 自定义元素在 HTML 文档里 tagName 会大写化，故键名写成 TG-SPOILER/TG-EMOJI。
  "TG-SPOILER":1, "TG-EMOJI":1
};

// 把 marked 的标准输出对齐到本项目既有的 CSS，省得为了一个解析器去改整套样式。
// 三件事都必须在"剥属性"之前做完——align / style / type 随后都会被清掉。
function normalizeMarkdownNode(c) {
  // 1) GFM 任务列表：marked 出 <input type=checkbox disabled>，本项目是 .task-checkbox
  if (c.tagName === "INPUT") {
    if (c.getAttribute("type") !== "checkbox") return false;
    // 用 hasAttribute 而不是 .checked：marked 出的是 checked 属性，
    // 而 .checked 这个 IDL 属性在非浏览器 DOM 实现里不一定跟着属性走。
    var checked = c.hasAttribute("checked");
    var box = document.createElement("span");
    box.className = "task-checkbox" + (checked ? " checked" : "");
    if (checked) box.textContent = "✓";
    var li = c.parentNode;
    c.parentNode.replaceChild(box, c);
    // 样式挂在 .task-item 上，而 marked 并不给 <li> 加 class（松散列表时
    // checkbox 还会多包一层 <p>），所以往上找到 LI 自己补。
    while (li && li.tagName !== "LI") li = li.parentNode;
    if (li && li.classList) li.classList.add("task-item");
    return true;   // 已替换，调用方不要再往下走
  }
  // 2) 任务项样式类对齐（部分 marked 版本会给 task-list-item）
  if (c.tagName === "LI" && c.classList.contains("task-list-item")) c.classList.add("task-item");
  // 3) 表格列对齐：属性会被剥掉，先落到 class 上
  if (c.tagName === "TH" || c.tagName === "TD") {
    var al = c.getAttribute("align") || (c.style && c.style.textAlign);
    if (al) c.classList.add("ta-" + al);
  }
  // 4) 宽表格的横向滚动容器。marked 只出裸 <table>，而 overflow-x 挂在
  //    .table-wrap 上，少了它宽表格会直接撑破气泡。
  if (c.tagName === "TABLE" && !(c.parentNode && c.parentNode.className === "table-wrap")) {
    var tw = document.createElement("div");
    tw.className = "table-wrap";
    c.parentNode.insertBefore(tw, c);
    tw.appendChild(c);
  }
  return false;
}

function sanitizeHtml(htmlStr) {
  // Parse inertly: a detached DIV can still fetch IMG URLs and fire onerror
  // before its forbidden attributes/nodes are removed. Template contents cannot.
  var tmp = document.createElement("template");
  tmp.innerHTML = String(htmlStr);
  (function clean(node) {
    Array.prototype.slice.call(node.childNodes).forEach(function (c) {
      if (c.nodeType === 3) return;
      if (c.nodeType !== 1) { node.removeChild(c); return; }
      if (/^(SCRIPT|STYLE|IFRAME|OBJECT|EMBED|SVG|MATH|TEMPLATE|LINK|META)$/.test(c.tagName)) {
        node.removeChild(c);
        return;
      }
      if (normalizeMarkdownNode(c)) return;
      if (!ALLOWED[c.tagName]) {
        clean(c);
        var frag = document.createDocumentFragment();
        while (c.firstChild) frag.appendChild(c.firstChild);
        c.parentNode.replaceChild(frag, c);
        return;
      }
      Array.prototype.slice.call(c.attributes).forEach(function (a) {
        if (c.tagName === "A" && a.name === "href") {
          if (!/^(https?:|mailto:)/i.test(a.value)) c.removeAttribute(a.name);
        } else if (c.tagName === "A" && (a.name === "target" || a.name === "rel")) {
        } else if (c.tagName === "BLOCKQUOTE" && (a.name === "expandable" || a.name === "data-raw" || a.name === "data-output-path" || ['data-protocol','data-state','data-preview','data-operation-details','data-command-key'].includes(a.name) || (a.name === "data-web-fold" && a.value === "1") || (a.name === "data-compact" && a.value === "1"))) {
          // 保留：服务端 render_folded_html 用 <blockquote expandable> 标记
          // 「可展开折叠的协议代码块」（与电报原生 expandable 同源），网页据此做
          // 折叠交互（CSS blockquote[expandable] + bindContentClicks 里的点击切换）。
        } else if (c.tagName === "DETAILS" && a.name === "open") {
        } else if (c.tagName === "SPAN" && a.name === "data-usage-version" && a.value === "2") {
        } else if (a.name === "class") {
          var classes = a.value.split(/\s+/).filter(function (name) {
            return /^(language-[a-zA-Z0-9_+#.-]+|ta-(left|center|right)|task-item|task-checkbox|checked|table-wrap|file-delivery-note|file-write-result|stop-notice|usage-(line|time|input|output|elapsed|speed|model)|xg-math-(src|inline|display))$/.test(name);
          });
          if (classes.length) c.setAttribute("class", classes.join(" "));
          else c.removeAttribute("class");
        } else {
          c.removeAttribute(a.name);
        }
      });
      if (c.tagName === "A") { c.target = "_blank"; c.rel = "noopener noreferrer"; }
      clean(c);
    });
  })(tmp.content);
  return tmp.innerHTML;
}

function htmlWithLineBreaks(htmlStr) {
  var tmp = document.createElement("div");
  tmp.innerHTML = htmlStr;
  (function visit(node) {
    if (/^(PRE|CODE)$/.test(node.tagName)) return;
    Array.prototype.slice.call(node.childNodes).forEach(function (c) {
      if (c.nodeType === 1) { visit(c); return; }
      if (c.nodeType !== 3 || c.nodeValue.indexOf("\n") < 0) return;
      if (/^(TABLE|THEAD|TBODY|TR|UL|OL)$/.test(node.tagName)) return;
      // Formatting whitespace next to a block is not another visible blank
      // paragraph. Leave the original text node intact instead of adding BRs.
      if (/^\s*$/.test(c.nodeValue) && [c.previousSibling,c.nextSibling].some(function(s){
        return s && /^(PRE|BLOCKQUOTE|DIV|TABLE|UL|OL|P|H[1-6]|HR|DETAILS|SUMMARY)$/.test(s.tagName);
      })) return;
      var frag = document.createDocumentFragment();
      c.nodeValue.split("\n").forEach(function (line, i) {
        if (i) frag.appendChild(document.createElement("br"));
        frag.appendChild(document.createTextNode(line));
      });
      c.parentNode.replaceChild(frag, c);
    });
  })(tmp);
  return tmp.innerHTML;
}

// GFM 解析交给 marked（本地 vendor，不联网）。breaks:true 是必须的：
// Agent / 聊天输出严重依赖单换行可见，旧渲染器把每个 \n 都转成了 <br>，
// 用 GFM 默认的 breaks:false 会让大量既有输出塌成一段。
if (window.marked && marked.use) {
  marked.use({ gfm: true, breaks: true });
}

// 判断单 $ 表达式是否更像货币/普通文本（例如 "$5 到 $10"、"$100"），避免误判为数学公式。
function isLikelyInlineMath(body) {
  if (!body || !body.trim()) return false;
  if (/^\s|\s$/.test(body)) return false;
  if (body.indexOf("\n") >= 0) return false;
  // 若包含汉字但既无反斜杠命令也无常见数学运算符，通常是中文货币句（如 "$5美元和$10"）。
  if (/[\u4e00-\u9fff]/.test(body) && !/[\\^_=+\-*/<>()[\]{}|]/.test(body)) return false;
  // 以数字开头且含空格但不含数学符号（如 "$5 to $10"），判定为货币而非公式。
  if (/^\d/.test(body) && /\s/.test(body) && !/[\\^_=+\-*/<>()[\]{}|]/.test(body)) return false;
  return true;
}

function isEscaped(src, idx) {
  var backslashes = 0;
  for (var i = idx - 1; i >= 0 && src.charCodeAt(i) === 92; i--) backslashes++;
  return (backslashes & 1) === 1;
}

// 在纯文本段中切分数学公式片段（支持 $$...$$、\[...\]、\(...\)、$...$）。
// 供 Markdown 预处理与 HTML 文本节点兜底共用，确保规则完全一致。
function splitMathSegments(text) {
  var out = [];
  var i = 0, n = text.length, plainStart = 0;
  function pushPlain(end) {
    if (end > plainStart) out.push({ kind: "text", text: text.slice(plainStart, end) });
  }
  while (i < n) {
    var ch = text.charAt(i);
    if (ch === "\\" && !isEscaped(text, i) && i + 1 < n) {
      var next = text.charAt(i + 1);
      if (next === "[" || next === "(") {
        var closeSeq = next === "[" ? "\\]" : "\\)";
        var endIdx = i + 2;
        var found = -1;
        while (endIdx < n) {
          var cand = text.indexOf(closeSeq, endIdx);
          if (cand < 0) break;
          if (!isEscaped(text, cand)) { found = cand; break; }
          endIdx = cand + 2;
        }
        if (found > i + 2) {
          var inner = text.slice(i + 2, found);
          if (inner.trim() && (next === "[" || inner.indexOf("\n\n") < 0)) {
            pushPlain(i);
            out.push({ kind: "math", display: next === "[", tex: inner.trim() });
            i = found + 2;
            plainStart = i;
            continue;
          }
        }
      }
      i++;
      continue;
    }
    if (ch === "$" && !isEscaped(text, i)) {
      if (text.charAt(i + 1) === "$") {
        // 块级公式 $$...$$
        var searchFrom = i + 2;
        var closeAt = -1;
        while (searchFrom < n) {
          var pos = text.indexOf("$$", searchFrom);
          if (pos < 0) break;
          if (!isEscaped(text, pos)) { closeAt = pos; break; }
          searchFrom = pos + 2;
        }
        if (closeAt > i + 2) {
          var blockTex = text.slice(i + 2, closeAt);
          if (blockTex.trim()) {
            pushPlain(i);
            out.push({ kind: "math", display: true, tex: blockTex.trim() });
            i = closeAt + 2;
            plainStart = i;
            continue;
          }
        }
        i += 2;
        continue;
      }
      // 行内公式 $...$
      var prevCh = i > 0 ? text.charAt(i - 1) : "";
      if (!/[0-9$]/.test(prevCh)) {
        var j = i + 1;
        var inlineClose = -1;
        while (j < n) {
          var c2 = text.charAt(j);
          if (c2 === "\n") break;
          if (c2 === "$" && !isEscaped(text, j)) {
            var afterCh = j + 1 < n ? text.charAt(j + 1) : "";
            if (!/[0-9$]/.test(afterCh)) { inlineClose = j; break; }
          }
          j++;
        }
        if (inlineClose > i + 1) {
          var inlineTex = text.slice(i + 1, inlineClose);
          if (isLikelyInlineMath(inlineTex)) {
            pushPlain(i);
            out.push({ kind: "math", display: false, tex: inlineTex });
            i = inlineClose + 1;
            plainStart = i;
            continue;
          }
        }
      }
    }
    i++;
  }
  pushPlain(n);
  return out;
}

// 在交给 marked 解析前保护数学公式：跳过围栏代码块与行内反引号，避免 marked 将
// LaTeX 中的 _、*、\\、\n 误解析为斜体或 <br>。
function protectMarkdownMath(src) {
  if (!src || (src.indexOf("$") < 0 && src.indexOf("\\(") < 0 && src.indexOf("\\[") < 0)) {
    return { text: src, items: [] };
  }
  var items = [];
  var out = [];
  var i = 0, n = src.length;
  var bufStart = 0;

  function flushText(end) {
    if (end <= bufStart) return;
    var chunk = src.slice(bufStart, end);
    if (chunk.indexOf("$") < 0 && chunk.indexOf("\\(") < 0 && chunk.indexOf("\\[") < 0) {
      out.push(chunk);
      return;
    }
    var segs = splitMathSegments(chunk);
    for (var s = 0; s < segs.length; s++) {
      if (segs[s].kind === "text") {
        out.push(segs[s].text);
      } else {
        var idx = items.length;
        items.push(segs[s]);
        out.push(segs[s].display ? "\n\nXGENTMATHBLOCK" + idx + "END\n\n" : "XGENTMATHINLINE" + idx + "END");
      }
    }
  }

  while (i < n) {
    // 跳过行首围栏代码块（``` 或 ~~~）
    if (i === 0 || src.charCodeAt(i - 1) === 10) {
      var lineStart = i;
      var spaces = 0;
      while (lineStart + spaces < n && src.charCodeAt(lineStart + spaces) === 32 && spaces < 3) spaces++;
      var fCh = src.charAt(lineStart + spaces);
      if (fCh === "`" || fCh === "~") {
        var fLen = 0;
        while (lineStart + spaces + fLen < n && src.charAt(lineStart + spaces + fLen) === fCh) fLen++;
        if (fLen >= 3) {
          flushText(i);
          var endLine = src.indexOf("\n", lineStart + spaces + fLen);
          var scan = endLine < 0 ? n : endLine + 1;
          var fenceEnd = n;
          while (scan < n) {
            var nextNl = src.indexOf("\n", scan);
            var lineEnd = nextNl < 0 ? n : nextNl;
            var rawLine = src.slice(scan, lineEnd);
            var trimmed = rawLine.replace(/^ {0,3}/, "");
            if (trimmed.length >= fLen && trimmed.slice(0, fLen) === fCh.repeat(fLen) && new RegExp("^" + fCh + "{" + fLen + ",}\\s*$").test(trimmed)) {
              fenceEnd = nextNl < 0 ? n : nextNl + 1;
              break;
            }
            scan = nextNl < 0 ? n : nextNl + 1;
          }
          out.push(src.slice(i, fenceEnd));
          i = fenceEnd;
          bufStart = i;
          continue;
        }
      }
    }
    // 跳过行内代码 `...`
    if (src.charAt(i) === "`" && !isEscaped(src, i)) {
      var ticks = 0;
      while (i + ticks < n && src.charAt(i + ticks) === "`") ticks++;
      var closeTicks = src.indexOf("`".repeat(ticks), i + ticks);
      if (closeTicks >= 0) {
        // 确保闭合反引号数精确匹配
        var k = i + ticks;
        var matched = -1;
        while (k < n) {
          if (src.charAt(k) === "`") {
            var run = 0;
            while (k + run < n && src.charAt(k + run) === "`") run++;
            if (run === ticks) { matched = k + run; break; }
            k += run;
            continue;
          }
          k++;
        }
        if (matched > 0) {
          flushText(i);
          out.push(src.slice(i, matched));
          i = matched;
          bufStart = i;
          continue;
        }
      }
      i += ticks;
      continue;
    }
    i++;
  }
  flushText(n);
  return { text: out.join(""), items: items };
}

function restoreMarkdownMath(htmlStr, items) {
  if (!items || !items.length) return htmlStr;
  return htmlStr
    .replace(/<p>\s*XGENTMATHBLOCK(\d+)END\s*<\/p>/g, function (_, idx) {
      var item = items[Number(idx)];
      return item ? '<div class="xg-math-src xg-math-display">' + escapeHtml(item.tex) + "</div>" : "";
    })
    .replace(/XGENTMATHBLOCK(\d+)END/g, function (_, idx) {
      var item = items[Number(idx)];
      return item ? '<div class="xg-math-src xg-math-display">' + escapeHtml(item.tex) + "</div>" : "";
    })
    .replace(/XGENTMATHINLINE(\d+)END/g, function (_, idx) {
      var item = items[Number(idx)];
      return item ? '<span class="xg-math-src xg-math-inline">' + escapeHtml(item.tex) + "</span>" : "";
    });
}

function renderMarkdown(src) {
  var protectedMath = protectMarkdownMath(src);
  var rendered;
  if (window.marked && marked.parse) {
    try { rendered = marked.parse(protectedMath.text); } catch (e) { rendered = escapeHtml(protectedMath.text).replace(/\n/g, "<br>"); }
  } else {
    rendered = escapeHtml(protectedMath.text).replace(/\n/g, "<br>");
  }
  return restoreMarkdownMath(rendered, protectedMath.items);
}

function renderText(text, parseMode) {
  text = text == null ? "" : String(text);
  if (parseMode && String(parseMode).toUpperCase().indexOf("HTML") >= 0) {
    return htmlWithLineBreaks(sanitizeHtml(text));
  }

  // marked 直接出 <pre><code class="language-xxx">，正好是 enhanceBubbleContent
  // 期待的形状（它按 /language-(...)/ 读语言并补外壳），所以这里不再需要
  // 旧的 %%CODE_BLOCK_n%% 占位符回填——那个用字符串做 replace 的 pattern，
  // 代码里出现 $& / $` / $' / $$ 会被当成替换模式吃掉。
  return sanitizeHtml(renderMarkdown(text));
}

// 用户气泡永远按字面渲染：只转义 + 换行，绝不过 marked / HTML，免得输入里的
// *、`、#、| 之类被当 markdown 语法篡改显示（Telegram/CLI 两端都原样回显用户
// 输入，Web 对齐）。其余角色照常走 renderText。初始渲染(makeBubble)与流式/编辑
// 更新(putTextFrame)两处共用，避免规则失步。
function renderBubbleBody(role, text, parseMode, webDisplay) {
  if(webDisplay?.version===1 && typeof webDisplay.plain_text==='string'){
    return escapeHtml(webDisplay.plain_text).replace(/\n/g,'<br>');
  }
  if (role === "user") {
    return escapeHtml(text == null ? "" : String(text)).replace(/\n/g, "<br>");
  }
  // Reported errors are literal diagnostics both live and in durable history.
  // Do not turn upstream Markdown, HTML or stack traces into different layouts.
  if(role==='sys'&&!parseMode&&/^⚠️(?:\s|$)/.test(String(text||''))){
    return escapeHtml(String(text||'')).replace(/\n/g,'<br>');
  }
  if(webDisplay?.version===1 && Array.isArray(webDisplay.segments) &&
     webDisplay.segments.every(s=>s && ['markdown','html'].includes(s.kind) && typeof s.text==='string')){
    // Every segment uses the same allowlist. Never trust even stored/tool HTML.
    let rendered=webDisplay.segments.map(s=>Number.isSafeInteger(s.visual_index)&&s.visual_index>=0&&s.visual_index<4?
      '<div class="visual-output-slot" data-visual-index="'+s.visual_index+'"><section class="visual-page visual-page-loading" aria-busy="true"><header><span class="visual-page-identity"><strong>'+escapeHtml(s.visual_title||s.text.replace(/<[^>]+>/g,'').replace(/ · 生成中…$/,''))+'</strong></span><span class="visual-page-phase" role="status">'+(s.visual_pending?'生成中…':'准备预览…')+'</span></header><div class="visual-page-viewport"><div class="visual-page-skeleton" aria-hidden="true"><span></span><span></span><span></span></div></div></section></div>':
      s.footer?'<div class="token-hud">'+renderText(s.text,'HTML')+'</div>':renderText(s.text,s.kind==='html'?'HTML':null)).join('\n');
    return rendered;
  }
  const rendered=renderText(text,parseMode);
  return role==='sys'?rendered.replace(/<pre(?:\s[^>]*)?>/g,'<pre class="literal-diagnostic">'):rendered;
}


export {svgIcon,escapeHtml,highlightCode,sanitizeHtml,htmlWithLineBreaks,splitMathSegments,renderMarkdown,renderText,renderBubbleBody};
