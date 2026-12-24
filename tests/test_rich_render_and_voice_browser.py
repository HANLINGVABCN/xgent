"""Unit and real Chromium E2E tests for KaTeX math, Mermaid diagrams, and Web Speech voice input."""
from __future__ import annotations

import os
from pathlib import Path
import urllib.request
import pytest

from xgent_app.web_assets import (
    ALLOWED_WORKBENCH_ASSETS,
    STATIC_DIR,
    VENDOR_ASSETS,
    VENDOR_DIR,
    _asset_raw_info,
)
from tests.test_full_output_web import full_output_server  # noqa: F401
from tests.test_web_presentation import browser_session


def test_katex_mermaid_and_voice_assets_registered_and_present():
    assert "chat-rich.js" in ALLOWED_WORKBENCH_ASSETS
    assert "chat-voice.js" in ALLOWED_WORKBENCH_ASSETS
    assert "chat-voice.js" in _asset_raw_info("chat.js")["deps"]
    assert "chat-rich.js" in _asset_raw_info("chat-render.js")["deps"]

    for route in ("/vendor/katex.min.js", "/vendor/katex.min.css", "/vendor/mermaid.min.js"):
        assert route in VENDOR_ASSETS
        filename, _ctype = VENDOR_ASSETS[route]
        assert os.path.isfile(os.path.join(VENDOR_DIR, filename)), f"missing {filename}"

    woff2_routes = [r for r in VENDOR_ASSETS if r.startswith("/vendor/fonts/KaTeX_") and r.endswith(".woff2")]
    assert len(woff2_routes) == 20
    for route in woff2_routes:
        filename, ctype = VENDOR_ASSETS[route]
        assert ctype == "font/woff2"
        assert os.path.isfile(os.path.join(VENDOR_DIR, filename))

    with open(os.path.join(STATIC_DIR, "index.html"), encoding="utf-8") as handle:
        html = handle.read()
    assert '/vendor/katex.min.js' in html
    assert '/vendor/katex.min.css' in html
    # Mermaid must be lazy-loaded on demand so normal chat startup pays zero cost.
    assert '/vendor/mermaid.min.js' not in html
    assert 'id="btn-voice"' in html
    assert 'id="voice-status"' in html


def test_katex_mermaid_vendor_routes_served_http_200(full_output_server):
    server = full_output_server[0]
    base = f"http://127.0.0.1:{server.config.port}"
    checks = [
        ("/vendor/katex.min.js", "javascript"),
        ("/vendor/katex.min.css", "text/css"),
        ("/vendor/mermaid.min.js", "javascript"),
        ("/vendor/fonts/KaTeX_Main-Regular.woff2", "font/woff2"),
    ]
    for path, expected_ctype in checks:
        with urllib.request.urlopen(base + path, timeout=10) as resp:
            assert resp.status == 200
            assert expected_ctype in (resp.headers.get("Content-Type") or "")
            assert len(resp.read()) > 100


