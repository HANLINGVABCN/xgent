"""Ask-form answer persistence, resume/cancel orchestration, and custom text input."""
from __future__ import annotations

import time
from typing import Any, Dict

from telegram import Update
from telegram.ext import ContextTypes

from xgent_app.agent_ask import PENDING_ASKS, SECRET_STORE
from xgent_app.agent_context import build_ask_context_message
from xgent_app.agent_status import AgentTurnOrigin


async def persist_ask_answer_impl(
    ns: Dict[str, Any],
    text: str,
    chat_id: int,
    generation: int,
    native_session: Any = None,
    *,
    cancelled: bool = False,
):
    answer = build_ask_context_message(text)
    metadata: Dict[str, Any] = {'attachment_generation': generation, 'ask_answer': True}
    if native_session is not None and native_session.mode == 'toolcall':
        native_session.note_result({'state': 'cancelled' if cancelled else 'success', 'success': not cancelled})
        answer['native_result'] = {
            'id': native_session.current,
            'run_id': native_session.run_id,
            'response_id': native_session.current_response_id,
            **native_session.current_outcome,
        }
        for operation in (native_session.presentation or {}).get('operations', []):
            if operation.get('native_call_id') == native_session.current:
                operation.update(
                    state='stopped' if cancelled else 'success',
                    success=not cancelled,
                    status='cancelled' if cancelled else 'completed',
                    elapsed_seconds=time.monotonic() - operation['started_at'],
                )
        native_session.current_results = [answer]
        native_session.finish([])
    if (
        native_session is not None
        and native_session.mode == 'toolcall'
        or ns['normalize_bool'](ns['UserDataManager'].get('readx_persist_context', False), False)
    ):
        from xgent_app.tool_context import freeze_tool_message
        metadata['model_context'] = freeze_tool_message(answer, ns['ArtifactManager'].save_binary_upload)
    await ns['GlobalRecorder'].record_user_message(text, ns['MessageType'].USER_TEXT, chat_id, metadata=metadata)
    return answer


async def resume_from_ask_impl(ns: Dict[str, Any], ask_id: str) -> str:
    """用户提交（或取消）ask 表单后恢复 Agent 循环。"""
    current_scope = ns['current_scope']
    pending = PENDING_ASKS.get(ask_id)
    if pending is not None and pending.conversation_id != current_scope().conversation_id:
        return '请先切回该表单所属会话。'
    from xgent_app.child_conversations import reject_cancelled_job_form
    if await reject_cancelled_job_form(ns, pending):
        return '后台任务已取消，表单不会继续执行。'
    if pending is not None and pending.form.unanswered(pending.draft):
        return '请填写全部问题后再提交。'
    pending = PENDING_ASKS.pop(ask_id)
    if pending is None:
        return "这个表单已经处理过或已失效。"

    db = await ns['BotMemoryDB'].get_instance()
    current_gen = await db.get_attachment_generation()
    if pending.generation != current_gen:
        return "上下文已清空，这个表单已失效——如需继续，请让 AI 重新发起提问。"
    await db.bind_conversation_job_run(pending)
    from xgent_app.web_ask import sync_ask
    await sync_ask(ns, pending, status='submitted')

    from xgent_app.conversations import restore_reply_route
    restore_reply_route(pending.conversation_context)
    answer_text = pending.form.assemble_answer(pending.draft)

    approval_meta = getattr(pending, 'approval_meta', None)
    if isinstance(approval_meta, dict):
        approved = '批准执行' in answer_text
        if pending.native_session is not None:
            if approved:
                if not hasattr(pending.native_session, 'approved_calls'):
                    pending.native_session.approved_calls = set()
                pending.native_session.approved_calls.add(approval_meta.get('call_key'))
            else:
                if not hasattr(pending.native_session, 'denied_calls'):
                    pending.native_session.denied_calls = set()
                pending.native_session.denied_calls.add(approval_meta.get('call_key'))
        answer_message = {'role': 'user', 'content': f"[权限审批结果] {'用户已批准执行' if approved else '用户拒绝了该操作'}：{approval_meta.get('summary', '')}"}
        await ns['GlobalRecorder'].record_user_message(answer_message['content'], ns['MessageType'].USER_TEXT, pending.chat_id)
    else:
        answer_message = await ns['persist_ask_answer'](
            answer_text, pending.chat_id, pending.generation, pending.native_session,
        )
    queue = ns['get_text_queue']()
    await queue.start()
    await db.queue_resume(current_scope(), queue.instance, ask=True)

    bot = ns['build_trigger_delivery_bot'](int(pending.chat_id))
    update = ns['_SelfTriggerUpdate'](bot, int(pending.chat_id))
    context = ns['_SelfTriggerContext'](bot)
    resume_state = {
        'turn_history_snapshot': pending.turn_history_snapshot,
        'answer_message': answer_message,
        'queue_submit': True,
        'native_session': pending.native_session,
        'reply_group_id': pending.reply_group_id,
    }
    await ns['process_conversation'](
        update,
        context,
        answer_text,
        force_agent_mode=True,
        reset_agent_iterations=False,
        agent_origin=pending.origin or AgentTurnOrigin.ask(),
        resume_state=resume_state,
    )
    return "已提交，正在继续处理。"


