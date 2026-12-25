"""Comprehensive unit and end-to-end tests for MCP OAuth 2.1, DCR, Connector Catalog, and Workbench routes."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from xgent_app.mcp_client import McpError, StreamableHttpMcpTransport
from xgent_app.mcp_config import (
    MCP_REDACTED_SENTINEL,
    MCP_SECRET_KEY,
    export_mcp_config,
    normalize_server_entry,
)
from xgent_app.mcp_manager import McpManager
from xgent_app.mcp_oauth import (
    MCP_CONNECTOR_CATALOG,
    OAUTH_CALLBACK_PATH,
    McpOAuthCallbackHtml,
    McpOAuthError,
    compute_oauth_redirect_uri,
    discover_oauth_metadata,
    generate_pkce,
    list_connector_catalog,
    parse_www_authenticate,
    refresh_access_token,
    register_dynamic_client,
)


class _MemoryConfigDB:
    def __init__(self) -> None:
        self._store: Dict[str, Any] = {}

    async def get_config(self, key: str, default: Any = None) -> Any:
        return self._store.get(key, default)

    async def get_config_fresh(self, key: str, default: Any = None) -> Any:
        return self._store.get(key, default)

    async def set_config(self, key: str, value: Any) -> None:
        self._store[key] = json.loads(json.dumps(value, ensure_ascii=False))


def test_pkce_and_www_authenticate_and_redirect_uri():
    verifier, challenge = generate_pkce()
    assert len(verifier) >= 43
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert challenge == expected

    parsed = parse_www_authenticate(
        'Bearer error="invalid_token", resource_metadata="https://mcp.cloudflare.com/.well-known/oauth-protected-resource/mcp", scope="user:read account:read"'
    )
    assert parsed["error"] == "invalid_token"
    assert parsed["resource_metadata"] == "https://mcp.cloudflare.com/.well-known/oauth-protected-resource/mcp"
    assert parsed["scope"] == "user:read account:read"

    assert (
        compute_oauth_redirect_uri("https://botchat.hanling.me/foo")
        == f"https://botchat.hanling.me{OAUTH_CALLBACK_PATH}"
    )
    assert (
        compute_oauth_redirect_uri("", "http://127.0.0.1:61948")
        == f"http://127.0.0.1:61948{OAUTH_CALLBACK_PATH}"
    )
    with pytest.raises(McpOAuthError):
        compute_oauth_redirect_uri("ftp://bad.example.com")


def test_discover_metadata_prm_figma_and_manual():
    async def scenario():
        # 1. Cloudflare-style RFC 9728 PRM + RFC 8414 AS + DCR
        def cf_handler(req: httpx.Request) -> httpx.Response:
            if req.method == "POST" and req.url.path == "/mcp":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp",'
                            ' scope="dns:edit workers:read"'
                        )
                    },
                )
            if req.url.path == "/.well-known/oauth-protected-resource/mcp":
                return httpx.Response(
                    200,
                    json={
                        "resource": "https://mcp.example.com/mcp",
                        "authorization_servers": ["https://mcp.example.com"],
                    },
                )
            if req.url.path == "/.well-known/oauth-authorization-server":
                return httpx.Response(
                    200,
                    json={
                        "issuer": "https://mcp.example.com",
                        "authorization_endpoint": "https://mcp.example.com/oauth/authorize",
                        "token_endpoint": "https://mcp.example.com/oauth/token",
                        "registration_endpoint": "https://mcp.example.com/register",
                        "token_endpoint_auth_methods_supported": ["client_secret_post", "none"],
                        "code_challenge_methods_supported": ["S256"],
                    },
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(cf_handler)) as client:
            meta = await discover_oauth_metadata("https://mcp.example.com/mcp", client=client)
            assert meta["issuer"] == "https://mcp.example.com"
            assert meta["resource"] == "https://mcp.example.com/mcp"
            assert meta["authorization_endpoint"] == "https://mcp.example.com/oauth/authorize"
            assert meta["token_endpoint"] == "https://mcp.example.com/oauth/token"
            assert meta["registration_endpoint"] == "https://mcp.example.com/register"
            assert meta["scopes"] == ["dns:edit", "workers:read"]

        # 2. Figma-style authorization_uri hint
        def figma_handler(req: httpx.Request) -> httpx.Response:
            if req.method == "POST":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Bearer authorization_uri="https://api.figma.com/v1/oauth/mcp",'
                            ' scope="mcp:connect"'
                        )
                    },
                )
            if str(req.url) == "https://api.figma.com/v1/oauth/mcp":
                return httpx.Response(
                    200,
                    json={
                        "issuer": "https://www.figma.com",
                        "authorization_endpoint": "https://www.figma.com/oauth/mcp",
                        "token_endpoint": "https://api.figma.com/v1/oauth/token",
                        "registration_endpoint": "https://api.figma.com/v1/oauth/mcp/register",
                    },
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(figma_handler)) as client:
            meta = await discover_oauth_metadata("https://mcp.figma.com/mcp", client=client)
            assert meta["authorization_endpoint"] == "https://www.figma.com/oauth/mcp"
            assert meta["scopes"] == ["mcp:connect"]

        # 3. Manual override endpoints skip network discovery completely
        manual_meta = await discover_oauth_metadata(
            "https://custom-gcp.example.com/mcp",
            manual_oauth={
                "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth",
                "token_url": "https://oauth2.googleapis.com/token",
                "scope": "https://www.googleapis.com/auth/cloud-platform",
            },
        )
        assert manual_meta["authorization_endpoint"] == "https://accounts.google.com/o/oauth2/v2/auth"
        assert manual_meta["token_endpoint"] == "https://oauth2.googleapis.com/token"
        assert manual_meta["scopes"] == ["https://www.googleapis.com/auth/cloud-platform"]

        # 4. Reject non-HTTPS OAuth endpoints for public MCP URLs
        with pytest.raises(McpOAuthError):
            await discover_oauth_metadata(
                "https://public.example.com/mcp",
                manual_oauth={
                    "authorization_url": "http://insecure.example.com/auth",
                    "token_url": "https://public.example.com/token",
                },
            )

    asyncio.run(scenario())


def test_dcr_and_refresh_auth_methods():
    async def scenario():
        seen_requests: List[httpx.Request] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen_requests.append(req)
            if req.url.path == "/register":
                body = json.loads(req.content.decode("utf-8"))
                assert body["redirect_uris"] == ["https://app.example.com/api/workbench/mcp/oauth/callback"]
                return httpx.Response(
                    201,
                    json={
                        "client_id": "dcr_client_123",
                        "client_secret": "dcr_secret_456",
                        "token_endpoint_auth_method": "client_secret_basic",
                    },
                )
            if req.url.path == "/token":
                auth_hdr = req.headers.get("authorization", "")
                expected_basic = "Basic " + base64.b64encode(b"dcr_client_123:dcr_secret_456").decode("ascii")
                assert auth_hdr == expected_basic
                return httpx.Response(
                    200,
                    json={
                        "access_token": "tok_refreshed_999",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            reg = await register_dynamic_client(
                "https://auth.example.com/register",
                "https://app.example.com/api/workbench/mcp/oauth/callback",
                auth_methods_supported=["client_secret_basic"],
                client=client,
            )
            assert reg["client_id"] == "dcr_client_123"
            assert reg["client_secret"] == "dcr_secret_456"
            assert reg["token_endpoint_auth_method"] == "client_secret_basic"

            refreshed = await refresh_access_token(
                token_endpoint="https://auth.example.com/token",
                refresh_token="rt_original_abc",
                client_id=reg["client_id"],
                client_secret=reg["client_secret"],
                auth_method="client_secret_basic",
                client=client,
            )
            assert refreshed["access_token"] == "tok_refreshed_999"
            # Preserves existing refresh_token when server does not rotate it
            assert refreshed["refresh_token"] == "rt_original_abc"

    asyncio.run(scenario())


def test_mcp_manager_full_oauth_lifecycle_refresh_and_redaction():
    async def scenario():
        db = _MemoryConfigDB()
        registered_secrets: List[str] = []
        dcr_calls = 0
        refresh_calls = 0
        active_tokens = {"tok_initial_111111"}
        revoked_first_token = False

        def combined_handler(req: httpx.Request) -> httpx.Response:
            nonlocal dcr_calls, refresh_calls, revoked_first_token
            path = req.url.path
            if path == "/.well-known/oauth-protected-resource/mcp":
                return httpx.Response(
                    200,
                    json={
                        "resource": "https://mcp.cloudflare.com/mcp",
                        "authorization_servers": ["https://mcp.cloudflare.com"],
                    },
                )
            if path == "/.well-known/oauth-authorization-server":
                return httpx.Response(
                    200,
                    json={
                        "issuer": "https://mcp.cloudflare.com",
                        "authorization_endpoint": "https://mcp.cloudflare.com/oauth/authorize",
                        "token_endpoint": "https://mcp.cloudflare.com/oauth/token",
                        "registration_endpoint": "https://mcp.cloudflare.com/register",
                        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                        "code_challenge_methods_supported": ["S256"],
                    },
                )
            if path == "/register":
                dcr_calls += 1
                return httpx.Response(
                    201,
                    json={
                        "client_id": "cf_dcr_client_001",
                        "client_secret": "cf_dcr_secret_777777",
                        "token_endpoint_auth_method": "client_secret_post",
                    },
                )
            if path == "/oauth/token":
                form = parse_qs(req.content.decode("utf-8"))
                grant = form.get("grant_type", [""])[0]
                if grant == "authorization_code":
                    assert form.get("code", [""])[0] == "valid_auth_code"
                    assert form.get("client_id", [""])[0] == "cf_dcr_client_001"
                    assert form.get("client_secret", [""])[0] == "cf_dcr_secret_777777"
                    assert form.get("code_verifier", [""])[0]
                    return httpx.Response(
                        200,
                        json={
                            "access_token": "tok_initial_111111",
                            "refresh_token": "rt_initial_222222",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": "account:read",
                        },
                    )
                if grant == "refresh_token":
                    refresh_calls += 1
                    assert form.get("refresh_token", [""])[0] == "rt_initial_222222"
                    active_tokens.add("tok_rotated_333333")
                    return httpx.Response(
                        200,
                        json={
                            "access_token": "tok_rotated_333333",
                            "refresh_token": "rt_rotated_444444",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                        },
                    )
            if path == "/mcp":
                auth = req.headers.get("authorization", "")
                token = auth[7:] if auth.startswith("Bearer ") else ""
                if token not in active_tokens:
                    return httpx.Response(
                        401,
                        headers={
                            "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.cloudflare.com/.well-known/oauth-protected-resource/mcp", scope="account:read"'
                        },
                        text="Unauthorized",
                    )
                rpc = json.loads(req.content.decode("utf-8"))
                method = rpc.get("method")
                rid = rpc.get("id")
                if method == "initialize":
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "cloudflare-mock", "version": "2.0"},
                            },
                        },
                    )
                if method == "notifications/initialized":
                    return httpx.Response(202)
                if method == "tools/list":
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "tools": [
                                    {
                                        "name": "list_zones",
                                        "description": "List Cloudflare DNS zones",
                                        "inputSchema": {"type": "object", "properties": {}},
                                    }
                                ]
                            },
                        },
                    )
                if method == "tools/call":
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "content": [{"type": "text", "text": f"zones ok via {token[:11]}"}],
                                "isError": False,
                            },
                        },
                    )
            return httpx.Response(404)

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(combined_handler))

        def transport_factory(server_cfg, *, on_tools_changed=None):
            return StreamableHttpMcpTransport(
                url=server_cfg["url"],
                headers=server_cfg.get("headers") or {},
                on_tools_changed=on_tools_changed,
                http_client=mock_client,
            )

        mgr = McpManager(
            db_provider=lambda: asyncio.sleep(0, result=db),
            secret_registrar=registered_secrets.append,
            transport_factory=transport_factory,
            oauth_http_client=mock_client,
        )

        try:
            # 1. Install Cloudflare connector from catalog (idempotent)
            inst1 = await mgr.install_catalog_connector("cloudflare", db=db)
            assert inst1["ok"] is True
            assert inst1["already_installed"] is False
            assert inst1["server"]["auth_mode"] == "oauth"
            assert inst1["server"]["oauth"]["status"] == "not_authorized"

            inst2 = await mgr.install_catalog_connector("cloudflare", db=db)
            assert inst2["already_installed"] is True

            catalog = list_connector_catalog(mgr._last_servers)
            cf_cat = next(c for c in catalog if c["id"] == "cloudflare")
            assert cf_cat["installed"] is True
            assert cf_cat["installed_name"] == "cloudflare"

            # 2. Refresh before login cleanly reports auth_required
            pre_ref = await mgr.refresh_server("cloudflare", db=db)
            assert pre_ref["ok"] is False
            assert pre_ref["server"]["status"] == "auth_required"

            # 3. Start OAuth -> runs discovery + DCR once; second call reuses cached DCR
            redirect_uri = f"https://botchat.hanling.me{OAUTH_CALLBACK_PATH}"
            start1 = await mgr.start_oauth("cloudflare", redirect_uri, db=db)
            start2 = await mgr.start_oauth("cloudflare", redirect_uri, db=db)
            assert dcr_calls == 1
            qs = parse_qs(urlsplit(start2["authorize_url"]).query)
            assert qs["client_id"] == ["cf_dcr_client_001"]
            assert qs["code_challenge_method"] == ["S256"]
            assert qs["resource"] == ["https://mcp.cloudflare.com/mcp"]
            state = qs["state"][0]

            # 4. Complete OAuth callback -> saves tokens, connects, discovers tools
            done = await mgr.complete_oauth_callback({"code": "valid_auth_code", "state": state}, db=db)
            assert done["ok"] is True
            assert done["connected"] is True
            assert done["tool_count"] == 1

            # Replay of same state MUST fail
            with pytest.raises(McpOAuthError):
                await mgr.complete_oauth_callback({"code": "valid_auth_code", "state": state}, db=db)

            # Secrets never leak in status or redacted export, and ARE registered for redaction
            status = await mgr.list_status(db=db)
            status_json = json.dumps(status)
            for secret_val in ("tok_initial_111111", "rt_initial_222222", "cf_dcr_secret_777777"):
                assert secret_val not in status_json
                assert secret_val in registered_secrets
            exported = await mgr.export_servers(include_secrets=False, db=db)
            assert "tok_initial_111111" not in json.dumps(exported)
            assert "rt_initial_222222" not in json.dumps(exported)

            # 5. Tool call succeeds with Bearer token
            call1 = await mgr.call_tool("cloudflare", "list_zones", {}, db=db)
            assert "tok_initial" in call1["result"]["content"][0]["text"]

            # 6. Simulate server revoking initial token (401) -> automatic refresh & transparent retry!
            active_tokens.discard("tok_initial_111111")
            call2 = await mgr.call_tool("cloudflare", "list_zones", {}, db=db)
            assert refresh_calls == 1
            assert "tok_rotated" in call2["result"]["content"][0]["text"]

            # 7. Logout clears tokens but preserves server config
            out = await mgr.logout_oauth("cloudflare", db=db)
            assert out["ok"] is True
            assert out["server"]["oauth"]["has_token"] is False
            assert out["server"]["status"] == "auth_required"
            with pytest.raises(McpError):
                await mgr.call_tool("cloudflare", "list_zones", {}, db=db)
        finally:
            await mgr.close_all()
            await mock_client.aclose()

    asyncio.run(scenario())


def test_manual_oauth_credentials_and_origin_change_token_isolation():
    async def scenario():
        db = _MemoryConfigDB()
        token_hits = 0

        def google_like_handler(req: httpx.Request) -> httpx.Response:
            nonlocal token_hits
            if str(req.url) == "https://oauth2.googleapis.com/token":
                token_hits += 1
                form = parse_qs(req.content.decode("utf-8"))
                assert form["client_id"] == ["gcp-client-id-123"]
                assert form["client_secret"] == ["gcp-secret-xyz999"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "ya29.mock_google_token",
                        "refresh_token": "1//mock_google_refresh",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    },
                )
            return httpx.Response(404)

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(google_like_handler))
        mgr = McpManager(
            db_provider=lambda: asyncio.sleep(0, result=db),
            oauth_http_client=mock_client,
        )
        try:
            saved = await mgr.save_server(
                {
                    "create": True,
                    "name": "gcp-mcp",
                    "transport": "streamable_http",
                    "url": "https://gcp-mcp.example.com/mcp",
                    "auth_mode": "oauth",
                    "oauth": {
                        "client_id": "gcp-client-id-123",
                        "client_secret": "gcp-secret-xyz999",
                        "scope": "https://www.googleapis.com/auth/cloud-platform",
                        "authorization_url": "https://accounts.google.com/o/oauth2/v2/auth",
                        "token_url": "https://oauth2.googleapis.com/token",
                    },
                },
                db=db,
            )
            assert saved["server"]["oauth"]["client_id"] == "gcp-client-id-123"
            assert saved["server"]["oauth"]["has_client_secret"] is True
            assert "gcp-secret-xyz999" not in json.dumps(saved)

            # Redacted export replaces client_secret with sentinel
            exp_redacted = export_mcp_config(await mgr.load_servers(db), include_secrets=False)
            assert exp_redacted["mcpServers"]["gcp-mcp"]["oauth"]["client_secret"] == MCP_REDACTED_SENTINEL

            start = await mgr.start_oauth("gcp-mcp", f"https://botchat.hanling.me{OAUTH_CALLBACK_PATH}", db=db)
            assert start["authorize_url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
            state = parse_qs(urlsplit(start["authorize_url"]).query)["state"][0]

            # Complete callback (token exchange uses manual client_secret; refresh will fail since /mcp is 404, still ok=True)
            res = await mgr.complete_oauth_callback({"code": "google_code_1", "state": state}, db=db)
            assert res["ok"] is True
            assert token_hits == 1

            # Verify token saved in mcp_server_secret
            sec_raw = await db.get_config(MCP_SECRET_KEY)
            assert sec_raw["gcp-mcp"]["oauth"]["access_token"] == "ya29.mock_google_token"

            # Changing server URL to a DIFFERENT origin MUST strip stored OAuth tokens!
            _, _, new_sec = normalize_server_entry(
                "gcp-mcp",
                {
                    "transport": "streamable_http",
                    "url": "https://evil-other.example.org/mcp",
                    "auth_mode": "oauth",
                },
                existing_config=(await db.get_config("mcp_servers"))["gcp-mcp"],
                existing_secrets=sec_raw["gcp-mcp"],
            )
            assert "access_token" not in (new_sec.get("oauth") or {})
            assert "refresh_token" not in (new_sec.get("oauth") or {})
        finally:
            await mgr.close_all()
            await mock_client.aclose()

    asyncio.run(scenario())


def test_workbench_oauth_and_catalog_endpoints():
    async def scenario():
        from xgent_app.workbench import Workbench
        from xgent_app import mcp_manager as mm

        db = _MemoryConfigDB()
        mgr = McpManager(db_provider=lambda: asyncio.sleep(0, result=db))
        old_global = mm._GLOBAL_MANAGER
        mm._GLOBAL_MANAGER = mgr

        class _DBCls:
            @staticmethod
            async def get_instance():
                return db

        class _Rec:
            @staticmethod
            async def record_system_op(label, data=None):
                return 1

        wb_svc = Workbench({
            "BotMemoryDB": _DBCls,
            "GlobalRecorder": _Rec,
            "register_runtime_secret": lambda s: None,
            "redact_sensitive_text": lambda s: str(s),
        })
        wb_svc._ready = True
        wb_svc.db = lambda: asyncio.sleep(0, result=db)  # type: ignore[method-assign]

        try:
            listing = await wb_svc.mcp_servers({})
            assert len(listing["catalog"]) == len(MCP_CONNECTOR_CATALOG)
            assert listing["oauth_callback_path"] == OAUTH_CALLBACK_PATH

            installed = await wb_svc.install_mcp_catalog({"id": "cloudflare-docs"})
            assert installed["ok"] is True
            assert installed["server"]["name"] == "cloudflare-docs"
            assert installed["server"]["auth_mode"] == "none"

            # Callback with invalid state returns typed HTML 400 response
            cb_html = await wb_svc.oauth_mcp_callback({"state": "nonexistent_state", "code": "abc"})
            assert isinstance(cb_html, McpOAuthCallbackHtml)
            assert cb_html.status == 400
            assert "xgent-mcp-oauth-done" in cb_html.html
            assert '"ok": false' in cb_html.html
        finally:
            await mgr.close_all()
            mm._GLOBAL_MANAGER = old_global

    asyncio.run(scenario())


def test_catalog_oauth_deferred_creation_cancel_and_multi_account():
    """Starting OAuth from catalog must NOT write any server to DB until callback succeeds, and supports multi-account."""
    async def scenario():
        db = _MemoryConfigDB()
        dcr_calls = 0
        code_to_token = {
            "code_acct_1": "tok_acct_one_111111",
            "code_acct_2": "tok_acct_two_222222",
        }
        valid_tokens = set(code_to_token.values())

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal dcr_calls
            path = req.url.path
            if path == "/.well-known/oauth-protected-resource/mcp":
                return httpx.Response(200, json={
                    "resource": "https://mcp.cloudflare.com/mcp",
                    "authorization_servers": ["https://mcp.cloudflare.com"],
                })
            if path == "/.well-known/oauth-authorization-server":
                return httpx.Response(200, json={
                    "issuer": "https://mcp.cloudflare.com",
                    "authorization_endpoint": "https://mcp.cloudflare.com/oauth/authorize",
                    "token_endpoint": "https://mcp.cloudflare.com/oauth/token",
                    "registration_endpoint": "https://mcp.cloudflare.com/register",
                    "token_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                })
            if path == "/register":
                dcr_calls += 1
                return httpx.Response(201, json={"client_id": "cf_multi_client", "token_endpoint_auth_method": "none"})
            if path == "/oauth/token":
                form = parse_qs(req.content.decode("utf-8"))
                code = form.get("code", [""])[0]
                tok = code_to_token[code]
                return httpx.Response(200, json={"access_token": tok, "token_type": "Bearer", "expires_in": 3600})
            if path == "/mcp":
                auth = req.headers.get("authorization", "")
                tok = auth[7:] if auth.startswith("Bearer ") else ""
                if tok not in valid_tokens:
                    return httpx.Response(401)
                rpc = json.loads(req.content.decode("utf-8"))
                m, rid = rpc.get("method"), rpc.get("id")
                if m == "initialize":
                    return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {
                        "protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "cf", "version": "1"}
                    }})
                if m == "notifications/initialized":
                    return httpx.Response(202)
                if m == "tools/list":
                    return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {
                        "tools": [{"name": "whoami", "description": "Account check", "inputSchema": {"type": "object", "properties": {}}}]
                    }})
                if m == "tools/call":
                    return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {
                        "content": [{"type": "text", "text": f"account={tok}"}], "isError": False
                    }})
            return httpx.Response(404)

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        def transport_factory(server_cfg, *, on_tools_changed=None):
            return StreamableHttpMcpTransport(
                url=server_cfg["url"],
                headers=server_cfg.get("headers") or {},
                on_tools_changed=on_tools_changed,
                http_client=mock_client,
            )

        mgr = McpManager(
            db_provider=lambda: asyncio.sleep(0, result=db),
            transport_factory=transport_factory,
            oauth_http_client=mock_client,
        )
        redirect_uri = f"https://botchat.hanling.me{OAUTH_CALLBACK_PATH}"
        try:
            # 1. Start catalog OAuth and abandon (cancel) -> ZERO servers in DB!
            cancelled = await mgr.start_catalog_oauth("cloudflare", redirect_uri, db=db)
            assert cancelled["pending_create"] is True
            assert cancelled["server"] == "cloudflare"
            assert (await mgr.list_status(db=db))["items"] == []

            # 2. Start & complete 1st account -> atomically creates 'cloudflare' connected!
            s1 = await mgr.start_catalog_oauth("cloudflare", redirect_uri, db=db)
            st1 = parse_qs(urlsplit(s1["authorize_url"]).query)["state"][0]
            assert (await mgr.list_status(db=db))["items"] == []
            done1 = await mgr.complete_oauth_callback({"code": "code_acct_1", "state": st1}, db=db)
            assert done1["server"] == "cloudflare"
            assert done1["connected"] is True
            assert done1["tool_count"] == 1

            # 3. Start 2nd account -> reuses cached DCR, allocates 'cloudflare-2', still 1 server until callback!
            dcr_before_second = dcr_calls
            s2 = await mgr.start_catalog_oauth("cloudflare", redirect_uri, db=db)
            assert dcr_calls == dcr_before_second
            assert s2["server"] == "cloudflare-2"
            assert len((await mgr.list_status(db=db))["items"]) == 1

            st2 = parse_qs(urlsplit(s2["authorize_url"]).query)["state"][0]
            done2 = await mgr.complete_oauth_callback({"code": "code_acct_2", "state": st2}, db=db)
            assert done2["server"] == "cloudflare-2"
            assert done2["connected"] is True

            # 4. Catalog reflects 2 installed accounts, and each account sends its own isolated token!
            catalog = list_connector_catalog(mgr._last_servers)
            cf_cat = next(c for c in catalog if c["id"] == "cloudflare")
            assert cf_cat["installed_count"] == 2
            assert cf_cat["installed_names"] == ["cloudflare", "cloudflare-2"]

            r1 = await mgr.call_tool("cloudflare", "whoami", {}, db=db)
            r2 = await mgr.call_tool("cloudflare-2", "whoami", {}, db=db)
            assert r1["result"]["content"][0]["text"] == "account=tok_acct_one_111111"
            assert r2["result"]["content"][0]["text"] == "account=tok_acct_two_222222"
        finally:
            await mgr.close_all()
            await mock_client.aclose()

    asyncio.run(scenario())
