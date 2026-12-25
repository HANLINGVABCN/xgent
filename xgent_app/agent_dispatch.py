"""Dispatch and execute dependency-light Agent protocols.

Only executor selection, exception normalization, and result normalization live
here.  Telegram delivery, persistence, and Agent-loop control remain separate.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

import asyncio
import contextlib
import json
import os
import shlex
import uuid
from pathlib import Path

from xgent_app.agent_results import (
    AgentOperationResult,
    failed_result,
    normalize_browse_result,
    normalize_edit_result,
    normalize_fetch_result,
    normalize_grep_result,
    normalize_intel_result,
    normalize_mcp_result,
    normalize_mcp_search_result,
    normalize_memory_result,
    normalize_read_result,
    normalize_recall_result,
    normalize_run_result,
    normalize_search_result,
    normalize_skill_result,
    normalize_subagent_result,
)
from xgent_app.agent_mcp import run_mcp_block
from xgent_app.agent_search import run_fetch, run_search
from xgent_app.error_reporting import error_text
from xgent_app.code_intel import INTEL_SUBCOMMANDS, run_intel


STANDARD_PROTOCOL_TYPES = frozenset({
    "read", "edit", "grep", "run", "search", "fetch", "intel", "mcp",
    "memory_search", "memory_upsert", "memory_delete", "recall_history",
    "load_skill", "browse_web", "mcp_search", "mcp_call",
    "spawn_subagent", "subagent_status", "subagent_cancel", "subagent_delete", "subagent_report",
})

# intel 结果回灌上限：分析输出通常很短，但 map/find-ref 在大仓库可能偏大。
# 截断到这个字符数，避免单次回灌吃掉过多上下文预算；完整信息可再跑更精确的子命令。
_INTEL_OUTPUT_LIMIT = 60000


async def dispatch_standard_protocol(
    block: Mapping[str, Any],
    *,
    executor: Any,
    provider_api_format: str,
    stop_event_factory: Callable[[], Any],
    logger: Any,
    search_api_key: Optional[str] = None,
    permission_mode: Optional[str] = None,
    approval_callback: Optional[Callable[..., Any]] = None,
    hooks_config_path: Optional[str] = None,
    subagent_runtime: Optional[Mapping[str, Any]] = None,
) -> Optional[AgentOperationResult]:
    """Execute one standard protocol or return ``None`` when unsupported."""
    block_type = str(block.get("type") or "")
    if block_type not in STANDARD_PROTOCOL_TYPES:
        return None

    # Enforce optional permission policy & PreToolUse lifecycle hooks
    if permission_mode and permission_mode != "full_auto" or hooks_config_path or os.environ.get("XGENT_HOOKS_FILE"):
        from xgent_app.agent_hooks import authorize_tool_execution
        decision = await authorize_tool_execution(
            block,
            permission_mode=permission_mode or "full_auto",
            approval_callback=approval_callback,
            config_path=hooks_config_path,
        )
        if not decision.allowed:
            return failed_result(block_type, f"[{block_type}结果] 操作已被安全策略/Hook 拦截: {decision.reason}")

    result = await _dispatch_inner(
        block,
        block_type=block_type,
        executor=executor,
        provider_api_format=provider_api_format,
        stop_event_factory=stop_event_factory,
        logger=logger,
        search_api_key=search_api_key,
        subagent_runtime=subagent_runtime,
    )

    if result is not None and (hooks_config_path or os.environ.get("XGENT_HOOKS_FILE")):
        from xgent_app.agent_hooks import run_lifecycle_hooks
        await run_lifecycle_hooks(
            "PostToolUse",
            {
                "event": "PostToolUse",
                "tool": str(block.get("mcp_wire_name") or block_type),
                "kind": block_type,
                "success": bool(result.get("success")),
                "notice": str(result.get("notice") or "")[:2000],
            },
            config_path=hooks_config_path,
            tool_name=str(block.get("mcp_wire_name") or block_type),
        )
    return result


def _resolve_system_dir(executor: Any) -> Path:
    if hasattr(executor, "system_data_dir"):
        return Path(executor.system_data_dir())
    if hasattr(executor, "current_work_dir"):
        return Path(executor.current_work_dir())
    return Path(os.getcwd())


def _resolve_memory_dir(executor: Any) -> Path:
    return _resolve_system_dir(executor) / "memory"


def _resolve_skill_dirs(executor: Any) -> list[tuple[Path, str]]:
    work_dir = _resolve_system_dir(executor)
    return [
        (work_dir / "skill-public", ""),
        (work_dir / "skill", ""),
        (work_dir / "skill-private", "private/"),
    ]


async def _dispatch_inner(
    block: Mapping[str, Any],
    *,
    block_type: str,
    executor: Any,
    provider_api_format: str,
    stop_event_factory: Callable[[], Any],
    logger: Any,
    search_api_key: Optional[str] = None,
    subagent_runtime: Optional[Mapping[str, Any]] = None,
) -> Optional[AgentOperationResult]:
    args = dict(block.get("structured_args") or {})

    if block_type == "memory_search":
        from xgent_app.memory_store import MemoryStore
        try:
            store = MemoryStore(_resolve_memory_dir(executor))
            items = await asyncio.to_thread(
                store.search_memories,
                str(args.get("query") or block.get("body") or ""),
                scope=args.get("scope"),
                tags=args.get("tags"),
                limit=int(args.get("limit") or 8),
            )
            if not items:
                out = "[memory_search结果] 未检索到匹配的长期记忆。"
            else:
                lines = [f"[memory_search结果] 命中 {len(items)} 条长期记忆："]
                for idx, it in enumerate(items, 1):
                    key_tag = f" key={it.key}" if it.key else ""
                    pin_tag = " [置顶]" if it.pinned else ""
                    tags_str = f" tags={','.join(it.tags)}" if it.tags else ""
                    lines.append(f"{idx}. ({it.id} scope={it.scope}{key_tag}{pin_tag}{tags_str}) {it.content}")
                out = "\n".join(lines)
            return normalize_memory_result({"success": True, "output": out, "items": [i.to_dict() for i in items]}, kind="memory_search")
        except Exception as exc:
            logger.error(f"Agent memory_search 执行异常: {exc}")
            return failed_result("memory_search", f"[memory_search结果] 执行异常: {error_text(exc)}")

    if block_type == "memory_upsert":
        from xgent_app.memory_store import MemoryStore
        try:
            store = MemoryStore(_resolve_memory_dir(executor))
            action, item = await asyncio.to_thread(
                store.upsert_memory,
                str(args.get("content") or block.get("body") or ""),
                key=args.get("key"),
                scope=str(args.get("scope") or "global"),
                tags=args.get("tags"),
                pinned=bool(args.get("pinned", False)),
                importance=int(args.get("importance") or 3),
                ttl_seconds=args.get("ttl_seconds"),
            )
            action_cn = {"added": "已新增", "updated": "已合并更新", "noop": "已存在相同记忆（无需重复写入）"}.get(action, action)
            key_note = f" key={item.key}" if item.key else ""
            out = f"[memory_upsert结果] {action_cn}记忆 {item.id} (scope={item.scope}{key_note} pinned={item.pinned}): {item.content}"
            return normalize_memory_result({"success": True, "action": action, "item": item.to_dict(), "output": out}, kind="memory_upsert")
        except Exception as exc:
            logger.error(f"Agent memory_upsert 执行异常: {exc}")
            return failed_result("memory_upsert", f"[memory_upsert结果] 执行异常: {error_text(exc)}")

    if block_type == "memory_delete":
        from xgent_app.memory_store import MemoryStore
        try:
            ident = str(args.get("identifier") or block.get("body") or "").strip()
            store = MemoryStore(_resolve_memory_dir(executor))
            removed = await asyncio.to_thread(store.delete_memory, ident)
            if removed is None:
                return normalize_memory_result({"success": False, "output": f"[memory_delete结果] 未找到记忆: {ident}"}, kind="memory_delete")
            out = f"[memory_delete结果] 已删除记忆 {removed.id} (key={removed.key or '-'}): {removed.content[:120]}"
            return normalize_memory_result({"success": True, "output": out}, kind="memory_delete")
        except Exception as exc:
            logger.error(f"Agent memory_delete 执行异常: {exc}")
            return failed_result("memory_delete", f"[memory_delete结果] 执行异常: {error_text(exc)}")

    if block_type == "recall_history":
        from xgent_app.memory_store import recall_conversation_history
        from xgent_app.conversations import current_scope
        try:
            scope = current_scope(required=False)
            exclude_cid = None if args.get("include_current") else (scope.conversation_id if scope else None)
            work_dir = _resolve_system_dir(executor)
            db_candidates = [
                work_dir / "xgent_storage" / "xgent_memory.db",
                work_dir / "xgent_memory.db",
            ]
            db_path = next((p for p in db_candidates if p.is_file()), db_candidates[0])
            hits = await asyncio.to_thread(
                recall_conversation_history,
                db_path,
                str(args.get("query") or block.get("body") or ""),
                limit=int(args.get("limit") or 8),
                exclude_conversation_id=exclude_cid,
            )
            if not hits:
                out = "[recall_history结果] 未在历史会话中检索到相关记录。"
            else:
                lines = [f"[recall_history结果] 命中 {len(hits)} 条历史片段："]
                for idx, h in enumerate(hits, 1):
                    lines.append(f"{idx}. [会话: {h['conversation_name']} | {h['role']} | {h['timestamp']}]\n{h['snippet']}")
                out = "\n\n".join(lines)
            return normalize_recall_result({"success": True, "output": out, "hits": hits})
        except Exception as exc:
            logger.error(f"Agent recall_history 执行异常: {exc}")
            return failed_result("recall_history", f"[recall_history结果] 执行异常: {error_text(exc)}")

    if block_type == "load_skill":
        from xgent_app.skill_standard import load_skill_document
        try:
            target_name = str(args.get("name") or block.get("body") or "").strip()
            res = await asyncio.to_thread(load_skill_document, target_name, _resolve_skill_dirs(executor))
            if not res.get("success"):
                return normalize_skill_result({"success": False, "output": f"[load_skill结果] {res.get('error', '加载失败')}"})
            sk = res["skill"]
            header = [
                f"[load_skill结果] 已加载技能: {sk['name']} ({sk['format']} · {sk['logical_path']})",
                f"文件绝对路径: {sk['abs_path']}",
            ]
            if sk.get("allowed_tools"):
                header.append(f"声明允许工具: {', '.join(sk['allowed_tools'])}")
            if sk.get("scripts"):
                header.append("附带脚本:\n" + "\n".join(f"  - {p}" for p in sk["scripts"]))
            if sk.get("references"):
                header.append("参考文档:\n" + "\n".join(f"  - {p}" for p in sk["references"]))
            out = "\n".join(header) + "\n\n--- 技能完整说明 ---\n" + str(res.get("content") or "")
            return normalize_skill_result({"success": True, "skill": sk, "output": out})
        except Exception as exc:
            logger.error(f"Agent load_skill 执行异常: {exc}")
            return failed_result("load_skill", f"[load_skill结果] 执行异常: {error_text(exc)}")

    if block_type == "browse_web":
        from xgent_app.agent_browser import run_browser_action
        try:
            work_dir = _resolve_system_dir(executor)
            raw_res = await run_browser_action(
                action=str(args.get("action") or "goto"),
                url=str(args.get("url") or ""),
                selector=str(args.get("selector") or ""),
                value=str(args.get("value") or ""),
                wait_ms=int(args.get("wait_ms") or 1000),
                screenshot_dir=work_dir / "workspace",
                session_id=args.get("session_id"),
                keep_session=bool(args.get("keep_session", False)),
            )
            return normalize_browse_result(raw_res)
        except Exception as exc:
            logger.error(f"Agent browse_web 执行异常: {exc}")
            return failed_result("browse_web", f"[browse结果] 执行异常: {error_text(exc)}")

    if block_type == "mcp_search":
        from xgent_app.tool_calls import current_session
        from xgent_app.mcp_deferred import search_mcp_catalog
        session = current_session()
        mcp_tools = getattr(session, "mcp_tools", None) or {}
        hits = search_mcp_catalog(
            mcp_tools,
            str(args.get("query") or ""),
            server=args.get("server"),
            limit=int(args.get("limit") or 12),
        )
        if session is not None and hits:
            if not hasattr(session, "activated_mcp_tools"):
                session.activated_mcp_tools = set()
            for h in hits[:8]:
                session.activated_mcp_tools.add(h["wire_name"])
        if not hits:
            out = "[mcp_search结果] 未找到匹配的 MCP 工具。"
        else:
            lines = [f"[mcp_search结果] 命中 {len(hits)} 个 MCP 工具："]
            for h in hits:
                schema_str = json.dumps(h["parameters"], ensure_ascii=False)[:400]
                lines.append(f"- server={h['server']} tool={h['tool']} ({h['wire_name']}): {h['description']}\n  参数: {schema_str}")
            out = "\n".join(lines)
        return normalize_mcp_search_result({"success": True, "output": out, "tools": hits})

    if block_type in {"mcp", "mcp_call"}:
        from xgent_app.tool_calls import current_session
        session = current_session()
        snapshot = getattr(session, "mcp_snapshot", None) if session is not None else None
        try:
            raw_result = await run_mcp_block(
                block,
                snapshot=snapshot,
                stop_event=stop_event_factory(),
            )
        except Exception as exc:
            logger.error(f"Agent mcp 执行异常: {exc}")
            raw_result = failed_result(
                "mcp", f"[mcp结果] 执行异常: {error_text(exc)}"
            )
        return normalize_mcp_result(raw_result)

    if block_type in {"spawn_subagent", "subagent_status", "subagent_cancel", "subagent_delete", "subagent_report"}:
        from xgent_app.child_conversations import build_subagent_callback_task, descendant_ids, format_formal_subagent_report
        from xgent_app.conversations import current_scope, get_conversations
        scope = current_scope(required=False)
        if scope is None:
            return failed_result(block_type, f"[{block_type}结果] 当前上下文不支持原生子代理（缺少会话作用域）。")
        rt = dict(subagent_runtime or {})
        has_structured = isinstance(block.get("structured_args"), dict)
        try:
            manager = get_conversations()
            db = await manager.factory()

            if block_type == "spawn_subagent":
                prompt_text = str((args.get("prompt") if has_structured else block.get("body")) or "").strip()
                target_cid = str(args.get("conversation_id") or "").strip() or None
                sub_name = str(args.get("name") or "").strip() or None
                role_arg = str(args.get("role") or "").strip().lower() or None
                raw_auto_notify = args.get("auto_notify", True)
                auto_notify = True if raw_auto_notify is None else bool(raw_auto_notify)
                request_id = uuid.uuid4().hex
                callback = None
                if auto_notify:
                    chat_id = rt.get("chat_id")
                    if chat_id is None:
                        chat_id = scope.telegram_chat_id or 0
                    callback = build_subagent_callback_task(
                        parent_id=scope.conversation_id,
                        request_id=request_id,
                        prompt_text=prompt_text,
                        chat_id=int(chat_id or 0),
                        name=sub_name,
                        timezone=rt.get("timezone"),
                    )
                require_report = bool(rt.get("require_report", True))
                job = await db.submit_conversation_job(
                    scope.conversation_id,
                    prompt_text,
                    request_id=request_id,
                    conversation_id=target_cid,
                    name=sub_name,
                    generation=scope.generation,
                    callback=callback,
                    role=role_arg,
                    require_report=require_report,
                )
                activate_trigger = rt.get("activate_trigger")
                if callback is not None and callable(activate_trigger):
                    with contextlib.suppress(Exception):
                        await activate_trigger(callback, recovery=False)
                with contextlib.suppress(Exception):
                    await manager.poll_once()
                action_label = "已向已有子智能体追加后续任务" if target_cid else "已创建并入队子代理任务"
                notify_line = (
                    f"自动回传: 已开启（trigger_task_id={job['trigger_task_id']}，完成后自动回报主对话）"
                    if job.get("trigger_task_id")
                    else "自动回传: 已关闭（需手动调用 check_subagent 查询结果）"
                )
                out = (
                    f"[spawn_subagent结果] {action_label}\n"
                    f"request_id: {job['id']}\n"
                    f"子对话 ID: {job['conversation_id']}\n"
                    f"路由角色: {job.get('role') or 'subagent'}\n"
                    f"状态: {job['status']}\n"
                    f"{notify_line}"
                )
                return normalize_subagent_result(
                    {"success": True, "job": dict(job), "reused_conversation": bool(target_cid), "output": out},
                    kind="spawn_subagent",
                )

            if block_type == "subagent_report":
                if not scope.owner_conversation_id:
                    return failed_result(block_type, "[report_to_parent结果] 仅子智能体对话允许调用 report_to_parent。")
                stage = str(args.get("stage") or "final").strip().lower()
                default_status = "running" if stage == "progress" else "completed"
                rep_status = str(args.get("status") or default_status).strip().lower()
                summary = str((args.get("summary") if has_structured else block.get("body")) or "").strip()
                details = str(args.get("details") or "").strip()
                blockers = str(args.get("blockers") or "").strip()
                artifacts = args.get("artifacts") if isinstance(args.get("artifacts"), list) else []
                active_job = await db.resolve_active_child_job(scope.conversation_id, scope.run_id)
                if active_job is None:
                    return failed_result(block_type, "[report_to_parent结果] 未找到当前子对话关联的委派任务记录，无法投递报告。")
                saved = await db.record_job_report(
                    job_id=active_job["id"],
                    parent_conversation_id=active_job["parent_conversation_id"],
                    conversation_id=scope.conversation_id,
                    run_id=scope.run_id,
                    stage=stage,
                    status=rep_status,
                    summary=summary,
                    details=details,
                    artifacts=artifacts,
                    blockers=blockers,
                )
                if stage == "progress":
                    deliver_progress = rt.get("deliver_progress")
                    if callable(deliver_progress):
                        child_session = await db.get_session(scope.conversation_id)
                        child_name = (child_session or {}).get("name") or scope.name or scope.conversation_id
                        with contextlib.suppress(Exception):
                            await deliver_progress(
                                active_job["parent_conversation_id"],
                                child_id=scope.conversation_id,
                                child_name=child_name,
                                request_id=active_job["id"],
                                report=saved,
                            )
                    out = (
                        f"[report_to_parent结果] 已向父对话发送阶段进度汇报（stage=progress, status={saved['status']}）\n"
                        f"摘要: {saved['summary']}\n"
                        f"请继续推进任务；完成、失败或受阻时务必调用 report_to_parent(stage=\"final\", ...) 正式交卷。"
                    )
                    return normalize_subagent_result(
                        {"success": True, "report": saved, "final_report": False, "summary": saved["summary"], "output": out},
                        kind="subagent_report",
                    )
                formatted = format_formal_subagent_report(saved)
                out = (
                    f"[report_to_parent结果] 正式最终报告已登记（request_id={active_job['id']}, status={saved['status']}），"
                    f"将自动回传父对话并结束本轮。\n{formatted}"
                )
                return normalize_subagent_result(
                    {"success": True, "report": saved, "final_report": True, "summary": saved["summary"], "output": out},
                    kind="subagent_report",
                )

            if block_type == "subagent_cancel":
                req_id = str((args.get("request_id") if has_structured else block.get("body")) or "").strip()
                if not req_id:
                    return failed_result(block_type, "[cancel_subagent结果] 缺少必填参数 request_id。")
                reason = str(args.get("reason") or "父对话主动中止子智能体任务").strip()
                before = await db.conversation_job_result(req_id, scope.conversation_id, include_content=False, _allow_invalid=True)
                cancelled = await db.cancel_conversation_job(req_id, scope.conversation_id, reason=reason)
                if before.get("run_id"):
                    with contextlib.suppress(Exception):
                        await manager.request_stop(before["run_id"], cancelled["conversation_id"], reason="cancel_subagent")
                cancel_trigger = rt.get("cancel_trigger")
                if cancelled.get("trigger_task_id") and callable(cancel_trigger):
                    with contextlib.suppress(Exception):
                        await cancel_trigger(cancelled["trigger_task_id"])
                with contextlib.suppress(Exception):
                    await manager.poll_once()
                out = (
                    f"[cancel_subagent结果] 已中止子代理任务\n"
                    f"request_id: {req_id}\n"
                    f"子对话 ID: {cancelled['conversation_id']}\n"
                    f"状态: {cancelled['status']}\n"
                    f"原因: {reason}"
                )
                return normalize_subagent_result({"success": True, "job": dict(cancelled), "output": out}, kind="subagent_cancel")

            if block_type == "subagent_delete":
                target_cid = str((args.get("conversation_id") if has_structured else block.get("body")) or "").strip()
                completed_only = bool(args.get("completed_only"))
                if not target_cid and not completed_only:
                    return failed_result(
                        block_type,
                        "[delete_subagent结果] 请指定 conversation_id（删除单个子对话）或传 completed_only=true（批量清理已结束子对话）。",
                    )
                delete_fn = rt.get("delete_conversation")
                cancel_trigger = rt.get("cancel_trigger")

                async def _delete_one_child(cid: str) -> dict:
                    if callable(delete_fn):
                        return await delete_fn(cid)
                    info = await db.conversation_delete_info(cid)
                    await db.begin_conversation_delete(cid)
                    conn = await db._get_conn()
                    desc = await descendant_ids(conn, cid)
                    for sub_id in reversed(desc):
                        await db.finish_conversation_delete(sub_id)
                    if callable(cancel_trigger):
                        for t in await db.list_trigger_tasks(active_only=False):
                            if t.get("conversation_id") == cid:
                                with contextlib.suppress(Exception):
                                    await cancel_trigger(t["id"])
                    await db.finish_conversation_delete(cid)
                    with contextlib.suppress(Exception):
                        await manager.poll_once()
                    return {"ok": True, "deleting": False, "deleted_conversation_ids": info["conversation_ids"]}

                if target_cid:
                    child = await db.get_session(target_cid)
                    if not child or child.get("deleting") or child.get("owner_conversation_id") != scope.conversation_id:
                        return failed_result(
                            block_type,
                            f"[delete_subagent结果] 拒绝删除：目标 {target_cid} 不是当前父对话名下的可用子对话。",
                        )
                    child_name = child.get("name") or target_cid
                    del_res = await _delete_one_child(target_cid)
                    deleted_ids = list(del_res.get("deleted_conversation_ids") or [target_cid])
                    out = (
                        f"[delete_subagent结果] 已删除子智能体对话\n"
                        f"名称: {child_name}\n"
                        f"子对话 ID: {target_cid}\n"
                        f"清理会话数: {len(deleted_ids)}"
                        + ("（后台正在收尾停止任务）" if del_res.get("deleting") else "")
                    )
                    return normalize_subagent_result(
                        {"success": True, "deleted_conversation_ids": deleted_ids, "output": out},
                        kind="subagent_delete",
                    )

                children = await db.list_child_conversations(scope.conversation_id, limit=100)
                active_statuses = {"running", "pending", "queued", "waiting_form"}
                deleted_items = []
                skipped_active = []
                for item in children:
                    cid = item["conversation_id"]
                    is_active = bool(item.get("running")) or item.get("latest_status") in active_statuses
                    if is_active:
                        skipped_active.append(item)
                        continue
                    del_res = await _delete_one_child(cid)
                    deleted_items.append({
                        "conversation_id": cid,
                        "name": item["name"],
                        "deleted_conversation_ids": list(del_res.get("deleted_conversation_ids") or [cid]),
                    })
                if not deleted_items:
                    out = (
                        f"[delete_subagent结果] 没有可清理的已结束子对话"
                        f"（跳过运行中/排队中 {len(skipped_active)} 个）。"
                    )
                else:
                    lines = [
                        f"[delete_subagent结果] 已批量清理 {len(deleted_items)} 个已结束子智能体"
                        f"（跳过运行中/排队中 {len(skipped_active)} 个）："
                    ]
                    for entry in deleted_items:
                        lines.append(f"- {entry['name']} ({entry['conversation_id']})")
                    out = "\n".join(lines)
                return normalize_subagent_result(
                    {
                        "success": True,
                        "deleted": deleted_items,
                        "skipped_active": len(skipped_active),
                        "output": out,
                    },
                    kind="subagent_delete",
                )

            req_id = str((args.get("request_id") if has_structured else block.get("body")) or "").strip()
            conv_id = str(args.get("conversation_id") or "").strip()
            list_all = bool(args.get("list_all")) or (not req_id and not conv_id)
            include_latest = bool(args.get("include_latest"))

            if list_all:
                items = await db.list_child_conversations(scope.conversation_id)
                if not items:
                    out = "[check_subagent结果] 当前对话下暂无子智能体。"
                else:
                    lines = [f"[check_subagent结果] 当前对话下共有 {len(items)} 个子智能体："]
                    for idx, item in enumerate(items, start=1):
                        notify_flag = f"auto_notify={item['trigger_task_id']}" if item.get("trigger_task_id") else "manual"
                        lines.append(
                            f"{idx}. {item['name']} | conversation_id={item['conversation_id']} "
                            f"| latest_request_id={item.get('latest_request_id') or '-'} "
                            f"| 状态={item['latest_status']} | 角色={item['role']} | {notify_flag}"
                        )
                    out = "\n".join(lines)
                return normalize_subagent_result({"success": True, "children": items, "output": out}, kind="subagent_status")

            if conv_id and not req_id:
                recent = await db.list_child_recent_messages(conv_id, scope.conversation_id, limit=6)
                msgs = recent["messages"]
                lines = [
                    f"[check_subagent结果] 子对话最新消息（{recent['name']} / {conv_id}，共 {len(msgs)} 条）："
                ]
                for msg in msgs:
                    preview = str(msg.get("text") or "").strip()[:1200]
                    lines.append(f"- [{msg['role']}/{msg['msg_type']} #{msg['record_id']}] {preview or '(空)'}")
                if not msgs:
                    lines.append("(暂无可见消息)")
                out = "\n".join(lines)
                return normalize_subagent_result({"success": True, "recent": recent, "output": out}, kind="subagent_status")

            res = await db.conversation_job_result(req_id, scope.conversation_id)
            formal_text = str(res.get("formal_report_text") or "").strip()[:6000]
            reply_preview = str(res.get("reply") or "").strip()[:6000]
            finish_note = str(res.get("finish_note") or "").strip()[:1000]
            progress_items = res.get("progress_reports") or []
            lines = [
                f"[check_subagent结果] request_id={req_id}",
                f"子对话 ID: {res.get('conversation_id')} · 路由角色: {res.get('role') or 'subagent'}",
                f"状态: {res.get('status')} · 完成: {res.get('complete')} · 成功: {res.get('ok')} · 汇报协议: {res.get('report_protocol')}",
            ]
            if res.get("report_missing"):
                if res.get("require_report"):
                    lines.append("⚠️ 警告: 子智能体已停止运行，但未调用 report_to_parent 提交正式最终报告（可能中途崩溃、超轮次或忘记交卷）！")
                else:
                    lines.append("⚠️ 警告: 子智能体已停止运行，但未输出任何最终汇报（可能中途崩溃、超轮次或遗漏汇报）！")
            if res.get("error"):
                lines.append(f"失败/告警原因: {res.get('error')}")
            if formal_text:
                lines.append(f"正式报告 (report_to_parent):\n{formal_text}")
            elif reply_preview:
                header = "子对话残余文本（非正式报告）" if res.get("report_missing") else "子代理回复"
                lines.append(f"{header}:\n{reply_preview}")
            elif finish_note:
                lines.append(f"子代理收尾说明 (finish_task):\n{finish_note}")
            else:
                lines.append("子代理回复:\n(尚无回复)")
            if progress_items:
                lines.append(f"阶段进展记录（共 {len(progress_items)} 条）:")
                for p in progress_items[-5:]:
                    lines.append(f"- [{p.get('status') or 'running'}] {str(p.get('summary') or '')[:300]}")
            err_items = res.get("errors") or []
            if err_items:
                lines.append(f"错误记录（{len(err_items)} 条）:")
                for err in err_items[-3:]:
                    prefix = "[中间报错] " if err.get("intermediate") else ""
                    lines.append(f"- {prefix}{str(err.get('text') or '')[:400]}")
            media_items = res.get("media") or []
            if media_items:
                lines.append("关联产物/媒体:")
                for m in media_items[:8]:
                    lines.append(f"- {m.get('artifact_path') or m.get('path') or m.get('filename')}")
            tool_items = res.get("tool_results") or []
            if tool_items and (not reply_preview or not res.get("ok")):
                lines.append(f"最近工具输出（共 {len(tool_items)} 条）:")
                for item in tool_items[-3:]:
                    lines.append(f"- [{item.get('kind') or 'tool'}] {str(item.get('text') or '')[:400]}")
            recent_payload = None
            if include_latest and res.get("conversation_id"):
                recent_payload = await db.list_child_recent_messages(res["conversation_id"], scope.conversation_id, limit=6)
                lines.append(f"\n[子对话最近消息（含后续回合/人工介入，共 {len(recent_payload['messages'])} 条）]")
                for msg in recent_payload["messages"]:
                    lines.append(f"- [{msg['role']}/{msg['msg_type']} #{msg['record_id']}] {str(msg.get('text') or '').strip()[:800]}")
            out = "\n".join(lines)
            payload = {"success": True, "result": res, "output": out}
            if recent_payload is not None:
                payload["recent"] = recent_payload
            return normalize_subagent_result(payload, kind="subagent_status")
        except Exception as exc:
            logger.error(f"Agent {block_type} 执行异常: {exc}")
            return failed_result(block_type, f"[{block_type}结果] 执行异常: {error_text(exc)}")

    if block_type == "read":
        # read-x 只在正文写路径（围栏行 read-x:/path 写法已在解析层取消），
        # 故 block['path'] 恒为空——不再保留那条死分支。
        read_path = block["body"]
        try:
            _, range_part = executor._split_read_range(read_path)
            if range_part:
                raw_result = await executor.read_file_ranged(read_path, provider_api_format)
            else:
                raw_result = await executor.read_path_for_model(
                    read_path, provider_api_format
                )
        except Exception as exc:
            logger.error(f"Agent读取路径失败: {read_path} ({exc})")
            notice = f"[read结果] 读取失败: {read_path}。错误: {error_text(exc)}"
            raw_result = {
                "notice": notice,
                "message": {"role": "user", "content": notice},
            }
        return normalize_read_result(raw_result)

    if block_type == "edit":
        try:
            raw_result = await executor.edit_file(block["body"], explicit_path=block.get("path", ""),
                **({'native_edit': block['native_edit']} if 'native_edit' in block else {}))
        except Exception as exc:
            logger.error(f"Agent edit 执行异常: {exc}")
            raw_result = failed_result(
                "edit", f"[edit结果] 执行异常: {error_text(exc)}"
            )
        return normalize_edit_result(raw_result)

    if block_type == "grep":
        try:
            raw_result = await executor.grep_search(block["body"])
        except Exception as exc:
            logger.error(f"Agent grep 执行异常: {exc}")
            raw_result = failed_result(
                "grep", f"[grep结果] 执行异常: {error_text(exc)}"
            )
        return normalize_grep_result(raw_result)

    if block_type == "search":
        try:
            raw_result = await run_search(block["body"], search_api_key)
        except Exception as exc:
            logger.error(f"Agent search 执行异常: {exc}")
            raw_result = failed_result(
                "search", f"[search结果] 执行异常: {error_text(exc)}"
            )
        return normalize_search_result(raw_result)

    if block_type == "fetch":
        try:
            raw_result = await run_fetch(block["body"], search_api_key)
        except Exception as exc:
            logger.error(f"Agent fetch 执行异常: {exc}")
            raw_result = failed_result(
                "fetch", f"[fetch结果] 执行异常: {error_text(exc)}"
            )
        return normalize_fetch_result(raw_result)

    if block_type == "intel":
        raw_body = str(block.get("body") or "").strip()
        try:
            argv = shlex.split(raw_body)
        except ValueError as exc:
            return failed_result(
                "intel", f"[intel结果] 参数解析失败（引号不匹配？）: {error_text(exc)}"
            )
        if not argv:
            return failed_result(
                "intel",
                "[intel结果] 缺少子命令。可用: " + ", ".join(sorted(INTEL_SUBCOMMANDS)),
            )
        if argv[0] not in INTEL_SUBCOMMANDS:
            return failed_result(
                "intel",
                f"[intel结果] 不支持的子命令 '{argv[0]}'。可用: "
                + ", ".join(sorted(INTEL_SUBCOMMANDS)),
            )
        try:
            # run_intel 是同步 CPU 活（AST 解析、git 调用），丢线程池防阻塞事件循环。
            intel_root = executor.current_work_dir() if hasattr(executor, "current_work_dir") else None
            output = await asyncio.to_thread(run_intel, argv, root_dir=intel_root)
        except Exception as exc:
            logger.error(f"Agent intel 执行异常: {exc}")
            return failed_result(
                "intel", f"[intel结果] 执行异常: {error_text(exc)}"
            )
        if len(output) > _INTEL_OUTPUT_LIMIT:
            output = (
                output[:_INTEL_OUTPUT_LIMIT]
                + f"\n\n[intel 输出过长，已截断至 {_INTEL_OUTPUT_LIMIT} 字符；"
                "可用更精确的子命令（如 context <符号> / outline <文件>）缩小范围]"
            )
        return normalize_intel_result(
            {"success": True, "output": f"[intel结果] {argv[0]}\n{output}"}
        )

    try:
        raw_result = await executor.run_command(block["body"], stop_event_factory())
    except Exception as exc:
        logger.error(f"Agent run 执行异常: {exc}")
        raw_result = failed_result(
            "run", f"[run结果] 执行异常: {error_text(exc)}"
        )
    return normalize_run_result(raw_result)
