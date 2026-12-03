"""Real-browser E2E test for Web Workbench MCP top-tabs layout, Form/JSON dual-mode, and tool controls."""
from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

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
    page.get_by_role("button", name="MCP 服务器", exact=True).click()
    expect(page.get_by_role("heading", name="连接第一个 MCP 服务器")).to_be_visible()

    # 1. Verify the 3 tabs sit ABOVE the toolbar/actions (top of the page)
    tabs_box = page.locator(".wb-models-top-tabs").bounding_box()
    toolbar_box = page.locator("#wb-page .wb-toolbar").bounding_box()
    assert tabs_box is not None and toolbar_box is not None
    assert tabs_box["y"] < toolbar_box["y"]

    # Also verify mobile (390px) layout has tabs on top and zero horizontal overflow
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(80)
    m_tabs_box = page.locator(".wb-models-top-tabs").bounding_box()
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
