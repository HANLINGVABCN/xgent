"""Real-browser E2E test for Web Workbench MCP server & tool management."""
from __future__ import annotations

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
            import json, sys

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


def test_mcp_workbench_browser_crud_and_tool_toggles(browser_context, workspace_url, tmp_path):
    script = _write_demo_stdio_mcp(tmp_path)
    page = browser_context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    ready(page, workspace_url["url"], "models")
    page.get_by_role("button", name="MCP 服务器", exact=True).click()
    expect(page.get_by_role("heading", name="连接第一个 MCP 服务器")).to_be_visible()

    # Open Add MCP Server modal
    page.locator("#wb-page .wb-page-head").get_by_role("button", name="添加 MCP 服务器", exact=True).click()
    dlg = page.locator("#wb-dialog")
    expect(dlg).to_be_visible()

    dlg.locator('input[name="name"]').fill("browser-demo")
    dlg.locator('input[name="command"]').fill(sys.executable)
    dlg.locator('textarea[name="args"]').fill(str(script))
    dlg.locator('textarea[name="env_text"]').fill("DEMO_TOKEN=secret_browser_val_999")

    # Test connection inside modal before saving
    dlg.get_by_role("button", name="测试连接并拉取工具", exact=True).click()
    expect(dlg.locator(".wb-mcp-test-result")).to_contain_text("连接成功", timeout=15000)
    expect(dlg.locator(".wb-mcp-test-result")).to_contain_text("hello_world")

    # Save configuration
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

    # Refresh tools on saved server
    card.get_by_role("button", name="刷新工具", exact=True).click()
    expect(card).to_contain_text("已连接", timeout=15000)
    expect(card).to_contain_text("启用 2 / 2 个工具")

    # Open tools detail drawer and toggle one tool off
    card.get_by_role("button", name="工具列表 (2)", exact=True).click()
    drawer = page.locator("#wb-detail")
    expect(drawer).to_be_visible()
    expect(drawer).to_contain_text("mcp__browser_demo__hello_world")
    drawer.locator('input[name="tool_hello_world"]').uncheck()
    expect(card).to_contain_text("启用 1 / 2 个工具")

    # Close drawer and delete server
    page.locator("#wb-detail-close").click()
    card.get_by_role("button", name="删除", exact=True).click()
    expect(dlg).to_be_visible()
    dlg.get_by_role("button", name="确认操作", exact=True).click()
    expect(page.get_by_role("heading", name="连接第一个 MCP 服务器")).to_be_visible()

    assert not errors, f"Unexpected JS errors: {errors}"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
