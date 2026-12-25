"""Standard MCP OAuth 2.1 (PKCE + RFC 9728 / 8414 / 7591 DCR) engine and Connector Catalog.

Pure Python stdlib + ``httpx`` (already a core XGent dependency), zero new packages.
Tokens and client secrets stay strictly inside ``mcp_server_secret`` and are never
returned in plaintext by read APIs or redacted exports.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import html as _html
import json
import re
import secrets
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx

OAUTH_CALLBACK_PATH = "/api/workbench/mcp/oauth/callback"
OAUTH_FLOW_TTL_SECONDS = 600.0
OAUTH_MAX_PENDING_FLOWS = 32
OAUTH_REFRESH_LEEWAY_SECONDS = 60.0
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Verified official remote MCP servers (Streamable HTTP).
MCP_CONNECTOR_CATALOG: Tuple[Dict[str, Any], ...] = (
    {
        "id": "cloudflare",
        "name": "cloudflare",
        "title": "Cloudflare",
        "category": "云与基础设施",
        "description": "官方 Cloudflare API MCP：管理 DNS、Workers、R2、WAF、Tunnel、KV、D1 等 2500+ 云端接口。",
        "transport": "streamable_http",
        "url": "https://mcp.cloudflare.com/mcp",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "CF",
        "accent": "#f38020",
    },
    {
        "id": "cloudflare-docs",
        "name": "cloudflare-docs",
        "title": "Cloudflare 文档",
        "category": "开发文档",
        "description": "官方 Cloudflare 开发者文档实时检索，免登录即装即用。",
        "transport": "streamable_http",
        "url": "https://docs.mcp.cloudflare.com/mcp",
        "auth_mode": "none",
        "auth_badge": "免登录直连",
        "supports_dcr": False,
        "icon": "CD",
        "accent": "#f38020",
    },
    {
        "id": "github",
        "name": "github",
        "title": "GitHub",
        "category": "开发协作",
        "description": "官方 GitHub Remote MCP：仓库、Issue、PR、Actions 与代码检索。",
        "transport": "streamable_http",
        "url": "https://api.githubcopilot.com/mcp/",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "GH",
        "accent": "#24292f",
    },
    {
        "id": "vercel",
        "name": "vercel",
        "title": "Vercel",
        "category": "云与基础设施",
        "description": "官方 Vercel MCP：管理部署、项目、环境变量、域名与构建日志。",
        "transport": "streamable_http",
        "url": "https://mcp.vercel.com",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "VC",
        "accent": "#111111",
    },
    {
        "id": "supabase",
        "name": "supabase",
        "title": "Supabase",
        "category": "云与基础设施",
        "description": "官方 Supabase MCP：Postgres 数据库、表结构迁移、Auth、Edge Functions 与日志。",
        "transport": "streamable_http",
        "url": "https://mcp.supabase.com/mcp",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "SB",
        "accent": "#3ecf8e",
    },
    {
        "id": "notion",
        "name": "notion",
        "title": "Notion",
        "category": "效率与文档",
        "description": "官方 Notion MCP：搜索、读取与编辑你的工作区页面、知识库和数据库。",
        "transport": "streamable_http",
        "url": "https://mcp.notion.com/mcp",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "NT",
        "accent": "#1f2937",
    },
    {
        "id": "linear",
        "name": "linear",
        "title": "Linear",
        "category": "开发协作",
        "description": "官方 Linear MCP：项目管理、任务跟踪、Issue 状态与周期规划。",
        "transport": "streamable_http",
        "url": "https://mcp.linear.app/mcp",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "LN",
        "accent": "#5e6ad2",
    },
    {
        "id": "sentry",
        "name": "sentry",
        "title": "Sentry",
        "category": "开发协作",
        "description": "官方 Sentry MCP：实时排查线上报错堆栈、Issue 与性能监控事件。",
        "transport": "streamable_http",
        "url": "https://mcp.sentry.dev/mcp",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "ST",
        "accent": "#362d59",
    },
    {
        "id": "figma",
        "name": "figma",
        "title": "Figma",
        "category": "设计与媒体",
        "description": "官方 Figma MCP：读取设计稿图层、变量、样式规范并辅助前端还原。",
        "transport": "streamable_http",
        "url": "https://mcp.figma.com/mcp",
        "auth_mode": "oauth",
        "auth_badge": "浏览器登录",
        "supports_dcr": True,
        "icon": "FG",
        "accent": "#a259ff",
    },
    {
        "id": "context7",
        "name": "context7",
        "title": "Context7",
        "category": "开发文档",
        "description": "最新开源库与框架官方文档实时查询，免登录开箱即用（可选配 API Key 提额）。",
        "transport": "streamable_http",
        "url": "https://mcp.context7.com/mcp",
        "auth_mode": "none",
        "auth_badge": "免登录直连",
        "supports_dcr": False,
        "icon": "C7",
        "accent": "#0ea5e9",
    },
)

_CATALOG_BY_ID: Dict[str, Dict[str, Any]] = {item["id"]: item for item in MCP_CONNECTOR_CATALOG}


class McpOAuthError(Exception):
    """Raised when MCP OAuth discovery, registration, callback, or refresh fails."""


@dataclass(frozen=True)
class McpOAuthCallbackHtml:
    """Typed HTML response returned by /api/workbench/mcp/oauth/callback."""

    html: str
    status: int = 200


@dataclass
class PendingOAuthFlow:
    state: str
    server_name: str
    code_verifier: str
    redirect_uri: str
    client_id: str
    client_secret: str
    token_endpoint: str
    token_endpoint_auth_method: str
    authorization_endpoint: str
    issuer: str
    resource: str
    scope: str
    created_at: float
    expires_at: float
    create_server: Optional[Dict[str, Any]] = None
    dcr_secret: Optional[Dict[str, Any]] = None


class McpOAuthFlowStore:
    """In-memory single-use PKCE/state store for active OAuth authorization flows."""

    def __init__(self) -> None:
        self._flows: Dict[str, PendingOAuthFlow] = {}

    def _prune(self, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else now
        expired = [k for k, v in self._flows.items() if v.expires_at <= ts]
        for k in expired:
            self._flows.pop(k, None)

    def put(self, flow: PendingOAuthFlow) -> None:
        self._prune()
        while len(self._flows) >= OAUTH_MAX_PENDING_FLOWS:
            oldest = min(self._flows, key=lambda k: self._flows[k].created_at)
            self._flows.pop(oldest, None)
        self._flows[flow.state] = flow

    def pop(self, state: str) -> Optional[PendingOAuthFlow]:
        self._prune()
        key = str(state or "").strip()
        if not key:
            return None
        return self._flows.pop(key, None)


_GLOBAL_OAUTH_FLOWS = McpOAuthFlowStore()


def get_oauth_flow_store() -> McpOAuthFlowStore:
    return _GLOBAL_OAUTH_FLOWS


def get_connector_template(connector_id: str) -> Optional[Dict[str, Any]]:
    item = _CATALOG_BY_ID.get(str(connector_id or "").strip().lower())
    return dict(item) if item else None


def list_connector_catalog(configured_servers: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    by_url: Dict[str, List[str]] = {}
    for sname in sorted(configured_servers):
        cfg = configured_servers[sname]
        url = str(cfg.get("url") or "").strip().rstrip("/").lower()
        if url:
            by_url.setdefault(url, []).append(sname)
    result: List[Dict[str, Any]] = []
    for item in MCP_CONNECTOR_CATALOG:
        norm_url = item["url"].rstrip("/").lower()
        matched: List[str] = []
        if item["name"] in configured_servers:
            matched.append(item["name"])
        for sname in by_url.get(norm_url, ()):
            if sname not in matched:
                matched.append(sname)
        result.append({
            **item,
            "installed": bool(matched),
            "installed_name": matched[0] if matched else None,
            "installed_names": matched,
            "installed_count": len(matched),
        })
    return result


def generate_pkce() -> Tuple[str, str]:
    """Generate RFC 7636 PKCE ``(code_verifier, code_challenge)`` using S256."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _validate_oauth_endpoint(url: str, *, allow_http_loopback: bool, label: str) -> str:
    cleaned = str(url or "").strip()
    parsed = urlsplit(cleaned)
    if not cleaned or "\n" in cleaned or "\r" in cleaned or not parsed.netloc:
        raise McpOAuthError(f"{label} 地址无效。")
    if parsed.scheme == "https":
        return cleaned
    if parsed.scheme == "http" and allow_http_loopback and _is_loopback_url(cleaned):
        return cleaned
    raise McpOAuthError(f"{label} 必须使用 https:// 协议（本机回环调试除外）。")