def test_katex_mermaid_and_voice_input_in_chromium(full_output_server):
    server = full_output_server[0]
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        browser, context, base = browser_session(server, p)
        page = context.new_page()
        page.set_viewport_size({"width": 1280, "height": 900})

        failed_asset_urls = []
        page.on(
            "response",
            lambda r: failed_asset_urls.append((r.status, r.url))
            if r.status >= 400 and ("/vendor/" in r.url or "/assets/" in r.url)
            else None,
        )

        # Install a controllable mock SpeechRecognition before boot for Scheme A testing.
        page.add_init_script("""
        (() => {
          class MockSpeechRecognition {
            constructor() {
              this.continuous = false;
              this.interimResults = false;
              this.lang = 'zh-CN';
              this.started = false;
              window.__mockRecs = window.__mockRecs || [];
              window.__mockRecs.push(this);
              window.__activeRec = this;
            }
            start() {
              this.started = true;
              if (this.onstart) this.onstart();
            }
            stop() {
              if (!this.started) return;
              this.started = false;
              if (this.onend) this.onend();
            }
            emitResult(entries) {
              const results = entries.map(([text, isFinal]) => {
                const item = [{ transcript: text, confidence: 0.99 }];
                item.isFinal = !!isFinal;
                return item;
              });
              if (this.onresult) this.onresult({ results });
            }
            emitError(code) {
              if (this.onerror) this.onerror({ error: code });
            }
          }
          window.SpeechRecognition = MockSpeechRecognition;
        })();
        """)

        page.goto(base + "/#/chat?conversation=global_memory")
        page.wait_for_function('!document.getElementById("btn-send").disabled')
        page.wait_for_function('typeof window.katex === "object" && typeof window.katex.render === "function"')

        # 1. Confirm Mermaid is NOT eagerly loaded before any mermaid block is rendered.
        assert page.evaluate('typeof window.mermaid === "undefined"')

        # 2. Render rich AI bubble containing KaTeX math, currency text, code, and Mermaid diagram.
        math_and_mermaid_md = (
            "行内公式 $E = mc^2$ 与下标 $a_1 + b_2 = c^{n}$ 以及 \\(\\alpha + \\beta\\)。\n\n"
            "$$\n"
            "\\begin{pmatrix}\n"
            "1 & 2 \\\\\n"
            "3 & 4\n"
            "\\end{pmatrix}\n"
            "$$\n\n"
            "普通价格 $5 到 $10，共 $100，代码里的 `$x^2$` 不应被渲染。\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  A[开始] --> B[渲染完成]\n"
            "```\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  A -->\n"
            "```\n"
        )
        page.evaluate("""(md) => {
          const row = document.createElement('div');
          row.className = 'msg-row ai';
          const bubble = document.createElement('div');
          bubble.className = 'bubble ai';
          const body = document.createElement('div');
          body.className = 'body';
          body.id = 'rich-test-ai';
          body.innerHTML = window.XGentChat.render(md, null, null);
          window.XGentChat.enhance(body, 'ai');
          bubble.appendChild(body);
          row.appendChild(bubble);
          document.getElementById('log').appendChild(row);

          // User literal bubble must keep raw $x^2$ untouched.
          const uRow = document.createElement('div');
          uRow.className = 'msg-row user';
          const uBubble = document.createElement('div');
          uBubble.className = 'bubble user';
          const uBody = document.createElement('div');
          uBody.className = 'body';
          uBody.id = 'rich-test-user';
          uBody.textContent = '用户字面公式 $x^2$';
          window.XGentChat.enhance(uBody, 'user');
          uBubble.appendChild(uBody);
          uRow.appendChild(uBubble);
          document.getElementById('log').appendChild(uRow);
        }""", math_and_mermaid_md)

        # Verify KaTeX rendered all 4 formulas (3 inline + 1 matrix block) without mangling subscripts or prices.
        katex_info = page.evaluate("""() => {
          const root = document.getElementById('rich-test-ai');
          const rendered = root.querySelectorAll('.xg-math-src .katex');
          const emCount = root.querySelectorAll('em').length;
          const inlineCodes = Array.from(root.querySelectorAll('code')).map(n => n.textContent);
          const userKatex = document.getElementById('rich-test-user').querySelectorAll('.katex').length;
          return {
            renderedCount: rendered.length,
            emCount,
            text: root.textContent,
            hasDollarCode: inlineCodes.includes('$x^2$'),
            userKatex,
            userText: document.getElementById('rich-test-user').textContent,
          };
        }""")
        assert katex_info["renderedCount"] == 4
        assert katex_info["emCount"] == 0, "marked must not mangle _ inside LaTeX into <em>"
        assert "$5 到 $10" in katex_info["text"]
        assert "$100" in katex_info["text"]
        assert katex_info["hasDollarCode"] is True
        assert katex_info["userKatex"] == 0
        assert "$x^2$" in katex_info["userText"]

        # Verify Mermaid lazy-loaded inside Scheme 1 unified shell: no badge, no inner code-header, download visible outside.
        page.wait_for_function('typeof window.mermaid === "object"')
        first_wrap = page.locator("#rich-test-ai .visual-page.mermaid-wrap").nth(0)
        second_wrap = page.locator("#rich-test-ai .visual-page.mermaid-wrap").nth(1)
        first_wrap.locator(".mermaid-stage svg").wait_for(state="visible", timeout=15000)
        assert first_wrap.locator(":scope > .code-header").count() == 0
        assert first_wrap.locator(".visual-page-kind").count() == 0
        assert first_wrap.locator(":scope > header strong").inner_text() == "流程图"
        assert first_wrap.get_by_role("button", name="源码", exact=True).is_visible()
        assert first_wrap.get_by_role("button", name="复制", exact=True).is_visible()
        assert first_wrap.get_by_role("link", name="下载", exact=True).is_visible()
        assert first_wrap.locator(".vp-download").get_attribute("download") == "diagram.svg"
        assert first_wrap.get_by_role("button", name="展开页面", exact=True).is_visible()
        assert first_wrap.locator(".btn-wrap").is_hidden()
        svg_box = first_wrap.locator(".mermaid-stage svg").bounding_box()
        card_box = first_wrap.bounding_box()
        assert svg_box and svg_box["width"] > 200 and svg_box["height"] > 20
        # Diagram must fill its card cleanly without massive wasted side margins.
        assert card_box["width"] - svg_box["width"] <= 52
        assert first_wrap.locator("pre.visual-page-source").is_hidden()

        # Verify right-edge resize handle works and reset button restores auto width.
        resize_handle = first_wrap.locator(".visual-page-resize")
        assert resize_handle.is_visible()
        initial_width = first_wrap.bounding_box()["width"]
        resize_handle.focus()
        page.keyboard.press("ArrowLeft")
        page.keyboard.press("ArrowLeft")
        narrowed_width = first_wrap.bounding_box()["width"]
        assert narrowed_width < initial_width - 40
        assert first_wrap.locator(".btn-mermaid-reset").is_visible()
        first_wrap.locator(".btn-mermaid-reset").click()
        assert first_wrap.locator(".btn-mermaid-reset").is_hidden()
        assert abs(first_wrap.bounding_box()["width"] - initial_width) < 3

        # Toggle diagram <-> highlighted source code cleanly (with wrap & .mmd download link).
        first_wrap.get_by_role("button", name="源码", exact=True).click()
        assert first_wrap.locator(".btn-mermaid-mode").get_attribute("aria-pressed") == "true"
        assert first_wrap.get_by_role("button", name="预览", exact=True).is_visible()
        assert first_wrap.locator("pre.visual-page-source").is_visible()
        assert first_wrap.locator("pre.visual-page-source .vp-hl-kwd").count() >= 1
        assert first_wrap.locator("pre.visual-page-source .vp-hl-op").count() >= 1
        assert first_wrap.locator(".btn-copy").is_visible()
        assert first_wrap.locator(".btn-wrap").is_visible()
        assert first_wrap.locator(".vp-download").is_visible()
        assert first_wrap.locator(".vp-download").get_attribute("download") == "diagram.mmd"
        assert first_wrap.locator(".mermaid-stage").is_hidden()
        first_wrap.locator(".btn-wrap").click()
        assert first_wrap.locator("pre.visual-page-source.wrapped").count() == 1
        first_wrap.get_by_role("button", name="预览", exact=True).click()
        assert first_wrap.locator(".btn-mermaid-mode").get_attribute("aria-pressed") == "false"
        assert first_wrap.locator(".mermaid-stage").is_visible()
        assert first_wrap.locator("pre.visual-page-source").is_hidden()
        assert first_wrap.locator(".btn-copy").is_visible()
        assert first_wrap.locator(".vp-download").is_visible()
        assert first_wrap.locator(".vp-download").get_attribute("download") == "diagram.svg"
        assert first_wrap.locator(".btn-wrap").is_hidden()

        # Scheme A: single-clicking the Mermaid stage immediately enters fullscreen and scales SVG UP to fill viewport.
        inline_svg_w = first_wrap.locator(".mermaid-stage svg").bounding_box()["width"]
        first_wrap.locator(".mermaid-stage").click()
        assert first_wrap.evaluate("el => el.classList.contains('visual-page-expanded')") is True
        page.wait_for_timeout(120)
        expanded_svg_w = first_wrap.locator(".mermaid-stage svg").bounding_box()["width"]
        assert expanded_svg_w > inline_svg_w * 1.4, f"Mermaid should scale up in fullscreen: {inline_svg_w} -> {expanded_svg_w}"
        assert first_wrap.locator(".visual-zoom-group").is_visible()
        assert first_wrap.locator(".vp-download").is_visible()
        assert first_wrap.locator(".btn-mermaid-zoom").inner_text().strip() == "关闭"
        first_wrap.locator(".btn-mermaid-zoom-in").click()
        assert first_wrap.locator(".vp-zoom-reset").inner_text() == "125%"
        first_wrap.locator(".vp-zoom-reset").click()
        assert first_wrap.locator(".vp-zoom-reset").inner_text() == "100%"
        page.keyboard.press("Escape")
        assert first_wrap.evaluate("el => el.classList.contains('visual-page-expanded')") is False
        assert first_wrap.locator(".visual-zoom-group").is_hidden()

        # Invalid Mermaid block stays as highlighted visual-page source with phase note, no stray error SVG on body.
        second_wrap.locator(".visual-page-phase").wait_for(state="visible", timeout=10000)
        assert "已显示源码" in second_wrap.locator(".visual-page-phase").inner_text()
        assert second_wrap.locator("pre.visual-page-source").is_visible()
        assert second_wrap.locator("pre.visual-page-source .vp-hl-kwd").count() >= 1
        assert second_wrap.locator(".btn-copy").is_visible()
        assert second_wrap.locator(".btn-wrap").is_visible()
        assert page.evaluate(
            'document.querySelectorAll(\'body > svg[id^="xg-mmd"], body > svg[aria-roledescription="error"], body > div[id^="dxg-mmd"]\').length'
        ) == 0

        # Theme toggle re-renders Mermaid without breaking diagram visibility.
        page.locator("#btn-theme").click()
        page.wait_for_timeout(300)
        assert first_wrap.locator(".mermaid-stage svg").is_visible()

        # 3. Voice input (Scheme A: Web Speech API) E2E.
        inp = page.locator("#input")
        inp.fill("前缀：")
        inp.evaluate("el => { el.focus(); el.setSelectionRange(el.value.length, el.value.length); }")
        btn_voice = page.locator("#btn-voice")
        assert btn_voice.is_visible()
        btn_voice.click()
        assert btn_voice.get_attribute("aria-pressed") == "true"
        assert page.locator("#voice-status").is_visible()

        page.evaluate('window.__activeRec.emitResult([["帮 我 查 一 下 ", true], ["今 天 的 日 志", false]])')
        assert inp.input_value() == "前缀：帮我查一下今天的日志"
        assert "今天的日志" in page.locator("#voice-status .voice-text").inner_text()

        # Switch recognition language mid-session: keeps already dictated text and restarts with en-US.
        page.locator("#voice-status .voice-lang-btn").click()
        assert page.evaluate('window.__activeRec.lang') == "en-US"
        assert inp.input_value() == "前缀：帮我查一下今天的日志"
        page.evaluate('window.__activeRec.emitResult([[" please", true]])')
        assert inp.input_value() == "前缀：帮我查一下今天的日志 please"

        # Stop via Escape -> recording ends cleanly and hides status bar.
        page.keyboard.press("Escape")
        assert btn_voice.get_attribute("aria-pressed") == "false"
        assert page.locator("#voice-status").is_hidden()
        assert inp.input_value() == "前缀：帮我查一下今天的日志 please"

        # Selecting text BEFORE clicking voice keeps focus + highlight and replaces selection on speech.
        inp.fill("把这里替换掉再保留尾巴")
        inp.evaluate("el => { el.focus(); el.setSelectionRange(1, 6); }")
        btn_voice.click()
        assert btn_voice.get_attribute("aria-pressed") == "true"
        sel_state = page.evaluate(
            "() => ({ active: document.activeElement?.id, start: document.getElementById('input').selectionStart, end: document.getElementById('input').selectionEnd })"
        )
        assert sel_state == {"active": "input", "start": 1, "end": 6}, sel_state
        page.evaluate('window.__activeRec.emitResult([["新内容", true]])')
        assert inp.input_value() == "把新内容再保留尾巴"
        # Re-selecting text mid-recording replaces the newly selected range without duplicating earlier speech.
        inp.evaluate("el => { el.focus(); el.setSelectionRange(5, 9); el.dispatchEvent(new Event('select')); }")
        page.evaluate('window.__activeRec.emitResult([["新内容", true], ["改尾", true]])')
        assert inp.input_value() == "把新内容再改尾"
        page.keyboard.press("Escape")
        assert btn_voice.get_attribute("aria-pressed") == "false"

        # Unsupported browser fallback shows clear Chinese toast without throwing.
        page.evaluate('delete window.SpeechRecognition; delete window.webkitSpeechRecognition;')
        btn_voice.click()
        assert "不支持内置语音识别" in page.locator("#toast").inner_text()

        # Confirm zero HTTP >=400 vendor/asset/font requests (and 100% offline, no CDN calls).
        assert failed_asset_urls == [], f"Unexpected asset HTTP errors: {failed_asset_urls}"
        browser.close()


