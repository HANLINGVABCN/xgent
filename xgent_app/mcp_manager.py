"""Application-scoped MCP server lifecycle, config storage, and tool registry."""
from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from .mcp_client import (
    McpCancelledError,
    McpClientSession,
    McpError,
    McpTimeoutError,
    McpTransportClosedError,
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

logger = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT_CAP = 15.0


def _server_fingerprint(server: Mapping[str, Any]) -> str:
    payload = {
        "transport": server.get("transport"),
        "command": server.get("command"),
        "args": server.get("args"),
        "cwd": server.get("cwd"),
        "url": server.get("url"),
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
    status: str = "idle"  # disabled | idle | connecting | connected | error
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
    ):
        self._db_provider = db_provider
        self._secret_registrar = secret_registrar
        self._error_redactor = error_redactor
        self._transport_factory = transport_factory or create_transport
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
                    rt.status = "idle"
                    rt.last_error = None
                    rt.fingerprint = fp
            else:
                rt.fingerprint = fp
                if rt.status == "disabled":
                    rt.status = "idle"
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
            if secret_entry["env"] or secret_entry["headers"]:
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
                if sec_entry["env"] or sec_entry["headers"]:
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

    async def _connect_and_discover(
        self,
        name: str,
        cfg: Mapping[str, Any],
        rt: _ServerRuntime,
        *,
        timeout: Optional[float] = None,
        force_reconnect: bool = False,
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

                transport = self._transport_factory(cfg, on_tools_changed=_mark_dirty)
                session = McpClientSession(transport, timeout=float(cfg.get("timeout", MCP_DEFAULT_TIMEOUT)))
                try:
                    await session.connect(timeout=eff_timeout)
                    tools = await session.list_tools(timeout=eff_timeout)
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
                return

            # Connected, only tools_dirty is True
            try:
                tools = await rt.session.list_tools(timeout=eff_timeout)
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
            await self._connect_and_discover(target, cfg, rt, force_reconnect=True)
        except Exception as exc:
            error_msg = self._redact(str(exc))[:500]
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
            self._register_secrets({name: cfg})
        elif saved_name:
            servers = merge_server_runtime(public_map, secret_map)
            if saved_name not in servers:
                raise McpConfigError(f"MCP 服务器不存在：{saved_name}")
            cfg = servers[saved_name]
            self._register_secrets({saved_name: cfg})
        else:
            raise McpConfigError("缺少要测试的 MCP 服务器配置。")

        timeout = min(float(cfg.get("timeout", MCP_DEFAULT_TIMEOUT)), 30.0)
        transport = self._transport_factory(cfg)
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
                await self._connect_and_discover(server_name, cfg, rt, timeout=min(timeout, _DISCOVERY_TIMEOUT_CAP))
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
