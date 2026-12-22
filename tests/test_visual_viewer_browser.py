"""Browser E2E tests for the standalone lightweight /visual Telegram Mini App page."""
import hashlib
import hmac
import json
import time
import urllib.parse
from pathlib import Path

import pytest

from tests.test_full_output_web import full_output_server  # noqa: F401
from xgent_app.visual_pages import VisualSourceDownload
from xgent_app.web_auth import hash_password

HTML_SOURCE = """<!doctype html><html><head><style>
body{margin:0;padding:24px;background:#eef2ff;font-family:system-ui}
button{padding:10px 16px;border-radius:8px;border:0;background:#4f46e5;color:#fff}
</style></head><body>
<h1>独立预览页</h1>
<button id="act">点我</button>
<span id="state">待点击</span>
<script>
document.getElementById('act').onclick=()=>document.getElementById('state').textContent='已触发';
try{parent.document.body.dataset.leaked='1';}catch(e){window.parentBlocked=true;}
fetch('/api/session').catch(()=>{window.netBlocked=true;});
</script></body></html>"""

SVG_SOURCE = """<svg viewBox="0 0 240 160" xmlns="http://www.w3.org/2000/svg">
<rect width="240" height="160" rx="16" fill="#0f172a"/>
<circle cx="120" cy="80" r="46" fill="#38bdf8"/>
</svg>"""

MERMAID_SOURCE = """flowchart LR
  A[用户输入] --> B[模型规划]
  B --> C[生成图表]"""