def test_svg_card_shares_unified_shell_source_highlight_wrap_and_expanded_zoom(full_output_server):
    from xgent_app.web_display import build_web_display

    server = full_output_server[0]
    async def history(limit):
        return []
    server.config.read_history = history
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        browser, context, base = browser_session(server, p)
        page = context.new_page()
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(base + "/#/chat?conversation=global_memory")
        page.wait_for_function('!document.getElementById("btn-send").disabled')

        svg_src = '<svg viewBox="0 0 320 200"><rect width="320" height="200" rx="16" fill="#4f46e5"/><circle cx="160" cy="100" r="56" fill="#fff"/></svg>'
        raw = "```xgent-svg 系统架构徽标\n" + svg_src + "\n```"
        server.outbox.put({
            "type": "edit",
            "message_id": 777,
            "msg_type": "ai_reply",
            "text": raw,
            "web_display": build_web_display(raw, hide_unclosed=True, reply_message_id=777),
        })

        card = page.locator('[data-visual-index="0"] .visual-page')
        page.wait_for_function('document.querySelector(\'[data-visual-index="0"] .visual-page\')?.getAttribute("aria-busy")==="false"')

        # Scheme 1 header: single clean title (no system badge), Copy / Download / Source / Expand right outside.
        assert card.locator(".visual-page-kind").count() == 0
        assert card.locator(":scope > header strong").inner_text() == "系统架构徽标"
        assert card.get_by_role("button", name="复制", exact=True).is_visible()
        assert card.get_by_role("link", name="下载", exact=True).is_visible()
        assert card.locator(".vp-download").get_attribute("download") == "page.svg"
        assert card.get_by_role("button", name="源码", exact=True).is_visible()
        assert card.get_by_role("button", name="展开页面", exact=True).is_visible()
        assert card.locator(".vp-wrap").is_hidden()

        # Source mode highlights SVG markup while keeping exact textContent + word-wrap toggle.
        card.get_by_role("button", name="源码", exact=True).click()
        assert card.locator("pre.visual-page-source").is_visible()
        assert card.locator("pre.visual-page-source .vp-hl-tag").count() >= 2
        assert card.locator("pre.visual-page-source .vp-hl-attr").count() >= 2
        assert card.locator("pre.visual-page-source code").text_content().strip() == svg_src
        assert card.locator(".vp-wrap").is_visible()
        card.locator(".vp-wrap").click()
        assert card.locator("pre.visual-page-source.wrapped").count() == 1
        card.get_by_role("button", name="预览", exact=True).click()

        # Scheme A: single-clicking the pure SVG card enters fullscreen and scales SVG up cleanly.
        assert card.locator(".visual-svg-pan-layer.is-zoom-in").is_visible()
        card.locator(".visual-svg-pan-layer").click()
        assert card.evaluate("el => el.classList.contains('visual-page-expanded')") is True
        page.wait_for_timeout(120)
        assert card.locator(".visual-page-frame").bounding_box()["width"] > 500
        assert card.locator(".visual-zoom-group").is_visible()
        assert card.locator(".visual-svg-pan-layer").is_visible()
        assert card.locator(".vp-download").is_visible()
        card.get_by_role("button", name="放大", exact=True).click()
        assert card.locator(".vp-zoom-reset").inner_text() == "125%"
        assert card.locator(".visual-page-frame").evaluate("el => el.style.getPropertyValue('--visual-zoom')") == "1.25"
        card.locator(".vp-zoom-reset").click()
        assert card.locator(".vp-zoom-reset").inner_text() == "100%"
        page.keyboard.press("Escape")
        assert card.evaluate("el => el.classList.contains('visual-page-expanded')") is False
        assert card.locator(".visual-zoom-group").is_hidden()

        # Small 200x200 vector SVG with width="100%" scales up to comfortable size (>=300px) and never clips title.
        small_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 200" width="100%" height="100%"><rect width="200" height="200" rx="20" fill="#FFF8DC"/><circle cx="100" cy="100" r="60" fill="#8B4513"/></svg>'
        small_raw = "```xgent-svg SVG 矢量小图标\n" + small_svg + "\n```\n\n```\n普通纯文本内容 123 true\n```\n\n```python\ndef hello():\n    return 42\n```"
        server.outbox.put({
            "type": "edit",
            "message_id": 778,
            "msg_type": "ai_reply",
            "text": small_raw,
            "web_display": build_web_display(small_raw, hide_unclosed=True, reply_message_id=778),
        })
        small_card = page.locator('[data-visual-index="0"] .visual-page').nth(1)
        small_card.wait_for(state="visible")
        page.wait_for_function('document.querySelectorAll(\'[data-visual-index="0"] .visual-page\')[1]?.getAttribute("aria-busy")==="false"')
        small_box = small_card.locator(".visual-page-viewport").bounding_box()
        assert small_box["width"] >= 300 and small_box["height"] >= 300
        assert small_card.locator(":scope > header strong").evaluate("el => el.scrollWidth <= el.clientWidth + 1")

        # Verify theme-adaptive code blocks: light mode uses soft light surface, lowercase labels, no fake highlight on plain text.
        page.evaluate('document.body.classList.remove("dark")')
        code_wraps = page.locator('.code-block-wrap:not(.visual-page)')
        assert code_wraps.count() >= 2
        plain_wrap = code_wraps.nth(code_wraps.count() - 2)
        py_wrap = code_wraps.nth(code_wraps.count() - 1)
        assert plain_wrap.locator(".code-lang").inner_text() == "text"
        assert plain_wrap.locator(".hl-kwd, .hl-num, .hl-cmt").count() == 0
        assert py_wrap.locator(".code-lang").inner_text() == "python"
        assert py_wrap.locator(".hl-kwd").count() >= 2
        bg_rgb = py_wrap.evaluate("el => getComputedStyle(el).backgroundColor")
        assert bg_rgb != "rgb(18, 20, 28)", f"light-mode code block should not stay dark black: {bg_rgb}"
        browser.close()


