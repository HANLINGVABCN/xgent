"""MCP server configuration, validation, schema normalization, and secret separation.

Non-secret server definitions live under the ``mcp_servers`` config key (backed up
with ``mcp_and_agent``) while environment variables and HTTP headers live under
``mcp_server_secret`` (classified under ``integration_keys`` by ``data_parts.config_part``).
Plaintext secret values are never returned on ordinary read APIs or redacted exports.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

MCP_CONFIG_KEY = "mcp_servers"
MCP_SECRET_KEY = "mcp_server_secret"
VALID_AUTH_MODES = ("none", "oauth")

MCP_EXPORT_FORMAT = "xgent-mcp-config"
MCP_EXPORT_VERSION = 1
MCP_MAX_SERVERS = 64
MCP_MAX_IMPORT_BYTES = 2 * 1024 * 1024
MCP_DEFAULT_TIMEOUT = 60
MCP_MIN_TIMEOUT = 5
MCP_MAX_TIMEOUT = 600
MCP_REDACTED_SENTINEL = "__XGENT_REDACTED__"

TRANSPORTS = ("stdio", "streamable_http", "sse")
TRANSPORT_LABELS = {
    "stdio": "stdio（本地进程）",
    "streamable_http": "Streamable HTTP",
    "sse": "SSE（旧版）",
}
_TRANSPORT_ALIASES = {
    "stdio": "stdio",
    "streamable_http": "streamable_http",
    "streamable-http": "streamable_http",
    "streamablehttp": "streamable_http",
    "http": "streamable_http",
    "sse": "sse",
}

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SLUG_INVALID_RE = re.compile(r"[^A-Za-z0-9_]+")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_HEADER_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")


class McpConfigError(ValueError):
    """Validation or import error for MCP server configuration."""


def normalize_server_name(raw: Any) -> str:
    name = str(raw or "").strip()
    if not name or not _SERVER_NAME_RE.fullmatch(name):
        raise McpConfigError(
            "MCP 服务器名称只能包含字母、数字、点、下划线和短横线，需以字母或数字开头且不超过 64 字符。"
        )
    return name


def normalize_transport(raw: Any, *, has_command: bool = False, has_url: bool = False) -> str:
    if raw is None or str(raw).strip() == "":
        if has_command and not has_url:
            return "stdio"
        if has_url and not has_command:
            return "streamable_http"
        raise McpConfigError("必须指定有效的传输方式（stdio / streamable_http / sse）。")
    key = str(raw).strip().lower()
    resolved = _TRANSPORT_ALIASES.get(key)
    if resolved is None:
        raise McpConfigError(f"不支持的 MCP 传输方式：{raw}（仅支持 stdio / streamable_http / sse）。")
    return resolved


def normalize_timeout(raw: Any, default: int = MCP_DEFAULT_TIMEOUT) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise McpConfigError("超时时间必须是整数秒。")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise McpConfigError("超时时间必须是整数秒。") from exc
    if value < MCP_MIN_TIMEOUT or value > MCP_MAX_TIMEOUT:
        raise McpConfigError(f"超时时间需在 {MCP_MIN_TIMEOUT}–{MCP_MAX_TIMEOUT} 秒之间。")
    return value


def normalize_url(raw: Any) -> str:
    url = str(raw or "").strip()
    parsed = urlsplit(url)
    if not url or "\n" in url or "\r" in url or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise McpConfigError("远程 MCP 地址必须是合法的 http:// 或 https:// URL。")
    return url


def normalize_args(raw: Any) -> List[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        return [line.strip() for line in raw.splitlines() if line.strip()]
    if not isinstance(raw, list):
        raise McpConfigError("命令参数 args 必须是字符串列表。")
    result: List[str] = []
    for item in raw:
        if item is None:
            continue
        if isinstance(item, (dict, list)):
            raise McpConfigError("命令参数列表元素必须是纯文本。")
        result.append(str(item))
    return result


def normalize_string_map(
    raw: Any,
    *,
    kind: str,
    existing: Optional[Mapping[str, str]] = None,
    remove_keys: Optional[Iterable[str]] = None,
    clear: bool = False,
) -> Dict[str, str]:
    """Merge write-only env/header updates onto existing secrets without losing untouched keys."""
    result: Dict[str, str] = {} if clear else {str(k): str(v) for k, v in (existing or {}).items()}
    for key in remove_keys or ():
        result.pop(str(key).strip(), None)
    if raw is None:
        return result
    if not isinstance(raw, Mapping):
        raise McpConfigError(f"{kind} 必须是键值对对象。")
    key_re = _ENV_KEY_RE if kind == "env" else _HEADER_KEY_RE
    for raw_key, raw_value in raw.items():
        key = str(raw_key or "").strip()
        if not key or not key_re.fullmatch(key):
            raise McpConfigError(f"{kind} 键名无效：{raw_key}")
        if raw_value is None:
            continue
        value = str(raw_value)
        if value == MCP_REDACTED_SENTINEL:
            # Redacted export placeholder: preserve existing secret if present, otherwise ignore.
            continue
        if "\r" in value or "\n" in value:
            raise McpConfigError(f"{kind} 的值不能包含换行符：{key}")
        result[key] = value
    return result


def normalize_disabled_tools(raw: Any) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple, set)):
        raise McpConfigError("disabled_tools 必须是工具名列表。")
    seen = set()
    result: List[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name and name not in seen:
            seen.add(name)
            result.append(name)
    return result


def normalize_auth_mode(raw: Any, *, transport: str = "streamable_http") -> str:
    if transport == "stdio":
        return "none"
    val = str(raw or "none").strip().lower()
    if val in {"", "none", "header", "headers", "token"}:
        return "none"
    if val == "oauth":
        return "oauth"
    raise McpConfigError(f"不支持的 MCP 认证方式：{raw}（仅支持 none / oauth）。")


def _normalize_optional_http_url(raw: Any, label: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if "\n" in text or "\r" in text or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise McpConfigError(f"{label} 必须是合法的 http:// 或 https:// URL。")
    return text


def normalize_oauth_config(
    raw_oauth: Any,
    *,
    existing_public: Optional[Mapping[str, Any]] = None,
    existing_secret: Optional[Mapping[str, Any]] = None,
    clear_secret: bool = False,
) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """Split OAuth config into ``(public_oauth, secret_oauth)`` while preserving stored tokens."""
    prev_pub = existing_public if isinstance(existing_public, Mapping) else {}
    prev_sec = dict(existing_secret) if isinstance(existing_secret, Mapping) else {}
    raw = raw_oauth if isinstance(raw_oauth, Mapping) else {}

    def _pick_str(key: str) -> str:
        if key in raw:
            val = str(raw.get(key) or "").strip()
            if "\n" in val or "\r" in val:
                raise McpConfigError(f"oauth.{key} 不能包含换行符。")
            return val
        return str(prev_pub.get(key) or "").strip()

    public_oauth: Dict[str, str] = {}
    client_id = _pick_str("client_id")
    scope = _pick_str("scope")
    auth_url = _normalize_optional_http_url(_pick_str("authorization_url"), "OAuth Authorization URL")
    token_url = _normalize_optional_http_url(_pick_str("token_url"), "OAuth Token URL")
    resource = _normalize_optional_http_url(_pick_str("resource"), "OAuth Resource URL")
    if client_id:
        public_oauth["client_id"] = client_id
    if scope:
        public_oauth["scope"] = scope
    if auth_url:
        public_oauth["authorization_url"] = auth_url
    if token_url:
        public_oauth["token_url"] = token_url
    if resource:
        public_oauth["resource"] = resource

    secret_oauth = dict(prev_sec)
    if clear_secret or raw.get("clear_client_secret"):
        secret_oauth.pop("client_secret", None)
    if "client_secret" in raw:
        raw_cs = str(raw.get("client_secret") or "").strip()
        if raw_cs and raw_cs != MCP_REDACTED_SENTINEL:
            if "\n" in raw_cs or "\r" in raw_cs:
                raise McpConfigError("oauth.client_secret 不能包含换行符。")
            secret_oauth["client_secret"] = raw_cs
        elif raw_cs == "" and clear_secret:
            secret_oauth.pop("client_secret", None)

    return public_oauth, secret_oauth


def normalize_server_entry(
    name: Any,
    raw: Mapping[str, Any],
    *,
    existing_config: Optional[Mapping[str, Any]] = None,
    existing_secrets: Optional[Mapping[str, Any]] = None,
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Validate and split one server entry into (name, public_config, secret_bundle)."""
    if not isinstance(raw, Mapping):
        raise McpConfigError("MCP 服务器配置必须是 JSON 对象。")
    server_name = normalize_server_name(name)
    raw_command = raw.get("command")
    raw_url = raw.get("url")
    transport = normalize_transport(
        raw.get("transport") if raw.get("transport") is not None else raw.get("type"),
        has_command=bool(str(raw_command or "").strip()),
        has_url=bool(str(raw_url or "").strip()),
    )
    enabled = bool(raw.get("enabled", True if existing_config is None else existing_config.get("enabled", True)))
    timeout = normalize_timeout(
        raw.get("timeout", MCP_DEFAULT_TIMEOUT if existing_config is None else existing_config.get("timeout", MCP_DEFAULT_TIMEOUT))
    )
    disabled_tools = normalize_disabled_tools(
        raw.get("disabled_tools")
        if "disabled_tools" in raw
        else (existing_config.get("disabled_tools", []) if existing_config else [])
    )

    prev_secrets = existing_secrets if isinstance(existing_secrets, Mapping) else {}
    prev_env = prev_secrets.get("env") if isinstance(prev_secrets.get("env"), Mapping) else {}
    prev_headers = prev_secrets.get("headers") if isinstance(prev_secrets.get("headers"), Mapping) else {}
    prev_oauth_sec = prev_secrets.get("oauth") if isinstance(prev_secrets.get("oauth"), Mapping) else {}

    public: Dict[str, Any] = {
        "transport": transport,
        "enabled": enabled,
        "timeout": timeout,
        "disabled_tools": disabled_tools,
    }
    secrets: Dict[str, Any] = {"env": {}, "headers": {}}

    if transport == "stdio":
        command = str(raw_command if raw_command is not None else (existing_config or {}).get("command", "")).strip()
        if not command or "\n" in command or "\r" in command:
            raise McpConfigError("stdio 类型 MCP 服务器必须提供有效的 command。")
        args_source = raw.get("args") if "args" in raw else (existing_config or {}).get("args", [])
        cwd_source = raw.get("cwd") if "cwd" in raw else (existing_config or {}).get("cwd", "")
        cwd = str(cwd_source or "").strip()
        if "\n" in cwd or "\r" in cwd:
            raise McpConfigError("工作目录 cwd 不能包含换行符。")
        public["command"] = command
        public["args"] = normalize_args(args_source)
        if cwd:
            public["cwd"] = cwd
        secrets["env"] = normalize_string_map(
            raw.get("env"),
            kind="env",
            existing=prev_env,
            remove_keys=raw.get("remove_env_keys"),
            clear=bool(raw.get("clear_env", False)),
        )
    else:
        url = normalize_url(raw_url if raw_url is not None else (existing_config or {}).get("url", ""))
        public["url"] = url
        auth_source = raw.get("auth_mode") if "auth_mode" in raw else (existing_config or {}).get("auth_mode", "none")
        auth_mode = normalize_auth_mode(auth_source, transport=transport)
        if auth_mode != "none":
            public["auth_mode"] = auth_mode
        # Prevent OAuth token / DCR leakage if the server URL changed to a different origin.
        effective_prev_oauth_sec = dict(prev_oauth_sec)
        prev_url = str((existing_config or {}).get("url") or "").strip()
        if prev_url:
            p_old, p_new = urlsplit(prev_url), urlsplit(url)
            if (p_old.scheme.lower(), (p_old.hostname or "").lower(), p_old.port) != (
                p_new.scheme.lower(),
                (p_new.hostname or "").lower(),
                p_new.port,
            ):
                for key in (
                    "access_token",
                    "refresh_token",
                    "token_type",
                    "expires_at",
                    "authorized_at",
                    "scope",
                    "token_endpoint",
                    "issuer",
                    "resource",
                    "token_endpoint_auth_method",
                    "registered_client_id",
                    "registered_client_secret",
                    "registered_token_auth_method",
                    "registered_issuer",
                    "registered_redirect_uri",
                ):
                    effective_prev_oauth_sec.pop(key, None)
        if auth_mode == "oauth" or "oauth" in raw or (existing_config or {}).get("oauth"):
            pub_oauth, sec_oauth = normalize_oauth_config(
                raw.get("oauth"),
                existing_public=(existing_config or {}).get("oauth"),
                existing_secret=effective_prev_oauth_sec,
                clear_secret=bool(raw.get("clear_oauth_secret", False)),
            )
            if auth_mode == "oauth":
                if pub_oauth:
                    public["oauth"] = pub_oauth
                if sec_oauth:
                    secrets["oauth"] = sec_oauth
        secrets["headers"] = normalize_string_map(
            raw.get("headers"),
            kind="headers",
            existing=prev_headers,
            remove_keys=raw.get("remove_header_keys"),
            clear=bool(raw.get("clear_headers", False)),
        )

    return server_name, public, secrets


