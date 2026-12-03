"""Telegram / CLI / Web-chat ``/mcp`` command and inline-menu controller."""
from __future__ import annotations

import hashlib
import html
import io
import json
from typing import Any, Dict, List, Mapping, Optional, Tuple

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, constants

from .mcp_client import McpError
from .mcp_config import MCP_MAX_IMPORT_BYTES, McpConfigError, TRANSPORT_LABELS
from .mcp_manager import McpManager, get_mcp_manager

_TOOLS_PAGE_SIZE = 8


def _short_id(value: str, length: int = 12) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _manager_from_ns(ns: Mapping[str, Any]) -> McpManager:
    mgr = get_mcp_manager()
    db_cls = ns.get("BotMemoryDB")
    mgr.configure_hooks(
        db_provider=db_cls.get_instance if db_cls is not None else None,
        secret_registrar=ns.get("register_runtime_secret"),
        error_redactor=ns.get("redact_sensitive_text"),
    )
    return mgr


def _status_badge(server: Mapping[str, Any]) -> str:
    if not server.get("enabled", True):
        return "🔴 已停用"
    status = str(server.get("status") or "idle")
    if server.get("connected") or status == "connected":
        return "🟢 已连接"
    if status == "error":
        return "⚠️ 连接失败"
    if status == "connecting":
        return "⏳ 连接中"
    return "⚪ 未连接"


def _find_server_by_id(items: List[Dict[str, Any]], token: str) -> Optional[Dict[str, Any]]:
    for item in items:
        name = str(item.get("name") or "")
        if _short_id(name, len(token)) == token:
            return item
    return None


def _find_tool_by_id(server: Mapping[str, Any], token: str) -> Optional[Dict[str, Any]]:
    for tool in server.get("tools") or []:
        tname = str(tool.get("name") or "")
        if _short_id(tname, len(token)) == token:
            return tool
    return None


def build_mcp_menu_text(status: Mapping[str, Any]) -> str:
    items = list(status.get("items") or [])
    summary = status.get("summary") or {}
    lines = [
        "🔌 <b>MCP 服务器管理</b>",
        "━━━━━━━━━━━━━━",
        f"已配置: <b>{summary.get('configured', len(items))}</b> · "
        f"已启用: <b>{summary.get('enabled', 0)}</b> · "
        f"已连接: <b>{summary.get('connected', 0)}</b> · "
        f"可用工具: <b>{summary.get('enabled_tools', 0)}</b>",
    ]
    if not items:
        lines.append("\n暂未配置 MCP 服务器。")
        lines.append("可点击下方「📥 导入 JSON」粘贴标准 <code>mcpServers</code> 配置，或在 Web 端「设置 → 模型与技能 → MCP 服务器」可视化管理。")
    else:
        lines.append("")
        for srv in items:
            name = html.escape(str(srv["name"]))
            badge = _status_badge(srv)
            tlabel = html.escape(TRANSPORT_LABELS.get(srv.get("transport", "stdio"), str(srv.get("transport", ""))))
            tool_cnt = int(srv.get("tool_count") or 0)
            enabled_cnt = int(srv.get("enabled_tool_count") or 0)
            tool_note = f"{enabled_cnt}/{tool_cnt} 工具" if tool_cnt else "未拉取工具"
            lines.append(f"• <b>{name}</b> · {badge} · {tlabel} · {tool_note}")
            if srv.get("last_error"):
                lines.append(f"  <code>{html.escape(str(srv['last_error'])[:120])}</code>")
    lines.append(
        "\n快捷命令：<code>/mcp list</code> · <code>/mcp refresh [名称]</code> · "
        "<code>/mcp enable/disable 名称</code> · <code>/mcp import</code> · <code>/mcp export</code>"
    )
    return "\n".join(lines)