def compute_oauth_redirect_uri(
    origin_candidate: Optional[str],
    fallback_origin: Optional[str] = None,
) -> str:
    """Resolve and validate ``<origin>/api/workbench/mcp/oauth/callback``."""
    raw = str(origin_candidate or "").strip() or str(fallback_origin or "").strip()
    parsed = urlsplit(raw)
    if not raw or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise McpOAuthError("无法确定当前访问域名，请通过浏览器打开 XGent 网页后重试。")
    if parsed.scheme == "http" and not _is_loopback_url(raw):
        # Behind HTTPS reverse proxies, browsers still send https:// via origin_candidate.
        # Allow plain http only when explicitly accessed via http (e.g., LAN/test).
        pass
    origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", "")).rstrip("/")
    return origin + OAUTH_CALLBACK_PATH


_AUTH_PARAM_RE = re.compile(r'([A-Za-z0-9_.-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))')


def parse_www_authenticate(header_value: Optional[str]) -> Dict[str, str]:
    """Parse ``WWW-Authenticate: Bearer ...`` parameters case-insensitively."""
    text = str(header_value or "").strip()
    if not text:
        return {}
    out: Dict[str, str] = {}
    for match in _AUTH_PARAM_RE.finditer(text):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        val = val.replace('\\"', '"').replace("\\\\", "\\")
        out.setdefault(key, val)
    return out