async def cancel_ask_impl(ns: Dict[str, Any], ask_id: str) -> str:
    """用户取消 ask 表单：丢弃挂起表单并记录取消上下文，不自动触发 AI 回复。"""
    current_scope = ns['current_scope']
    pending = PENDING_ASKS.get(ask_id)
    if pending is not None and pending.conversation_id != current_scope().conversation_id:
        return '请先切回该表单所属会话。'
    from xgent_app.child_conversations import reject_cancelled_job_form
    if await reject_cancelled_job_form(ns, pending):
        return '后台任务已取消，表单不会继续执行。'
    pending = PENDING_ASKS.pop(ask_id)
    if pending is None:
        return "这个表单已经处理过或已失效。"

    user_data_manager = ns.get('UserDataManager')
    bot_state = ns.get('BotState')
    if user_data_manager is not None and bot_state is not None:
        target = user_data_manager.get('ask_input_target') or {}
        if target.get('ask_id') == ask_id:
            user_data_manager.set('state', bot_state.IDLE)
            user_data_manager.set('ask_input_target', None)

    db = await ns['BotMemoryDB'].get_instance()
    if pending.generation != await db.get_attachment_generation():
        return "上下文已清空，这个表单已失效。"
    await db.bind_conversation_job_run(pending)
    from xgent_app.web_ask import sync_ask
    await sync_ask(ns, pending, status='cancelled')

    from xgent_app.conversations import restore_reply_route
    restore_reply_route(pending.conversation_context)
    notice = "[用户已取消表单] 用户没有作答，本次提问已取消。"
    queue = ns['get_text_queue']()
    await queue.start()
    await db.queue_resume(current_scope(), queue.instance, ask=True, cancel_ask=True)
    await ns['persist_ask_answer'](
        notice, pending.chat_id, pending.generation, pending.native_session, cancelled=True,
    )
    if pending.native_session is not None and pending.native_session.mode == 'toolcall':
        for block in pending.native_session.remaining:
            pending.native_session.claim(block)
            pending.native_session.note_result({'state': 'cancelled', 'success': False, 'stopped': True})
            cancelled = {'role': 'user', 'content': '[工具结果] 用户取消表单，本调用未执行。'}
            pending.native_session.current_results = [cancelled]
            pending.native_session.finish([])
            pending.turn_history_snapshot.append(cancelled)
            await ns['GlobalRecorder'].record(
                ns['MessageType'].AGENT_RESULT,
                'system',
                cancelled['content'],
                chat_id=pending.chat_id,
                metadata={
                    'model_context': {'version': 1, 'messages': [cancelled], 'assets': []},
                    'message_policy': {
                        'version': 1,
                        'purpose': 'model_context',
                        'speaker': 'tool',
                        'audience': [],
                        'model_context': True,
                        'origin': current_scope().origin,
                        'transient': False,
                    },
                },
            )
        pending.native_session.remaining = []
    try:
        await queue.poll()
    except Exception:
        pass
    return "已取消。"


async def handle_ask_text_input_impl(
    ns: Dict[str, Any],
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state: str,
    text: str,
) -> None:
    from xgent_app.ask_presentation import cleanup_input, mark_input_consumed, send_ask_input_notice
    user_data_manager = ns['UserDataManager']
    bot_state = ns['BotState']
    current_scope = ns['current_scope']

    target = user_data_manager.get('ask_input_target') or {}
    ask_id, qid = target.get('ask_id', ''), target.get('qid', '')
    pending = PENDING_ASKS.get(ask_id)
    secret = state == bot_state.ASK_SECRET_INPUT
    if secret:
        await cleanup_input(context.bot, update.effective_chat.id, [update.message.message_id])
    if (
        pending is None
        or pending.conversation_id != current_scope().conversation_id
        or pending.status != 'pending'
        or pending.generation != current_scope().generation
    ):
        user_data_manager.set('state', bot_state.IDLE)
        user_data_manager.set('ask_input_target', None)
        await send_ask_input_notice(update.message, '表单已失效，本次内容未填入。', form_id=ask_id, field_id=qid)
        return
    async with pending.lock:
        question = pending.form.question(qid)
        cancelled = text.strip().lower() == 'cancel'
        if question is None:
            return
        try:
            if not cancelled:
                if secret:
                    SECRET_STORE.set(pending.conversation_id, question.var, text)
                    pending.ensure_entry(qid)['filled'] = True
                else:
                    entry = pending.ensure_entry(qid)
                    entry['custom'] = text
                    if question.qtype == 'single':
                        entry['selected'] = []
                pending.revision += 1
            from xgent_app.web_ask import sync_ask
            await sync_ask(ns, pending, require_delivery=True)
        except Exception:
            notice = await send_ask_input_notice(
                update.message, '表单更新失败，请重试填写；原有答案已保留。', form_id=ask_id, field_id=qid,
            )
            pending.input_notices.setdefault(qid, []).append((context.bot, getattr(notice, 'message_id', None)))
            return
        user_data_manager.set('state', bot_state.IDLE)
        user_data_manager.set('ask_input_target', None)
        mark_input_consumed(update.message)
        if not secret:
            await cleanup_input(context.bot, pending.chat_id, [update.message.message_id])
        for actor, mid in pending.input_notices.pop(qid, []):
            await cleanup_input(actor, pending.chat_id, [mid])