def build_mcp_menu_keyboard(status: Mapping[str, Any]) -> InlineKeyboardMarkup:
    items = list(status.get("items") or [])
    rows: List[List[InlineKeyboardButton]] = []
    for srv in items:
        name = str(srv["name"])
        icon = "🟢" if srv.get("enabled") and srv.get("connected") else ("🔴" if not srv.get("enabled") else ("⚠️" if srv.get("status") == "error" else "⚪"))
        label = f"{icon} {name}"[:40]
        rows.append([InlineKeyboardButton(label, callback_data=f"mcp_s:{_short_id(name)}")])
    rows.append([
        InlineKeyboardButton("🔄 刷新全部", callback_data="mcp_refresh_all"),
        InlineKeyboardButton("📥 导入 JSON", callback_data="mcp_import"),
    ])
    if items:
        rows.append([InlineKeyboardButton("📤 导出脱敏 JSON", callback_data="mcp_export")])
    rows.append([InlineKeyboardButton("🔙 返回更多设置", callback_data="menu_more_settings:2")])
    return InlineKeyboardMarkup(rows)


def build_mcp_server_text(srv: Mapping[str, Any]) -> str:
    name = html.escape(str(srv.get("name") or ""))
    transport = str(srv.get("transport") or "stdio")
    tlabel = html.escape(TRANSPORT_LABELS.get(transport, transport))
    lines = [
        f"🔌 <b>MCP 服务器：{name}</b>",
        "━━━━━━━━━━━━━━",
        f"状态：{_status_badge(srv)}",
        f"传输：{tlabel}",
        f"超时：{int(srv.get('timeout') or 60)} 秒",
    ]
    if transport == "stdio":
        cmd = str(srv.get("command") or "")
        args = " ".join(str(a) for a in (srv.get("args") or []))
        target = f"{cmd} {args}".strip()
        lines.append(f"命令：<code>{html.escape(target[:220])}</code>")
        if srv.get("cwd"):
            lines.append(f"目录：<code>{html.escape(str(srv['cwd']))}</code>")
        if srv.get("env_keys"):
            lines.append(f"环境变量（已脱敏）：<code>{html.escape(', '.join(srv['env_keys']))}</code>")
    else:
        lines.append(f"地址：<code>{html.escape(str(srv.get('url') or ''))}</code>")
        if srv.get("header_keys"):
            lines.append(f"请求头（已脱敏）：<code>{html.escape(', '.join(srv['header_keys']))}</code>")

    tools = list(srv.get("tools") or [])
    if tools:
        lines.append(f"\n已发现工具：<b>{srv.get('enabled_tool_count', 0)}/{len(tools)}</b> 已启用")
        for t in tools[:10]:
            mark = "✅" if t.get("enabled") else "⛔"
            desc = str(t.get("description") or "").replace("\n", " ").strip()
            snippet = f" — {html.escape(desc[:60])}" if desc else ""
            lines.append(f"{mark} <code>{html.escape(str(t['name']))}</code>{snippet}")
        if len(tools) > 10:
            lines.append(f"… 共 {len(tools)} 个工具，可点「🧰 工具开关」分页管理。")
    else:
        lines.append("\n尚未拉取工具清单，可点击「🔄 刷新 / 测试连接」。")

    if srv.get("last_error"):
        lines.append(f"\n⚠️ 最近错误：\n<code>{html.escape(str(srv['last_error'])[:300])}</code>")
    return "\n".join(lines)


def build_mcp_server_keyboard(srv: Mapping[str, Any]) -> InlineKeyboardMarkup:
    sid = _short_id(str(srv.get("name") or ""))
    enabled = bool(srv.get("enabled", True))
    tools = list(srv.get("tools") or [])
    rows = [
        [
            InlineKeyboardButton("🔴 停用" if enabled else "🟢 启用", callback_data=f"mcp_tog:{sid}"),
            InlineKeyboardButton("🔄 刷新 / 测试", callback_data=f"mcp_ref:{sid}"),
        ],
    ]
    if tools:
        rows.append([InlineKeyboardButton(f"🧰 工具开关 ({len(tools)})", callback_data=f"mcp_tl:{sid}:0")])
    rows.append([
        InlineKeyboardButton("🗑️ 删除服务器", callback_data=f"mcp_del:{sid}"),
        InlineKeyboardButton("🔙 返回列表", callback_data="menu_mcp"),
    ])
    return InlineKeyboardMarkup(rows)