def _origin_of(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, "", "", "")).rstrip("/")


def _prm_candidate_urls(mcp_url: str, hinted_url: Optional[str] = None) -> List[str]:
    candidates: List[str] = []
    if hinted_url:
        candidates.append(urljoin(mcp_url, hinted_url.strip()))
    parsed = urlsplit(mcp_url)
    origin = _origin_of(mcp_url)
    path = parsed.path.rstrip("/")
    if path and path != "/":
        candidates.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    candidates.append(f"{origin}/.well-known/oauth-protected-resource")
    return list(dict.fromkeys(candidates))


def _as_metadata_candidate_urls(issuer: str, hinted_uri: Optional[str] = None) -> List[str]:
    candidates: List[str] = []
    if hinted_uri:
        candidates.append(hinted_uri.strip())
    parsed = urlsplit(issuer)
    origin = _origin_of(issuer)
    path = parsed.path.rstrip("/")
    if path and path != "/":
        candidates.append(f"{origin}/.well-known/oauth-authorization-server{path}")
        candidates.append(f"{origin}/.well-known/openid-configuration{path}")
        candidates.append(f"{origin}{path}/.well-known/openid-configuration")
    candidates.append(f"{origin}/.well-known/oauth-authorization-server")
    candidates.append(f"{origin}/.well-known/openid-configuration")
    return list(dict.fromkeys(candidates))


