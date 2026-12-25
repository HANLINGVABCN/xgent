"""后台触发任务命令执行与 AI 回执投递 Mixin。

从 `xgent_app/sections/shell_triggers.py` 拆出，由 `SelfTriggerManager` 继承并通过 `cls._ns`
访问共享 section 命名空间符号。
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import html
import json
import logging
import os
import re
import subprocess
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from xgent_app.agent_status import AgentTurnOrigin
from xgent_app.error_reporting import error_text
from xgent_app.shell_heuristics import terminate_async_process
from xgent_app.text_utils import clip_middle_text
from xgent_app.trigger_expr import (
    TriggerConditionExpression,
    _SelfTriggerContext,
    _SelfTriggerUpdate,
)

_fallback_logger = logging.getLogger(__name__)


class SelfTriggerDeliveryMixin:
    """触发器命令子进程执行、输出流落盘及结果卡片/AI 回执投递。"""

    @classmethod
    async def _run_trigger_command(cls, task: Dict[str, Any], run_id: str) -> Dict[str, Any]:
        logger = cls._ns.get('logger', _fallback_logger)
        AgentCommandBlacklist = cls._ns['AgentCommandBlacklist']
        AgentExecutor = cls._ns['AgentExecutor']
        COMMAND_OUTPUT_DIR = cls._ns['COMMAND_OUTPUT_DIR']
        SECRET_STORE = cls._ns['SECRET_STORE']
        to_display_path = cls._ns['to_display_path']

        command = task['command'].strip()
        blocked, pattern = AgentCommandBlacklist.check(command)
        if blocked:
            logger.warning(
                f"触发器命令被黑名单拦截，命中规则: {pattern} | 命令: {command[:200]}"
            )
            return {
                'status': 'failed', 'trigger_reason': 'blacklist',
                'matched_conditions': [], 'exit_code': -1, 'output': '',
                'output_path': None,
                'error': cls._ns['BLACKLIST_BLOCKED_NOTICE'],
            }
        command = AgentExecutor.map_command_paths(command)

        condition = TriggerConditionExpression(task['condition_expr']) if task.get('condition_expr') else None
        now = datetime.now()
        output_dir = os.path.join(COMMAND_OUTPUT_DIR, now.strftime('%Y-%m-%d'))
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, f"trigger_{task['id']}_{run_id}.txt")
        cls._process_output_paths[task['id']] = output_path
        captured_parts: List[str] = []
        captured_length = 0
        output_truncated = False
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        matched = False

        kwargs: Dict[str, Any] = {}
        if os.name != 'nt':
            kwargs['start_new_session'] = True
            kwargs['executable'] = '/bin/bash'
        else:
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)

        process = await asyncio.create_subprocess_shell(
            command,
            cwd=AgentExecutor.current_work_dir(),
            env={
                **os.environ,
                **SECRET_STORE.environment(task['conversation_id']),
                'LANG': 'en_US.UTF-8',
                'XGENT_CHAT_ID': str(task['chat_id']),
                'XGENT_CONVERSATION_ID': str(task['conversation_id']),
                'XGENT_WORK_DIR': AgentExecutor.current_work_dir(),
            },
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **kwargs,
        )
        cls._processes[task['id']] = process
        written_file_bytes = 0
        file_truncated = False
        file_limit = max(4096, int(getattr(cls, 'MAX_OUTPUT_FILE_BYTES', 50 * 1024 * 1024)))
        pending_writes: List[str] = []
        pending_bytes = 0

        def _flush_file(handle, parts: List[str]) -> None:
            if parts:
                handle.write(''.join(parts))

        try:
            with open(output_path, 'w', encoding='utf-8', errors='replace') as output_file:
                header_text = (
                    f"Command:\n{command}\n\n"
                    f"Started at: {datetime.now().isoformat(timespec='seconds')}\n\nOutput:\n"
                )
                await asyncio.to_thread(output_file.write, header_text)
                if process.stdout is None:
                    raise RuntimeError('触发器子进程没有可读的 stdout')
                while True:
                    # 触发器命令没有时间上限（见类头说明）：读到自然 EOF 或条件命中
                    # 为止，不设死线，不因耗时杀任务。
                    chunk = await process.stdout.read(4096)
                    if not chunk:
                        break
                    text_chunk = decoder.decode(chunk)
                    if not file_truncated:
                        chunk_size = len(text_chunk.encode('utf-8', errors='replace'))
                        if written_file_bytes + chunk_size <= file_limit:
                            pending_writes.append(text_chunk)
                            pending_bytes += chunk_size
                            written_file_bytes += chunk_size
                        else:
                            file_truncated = True
                            pending_writes.append(
                                f"\n\n[触发器存档输出已达 {file_limit // (1024 * 1024) or 1}MB 上限，后续输出已省略写入磁盘]\n"
                            )
                            await asyncio.to_thread(_flush_file, output_file, pending_writes)
                            pending_writes.clear()
                            pending_bytes = 0
                        if pending_bytes >= 65536:
                            await asyncio.to_thread(_flush_file, output_file, pending_writes)
                            pending_writes.clear()
                            pending_bytes = 0
                    if captured_length < cls.MAX_CAPTURE_CHARS:
                        remaining = cls.MAX_CAPTURE_CHARS - captured_length
                        captured_parts.append(text_chunk[:remaining])
                        captured_length += min(len(text_chunk), remaining)
                        if len(text_chunk) > remaining:
                            output_truncated = True
                    else:
                        output_truncated = True
                    if condition and not matched and condition.feed(text_chunk):
                        matched = True
                        await terminate_async_process(process)
                final_text = decoder.decode(b'', final=True)
                if final_text:
                    if not file_truncated:
                        pending_writes.append(final_text)
                    if captured_length < cls.MAX_CAPTURE_CHARS:
                        captured_parts.append(final_text[:cls.MAX_CAPTURE_CHARS - captured_length])
                await process.wait()
                pending_writes.append(
                    f"\n\nFinished at: {datetime.now().isoformat(timespec='seconds')}\nExit code: {process.returncode}\n"
                )
                await asyncio.to_thread(_flush_file, output_file, pending_writes)
                pending_writes.clear()
        finally:
            if cls._processes.get(task['id']) is process:
                cls._processes.pop(task['id'], None)

        output = ''.join(captured_parts).strip() or '(无输出)'
        if output_truncated:
            output += f"\n\n[输出过长，内存结果仅保留前 {cls.MAX_CAPTURE_CHARS} 字符；完整输出见文件]"
        matched_conditions = condition.matched_literals() if condition else []
        exit_code = process.returncode if process.returncode is not None else -1
        if condition:
            status = 'condition_matched' if matched else 'condition_unmatched'
            trigger_reason = 'condition_matched' if matched else 'process_exited_before_condition'
            error = None if matched else '进程已退出，但条件表达式未满足'
        else:
            status = 'completed' if exit_code == 0 else 'failed'
            trigger_reason = 'process_exit'
            error = None if exit_code == 0 else f'命令退出码为 {exit_code}'
        if status in {'failed', 'condition_unmatched'}:
            output = error_text(output)
            error = error_text(error) if error else None
        return {
            'status': status,
            'trigger_reason': trigger_reason,
            'matched_conditions': matched_conditions,
            'exit_code': exit_code,
            'output': output,
            'output_path': to_display_path(output_path),
            'error': error,
        }

    @classmethod
    def _schedule_delivery(cls, run_id: str, task_id: str):
        if cls._stopping or run_id in cls._delivery_run_ids:
            return
        cls._delivery_run_ids.add(run_id)
        import contextvars
        # A future receipt must not inherit the registering turn's cancellation,
        # model session, presentation or menu callback context.
        execution_task = asyncio.create_task(cls._deliver_run(run_id), context=contextvars.Context())
        cls._execution_tasks.add(execution_task)
        cls._delivery_tasks_by_task.setdefault(task_id, set()).add(execution_task)

        def cleanup(done_task: asyncio.Task):
            cls._execution_tasks.discard(done_task)
            cls._delivery_run_ids.discard(run_id)
            task_deliveries = cls._delivery_tasks_by_task.get(task_id)
            if task_deliveries is not None:
                task_deliveries.discard(done_task)
                if not task_deliveries:
                    cls._delivery_tasks_by_task.pop(task_id, None)

        execution_task.add_done_callback(cleanup)

    @classmethod
    async def _deliver_run(cls, run_id: str):
        logger = cls._ns.get('logger', _fallback_logger)
        BotMemoryDB = cls._ns['BotMemoryDB']
        conversation_operation = cls._ns['conversation_operation']
        current_scope = cls._ns['current_scope']
        get_conversations = cls._ns['get_conversations']
        ConversationError = cls._ns['ConversationError']

        db = await BotMemoryDB.get_instance()
        run = await db.get_trigger_run(run_id)
        if run is None:
            return
        task = await db.get_trigger_task(run['task_id'])
        if task is None:
            return
        child_job = await db.conversation_job_for_trigger(task['id'])
        if child_job is not None and not await db.conversation_job_valid(child_job):
            await db.finish_trigger_run(run_id, delivered_at=time.time())
            return
        if task['status'] == 'cancelled':
            return
        try:
            from xgent_app.interaction import interaction
            with interaction('task', 'notification'):
                async with conversation_operation(
                    task['conversation_id'],
                    execution=True,
                    wait=True,
                    allow_archived=True,
                    fresh=True,
                ):
                    scope = current_scope()
                    logger.info(
                        'trigger 回执接入 run=%s task=%s conversation=%s stop_set=%s',
                        run_id, task['id'], scope.conversation_id, get_conversations().runtime().stop.is_set(),
                    )
                    await cls._deliver_run_inner(run_id)
        except ConversationError:
            return  # Deleted conversations must never wake or retarget a task.
        except Exception as exc:
            logger.error(f'trigger 回执 {run_id} 投递异常，保留未送达状态', exc_info=True)
            await db.defer_trigger_delivery(run_id, str(exc))

    @classmethod
    async def _deliver_run_inner(cls, run_id: str):
        logger = cls._ns.get('logger', _fallback_logger)
        BotMemoryDB = cls._ns['BotMemoryDB']
        current_scope = cls._ns['current_scope']
        get_conversations = cls._ns['get_conversations']
        build_trigger_delivery_bot = cls._ns['build_trigger_delivery_bot']
        GlobalRecorder = cls._ns['GlobalRecorder']
        MessageType = cls._ns['MessageType']
        publish_saved_reply = cls._ns['publish_saved_reply']
        process_conversation = cls._ns['process_conversation']

        db = await BotMemoryDB.get_instance()
        from xgent_app.conversation_branching import record_operation
        await record_operation(db, 'trigger', 'unknown', {'run_id': run_id})
        run = await db.get_trigger_run(run_id)
        if run is None or run.get('delivered_at') is not None or run.get('finished_at') is None:
            return
        task = await db.get_trigger_task(run['task_id'])
        if task is None:
            return
        child_job = await db.conversation_job_for_trigger(task['id'])
        if child_job is not None and not await db.conversation_job_valid(child_job):
            await db.finish_trigger_run(run_id, delivered_at=time.time())
            return
        if task['status'] == 'cancelled':
            await db.finish_trigger_run(run_id, delivered_at=time.time())
            return
        if not await db.claim_trigger_run_delivery(run_id, time.time()):
            logger.info(f'trigger run {run_id} 已由其他投递协程领取，跳过重复投递')
            return
        await db.finish_trigger_run(run_id, delivery_conversation_run_id=current_scope().run_id)

        matched_conditions: List[str] = []
        with contextlib.suppress(Exception):
            matched_conditions = json.loads(run.get('matched_conditions') or '[]')
        reason_text = {
            'condition_matched': '输出条件已经满足',
            'process_exited_before_condition': '进程已退出，但输出条件未完全满足',
            'process_exit': '后台命令已经结束',
            'execution_error': '后台命令执行异常',
            'blacklist': '后台命令被安全策略拦截',
            'recovery': 'Bot 重启后恢复执行的后台命令已经结束',
            'cron': 'cron 后台命令本次运行已经结束',
            'cron_misfire': 'Bot 启动后补跑了一次错过的 cron 任务',
        }.get(run.get('trigger_reason'), str(run.get('trigger_reason') or '后台任务已产生结果'))
        output_text = clip_middle_text(str(run.get('output') or '(无输出)'), 24000, '后台输出')
        original_request = clip_middle_text(str(task.get('origin_user_text') or '(未记录)'), 4000, '原始请求')
        task_summary = cls._build_task_summary(task)
        condition_text = task.get('condition_expr') or '(无；命令退出即完成)'
        matched_text = ', '.join(matched_conditions) if matched_conditions else '(无)'
        warning_statuses = {'failed', 'condition_unmatched', 'interrupted'}
        subagent_payload = None
        if child_job is not None:
            try:
                subagent_payload = await db.conversation_job_result(
                    child_job['id'], child_job['parent_conversation_id'], include_content=True,
                )
            except Exception as exc:
                logger.warning(f"读取子智能体回执详情失败 {child_job['id']}: {exc}")

        if child_job is not None and isinstance(subagent_payload, dict):
            child_session = await db.get_session(child_job['conversation_id'])
            child_label = (child_session or {}).get('name') or child_job['conversation_id']
            job_status = str(subagent_payload.get('status') or 'unknown')
            report_missing = bool(subagent_payload.get('report_missing'))
            report_status = str(subagent_payload.get('report_status') or job_status)
            report_protocol = str(subagent_payload.get('report_protocol') or 'none')
            is_subagent_failure = (
                not subagent_payload.get('ok')
                or report_missing
                or report_status in {'failed', 'blocked', 'missing'}
                or run.get('status') in warning_statuses
                or bool(run.get('error'))
            )
            formal_report = subagent_payload.get('report')
            formal_report_text = str(subagent_payload.get('formal_report_text') or '').strip()
            progress_items = subagent_payload.get('progress_reports') or []
            reply_raw = str(subagent_payload.get('reply') or '').strip()
            finish_note = str(subagent_payload.get('finish_note') or '').strip()
            # When the subagent submitted a formal report via report_to_parent, deliver ONLY
            # that clean structured report (no duplicated tables or child chat chatter).
            if formal_report_text:
                effective_reply = formal_report_text
            else:
                effective_reply = reply_raw or finish_note
            reply_clipped = clip_middle_text(effective_reply, 22000, '子智能体汇报') if effective_reply else ''
            err_items = subagent_payload.get('errors') or []
            err_lines = [
                f"- {'[中间报错] ' if e.get('intermediate') else ''}{clip_middle_text(str(e.get('text') or ''), 600, '错误')}"
                for e in err_items[-5:]
            ]
            tool_items = subagent_payload.get('tool_results') or []
            tool_lines = [
                f"- [{t.get('kind') or 'tool'}] {clip_middle_text(str(t.get('text') or ''), 500, '工具输出')}"
                for t in tool_items[-5:]
            ]
            media_items = subagent_payload.get('media') or []
            media_lines = [
                f"- {m.get('artifact_path') or m.get('path') or m.get('filename') or '(未知媒体)'}"
                for m in media_items[:10]
            ]
            progress_lines = [
                f"- [{p.get('status') or 'running'}] {clip_middle_text(str(p.get('summary') or ''), 300, '阶段进展')}"
                for p in progress_items[-5:]
            ]
            extras: List[str] = []
            if progress_lines and is_subagent_failure:
                extras.append(f"此前已上报的阶段进展（共 {len(progress_items)} 条）:\n" + "\n".join(progress_lines))
            if err_lines:
                extras.append("错误记录:\n" + "\n".join(err_lines))
            if (is_subagent_failure or (not formal_report_text and not reply_raw)) and tool_lines:
                extras.append(f"最近工具输出（共 {len(tool_items)} 条）:\n" + "\n".join(tool_lines))
            if media_lines:
                extras.append("关联产物/媒体:\n" + "\n".join(media_lines))
            extras_block = ("\n\n" + "\n\n".join(extras)) if extras else ""

            if is_subagent_failure:
                failure_reason = (
                    subagent_payload.get('error')
                    or run.get('error')
                    or (
                        '子智能体已停止运行，但未调用 report_to_parent 提交正式最终报告'
                        if (report_missing and subagent_payload.get('require_report'))
                        else ('子智能体未输出最终汇报就停止了运行' if report_missing else f'子智能体异常结束（状态: {job_status}）')
                    )
                )
                status_label = (
                    '未提交正式最终报告（疑似异常退出或忘记交卷）'
                    if (report_missing and subagent_payload.get('require_report'))
                    else ('未产出最终汇报（疑似异常退出或遗漏汇报）' if report_missing else f'{job_status} / {report_status}')
                )
                visible_notice = (
                    f"⚠️ 子智能体执行失败或未提交正式报告\n"
                    f"子智能体：{child_label}\n"
                    f"任务概述：{task_summary}\n"
                    f"结果状态：{status_label}\n"
                    f"请求 ID：{child_job['id']}\n"
                    f"系统已记录异常详情，正在检查是否继续唤醒 AI。"
                )
                body_label = "子智能体正式汇报（失败/受阻）" if formal_report is not None else "子对话残余文本（未通过 report_to_parent 提交正式报告）"
                internal_result = (
                    f"[子智能体失败/未汇报回执]\n"
                    f"这是后台子智能体执行失败、异常停止、主动汇报受阻或未调用 report_to_parent 交卷时，系统自动回传的告警，不是用户刚发送的新请求。"
                    f"请核对下方状态、失败原因与工具记录，不要假装任务已完成；可根据需要向用户如实说明，或调用 spawn_subagent 并传入同一个 conversation_id 向该子智能体追问/重试。\n\n"
                    f"子智能体名称: {child_label}\n"
                    f"request_id: {child_job['id']}\n"
                    f"子对话 ID: {child_job['conversation_id']}\n"
                    f"任务 ID: {task['id']}\n"
                    f"任务概述: {task_summary}\n"
                    f"原始委派任务: {original_request}\n"
                    f"执行状态: {job_status} (report_status={report_status}, report_protocol={report_protocol}, report_missing={report_missing})\n"
                    f"失败或告警原因: {failure_reason}\n\n"
                    f"{body_label}:\n{reply_clipped or '(无任何汇报文本 — 子智能体可能在中途崩溃、超出轮次或忘记交卷)'}"
                    f"{extras_block}"
                )
            else:
                visible_notice = (
                    f"🤖 子智能体已完成汇报\n"
                    f"子智能体：{child_label}\n"
                    f"任务概述：{task_summary}\n"
                    f"结果状态：已完成\n"
                    f"请求 ID：{child_job['id']}\n"
                    f"系统已记录完整执行结果，正在检查是否继续唤醒 AI。"
                )
                internal_result = (
                    f"[子智能体任务回执]\n"
                    f"这是后台子智能体通过正式汇报协议完成后系统自动回传的真实结果，不是用户刚发送的新请求。"
                    f"请结合当前对话上下文自然地向用户汇总结果或继续推进，不要重复系统提醒、不要复述内部协议；"
                    f"如需继续向该子智能体发消息追问，可调用 spawn_subagent 并传入相同 conversation_id。\n\n"
                    f"子智能体名称: {child_label}\n"
                    f"request_id: {child_job['id']}\n"
                    f"子对话 ID: {child_job['conversation_id']}\n"
                    f"任务 ID: {task['id']}\n"
                    f"任务概述: {task_summary}\n"
                    f"原始委派任务: {original_request}\n"
                    f"执行状态: {job_status} (汇报协议: {report_protocol})\n\n"
                    f"子智能体最终汇报:\n{reply_clipped or '(无正文回复，详见工具输出)'}"
                    f"{extras_block}"
                )
        else:
            notice_emoji = '⚠️' if run.get('status') in warning_statuses or run.get('error') else '🔔'
            visible_notice = (
                f"{notice_emoji} 后台任务已产生结果\n"
                f"任务概述：{task_summary}\n"
                f"结果状态：{reason_text}\n"
                f"任务 ID：{task['id']}\n"
                f"系统已记录完整执行结果，正在检查是否继续唤醒 AI。"
            )
            internal_result = (
                f"[后台任务结果]\n"
                f"这是系统在未来时间自动注入的真实执行结果，不是用户刚发送的新请求。"
                f"Telegram 中已经显示过任务完成系统提醒和 Agent 轮数整理提示。请根据任务概述和执行结果自然地继续处理，"
                f"不要重复系统提醒、不要复述内部协议。需要发送文件时可继续使用 sendfile。\n\n"
                f"任务 ID: {task['id']}\n"
                f"任务概述: {task_summary}\n"
                f"原始用户请求: {original_request}\n"
                f"后台命令: {task['command']}\n"
                f"结果原因: {reason_text}\n"
                f"条件表达式: {condition_text}\n"
                f"已匹配条件: {matched_text}\n"
                f"退出码: {run.get('exit_code')}\n"
                f"错误: {run.get('error') or '(无)'}\n"
                f"完整输出文件: {run.get('output_path') or '(无)'}\n\n"
                f"命令输出:\n{output_text}"
            )

        # 投递走 MirrorBot（idle.build_trigger_delivery_bot）：TG + 网页双通道。
        # 不再取 cls._application.bot——那要求 PTB 存在，纯 Web 模式直接
        # AttributeError；MirrorBot 的 real_bot=None 退化为纯网页输出。
        bot = build_trigger_delivery_bot(int(task['chat_id']))
        update = _SelfTriggerUpdate(bot, int(task['chat_id']))
        context = _SelfTriggerContext(bot)
        lock_acquired = asyncio.Event()
        process_task: Optional[asyncio.Task] = None
        wait_notice_task: Optional[asyncio.Task] = None
        try:
            from xgent_app.trigger_presentation import build_trigger_result_display
            from xgent_app.presentation import message_presentation
            from xgent_app.web_display import web_display_scope
            from xgent_app.message_policy import MessagePolicy, CHANNELS
            # One record owns the human receipt and the unchanged model context.
            # Live delivery and refresh must never expose different bodies.
            result_display = build_trigger_result_display(visible_notice, run)
            result_policy = MessagePolicy('status', 'assistant', CHANNELS, True, 'task').to_dict()
            result_record_id = run.get('delivery_record_id')
            if result_record_id is None:
                cursor = await (await db._get_conn()).execute(
                    "SELECT id FROM global_messages WHERE session_id=? AND "
                    "json_extract(metadata,'$.trigger_result.run_id')=? ORDER BY id LIMIT 1",
                    (task['conversation_id'], run_id),
                )
                saved = await cursor.fetchone()
                await cursor.close()
                result_record_id = saved['id'] if saved else None
            if result_record_id is None:
                result_record_id = await GlobalRecorder.record_user_message(
                    internal_result, MessageType.USER_TEXT, int(task['chat_id']), metadata={
                        **result_display, 'message_policy': result_policy,
                        'trigger_result': {
                            'version': 1, 'task_id': task['id'], 'run_id': run_id,
                            'notice': visible_notice,
                        },
                    },
                )
                if result_record_id is None:
                    raise RuntimeError('后台任务结果未成功保存，未唤醒 AI')
            await db.finish_trigger_run(run_id, delivery_record_id=result_record_id)
            if run.get('notice_sent_at') is None:
                await db.finish_trigger_run(run_id, notice_started_at=time.time())
                try:
                    with message_presentation({
                        'kind': MessageType.USER_TEXT, 'record_id': result_record_id,
                        'purpose': 'status', 'message_policy': result_policy,
                    }), web_display_scope(result_display['web_display']):
                        notice_message = await bot.send_message(
                            chat_id=int(task['chat_id']),
                            text=result_display['display']['content'], parse_mode='HTML',
                        )
                    if result_record_id is not None:
                        from xgent_app.telegram_records import bind_record
                        row = await db.get_display_message(result_record_id)
                        if row is not None:
                            await bind_record(db, row, [notice_message.message_id])
                            outbox = getattr(bot, 'outbox', None)
                            if outbox is not None:
                                await db.patch_display_metadata(result_record_id, {'web_live': {
                                    'epoch': outbox.snapshot()['epoch'], 'message_ids': [notice_message.message_id],
                                }})
                except Exception as exc:
                    logger.warning(f"发送 trigger 可见提醒失败 {run_id}: {exc}")
                else:
                    await db.finish_trigger_run(run_id, notice_sent_at=time.time())

            await publish_saved_reply(context, result_record_id)

            latest_task = await db.get_trigger_task(task['id'])
            if latest_task is None or latest_task['status'] == 'cancelled':
                await db.finish_trigger_run(run_id, delivered_at=time.time())
                return
            process_task = asyncio.create_task(process_conversation(
                update,
                context,
                internal_result,
                lock_acquired_event=lock_acquired,
                force_agent_mode=True,
                reset_agent_iterations=False,
                agent_origin=AgentTurnOrigin.trigger(task['id'], run_id),
            ))
            wait_notice_task = asyncio.create_task(
                cls._notify_if_waiting(task, bot, lock_acquired, process_task)
            )
            await process_task
            runtime = get_conversations().runtime()
            outcome = 'stopped' if runtime and runtime.stop.is_set() else runtime.outcome if runtime else 'failed'
            if outcome not in {'completed', 'ask'}:
                await db.defer_trigger_delivery(run_id, f'AI 回执未完成：{outcome}', paused=outcome == 'stopped')
                await cls._update_delivery_receipt(run_id, context)
                logger.warning(f'trigger 回执 {run_id} 未确认完成（{outcome}），未标记送达')
                return
            await db.finish_trigger_run(
                run_id, delivered_at=time.time(), delivery_state='delivered',
                delivery_error=None, delivery_retry_at=None,
            )
            if run.get('delivery_state') == 'retry':
                await cls._update_delivery_receipt(run_id, context)
            if task.get('repeat') and run.get('status') == 'condition_matched':
                await db.update_trigger_task(
                    task['id'],
                    last_result_hash=cls._repeat_result_signature(run),
                    duplicate_count=0,
                    backoff_seconds=0,
                    backoff_until=None,
                )
            await cls._restart_repeat_after_delivery(task['id'], run)
        except asyncio.CancelledError:
            if process_task and not process_task.done():
                process_task.cancel()
                await asyncio.gather(process_task, return_exceptions=True)
            with contextlib.suppress(Exception):
                await db.defer_trigger_delivery(run_id, '回执投递被中断，完整结果已保留')
            raise
        except Exception as exc:
            logger.error(f"投递 trigger run {run_id} 失败: {exc}", exc_info=True)
            with contextlib.suppress(Exception):
                await db.defer_trigger_delivery(run_id, f'AI 回执投递失败：{str(exc)[:200]}')
                await cls._update_delivery_receipt(run_id, context)
        finally:
            if wait_notice_task and not wait_notice_task.done():
                wait_notice_task.cancel()

    @classmethod
    async def _update_delivery_receipt(cls, run_id: str, context: Any):
        """Update the existing result card, retaining one model-context record."""
        BotMemoryDB = cls._ns['BotMemoryDB']
        MessageType = cls._ns['MessageType']
        publish_saved_reply = cls._ns['publish_saved_reply']

        db = await BotMemoryDB.get_instance()
        run = await db.get_trigger_run(run_id)
        if not run or not run.get('delivery_record_id'):
            return
        row = await db.get_display_message(run['delivery_record_id'])
        if not row:
            return
        from xgent_app.presentation import metadata_dict, message_presentation
        from xgent_app.trigger_presentation import build_trigger_result_display
        from xgent_app.web_display import web_display_scope
        metadata = metadata_dict(row.get('metadata'))
        old = (metadata.get('display') or {}).get('content', '')
        notice = (metadata.get('trigger_result') or {}).get('notice') or html.unescape(old.split('\n\n', 1)[0])
        status = (
            'AI 回执已完成。' if run.get('delivery_state') == 'delivered' else
            'AI 回执已暂停，执行结果已保留，可在本对话继续处理。' if run.get('delivery_state') == 'paused' else
            'AI 回执尚未完成，稍后自动重试；后台命令不会重新执行。'
        )
        notice = notice.replace('系统已记录完整执行结果，正在检查是否继续唤醒 AI。', status)
        # Replace the previous state on later retries, rather than accumulating notices.
        notice = re.sub(r'AI 回执(?:已暂停|尚未完成)[^\n]*', status, notice)
        display = build_trigger_result_display(notice, run)
        await db.patch_display_metadata(row['id'], display)
        policy = metadata.get('message_policy')
        with message_presentation({
            'kind': MessageType.USER_TEXT, 'record_id': row['id'],
            'purpose': 'status', 'message_policy': policy,
        }), web_display_scope(display['web_display']):
            ids = (metadata.get('web_live') or {}).get('message_ids', [])
            if ids:
                with contextlib.suppress(Exception):
                    await context.bot.edit_message_text(
                        chat_id=row['chat_id'], message_id=ids[0],
                        text=display['display']['content'], parse_mode='HTML',
                    )
        await publish_saved_reply(context, row['id'])

    @classmethod
    async def _restart_repeat_after_delivery(cls, task_id: str, run: Dict[str, Any]):
        BotMemoryDB = cls._ns['BotMemoryDB']
        if cls._stopping or run.get('status') != 'condition_matched':
            return
        db = await BotMemoryDB.get_instance()
        task = await db.get_trigger_task(task_id)
        if task is None or not task.get('repeat') or task.get('status') != 'waiting_delivery':
            return

        await asyncio.sleep(cls.REPEAT_RESTART_DELAY_SECONDS)
        if cls._stopping:
            return
        task = await db.get_trigger_task(task_id)
        if task is None or not task.get('repeat') or task.get('status') != 'waiting_delivery':
            return
        scheduled_at = time.time()
        await db.update_trigger_task(task_id, status='pending', next_run_at=scheduled_at)
        cls._launch_runtime(task_id, scheduled_at, 'repeat')

    @classmethod
    async def deliver_subagent_progress(
        cls,
        parent_id: str,
        *,
        child_id: str,
        child_name: str,
        request_id: str,
        report: Dict[str, Any],
    ) -> Optional[int]:
        """Push a live mid-task progress card into the parent conversation without waking the parent LLM."""
        logger = cls._ns.get('logger', _fallback_logger)
        BotMemoryDB = cls._ns['BotMemoryDB']
        BotConfig = cls._ns['BotConfig']
        get_conversations = cls._ns['get_conversations']
        build_trigger_delivery_bot = cls._ns['build_trigger_delivery_bot']
        GlobalRecorder = cls._ns['GlobalRecorder']
        MessageType = cls._ns['MessageType']
        publish_saved_reply = cls._ns['publish_saved_reply']

        from xgent_app.conversations import bind_conversation
        from xgent_app.message_policy import CHANNELS, MessagePolicy
        from xgent_app.presentation import message_presentation
        from xgent_app.web_display import build_web_display, web_display_scope

        try:
            parent_scope = await get_conversations().resolve(parent_id, allow_archived=True)
        except Exception as exc:
            logger.warning(f"投递子智能体阶段进展失败（父对话不可用 {parent_id}）: {exc}")
            return None

        chat_id = int(getattr(BotConfig, 'AUTHORIZED_USER_ID', 0) or 0)
        summary = str(report.get('summary') or '').strip()
        details = str(report.get('details') or '').strip()
        artifacts = report.get('artifacts') or []
        status = str(report.get('status') or 'running')
        status_icon = '⚠️' if status == 'warning' else '📡'

        visible_lines = [
            f"{status_icon} 子智能体阶段进展 · {child_name}",
            f"进展：{summary}",
        ]
        if details:
            visible_lines.append(clip_middle_text(details, 1200, '阶段详情'))
        if artifacts:
            visible_lines.append("产物：" + "、".join(str(a) for a in artifacts[:5]))
        visible_text = "\n".join(visible_lines)

        internal_lines = [
            "[子智能体阶段进度汇报]",
            f"子智能体: {child_name} ({child_id})",
            f"request_id: {request_id}",
            f"阶段状态: {status}",
            f"进展摘要: {summary}",
        ]
        if details:
            internal_lines.append(f"详细说明:\n{clip_middle_text(details, 4000, '阶段详情')}")
        if artifacts:
            internal_lines.append("关联产物:\n" + "\n".join(f"- {a}" for a in artifacts[:10]))
        internal_text = "\n".join(internal_lines)

        policy = MessagePolicy('status', 'assistant', CHANNELS, True, 'task').to_dict()
        display_html = html.escape(visible_text)
        web_disp = build_web_display(visible_text, mode='folded')
        meta = {
            'display': {'content': display_html, 'format': 'html'},
            'web_display': web_disp,
            'message_policy': policy,
            'subagent_progress': {
                'version': 1,
                'request_id': request_id,
                'child_conversation_id': child_id,
                'report_id': report.get('id'),
                'status': status,
            },
        }
        with bind_conversation(parent_scope):
            db = await BotMemoryDB.get_instance()
            bot = build_trigger_delivery_bot(chat_id)
            context = _SelfTriggerContext(bot)
            record_id = await GlobalRecorder.record_user_message(
                internal_text, MessageType.USER_TEXT, chat_id, metadata=meta,
            )
            if record_id is None:
                return None
            try:
                with message_presentation({
                    'kind': MessageType.USER_TEXT, 'record_id': record_id,
                    'purpose': 'status', 'message_policy': policy,
                }), web_display_scope(web_disp):
                    sent = await bot.send_message(chat_id=chat_id, text=display_html, parse_mode='HTML')
                from xgent_app.telegram_records import bind_record
                row = await db.get_display_message(record_id)
                if row is not None:
                    await bind_record(db, row, [sent.message_id])
                    outbox = getattr(bot, 'outbox', None)
                    if outbox is not None:
                        await db.patch_display_metadata(record_id, {'web_live': {
                            'epoch': outbox.snapshot()['epoch'], 'message_ids': [sent.message_id],
                        }})
            except Exception as exc:
                logger.warning(f"发送子智能体阶段进展卡片失败 {request_id}: {exc}")
            await publish_saved_reply(context, record_id)
            return record_id

    @classmethod
    async def _notify_if_waiting(
        cls,
        task: Dict[str, Any],
        bot: Any,
        lock_acquired: asyncio.Event,
        process_task: asyncio.Task,
    ):
        try:
            await asyncio.wait_for(lock_acquired.wait(), timeout=cls.WAIT_NOTICE_SECONDS)
        except asyncio.TimeoutError:
            if not process_task.done():
                with contextlib.suppress(Exception):
                    await bot.send_message(
                        chat_id=int(task['chat_id']),
                        text=f"⏳ 后台任务 {task['id']} 已完成，正在等待当前对话处理结束。",
                    )
