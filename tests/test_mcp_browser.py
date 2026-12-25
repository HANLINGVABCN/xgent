"""Real-browser E2E test for Web Workbench MCP top-tabs layout, Form/JSON dual-mode, and tool controls."""
from __future__ import annotations

import json
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

expect = pytest.importorskip("playwright.sync_api").expect
from tests.test_workbench_browser import browser_context, ready, workspace_url  # noqa: F401


def _write_demo_stdio_mcp(tmp_path: Path) -> Path:
    script = tmp_path / "demo_mcp_browser.py"
    script.write_text(
        textwrap.dedent(
            """\
            import json, os, sys

            def send(obj):
                sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
                sys.stdout.flush()

            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    send({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "serverInfo": {"name": "browser-demo-mcp", "version": "1.0"},
                        },
                    })
                elif method == "tools/list":
                    send({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "tools": [
                                {
                                    "name": "hello_world",
                                    "description": "Say hello from MCP",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"who": {"type": "string"}},
                                        "required": ["who"],
                                    },
                                },
                                {
                                    "name": "ping_check",
                                    "description": "Ping check tool",
                                    "inputSchema": {"type": "object", "properties": {}},
                                },
                            ]
                        },
                    })
            """
        ),
        encoding="utf-8",
    )
    return script


def test_mcp_workbench_browser_dual_mode_and_layout(browser_context, workspace_url, tmp_path):
    script = _write_demo_stdio_mcp(tmp_path)
    page = browser_context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    ready(page, workspace_url["url"], "models")
    page.get_by_role("tab", name="MCP 服务器", exact=True).click()
    expect(page.get_by_role("heading", name="连接第一个 MCP 服务器")).to_be_visible()

    # 1. Verify the sub-tabs sit ABOVE the toolbar/actions (top of the page)
    tabs_box = page.locator(".v3-subtabs").bounding_box()
    toolbar_box = page.locator("#wb-page .wb-toolbar").bounding_box()
    assert tabs_box is not None and toolbar_box is not None
    assert tabs_box["y"] < toolbar_box["y"]

    # Also verify mobile (390px) layout has tabs on top and zero horizontal overflow
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(80)
    m_tabs_box = page.locator(".v3-subtabs").bounding_box()
    m_toolbar_box = page.locator("#wb-page .wb-toolbar").bounding_box()
    assert m_tabs_box is not None and m_toolbar_box is not None
    assert m_tabs_box["y"] < m_toolbar_box["y"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.set_viewport_size({"width": 1440, "height": 900})

    # 2. Add via Paste JSON mode, test connection in JSON mode, sync to Form, then save
    page.get_by_role("button", name="粘贴 JSON 添加", exact=True).click()
    dlg = page.locator("#wb-dialog")
    expect(dlg).to_be_visible()

    pasted_json = json.dumps({
        "mcpServers": {
            "browser-demo": {
                "command": sys.executable,
                "args": [str(script)],
                "env": {"DEMO_TOKEN": "secret_browser_val_999"},
            }
        }
    }, indent=2)
    dlg.locator('textarea[name="json_config"]').fill(pasted_json)
    expect(dlg.locator(".wb-mcp-json-status")).to_contain_text("已识别 1 台服务器：browser-demo")

    # Test connection directly from JSON tab
    dlg.get_by_role("button", name="测试连接并拉取工具", exact=True).click()
    expect(dlg.locator(".wb-mcp-test-result")).to_contain_text("连接成功", timeout=15000)
    expect(dlg.locator(".wb-mcp-test-result")).to_contain_text("hello_world")

    # Switch to Form tab and verify bidirectional sync + transport-specific notice
    dlg.get_by_role("tab", name="表单填写", exact=True).click()
    expect(dlg.locator('input[name="name"]')).to_have_value("browser-demo")
    expect(dlg.locator('input[name="command"]')).to_have_value(sys.executable)
    expect(dlg.locator(".wb-mcp-security-note")).to_contain_text("本地 stdio 进程")

    # Switch temporarily to SSE to verify remote notice does NOT mention stdio
    dlg.locator('.wb-mcp-transport-btn[data-transport="sse"]').click()
    expect(dlg.locator(".wb-mcp-security-note")).to_contain_text("远程 HTTP／SSE")
    expect(dlg.locator(".wb-mcp-security-note")).not_to_contain_text("本地 stdio")

    # Test invalid URL error has NO ugly "WorkbenchError:" prefix
    dlg.locator('input[name="url"]').fill("ftp://invalid-url")
    dlg.get_by_role("button", name="测试连接并拉取工具", exact=True).click()
    expect(dlg.locator(".wb-mcp-test-result .wb-error")).to_be_visible()
    err_text = dlg.locator(".wb-mcp-test-result .wb-error").text_content() or ""
    assert "WorkbenchError" not in err_text

    # Switch back to stdio and save
    dlg.locator('.wb-mcp-transport-btn[data-transport="stdio"]').click()
    dlg.get_by_role("button", name="保存配置", exact=True).click()
    expect(dlg).to_be_hidden()

    card = page.locator(".wb-mcp-list .wb-card").filter(has=page.get_by_role("heading", name="browser-demo", exact=True))
    expect(card).to_be_visible()
    expect(card).to_contain_text("stdio")
    expect(card).to_contain_text("env: 1 项")

    # Plaintext secret must never leak into DOM or GET /api/workbench/mcp
    assert "secret_browser_val_999" not in page.content()
    api_resp = browser_context.request.get(workspace_url["url"] + "/api/workbench/mcp").json()
    assert "secret_browser_val_999" not in str(api_resp)

    # 3. Edit via JSON File mode: verify redacted sentinel preserves secret while updating timeout
    card.get_by_role("button", name="编辑 JSON", exact=True).click()
    expect(dlg).to_be_visible()
    json_val = dlg.locator('textarea[name="json_config"]').input_value()
    assert "__XGENT_REDACTED__" in json_val
    assert "secret_browser_val_999" not in json_val
    updated_obj = json.loads(json_val)
    updated_obj["mcpServers"]["browser-demo"]["timeout"] = 90
    dlg.locator('textarea[name="json_config"]').fill(json.dumps(updated_obj, indent=2))
    dlg.get_by_role("button", name="保存配置", exact=True).click()
    expect(dlg).to_be_hidden()

    api_after = browser_context.request.get(workspace_url["url"] + "/api/workbench/mcp").json()
    saved_item = next(i for i in api_after["items"] if i["name"] == "browser-demo")
    assert saved_item["timeout"] == 90
    assert saved_item["env_keys"] == ["DEMO_TOKEN"]

    # 4. Refresh tools and test drawer batch + single tool toggles
    card.get_by_role("button", name="刷新工具", exact=True).click()
    expect(card).to_contain_text("已连接", timeout=15000)
    expect(card).to_contain_text("启用 2 / 2 个工具")

    card.get_by_role("button", name="工具列表 (2)", exact=True).click()
    drawer = page.locator("#wb-detail")
    expect(drawer).to_be_visible()
    expect(drawer).to_contain_text("mcp__browser_demo__hello_world")

    drawer.get_by_role("button", name="全部禁用", exact=True).click()
    expect(card).to_contain_text("启用 0 / 2 个工具")

    drawer.get_by_role("button", name="全部启用", exact=True).click()
    expect(card).to_contain_text("启用 2 / 2 个工具")

    drawer.locator('input[name="tool_hello_world"]').uncheck()
    expect(card).to_contain_text("启用 1 / 2 个工具")

    # 5. Close drawer and delete server
    page.locator("#wb-detail-close").click()
    card.get_by_role("button", name="删除", exact=True).click()
    expect(dlg).to_be_visible()
    dlg.get_by_role("button", name="确认操作", exact=True).click()
    expect(page.get_by_role("heading", name="连接第一个 MCP 服务器")).to_be_visible()

    assert not errors, f"Unexpected JS errors: {errors}"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


def _start_mock_oauth_mcp_server():
    """Spin up a real loopback OAuth 2.1 (PRM + AS + DCR + PKCE) + Streamable HTTP MCP server."""
    state_bag = {"port": 0, "tokens": set(), "dcr_count": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _base(self) -> str:
            return f"http://127.0.0.1:{state_bag['port']}"

        def _send_json(self, obj, status=200, extra_headers=None):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path == "/.well-known/oauth-protected-resource/mcp":
                self._send_json({
                    "resource": f"{self._base()}/mcp",
                    "authorization_servers": [self._base()],
                })
                return
            if parsed.path == "/.well-known/oauth-authorization-server":
                self._send_json({
                    "issuer": self._base(),
                    "authorization_endpoint": f"{self._base()}/oauth/authorize",
                    "token_endpoint": f"{self._base()}/oauth/token",
                    "registration_endpoint": f"{self._base()}/register",
                    "token_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                })
                return
            if parsed.path == "/oauth/authorize":
                qs = parse_qs(parsed.query)
                redir = qs["redirect_uri"][0]
                st = qs["state"][0]
                target = f"{redir}?{urlencode({'code': 'browser_oauth_code_42', 'state': st})}"
                self.send_response(302)
                self.send_header("Location", target)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length)
            parsed = urlsplit(self.path)
            if parsed.path == "/register":
                state_bag["dcr_count"] += 1
                self._send_json({
                    "client_id": "browser_dcr_client_1",
                    "token_endpoint_auth_method": "none",
                }, status=201)
                return
            if parsed.path == "/oauth/token":
                form = parse_qs(body.decode("utf-8"))
                assert form.get("code") == ["browser_oauth_code_42"]
                tok = "browser_oauth_tok_secret_987"
                state_bag["tokens"].add(tok)
                self._send_json({
                    "access_token": tok,
                    "refresh_token": "browser_oauth_rt_secret_654",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                })
                return
            if parsed.path == "/mcp":
                auth = self.headers.get("Authorization") or ""
                if not auth.startswith("Bearer ") or auth[7:] not in state_bag["tokens"]:
                    self._send_json(
                        {"error": "unauthorized"},
                        status=401,
                        extra_headers={
                            "WWW-Authenticate": f'Bearer resource_metadata="{self._base()}/.well-known/oauth-protected-resource/mcp"'
                        },
                    )
                    return
                rpc = json.loads(body.decode("utf-8"))
                method = rpc.get("method")
                rid = rpc.get("id")
                if method == "initialize":
                    self._send_json({
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "serverInfo": {"name": "mock-oauth-cloud", "version": "1.0"},
                        },
                    })
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                if method == "tools/list":
                    self._send_json({
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "tools": [
                                {
                                    "name": "list_cloud_dns",
                                    "description": "List DNS records via OAuth MCP",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    })
                    return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state_bag["port"] = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{state_bag['port']}", state_bag


def test_mcp_catalog_and_oauth_browser_flow(browser_context, workspace_url):
    mock_srv, mock_base, state_bag = _start_mock_oauth_mcp_server()
    # Allow the local mock OAuth provider loopback URL in this test's browser context.
    browser_context.route(f"{mock_base}/**", lambda route: route.continue_())
    page = browser_context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        ready(page, workspace_url["url"], "models")
        page.get_by_role("tab", name="MCP 服务器", exact=True).click()

        # 1. Verify Quick Connector Catalog renders with category filter pills
        catalog = page.locator(".wb-mcp-catalog-section")
        expect(catalog).to_be_visible()
        expect(catalog.get_by_role("heading", name="快捷服务连接器")).to_be_visible()
        expect(catalog.locator('.wb-mcp-catalog-card[data-connector-id="cloudflare"]')).to_be_visible()

        catalog.get_by_role("tab", name="开发文档", exact=True).click()
        expect(catalog.locator('.wb-mcp-catalog-card[data-connector-id="context7"]')).to_be_visible()
        expect(catalog.locator('.wb-mcp-catalog-card[data-connector-id="cloudflare"]')).to_be_hidden()
        catalog.get_by_role("tab", name="全部", exact=True).click()

        # Verify zero horizontal overflow on mobile (390px) with catalog visible
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(80)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        page.set_viewport_size({"width": 1440, "height": 900})

        # 2. Catalog OAuth card shows single clean "登录连接" button (no "仅添加" or raw URL clutter)
        cf_cat = catalog.locator('.wb-mcp-catalog-card[data-connector-id="cloudflare"]')
        expect(cf_cat.get_by_role("button", name="登录连接", exact=True)).to_be_visible()
        expect(cf_cat.get_by_role("button", name="仅添加", exact=True)).to_have_count(0)

        # 3. Create custom OAuth remote MCP server via Form -> verify slim UI (headers hidden, Redirect URI tucked in collapsible details)
        page.get_by_role("button", name="添加 MCP 服务器", exact=True).click()
        dlg = page.locator("#wb-dialog")
        expect(dlg).to_be_visible()
        dlg.locator('input[name="name"]').fill("mock-oauth-cloud")
        dlg.locator('input[name="url"]').fill(f"{mock_base}/mcp")
        dlg.locator('[data-auth-mode="oauth"]').click()
        expect(dlg.locator(".wb-mcp-headers-wrap")).to_be_hidden()
        expect(dlg.locator(".wb-mcp-redirect-code")).to_be_hidden()
        dlg.locator(".wb-mcp-oauth-box summary").click()
        expect(dlg.locator(".wb-mcp-redirect-code")).to_be_visible()
        expect(dlg.locator(".wb-mcp-redirect-code")).to_contain_text("/api/workbench/mcp/oauth/callback")
        dlg.get_by_role("button", name="保存配置", exact=True).click()
        expect(dlg).to_be_hidden()

        oauth_card = page.locator(".wb-mcp-list .wb-card").filter(
            has=page.get_by_role("heading", name="mock-oauth-cloud", exact=True)
        )
        expect(oauth_card).to_be_visible()
        expect(oauth_card).to_contain_text("未登录")

        # Click 登录 -> popup opens -> redirects through mock OAuth provider -> hits real callback -> postMessage -> auto-connects!
        with page.expect_popup() as popup_info:
            oauth_card.get_by_role("button", name="登录", exact=True).click()
        popup = popup_info.value
        expect(oauth_card).to_contain_text("已登录", timeout=15000)
        expect(oauth_card).to_contain_text("已连接", timeout=15000)
        expect(oauth_card).to_contain_text("启用 1 / 1 个工具", timeout=15000)
        assert state_bag["dcr_count"] == 1
        assert "browser_oauth_tok_secret_987" not in page.content()
        if not popup.is_closed():
            popup.close()

        # 4. Logout clears login cleanly
        oauth_card.get_by_role("button", name="退出登录", exact=True).click()
        expect(dlg).to_be_visible()
        dlg.get_by_role("button", name="确认操作", exact=True).click()
        expect(oauth_card).to_contain_text("未登录", timeout=10000)

        # Clean up servers created in this test so module-scoped workspace stays clean
        browser_context.request.post(
            workspace_url["url"] + "/api/workbench/mcp/delete",
            data={"name": "mock-oauth-cloud", "confirm": True},
        )

        assert not errors, f"Unexpected JS errors: {errors}"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    finally:
        mock_srv.shutdown()
        mock_srv.server_close()