def build_mcp_tools_text(srv: Mapping[str, Any], page: int = 0) -> str:
    tools = list(srv.get("tools") or [])
    total_pages = max(1, (len(tools) + _TOOLS_PAGE_SIZE - 1) // _TOOLS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * _TOOLS_PAGE_SIZE
    chunk = tools[start : start + _TOOLS_PAGE_SIZE]
    lines = [
        f"🧰 <b>{html.escape(str(srv.get('name') or ''))} · 工具开关</b>（第 {page + 1}/{total_pages} 页）",
        "点击按钮即时启用或禁用单个工具。",
        "",
    ]
    for t in chunk:
        mark = "✅" if t.get("enabled") else "⛔"
        params = html.escape(str(t.get("params_brief") or "(无参数)"))
        lines.append(f"{mark} <code>{html.escape(str(t['name']))}</code> · {params}")
    return "\n".join(lines)


def build_mcp_tools_keyboard(srv: Mapping[str, Any], page: int = 0) -> InlineKeyboardMarkup:
    name = str(srv.get("name") or "")
    sid8 = _short_id(name, 8)
    sid12 = _short_id(name, 12)
    tools = list(srv.get("tools") or [])
    total_pages = max(1, (len(tools) + _TOOLS_PAGE_SIZE - 1) // _TOOLS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * _TOOLS_PAGE_SIZE
    chunk = tools[start : start + _TOOLS_PAGE_SIZE]

    rows: List[List[InlineKeyboardButton]] = []
    for t in chunk:
        tname = str(t["name"])
        mark = "✅" if t.get("enabled") else "⛔"
        tid8 = _short_id(tname, 8)
        rows.append([InlineKeyboardButton(f"{mark} {tname}"[:44], callback_data=f"mcp_tt:{sid8}:{tid8}:{page}")])

    nav: List[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ 上一页", callback_data=f"mcp_tl:{sid12}:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("下一页 ▶", callback_data=f"mcp_tl:{sid12}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🔙 返回服务器详情", callback_data=f"mcp_s:{sid12}")])
    return InlineKeyboardMarkup(rows)


async def _send_redacted_export(message: Any, exported: Dict[str, Any]) -> None:
    payload = json.dumps(exported, ensure_ascii=False, indent=2)
    count = len(exported.get("mcpServers") or {})
    if hasattr(message, "reply_document"):
        try:
            buf = io.BytesIO(payload.encode("utf-8"))
            buf.name = "xgent-mcp-servers.json"
            await message.reply_document(
                document=buf,
                filename="xgent-mcp-servers.json",
                caption=f"📤 已导出 {count} 个 MCP 服务器配置（脱敏版，不含明文密钥）。",
            )
            return
        except Exception:
            pass
    snippet = payload if len(payload) <= 3500 else payload[:3500] + "\n…"
    await message.reply_text(
        f"📤 已导出 {count} 个 MCP 服务器配置（脱敏版）：\n<pre>{html.escape(snippet)}</pre>",
        parse_mode=constants.ParseMode.HTML,
    )


async def handle_mcp_command(update: Any, context: Any, ns: Mapping[str, Any]) -> None:
    mgr = _manager_from_ns(ns)
    db = await ns["BotMemoryDB"].get_instance()
    args = list(getattr(context, "args", None) or [])
    if not args:
        raw_text = str(getattr(getattr(update, "message", None), "text", "") or "").strip()
        parts = raw_text.split()
        if len(parts) > 1:
            args = parts[1:]

    if not args:
        status = await mgr.list_status(db=db)
        await update.message.reply_text(
            build_mcp_menu_text(status),
            reply_markup=build_mcp_menu_keyboard(status),
            parse_mode=constants.ParseMode.HTML,
        )
        return

    sub = args[0].lower()
    if sub == "list":
        status = await mgr.list_status(db=db)
        await update.message.reply_text(
            build_mcp_menu_text(status),
            reply_markup=build_mcp_menu_keyboard(status),
            parse_mode=constants.ParseMode.HTML,
        )
        return

    if sub in {"refresh", "test"}:
        target = args[1].strip() if len(args) > 1 else ""
        if target:
            try:
                res = await mgr.refresh_server(target, db=db)
            except (McpConfigError, McpError) as exc:
                await update.message.reply_text(f"⚠️ {exc}")
                return
            srv = res["server"]
            await update.message.reply_text(
                build_mcp_server_text(srv),
                reply_markup=build_mcp_server_keyboard(srv),
                parse_mode=constants.ParseMode.HTML,
            )
        else:
            status = await mgr.refresh_all(db=db)
            await update.message.reply_text(
                build_mcp_menu_text(status),
                reply_markup=build_mcp_menu_keyboard(status),
                parse_mode=constants.ParseMode.HTML,
            )
        return

    if sub in {"enable", "disable"}:
        if len(args) < 2:
            await update.message.reply_text(f"用法：/mcp {sub} <服务器名称>")
            return
        target = args[1].strip()
        try:
            res = await mgr.set_server_enabled(target, sub == "enable", db=db)
        except McpConfigError as exc:
            await update.message.reply_text(f"⚠️ {exc}")
            return
        await ns["GlobalRecorder"].record_system_op(
            "切换 MCP 服务器开关", {"name": target, "enabled": sub == "enable"}
        )
        srv = res["server"]
        await update.message.reply_text(
            build_mcp_server_text(srv),
            reply_markup=build_mcp_server_keyboard(srv),
            parse_mode=constants.ParseMode.HTML,
        )
        return

    if sub in {"remove", "delete", "rm"}:
        if len(args) < 2:
            await update.message.reply_text("用法：/mcp remove <服务器名称>")
            return
        target = args[1].strip()
        try:
            await mgr.delete_server(target, db=db)
        except McpConfigError as exc:
            await update.message.reply_text(f"⚠️ {exc}")
            return
        await ns["GlobalRecorder"].record_system_op("删除 MCP 服务器", {"name": target})
        status = await mgr.list_status(db=db)
        await update.message.reply_text(
            f"🗑️ 已删除 MCP 服务器 <code>{html.escape(target)}</code>。\n\n" + build_mcp_menu_text(status),
            reply_markup=build_mcp_menu_keyboard(status),
            parse_mode=constants.ParseMode.HTML,
        )
        return

    if sub == "import":
        mode = args[1].lower() if len(args) > 1 and args[1].lower() in {"merge", "replace"} else "merge"
        ns["UserDataManager"].set("state", ns["BotState"].IMPORT_MCP_CONFIG)
        ns["UserDataManager"].set("mcp_import_mode", mode)
        label = "覆盖导入" if mode == "replace" else "合并导入"
        await update.message.reply_text(
            f"📥 <b>MCP 配置导入（{label}）</b>\n"
            "请直接粘贴标准 <code>mcpServers</code> JSON 文本，或发送 <code>.json</code> 配置文件。\n"
            "发送 <code>cancel</code> 取消导入。",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("取消导入", callback_data="menu_mcp")]]),
            parse_mode=constants.ParseMode.HTML,
        )
        return

    if sub == "export":
        exported = await mgr.export_servers(include_secrets=False, db=db)
        if not exported.get("mcpServers"):
            await update.message.reply_text("当前没有已配置的 MCP 服务器可导出。")
            return
        await _send_redacted_export(update.message, exported)
        return

    await update.message.reply_text(
        "未知子命令。\n可用：/mcp、/mcp list、/mcp refresh [名称]、/mcp enable <名称>、/mcp disable <名称>、/mcp remove <名称>、/mcp import [merge|replace]、/mcp export"
    )