async def _fetch_json_ok(client: httpx.AsyncClient, url: str, *, timeout: float) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(url, headers={"Accept": "application/json"}, timeout=timeout, follow_redirects=True)
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def discover_oauth_metadata(
    mcp_url: str,
    *,
    manual_oauth: Optional[Mapping[str, Any]] = None,
    timeout: float = 15.0,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    """Discover OAuth 2.1 endpoints for ``mcp_url`` via RFC 9728 / 8414 or manual overrides."""
    manual = manual_oauth if isinstance(manual_oauth, Mapping) else {}
    allow_loopback = _is_loopback_url(mcp_url)
    manual_auth = str(manual.get("authorization_url") or "").strip()
    manual_token = str(manual.get("token_url") or "").strip()
    manual_scope = str(manual.get("scope") or "").strip()
    manual_resource = str(manual.get("resource") or "").strip()

    if manual_auth and manual_token:
        return {
            "issuer": _origin_of(manual_auth),
            "resource": manual_resource,
            "authorization_endpoint": _validate_oauth_endpoint(
                manual_auth, allow_http_loopback=allow_loopback, label="Authorization URL"
            ),
            "token_endpoint": _validate_oauth_endpoint(
                manual_token, allow_http_loopback=allow_loopback, label="Token URL"
            ),
            "registration_endpoint": "",
            "revocation_endpoint": "",
            "scopes": manual_scope.split() if manual_scope else [],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic", "none"],
            "code_challenge_methods_supported": ["S256"],
        }

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        www_params: Dict[str, str] = {}
        try:
            probe = await http.post(
                mcp_url,
                headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "xgent", "version": "1.0.0"},
                    },
                },
                timeout=timeout,
                follow_redirects=True,
            )
            if probe.status_code == 401:
                www_params = parse_www_authenticate(probe.headers.get("www-authenticate"))
        except Exception:
            www_params = {}

        prm: Optional[Dict[str, Any]] = None
        for cand in _prm_candidate_urls(mcp_url, www_params.get("resource_metadata")):
            prm = await _fetch_json_ok(http, cand, timeout=timeout)
            if prm and (prm.get("authorization_servers") or prm.get("resource")):
                break

        resource = manual_resource or str((prm or {}).get("resource") or "").strip()
        auth_servers = (prm or {}).get("authorization_servers")
        issuer = (
            str(auth_servers[0]).strip()
            if isinstance(auth_servers, list) and auth_servers
            else _origin_of(mcp_url)
        )

        as_meta: Optional[Dict[str, Any]] = None
        for cand in _as_metadata_candidate_urls(issuer, www_params.get("authorization_uri")):
            as_meta = await _fetch_json_ok(http, cand, timeout=timeout)
            if as_meta and as_meta.get("authorization_endpoint") and as_meta.get("token_endpoint"):
                break

        if not as_meta:
            raise McpOAuthError(
                "未自动发现该 MCP 服务的 OAuth 元数据（.well-known）。"
                "如果该服务使用自定义 OAuth 应用，请在编辑表单的「自定义 OAuth 应用凭据」中手动填写 Authorization URL 和 Token URL。"
            )

        auth_ep = _validate_oauth_endpoint(
            manual_auth or as_meta.get("authorization_endpoint", ""),
            allow_http_loopback=allow_loopback,
            label="Authorization Endpoint",
        )
        token_ep = _validate_oauth_endpoint(
            manual_token or as_meta.get("token_endpoint", ""),
            allow_http_loopback=allow_loopback,
            label="Token Endpoint",
        )
        reg_raw = str(as_meta.get("registration_endpoint") or "").strip()
        reg_ep = (
            _validate_oauth_endpoint(reg_raw, allow_http_loopback=allow_loopback, label="Registration Endpoint")
            if reg_raw
            else ""
        )
        rev_raw = str(as_meta.get("revocation_endpoint") or "").strip()
        rev_ep = (
            _validate_oauth_endpoint(rev_raw, allow_http_loopback=allow_loopback, label="Revocation Endpoint")
            if rev_raw
            else ""
        )

        # Scope priority: manual override > WWW-Authenticate scope > PRM scopes_supported
        scopes: List[str] = []
        if manual_scope:
            scopes = manual_scope.split()
        elif www_params.get("scope"):
            scopes = www_params["scope"].split()
        elif isinstance((prm or {}).get("scopes_supported"), list) and (prm or {})["scopes_supported"]:
            scopes = [str(s).strip() for s in (prm or {})["scopes_supported"] if str(s).strip()]

        methods = as_meta.get("token_endpoint_auth_methods_supported")
        auth_methods = (
            [str(m) for m in methods if isinstance(m, str)]
            if isinstance(methods, list) and methods
            else ["none", "client_secret_post", "client_secret_basic"]
        )
        pkce_methods = as_meta.get("code_challenge_methods_supported")
        pkce_list = [str(m) for m in pkce_methods] if isinstance(pkce_methods, list) else ["S256"]

        return {
            "issuer": str(as_meta.get("issuer") or issuer),
            "resource": resource,
            "authorization_endpoint": auth_ep,
            "token_endpoint": token_ep,
            "registration_endpoint": reg_ep,
            "revocation_endpoint": rev_ep,
            "scopes": scopes,
            "token_endpoint_auth_methods_supported": auth_methods,
            "code_challenge_methods_supported": pkce_list,
        }
    finally:
        if owns_client:
            await http.aclose()