def test_polish_assets_and_back_navigation_contracts():
    assets = Path(__file__).resolve().parents[1] / "xgent_app" / "webui" / "assets"
    chat_view = (assets / "chat-view.js").read_text(encoding="utf-8")
    nav_js = (assets / "navigation.js").read_text(encoding="utf-8")
    settings_js = (assets / "settings.js").read_text(encoding="utf-8")
    vp_js = (assets / "visual-pages.js").read_text(encoding="utf-8")
    rich_js = (assets / "chat-rich.js").read_text(encoding="utf-8")
    media_js = (assets / "chat-media.js").read_text(encoding="utf-8")
    chat_js = (assets / "chat.js").read_text(encoding="utf-8")
    chat_history_js = (assets / "chat-history.js").read_text(encoding="utf-8")

    for tag in ("DETAILS:1", "SUMMARY:1", "RUBY:1", "RT:1", "RP:1"):
        assert tag in chat_view
    assert 'c.tagName === "DETAILS" && a.name === "open"' in chat_view
    assert "'data-action': 'logout'" not in nav_js
    assert "退出登录" in settings_js
    for sym in ("pushFullscreenModal", "releaseFullscreenModal", "__xgentFullscreenBack", "completeMeasured", "lockedScale", "fitArea"):
        assert sym in vp_js
    assert "__xgentFullscreenBack" in rich_js
    assert "useWidth: 860" in rich_js
    assert "mermaid.render(uid, code, sandbox)" in rich_js
    assert "__xgentFullscreenBack" in media_js
    assert "loadingExisting" in chat_js
    assert "flushPending(); updateEmptyState();" in chat_history_js