def merge_server_runtime(
    public_map: Mapping[str, Any],
    secret_map: Mapping[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Combine non-secret definitions and secrets into runtime server dictionaries."""
    merged: Dict[str, Dict[str, Any]] = {}
    if not isinstance(public_map, Mapping):
        return merged
    sec_root = secret_map if isinstance(secret_map, Mapping) else {}
    for raw_name, raw_cfg in public_map.items():
        if not isinstance(raw_cfg, Mapping):
            continue
        try:
            name, public, secrets = normalize_server_entry(
                raw_name,
                raw_cfg,
                existing_secrets=sec_root.get(raw_name) if isinstance(sec_root.get(raw_name), Mapping) else None,
            )
        except McpConfigError:
            continue
        entry = dict(public)
        entry["name"] = name
        entry["env"] = dict(secrets["env"])
        entry["headers"] = dict(secrets["headers"])
        if secrets.get("oauth"):
            entry["oauth_secret"] = dict(secrets["oauth"])
        merged[name] = entry
    return merged


def redact_server_for_view(server: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a client-safe view with key names only, never secret values."""
    env = server.get("env") if isinstance(server.get("env"), Mapping) else {}
    headers = server.get("headers") if isinstance(server.get("headers"), Mapping) else {}
    auth_mode = str(server.get("auth_mode") or "none")
    view: Dict[str, Any] = {
        "name": str(server.get("name") or ""),
        "transport": str(server.get("transport") or "stdio"),
        "enabled": bool(server.get("enabled", True)),
        "timeout": int(server.get("timeout", MCP_DEFAULT_TIMEOUT)),
        "disabled_tools": list(server.get("disabled_tools") or []),
        "env_keys": sorted(str(k) for k in env),
        "header_keys": sorted(str(k) for k in headers),
        "has_env": bool(env),
        "has_headers": bool(headers),
        "auth_mode": auth_mode,
    }
    if view["transport"] == "stdio":
        view["command"] = str(server.get("command") or "")
        view["args"] = list(server.get("args") or [])
        view["cwd"] = str(server.get("cwd") or "")
    else:
        view["url"] = str(server.get("url") or "")
        if auth_mode == "oauth":
            pub_oauth = server.get("oauth") if isinstance(server.get("oauth"), Mapping) else {}
            sec_oauth = server.get("oauth_secret") if isinstance(server.get("oauth_secret"), Mapping) else {}
            has_token = bool(str(sec_oauth.get("access_token") or "").strip())
            has_refresh = bool(str(sec_oauth.get("refresh_token") or "").strip())
            expires_at = sec_oauth.get("expires_at")
            now = time.time()
            expired = bool(has_token and isinstance(expires_at, (int, float)) and expires_at <= now + 30)
            oauth_status = (
                "not_authorized"
                if not has_token
                else ("authorized" if (not expired or has_refresh) else "expired")
            )
            view["oauth"] = {
                "status": oauth_status,
                "authorized": has_token and (not expired or has_refresh),
                "has_token": has_token,
                "has_refresh_token": has_refresh,
                "expired": expired,
                "expires_at": expires_at if isinstance(expires_at, (int, float)) else None,
                "authorized_at": sec_oauth.get("authorized_at") if isinstance(sec_oauth.get("authorized_at"), (int, float)) else None,
                "client_id": str(pub_oauth.get("client_id") or ""),
                "has_client_secret": bool(str(sec_oauth.get("client_secret") or "").strip()),
                "scope": str(pub_oauth.get("scope") or ""),
                "authorization_url": str(pub_oauth.get("authorization_url") or ""),
                "token_url": str(pub_oauth.get("token_url") or ""),
                "resource": str(pub_oauth.get("resource") or ""),
                "granted_scope": str(sec_oauth.get("scope") or ""),
                "issuer": str(sec_oauth.get("issuer") or ""),
                "registered": bool(str(sec_oauth.get("registered_client_id") or "").strip()),
            }
    return view


def export_mcp_config(
    servers: Mapping[str, Mapping[str, Any]],
    *,
    include_secrets: bool = False,
) -> Dict[str, Any]:
    """Export MCP servers in standard mcpServers format (redacted by default)."""
    exported: Dict[str, Dict[str, Any]] = {}
    for name in sorted(servers):
        srv = servers[name]
        transport = str(srv.get("transport") or "stdio")
        item: Dict[str, Any] = {
            "transport": transport,
            "enabled": bool(srv.get("enabled", True)),
            "timeout": int(srv.get("timeout", MCP_DEFAULT_TIMEOUT)),
        }
        disabled = list(srv.get("disabled_tools") or [])
        if disabled:
            item["disabled_tools"] = disabled
        if transport == "stdio":
            item["command"] = str(srv.get("command") or "")
            item["args"] = list(srv.get("args") or [])
            if srv.get("cwd"):
                item["cwd"] = str(srv["cwd"])
            env = srv.get("env") if isinstance(srv.get("env"), Mapping) else {}
            if env:
                item["env"] = (
                    {str(k): str(v) for k, v in env.items()}
                    if include_secrets
                    else {str(k): MCP_REDACTED_SENTINEL for k in sorted(env)}
                )
        else:
            item["url"] = str(srv.get("url") or "")
            if srv.get("auth_mode") == "oauth":
                item["auth_mode"] = "oauth"
                pub_oauth = dict(srv.get("oauth") or {}) if isinstance(srv.get("oauth"), Mapping) else {}
                sec_oauth = srv.get("oauth_secret") if isinstance(srv.get("oauth_secret"), Mapping) else {}
                if sec_oauth.get("client_secret"):
                    pub_oauth["client_secret"] = (
                        str(sec_oauth["client_secret"]) if include_secrets else MCP_REDACTED_SENTINEL
                    )
                if pub_oauth:
                    item["oauth"] = pub_oauth
            headers = srv.get("headers") if isinstance(srv.get("headers"), Mapping) else {}
            if headers:
                item["headers"] = (
                    {str(k): str(v) for k, v in headers.items()}
                    if include_secrets
                    else {str(k): MCP_REDACTED_SENTINEL for k in sorted(headers)}
                )
        exported[name] = item
    return {
        "format": MCP_EXPORT_FORMAT,
        "version": MCP_EXPORT_VERSION,
        "redacted": not include_secrets,
        "mcpServers": exported,
    }


def parse_mcp_import(raw_payload: Any) -> Dict[str, Dict[str, Any]]:
    """Parse standard mcpServers JSON, XGent export JSON, or bare server mapping."""
    if isinstance(raw_payload, bytes):
        if len(raw_payload) > MCP_MAX_IMPORT_BYTES:
            raise McpConfigError(f"配置文件不能超过 {MCP_MAX_IMPORT_BYTES // 1024 // 1024} MB。")
        try:
            payload = json.loads(raw_payload.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise McpConfigError(f"JSON 格式无效：{exc}") from exc
    elif isinstance(raw_payload, str):
        if len(raw_payload.encode("utf-8")) > MCP_MAX_IMPORT_BYTES:
            raise McpConfigError(f"配置文件不能超过 {MCP_MAX_IMPORT_BYTES // 1024 // 1024} MB。")
        try:
            payload = json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            raise McpConfigError(f"JSON 格式无效：{exc}") from exc
    elif isinstance(raw_payload, Mapping):
        payload = raw_payload
    else:
        raise McpConfigError("导入内容必须是 JSON 对象。")

    if not isinstance(payload, Mapping):
        raise McpConfigError("导入内容必须是 JSON 对象。")

    servers_raw = None
    if isinstance(payload.get("mcpServers"), Mapping):
        servers_raw = payload["mcpServers"]
    elif isinstance(payload.get("servers"), Mapping):
        servers_raw = payload["servers"]
    elif payload and all(isinstance(v, Mapping) and ("command" in v or "url" in v or "transport" in v or "type" in v) for v in payload.values()):
        servers_raw = payload

    if not isinstance(servers_raw, Mapping) or not servers_raw:
        raise McpConfigError("未找到有效的 mcpServers 配置对象。")
    if len(servers_raw) > MCP_MAX_SERVERS:
        raise McpConfigError(f"一次最多配置 {MCP_MAX_SERVERS} 个 MCP 服务器。")

    parsed: Dict[str, Dict[str, Any]] = {}
    for raw_name, raw_entry in servers_raw.items():
        if not isinstance(raw_entry, Mapping):
            raise McpConfigError(f"服务器 {raw_name} 的配置必须是对象。")
        name = normalize_server_name(raw_name)
        if name in parsed:
            raise McpConfigError(f"导入配置存在重复的服务器名称：{name}")
        # Validate structure now; actual secret merging against existing DB happens on apply.
        normalize_server_entry(name, raw_entry)
        parsed[name] = dict(raw_entry)
    return parsed


def collect_secret_values(servers: Mapping[str, Mapping[str, Any]]) -> List[str]:
    """Collect non-trivial secret values so runtime redaction can mask them in logs."""
    values: List[str] = []
    for srv in servers.values():
        if not isinstance(srv, Mapping):
            continue
        for field in ("env", "headers"):
            mapping = srv.get(field)
            if isinstance(mapping, Mapping):
                for val in mapping.values():
                    text = str(val or "").strip()
                    if len(text) >= 6:
                        values.append(text)
        oauth_sec = srv.get("oauth_secret")
        if isinstance(oauth_sec, Mapping):
            for key in ("access_token", "refresh_token", "client_secret", "registered_client_secret"):
                text = str(oauth_sec.get(key) or "").strip()
                if len(text) >= 6:
                    values.append(text)
    return values


def make_wire_tool_name(server_name: str, tool_name: str, used: Optional[set[str]] = None) -> str:
    """Build a provider-safe unique function name ``mcp__<server>__<tool>`` (<= 64 chars)."""
    s_slug = _SLUG_INVALID_RE.sub("_", str(server_name or "")).strip("_") or "srv"
    t_slug = _SLUG_INVALID_RE.sub("_", str(tool_name or "")).strip("_") or "tool"
    candidate = f"mcp__{s_slug}__{t_slug}"
    digest = hashlib.sha256(f"{server_name}\0{tool_name}".encode("utf-8")).hexdigest()[:8]
    if len(candidate) > 64 or (used is not None and candidate in used):
        prefix_budget = 64 - len("mcp__") - 1 - len(digest)
        s_part = s_slug[: min(len(s_slug), 20)].rstrip("_") or "s"
        t_budget = max(4, prefix_budget - len(s_part) - 2)
        t_part = t_slug[:t_budget].rstrip("_") or "t"
        candidate = f"mcp__{s_part}__{t_part}_{digest}"
        candidate = candidate[:64]
    counter = 1
    base = candidate
    while used is not None and candidate in used:
        suffix = f"_{counter}"
        candidate = base[: 64 - len(suffix)] + suffix
        counter += 1
    if used is not None:
        used.add(candidate)
    return candidate


def sanitize_json_schema(schema: Any) -> Dict[str, Any]:
    """Normalize an MCP tool's inputSchema into a clean Draft 2020-12 object schema."""
    if not isinstance(schema, Mapping):
        return {"type": "object", "properties": {}}
    cleaned = copy.deepcopy(dict(schema))
    defs = {}
    for defs_key in ("$defs", "definitions"):
        if isinstance(cleaned.get(defs_key), Mapping):
            defs.update(cleaned[defs_key])

    def _clean(node: Any, depth: int = 0) -> Any:
        if depth > 16:
            return {"type": "object"}
        if isinstance(node, list):
            return [_clean(item, depth + 1) for item in node]
        if not isinstance(node, dict):
            return node
        if isinstance(node.get("$ref"), str) and defs:
            ref = node["$ref"]
            ref_name = ref.rsplit("/", 1)[-1]
            if ref_name in defs and isinstance(defs[ref_name], dict):
                merged = copy.deepcopy(defs[ref_name])
                for k, v in node.items():
                    if k != "$ref" and k not in merged:
                        merged[k] = v
                return _clean(merged, depth + 1)
        out: Dict[str, Any] = {}
        for key, value in node.items():
            if key in {"$schema", "$id", "$defs", "definitions"}:
                continue
            out[key] = _clean(value, depth + 1)
        return out

    result = _clean(cleaned)
    if not isinstance(result, dict):
        return {"type": "object", "properties": {}}
    if result.get("type") != "object":
        result["type"] = "object"
    if not isinstance(result.get("properties"), dict):
        result["properties"] = {}
    return result


def gemini_schema_subset(value: Any) -> Any:
    """Convert a JSON Schema into the strict subset accepted by Gemini/Vertex functionDeclarations."""
    if isinstance(value, list):
        return [gemini_schema_subset(item) for item in value]
    if not isinstance(value, dict):
        return value
    unsupported = {
        "additionalProperties",
        "$schema",
        "$id",
        "$defs",
        "definitions",
        "$ref",
        "default",
        "examples",
        "title",
        "patternProperties",
        "unevaluatedProperties",
        "propertyNames",
        "dependencies",
        "dependentRequired",
        "dependentSchemas",
        "if",
        "then",
        "else",
        "not",
        "contentEncoding",
        "contentMediaType",
        "readOnly",
        "writeOnly",
        "deprecated",
    }
    out: Dict[str, Any] = {}
    for key, item in value.items():
        if key in unsupported:
            continue
        if key == "const":
            out["enum"] = [item]
            continue
        if key == "type" and isinstance(item, list):
            non_null = [t for t in item if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            if "null" in item:
                out["nullable"] = True
            continue
        if key in {"anyOf", "oneOf"} and isinstance(item, list):
            # Gemini supports nullable on simple types; simplify [T, null] unions.
            non_null = [branch for branch in item if not (isinstance(branch, dict) and branch.get("type") == "null")]
            has_null = len(non_null) < len(item)
            if len(non_null) == 1 and isinstance(non_null[0], dict):
                merged = gemini_schema_subset(non_null[0])
                if isinstance(merged, dict):
                    if has_null:
                        merged["nullable"] = True
                    out.update(merged)
                    continue
            out[key] = [gemini_schema_subset(branch) for branch in non_null] if non_null else [{"type": "string"}]
            continue
        out[key] = gemini_schema_subset(item)
    # Gemini requires items on array schemas.
    if out.get("type") == "array" and "items" not in out:
        out["items"] = {"type": "string"}
    # Gemini rejects empty required lists on some versions; drop if empty.
    if "required" in out and (not isinstance(out["required"], list) or not out["required"]):
        out.pop("required", None)
    return out


def format_schema_brief(schema: Mapping[str, Any], *, max_chars: int = 240) -> str:
    """Summarize tool parameters compactly for fence-mode prompts and CLI/Telegram menus."""
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(props, Mapping) or not props:
        return "(无参数)"
    required = set(schema.get("required") or []) if isinstance(schema.get("required"), list) else set()
    parts: List[str] = []
    for key, spec in props.items():
        t = ""
        if isinstance(spec, Mapping):
            raw_t = spec.get("type")
            if isinstance(raw_t, list):
                t = "|".join(str(x) for x in raw_t)
            elif raw_t:
                t = str(raw_t)
        mark = "*" if key in required else ""
        parts.append(f"{key}{mark}:{t}" if t else f"{key}{mark}")
    summary = ", ".join(parts)
    return summary if len(summary) <= max_chars else summary[: max_chars - 1] + "…"