async def handle_mcp_callback(query: Any, data: str, ns: Mapping[str, Any]) -> bool:
    if data != "menu_mcp" and not data.startswith("mcp_"):
        return False
    mgr = _manager_from_ns(ns)
    db = await ns["BotMemoryDB"].get_instance()
    udm = ns["UserDataManager"]
    bot_state = ns["BotState"]

    if data == "menu_mcp":
        if udm.get("state") == bot_state.IMPORT_MCP_CONFIG:
            udm.set("state", bot_state.IDLE)
            udm.set("mcp_import_mode", None)
        status = await mgr.list_status(db=db)
        await query.message.edit_text(
            build_mcp_menu_text(status),
            reply_markup=build_mcp_menu_keyboard(status),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data == "mcp_refresh_all":
        await query.message.edit_text("🔄 正在连接并刷新全部已启用的 MCP 服务器…")
        status = await mgr.refresh_all(db=db)
        await query.message.edit_text(
            build_mcp_menu_text(status),
            reply_markup=build_mcp_menu_keyboard(status),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data == "mcp_import":
        await query.message.edit_text(
            "📥 <b>导入 MCP 服务器配置</b>\n请选择导入模式（兼容 Claude Desktop / Cursor / Antigravity 的 <code>mcpServers</code> JSON）：",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("合并导入（保留其他服务器与已有密钥）", callback_data="mcp_import_mode:merge")],
                [InlineKeyboardButton("覆盖导入（替换全部服务器）", callback_data="mcp_import_mode:replace")],
                [InlineKeyboardButton("🔙 返回", callback_data="menu_mcp")],
            ]),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data.startswith("mcp_import_mode:"):
        mode = data.split(":", 1)[1]
        if mode not in {"merge", "replace"}:
            mode = "merge"
        udm.set("state", bot_state.IMPORT_MCP_CONFIG)
        udm.set("mcp_import_mode", mode)
        label = "覆盖导入" if mode == "replace" else "合并导入"
        await query.message.edit_text(
            f"📥 <b>MCP 配置导入（{label}）</b>\n"
            "请直接粘贴标准 <code>mcpServers</code> JSON 文本，或发送 <code>.json</code> 文件。\n"
            "发送 <code>cancel</code> 可取消。",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("取消导入", callback_data="menu_mcp")]]),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data == "mcp_export":
        exported = await mgr.export_servers(include_secrets=False, db=db)
        if not exported.get("mcpServers"):
            await query.message.reply_text("当前没有已配置的 MCP 服务器可导出。")
            return True
        await _send_redacted_export(query.message, exported)
        return True

    status = await mgr.list_status(db=db)
    items = status["items"]

    if data.startswith("mcp_s:"):
        token = data.split(":", 1)[1]
        srv = _find_server_by_id(items, token)
        if srv is None:
            await query.message.edit_text(
                "⚠️ 该 MCP 服务器已不存在。\n\n" + build_mcp_menu_text(status),
                reply_markup=build_mcp_menu_keyboard(status),
                parse_mode=constants.ParseMode.HTML,
            )
            return True
        await query.message.edit_text(
            build_mcp_server_text(srv),
            reply_markup=build_mcp_server_keyboard(srv),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data.startswith("mcp_tog:"):
        token = data.split(":", 1)[1]
        srv = _find_server_by_id(items, token)
        if srv is None:
            await query.message.edit_text(build_mcp_menu_text(status), reply_markup=build_mcp_menu_keyboard(status), parse_mode=constants.ParseMode.HTML)
            return True
        new_enabled = not bool(srv.get("enabled", True))
        res = await mgr.set_server_enabled(srv["name"], new_enabled, db=db)
        await ns["GlobalRecorder"].record_system_op("切换 MCP 服务器开关", {"name": srv["name"], "enabled": new_enabled})
        await query.message.edit_text(
            build_mcp_server_text(res["server"]),
            reply_markup=build_mcp_server_keyboard(res["server"]),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data.startswith("mcp_ref:"):
        token = data.split(":", 1)[1]
        srv = _find_server_by_id(items, token)
        if srv is None:
            await query.message.edit_text(build_mcp_menu_text(status), reply_markup=build_mcp_menu_keyboard(status), parse_mode=constants.ParseMode.HTML)
            return True
        if not srv.get("enabled", True):
            await query.message.edit_text(
                "⚠️ 请先启用该服务器再测试连接。\n\n" + build_mcp_server_text(srv),
                reply_markup=build_mcp_server_keyboard(srv),
                parse_mode=constants.ParseMode.HTML,
            )
            return True
        await query.message.edit_text(f"🔄 正在连接 <code>{html.escape(srv['name'])}</code> 并拉取工具…", parse_mode=constants.ParseMode.HTML)
        res = await mgr.refresh_server(srv["name"], db=db)
        await query.message.edit_text(
            build_mcp_server_text(res["server"]),
            reply_markup=build_mcp_server_keyboard(res["server"]),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data.startswith("mcp_del:"):
        token = data.split(":", 1)[1]
        srv = _find_server_by_id(items, token)
        if srv is None:
            await query.message.edit_text(build_mcp_menu_text(status), reply_markup=build_mcp_menu_keyboard(status), parse_mode=constants.ParseMode.HTML)
            return True
        await query.message.edit_text(
            f"⚠️ 确认删除 MCP 服务器 <code>{html.escape(srv['name'])}</code>？\n"
            "删除后会断开连接并清除该服务器已保存的环境变量或请求头。",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("确认删除", callback_data=f"mcp_del_ok:{token}")],
                [InlineKeyboardButton("取消", callback_data=f"mcp_s:{token}")],
            ]),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data.startswith("mcp_del_ok:"):
        token = data.split(":", 1)[1]
        srv = _find_server_by_id(items, token)
        if srv is not None:
            await mgr.delete_server(srv["name"], db=db)
            await ns["GlobalRecorder"].record_system_op("删除 MCP 服务器", {"name": srv["name"]})
        updated = await mgr.list_status(db=db)
        await query.message.edit_text(
            build_mcp_menu_text(updated),
            reply_markup=build_mcp_menu_keyboard(updated),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data.startswith("mcp_tl:"):
        _, token, page_str = data.split(":", 2)
        page = int(page_str) if page_str.isdigit() else 0
        srv = _find_server_by_id(items, token)
        if srv is None:
            await query.message.edit_text(build_mcp_menu_text(status), reply_markup=build_mcp_menu_keyboard(status), parse_mode=constants.ParseMode.HTML)
            return True
        await query.message.edit_text(
            build_mcp_tools_text(srv, page=page),
            reply_markup=build_mcp_tools_keyboard(srv, page=page),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if data.startswith("mcp_tt:"):
        _, sid8, tid8, page_str = data.split(":", 3)
        page = int(page_str) if page_str.isdigit() else 0
        srv = _find_server_by_id(items, sid8)
        if srv is None:
            await query.message.edit_text(build_mcp_menu_text(status), reply_markup=build_mcp_menu_keyboard(status), parse_mode=constants.ParseMode.HTML)
            return True
        tool = _find_tool_by_id(srv, tid8)
        if tool is None:
            await query.message.edit_text(
                build_mcp_tools_text(srv, page=page),
                reply_markup=build_mcp_tools_keyboard(srv, page=page),
                parse_mode=constants.ParseMode.HTML,
            )
            return True
        new_enabled = not bool(tool.get("enabled", True))
        res = await mgr.set_tool_enabled(srv["name"], tool["name"], new_enabled, db=db)
        await ns["GlobalRecorder"].record_system_op(
            "切换 MCP 工具开关", {"name": srv["name"], "tool": tool["name"], "enabled": new_enabled}
        )
        await query.message.edit_text(
            build_mcp_tools_text(res["server"], page=page),
            reply_markup=build_mcp_tools_keyboard(res["server"], page=page),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    return False


async def handle_mcp_import_payload(
    update: Any,
    raw_payload: bytes | str,
    ns: Mapping[str, Any],
    *,
    source_label: str = "文本",
) -> None:
    mgr = _manager_from_ns(ns)
    udm = ns["UserDataManager"]
    bot_state = ns["BotState"]
    if isinstance(raw_payload, bytes) and len(raw_payload) > MCP_MAX_IMPORT_BYTES:
        await update.message.reply_text(f"⚠️ 配置文件不能超过 {MCP_MAX_IMPORT_BYTES // 1024 // 1024} MB。")
        return
    mode = udm.get("mcp_import_mode")
    if mode not in {"merge", "replace"}:
        mode = "merge"
    db = await ns["BotMemoryDB"].get_instance()
    try:
        res = await mgr.import_servers(raw_payload, mode=mode, db=db)
    except McpConfigError as exc:
        await update.message.reply_text(f"⚠️ 导入失败：{exc}\n请修正后重发，或发送 cancel 取消。")
        return
    udm.set("state", bot_state.IDLE)
    udm.set("mcp_import_mode", None)
    await ns["GlobalRecorder"].record_system_op(
        f"通过{source_label}导入 MCP 配置",
        {"mode": mode, "count": res["count"], "added": res["added"], "overwritten": res["overwritten"], "removed": res["removed"]},
    )
    status = await mgr.list_status(db=db)
    summary = (
        f"✅ 已导入 {res['count']} 个 MCP 服务器（新增 {res['added']}、更新 {res['overwritten']}"
        + (f"、移除 {res['removed']}" if res["removed"] else "")
        + "）。\n\n"
    )
    await update.message.reply_text(
        summary + build_mcp_menu_text(status),
        reply_markup=build_mcp_menu_keyboard(status),
        parse_mode=constants.ParseMode.HTML,
    )
