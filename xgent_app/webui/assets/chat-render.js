import {svgIcon,escapeHtml,highlightCode} from './chat-view.js';
import {enhanceCommandBlock} from './command-output.js';
import {createChatRich} from './chat-rich.js';

export function createChatRender(ctx) {
  var api = ctx.api;
  var toast = ctx.toast;
  var copyText = ctx.copyText;
  var flashCopied = ctx.flashCopied;
  var saveFoldState = ctx.saveFoldState;
  var triggerHaptic = ctx.triggerHaptic;
  var chatRich = createChatRich({ toast: toast, copyText: copyText, flashCopied: flashCopied });

  function paintProtocolBody(bq) {
    if(bq._commandUI){bq._commandUI.restore();return;}
    var pre = bq.querySelector("pre");
    if (!pre || bq._pbText === undefined) return;
    var expanded = bq.classList.contains("expanded") || bq.classList.contains("pb-short");
    bq.querySelector(".pb-toggle")?.setAttribute("aria-expanded",String(expanded));
    var text = bq._pbText;
    if(bq.dataset.webFold==='1'){
      if(text.length>20000)pre.textContent=text;
      else pre.innerHTML='<code>'+highlightCode(text,bq._pbLang||'shell')+'</code>';
      return;
    }
    if (!expanded) {
      // 收起时只构建三行 DOM；这不是内容删除，复制和展开都使用完整 _pbText。
      var end = 0;
      for (var i = 0; i < 3; i++) { end = text.indexOf("\n", end); if (end < 0) break; end++; }
      if (end >= 0) text = text.slice(0, end);
    }
    // 大正文不做语法高亮膨胀，不为每个 token 创建 span。
    if (text.length > 20000) pre.textContent = text;
    else pre.innerHTML = '<code>' + highlightCode(text, bq._pbLang || "shell") + '</code>';
  }

  function closeOutputPage(bq) {
    bq._outputVersion=(bq._outputVersion||0)+1;
    bq._outputRequest?.abort();bq._outputRequest=null;bq._outputLoading=false;
    bq.querySelector('.output-pages')?.remove();bq.classList.remove('output-open');
    var trigger=bq.querySelector('.btn-output');if(trigger){trigger.innerHTML=svgIcon('external');trigger.title='查看完整输出';trigger.setAttribute('aria-expanded','false');}
  }

  function showOutputPage(bq, offset, previous) {
    if(bq._outputLoading)return;
    bq._outputLoading=true;
    var version=bq._outputVersion=(bq._outputVersion||0)+1;
    var controller=bq._outputRequest=new AbortController();
    var area=bq.querySelector('.output-pages');
    if(!area){area=document.createElement('div');area.className='output-pages';bq.appendChild(area);}
    bq.classList.add('output-open');
    var trigger=bq.querySelector('.btn-output');if(trigger){trigger.innerHTML=svgIcon('external');trigger.title='收起完整输出';trigger.setAttribute('aria-expanded','true');}
    var loading=document.createElement('p');loading.className='output-page-label';loading.textContent='正在读取完整日志…';area.appendChild(loading);
    api('/api/output/page',{method:'POST',signal:controller.signal,body:JSON.stringify({path:bq.getAttribute('data-output-path'),offset:offset})}).then(function(page){
      if(version!==bq._outputVersion||!area.isConnected)return;
      bq._outputPage=page;bq._outputPrevious=previous;area.replaceChildren();
      var controls=document.createElement('div');controls.className='pb-head';
      var label=document.createElement('span');label.className='output-page-label';
      label.textContent=page.filename+' · '+page.offset+'–'+page.next_offset+' / '+page.size+' bytes';controls.appendChild(label);
      [['prev','上一页',!previous.length],['next','下一页',page.eof],['copy','复制本页',false],['close','收起完整输出',false]].forEach(function(item){var button=document.createElement('button');button.type='button';button.className='code-btn btn-output-'+item[0];button.textContent=item[1];button.disabled=item[2];controls.appendChild(button);});
      var pre=document.createElement('pre');pre.className='output-page-text';pre.dataset.enhanced='1';pre.textContent=page.text;
      area.appendChild(controls);area.appendChild(pre);
    }).catch(function(err){if(err.name!=='AbortError'&&version===bq._outputVersion){closeOutputPage(bq);toast('读取输出失败：'+err.message,true);}}).finally(function(){if(version===bq._outputVersion){bq._outputLoading=false;bq._outputRequest=null;}});
  }

  function enhanceExecutionBlock(bq,pre,text,title,lang){
    if(bq.dataset.commandKey){enhanceCommandBlock(bq,text,{api,toast,copyText,saveFold:saveFoldState});return;}
    bq.dataset.webFold='1';bq.classList.add('pb','execution-block');bq.classList.remove('pb-short');
    const raw=bq.getAttribute('data-raw')||'';
    const protocol=bq.getAttribute('data-protocol')||/^```([^\s:]+)/.exec(raw)?.[1]||null;
    const state=bq.getAttribute('data-state')||'unknown';
    const states={pending:'待执行',generating:'生成中',running:'运行中',success:'已运行',failed:'运行失败',stopped:'已停止',unknown:'执行记录'};
    const caption=protocol?protocol+' '+(states[state]||states.unknown):state==='running'?'执行中':'输出'+(state==='stopped'?' · 已停止':'');
    const row=document.createElement('button');row.type='button';row.className='pb-head pb-toggle execution-row';
    row.setAttribute('aria-label','展开或收起 '+caption);row.setAttribute('aria-expanded',String(bq.classList.contains('expanded')));
    row.innerHTML=(protocol?svgIcon(protocol.startsWith('file')?'file':'terminal'):'<span class="execution-dot state-'+escapeHtml(state)+'" aria-label="'+escapeHtml(states[state]||states.unknown)+'"></span>')+
      '<span class="execution-label pb-title">'+escapeHtml(caption)+'</span><span class="execution-preview">'+escapeHtml(bq.getAttribute('data-preview')||text.split('\n').find(line=>line.trim())||title||'(无输出)')+'</span>'+svgIcon('chev','execution-caret');
    const panel=document.createElement('div');panel.className='execution-code';
    const head=document.createElement('div');head.className='code-header';
    head.innerHTML='<span class="code-lang">'+(protocol?.startsWith('file')?'File':protocol?.startsWith('mcp')?'MCP':protocol?'Shell':'Output')+'</span><div class="code-actions">'+
      '<button class="code-btn btn-wrap" type="button" aria-label="切换代码换行" title="切换代码换行">'+svgIcon('wrap')+'</button>'+
      '<button class="code-btn btn-copy" type="button" aria-label="复制代码正文" title="复制代码正文">'+svgIcon('copy')+'</button>'+
      (raw?'<button class="code-btn btn-copy-all" type="button" aria-label="复制完整协议" title="复制完整协议">'+svgIcon('copy')+'</button>':'')+
      (bq.getAttribute('data-operation-details')?'<button class="code-btn btn-operation-details" type="button" aria-label="查看执行信息" title="查看执行信息">'+svgIcon('info')+'</button>':'')+
      (bq.getAttribute('data-output-path')?'<button class="code-btn btn-output" type="button" aria-label="查看完整输出" title="查看完整输出" aria-expanded="false">'+svgIcon('external')+'</button>':'')+'</div>';
    bq._pbText=text;bq._pbLang=lang;bq.replaceChildren(row,panel);panel.append(head);
    if(pre){pre.dataset.enhanced='1';pre.classList.add('execution-pre');panel.append(pre);}
    const detail=document.createElement('div');detail.className='execution-details';detail.hidden=true;detail.textContent=bq.getAttribute('data-operation-details')||'';panel.append(detail);
    paintProtocolBody(bq);
  }

  function enhanceProtocolBlocks(container) {
    var bqs = container.querySelectorAll("blockquote[expandable]");
    Array.prototype.forEach.call(bqs, function (bq) {
      if (bq.dataset.pb === "1") return;
      bq.dataset.pb = "1";
      var pre = bq.querySelector("pre");
      var title = "";
      var node = bq.firstChild;
      while (node && node !== pre) { title += node.textContent || ""; node = node.nextSibling; }
      title = title.replace(/\s+/g, " ").trim();
      var text = pre ? (pre.querySelector("code") || pre).textContent : "";
      // 语言从 <code class="language-xxx"> 读真值：此前写死 "CODE" → 落到 // 词法，
      // 对协议块这种命令执行输出是错的。没有语言类时按 shell（# 注释）兜底，而不是
      // 通用 // 词法——协议块本就是命令上下文。必须在下面清空 bq 之前读，否则 code
      // 元素连同 class 会被 removeChild 掉。
      var pbCode = pre && pre.querySelector("code");
      var pbLang = "shell";
      if (pbCode && pbCode.className) {
        var pbLm = /language-([a-zA-Z0-9_+#.-]+)/.exec(pbCode.className);
        if (pbLm) pbLang = pbLm[1];
      }
      enhanceExecutionBlock(bq,pre,text,title,pbLang);
      return;
    });
  }

  function enhanceBubbleContent(container, role) {
    enhanceProtocolBlocks(container);
    var pres = container.querySelectorAll("pre");
    Array.prototype.forEach.call(pres, function (pre) {
      if (pre.dataset.enhanced === "1") return;
      if(pre.classList.contains('literal-diagnostic'))return;
      pre.dataset.enhanced = "1";

      var wrap = pre.closest(".code-block-wrap");
      if (!wrap) {
        wrap = document.createElement("div");
        wrap.className = "code-block-wrap";
        pre.parentNode.insertBefore(wrap, pre);

        var codeTag = pre.querySelector("code");
        var rawCode = codeTag ? codeTag.textContent : pre.textContent;
        var lang = "CODE";
        if (codeTag && codeTag.className) {
          var lm = /language-([a-zA-Z0-9_+#.-]+)/.exec(codeTag.className);
          if (lm) lang = lm[1];
        }
        wrap._codeText=rawCode;wrap._codeLang=lang;

        var isPlainText = lang === "CODE" || /^(?:txt|text|plain|plaintext|log)$/i.test(lang);
        var displayLang = lang === "CODE" ? "text" : lang.toLowerCase();

        var header = document.createElement("div");
        header.className = "code-header";
        header.innerHTML = '<span class="code-lang">' + escapeHtml(displayLang) + '</span>' +
          '<div class="code-actions">' +
            '<button class="code-btn btn-wrap" type="button" title="切换自动换行">' + svgIcon("wrap") + '<span>换行</span></button>' +
            '<button class="code-btn btn-copy" type="button" title="复制代码">' + svgIcon("copy") + '<span>复制</span></button>' +
          '</div>';

        if (rawCode.length > 20000) pre.textContent = rawCode;
        else if (isPlainText) pre.innerHTML = '<code>' + escapeHtml(rawCode) + '</code>';
        else pre.innerHTML = '<code>' + highlightCode(rawCode, lang) + '</code>';
        wrap.appendChild(header);
        wrap.appendChild(pre);
      }
      if (wrap && String(wrap._codeLang || "").toLowerCase() === "mermaid") {
        chatRich.enhanceMermaidBlock(wrap, role);
      }
      // 点击行为统一走 log 上的事件委托（bindContentClicks），这里只负责建壳 +
      // 高亮。旧实现每次渲染都重绑一遍，而流式 edit 帧每批 token 都重建整棵子树。
    });
    chatRich.enhanceMath(container, role);
  }

  // 代码块按钮 + 行内代码复制，统一委托到聊天容器上。
  // 行内 <code>（含引用块 / 表格单元格里的）以前完全没有绑定，点了没反应。
  function bindContentClicks(root) {
    root.addEventListener("click", function (e) {
      if (!e.target.closest) return;
      if(e.target.closest('.command-with-output'))return;

      var btn = e.target.closest(".code-btn");
      if (btn) {
        var wrap = btn.closest(".code-block-wrap, blockquote.pb");
        var pre = wrap && wrap.querySelector("pre");
        e.stopPropagation();
        if(btn.classList.contains('btn-operation-details')){const detail=wrap.querySelector('.execution-details');if(detail)detail.hidden=!detail.hidden;return;}
        if (btn.classList.contains('btn-output')) {
          if(wrap.classList.contains('output-open'))closeOutputPage(wrap);else showOutputPage(wrap,0,[]);return;
        }
        if (btn.classList.contains('btn-output-copy')) {
          if (wrap._outputPage) copyText(wrap._outputPage.text)
            .then(function () { flashCopied(btn, true); }).catch(function () { toast('复制失败'); });
          return;
        }
        if (btn.classList.contains('btn-output-close')) {
          closeOutputPage(wrap);
          wrap._outputPage = null; wrap._outputPrevious = []; return;
        }
        if (btn.classList.contains('btn-output-next')) {
          var page = wrap._outputPage;
          if (page && !page.eof) showOutputPage(wrap, page.next_offset, (wrap._outputPrevious || []).concat([page.offset]));
          return;
        }
        if (btn.classList.contains('btn-output-prev')) {
          var previous = (wrap._outputPrevious || []).slice();
          if (previous.length) showOutputPage(wrap, previous.pop(), previous);
          return;
        }
        if (btn.classList.contains("btn-copy-all")) {
          copyText(wrap.getAttribute("data-raw") || "").then(function () { flashCopied(btn, true); })
                                                      .catch(function () { toast("复制失败，请手动选中"); });
          return;
        }
        if (chatRich.handleRichClick(btn, wrap)) return;
        if (!pre) return;
        if (btn.classList.contains("btn-copy")) {
          var codeEl = pre.querySelector("code") || pre;
          copyText(wrap._pbText === undefined ? codeEl.textContent : wrap._pbText).then(function () { flashCopied(btn, true); })
                                      .catch(function () { toast("复制失败，请手动选中"); });
        } else if (btn.classList.contains("btn-wrap")) {
          pre.classList.toggle("wrapped");
          btn.classList.toggle("done", pre.classList.contains("wrapped"));
        }
        return;
      }

      // 协议块：单击任意处展开/收起；双击/三击（e.detail>1）取消待切换、留给选词；
      // 拖选结束的 click 因有选区也不切换。≤3 行的块（pb-short）不折叠。
      var foldBq = e.target.closest("blockquote.pb");
      if (foldBq) {
        e.stopPropagation();
        if (foldBq.classList.contains("pb-short") || e.target.closest(".pb-folded, .output-pages")) return;
        clearTimeout(foldBq._ft);
        if (e.detail > 1) return;
        if(e.detail===0){foldBq.classList.toggle('expanded');paintProtocolBody(foldBq);saveFoldState(foldBq);return;}
        foldBq._ft = setTimeout(function () {
          if (String(window.getSelection() || "").length) return;
          if(foldBq.classList.contains("output-open")){closeOutputPage(foldBq);foldBq.classList.remove("expanded");}else foldBq.classList.toggle("expanded");
          paintProtocolBody(foldBq);
          saveFoldState(foldBq);
        }, 250);
        return;
      }

      // 剧透块：点一下揭示（露出后不再拦截，交回下面的选词/复制逻辑）。
      var spoiler = e.target.closest("tg-spoiler");
      if (spoiler && !spoiler.classList.contains("revealed")) {
        spoiler.classList.add("revealed");
        e.stopPropagation();
        return;
      }

      var inline = e.target.closest("code");
      if (!inline || inline.closest("pre")) return;           // 大代码块交给上面的按钮
      if (String(window.getSelection() || "").length) return; // 用户在选词，不抢
      copyText(inline.textContent).then(function () {
        inline.classList.add("copied");
        triggerHaptic("success");
        clearTimeout(inline._t);
        inline._t = setTimeout(function () { inline.classList.remove("copied"); }, 1200);
      }).catch(function () { toast("复制失败，请手动选中"); });
    });
  }

  return {
    paintProtocolBody: paintProtocolBody,
    closeOutputPage: closeOutputPage,
    showOutputPage: showOutputPage,
    enhanceExecutionBlock: enhanceExecutionBlock,
    enhanceProtocolBlocks: enhanceProtocolBlocks,
    enhanceBubbleContent: enhanceBubbleContent,
    bindContentClicks: bindContentClicks,
    isRichModalOpen: chatRich.isModalOpen,
    closeRichModal: chatRich.closeModal
  };
}
