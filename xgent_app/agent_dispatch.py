"""Dispatch and execute dependency-light Agent protocols.

Only executor selection, exception normalization, and result normalization live
here.  Telegram delivery, persistence, and Agent-loop control remain separate.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

import asyncio
import json
import os
import shlex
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
    "spawn_subagent", "subagent_status",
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


def _resolve_memory_dir(executor: Any) -> Path:
    work_dir = executor.current_work_dir() if hasattr(executor, "current_work_dir") else os.getcwd()
    return Path(work_dir) / "memory"


def _resolve_skill_dirs(executor: Any) -> list[tuple[Path, str]]:
    work_dir = Path(executor.current_work_dir() if hasattr(executor, "current_work_dir") else os.getcwd())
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
            work_dir = Path(executor.current_work_dir() if hasattr(executor, "current_work_dir") else os.getcwd())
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
            work_dir = Path(executor.current_work_dir() if hasattr(executor, "current_work_dir") else os.getcwd())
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

    if block_type in {"spawn_subagent", "subagent_status"}:
        from xgent_app.conversations import current_scope, get_conversations
        scope = current_scope(required=False)
        if scope is None:
            return failed_result(block_type, f"[{block_type}结果] 当前上下文不支持原生子代理（缺少会话作用域）。")
        try:
            db = await get_conversations().factory()
            if block_type == "spawn_subagent":
                prompt_text = str(args.get("prompt") or block.get("body") or "")
                job = await db.submit_conversation_job(
                    scope.conversation_id,
                    prompt_text,
                    name=args.get("name"),
                    generation=scope.generation,
                )
                out = (
                    f"[spawn_subagent结果] 已创建并入队子代理任务\n"
                    f"request_id: {job['id']}\n"
                    f"子对话 ID: {job['conversation_id']}\n"
                    f"状态: {job['status']}"
                )
                return normalize_subagent_result({"success": True, "job": dict(job), "output": out}, kind="spawn_subagent")
            req_id = str(args.get("request_id") or block.get("body") or "").strip()
            res = await db.conversation_job_result(req_id, scope.conversation_id)
            reply_preview = str(res.get("reply") or "")[:4000]
            out = (
                f"[check_subagent结果] request_id={req_id}\n"
                f"状态: {res.get('status')} · 完成: {res.get('complete')}\n"
                f"子代理回复:\n{reply_preview or '(尚无回复)'}"
            )
            return normalize_subagent_result({"success": True, "result": res, "output": out}, kind="subagent_status")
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
            output = await asyncio.to_thread(run_intel, argv)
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