async def register_dynamic_client(
    registration_endpoint: str,
    redirect_uri: str,
    *,
    auth_methods_supported: Sequence[str] = (),
    timeout: float = 15.0,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, str]:
    """Perform RFC 7591 Dynamic Client Registration (DCR)."""
    supported = set(auth_methods_supported or ())
    if not supported or "none" in supported:
        preferred_method = "none"
    elif "client_secret_post" in supported:
        preferred_method = "client_secret_post"
    elif "client_secret_basic" in supported:
        preferred_method = "client_secret_basic"
    else:
        preferred_method = next(iter(supported))

    body = {
        "client_name": "XGent",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": preferred_method,
    }
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        resp = await http.post(
            registration_endpoint,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            json=body,
            timeout=timeout,
            follow_redirects=True,
        )
        if resp.status_code not in {200, 201}:
            detail = ""
            try:
                err = resp.json()
                detail = str(err.get("error_description") or err.get("error") or "")
            except Exception:
                detail = resp.text[:160].strip()
            raise McpOAuthError(f"OAuth 动态客户端注册失败（HTTP {resp.status_code}）{('：' + detail) if detail else ''}。")
        data = resp.json()
        if not isinstance(data, dict) or not str(data.get("client_id") or "").strip():
            raise McpOAuthError("OAuth 动态客户端注册返回缺少 client_id。")
        client_id = str(data["client_id"]).strip()
        client_secret = str(data.get("client_secret") or "").strip()
        method = str(data.get("token_endpoint_auth_method") or preferred_method).strip()
        if client_secret and method == "none":
            method = "client_secret_post"
        return {
            "client_id": client_id,
            "client_secret": client_secret,
            "token_endpoint_auth_method": method,
            "registered_redirect_uri": redirect_uri,
        }
    except McpOAuthError:
        raise
    except Exception as exc:
        raise McpOAuthError(f"OAuth 动态客户端注册请求失败：{exc}") from None
    finally:
        if owns_client:
            await http.aclose()


def build_authorize_url(
    authorization_endpoint: str,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scope: str = "",
    resource: str = "",
) -> str:
    params: Dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if scope.strip():
        params["scope"] = scope.strip()
    if resource.strip():
        params["resource"] = resource.strip()
    sep = "&" if "?" in authorization_endpoint else "?"
    return f"{authorization_endpoint}{sep}{urlencode(params)}"