def test_details_fullscreen_back_and_streaming_html_recovery(full_output_server):
    """Verify nested <details>, Back-button fullscreen exit, flush resize handle, and draft->complete width recovery."""
    playwright = pytest.importorskip("playwright.sync_api")
    from xgent_app.web_display import build_web_display

    server = full_output_server[0]

    async def history(limit):
        return []

    server.config.read_history = history
    with playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium unavailable")
        browser, context, base = browser_session(server, p)
        page = context.new_page()
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(base + "/#/chat?conversation=global_memory")
        page.wait_for_function('!document.getElementById("btn-send").disabled')

        # 1. Nested <details>/<summary> + <ruby> + small narrow SVG (resize handle flush check) + Back-button fullscreen exit
        details_and_svg = (
            "<details>\n"
            "<summary>📂 <b>外层折叠标题</b></summary>\n\n"
            "外层正文 <ruby>汉字<rt>hàn zì</rt></ruby>\n\n"
            "<details>\n"
            "<summary>📦 <b>内层折叠标题</b></summary>\n\n"
            "内层绝密内容\n\n"
            "</details>\n\n"
            "</details>\n\n"
            "```xgent-svg 竖条测试\n"
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 480"><rect width="120" height="480" fill="#2563eb"/></svg>\n'
            "```"
        )
        server.outbox.put({
            "type": "edit",
            "message_id": 880,
            "msg_type": "ai_reply",
            "text": details_and_svg,
            "web_display": build_web_display(details_and_svg, hide_unclosed=False, reply_message_id=880),
        })
        outer_details = page.locator(".bubble details").first
        outer_details.wait_for(state="visible")
        assert outer_details.evaluate("el => el.open") is False
        outer_details.locator(":scope > summary").click()
        assert outer_details.evaluate("el => el.open") is True
        inner_details = outer_details.locator("details").first
        assert inner_details.is_visible() and inner_details.evaluate("el => el.open") is False
        inner_details.locator(":scope > summary").click()
        assert inner_details.evaluate("el => el.open") is True
        assert page.locator(".bubble ruby rt").inner_text() == "hàn zì"

        # Resize handle stays flush against narrow viewport even when cardWidth > displayWidth
        svg_card = page.locator(".visual-page").first
        page.wait_for_function('document.querySelector(".visual-page")?.getAttribute("aria-busy")==="false"')
        view_box = svg_card.locator(".visual-page-viewport").bounding_box()
        handle_box = svg_card.locator(".visual-page-resize").bounding_box()
        handle_center = handle_box["x"] + handle_box["width"] / 2
        assert abs(handle_center - (view_box["x"] + view_box["width"])) <= 3

        # Clicking SVG opens fullscreen; browser Back closes fullscreen in place without changing hash
        hash_before = page.evaluate("location.hash")
        svg_card.locator(".visual-svg-pan-layer").click()
        page.wait_for_function('document.querySelector(".visual-page")?.classList.contains("visual-page-expanded")')
        assert page.evaluate("location.hash") == hash_before
        page.go_back()
        page.wait_for_function('!document.querySelector(".visual-page")?.classList.contains("visual-page-expanded")')
        assert page.evaluate("location.hash") == hash_before

        # 2. Streaming responsive HTML draft -> complete with trailing prose must NOT collapse to a skinny strip
        html_doc = (
            "<!DOCTYPE html><html><head><style>"
            "*{box-sizing:border-box;margin:0;padding:0}"
            "body{background:#090402;color:#fbd38d;padding:16px;display:flex;justify-content:center}"
            ".box{width:100%;max-width:940px;background:#150a04;border:2px solid #d69e2e;padding:18px}"
            ".grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;margin:12px 0}"
            ".card{padding:10px;border:1px solid #975a16}"
            "#cvs{width:100%;height:200px;display:block}"
            "</style></head><body><div class='box'><h1>QUANTUM PANEL</h1>"
            "<div class='grid'><div class='card'>A</div><div class='card'>B</div><div class='card'>C</div></div>"
            "<canvas id='cvs'></canvas></div>"
            "<script>const c=document.getElementById('cvs');window.__cvsW=c.offsetWidth;</script>"
            "</body></html>"
        )
        # Emit incomplete early draft first (before body finishes)
        partial = "```xgent-html 赛博面板\n" + html_doc[: html_doc.index("<h1>")] + "<h1>Q"
        server.outbox.put({
            "type": "edit",
            "message_id": 881,
            "msg_type": "ai_reply",
            "text": partial,
            "web_display": build_web_display(partial, hide_unclosed=True, reply_message_id=881),
        })
        html_card = page.locator(".visual-page").nth(1)
        html_card.wait_for(state="visible")
        page.wait_for_timeout(250)

        # Now close fence and emit trailing prose (triggering repaintBubble while complete iframe loads)
        full = "```xgent-html 赛博面板\n" + html_doc + "\n```\n\n收尾正文段落，验证流式尾段重绘不会压扁面板。"
        server.outbox.put({
            "type": "edit",
            "message_id": 881,
            "msg_type": "ai_reply",
            "text": full,
            "web_display": build_web_display(full, hide_unclosed=False, reply_message_id=881),
        })
        page.wait_for_function('document.querySelectorAll(".visual-page")[1]?.getAttribute("aria-busy")==="false"')
        page.wait_for_function('document.querySelectorAll(".visual-page")[1]?.querySelector(".visual-page-viewport").getBoundingClientRect().width > 450')
        final_box = html_card.locator(".visual-page-viewport").bounding_box()
        assert final_box["width"] >= 480, f"complete streamed HTML should not collapse narrow: {final_box}"
        cvs_w = html_card.locator(".visual-page-frame").content_frame.locator("body").evaluate("() => window.__cvsW")
        assert cvs_w >= 600, f"canvas offsetWidth should measure at full probe width: {cvs_w}"

        # 3. Mermaid Gantt chart must render wide (not collapsed to ~280px barcode strip)
        gantt_md = (
            "```mermaid\n"
            "gantt\n"
            "    title 二十四小时全周期排期表\n"
            "    dateFormat  HH:mm\n"
            "    axisFormat %H:%M\n"
            "    section 第一阶段\n"
            "    准备与初始化 :done, d1, 00:00, 04:00\n"
            "    核心处理任务 :active, d2, 04:00, 08:30\n"
            "    section 第二阶段\n"
            "    关键校验节点 :crit, d3, 08:30, 10:30\n"
            "    收尾与复盘   :d4, 10:30, 16:30\n"
            "```"
        )
        server.outbox.put({
            "type": "edit",
            "message_id": 882,
            "msg_type": "ai_reply",
            "text": gantt_md,
            "web_display": build_web_display(gantt_md, hide_unclosed=False, reply_message_id=882),
        })
        gantt_wrap = page.locator(".mermaid-wrap").last
        gantt_wrap.wait_for(state="visible")
        page.wait_for_function('document.querySelectorAll(".mermaid-wrap")[document.querySelectorAll(".mermaid-wrap").length - 1]?.dataset.mermaidReady === "1"')
        gantt_metrics = gantt_wrap.evaluate(
            "w => { const s = w.querySelector('.mermaid-canvas svg'); const r = s.getBoundingClientRect(); "
            "return { natW: w._naturalWidth, natH: w._naturalHeight, rectW: r.width, rectH: r.height }; }"
        )
        assert gantt_metrics["natW"] >= 650, f"Gantt natural width collapsed: {gantt_metrics}"
        assert gantt_metrics["rectW"] >= 580, f"Gantt rendered width collapsed: {gantt_metrics}"
        assert gantt_metrics["rectW"] > gantt_metrics["rectH"], f"Gantt should remain landscape: {gantt_metrics}"
        browser.close()


