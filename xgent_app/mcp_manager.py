"""Application-scoped MCP server lifecycle, config storage, and tool registry."""
from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from .mcp_client import (
    McpCancelledError,
    McpClientSession,
    McpError,
    McpTimeoutError,
    McpTransportClosedError,
    McpUnauthorizedError,
    create_transport,
)
from .mcp_config import (
    MCP_CONFIG_KEY,
    MCP_DEFAULT_TIMEOUT,
    MCP_MAX_SERVERS,
    MCP_SECRET_KEY,
    McpConfigError,
    collect_secret_values,
    export_mcp_config,
    format_schema_brief,
    make_wire_tool_name,
    merge_server_runtime,
    normalize_server_entry,
    parse_mcp_import,
    redact_server_for_view,
)
from .mcp_oauth import (
    OAUTH_FLOW_TTL_SECONDS,
    OAUTH_REFRESH_LEEWAY_SECONDS,
    McpOAuthError,
    PendingOAuthFlow,
    build_authorize_url,
    discover_oauth_metadata,
    exchange_authorization_code,
    generate_pkce,
    get_connector_template,
    get_oauth_flow_store,
    refresh_access_token,
    register_dynamic_client,
)

logger = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT_CAP = 15.0


def _server_fingerprint(server: Mapping[str, Any]) -> str:
    oauth_sec = server.get("oauth_secret") if isinstance(server.get("oauth_secret"), Mapping) else {}
    access_token = str(oauth_sec.get("access_token") or "")
    token_digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()[:16] if access_token else ""
    payload = {
        "transport": server.get("transport"),
        "command": server.get("command"),
        "args": server.get("args"),
        "cwd": server.get("cwd"),
        "url": server.get("url"),
        "auth_mode": server.get("auth_mode") or "none",
        "oauth": server.get("oauth") or {},
        "oauth_token_digest": token_digest,
        "env": server.get("env"),
        "headers": server.get("headers"),
        "timeout": server.get("timeout"),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class _ServerRuntime:
    session: Optional[McpClientSession] = None
    fingerprint: str = ""
    status: str = "idle"  # disabled | idle | auth_required | connecting | connected | error
    last_error: Optional[str] = None
    last_refreshed_at: Optional[float] = None
    server_info: Dict[str, Any] = field(default_factory=dict)
    protocol_version: str = ""
    tools: List[Dict[str, Any]] = field(default_factory=list)
    tools_dirty: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class McpTurnSnapshot:
    """Turn-pinned immutable MCP tool catalog (matches ToolSession pinning)."""

    tools_by_wire: Dict[str, Dict[str, Any]]
    tools_by_pair: Dict[Tuple[str, str], Dict[str, Any]]
    servers_summary: List[Dict[str, Any]]

    def has_enabled_servers(self) -> bool:
        return bool(self.servers_summary)

    def resolve(self, target: str) -> Optional[Dict[str, Any]]:
        """Resolve either ``mcp__server__tool`` wire name or ``server/tool``."""
        text = str(target or "").strip()
        if not text:
            return None
        if text in self.tools_by_wire:
            return self.tools_by_wire[text]
        if "/" in text:
            server, tool = text.split("/", 1)
            return self.tools_by_pair.get((server.strip(), tool.strip()))
        return None


class McpManager:
    """Coordinates MCP configuration persistence, live sessions, and tool dispatch."""

    def __init__(
        self,
        *,
        db_provider: Optional[Callable[[], Awaitable[Any]]] = None,
        secret_registrar: Optional[Callable[[str], None]] = None,
        error_redactor: Optional[Callable[[str], str]] = None,
        transport_factory: Optional[Callable[..., Any]] = None,
        oauth_http_client: Optional[Any] = None,
    ):
        self._db_provider = db_provider
        self._secret_registrar = secret_registrar
        self._error_redactor = error_redactor
        self._transport_factory = transport_factory or create_transport
        self._oauth_http_client = oauth_http_client
        self._runtimes: Dict[str, _ServerRuntime] = {}
        self._config_lock = asyncio.Lock()
        self._last_servers: Dict[str, Dict[str, Any]] = {}

    def configure_hooks(
        self,
        *,
        db_provider: Optional[Callable[[], Awaitable[Any]]] = None,
        secret_registrar: Optional[Callable[[str], None]] = None,
        error_redactor: Optional[Callable[[str], str]] = None,
    ) -> None:
        if db_provider is not None:
            self._db_provider = db_provider
        if secret_registrar is not None:
            self._secret_registrar = secret_registrar
        if error_redactor is not None:
            self._error_redactor = error_redactor

    def _redact(self, text: str) -> str:
        raw = str(text or "")
        if callable(self._error_redactor):
            try:
                return str(self._error_redactor(raw))
            except Exception:
                pass
        return raw

    def _register_secrets(self, servers: Mapping[str, Mapping[str, Any]]) -> None:
        if not callable(self._secret_registrar):
            return
        for value in collect_secret_values(servers):
            try:
                self._secret_registrar(value)
            except Exception:
                pass

    async def _get_db(self, db: Any = None) -> Any:
        if db is not None:
            return db
        if callable(self._db_provider):
            return await self._db_provider()
        raise McpError("MCP 数据库提供者未初始化。")

    async def _read_raw_store(self, db: Any = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        conn_db = await self._get_db(db)
        getter = getattr(conn_db, "get_config_fresh", None) or conn_db.get_config
        public_raw = await getter(MCP_CONFIG_KEY, {})
        secret_raw = await getter(MCP_SECRET_KEY, {})
        public_map = dict(public_raw) if isinstance(public_raw, Mapping) else {}
        secret_map = dict(secret_raw) if isinstance(secret_raw, Mapping) else {}
        return public_map, secret_map

    async def _write_raw_store(
        self,
        public_map: Mapping[str, Any],
        secret_map: Mapping[str, Any],
        db: Any = None,
    ) -> None:
        conn_db = await self._get_db(db)
        await conn_db.set_config(MCP_CONFIG_KEY, dict(public_map))
        await conn_db.set_config(MCP_SECRET_KEY, dict(secret_map))

    def _runtime_for(self, name: str) -> _ServerRuntime:
        rt = self._runtimes.get(name)
        if rt is None:
            rt = _ServerRuntime()
            self._runtimes[name] = rt
        return rt

    async def _close_runtime(self, rt: _ServerRuntime, *, keep_tools: bool = False) -> None:
        session = rt.session
        rt.session = None
        if session is not None:
            with contextlib.suppress(Exception):
                await session.close()
        if not keep_tools:
            rt.tools = []
            rt.tools_dirty = False
            rt.server_info = {}
            rt.protocol_version = ""

    async def load_servers(self, db: Any = None) -> Dict[str, Dict[str, Any]]:
        public_map, secret_map = await self._read_raw_store(db)
        servers = merge_server_runtime(public_map, secret_map)
        self._register_secrets(servers)
        self._last_servers = servers

        # Tear down sessions for deleted, disabled, or connection-modified servers.
        stale_names = [name for name in list(self._runtimes) if name not in servers]
        for name in stale_names:
            rt = self._runtimes.pop(name, None)
            if rt is not None:
                async with rt.lock:
                    await self._close_runtime(rt)

        for name, cfg in servers.items():
            rt = self._runtime_for(name)
            fp = _server_fingerprint(cfg)
            if not cfg.get("enabled", True):
                async with rt.lock:
                    await self._close_runtime(rt, keep_tools=True)
                    rt.status = "disabled"
                    rt.fingerprint = fp
            elif rt.fingerprint and rt.fingerprint != fp:
                async with rt.lock:
                    await self._close_runtime(rt)
                    rt.status = (
                        "auth_required"
                        if cfg.get("auth_mode") == "oauth" and not (cfg.get("oauth_secret") or {}).get("access_token")
                        else "idle"
                    )
                    rt.last_error = None
                    rt.fingerprint = fp
            else:
                rt.fingerprint = fp
                if rt.status == "disabled":
                    rt.status = (
                        "auth_required"
                        if cfg.get("auth_mode") == "oauth" and not (cfg.get("oauth_secret") or {}).get("access_token")
                        else "idle"
                    )
                elif (
                    rt.status == "idle"
                    and cfg.get("auth_mode") == "oauth"
                    and not (cfg.get("oauth_secret") or {}).get("access_token")
                ):
                    rt.status = "auth_required"
        return servers

    def _compute_wire_names(self, servers: Mapping[str, Mapping[str, Any]]) -> Dict[Tuple[str, str], str]:
        used: set[str] = set()
        mapping: Dict[Tuple[str, str], str] = {}
        for server_name in sorted(servers):
            rt = self._runtimes.get(server_name)
            if rt is None:
                continue
            for tool in rt.tools:
                tname = str(tool.get("name") or "")
                if not tname:
                    continue
                mapping[(server_name, tname)] = make_wire_tool_name(server_name, tname, used)
        return mapping

    def _build_server_view(
        self,
        name: str,
        cfg: Mapping[str, Any],
        wire_map: Mapping[Tuple[str, str], str],
    ) -> Dict[str, Any]:
        rt = self._runtime_for(name)
        view = redact_server_for_view(cfg)
        disabled_set = set(cfg.get("disabled_tools") or [])
        connected = bool(rt.session and rt.session.is_connected)
        status = "disabled" if not cfg.get("enabled", True) else ("connected" if connected else rt.status)
        if status == "connected" and not connected:
            status = "idle"
        tools_view: List[Dict[str, Any]] = []
        for tool in rt.tools:
            tname = str(tool.get("name") or "")
            enabled_tool = tname not in disabled_set
            schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
            tools_view.append({
                "name": tname,
                "wire_name": wire_map.get((name, tname), make_wire_tool_name(name, tname)),
                "description": str(tool.get("description") or ""),
                "inputSchema": schema,
                "params_brief": format_schema_brief(schema),
                "enabled": enabled_tool,
            })
        view.update({
            "status": status,
            "connected": connected,
            "last_error": rt.last_error,
            "last_refreshed_at": rt.last_refreshed_at,
            "server_info": dict(rt.server_info),
            "protocol_version": rt.protocol_version,
            "tools": tools_view,
            "tool_count": len(tools_view),
            "enabled_tool_count": sum(1 for item in tools_view if item["enabled"]) if cfg.get("enabled", True) else 0,
        })
        return view

    async def list_status(self, db: Any = None) -> Dict[str, Any]:
        servers = await self.load_servers(db)
        wire_map = self._compute_wire_names(servers)
        items = [self._build_server_view(name, servers[name], wire_map) for name in sorted(servers)]
        return {
            "items": items,
            "summary": {
                "configured": len(items),
                "enabled": sum(1 for item in items if item["enabled"]),
                "connected": sum(1 for item in items if item["connected"]),
                "total_tools": sum(item["tool_count"] for item in items),
                "enabled_tools": sum(item["enabled_tool_count"] for item in items),
            },
        }

    async def save_server(self, payload: Mapping[str, Any], db: Any = None) -> Dict[str, Any]:
        async with self._config_lock:
            public_map, secret_map = await self._read_raw_store(db)
            create = bool(payload.get("create", False))
            original_name = str(payload.get("original_name") or "").strip() or None
            raw_name = payload.get("name")

            if not create and original_name and original_name not in public_map:
                raise McpConfigError(f"MCP 服务器不存在：{original_name}")

            existing_pub = public_map.get(original_name) if original_name else None
            existing_sec = secret_map.get(original_name) if original_name else None
            if existing_pub is None and not create and isinstance(raw_name, str) and raw_name.strip() in public_map:
                original_name = raw_name.strip()
                existing_pub = public_map.get(original_name)
                existing_sec = secret_map.get(original_name)

            name, public_entry, secret_entry = normalize_server_entry(
                raw_name,
                payload,
                existing_config=existing_pub,
                existing_secrets=existing_sec,
            )

            if create and name in public_map:
                raise McpConfigError(f"已存在同名 MCP 服务器：{name}")
            if not create and original_name and name != original_name and name in public_map:
                raise McpConfigError(f"目标名称已存在：{name}")
            if name not in public_map and len(public_map) >= MCP_MAX_SERVERS:
                raise McpConfigError(f"最多配置 {MCP_MAX_SERVERS} 个 MCP 服务器。")

            if original_name and original_name != name:
                public_map.pop(original_name, None)
                secret_map.pop(original_name, None)
            public_map[name] = public_entry
            if secret_entry["env"] or secret_entry["headers"] or secret_entry.get("oauth"):
                secret_map[name] = secret_entry
            else:
                secret_map.pop(name, None)

            await self._write_raw_store(public_map, secret_map, db)

        servers = await self.load_servers(db)
        wire_map = self._compute_wire_names(servers)
        return {"ok": True, "server": self._build_server_view(name, servers[name], wire_map)}

    async def delete_server(self, name: str, db: Any = None) -> Dict[str, Any]:
        target = str(name or "").strip()
        async with self._config_lock:
            public_map, secret_map = await self._read_raw_store(db)
            if target not in public_map:
                raise McpConfigError(f"MCP 服务器不存在：{target}")
            public_map.pop(target, None)
            secret_map.pop(target, None)
            await self._write_raw_store(public_map, secret_map, db)
        await self.load_servers(db)
        return {"ok": True, "deleted": target}

    async def set_server_enabled(self, name: str, enabled: bool, db: Any = None) -> Dict[str, Any]:
        target = str(name or "").strip()
        async with self._config_lock:
            public_map, secret_map = await self._read_raw_store(db)
            if target not in public_map:
                raise McpConfigError(f"MCP 服务器不存在：{target}")
            entry = dict(public_map[target])
            entry["enabled"] = bool(enabled)
            public_map[target] = entry
            await self._write_raw_store(public_map, secret_map, db)
        servers = await self.load_servers(db)
        wire_map = self._compute_wire_names(servers)
        return {"ok": True, "server": self._build_server_view(target, servers[target], wire_map)}

    async def set_tool_enabled(
        self,
        server_name: str,
        tool_name: str,
        enabled: bool,
        db: Any = None,
    ) -> Dict[str, Any]:
        target = str(server_name or "").strip()
        tname = str(tool_name or "").strip()
        if not tname:
            raise McpConfigError("缺少工具名称。")
        async with self._config_lock:
            public_map, secret_map = await self._read_raw_store(db)
            if target not in public_map:
                raise McpConfigError(f"MCP 服务器不存在：{target}")
            entry = dict(public_map[target])
            disabled = list(entry.get("disabled_tools") or [])
            if enabled:
                disabled = [item for item in disabled if item != tname]
            elif tname not in disabled:
                disabled.append(tname)
            entry["disabled_tools"] = disabled
            public_map[target] = entry
            await self._write_raw_store(public_map, secret_map, db)
        servers = await self.load_servers(db)
        wire_map = self._compute_wire_names(servers)
        return {"ok": True, "server": self._build_server_view(target, servers[target], wire_map)}

    async def set_all_tools_enabled(
        self,
        server_name: str,
        enabled: bool,
        db: Any = None,
    ) -> Dict[str, Any]:
        target = str(server_name or "").strip()
        async with self._config_lock:
            public_map, secret_map = await self._read_raw_store(db)
            if target not in public_map:
                raise McpConfigError(f"MCP 服务器不存在：{target}")
            entry = dict(public_map[target])
            if enabled:
                entry["disabled_tools"] = []
            else:
                rt = self._runtime_for(target)
                all_names = [str(t.get("name") or "") for t in rt.tools if t.get("name")]
                existing_disabled = list(entry.get("disabled_tools") or [])
                merged = list(dict.fromkeys([*existing_disabled, *all_names]))
                entry["disabled_tools"] = merged
            public_map[target] = entry
            await self._write_raw_store(public_map, secret_map, db)
        servers = await self.load_servers(db)
        wire_map = self._compute_wire_names(servers)
        return {"ok": True, "server": self._build_server_view(target, servers[target], wire_map)}

    async def import_servers(
        self,
        raw_payload: Any,
        *,
        mode: str = "merge",
        db: Any = None,
    ) -> Dict[str, Any]:
        if mode not in {"merge", "replace"}:
            raise McpConfigError("导入模式必须是 merge 或 replace。")
        parsed = parse_mcp_import(raw_payload)
        async with self._config_lock:
            public_map, secret_map = await self._read_raw_store(db)
            existing_names = set(public_map.keys())
            new_public = {} if mode == "replace" else dict(public_map)
            new_secret = {} if mode == "replace" else dict(secret_map)

            added = 0
            overwritten = 0
            for name, raw_entry in parsed.items():
                was_existing = name in existing_names
                # On merge (or replace with redacted values), preserve existing secrets for redacted sentinels.
                prev_pub = public_map.get(name) if mode == "merge" else None
                prev_sec = secret_map.get(name)
                norm_name, pub_entry, sec_entry = normalize_server_entry(
                    name,
                    raw_entry,
                    existing_config=prev_pub,
                    existing_secrets=prev_sec,
                )
                new_public[norm_name] = pub_entry
                if sec_entry["env"] or sec_entry["headers"] or sec_entry.get("oauth"):
                    new_secret[norm_name] = sec_entry
                else:
                    new_secret.pop(norm_name, None)
                if was_existing:
                    overwritten += 1
                else:
                    added += 1

            if len(new_public) > MCP_MAX_SERVERS:
                raise McpConfigError(f"导入后 MCP 服务器总数超过上限（{MCP_MAX_SERVERS}）。")
            removed = len(existing_names - set(new_public.keys()))
            await self._write_raw_store(new_public, new_secret, db)

        await self.load_servers(db)
        return {
            "ok": True,
            "count": len(parsed),
            "added": added,
            "overwritten": overwritten,
            "removed": removed,
        }

    async def export_servers(self, *, include_secrets: bool = False, db: Any = None) -> Dict[str, Any]:
        servers = await self.load_servers(db)
        return export_mcp_config(servers, include_secrets=include_secrets)

    async def install_catalog_connector(
        self,
        connector_id: str,
        *,
        name: Optional[str] = None,
        db: Any = None,
    ) -> Dict[str, Any]:
        tpl = get_connector_template(connector_id)
        if tpl is None:
            raise McpConfigError(f"未找到对应的 MCP 快捷连接器：{connector_id}")
        servers = await self.load_servers(db)
        norm_url = tpl["url"].rstrip("/").lower()
        existing_name = None
        if tpl["name"] in servers:
            existing_name = tpl["name"]
        else:
            for sname, cfg in servers.items():
                if str(cfg.get("url") or "").strip().rstrip("/").lower() == norm_url:
                    existing_name = sname
                    break
        if existing_name is not None:
            wire_map = self._compute_wire_names(servers)
            return {
                "ok": True,
                "already_installed": True,
                "connector": tpl,
                "server": self._build_server_view(existing_name, servers[existing_name], wire_map),
            }
        target_name = str(name or tpl["name"]).strip()
        payload = {
            "create": True,
            "name": target_name,
            "transport": tpl["transport"],
            "url": tpl["url"],
            "auth_mode": tpl["auth_mode"],
            "enabled": True,
            "timeout": MCP_DEFAULT_TIMEOUT,
        }
        res = await self.save_server(payload, db=db)
        return {
            "ok": True,
            "already_installed": False,
            "connector": tpl,
            "server": res["server"],
        }

    async def _persist_oauth_secret_patch(
        self,
        name: str,
        updates: Mapping[str, Any],
        *,
        remove_keys: Tuple[str, ...] = (),
        ensure_oauth_mode: bool = False,
        db: Any = None,
    ) -> None:
        async with self._config_lock:
            public_map, secret_map = await self._read_raw_store(db)
            if name not in public_map:
                raise McpOAuthError(f"MCP 服务器不存在或已被删除：{name}")
            if ensure_oauth_mode:
                pub_entry = dict(public_map[name])
                pub_entry["auth_mode"] = "oauth"
                pub_entry["enabled"] = True
                public_map[name] = pub_entry
            sec_entry = dict(secret_map.get(name) or {})
            sec_entry.setdefault("env", {})
            sec_entry.setdefault("headers", {})
            oauth_sec = dict(sec_entry.get("oauth") or {})
            for key in remove_keys:
                oauth_sec.pop(key, None)
            for key, val in updates.items():
                if val is None or val == "":
                    oauth_sec.pop(key, None)
                else:
                    oauth_sec[key] = val
            if oauth_sec:
                sec_entry["oauth"] = oauth_sec
            else:
                sec_entry.pop("oauth", None)
            if sec_entry.get("env") or sec_entry.get("headers") or sec_entry.get("oauth"):
                secret_map[name] = sec_entry
            else:
                secret_map.pop(name, None)
            await self._write_raw_store(public_map, secret_map, db)

    async def _ensure_oauth_headers(
        self,
        name: str,
        cfg: Mapping[str, Any],
        *,
        db: Any = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        if cfg.get("transport") not in {"streamable_http", "sse"} or cfg.get("auth_mode") != "oauth":
            return dict(cfg)

        pub_oauth = cfg.get("oauth") if isinstance(cfg.get("oauth"), Mapping) else {}
        oauth_sec = dict(cfg.get("oauth_secret") or {}) if isinstance(cfg.get("oauth_secret"), Mapping) else {}
        access_token = str(oauth_sec.get("access_token") or "").strip()
        refresh_token = str(oauth_sec.get("refresh_token") or "").strip()
        expires_at = oauth_sec.get("expires_at")
        token_type = str(oauth_sec.get("token_type") or "Bearer").strip() or "Bearer"

        if not access_token and not refresh_token:
            raise McpUnauthorizedError(f"MCP 服务器「{name}」尚未登录，请先点击「登录」。")

        expiring = isinstance(expires_at, (int, float)) and expires_at <= time.time() + OAUTH_REFRESH_LEEWAY_SECONDS
        if force_refresh or not access_token or expiring:
            token_endpoint = str(pub_oauth.get("token_url") or oauth_sec.get("token_endpoint") or "").strip()
            manual_cid = str(pub_oauth.get("client_id") or "").strip()
            if manual_cid:
                client_id = manual_cid
                client_secret = str(oauth_sec.get("client_secret") or "").strip()
                auth_method = str(
                    oauth_sec.get("token_endpoint_auth_method")
                    or ("client_secret_post" if client_secret else "none")
                )
            else:
                client_id = str(oauth_sec.get("registered_client_id") or "").strip()
                client_secret = str(oauth_sec.get("registered_client_secret") or "").strip()
                auth_method = str(
                    oauth_sec.get("token_endpoint_auth_method")
                    or oauth_sec.get("registered_token_auth_method")
                    or ("client_secret_post" if client_secret else "none")
                )
            resource = str(pub_oauth.get("resource") or oauth_sec.get("resource") or "").strip()
            if not (refresh_token and token_endpoint and client_id):
                raise McpUnauthorizedError(f"MCP 服务器「{name}」登录已过期，请点击「重新登录」。")
            try:
                refreshed = await refresh_access_token(
                    token_endpoint=token_endpoint,
                    refresh_token=refresh_token,
                    client_id=client_id,
                    client_secret=client_secret,
                    auth_method=auth_method,
                    resource=resource,
                    client=self._oauth_http_client,
                )
            except McpOAuthError as exc:
                raise McpUnauthorizedError(f"OAuth 自动续期失败，请重新登录授权：{exc}") from None
            patch = {
                "access_token": refreshed["access_token"],
                "refresh_token": refreshed["refresh_token"],
                "token_type": refreshed["token_type"],
                "expires_at": refreshed["expires_at"],
                "authorized_at": refreshed["authorized_at"],
            }
            if refreshed.get("scope"):
                patch["scope"] = refreshed["scope"]
            await self._persist_oauth_secret_patch(name, patch, db=db)
            oauth_sec.update({k: v for k, v in patch.items() if v is not None})
            access_token = refreshed["access_token"]
            token_type = refreshed["token_type"]
            self._register_secrets({name: {"oauth_secret": oauth_sec}})

        hydrated = dict(cfg)
        hydrated["oauth_secret"] = oauth_sec
        headers = dict(cfg.get("headers") or {})
        headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        headers["Authorization"] = f"{token_type} {access_token}"
        hydrated["headers"] = headers
        return hydrated

    @staticmethod
    def _allocate_unique_server_name(base_name: str, existing_names: Mapping[str, Any]) -> str:
        if base_name not in existing_names:
            return base_name
        idx = 2
        while f"{base_name}-{idx}" in existing_names:
            idx += 1
        return f"{base_name}-{idx}"

    @staticmethod
    def _find_cached_dcr(
        servers: Mapping[str, Mapping[str, Any]],
        *,
        issuer: str,
        redirect_uri: str,
    ) -> Optional[Tuple[str, str, str]]:
        for cfg in servers.values():
            sec_oauth = cfg.get("oauth_secret") if isinstance(cfg.get("oauth_secret"), Mapping) else {}
            if (
                sec_oauth.get("registered_client_id")
                and sec_oauth.get("registered_issuer") == issuer
                and sec_oauth.get("registered_redirect_uri") == redirect_uri
            ):
                cid = str(sec_oauth["registered_client_id"])
                csec = str(sec_oauth.get("registered_client_secret") or "")
                method = str(
                    sec_oauth.get("registered_token_auth_method")
                    or ("client_secret_post" if csec else "none")
                )
                return cid, csec, method
        return None

    async def start_catalog_oauth(
        self,
        connector_id: str,
        redirect_uri: str,
        *,
        name: Optional[str] = None,
        db: Any = None,
    ) -> Dict[str, Any]:
        """Start OAuth login for a catalog connector WITHOUT saving a half-baked server before login succeeds."""
        tpl = get_connector_template(connector_id)
        if tpl is None:
            raise McpConfigError(f"未找到对应的 MCP 快捷连接器：{connector_id}")
        if tpl.get("auth_mode") != "oauth":
            raise McpConfigError(f"连接器「{tpl['title']}」无需登录，直接点击「一键添加」即可。")

        servers = await self.load_servers(db)
        if len(servers) >= MCP_MAX_SERVERS:
            raise McpConfigError(f"最多配置 {MCP_MAX_SERVERS} 个 MCP 服务器。")
        desired = str(name or "").strip() or tpl["name"]
        target_name = self._allocate_unique_server_name(desired, servers)

        meta = await discover_oauth_metadata(tpl["url"], client=self._oauth_http_client)
        supported_methods = list(meta.get("token_endpoint_auth_methods_supported") or [])
        cached = self._find_cached_dcr(servers, issuer=meta["issuer"], redirect_uri=redirect_uri)
        if cached is not None:
            client_id, client_secret, auth_method = cached
        elif meta.get("registration_endpoint"):
            reg = await register_dynamic_client(
                meta["registration_endpoint"],
                redirect_uri,
                auth_methods_supported=supported_methods,
                client=self._oauth_http_client,
            )
            client_id = reg["client_id"]
            client_secret = reg["client_secret"]
            auth_method = reg["token_endpoint_auth_method"]
        else:
            raise McpOAuthError(
                "该服务暂未开放自动注册登录。请点击右上角「添加 MCP 服务器」，"
                "选择「浏览器登录」并展开「自定义应用凭据」填写 Client ID / Client Secret 后登录。"
            )

        code_verifier, code_challenge = generate_pkce()
        state = secrets.token_urlsafe(32)
        scope_str = " ".join(meta.get("scopes") or [])
        now = time.time()
        flow = PendingOAuthFlow(
            state=state,
            server_name=target_name,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint=meta["token_endpoint"],
            token_endpoint_auth_method=auth_method,
            authorization_endpoint=meta["authorization_endpoint"],
            issuer=meta["issuer"],
            resource=str(meta.get("resource") or ""),
            scope=scope_str,
            created_at=now,
            expires_at=now + OAUTH_FLOW_TTL_SECONDS,
            create_server={
                "base_name": desired,
                "transport": tpl["transport"],
                "url": tpl["url"],
                "auth_mode": "oauth",
                "enabled": True,
                "timeout": MCP_DEFAULT_TIMEOUT,
            },
            dcr_secret={
                "registered_client_id": client_id,
                "registered_client_secret": client_secret,
                "registered_token_auth_method": auth_method,
                "registered_issuer": meta["issuer"],
                "registered_redirect_uri": redirect_uri,
            },
        )
        get_oauth_flow_store().put(flow)
        authorize_url = build_authorize_url(
            meta["authorization_endpoint"],
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            scope=scope_str,
            resource=flow.resource,
        )
        return {
            "ok": True,
            "server": target_name,
            "pending_create": True,
            "authorize_url": authorize_url,
            "redirect_uri": redirect_uri,
            "issuer": meta["issuer"],
        }

    async def start_oauth(
        self,
        name: str,
        redirect_uri: str,
        *,
        db: Any = None,
    ) -> Dict[str, Any]:
        target = str(name or "").strip()
        servers = await self.load_servers(db)
        if target not in servers:
            raise McpConfigError(f"MCP 服务器不存在：{target}")
        cfg = servers[target]
        if cfg.get("transport") not in {"streamable_http", "sse"}:
            raise McpConfigError("仅远程 HTTP / SSE 类型的 MCP 服务器支持浏览器登录。")

        pub_oauth = cfg.get("oauth") if isinstance(cfg.get("oauth"), Mapping) else {}
        sec_oauth = dict(cfg.get("oauth_secret") or {}) if isinstance(cfg.get("oauth_secret"), Mapping) else {}

        meta = await discover_oauth_metadata(
            cfg["url"],
            manual_oauth=pub_oauth,
            client=self._oauth_http_client,
        )
        supported_methods = list(meta.get("token_endpoint_auth_methods_supported") or [])

        manual_cid = str(pub_oauth.get("client_id") or "").strip()
        if manual_cid:
            client_id = manual_cid
            client_secret = str(sec_oauth.get("client_secret") or "").strip()
            if client_secret:
                if not supported_methods or "client_secret_post" in supported_methods:
                    auth_method = "client_secret_post"
                elif "client_secret_basic" in supported_methods:
                    auth_method = "client_secret_basic"
                else:
                    auth_method = supported_methods[0]
            else:
                auth_method = "none"
        elif (
            sec_oauth.get("registered_client_id")
            and sec_oauth.get("registered_issuer") == meta["issuer"]
            and sec_oauth.get("registered_redirect_uri") == redirect_uri
        ):
            client_id = str(sec_oauth["registered_client_id"])
            client_secret = str(sec_oauth.get("registered_client_secret") or "")
            auth_method = str(
                sec_oauth.get("registered_token_auth_method")
                or ("client_secret_post" if client_secret else "none")
            )
        elif meta.get("registration_endpoint"):
            reg = await register_dynamic_client(
                meta["registration_endpoint"],
                redirect_uri,
                auth_methods_supported=supported_methods,
                client=self._oauth_http_client,
            )
            client_id = reg["client_id"]
            client_secret = reg["client_secret"]
            auth_method = reg["token_endpoint_auth_method"]
            await self._persist_oauth_secret_patch(
                target,
                {
                    "registered_client_id": client_id,
                    "registered_client_secret": client_secret,
                    "registered_token_auth_method": auth_method,
                    "registered_issuer": meta["issuer"],
                    "registered_redirect_uri": redirect_uri,
                },
                ensure_oauth_mode=True,
                db=db,
            )
        else:
            raise McpOAuthError(
                "该服务暂未开放自动注册登录。请在编辑表单中展开「自定义应用凭据」，"
                "把回调地址填入该服务开发者后台，并填入 Client ID / Client Secret 后重试。"
            )

        if cfg.get("auth_mode") != "oauth":
            await self._persist_oauth_secret_patch(target, {}, ensure_oauth_mode=True, db=db)

        code_verifier, code_challenge = generate_pkce()
        state = secrets.token_urlsafe(32)
        scope_str = " ".join(meta.get("scopes") or [])
        now = time.time()
        flow = PendingOAuthFlow(
            state=state,
            server_name=target,
            code_verifier=code_verifier,
            redirect_uri=redirect_uri,
            client_id=client_id,
            client_secret=client_secret,
            token_endpoint=meta["token_endpoint"],
            token_endpoint_auth_method=auth_method,
            authorization_endpoint=meta["authorization_endpoint"],
            issuer=meta["issuer"],
            resource=str(meta.get("resource") or ""),
            scope=scope_str,
            created_at=now,
            expires_at=now + OAUTH_FLOW_TTL_SECONDS,
        )
        get_oauth_flow_store().put(flow)
        authorize_url = build_authorize_url(
            meta["authorization_endpoint"],
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            scope=scope_str,
            resource=flow.resource,
        )
        return {
            "ok": True,
            "server": target,
            "authorize_url": authorize_url,
            "redirect_uri": redirect_uri,
            "issuer": meta["issuer"],
        }

    async def complete_oauth_callback(
        self,
        params: Mapping[str, Any],
        *,
        db: Any = None,
    ) -> Dict[str, Any]:
        state = str(params.get("state") or "").strip()
        flow = get_oauth_flow_store().pop(state)
        if flow is None:
            raise McpOAuthError("登录状态无效或已过期，请返回 XGent 重新点击「登录」。")
        err_code = str(params.get("error") or "").strip()
        if err_code:
            err_desc = str(params.get("error_description") or "").strip()
            detail = f"：{err_desc}" if err_desc else ""
            raise McpOAuthError(f"授权未通过（{err_code}）{detail}。")
        code = str(params.get("code") or "").strip()
        if not code:
            raise McpOAuthError("登录回调缺少授权码 code。")

        token_bundle = await exchange_authorization_code(flow, code, client=self._oauth_http_client)
        token_patch: Dict[str, Any] = {
            "access_token": token_bundle["access_token"],
            "refresh_token": token_bundle["refresh_token"],
            "token_type": token_bundle["token_type"],
            "expires_at": token_bundle["expires_at"],
            "authorized_at": token_bundle["authorized_at"],
            "scope": token_bundle.get("scope") or flow.scope,
            "token_endpoint": flow.token_endpoint,
            "token_endpoint_auth_method": flow.token_endpoint_auth_method,
            "issuer": flow.issuer,
            "resource": flow.resource,
        }
        if flow.dcr_secret:
            for k, v in flow.dcr_secret.items():
                if v is not None and v != "":
                    token_patch[k] = v

        target_name = flow.server_name
        if flow.create_server is not None:
            # Deferred creation from Quick Connector Catalog: only persisted AFTER login succeeds!
            async with self._config_lock:
                public_map, secret_map = await self._read_raw_store(db)
                if len(public_map) >= MCP_MAX_SERVERS:
                    raise McpOAuthError(f"已达到 MCP 服务器数量上限（{MCP_MAX_SERVERS}）。")
                base = str(flow.create_server.get("base_name") or target_name)
                if target_name in public_map:
                    target_name = self._allocate_unique_server_name(base, public_map)
                norm_name, pub_entry, sec_entry = normalize_server_entry(
                    target_name,
                    flow.create_server,
                )
                target_name = norm_name
                oauth_sec = dict(sec_entry.get("oauth") or {})
                for k, v in token_patch.items():
                    if v is not None and v != "":
                        oauth_sec[k] = v
                sec_entry["oauth"] = oauth_sec
                public_map[target_name] = pub_entry
                secret_map[target_name] = sec_entry
                await self._write_raw_store(public_map, secret_map, db)
        else:
            await self._persist_oauth_secret_patch(
                target_name,
                token_patch,
                ensure_oauth_mode=True,
                db=db,
            )

        await self.load_servers(db)
        refresh_res = await self.refresh_server(target_name, db=db)
        srv_view = refresh_res.get("server") or {}
        return {
            "ok": True,
            "server": target_name,
            "connected": bool(refresh_res.get("ok")),
            "tool_count": srv_view.get("tool_count") if refresh_res.get("ok") else None,
            "connect_error": refresh_res.get("error"),
        }

    async def logout_oauth(self, name: str, *, db: Any = None) -> Dict[str, Any]:
        target = str(name or "").strip()
        servers = await self.load_servers(db)
        if target not in servers:
            raise McpConfigError(f"MCP 服务器不存在：{target}")
        await self._persist_oauth_secret_patch(
            target,
            {},
            remove_keys=("access_token", "refresh_token", "token_type", "expires_at", "authorized_at", "scope"),
            db=db,
        )
        rt = self._runtime_for(target)
        async with rt.lock:
            await self._close_runtime(rt)
            rt.status = "auth_required" if servers[target].get("auth_mode") == "oauth" else "idle"
            rt.last_error = None
        servers = await self.load_servers(db)
        wire_map = self._compute_wire_names(servers)
        return {"ok": True, "server": self._build_server_view(target, servers[target], wire_map)}

    async def _connect_and_discover(
        self,
        name: str,
        cfg: Mapping[str, Any],
        rt: _ServerRuntime,
        *,
        timeout: Optional[float] = None,
        force_reconnect: bool = False,
        db: Any = None,
    ) -> None:
        eff_timeout = float(timeout if timeout is not None else cfg.get("timeout", MCP_DEFAULT_TIMEOUT))
        async with rt.lock:
            if not cfg.get("enabled", True):
                await self._close_runtime(rt, keep_tools=True)
                rt.status = "disabled"
                return
            if not force_reconnect and rt.session is not None and rt.session.is_connected and not rt.tools_dirty:
                rt.status = "connected"
                return
            if force_reconnect or rt.session is None or not rt.session.is_connected:
                await self._close_runtime(rt, keep_tools=True)
                rt.status = "connecting"

                def _mark_dirty() -> None:
                    rt.tools_dirty = True

                for auth_attempt in range(2):
                    try:
                        eff_cfg = await self._ensure_oauth_headers(
                            name, cfg, db=db, force_refresh=(auth_attempt == 1)
                        )
                    except (McpUnauthorizedError, McpOAuthError) as exc:
                        rt.session = None
                        rt.status = "auth_required"
                        rt.last_error = self._redact(str(exc))[:500]
                        rt.last_refreshed_at = time.time()
                        raise McpUnauthorizedError(rt.last_error) from None

                    transport = self._transport_factory(eff_cfg, on_tools_changed=_mark_dirty)
                    session = McpClientSession(transport, timeout=float(cfg.get("timeout", MCP_DEFAULT_TIMEOUT)))
                    try:
                        await session.connect(timeout=eff_timeout)
                        tools = await session.list_tools(timeout=eff_timeout)
                    except McpUnauthorizedError as exc:
                        with contextlib.suppress(Exception):
                            await session.close()
                        can_retry = (
                            auth_attempt == 0
                            and cfg.get("auth_mode") == "oauth"
                            and bool((eff_cfg.get("oauth_secret") or {}).get("refresh_token"))
                        )
                        if can_retry:
                            cfg = eff_cfg
                            continue
                        rt.session = None
                        rt.status = "auth_required" if cfg.get("auth_mode") == "oauth" else "error"
                        rt.last_error = self._redact(str(exc))[:500]
                        rt.last_refreshed_at = time.time()
                        raise
                    except Exception as exc:
                        with contextlib.suppress(Exception):
                            await session.close()
                        rt.session = None
                        rt.status = "error"
                        rt.last_error = self._redact(str(exc))[:500]
                        rt.last_refreshed_at = time.time()
                        raise
                    rt.session = session
                    rt.server_info = dict(session.server_info)
                    rt.protocol_version = session.protocol_version
                    rt.tools = tools
                    rt.tools_dirty = False
                    rt.status = "connected"
                    rt.last_error = None
                    rt.last_refreshed_at = time.time()
                    base_fp_cfg = dict(cfg)
                    if eff_cfg.get("oauth_secret"):
                        base_fp_cfg["oauth_secret"] = eff_cfg["oauth_secret"]
                    rt.fingerprint = _server_fingerprint(base_fp_cfg)
                    return

            # Connected, only tools_dirty is True
            try:
                tools = await rt.session.list_tools(timeout=eff_timeout)
            except McpUnauthorizedError as exc:
                await self._close_runtime(rt, keep_tools=True)
                rt.status = "auth_required" if cfg.get("auth_mode") == "oauth" else "error"
                rt.last_error = self._redact(str(exc))[:500]
                rt.last_refreshed_at = time.time()
                raise
            except Exception as exc:
                await self._close_runtime(rt, keep_tools=True)
                rt.status = "error"
                rt.last_error = self._redact(str(exc))[:500]
                rt.last_refreshed_at = time.time()
                raise
            rt.tools = tools
            rt.tools_dirty = False
            rt.status = "connected"
            rt.last_error = None
            rt.last_refreshed_at = time.time()

    async def refresh_server(self, name: str, db: Any = None) -> Dict[str, Any]:
        target = str(name or "").strip()
        servers = await self.load_servers(db)
        if target not in servers:
            raise McpConfigError(f"MCP 服务器不存在：{target}")
        cfg = servers[target]
        if not cfg.get("enabled", True):
            raise McpConfigError(f"MCP 服务器「{target}」已停用，请先启用再连接。")
        rt = self._runtime_for(target)
        error_msg: Optional[str] = None
        try:
            await self._connect_and_discover(target, cfg, rt, force_reconnect=True, db=db)
        except Exception as exc:
            error_msg = self._redact(str(exc))[:500]
        servers = await self.load_servers(db)
        cfg = servers.get(target, cfg)
        wire_map = self._compute_wire_names(servers)
        view = self._build_server_view(target, cfg, wire_map)
        return {"ok": error_msg is None, "error": error_msg, "server": view}

    async def refresh_all(self, db: Any = None) -> Dict[str, Any]:
        servers = await self.load_servers(db)
        enabled_names = [name for name, cfg in servers.items() if cfg.get("enabled", True)]

        async def _one(name: str) -> None:
            rt = self._runtime_for(name)
            with contextlib.suppress(Exception):
                await self._connect_and_discover(
                    name,
                    servers[name],
                    rt,
                    timeout=min(float(servers[name].get("timeout", MCP_DEFAULT_TIMEOUT)), _DISCOVERY_TIMEOUT_CAP),
                    force_reconnect=True,
                    db=db,
                )

        if enabled_names:
            await asyncio.gather(*(_one(name) for name in enabled_names))
        return await self.list_status(db)

    async def test_connection(self, payload: Mapping[str, Any], db: Any = None) -> Dict[str, Any]:
        """Test either a saved server or an unsaved form connection without mutating DB."""
        saved_name = str(payload.get("name") or "").strip() or None
        connection = payload.get("connection")
        public_map, secret_map = await self._read_raw_store(db)

        if isinstance(connection, Mapping):
            existing_pub = public_map.get(saved_name) if saved_name else None
            existing_sec = secret_map.get(saved_name) if saved_name else None
            name, pub_entry, sec_entry = normalize_server_entry(
                connection.get("name") or saved_name or "mcp-test",
                connection,
                existing_config=existing_pub,
                existing_secrets=existing_sec,
            )
            cfg = {**pub_entry, "name": name, "env": sec_entry["env"], "headers": sec_entry["headers"]}
            if sec_entry.get("oauth"):
                cfg["oauth_secret"] = dict(sec_entry["oauth"])
            self._register_secrets({name: cfg})
        elif saved_name:
            servers = merge_server_runtime(public_map, secret_map)
            if saved_name not in servers:
                raise McpConfigError(f"MCP 服务器不存在：{saved_name}")
            cfg = servers[saved_name]
            self._register_secrets({saved_name: cfg})
        else:
            raise McpConfigError("缺少要测试的 MCP 服务器配置。")

        try:
            eff_cfg = await self._ensure_oauth_headers(cfg["name"], cfg, db=db)
        except (McpUnauthorizedError, McpOAuthError) as exc:
            raise McpError(self._redact(str(exc))) from None

        timeout = min(float(eff_cfg.get("timeout", MCP_DEFAULT_TIMEOUT)), 30.0)
        transport = self._transport_factory(eff_cfg)
        session = McpClientSession(transport, timeout=timeout)
        started = time.monotonic()
        try:
            await session.connect(timeout=timeout)
            tools = await session.list_tools(timeout=timeout)
            elapsed = round(time.monotonic() - started, 3)
            # If testing an already saved, enabled server with identical config, warm its cache too.
            if saved_name and saved_name in public_map:
                servers = merge_server_runtime(public_map, secret_map)
                if saved_name in servers and _server_fingerprint(servers[saved_name]) == _server_fingerprint(cfg):
                    rt = self._runtime_for(saved_name)
                    rt.server_info = dict(session.server_info)
                    rt.protocol_version = session.protocol_version
                    rt.tools = list(tools)
                    rt.tools_dirty = False
                    rt.last_error = None
                    rt.last_refreshed_at = time.time()
            return {
                "ok": True,
                "elapsed_seconds": elapsed,
                "protocol_version": session.protocol_version,
                "server_info": dict(session.server_info),
                "tools": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "inputSchema": t["inputSchema"],
                        "params_brief": format_schema_brief(t["inputSchema"]),
                    }
                    for t in tools
                ],
            }
        except Exception as exc:
            raise McpError(self._redact(str(exc))) from None
        finally:
            with contextlib.suppress(Exception):
                await session.close()

    async def ensure_tools_ready(self, db: Any = None) -> McpTurnSnapshot:
        """Prepare a turn-pinned snapshot of all enabled MCP tools without blocking on dead servers."""
        servers = await self.load_servers(db)
        enabled_names = [name for name in sorted(servers) if servers[name].get("enabled", True)]
        if not enabled_names:
            return McpTurnSnapshot(tools_by_wire={}, tools_by_pair={}, servers_summary=[])

        async def _ensure_one(name: str) -> None:
            rt = self._runtime_for(name)
            cfg = servers[name]
            if rt.session is not None and rt.session.is_connected and not rt.tools_dirty:
                return
            with contextlib.suppress(Exception):
                await self._connect_and_discover(
                    name,
                    cfg,
                    rt,
                    timeout=min(float(cfg.get("timeout", MCP_DEFAULT_TIMEOUT)), _DISCOVERY_TIMEOUT_CAP),
                    force_reconnect=False,
                    db=db,
                )

        await asyncio.gather(*(_ensure_one(name) for name in enabled_names))

        wire_map = self._compute_wire_names(servers)
        tools_by_wire: Dict[str, Dict[str, Any]] = {}
        tools_by_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}
        servers_summary: List[Dict[str, Any]] = []

        for name in enabled_names:
            cfg = servers[name]
            rt = self._runtime_for(name)
            disabled_set = set(cfg.get("disabled_tools") or [])
            connected = bool(rt.session and rt.session.is_connected)
            active_count = 0
            if connected:
                for tool in rt.tools:
                    tname = str(tool.get("name") or "")
                    if not tname or tname in disabled_set:
                        continue
                    wire_name = wire_map[(name, tname)]
                    desc = str(tool.get("description") or "").strip()
                    prefixed_desc = f"[MCP:{name}] {desc}" if desc else f"[MCP:{name}] 调用工具 {tname}"
                    entry = {
                        "wire_name": wire_name,
                        "server": name,
                        "tool": tname,
                        "description": prefixed_desc,
                        "raw_description": desc,
                        "parameters": copy.deepcopy(tool.get("inputSchema") or {"type": "object", "properties": {}}),
                    }
                    tools_by_wire[wire_name] = entry
                    tools_by_pair[(name, tname)] = entry
                    active_count += 1
            servers_summary.append({
                "name": name,
                "transport": cfg.get("transport", "stdio"),
                "connected": connected,
                "status": "connected" if connected else rt.status,
                "error": rt.last_error if not connected else None,
                "enabled_tools": active_count,
            })

        return McpTurnSnapshot(
            tools_by_wire=tools_by_wire,
            tools_by_pair=tools_by_pair,
            servers_summary=servers_summary,
        )

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        db: Any = None,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Dict[str, Any]:
        servers = await self.load_servers(db)
        if server_name not in servers:
            raise McpError(f"MCP 服务器不存在或已被移除：{server_name}")
        cfg = servers[server_name]
        if not cfg.get("enabled", True):
            raise McpError(f"MCP 服务器「{server_name}」已停用。")
        if tool_name in set(cfg.get("disabled_tools") or []):
            raise McpError(f"MCP 工具「{server_name}/{tool_name}」已被禁用。")

        rt = self._runtime_for(server_name)
        timeout = float(cfg.get("timeout", MCP_DEFAULT_TIMEOUT))
        started = time.monotonic()

        for attempt in range(2):
            if rt.session is None or not rt.session.is_connected:
                await self._connect_and_discover(
                    server_name, cfg, rt, timeout=min(timeout, _DISCOVERY_TIMEOUT_CAP), db=db
                )
            session = rt.session
            if session is None:
                raise McpError(f"无法连接到 MCP 服务器「{server_name}」。")
            try:
                raw_result = await session.call_tool(
                    tool_name,
                    arguments or {},
                    timeout=timeout,
                    stop_event=stop_event,
                )
                return {
                    "server": server_name,
                    "tool": tool_name,
                    "result": raw_result,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                }
            except McpCancelledError:
                raise
            except McpTimeoutError:
                raise
            except McpUnauthorizedError as exc:
                async with rt.lock:
                    await self._close_runtime(rt, keep_tools=True)
                    rt.status = "auth_required" if cfg.get("auth_mode") == "oauth" else "error"
                    rt.last_error = self._redact(str(exc))[:500]
                if attempt == 0 and cfg.get("auth_mode") == "oauth" and (cfg.get("oauth_secret") or {}).get("refresh_token"):
                    try:
                        cfg = await self._ensure_oauth_headers(server_name, cfg, db=db, force_refresh=True)
                    except (McpUnauthorizedError, McpOAuthError) as refresh_exc:
                        raise McpError(self._redact(str(refresh_exc))) from None
                    continue
                raise McpError(self._redact(str(exc))) from None
            except McpTransportClosedError as exc:
                async with rt.lock:
                    await self._close_runtime(rt, keep_tools=True)
                    rt.status = "error"
                    rt.last_error = self._redact(str(exc))[:500]
                if attempt == 0:
                    continue
                raise McpError(self._redact(str(exc))) from None
            except McpError as exc:
                raise McpError(self._redact(str(exc))) from None

        raise McpError(f"MCP 工具调用失败：{server_name}/{tool_name}")

    def health_snapshot(self) -> Dict[str, Any]:
        """Synchronous summary safe for /api/health without awaiting."""
        servers = self._last_servers
        configured = len(servers)
        enabled = sum(1 for cfg in servers.values() if cfg.get("enabled", True))
        connected = sum(
            1
            for name, cfg in servers.items()
            if cfg.get("enabled", True)
            and name in self._runtimes
            and self._runtimes[name].session is not None
            and self._runtimes[name].session.is_connected
        )
        tools = sum(
            len(self._runtimes[name].tools)
            for name, cfg in servers.items()
            if cfg.get("enabled", True) and name in self._runtimes
        )
        return {
            "configured": configured,
            "enabled": enabled,
            "connected": connected,
            "tools": tools,
        }

    async def close_all(self) -> None:
        runtimes = list(self._runtimes.values())
        self._runtimes.clear()
        for rt in runtimes:
            async with rt.lock:
                await self._close_runtime(rt)


_GLOBAL_MANAGER: Optional[McpManager] = None


def get_mcp_manager() -> McpManager:
    global _GLOBAL_MANAGER
    if _GLOBAL_MANAGER is None:
        _GLOBAL_MANAGER = McpManager()
    return _GLOBAL_MANAGER