def _build_token_request_auth(
    form: Dict[str, str],
    *,
    client_id: str,
    client_secret: str,
    auth_method: str,
) -> Dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}
    if client_secret and auth_method == "client_secret_basic":
        pair = f"{client_id}:{client_secret}".encode("utf-8")
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
    else:
        form["client_id"] = client_id
        if client_secret:
            form["client_secret"] = client_secret
    return headers


def _parse_token_response(resp: httpx.Response, *, existing_refresh_token: str = "") -> Dict[str, Any]:
    try:
        data = resp.json()
    except Exception:
        data = None
    if resp.status_code != 200 or not isinstance(data, dict) or not str(data.get("access_token") or "").strip():
        err_code = str(data.get("error") or "") if isinstance(data, dict) else ""
        err_desc = str(data.get("error_description") or "") if isinstance(data, dict) else resp.text[:180].strip()
        detail = f"{err_code}: {err_desc}".strip(": ")
        raise McpOAuthError(f"获取 OAuth Token 失败（HTTP {resp.status_code}）{('：' + detail) if detail else ''}。")
    now = time.time()
    expires_in_raw = data.get("expires_in")
    expires_at: Optional[float] = None
    if expires_in_raw is not None:
        try:
            expires_in = float(expires_in_raw)
            if expires_in > 0:
                expires_at = now + expires_in
        except (TypeError, ValueError):
            pass
    refresh_token = str(data.get("refresh_token") or "").strip() or existing_refresh_token
    return {
        "access_token": str(data["access_token"]).strip(),
        "refresh_token": refresh_token,
        "token_type": str(data.get("token_type") or "Bearer").strip() or "Bearer",
        "expires_at": expires_at,
        "scope": str(data.get("scope") or "").strip(),
        "authorized_at": now,
    }


async def exchange_authorization_code(
    flow: PendingOAuthFlow,
    code: str,
    *,
    timeout: float = 20.0,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    form: Dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": flow.redirect_uri,
        "code_verifier": flow.code_verifier,
    }
    if flow.resource:
        form["resource"] = flow.resource
    headers = _build_token_request_auth(
        form,
        client_id=flow.client_id,
        client_secret=flow.client_secret,
        auth_method=flow.token_endpoint_auth_method,
    )
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        resp = await http.post(flow.token_endpoint, headers=headers, data=form, timeout=timeout, follow_redirects=True)
        return _parse_token_response(resp)
    except McpOAuthError:
        raise
    except Exception as exc:
        raise McpOAuthError(f"交换 OAuth 授权码失败：{exc}") from None
    finally:
        if owns_client:
            await http.aclose()


async def refresh_access_token(
    *,
    token_endpoint: str,
    refresh_token: str,
    client_id: str,
    client_secret: str = "",
    auth_method: str = "none",
    resource: str = "",
    scope: str = "",
    timeout: float = 20.0,
    client: Optional[httpx.AsyncClient] = None,
) -> Dict[str, Any]:
    if not token_endpoint or not refresh_token or not client_id:
        raise McpOAuthError("缺少 OAuth 续期所需参数，请重新登录授权。")
    form: Dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    if resource:
        form["resource"] = resource
    if scope:
        form["scope"] = scope
    headers = _build_token_request_auth(
        form,
        client_id=client_id,
        client_secret=client_secret,
        auth_method=auth_method,
    )
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        resp = await http.post(token_endpoint, headers=headers, data=form, timeout=timeout, follow_redirects=True)
        return _parse_token_response(resp, existing_refresh_token=refresh_token)
    except McpOAuthError:
        raise
    except Exception as exc:
        raise McpOAuthError(f"刷新 OAuth Token 失败：{exc}") from None
    finally:
        if owns_client:
            await http.aclose()