def _sign_init_data(token: str, user_id: int) -> str:
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAG_TEST",
        "user": json.dumps({"id": user_id, "first_name": "Han"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode({**fields, "hash": sig})


@pytest.mark.parametrize("width", [390, 1280])
def test_standalone_visual_viewer_initdata_sandbox_svg_zoom_and_archived(full_output_server, width, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium unavailable")

        server = full_output_server[0]
        server.config.bot_token = "123456:TEST_MINIAPP_TOKEN"
        server.config.authorized_user_id = 8748544183
        server.config.password_hash = hash_password("temporary-test-only")

        archived_svg = tmp_path / "archived.svg"
        archived_svg.write_text(SVG_SOURCE, encoding="utf-8")

        async def mock_workbench(method, resource, data):
            cid = data.get("conversation_id")
            rid = str(data.get("record_id"))
            idx = str(data.get("index", "0"))
            if resource == "visual" and cid == "conv_html" and rid == "101":
                return {
                    "version": 2,
                    "format": "html",
                    "title": "HTML 独立页面",
                    "width": 800,
                    "height": 600,
                    "source": HTML_SOURCE,
                }
            if resource == "visual" and cid == "conv_archived" and rid == "202" and idx == "1":
                return {
                    "version": 2,
                    "format": "svg",
                    "title": "已归档 SVG 图形",
                    "width": 800,
                    "height": 600,
                    "source": SVG_SOURCE,
                }
            if resource == "visual" and cid == "conv_mmd" and rid == "303" and idx == "0" and data.get("kind") == "mermaid":
                return {
                    "version": 2,
                    "format": "mermaid",
                    "title": "流程图",
                    "width": 800,
                    "height": 600,
                    "source": MERMAID_SOURCE,
                }
            if resource == "visual/source" and data.get("kind") == "mermaid":
                return VisualSourceDownload(
                    None,
                    "diagram.mmd",
                    "text/plain; charset=utf-8",
                    content=MERMAID_SOURCE.encode("utf-8"),
                )
            if resource == "visual/source":
                return VisualSourceDownload(archived_svg, "render.svg", "image/svg+xml")
            raise AssertionError((method, resource, data))

        server.config.workbench = mock_workbench
        base = f"http://127.0.0.1:{server.config.port}"
        init_data = _sign_init_data(server.config.bot_token, server.config.authorized_user_id)

        browser = p.chromium.launch(headless=True)
        try:
            # Test real /vendor/telegram-web-app.js parsing via #tgWebAppData= hash
            # and capture native bridge events via TelegramWebviewProxy.
            context = browser.new_context(viewport={"width": width, "height": 844})
            context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
            context.add_init_script(
                """
                window.__tgPosted = [];
                window.TelegramWebviewProxy = {
                  postEvent(name, data) {
                    window.__tgPosted.push([name, data]);
                  }
                };
                """
            )
            tg_hash = (
                "#tgWebAppData=" + urllib.parse.quote(init_data, safe="")
                + "&tgWebAppVersion=7.0&tgWebAppPlatform=tdesktop"
                + "&tgWebAppThemeParams=" + urllib.parse.quote(json.dumps({"bg_color": "#111725"}), safe="")
            )

            page = context.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))

            # 1. HTML visual via initData (never loads heavy chat UI or password dialog)
            page.goto(f"{base}/visual?conversation=conv_html&record=101&index=0{tg_hash}")
            frame = page.frame_locator("#viewer-frame")
            frame.get_by_role("button", name="点我").wait_for(timeout=8000)
            assert page.locator("#loginOverlay").is_hidden()
            assert page.locator("#viewer-badge").inner_text() == "HTML"
            assert page.locator("#viewer-title").inner_text() == "HTML 独立页面"
            assert page.locator("#viewer-frame").get_attribute("sandbox") == "allow-scripts"
            posted_names = page.evaluate("() => window.__tgPosted.map(item => item[0])")
            assert "web_app_ready" in posted_names
            assert "web_app_expand" in posted_names
            assert "web_app_setup_back_button" in posted_names
            assert page.evaluate("() => document.getElementById('log') === null")
            assert "/api/workbench/visual/source?" in (page.locator("#btn-download").get_attribute("href") or "")
            assert "/#/chat?conversation=conv_html&visual=101" == (
                page.locator("#btn-open-chat").get_attribute("href") or ""
            )

            frame.get_by_role("button", name="点我").click()
            assert frame.locator("#state").inner_text() == "已触发"
            assert page.locator("#viewer-frame").content_frame.locator("body").evaluate("() => window.parentBlocked === true")
            assert page.locator("#viewer-frame").content_frame.locator("body").evaluate("() => window.netBlocked === true")
            assert page.locator("body").get_attribute("data-leaked") is None

            # Toggle source preserves interactive state when returning to preview
            page.get_by_role("button", name="源码").click()
            assert page.locator("#viewer-source").is_visible()
            assert "HTML 独立页面" in page.locator("#viewer-title").inner_text()
            assert "<h1>独立预览页</h1>" in page.locator("#viewer-source code").text_content()
            page.get_by_role("button", name="预览").click()
            assert frame.locator("#state").inner_text() == "已触发"

            # 2. Archived SVG visual with zoom controls
            page.goto(f"{base}/visual?conversation=conv_archived&record=202&index=1")
            svg_frame = page.frame_locator("#viewer-frame")
            svg_frame.locator("svg").wait_for(timeout=8000)
            assert page.locator("#viewer-badge").inner_text() == "SVG"
            assert page.locator("#viewer-zoom-controls").is_visible()
            initial_w = svg_frame.locator("svg").evaluate("el => el.getBoundingClientRect().width")
            page.get_by_role("button", name="放大").click()
            page.wait_for_function(
                "(w) => document.getElementById('viewer-frame')?.contentWindow && true",
                arg=initial_w,
            )
            svg_frame.locator("svg").wait_for()
            page.wait_for_timeout(100)
            zoomed_w = svg_frame.locator("svg").evaluate("el => el.getBoundingClientRect().width")
            assert zoomed_w > initial_w
            page.get_by_role("button", name="恢复自适应").click()
            page.wait_for_timeout(100)
            reset_w = svg_frame.locator("svg").evaluate("el => el.getBoundingClientRect().width")
            assert abs(reset_w - initial_w) < 2

            # 3. Mermaid interactive viewer: renders vendored mermaid.min.js SVG, supports zoom, source toggle & .mmd download
            page.goto(f"{base}/visual?conversation=conv_mmd&record=303&index=0&kind=mermaid")
            mmd_frame = page.frame_locator("#viewer-frame")
            mmd_frame.locator("svg").wait_for(timeout=10000)
            assert page.locator("#viewer-badge").inner_text() == "MERMAID"
            assert page.locator("#viewer-title").inner_text() == "流程图"
            assert page.locator("#viewer-zoom-controls").is_visible()
            svg_text = mmd_frame.locator("svg").text_content() or ""
            assert "用户输入" in svg_text
            assert "生成图表" in svg_text
            assert page.locator("#btn-open-chat").get_attribute("href") == "/#/chat?conversation=conv_mmd"
            dl_href = page.locator("#btn-download").get_attribute("href") or ""
            assert "kind=mermaid" in dl_href
            dl_resp = page.request.get(base + dl_href)
            assert dl_resp.status == 200
            assert "flowchart LR" in dl_resp.text()
            mmd_w0 = mmd_frame.locator("svg").evaluate("el => el.getBoundingClientRect().width")
            page.get_by_role("button", name="放大").click()
            page.wait_for_timeout(120)
            mmd_w1 = mmd_frame.locator("svg").evaluate("el => el.getBoundingClientRect().width")
            assert mmd_w1 > mmd_w0
            page.get_by_role("button", name="源码").click()
            assert page.locator("#viewer-source").is_visible()
            assert "flowchart LR" in (page.locator("#viewer-source code").text_content() or "")
            assert not errors, errors
        finally:
            browser.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_visual_viewer_open_chat_returns_stably_without_reconnect_loop(full_output_server, width):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium unavailable")

        server = full_output_server[0]
        server.config.bot_token = "123456:TEST_MINIAPP_TOKEN"
        server.config.authorized_user_id = 8748544183
        server.config.password_hash = hash_password("temporary-test-only")
        history_calls = []

        async def mock_workbench(method, resource, data):
            if resource == "visual":
                return {
                    "version": 2,
                    "format": "html",
                    "title": "返回对话测试页",
                    "width": 800,
                    "height": 600,
                    "source": HTML_SOURCE,
                }
            if resource == "conversations":
                return {
                    "current_chat_id": "conv_html",
                    "revision": 1,
                    "items": [{
                        "id": "conv_html",
                        "name": "测试对话",
                        "generation": 1,
                        "archived": 0,
                        "group_id": "ungrouped",
                        "created_at": time.time(),
                    }],
                    "groups": [],
                }
            if resource == "history":
                history_calls.append(dict(data))
                return {
                    "conversation_id": "conv_html",
                    "messages": [{
                        "id": 101,
                        "role": "assistant",
                        "msg_type": "ai_reply",
                        "content": "这是带有视觉页面的消息",
                        "timestamp": time.time(),
                    }],
                    "next_cursor": None,
                    "ui_generation": 1,
                    "ui_tombstones": [],
                    "busy": False,
                }
            if resource == "bootstrap":
                return {"settings": {}, "commands": [], "capabilities": {}, "timezone": "Asia/Shanghai"}
            if resource == "conversations/lineage":
                return {"ancestors": [], "children": []}
            return {}

        server.config.workbench = mock_workbench
        base = f"http://127.0.0.1:{server.config.port}"
        init_data = _sign_init_data(server.config.bot_token, server.config.authorized_user_id)
        tg_hash = (
            "#tgWebAppData=" + urllib.parse.quote(init_data, safe="")
            + "&tgWebAppVersion=7.0&tgWebAppPlatform=tdesktop"
        )

        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(viewport={"width": width, "height": 844})
            context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))

            page.goto(f"{base}/visual?conversation=conv_html&record=101&index=0{tg_hash}")
            page.locator("#viewer-badge").wait_for(state="visible", timeout=8000)
            page.locator("#btn-open-chat").click()
            page.locator("#status-text").wait_for(state="visible", timeout=8000)
            page.wait_for_function(
                "() => (document.getElementById('conversation-list')?.textContent || '').includes('测试对话')",
                timeout=8000,
            )
            page.wait_for_function(
                "() => (document.getElementById('log')?.textContent || '').includes('这是带有视觉页面的消息')",
                timeout=8000,
            )

            # Confirm connection stays stably online and history does not resync-loop.
            samples = []
            for _ in range(10):
                samples.append((
                    page.locator("#status-text").inner_text().strip(),
                    page.locator("#wb-history-state").inner_text().strip(),
                ))
                page.wait_for_timeout(120)
            assert all(status == "在线" and hist == "" for status, hist in samples), samples
            assert len(history_calls) <= 2, history_calls
            assert "正在加载对话" not in (page.locator("#conversation-list").text_content() or "")
            assert not errors, errors
        finally:
            browser.close()
