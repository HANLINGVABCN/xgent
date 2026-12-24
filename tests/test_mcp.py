"""Comprehensive tests for XGent MCP Client (config, transports, manager, dual-mode, Workbench, /mcp)."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import httpx
import pytest

from xgent_app import tool_calls
from xgent_app.agent_dispatch import dispatch_standard_protocol
from xgent_app.agent_loop_state import AgentRoundState
from xgent_app.agent_mcp import build_mcp_prompt_section, run_mcp_block
from xgent_app.agent_presenter import build_standard_operation_presentation
from xgent_app.agent_results import normalize_mcp_result
from xgent_app.conversation_branching import operation_effect
from xgent_app.data_parts import config_part
from xgent_app.mcp_client import (
    LegacySseMcpTransport,
    McpCancelledError,
    McpClientSession,
    McpError,
    McpRpcError,
    McpTimeoutError,
    StdioMcpTransport,
    StreamableHttpMcpTransport,
    _resolve_sse_endpoint_candidates,
)
from xgent_app.mcp_commands import (
    build_mcp_menu_keyboard,
    build_mcp_server_keyboard,
    build_mcp_tools_keyboard,
    handle_mcp_callback,
    handle_mcp_command,
    handle_mcp_import_payload,
)
from xgent_app.mcp_config import (
    MCP_CONFIG_KEY,
    MCP_REDACTED_SENTINEL,
    MCP_SECRET_KEY,
    McpConfigError,
    export_mcp_config,
    gemini_schema_subset,
    make_wire_tool_name,
    normalize_server_entry,
    parse_mcp_import,
    redact_server_for_view,
    sanitize_json_schema,
)
from xgent_app.mcp_manager import McpManager, McpTurnSnapshot
from xgent_app.protocols import ProtocolParser


class _MemoryConfigDB:
    def __init__(self) -> None:
        self._store: Dict[str, Any] = {}

    async def get_config(self, key: str, default: Any = None) -> Any:
        return self._store.get(key, default)

    async def get_config_fresh(self, key: str, default: Any = None) -> Any:
        return self._store.get(key, default)

    async def set_config(self, key: str, value: Any) -> None:
        self._store[key] = json.loads(json.dumps(value, ensure_ascii=False))


def _write_fake_stdio_server(tmp_path: Path) -> Path:
    script = tmp_path / "fake_mcp_stdio.py"
    script.write_text(
        textwrap.dedent(
            """\
            import base64, json, os, sys, time

            PNG_1X1 = base64.b64encode(
                b"\\x89PNG\\r\\n\\x1a\\n\\x00\\x00\\x00\\rIHDR\\x00\\x00\\x00\\x01"
                b"\\x00\\x00\\x00\\x01\\x08\\x06\\x00\\x00\\x00\\x1f\\x15\\xc4\\x89"
                b"\\x00\\x00\\x00\\nIDATx\\x9cc\\x00\\x01\\x00\\x00\\x05\\x00\\x01"
                b"\\r\\n-\\xb4\\x00\\x00\\x00\\x00IEND\\xaeB`\\x82"
            ).decode("ascii")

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
                params = msg.get("params") or {}
                if method == "initialize":
                    send({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {"tools": {"listChanged": True}},
                            "serverInfo": {"name": "fake-stdio", "version": "1.2.3"},
                        },
                    })
                elif method == "notifications/initialized":
                    # Emit a server-initiated ping to confirm client handles it.
                    send({"jsonrpc": "2.0", "id": "srv-ping-1", "method": "ping"})
                elif method == "tools/list":
                    cursor = params.get("cursor")
                    if not cursor:
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {
                                "tools": [
                                    {
                                        "name": "echo",
                                        "description": "Echo text and env",
                                        "inputSchema": {
                                            "type": "object",
                                            "properties": {"text": {"type": "string"}},
                                            "required": ["text"],
                                        },
                                    }
                                ],
                                "nextCursor": "page-2",
                            },
                        })
                    else:
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {
                                "tools": [
                                    {
                                        "name": "image_tool",
                                        "description": "Return image + text",
                                        "inputSchema": {"type": "object", "properties": {}},
                                    },
                                    {
                                        "name": "big_line",
                                        "description": "Return >128KB payload",
                                        "inputSchema": {"type": "object", "properties": {}},
                                    },
                                    {
                                        "name": "fail_tool",
                                        "description": "Return isError=True",
                                        "inputSchema": {"type": "object", "properties": {}},
                                    },
                                    {
                                        "name": "slow_tool",
                                        "description": "Sleep for cancellation/timeout",
                                        "inputSchema": {
                                            "type": "object",
                                            "properties": {"seconds": {"type": "number"}},
                                        },
                                    },
                                ]
                            },
                        })
                elif method == "tools/call":
                    tname = params.get("name")
                    args = params.get("arguments") or {}
                    if tname == "echo":
                        env_val = os.environ.get("TEST_MCP_SECRET", "")
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {
                                "isError": False,
                                "content": [{"type": "text", "text": f"ECHO:{args.get('text')}|ENV:{env_val}"}],
                            },
                        })
                    elif tname == "image_tool":
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {
                                "isError": False,
                                "content": [
                                    {"type": "text", "text": "Here is a chart"},
                                    {"type": "image", "mimeType": "image/png", "data": PNG_1X1},
                                ],
                            },
                        })
                    elif tname == "big_line":
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {
                                "isError": False,
                                "content": [{"type": "text", "text": "A" * 140000}],
                            },
                        })
                    elif tname == "fail_tool":
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {
                                "isError": True,
                                "content": [{"type": "text", "text": "upstream failure"}],
                            },
                        })
                    elif tname == "slow_tool":
                        time.sleep(float(args.get("seconds", 2.0)))
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {"isError": False, "content": [{"type": "text", "text": "done"}]},
                        })
                    else:
                        send({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "error": {"code": -32601, "message": f"Unknown tool: {tname}"},
                        })
            """
        ),
        encoding="utf-8",
    )
    return script


# ---------------------------------------------------------------------------
# 1. Config, redaction, backup partition, schema & wire naming
# ---------------------------------------------------------------------------

def test_backup_partition_separates_mcp_secrets():
    assert config_part(MCP_CONFIG_KEY) == "mcp_and_agent"
    assert config_part(MCP_SECRET_KEY) == "integration_keys"


def test_config_normalization_and_write_only_secrets():
    name, pub, sec = normalize_server_entry(
        "github",
        {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-github"],
            "env": {"GITHUB_TOKEN": "ghp_super_secret_123456"},
            "timeout": 45,
        },
    )
    assert name == "github"
    assert pub["transport"] == "stdio"
    assert pub["timeout"] == 45
    assert "env" not in pub
    assert sec["env"] == {"GITHUB_TOKEN": "ghp_super_secret_123456"}

    # Updating with redacted sentinel preserves existing secret; remove_env_keys deletes specific key.
    _, pub2, sec2 = normalize_server_entry(
        "github",
        {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-github"],
            "env": {"GITHUB_TOKEN": MCP_REDACTED_SENTINEL, "EXTRA_KEY": "val2"},
        },
        existing_config=pub,
        existing_secrets=sec,
    )
    assert sec2["env"] == {"GITHUB_TOKEN": "ghp_super_secret_123456", "EXTRA_KEY": "val2"}

    _, _, sec3 = normalize_server_entry(
        "github",
        {"command": "npx", "remove_env_keys": ["GITHUB_TOKEN"]},
        existing_config=pub2,
        existing_secrets=sec2,
    )
    assert sec3["env"] == {"EXTRA_KEY": "val2"}

    view = redact_server_for_view({**pub2, "name": "github", **sec2})
    assert view["env_keys"] == ["EXTRA_KEY", "GITHUB_TOKEN"]
    assert "ghp_super_secret_123456" not in json.dumps(view)

    redacted_export = export_mcp_config({"github": {**pub2, "name": "github", **sec2}}, include_secrets=False)
    assert redacted_export["mcpServers"]["github"]["env"]["GITHUB_TOKEN"] == MCP_REDACTED_SENTINEL
    full_export = export_mcp_config({"github": {**pub2, "name": "github", **sec2}}, include_secrets=True)
    assert full_export["mcpServers"]["github"]["env"]["GITHUB_TOKEN"] == "ghp_super_secret_123456"


def test_parse_mcp_import_formats_and_validation():
    parsed = parse_mcp_import(
        json.dumps(
            {
                "mcpServers": {
                    "local-fs": {"command": "python", "args": ["srv.py"]},
                    "remote-http": {"url": "https://mcp.example.com/v1", "headers": {"Authorization": "Bearer tok"}},
                    "remote-sse": {"type": "sse", "url": "https://mcp.example.com/sse"},
                }
            }
        )
    )
    assert set(parsed) == {"local-fs", "remote-http", "remote-sse"}

    with pytest.raises(McpConfigError):
        parse_mcp_import("{not json")
    with pytest.raises(McpConfigError):
        parse_mcp_import({"mcpServers": {"bad name!": {"command": "echo"}}})
    with pytest.raises(McpConfigError):
        parse_mcp_import({"mcpServers": {"badurl": {"url": "ftp://example.com"}}})


def test_wire_tool_name_limits_and_collision_safety():
    used: set[str] = set()
    w1 = make_wire_tool_name("my.server-1", "list-items", used)
    assert w1 == "mcp__my_server_1__list_items"
    assert len(w1) <= 64

    # Different raw names collapsing to same slug must not collide.
    w2 = make_wire_tool_name("my_server_1", "list_items", used)
    assert w2 != w1
    assert len(w2) <= 64

    long_name = make_wire_tool_name("a" * 50, "b" * 50, used)
    assert len(long_name) <= 64
    assert long_name.startswith("mcp__")


def test_schema_sanitization_and_gemini_subset():
    raw = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {"Filter": {"type": "object", "properties": {"tag": {"type": "string"}}}},
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "query": {"type": ["string", "null"], "default": "", "title": "Query"},
            "mode": {"const": "fast"},
            "filter": {"$ref": "#/$defs/Filter"},
            "items": {"type": "array"},
            "opt": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        },
        "required": [],
    }
    sanitized = sanitize_json_schema(raw)
    assert "$schema" not in sanitized
    assert sanitized["properties"]["filter"]["type"] == "object"

    gem = gemini_schema_subset(sanitized)
    assert "additionalProperties" not in gem
    assert "required" not in gem
    assert gem["properties"]["query"] == {"type": "string", "nullable": True}
    assert gem["properties"]["mode"] == {"enum": ["fast"]}
    assert gem["properties"]["items"] == {"type": "array", "items": {"type": "string"}}
    assert gem["properties"]["opt"] == {"type": "integer", "nullable": True}


# ---------------------------------------------------------------------------
# 2. Real Stdio Transport
# ---------------------------------------------------------------------------

def test_stdio_transport_end_to_end(tmp_path):
    script = _write_fake_stdio_server(tmp_path)

    async def scenario():
        transport = StdioMcpTransport(
            sys.executable,
            [str(script)],
            env={"TEST_MCP_SECRET": "secret_xyz_999"},
        )
        session = McpClientSession(transport, timeout=15)
        try:
            init = await session.connect()
            assert init["serverInfo"]["name"] == "fake-stdio"
            assert session.protocol_version == "2025-03-26"

            tools = await session.list_tools()
            names = [t["name"] for t in tools]
            assert names == ["echo", "image_tool", "big_line", "fail_tool", "slow_tool"]

            # Normal call with env propagation
            res = await session.call_tool("echo", {"text": "hello"})
            assert res["isError"] is False
            assert res["content"][0]["text"] == "ECHO:hello|ENV:secret_xyz_999"

            # Large >128KB single-line response (verifies no 64KB StreamReader crash)
            big = await session.call_tool("big_line", {})
            assert len(big["content"][0]["text"]) == 140000

            # Cooperative stop_event cancellation
            stop_ev = asyncio.Event()
            async def trigger_stop():
                await asyncio.sleep(0.15)
                stop_ev.set()
            stopper = asyncio.create_task(trigger_stop())
            with pytest.raises(McpCancelledError):
                await session.call_tool("slow_tool", {"seconds": 5}, timeout=10, stop_event=stop_ev)
            await stopper

            # Timeout enforcement
            with pytest.raises(McpTimeoutError):
                await session.call_tool("slow_tool", {"seconds": 5}, timeout=0.2)

            # JSON-RPC error propagation
            with pytest.raises(McpRpcError):
                await session.call_tool("nonexistent_tool", {})
        finally:
            await session.close()
            assert not session.is_connected

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. Streamable HTTP Transport (JSON + SSE + 405)
# ---------------------------------------------------------------------------

def test_streamable_http_json_and_sse_modes():
    async def scenario():
        seen_headers: List[Dict[str, str]] = []
        deleted: List[str] = []
        changed_flag = False

        def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            if request.method == "DELETE":
                deleted.append(request.headers.get("mcp-session-id", ""))
                return httpx.Response(204)
            body = json.loads(request.content.decode("utf-8"))
            method = body.get("method")
            if method == "initialize":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-42"},
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "serverInfo": {"name": "http-srv", "version": "2.0"},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                # Return SSE stream containing a notification + RPC result!
                sse = (
                    'event: message\n'
                    'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
                    'event: message\n'
                    f'data: {json.dumps({"jsonrpc":"2.0","id":body["id"],"result":{"tools":[{"name":"ping_remote","description":"Remote ping","inputSchema":{"type":"object","properties":{"v":{"type":"string"}}}}]}})}\n\n'
                )
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode("utf-8"))
            if method == "tools/call":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"isError": False, "structuredContent": {"ok": True, "v": body["params"]["arguments"]["v"]}},
                    },
                )
            return httpx.Response(404)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        def on_changed():
            nonlocal changed_flag
            changed_flag = True

        transport = StreamableHttpMcpTransport(
            "https://mcp.test/rpc",
            headers={"Authorization": "Bearer secret-token"},
            on_tools_changed=on_changed,
            http_client=client,
        )
        session = McpClientSession(transport, timeout=10)
        try:
            await session.connect()
            tools = await session.list_tools()
            assert [t["name"] for t in tools] == ["ping_remote"]
            assert changed_flag is True
            res = await session.call_tool("ping_remote", {"v": "hi"})
            assert res["structuredContent"] == {"ok": True, "v": "hi"}
            # Verify session id and custom auth header were propagated on subsequent calls
            assert any(h.get("mcp-session-id") == "sess-42" and h.get("authorization") == "Bearer secret-token" for h in seen_headers)
        finally:
            await session.close()
            await client.aclose()
        assert deleted == ["sess-42"]

        # Verify HTTP 405 gives actionable hint to use sse
        client_405 = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(405)))
        t405 = StreamableHttpMcpTransport("https://legacy.test/sse", http_client=client_405)
        s405 = McpClientSession(t405, timeout=5)
        with pytest.raises(McpError, match="sse"):
            await s405.connect()
        await client_405.aclose()

        # Verify 301 HTTP->HTTPS redirect preserves POST method, body, and same-host Authorization
        seen_redirect_calls: List[tuple[str, str, Any]] = []

        def redirect_handler(request: httpx.Request) -> httpx.Response:
            seen_redirect_calls.append((request.method, str(request.url), request.headers.get("authorization")))
            if str(request.url).startswith("http://"):
                return httpx.Response(
                    301,
                    headers={"Location": str(request.url).replace("http://", "https://", 1)},
                )
            if request.method != "POST":
                return httpx.Response(405)
            body = json.loads(request.content.decode("utf-8"))
            if body.get("method") == "initialize":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "redir"}},
                    },
                )
            if body.get("method") == "notifications/initialized":
                return httpx.Response(202)
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}},
            )

        client_redir = httpx.AsyncClient(transport=httpx.MockTransport(redirect_handler))
        t_redir = StreamableHttpMcpTransport(
            "http://vps.test/S0UMN/mcp",
            headers={"Authorization": "Bearer secret-redir"},
            http_client=client_redir,
        )
        s_redir = McpClientSession(t_redir, timeout=5)
        try:
            await s_redir.connect()
            assert await s_redir.list_tools() == []
            assert all(m == "POST" for m, _, _ in seen_redirect_calls)
            assert any(u == "https://vps.test/S0UMN/mcp" and auth == "Bearer secret-redir" for _, u, auth in seen_redirect_calls)
            # Permanent 301 updated effective_url so later tools/list skips http://
            assert seen_redirect_calls[-1][1] == "https://vps.test/S0UMN/mcp"
        finally:
            await s_redir.close()
            await client_redir.aclose()

    asyncio.run(scenario())


def test_sse_endpoint_resolution_and_reverse_proxy_redirects():
    # Single-segment proxy prefix
    assert _resolve_sse_endpoint_candidates(
        "https://vps.test/S0UMN/sse", "/messages?sid=1"
    ) == [
        "https://vps.test/messages?sid=1",
        "https://vps.test/S0UMN/messages?sid=1",
    ]
    # Multi-segment proxy prefix with overlapping tail (/mcp)
    assert _resolve_sse_endpoint_candidates(
        "https://vps.test/S0UMN/mcp/sse", "/mcp/messages?sid=1"
    )[:2] == [
        "https://vps.test/mcp/messages?sid=1",
        "https://vps.test/S0UMN/mcp/messages?sid=1",
    ]
    # Same-host http -> https upgrade + JSON-quoted endpoint
    assert _resolve_sse_endpoint_candidates(
        "https://vps.test/S0UMN/sse", '"http://vps.test/S0UMN/messages?sid=1"'
    ) == ["https://vps.test/S0UMN/messages?sid=1"]

    async def scenario():
        sse_queue: asyncio.Queue[str] = asyncio.Queue()
        post_paths: List[str] = []

        async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                header_text = head.decode("utf-8", errors="replace")
                method, path, _ = header_text.splitlines()[0].split(" ", 2)
                content_length = 0
                for line in header_text.splitlines()[1:]:
                    if line.lower().startswith("content-length:"):
                        content_length = int(line.split(":", 1)[1].strip())
                body_bytes = await reader.readexactly(content_length) if content_length else b""

                # Simulate 301 redirect on SSE GET + root-relative endpoint stripped of proxy prefix
                if method == "GET" and path == "/S0UMN/sse":
                    writer.write(
                        b"HTTP/1.1 301 Moved Permanently\r\n"
                        b"Location: /S0UMN/v2/sse\r\n"
                        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    return
                if method == "GET" and path == "/S0UMN/v2/sse":
                    writer.write(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/event-stream\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                        b"event: endpoint\ndata: /messages?sid=77\n\n"
                    )
                    await writer.drain()
                    while True:
                        chunk = await sse_queue.get()
                        if chunk == "__CLOSE__":
                            break
                        writer.write(chunk.encode("utf-8"))
                        await writer.drain()
                    return

                # Root /messages returns 405 (simulating reverse proxy default root)
                if path.startswith("/messages"):
                    writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nAllow: GET\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return

                # Subpath /S0UMN/v2/messages redirects 301 -> /S0UMN/v2/messages_final (must stay POST!)
                if path.startswith("/S0UMN/v2/messages?"):
                    writer.write(
                        b"HTTP/1.1 301 Moved Permanently\r\n"
                        b"Location: /S0UMN/v2/messages_final?sid=77\r\n"
                        b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    await writer.drain()
                    return

                if path.startswith("/S0UMN/v2/messages_final"):
                    if method != "POST":
                        writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        await writer.drain()
                        return
                    post_paths.append(path)
                    req = json.loads(body_bytes.decode("utf-8"))
                    m, mid = req.get("method"), req.get("id")
                    writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    if m == "initialize":
                        reply = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "proxied-sse"}}}
                        await sse_queue.put(f"event: message\ndata: {json.dumps(reply)}\n\n")
                    elif m == "tools/list":
                        reply = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "shell_exec", "description": "Run", "inputSchema": {"type": "object", "properties": {}}}]}}
                        await sse_queue.put(f"event: message\ndata: {json.dumps(reply)}\n\n")
            except Exception:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        transport = LegacySseMcpTransport(f"http://127.0.0.1:{port}/S0UMN/sse")
        session = McpClientSession(transport, timeout=10)
        try:
            await session.connect()
            assert session.server_info["name"] == "proxied-sse"
            tools = await session.list_tools()
            assert [t["name"] for t in tools] == ["shell_exec"]
            # Endpoint was promoted to final canonical URL
            assert transport._endpoint_url == f"http://127.0.0.1:{port}/S0UMN/v2/messages_final?sid=77"
            assert len(post_paths) >= 2
        finally:
            await sse_queue.put("__CLOSE__")
            await session.close()
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Legacy SSE Transport over real local TCP server
# ---------------------------------------------------------------------------

def test_legacy_sse_transport_end_to_end():
    async def scenario():
        sse_queue: asyncio.Queue[str] = asyncio.Queue()

        async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                header_text = head.decode("utf-8", errors="replace")
                first_line = header_text.splitlines()[0]
                method, path, _ = first_line.split(" ", 2)
                content_length = 0
                for line in header_text.splitlines()[1:]:
                    if line.lower().startswith("content-length:"):
                        content_length = int(line.split(":", 1)[1].strip())
                body_bytes = await reader.readexactly(content_length) if content_length else b""

                if method == "GET" and path == "/sse":
                    writer.write(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: text/event-stream\r\n"
                        b"Cache-Control: no-cache\r\n"
                        b"Connection: keep-alive\r\n\r\n"
                        b"event: endpoint\ndata: /messages?sid=99\n\n"
                    )
                    await writer.drain()
                    while True:
                        chunk = await sse_queue.get()
                        if chunk == "__CLOSE__":
                            break
                        writer.write(chunk.encode("utf-8"))
                        await writer.drain()
                elif method == "POST" and path.startswith("/messages"):
                    req = json.loads(body_bytes.decode("utf-8"))
                    m = req.get("method")
                    mid = req.get("id")
                    writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    if m == "initialize":
                        reply = {
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "legacy-sse"}},
                        }
                        await sse_queue.put(f"event: message\ndata: {json.dumps(reply)}\n\n")
                    elif m == "tools/list":
                        reply = {
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {"tools": [{"name": "legacy_echo", "description": "SSE tool", "inputSchema": {"type": "object", "properties": {"x": {"type": "string"}}}}]},
                        }
                        await sse_queue.put(f"event: message\ndata: {json.dumps(reply)}\n\n")
                    elif m == "tools/call":
                        reply = {
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {"isError": False, "content": [{"type": "text", "text": "SSE:" + req["params"]["arguments"]["x"]}]},
                        }
                        await sse_queue.put(f"event: message\ndata: {json.dumps(reply)}\n\n")
            except Exception:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        transport = LegacySseMcpTransport(f"http://127.0.0.1:{port}/sse")
        session = McpClientSession(transport, timeout=10)
        try:
            await session.connect()
            assert session.server_info["name"] == "legacy-sse"
            tools = await session.list_tools()
            assert [t["name"] for t in tools] == ["legacy_echo"]
            res = await session.call_tool("legacy_echo", {"x": "ok"})
            assert res["content"][0]["text"] == "SSE:ok"
        finally:
            await sse_queue.put("__CLOSE__")
            await session.close()
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5. McpManager + Dual-Mode Tool Calls + Fence + Multimodal + Prompt
# ---------------------------------------------------------------------------

def test_manager_dual_mode_execution_and_history_replay(tmp_path):
    script = _write_fake_stdio_server(tmp_path)

    async def scenario():
        db = _MemoryConfigDB()
        registered_secrets: List[str] = []
        mgr = McpManager(
            db_provider=lambda: asyncio.sleep(0, result=db),
            secret_registrar=registered_secrets.append,
        )
        try:
            # Save one healthy server + one broken server to verify graceful degradation.
            await mgr.save_server({
                "create": True,
                "name": "demo",
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(script)],
                "env": {"TEST_MCP_SECRET": "topsecret_token_777"},
            })
            await mgr.save_server({
                "create": True,
                "name": "broken",
                "transport": "stdio",
                "command": "definitely_nonexistent_mcp_binary_xyz",
            })
            assert "topsecret_token_777" in registered_secrets

            # Test unsaved/saved connection
            tested = await mgr.test_connection({"name": "demo"})
            assert tested["ok"] is True
            assert len(tested["tools"]) == 5

            # Disable fail_tool per-tool
            await mgr.set_tool_enabled("demo", "fail_tool", False)

            snapshot = await mgr.ensure_tools_ready()
            assert "mcp__demo__echo" in snapshot.tools_by_wire
            assert "mcp__demo__fail_tool" not in snapshot.tools_by_wire
            broken_summary = next(s for s in snapshot.servers_summary if s["name"] == "broken")
            assert broken_summary["connected"] is False
            assert broken_summary["error"]

            # Prompt sections for both modes
            tc_prompt = build_mcp_prompt_section(snapshot, toolcall=True)
            assert "mcp__<服务器>__<工具>" in tc_prompt
            assert "broken" in tc_prompt
            fence_prompt = build_mcp_prompt_section(snapshot, toolcall=False)
            assert "mcp-x:服务器名/工具名" in fence_prompt
            assert "`demo/echo`" in fence_prompt
            assert build_mcp_prompt_section(McpTurnSnapshot({}, {}, []), toolcall=True) == ""

            # Tool call definitions across all 4 wire formats
            session = tool_calls.ToolSession("openai", "p", "gpt-4o", "run-1", mode="toolcall")
            session.mcp_snapshot = snapshot
            session.mcp_tools = dict(snapshot.tools_by_wire)
            with tool_calls.session_scope(session):
                oai_defs = tool_calls.definitions("openai")
                claude_defs = tool_calls.definitions("claude")
                gem_defs = tool_calls.definitions("gemini")
                assert any(d["function"]["name"] == "mcp__demo__echo" for d in oai_defs)
                assert any(d["name"] == "mcp__demo__echo" for d in claude_defs)
                assert any(d["name"] == "mcp__demo__echo" for d in gem_defs[0]["functionDeclarations"])

                # Streaming fragmented MCP function name in OpenAI capture
                cap = tool_calls.ResponseCapture(session)
                cap.observe({"id": "resp-1", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "mcp__demo", "arguments": '{"te'}}]}}]}, "openai", stream=True)
                cap.observe({"id": "resp-1", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "__echo", "arguments": 'xt":"hi"}'}}]}, "finish_reason": "tool_calls"}]}, "openai", stream=True)
                cap.finished = True
                cap.finalize()
                assert cap.calls[0]["name"] == "mcp__demo__echo"
                assert cap.calls[0]["arguments"] == {"text": "hi"}

                op = tool_calls.operation(cap.calls[0])
                assert op["type"] == "mcp"
                assert op["path"] == "demo/echo"

                # Execute multimodal image MCP tool
                img_block = tool_calls.operation({"id": "c2", "name": "mcp__demo__image_tool", "arguments": {}, "response_id": "resp-1"})
                raw_img = await run_mcp_block(img_block, manager=mgr, snapshot=snapshot)
                norm_img = normalize_mcp_result(raw_img)
                assert norm_img["success"] is True
                ctx_msg = norm_img["context_message"]
                assert isinstance(ctx_msg["content"], list)
                assert any(p.get("type") == "image" and p.get("mime_type") == "image/png" for p in ctx_msg["content"])

                # Presentation + branching + over-eligibility
                pres = build_standard_operation_presentation(norm_img)
                assert "Agent MCP" in pres and "demo/image_tool" in pres
                assert operation_effect("mcp") == "external"
                rstate = AgentRoundState()
                rstate.note_over_eligibility("mcp")
                assert rstate.over_blocked is True

                # Wire history replays active MCP tool natively
                hist = [
                    {"role": "assistant", "content": "", "native_calls": cap.calls, "native_binding": list(session.binding)},
                    {"role": "user", "content": "[mcp结果] demo/echo\nECHO:hi", "native_result": {"id": "c1", "run_id": "run-1", "response_id": "resp-1"}},
                ]
                wired = tool_calls.wire_history(hist, session, lambda c: c)
                assert wired[0]["tool_calls"][0]["function"]["name"] == "mcp__demo__echo"
                assert wired[1]["role"] == "tool"

            # Without active session: display_operation still renders saved MCP call cleanly!
            disp = tool_calls.display_operation({"id": "c1", "name": "mcp__demo__echo", "arguments": {"text": "hi"}})
            assert disp["type"] == "mcp"
            assert disp["path"] == "demo/echo"

            # When MCP tool is later removed from session, wire_history degrades to labelled prose instead of crashing.
            empty_session = tool_calls.ToolSession("openai", "p", "gpt-4o", "run-2", mode="toolcall")
            degraded = tool_calls.wire_history(hist, empty_session, lambda c: c)
            assert all("tool_calls" not in m for m in degraded)
            assert any("历史工具请求" in str(m.get("content", "")) for m in degraded)

            # Fence mode: parse mcp-x block and execute through run_mcp_block
            fence_text = (
                "调用外部工具：\n"
                "```mcp-x:demo/echo\n"
                "<<BEGIN_mcpnonce1234\n"
                '{"text": "from-fence"}\n'
                "<<END_mcpnonce1234\n"
                "```\n"
            )
            blocks = ProtocolParser.extract_protocol_blocks(fence_text)
            assert len(blocks) == 1
            assert blocks[0]["type"] == "mcp"
            assert blocks[0]["path"] == "demo/echo"
            assert "mcp" in ProtocolParser.redact_protocol_blocks(fence_text)
            assert ProtocolParser.strip_protocol_blocks(fence_text).strip() == "调用外部工具："

            fence_res = await run_mcp_block(blocks[0], manager=mgr, snapshot=snapshot)
            assert fence_res["success"] is True
            assert "ECHO:from-fence|ENV:topsecret_token_777" in fence_res["output"]

            # Disabled tool is rejected even if called directly via fence
            disabled_block = {"type": "mcp", "path": "demo/fail_tool", "body": "{}"}
            disabled_res = await run_mcp_block(disabled_block, manager=mgr, snapshot=snapshot)
            assert disabled_res["success"] is False
            assert "禁用" in disabled_res["notice"]
        finally:
            await mgr.close_all()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 6. Telegram / CLI /mcp command & callback parity (callback_data <= 64 bytes)
# ---------------------------------------------------------------------------

def test_mcp_commands_and_callbacks(tmp_path):
    script = _write_fake_stdio_server(tmp_path)

    async def scenario():
        db = _MemoryConfigDB()
        mgr = McpManager(db_provider=lambda: asyncio.sleep(0, result=db))
        # Temporarily point global manager to test DB via hooks
        from xgent_app import mcp_manager as mm
        old_global = mm._GLOBAL_MANAGER
        mm._GLOBAL_MANAGER = mgr
        try:
            state_box: Dict[str, Any] = {"state": None}
            class _UDM:
                @staticmethod
                def get(k, d=None):
                    return state_box.get(k, d)
                @staticmethod
                def set(k, v):
                    state_box[k] = v

            class _Rec:
                @staticmethod
                async def record_system_op(*args, **kwargs):
                    return 1

            class _DBCls:
                @staticmethod
                async def get_instance():
                    return db

            ns = {
                "BotMemoryDB": _DBCls,
                "UserDataManager": _UDM,
                "BotState": SimpleNamespace(IDLE=None, IMPORT_MCP_CONFIG="import_mcp_config"),
                "GlobalRecorder": _Rec,
            }

            replies: List[Dict[str, Any]] = []
            edits: List[Dict[str, Any]] = []

            class _FakeMsg:
                text = "/mcp"
                async def reply_text(self, text, **kwargs):
                    replies.append({"text": text, **kwargs})
                async def edit_text(self, text, **kwargs):
                    edits.append({"text": text, **kwargs})

            update = SimpleNamespace(message=_FakeMsg())
            context = SimpleNamespace(args=[])

            # Import via /mcp import + payload
            context.args = ["import"]
            await handle_mcp_command(update, context, ns)
            assert state_box["state"] == "import_mcp_config"

            long_server_name = "very-long-mcp-server-name-0123456789-abcdefghijklmnop"
            payload = json.dumps({
                "mcpServers": {
                    long_server_name: {"command": sys.executable, "args": [str(script)]}
                }
            })
            await handle_mcp_import_payload(update, payload, ns)
            assert state_box["state"] is None
            assert "已导入 1 个 MCP 服务器" in replies[-1]["text"]

            # Refresh via /mcp refresh
            context.args = ["refresh", long_server_name]
            await handle_mcp_command(update, context, ns)
            assert "已发现工具" in replies[-1]["text"]

            # Verify every single callback_data fits strictly inside Telegram's 64-byte limit!
            status = await mgr.list_status(db=db)
            srv = status["items"][0]
            for kb in (
                build_mcp_menu_keyboard(status),
                build_mcp_server_keyboard(srv),
                build_mcp_tools_keyboard(srv, page=0),
            ):
                for row in kb.inline_keyboard:
                    for btn in row:
                        assert len(btn.callback_data.encode("utf-8")) <= 64

            # Exercise server detail, tool list, tool toggle, server toggle, and delete callbacks
            query = SimpleNamespace(message=_FakeMsg())
            srv_cb = build_mcp_menu_keyboard(status).inline_keyboard[0][0].callback_data
            assert await handle_mcp_callback(query, srv_cb, ns) is True
            assert long_server_name in edits[-1]["text"]

            tools_kb = build_mcp_tools_keyboard(srv, page=0)
            toggle_tool_cb = tools_kb.inline_keyboard[0][0].callback_data
            assert await handle_mcp_callback(query, toggle_tool_cb, ns) is True
            assert "⛔" in edits[-1]["text"]

            # /mcp disable + /mcp remove
            context.args = ["disable", long_server_name]
            await handle_mcp_command(update, context, ns)
            assert "已停用" in replies[-1]["text"]

            context.args = ["remove", long_server_name]
            await handle_mcp_command(update, context, ns)
            assert "已删除 MCP 服务器" in replies[-1]["text"]
            assert (await mgr.list_status(db=db))["summary"]["configured"] == 0
        finally:
            await mgr.close_all()
            mm._GLOBAL_MANAGER = old_global

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 7. Workbench API integration
# ---------------------------------------------------------------------------

def test_workbench_mcp_endpoints(tmp_path):
    script = _write_fake_stdio_server(tmp_path)

    async def scenario():
        from xgent_app.workbench import Workbench, WorkbenchError
        from xgent_app import mcp_manager as mm

        db = _MemoryConfigDB()
        mgr = McpManager(db_provider=lambda: asyncio.sleep(0, result=db))
        old_global = mm._GLOBAL_MANAGER
        mm._GLOBAL_MANAGER = mgr
        recorded_ops: List[Any] = []
        registered_secrets: List[str] = []

        class _DBCls:
            @staticmethod
            async def get_instance():
                return db

        class _Rec:
            @staticmethod
            async def record_system_op(label, data=None):
                recorded_ops.append((label, data))
                return 1

        wb_svc = Workbench({
            "BotMemoryDB": _DBCls,
            "GlobalRecorder": _Rec,
            "register_runtime_secret": registered_secrets.append,
            "redact_sensitive_text": lambda s: s.replace("super_secret_header_value", "***"),
        })
        wb_svc._ready = True
        wb_svc.db = lambda: asyncio.sleep(0, result=db)  # type: ignore[method-assign]

        try:
            saved = await wb_svc.save_mcp_server({
                "create": True,
                "name": "local-stdio",
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(script)],
                "env": {"TEST_MCP_SECRET": "super_secret_header_value"},
            })
            assert saved["ok"] is True
            assert saved["server"]["env_keys"] == ["TEST_MCP_SECRET"]
            assert "super_secret_header_value" not in json.dumps(saved)

            refreshed = await wb_svc.refresh_mcp({"name": "local-stdio"})
            assert refreshed["ok"] is True
            assert refreshed["server"]["tool_count"] == 5

            toggled_tool = await wb_svc.toggle_mcp({"name": "local-stdio", "tool": "echo", "enabled": False})
            assert toggled_tool["server"]["enabled_tool_count"] == 4

            exported = await wb_svc.export_mcp_servers({"include_secrets": False})
            assert exported["mcpServers"]["local-stdio"]["env"]["TEST_MCP_SECRET"] == MCP_REDACTED_SENTINEL

            with pytest.raises(WorkbenchError):
                await wb_svc.export_mcp_servers({"include_secrets": True, "confirm": False})

            exported_full = await wb_svc.export_mcp_servers({"include_secrets": True, "confirm": True})
            assert exported_full["mcpServers"]["local-stdio"]["env"]["TEST_MCP_SECRET"] == "super_secret_header_value"

            with pytest.raises(WorkbenchError):
                await wb_svc.delete_mcp_server({"name": "local-stdio", "confirm": False})

            deleted = await wb_svc.delete_mcp_server({"name": "local-stdio", "confirm": True})
            assert deleted["deleted"] == "local-stdio"
            assert len(recorded_ops) >= 4
        finally:
            await mgr.close_all()
            mm._GLOBAL_MANAGER = old_global

    asyncio.run(scenario())