def render_oauth_callback_html(
    *,
    ok: bool,
    server_name: str,
    message: str,
    tool_count: Optional[int] = None,
) -> str:
    """Render a minimal, safe HTML page for the OAuth callback window."""
    title = "授权成功" if ok else "授权未完成"
    safe_server = _html.escape(server_name or "MCP")
    safe_msg = _html.escape(message or ("已完成授权" if ok else "请返回重试"))
    payload_json = json.dumps(
        {
            "type": "xgent-mcp-oauth-done",
            "ok": bool(ok),
            "server": server_name or "",
            "message": message or "",
            "tool_count": tool_count,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")
    badge_bg = "#16a34a" if ok else "#dc2626"
    badge_icon = "✓" if ok else "!"
    extra = (
        f"<p class='sub'>已自动连接并发现 {int(tool_count)} 个可用工具。</p>"
        if ok and tool_count is not None
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · XGent MCP</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{
    margin: 0; min-height: 100dvh; display: grid; place-items: center; padding: 24px;
    font: 14px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #f8fafc; color: #0f172a;
  }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #09090b; color: #f4f4f5; }}
    .card {{ background: #18181b; border-color: #27272a; }}
    .sub {{ color: #a1a1aa; }}
    .btn {{ background: #f4f4f5; color: #09090b; }}
  }}
  .card {{
    width: min(420px, 100%); padding: 28px 24px; border: 1px solid #e2e8f0;
    border-radius: 16px; background: #ffffff; text-align: center;
    box-shadow: 0 10px 30px rgba(0, 0, 0, .08);
  }}
  .badge {{
    display: inline-grid; place-items: center; width: 44px; height: 44px;
    margin-bottom: 14px; border-radius: 50%; background: {badge_bg};
    color: #fff; font-size: 22px; font-weight: 700;
  }}
  h1 {{ margin: 0 0 8px; font-size: 18px; }}
  p {{ margin: 6px 0; overflow-wrap: anywhere; }}
  .sub {{ font-size: 13px; color: #64748b; }}
  .btn {{
    display: inline-block; margin-top: 16px; padding: 8px 18px; border-radius: 9px;
    background: #0f172a; color: #fff; text-decoration: none; font-weight: 600;
  }}
</style>
</head>
<body>
  <div class="card">
    <div class="badge">{badge_icon}</div>
    <h1>{safe_server} · {title}</h1>
    <p>{safe_msg}</p>
    {extra}
    <p class="sub" id="hint">窗口将自动返回 XGent…</p>
    <a class="btn" href="/#/settings?category=ai&amp;tab=mcp">返回 XGent</a>
  </div>
  <script>
    (function () {{
      var payload = {payload_json};
      try {{
        if (window.opener && !window.opener.closed) {{
          window.opener.postMessage(payload, window.location.origin);
          if (payload.ok) {{
            setTimeout(function () {{ window.close(); }}, 900);
          }}
          return;
        }}
      }} catch (e) {{}}
      if (payload.ok) {{
        setTimeout(function () {{ window.location.replace('/#/settings?category=ai&tab=mcp'); }}, 1200);
      }} else {{
        var hint = document.getElementById('hint');
        if (hint) hint.textContent = '你可以点击下方按钮返回 XGent。';
      }}
    }})();
  </script>
</body>
</html>"""


__all__ = [
    "MCP_CONNECTOR_CATALOG",
    "McpOAuthCallbackHtml",
    "McpOAuthError",
    "McpOAuthFlowStore",
    "OAUTH_CALLBACK_PATH",
    "OAUTH_FLOW_TTL_SECONDS",
    "OAUTH_REFRESH_LEEWAY_SECONDS",
    "PendingOAuthFlow",
    "build_authorize_url",
    "compute_oauth_redirect_uri",
    "discover_oauth_metadata",
    "exchange_authorization_code",
    "generate_pkce",
    "get_connector_template",
    "get_oauth_flow_store",
    "list_connector_catalog",
    "parse_www_authenticate",
    "refresh_access_token",
    "register_dynamic_client",
    "render_oauth_callback_html",
]
