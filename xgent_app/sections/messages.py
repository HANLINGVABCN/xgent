# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

from xgent_app.agent_coordinator import plan_agent_round_transition
from xgent_app import tool_calls as native_tools
from xgent_app.message_queue import mark_outcome, batch_messages
from xgent_app.agent_status import AgentTurnOrigin, build_agent_round_status
from xgent_app.agent_ask import PENDING_ASKS, SECRET_STORE, PendingAsk, parse_ask_form
from xgent_app.agent_context import (
    build_ask_context_message,
    build_file_context_message,
    build_sendfile_context_message,
    build_shell_context_message,
)
from xgent_app.agent_history import (
    persist_agent_result,
    persist_media_result,
    persist_standard_operation_result,
)
from xgent_app.agent_dispatch import dispatch_standard_protocol
from xgent_app.agent_shell import execute_shell_protocol
from xgent_app.agent_file_delivery import present_written_agent_file
from xgent_app.agent_files import (
    write_base64_protocol_file,
    write_text_protocol_file,
)
from xgent_app.agent_loop_state import AgentRoundState
from xgent_app.agent_media import execute_media_generation
from xgent_app.agent_media_delivery import send_media_generation_result
from xgent_app.agent_sendfile import execute_sendfile_protocol
from xgent_app.agent_presenter import (
    build_shell_presentation,
    build_standard_operation_presentation,
)
from xgent_app.presentation import (
    PresentationTurn, presentation_turn, current_turn, normalize_mode,
    footer_html, summary_line, metadata_dict, message_presentation,
)
from xgent_app.presentation_delivery import PresentationContext
from xgent_app.web_display import web_display_scope, build_web_display
from xgent_app.message_presentation import (
    clear_presentation_stops as _clear_presentation_stops_impl,
    finish_presentation as _finish_presentation_impl,
    finish_shared_presentation as _finish_shared_presentation_impl,
    is_presentation_stop as _is_presentation_stop_impl,
    presentation_buttons as _presentation_buttons_impl,
    sync_presentation_footer as _sync_presentation_footer_impl,
    sync_protocol_states as _sync_protocol_states_impl,
)
from xgent_app.message_documents import (
    build_document_attachment_payload_impl as _build_document_attachment_payload_impl,
    extract_rich_message_plain_text as _extract_rich_message_plain_text_impl,
    extract_rich_message_text as _extract_rich_message_text_impl,
    process_incoming_document_impl as _process_incoming_document_impl,
)
from xgent_app.message_state_handlers import handle_state_text_input as _handle_state_text_input
from xgent_app.message_stitching import (
    cancel_text_conversation_impl as _cancel_text_conversation_impl,
    delete_text_stitch_prompts_impl as _delete_text_stitch_prompts_impl,
    finish_text_conversation_impl as _finish_text_conversation_impl,
    handle_normal_text_conversation_impl as _handle_normal_text_conversation_impl,
    persist_text_stitch_impl as _persist_text_stitch_impl,
    queue_text_conversation_impl as _queue_text_conversation_impl,
    receive_stitched_file_impl as _receive_stitched_file_impl,
    remove_text_stitch_impl as _remove_text_stitch_impl,
    restore_text_stitch_impl as _restore_text_stitch_impl,
    show_or_update_text_stitch_prompt_impl as _show_or_update_text_stitch_prompt_impl,
    update_text_stitch_prompt_impl as _update_text_stitch_prompt_impl,
)
from xgent_app.message_ask import (
    cancel_ask_impl as _cancel_ask_impl,
    handle_ask_text_input_impl as _handle_ask_text_input_impl,
    persist_ask_answer_impl as _persist_ask_answer_impl,
    resume_from_ask_impl as _resume_from_ask_impl,
)


def _presentation_buttons(row_id, *, expanded=False, stop=False, output=False):
    return _presentation_buttons_impl(globals(), row_id, expanded=expanded, stop=stop, output=output)


async def _sync_presentation_footer(context, row_id, reply):
    return await _sync_presentation_footer_impl(globals(), context, row_id, reply)


async def _sync_protocol_states(context, *, terminal=False):
    return await _sync_protocol_states_impl(globals(), context, terminal=terminal)


async def _finish_presentation(context, turn):
    return await _finish_presentation_impl(globals(), context, turn)


async def _finish_shared_presentation(context, turn):
    return await _finish_shared_presentation_impl(globals(), context, turn)


def _is_presentation_stop(button):
    return _is_presentation_stop_impl(globals(), button)


async def _clear_presentation_stops(context):
    return await _clear_presentation_stops_impl(globals(), context)


def build_document_attachment_payload(doc_name: str, content_bytes: bytes, caption: str,
                                      context_prefix: str = "", mime_type: Optional[str] = None,
                                      source_message_id: Optional[int] = None) -> Dict[str, Any]:
    return _build_document_attachment_payload_impl(
        globals(), doc_name, content_bytes, caption,
        context_prefix=context_prefix, mime_type=mime_type, source_message_id=source_message_id,
    )


@conversation_entry(execution=True)
async def process_incoming_document(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    doc_name: str,
    content_bytes: bytes,
    caption: str,
    file_size: Optional[int] = None,
    mime_type: Optional[str] = None,
    sync_to_telegram: Optional[Callable[[str, str, str], Awaitable[None]]] = None,
    attachment_generation: Optional[int] = None,
    attachment_received_at_ns: Optional[int] = None,
) -> None:
    """处理一份已经拿到字节的文档，按当前状态机分流。"""
    return await _process_incoming_document_impl(
        globals(), update, context,
        doc_name=doc_name, content_bytes=content_bytes, caption=caption,
        file_size=file_size, mime_type=mime_type,
        sync_to_telegram=sync_to_telegram,
        attachment_generation=attachment_generation,
        attachment_received_at_ns=attachment_received_at_ns,
    )


@media_conversation_entry
async def handle_document_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    received_at_ns = time.time_ns()
    if not await check_authorized_user_middleware(update, context):
        return

    await UserDataManager.init()
    from xgent_app.ask_presentation import consumed_input
    if consumed_input(update.message):
        return
    state = UserDataManager.get('state')
    configuration_upload = is_prompt_edit_state(state) or state in {
        BotState.SET_COMMAND_BLACKLIST, BotState.SET_MEMORY,
        BotState.IMPORT_PROVIDER_CONFIG, BotState.IMPORT_MCP_CONFIG,
    }
    doc = update.message.document
    doc_name = doc.file_name or f"document_{uuid.uuid4().hex[:8]}.bin"
    # caption 同样只取原文：格式属性丢弃，字符一字不差。
    caption = update.message.caption or ""
    # 转发的富文本消息：caption 可能为空，文字在 rich_message.blocks 里
    if not caption:
        caption = _extract_rich_message_text(update.message)
        if caption:
            logger.warning(f"handle_document_message: extracted caption via rich_message, len={len(caption)}: {caption[:200]}")

    if not configuration_upload:
        await receive_stitched_file(update, context, doc, doc_name, caption)
        return

    db = await BotMemoryDB.get_instance()
    attachment_generation = await db.get_attachment_generation()
    content_bytes = bytes(await download_telegram_file(doc))
    await process_incoming_document(
        update, context,
        doc_name=doc_name,
        content_bytes=content_bytes,
        caption=caption,
        file_size=doc.file_size,
        mime_type=doc.mime_type,
        attachment_generation=attachment_generation,
        attachment_received_at_ns=received_at_ns,
    )


def _rich_part_to_markdown(part):
    from xgent_app.rich_input import text
    return text(part,markdown=True)


def _rich_block_to_text(block):
    from xgent_app.rich_input import block as decode
    return decode(block,markdown=True)


def _rich_part_to_plain_text(part):
    from xgent_app.rich_input import text
    return text(part)


def _rich_block_to_plain_text(block):
    from xgent_app.rich_input import block as decode
    return decode(block)


def _extract_rich_message_plain_text(msg):
    """提取 rich_message 的纯文本，避免把配置值变成 Markdown。"""
    return _extract_rich_message_plain_text_impl(msg, rich_block_to_plain_text=_rich_block_to_plain_text)


def _initial_message_text(message, state) -> str:
    r"""handle_text_message 的第一步取文本：Telegram 原文，一字不差。"""
    if message.text:
        return message.text.strip()
    return (getattr(message, "caption", None) or "").strip()


def _extract_rich_message_text(msg):
    """Extract text from rich_message (Telegram rich text format), preserving formatting as markdown."""
    return _extract_rich_message_text_impl(msg, rich_block_to_text=_rich_block_to_text, logger=logger)

def management_input_output(function):
    @wraps(function)
    async def wrapped(update, context):
        state = UserDataManager.get('state', BotState.IDLE)
        if state == BotState.IDLE:
            return await function(update, context)
        from xgent_app.interaction import identity
        from xgent_app.ui_history import telegram_shell_ui
        tg_shell = (
            identity()[0] == 'telegram'
            and state not in {BotState.ASK_FIELD_INPUT, BotState.ASK_SECRET_INPUT, BotState.SET_UPDATE_TOKEN}
        )
        restore = None
        if not getattr(context.bot, '_is_xgent_web_bot', False) and not getattr(context.bot, '_is_xgent_cli_bot', False):
            restore = install_tg_to_web_mirror(context.bot, get_web_outbox() or globals().get('_web_external_outbox'))
        try:
            with telegram_shell_ui(tg_shell):
                async with ui_operation(capture_text=True):
                    return await function(update, context)
        finally:
            if restore is not None:
                restore()
    return wrapped


@conversation_entry(guard=authorize_before_conversation)
@management_input_output
async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_authorized_user_middleware(update, context):
        return
    
    await UserDataManager.init()
    state = UserDataManager.get('state')
    expected_state = getattr(update, 'xgent_expected_state', None)
    if expected_state is not None and state != expected_state:
        raise ConversationChanged('录入状态已改变，本次内容未提交，请重新操作。')
    # 普通聊天使用 text_markdown 保留粗体/斜体/代码块等格式。
    # 但 Key、URL、模型 ID、提供商名称等配置值必须使用 Telegram 原始文本：
    # Markdown 序列化会给特殊字符插入转义符（例如 \, -, _, `），导致凭据或模型 ID 被改写。
    exact_value_states = {
        BotState.ADD_PROV_NAME,
        BotState.ADD_PROV_URL,
        BotState.ADD_PROV_KEY,
        BotState.EDIT_PROV_NAME,
        BotState.EDIT_PROV_KEY,
        BotState.EDIT_PROV_URL,
        BotState.ADD_MODEL_MANUAL,
        BotState.SEARCH_FETCHED,
        BotState.SEARCH_SAVED,
        BotState.IMPORT_PROVIDER_CONFIG,
        # GitHub Token 含大量下划线，转义后写进 .env 会导致更新下载 401。
        BotState.SET_UPDATE_TOKEN,
        # 黑名单是命令匹配模式，转义 * 和 _ 会让通配符规则失效。
        BotState.SET_COMMAND_BLACKLIST,
        # 搜索 Key 同样含下划线和连字符，必须保持原样。
        BotState.SET_SEARCH_KEY,
        # 密码里的 _ - ` 被转义后会存成另一个字符串，用户永远登录不上。
        BotState.SET_WEB_PASSWORD,
        # URL 含下划线和连字符，转义会写出无法访问的地址。
        BotState.SET_WEB_PUBLIC_URL,
    }
    # 原文直传，无任何改写层（见 _initial_message_text 的注释）。
    text = _initial_message_text(update.message, state)

    # 转发消息 text 可能为 None（python-telegram-bot 解析问题），
    # 用 forwardMessage API 重新拉取完整消息内容
    if not text:
        try:
            msg_dict_debug = update.message.to_dict() if hasattr(update.message, 'to_dict') else {}
            logger.warning(f"handle_text_message: text is None, raw dict keys: {list(msg_dict_debug.keys())}")
            extra = getattr(update.message, 'api_kwargs', None) or {}
            if extra:
                logger.warning(f"handle_text_message: api_kwargs keys: {list(extra.keys())}")
        except Exception:
            pass
        try:
            fwd_msg = await context.bot.forward_message(
                chat_id=update.effective_chat.id,
                from_chat_id=update.effective_chat.id,
                message_id=update.message.message_id,
                disable_notification=True
            )
            text = (getattr(fwd_msg, 'text', None) or getattr(fwd_msg, 'caption', None) or "").strip()
            # 立即删除转发的副本
            try:
                await context.bot.delete_message(
                    chat_id=update.effective_chat.id,
                    message_id=fwd_msg.message_id
                )
            except Exception:
                pass
            if text:
                logger.warning(f"handle_text_message: extracted via forwardMessage, len={len(text)}")
            else:
                logger.warning("handle_text_message: forwardMessage returned but no text/caption found")
        except Exception as e:
            logger.warning(f"handle_text_message: forwardMessage fallback failed: {e}")

    # 富文本消息：text 在 rich_message.blocks 结构里，不在 text 字段。
    # 配置值取纯文本；普通聊天才保留 Markdown 标记。
    if not text:
        if state in exact_value_states:
            text = _extract_rich_message_plain_text(update.message).strip()
        else:
            text = _extract_rich_message_text(update.message).strip()
        if text:
            logger.warning(f"handle_text_message: extracted via rich_message.blocks, len={len(text)}")

    # 仍然没有文字：不是文字消息（如转发的语音/视频/位置等），交给 handle_other_message
    if not text:
        await handle_other_message(update, context)
        return

    # 导入 JSON 时必须使用 Telegram 原始文本，避免 text_markdown 自动转义下划线等字符。
    if state == BotState.IMPORT_PROVIDER_CONFIG and update.message.text:
        text = update.message.text.strip()

    # 转发/引用来源前缀只加在正常对话上（见文件末尾的正常对话分支）。
    # 配置状态下必须保持原样：前缀会被当成 Token、API Key 或黑名单规则本身存进配置。

    # ask 协议表单的「自定义文本 / 密钥」录入：完全自包含（自己处理 cancel、录入、
    # 密钥落 SecretStore、重画表单），处理完直接 return，不落入下面的通用配置状态机。
    if expected_state is not None and UserDataManager.get('state') != expected_state:
        raise ConversationChanged('录入状态已改变，本次内容未提交，请重新操作。')
    if state in (BotState.ASK_FIELD_INPUT, BotState.ASK_SECRET_INPUT):
        await _handle_ask_text_input(update, context, state, update.message.text if update.message.text is not None else text)
        return

    # Consume management values before ordinary recording/title/model admission.
    # Only structured audit is retained; raw names, secrets and cancel are not prompts.
    if state != BotState.IDLE:
        await GlobalRecorder.record_system_op('提交管理输入', {'workflow': str(state), 'ui_only': True}, update.effective_chat.id)
        if await _handle_state_text_input(globals(), update, context, state, text):
            return

    # --- 正常对话处理 ---
    context_prefix = build_incoming_context_prefix(update.message)
    if context_prefix:
        text = f"{context_prefix}\n{text}"
    await handle_normal_text_conversation(update, context, text)


@conversation_entry()
async def handle_normal_text_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    return await _handle_normal_text_conversation_impl(globals(), update, context, text)


async def queue_text_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    return await _queue_text_conversation_impl(globals(), update, context, text)


async def restore_text_stitch(update, context):
    return await _restore_text_stitch_impl(globals(), update, context)


async def persist_text_stitch(pending):
    return await _persist_text_stitch_impl(globals(), pending)


async def remove_text_stitch(pending):
    return await _remove_text_stitch_impl(globals(), pending)


async def receive_stitched_file(update, context, media, name, caption, *, expected_image=False, received_at_ns=None):
    """Persist bytes now, join the existing manual Done/Clear text buffer."""
    return await _receive_stitched_file_impl(
        globals(), update, context, media, name, caption,
        expected_image=expected_image, received_at_ns=received_at_ns,
    )


@without_ui_history
async def show_or_update_text_stitch_prompt(pending: PendingTextConversation):
    return await _show_or_update_text_stitch_prompt_impl(globals(), pending)


async def _update_text_stitch_prompt(pending):
    return await _update_text_stitch_prompt_impl(globals(), pending)


@without_ui_history
async def delete_text_stitch_prompts(pending):
    return await _delete_text_stitch_prompts_impl(globals(), pending)


async def finish_text_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await _finish_text_conversation_impl(globals(), update, context)


async def cancel_text_conversation(update: Update, context=None):
    return await _cancel_text_conversation_impl(globals(), update, context)

async def _reset_agent_turn_iteration(db: BotMemoryDB) -> int:
    return await db.reset_agent_iteration()


async def _reserve_agent_turn_iteration(db: BotMemoryDB) -> int:
    return await db.reserve_agent_iteration()


async def _move_status_message_to_bottom(msg, context, chat_id: int, text: str) -> None:
    """删除原轮次状态消息并在聊天底部重发。

    状态消息在执行前发送、执行后原地编辑，导致"完成"标记停在执行结果上方；
    完成时删除重发可让它排到所有执行结果之后。删除失败时退化为原地编辑。
    """
    deleted = False
    with contextlib.suppress(Exception):
        await msg.delete()
        deleted = True
    with message_presentation({'kind': 'agent_status', 'mode': 'folded'}):
        if deleted:
            with contextlib.suppress(Exception):
                await safe_send_message(context, chat_id, text)
                return
        with contextlib.suppress(Exception):
            await safe_edit_text(msg, text, reply_markup=None)


def _build_agent_trigger_round_notice(
    current_iteration: int,
    max_iterations: int,
    origin: Optional[AgentTurnOrigin] = None,
) -> str:
    origin = origin or AgentTurnOrigin.user()
    if current_iteration > max_iterations:
        return build_agent_round_status(
            current_iteration,
            "limit",
            origin=origin,
            max_iterations=max_iterations,
        )
    return build_agent_round_status(
        current_iteration,
        "waiting_ai",
        origin=origin,
    )


async def _send_agent_trigger_round_notice(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    current_iteration: int,
    max_iterations: int,
    origin: Optional[AgentTurnOrigin] = None,
):
    message = _build_agent_trigger_round_notice(
        current_iteration,
        max_iterations,
        origin=origin,
    )
    # 只发 Telegram 界面，不写入 AI 历史；轮数状态仍由同一个 DB 配置键跟踪。
    with message_presentation({'kind': 'agent_status', 'mode': 'folded', 'transient': True}):
        sent = await safe_send_message(context, chat_id, message)
    return sent[0] if sent else None


async def _send_agent_iteration_limit_notice(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    current_iteration: int,
    max_iterations: int,
    origin: Optional[AgentTurnOrigin] = None,
):
    message = build_agent_round_status(
        current_iteration,
        "limit",
        origin=origin,
        max_iterations=max_iterations,
    )
    if current_turn() is not None:
        current_turn().terminal_status = 'limit'
    # 只发 Telegram 界面，不写入 AI 历史。
    with message_presentation({'kind': 'agent_status', 'mode': 'folded'}):
        await safe_send_message(context, chat_id, message)


async def _record_user_stopped_reply(db, cid, chat_id, partial_text: str, *, provider=None, model=None, reply=None, context=None) -> str:
    """用户在接收 AI 回复期间手动停止：把已生成的部分文本 + 停止标记写入
    全局记录与模型可见历史，返回写入内容。与正常回复保存路径一致。"""
    marker = "⏹️ 当前回复已被用户手动停止"
    partial = (partial_text or "").strip()
    content = f"{partial}\n\n{marker}" if partial else marker
    row_id=await GlobalRecorder.record_ai_reply(content, chat_id, provider=provider, model=model,
        metadata={**live_reply_metadata(reply), 'stopped_reply': {'partial': partial}})
    await db.add_chat_message(cid, 'assistant', content)
    if reply is not None:
        reply.record_id=row_id
        reply.recorded=row_id is not None
    if context is not None:await publish_saved_reply(context,row_id,reply)
    return content


@without_ui_history
@conversation_reply
@conversation_entry(execution=True)
async def process_conversation(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str,
                               content_override: Optional[Any] = None,
                               lock_acquired_event: Optional[asyncio.Event] = None,
                               force_agent_mode: bool = False,
                               reset_agent_iterations: bool = True,
                               agent_origin: Optional[AgentTurnOrigin] = None,
                               resume_state: Optional[Dict[str, Any]] = None,
                               queued_messages=None,
                               retry_last: bool = False):
    """处理对话（全局模式 + Agent 协议执行：命令 / 读文件 / 发文件 / 写文件 / 媒体）"""

    # Native Telegram used to await every notification while holding the turn
    # lock. A timed-out result card then discarded an already executed command's
    # result and paused all later input. Keep native input identity, but route
    # output through the existing durable, ordered delivery worker.
    if not getattr(context.bot, "_is_xgent_web_bot", False) and not getattr(context.bot, "_is_xgent_cli_bot", False):
        _web_outbox = get_web_outbox() or globals().get('_web_external_outbox')
        update, context, _ = build_telegram_conversation_objects(
            update, context, _web_outbox, channel=telegram_channel(),
        )
        if _web_outbox is not None and not queued_messages and not retry_last:
            _web_outbox.put({"type": "user_message", "text": str(text or ""), "ts": time.time()})
    async with _conversation_processing_lock:
        if lock_acquired_event is not None:
            lock_acquired_event.set()
        stop_event = get_conversations().stop_event() or get_or_create_stop_event()
        get_conversations().attach_stop_event(stop_event)
        execution_token = AgentExecutor._execution_context.set({'chat_id': update.effective_chat.id})

        from xgent_app.error_reporting import runtime_error_scope
        try:
            db = await BotMemoryDB.get_instance()
            generation = await db.get_attachment_generation()
            with runtime_error_scope(update.effective_chat.id, generation):
                mode = normalize_mode(await db.get_config_fresh('presentation_mode', 'folded'))
                UserDataManager.set('presentation_mode', mode)
                turn = PresentationTurn(mode)
                if resume_state and resume_state.get('reply_group_id'):
                    turn.reply_group_id = resume_state['reply_group_id']
                context = PresentationContext(context, turn)
                with presentation_turn(turn):
                    try:
                        await _process_conversation_inner(
                            update, context, text, content_override, force_agent_mode,
                            reset_agent_iterations, agent_origin, resume_state, queued_messages,
                            retry_last=retry_last,
                        )
                    except Exception as exc:
                        turn.reason = '⚠️ 本次处理失败，已有结果已保留。'
                        turn.terminal_status = 'failed'
                        mark_outcome('failed')
                        await GlobalRecorder.record_error(exc, update.effective_chat.id, source='conversation')
                        raise
                    finally:
                        if is_stop_requested():
                            turn.reason = '⏹️ 已停止。'
                            turn.terminal_status = 'stopped'
                        try:
                            await _finish_presentation(context, turn)
                        except (ConversationError, asyncio.CancelledError):
                            raise
                        except Exception:
                            logger.warning('任务汇总显示失败，工具执行与原始记录已保留', exc_info=True)
                        finally:
                            await _clear_presentation_stops(context)
        finally:
            AgentExecutor._execution_context.reset(execution_token)
            saved_turn = locals().get('turn')
            publish_conversation_event(context, {'type': 'generation_end',
                **({'reply_group_id': saved_turn.reply_group_id,
                    'reply_complete': not getattr(saved_turn, 'awaiting_input', False)} if saved_turn else {})})


@native_tools.process_scope
async def _process_conversation_inner(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str,
                                       content_override: Optional[Any] = None,
                                       force_agent_mode: bool = False,
                                       reset_agent_iterations: bool = True,
                                       agent_origin: Optional[AgentTurnOrigin] = None,
                                       resume_state: Optional[Dict[str, Any]] = None,
                                       queued_messages=None,
                                       retry_last: bool = False):
    """process_conversation 内部实现"""
    agent_mode = force_agent_mode or UserDataManager.get('agent_mode', False)
    if current_turn() is not None:
        current_turn().agent_enabled = agent_mode
    agent_origin = agent_origin or AgentTurnOrigin.user()
    stream_mode = normalize_bool(UserDataManager.get('stream_mode', True), True)
    db = await BotMemoryDB.get_instance()
    cid, cdata = await get_or_create_chat_session()
    attachment_generation = await db.get_attachment_generation()
    max_agent_iterations = normalize_agent_max_iterations(
        UserDataManager.get('agent_max_iterations', DEFAULT_AGENT_MAX_ITERATIONS)
    )
    trigger_status_msg = None
    trigger_status_iteration = None
    if reset_agent_iterations:
        agent_iteration = await _reset_agent_turn_iteration(db)
    else:
        agent_iteration = await _reserve_agent_turn_iteration(db)
        await db.add_chat_message(cid, 'user', text)
        trigger_status_msg = await _send_agent_trigger_round_notice(
            context,
            update.effective_chat.id,
            agent_iteration,
            max_agent_iterations,
            origin=agent_origin,
        )
        trigger_status_iteration = agent_iteration
        if agent_iteration > max_agent_iterations:
            mark_outcome('failed')
            return
    prov_name, prov_data = get_current_provider()
    native_session = native_tools.current_session()
    from xgent_app.response_modes import response_policy
    from xgent_app.conversations import current_scope
    if native_session.response_policy is None:
        native_session.response_policy = response_policy(await UserDataManager.refresh_response_modes(),
            current_scope().origin if current_scope().origin != 'legacy' else getattr(update, 'xgent_origin', 'legacy'))
    policy = native_session.response_policy
    stream_mode = policy.generation_mode != 'nonstream'
    if current_turn() is not None:
        current_turn().response_policy = policy
    if native_session is not None:
        prov_name, prov_data = native_session.provider_name, native_session.provider_config
        try:
            native_session.mcp_deferred_threshold = int(UserDataManager.get('mcp_deferred_threshold', 24))
        except (TypeError, ValueError):
            native_session.mcp_deferred_threshold = 24
    # 防御性回退：模型取值优先读会话绑定（chat_sessions.model），若某条
    # 配置变更路径漏了会话同步（历史上导入配置和 Web 设置都漏过），会话
    # 里残留的旧模型名会配着换掉后的新提供商通道发出去，上游 502
    # unknown provider。解析收进 resolve_effective_chat_model：全局默认
    # 仍有效就回退；两层都失效则返回 None，走下面"未配置模型"的提示——
    # 不拿一个必然 502 的旧模型名发出去。三端（TG/Web/CLI）都走
    # process_conversation，全覆盖。
    model = resolve_effective_chat_model(
        cdata.get('model'), UserDataManager.get('default_model'), prov_data
    )
    if native_session is not None:
        model = native_session.model
    # 子对话支持按角色分流（仅在用户手动开启 model_role_routing_enabled 时生效，默认关闭）
    if prov_name and prov_data and model and current_scope().owner_conversation_id:
        subagent_role = await db.active_conversation_job_role(cid) or 'subagent'
        prov_name, prov_data, model = ModelClient.resolve_role_provider_model(subagent_role, prov_name, prov_data, model)

    if not prov_data or not model:
        mark_outcome('failed')
        if trigger_status_msg is not None and trigger_status_iteration is not None:
            with contextlib.suppress(Exception):
                await safe_edit_text(
                    trigger_status_msg,
                    build_agent_round_status(
                        trigger_status_iteration,
                        "failed",
                        origin=agent_origin,
                    ),
                    reply_markup=None,
                )
        message = update.message or update.callback_query.message
        await message.reply_text(
            "对话能力尚未配置。请先在【提供商】添加线路，并在【默认模型】中选择对话模型。",
            reply_markup=get_main_menu()
        )
        return
    if prov_name is None:
        raise RuntimeError("provider 校验通过但名称为空，状态不一致")

    if reset_agent_iterations and not queued_messages and not retry_last:
        await db.add_chat_message(cid, 'user', text)

    global_depth = max(1, int(UserDataManager.get('global_depth', 30)))
    system_prompt = build_conversation_system_prompt(agent_mode)
    if resume_state is not None:
        # ask 表单提交后的恢复：用发起提问那一刻的内存历史快照（含 readx 多模态），
        # 追加这一条「用户表单回答」，而不是从数据库重建——重建会把图片/二进制块
        # 退化成纯文本 notice，破坏 readx 已加载进上下文的完整内容。只追加，不重建。
        history = list(resume_state['turn_history_snapshot'])
        history.append(resume_state['answer_message'])
        if resume_state.get('queue_submit'):
            batch = await get_text_queue().claim_continuation()
            history.extend(batch_messages(batch))
            await publish_queued_users(context, batch)
    elif retry_last:
        history = await db.get_conversation_messages(global_depth)
    elif queued_messages:
        # Current user input counts toward the configured message depth, as on
        # the old single-message path. Only the current batch may exceed it.
        prior_depth = max(0, global_depth - len(queued_messages))
        history = (await db.get_conversation_messages(prior_depth, before_record_id=queued_messages[0]['record_id'])
                   if prior_depth else [])
        history.extend(batch_messages(queued_messages))
    else:
        history = with_current_question(
            await db.get_conversation_messages(global_depth), text, content_override,
        )

    # Stage-2 自动全量压缩（仅在用户于设置中手动开启 auto_full_compress 时生效，默认关闭）
    if (
        resume_state is None
        and normalize_bool(UserDataManager.get('auto_full_compress', False), False)
        and prov_name and prov_data and model
    ):
        try:
            _limits = ModelClient.request_limits(prov_name, prov_data.get('base_url', ''), model)
            if _limits:
                from xgent_app.auto_compact import evaluate_compaction_need
                _plan = evaluate_compaction_need(history, system_prompt, _limits)
                if _plan.action == 'auto_compress':
                    _snap = await db.get_compression_snapshot()
                    if _snap and _snap.get('records'):
                        from xgent_app.compression import has_new_content
                        if has_new_content(_snap['records']):
                            _c_prov, _c_data, _c_model = ModelClient.resolve_role_provider_model(
                                'compression', prov_name, prov_data, model
                            )
                            _instruction = PromptFileManager.get('compression_prompt') or DEFAULT_COMPRESSION_PROMPT
                            _frozen = await build_compression_history(_snap, _instruction)
                            _c_summary = await generate_compression_summary(
                                _c_prov, _c_data, _c_model, _frozen, get_or_create_stop_event(), []
                            )
                            if _c_summary:
                                await db.add_chat_message(cid, 'assistant', f"[自动压缩上下文摘要]\n{_c_summary}")
                                history = [{'role': 'assistant', 'content': _c_summary}, {'role': 'user', 'content': text}]
                                logger.info(f"Stage-2 auto_full_compress triggered (util={_plan.utilization:.0%}, model={_c_prov}/{_c_model})")
        except Exception as _ac_exc:
            logger.warning(f"自动全量压缩跳过（保留原上下文）: {_ac_exc}")
    
    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id,
        action=constants.ChatAction.TYPING
    )

    # 根据流式/非流式开关选择回复方式
    stop_partial: List[str] = []
    token_text: List[str] = []   # token 用量文本出参，正文落库后再落库，保证顺序
    generated_reply = make_generated_reply_persistence(
        db, cid, update.effective_chat.id, attachment_generation, prov_name, model,
    )
    resume_tools = bool(native_session and native_session.mode == 'toolcall' and native_session.remaining)
    if resume_tools:
        response = native_tools.ModelReply('', native_session.reply)
        generated_reply.recorded = True
    elif stream_mode:
        # One streaming request: Web/CLI are immediate, Bot previews are paced.
        response = await send_streaming_response(
            update, context,
            prov_name, prov_data, model,
            system_prompt, history,
            stopped_partial_sink=stop_partial,
            token_text_sink=token_text,
            generated_reply=generated_reply,
        )
    else:
        response = await send_non_streaming_response(
            update, context,
            prov_name, prov_data, model,
            system_prompt, history,
            stopped_partial_sink=stop_partial,
            token_text_sink=token_text,
            generated_reply=generated_reply,
        )
    
    if not response:
        mark_outcome('stopped' if is_stop_requested() else 'failed')
        if is_stop_requested():
            # 用户在接收 AI 回复期间手动停止：保留用户消息与已生成的部分，
            # 记录“当前回复已被用户手动停止”，并跳过后续 Agent 协议执行。
            if trigger_status_msg is not None and trigger_status_iteration is not None:
                with contextlib.suppress(Exception):
                    await safe_edit_text(
                        trigger_status_msg,
                        build_agent_round_status(
                            trigger_status_iteration,
                            "stopped",
                            origin=agent_origin,
                        ),
                        reply_markup=None,
                    )
            if (not generated_reply.recorded
                    and attachment_generation == await db.get_attachment_generation()):
                await _record_user_stopped_reply(
                    db, cid, update.effective_chat.id,
                    stop_partial[0] if stop_partial else "",
                    provider=prov_name, model=model, reply=generated_reply, context=context,
                )
            return
        if trigger_status_msg is not None and trigger_status_iteration is not None:
            with contextlib.suppress(Exception):
                await safe_edit_text(
                    trigger_status_msg,
                    build_agent_round_status(
                        trigger_status_iteration,
                        "failed",
                        origin=agent_origin,
                    ),
                    reply_markup=None,
                )
        if not retry_last:
            await db.remove_last_chat_message(cid)
        return
    
    # 保存 AI 回复。
    if not generated_reply.recorded:
        generated_reply.record_id = await GlobalRecorder.record_ai_reply(
            response, update.effective_chat.id,
            provider=prov_name, model=model,
            metadata={**(await generated_image_metadata(generated_reply.artifacts, attachment_generation) or {}),
                      **live_reply_metadata(generated_reply)},
        )
        await db.add_chat_message(cid, 'assistant', response)
    await publish_saved_reply(context, getattr(generated_reply, 'record_id', None), generated_reply)
    # token 用量在正文落库之后落库，保证 timestamp 晚于正文，刷新后顺序为「输出 + tokens」。
    if token_text:
        _entry = token_text[0]
        token_row_id = await GlobalRecorder.record_token_usage(
            _entry['text'] if isinstance(_entry, dict) else _entry,
            update.effective_chat.id,
            usage=_entry.get('usage') if isinstance(_entry, dict) else None,
            model=model
        )
        if isinstance(_entry, dict) and _entry.get('message_ids'):
            from types import SimpleNamespace
            await publish_saved_reply(context, token_row_id, SimpleNamespace(presentation_message_ids=_entry['message_ids']))
    agent_turn_history: List[Dict[str, Any]] = list(history)
    if not resume_tools:
        agent_turn_history.append(response.capture.message(response) if isinstance(response, native_tools.ModelReply)
                                  else {'role': 'assistant', 'content': response})
    
    # --- Agent 模式：命令 / 读文件 / 发文件 / 写文件 / 媒体协议循环 ---
    pending_round_status_msg = trigger_status_msg
    pending_round_iteration = trigger_status_iteration

    if agent_mode:
        while True:
            if is_stop_requested():
                mark_outcome('stopped')
                if pending_round_status_msg is not None and pending_round_iteration is not None:
                    with contextlib.suppress(Exception):
                        await safe_edit_text(
                            pending_round_status_msg,
                            build_agent_round_status(
                                pending_round_iteration,
                                "stopped",
                                origin=agent_origin,
                            ),
                            reply_markup=None,
                        )
                with message_presentation({'kind': 'agent_status', 'terminal_status': 'stopped'}):
                    await safe_send_message(context, update.effective_chat.id,
                        "⏹ 已停止，已有结果保留。")
                break
            if native_session is not None and native_session.mode == 'toolcall':
                protocol_blocks = native_session.remaining or [native_tools.operation(c) for c in getattr(response, 'capture', native_session.reply).calls]
                native_session.remaining = []
            else:
                protocol_blocks = AgentExecutor.extract_protocol_blocks(response)
            if pending_round_status_msg is not None:
                # 等待提示是临时消息：新响应到达即删除。对应轮次的 ✅ 完成状态
                # 已在该轮执行结束时发到聊天底部，无需再原地编辑旧消息。
                with contextlib.suppress(Exception):
                    await pending_round_status_msg.delete()
                pending_round_status_msg = None
                pending_round_iteration = None
            if not protocol_blocks:
                if ((native_session is None or native_session.mode == 'fence')
                        and AgentExecutor.has_unclosed_protocol_block(response)):
                    # 有开始行但没闭合：解析器会停止扫描，后面的协议全部不执行。
                    # 以前这是完全静默的，用户只看到 AI 说要做事却什么也没发生。
                    await safe_send_message(
                        context,
                        update.effective_chat.id,
                        "⚠️ 检测到未闭合的协议块（缺少结束标记或收尾的三反引号），"
                        "本轮没有执行任何操作。可以让 AI 重新输出一次。",
                    )
                break  # AI 没有请求任何操作

            # 中间轮次若包含 HTML / SVG / Mermaid，当轮立刻发送预览图与交互入口，
            # 不必攒到整轮对话全部结束后才一股脑堆在末尾。
            turn_now = current_turn()
            if turn_now is not None and turn_now.replies:
                saved_facts = turn_now.replies[-1]
                if saved_facts.get('record_id') is not None and not saved_facts.get('pages_delivered'):
                    record_now = await db.get_display_message(saved_facts['record_id'])
                    if record_now:
                        try:
                            from xgent_app.visual_pages import deliver_reply_pages
                            await deliver_reply_pages(globals(), context, record_now, saved_facts)
                        except Exception as exc:
                            logger.warning(
                                '中间轮次视觉预览投递未完成：%s',
                                str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                            )

            operation_iteration = agent_iteration + 1
            round_state = AgentRoundState()
            form_shown = False  # ask 协议：本轮弹了表单则结束循环、等用户提交后再恢复
            provider_api_format = str(prov_data.get('api_format', 'openai'))
            with message_presentation({'kind': 'agent_status', 'mode': 'folded', 'transient': True}):
                agent_stop_msg = await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=build_agent_round_status(
                        operation_iteration,
                        "running",
                        origin=agent_origin,
                        operation_count=len(protocol_blocks),
                    ),
                    reply_markup=build_stop_keyboard()
                )

            # 命令执行期间保持聊天顶栏 typing 状态；max_duration 仅作异常防泄漏兜底，
            # 正常路径在操作循环结束后立即停止。
            typing_stop = asyncio.Event()
            main_task = asyncio.current_task()
            typing_task = asyncio.create_task(
                keep_typing_while_waiting(
                    context, update.effective_chat.id, typing_stop, max_duration=1800.0,
                    watch_task=main_task
                )
            )

            from xgent_app.tool_context import (
                active_tool_result, ToolResultScope, freeze_tool_message, TOOL_CONTEXT,
            )
            retain_tools = normalize_bool(UserDataManager.get('readx_persist_context', False), False)
            scope_token = active_tool_result.set(None)

            async def add_tool_context(message):
                message = dict(message)
                is_native = bool(native_session and native_session.mode == 'toolcall' and native_session.current)
                if is_native:
                    message['native_result'] = {'id': native_session.current, 'run_id': native_session.run_id,
                                                'response_id': native_session.current_response_id,
                                                **native_session.current_outcome}
                if retain_tools or is_native:
                    stored = message
                    if is_native and not retain_tools and isinstance(message.get('content'), list):
                        stored = {**message, 'content': [p for p in message['content'] if p.get('type') == 'text'] +
                            [{'type': 'text', 'text': '[原生附件仅用于该回合；工具留存已关闭。]'}]}
                    payload = await asyncio.to_thread(
                        freeze_tool_message, stored, ArtifactManager.save_binary_upload,
                    )
                    scope = active_tool_result.get()
                    row_id = await db.persist_tool_context(
                        scope.row_ids if scope else [], payload,
                        update.effective_chat.id, attachment_generation,
                    )
                    message[TOOL_CONTEXT] = row_id
                round_state.add_context(message)
                if is_native:
                    native_session.current_results.append(round_state.continuation_messages[-1])

            async def finish_native_operation():
                if native_session is None or native_session.mode != 'toolcall':
                    return
                before = len(round_state.continuation_messages)
                native_session.finish(round_state.continuation_messages)
                for synthesized in round_state.continuation_messages[before:]:
                    visible_anchor = current_turn().last_record_id
                    await GlobalRecorder.record(MessageType.AGENT_RESULT, 'system', synthesized['content'],
                        chat_id=update.effective_chat.id, metadata={'model_context': {'version': 1, 'messages': [synthesized], 'assets': []},
                        'message_policy': {'version': 1, 'purpose': 'model_context', 'speaker': 'tool', 'audience': [], 'model_context': True,
                                           'origin': current_scope().origin, 'transient': False}})
                    current_turn().last_record_id = visible_anchor

            try:
                def _smart_match_notice(blk: Dict[str, Any]) -> str:
                    """协议块 nonce 智能匹配时的提示文本（用户与 AI 共用）。"""
                    if not blk.get("smart_matched"):
                        return ""
                    sim_pct = int(blk.get("similarity", 0) * 100)
                    return (
                        "⚠️ 协议块 nonce 不相同，已智能匹配"
                        f"（相似度 {sim_pct}%），下次务必注意 "
                        "<<BEGIN_ 和 <<END_ 的 nonce 保持完全一致。"
                    )

                def _ctx_with_notice(msg: Dict[str, Any], notice: str) -> Dict[str, Any]:
                    """在上下文消息末尾追加智能匹配提示，原消息不被修改。"""
                    if not notice:
                        return msg
                    out = dict(msg)
                    content = out.get('content', '')
                    out['content'] = ([*content, {'type': 'text', 'text': notice}]
                                      if isinstance(content, list) else str(content) + '\n\n' + notice)
                    return out

                from xgent_app.parallel_tools import (
                    DEFAULT_MAX_PARALLEL_READ_TOOLS,
                    execute_read_only_wave,
                    plan_parallel_read_waves,
                    select_runnable_wave_items,
                )
                parallel_read_enabled = normalize_bool(
                    UserDataManager.get('parallel_read_tools', True), True
                )
                parallel_waves = (
                    plan_parallel_read_waves(protocol_blocks)
                    if parallel_read_enabled
                    else {}
                )
                prefetched_operations: Dict[int, Any] = {}

                from xgent_app.agent_dispatch import STANDARD_PROTOCOL_TYPES
                permission_mode = str(UserDataManager.get('agent_permission_mode', 'full_auto') or 'full_auto')
                hooks_cfg = str(DATA_PATHS.root / 'hooks.json') if 'DATA_PATHS' in globals() else None
                for protocol_index, block in enumerate(protocol_blocks):
                    await finish_native_operation()
                    if is_stop_requested():
                        round_state.should_continue = False
                        break
                    if protocol_index in parallel_waves:
                        wave_items = select_runnable_wave_items(
                            parallel_waves[protocol_index],
                            executed_keys=(
                                native_session.executed
                                if native_session is not None
                                else None
                            ),
                        )
                        _subagent_rt = {
                            'chat_id': BotConfig.AUTHORIZED_USER_ID,
                            'timezone': SelfTriggerManager.DEFAULT_TIMEZONE,
                            'activate_trigger': (
                                SelfTriggerManager._activate_task
                                if SelfTriggerManager._scheduler is not None else None
                            ),
                            'cancel_trigger': SelfTriggerManager.cancel,
                            'delete_conversation': delete_conversation,
                            'deliver_progress': SelfTriggerManager.deliver_subagent_progress,
                            'require_report': (
                                native_session.mode == 'toolcall'
                                if native_session is not None
                                else UserDataManager.get('agent_call_mode', 'fence') == 'toolcall'
                            ),
                        }
                        if wave_items:
                            prefetched_operations.update(
                                await execute_read_only_wave(
                                    wave_items,
                                    lambda blk: dispatch_standard_protocol(
                                        blk,
                                        executor=AgentExecutor,
                                        provider_api_format=provider_api_format,
                                        stop_event_factory=get_or_create_stop_event,
                                        logger=logger,
                                        search_api_key=BotConfig.TAVILY_API_KEY,
                                        permission_mode=permission_mode,
                                        hooks_config_path=hooks_cfg,
                                        subagent_runtime=_subagent_rt,
                                    ),
                                    max_concurrency=DEFAULT_MAX_PARALLEL_READ_TOOLS,
                                    stop_event=get_or_create_stop_event(),
                                    stop_checker=is_stop_requested,
                                )
                            )
                            if is_stop_requested():
                                round_state.should_continue = False
                                break

                    # 分级人工审批（HITL）：仅当用户在设置中将 agent_permission_mode 设为 approve_writes 时触发
                    _call_approval_key = f"{block.get('native_call_id') or protocol_index}:{block.get('type')}"
                    _approved_set = getattr(native_session, 'approved_calls', set()) if native_session is not None else set()
                    _denied_set = getattr(native_session, 'denied_calls', set()) if native_session is not None else set()
                    if permission_mode == 'approve_writes' and block['type'] not in {'ask', 'over'}:
                        from xgent_app.agent_hooks import classify_tool_risk
                        _risk = classify_tool_risk(block)
                        if _risk != 'read' and _call_approval_key not in _approved_set and _call_approval_key not in _denied_set:
                            from xgent_app.agent_ask import AskForm, AskQuestion
                            _tool_label = str(block.get('mcp_wire_name') or block.get('type') or '')
                            _preview = (str(block.get('path') or '') + ' ' + str(block.get('body') or '')).strip()[:240]
                            _approval_form = AskForm(questions=[AskQuestion(
                                qid='0', label='审批', qtype='single',
                                prompt=f"是否批准执行 [{_risk}] 操作 `{_tool_label}`？\n预览：{_preview or '(无参数)'}",
                                options=['批准执行', '拒绝执行'],
                            )])
                            _ask_id = PENDING_ASKS.new_id()
                            _pending_appr = PendingAsk(
                                ask_id=_ask_id,
                                conversation_id=cid,
                                form=_approval_form,
                                generation=attachment_generation,
                                turn_history_snapshot=list(agent_turn_history) + list(round_state.continuation_messages),
                                agent_iteration=agent_iteration,
                                chat_id=update.effective_chat.id,
                                origin=AgentTurnOrigin.ask(),
                                form_bot=context.bot.original,
                                native_session=native_session,
                                reply_group_id=current_turn().reply_group_id,
                            )
                            _pending_appr.approval_meta = {
                                'call_key': _call_approval_key,
                                'summary': f"{_tool_label} ({_risk})",
                            }
                            if native_session is not None and native_session.mode == 'toolcall':
                                native_session.remaining = list(protocol_blocks[protocol_index:])
                                import copy as _copy
                                native_session.presentation = {
                                    'replies': _copy.deepcopy(current_turn().replies),
                                    'operations': _copy.deepcopy(current_turn().operations),
                                    'started_at': current_turn().started_at,
                                }
                            PENDING_ASKS.put(_pending_appr)
                            with message_presentation({'kind': 'agent_result', 'mode': current_turn().mode, 'ask_id': _ask_id, 'purpose': 'form'}):
                                _appr_msg = await context.bot.send_message(
                                    chat_id=update.effective_chat.id,
                                    text=f"🛡️ 权限确认（approve_writes）：请批准或拒绝 `{_tool_label}` 操作。",
                                    reply_markup=_approval_form.build_keyboard(_ask_id, _pending_appr.draft),
                                )
                            with contextlib.suppress(Exception):
                                _pending_appr.form_message_id = _appr_msg.message_id
                            queue = get_text_queue()
                            await queue.start()
                            await db.queue_wait_ask(current_scope(), queue.instance)
                            mark_outcome('ask')
                            await persist_agent_result(
                                recorder=GlobalRecorder,
                                message_type=MessageType.AGENT_RESULT,
                                database=db,
                                conversation_id=cid,
                                chat_id=update.effective_chat.id,
                                notice=f"[权限审批] 等待用户确认 {_tool_label} ({_risk})",
                                display_metadata={'ask_form': _pending_appr.web_snapshot(), **({'web_live': {
                                    'epoch': context.bot.outbox.snapshot()['epoch'], 'message_ids': [_appr_msg.message_id]}}
                                    if getattr(context.bot, 'outbox', None) is not None else {})},
                            )
                            _pending_appr.form_record_id = current_turn().last_record_id
                            await publish_saved_reply(context, _pending_appr.form_record_id)
                            form_shown = True
                            round_state.should_continue = False
                            break

                    if native_session is not None and not native_session.claim(block):
                        continue
                    if _call_approval_key in _denied_set:
                        _deny_op = failed_result(block['type'], f"[{block['type']}结果] 用户在权限确认中拒绝了该操作。")
                        await add_tool_context(_ctx_with_notice(_deny_op['context_message'], None))
                        round_state.over_blocked = True
                        continue
                    _effective_perm = 'full_auto' if _call_approval_key in _approved_set else permission_mode
                    active_tool_result.set(ToolResultScope() if retain_tools or (native_session and native_session.mode == 'toolcall') else None)
                    smart_notice = _smart_match_notice(block)
                    block_type = block['type']
                    if current_turn() is not None:
                        current_turn().start_operation(block)
                        await _sync_protocol_states(context)
                    round_state.note_over_eligibility(block_type)

                    if block_type in STANDARD_PROTOCOL_TYPES:
                        from xgent_app.conversation_branching import record_operation, operation_effect
                        await record_operation(db, block_type, operation_effect(block_type),
                                               {'protocol_index': protocol_index})

                    # 智能匹配时，先把"系统提示"发到聊天，放在执行结果前面，让用户也能看到
                    if smart_notice:
                        sys_notice = f"系统提示：{smart_notice}"
                        with message_presentation({'kind': 'agent_result', 'purpose': 'status', 'audience': []}):
                            await safe_send_message(
                                context,
                                update.effective_chat.id,
                                sys_notice,
                            )
                            await persist_agent_result(
                                recorder=GlobalRecorder,
                                message_type=MessageType.AGENT_RESULT,
                                database=db,
                                conversation_id=cid,
                                chat_id=update.effective_chat.id,
                                notice=sys_notice,
                            )

                    # over 协议：模型声明"这一轮不必把结果回灌给我"，并把收尾语预先写在
                    # 块里。这里只发出去，不执行、不进回灌载荷。拦不拦得住由循环末尾的
                    # apply_over 定——白名单外的协议或任何一个失败都会作废它。
                    # 收尾语无条件发出：即便 over 随后作废，模型改口的话会跟在它后面。
                    # 仅保存显示记录；presentation_note 不参与模型上下文。
                    if block_type == 'over':
                        round_state.over_text = str(block.get('body') or '').strip()
                        if round_state.over_text:
                            await GlobalRecorder.record('presentation_note', 'assistant', round_state.over_text,
                                chat_id=update.effective_chat.id)
                            with message_presentation({'kind': 'presentation_note', 'mode': current_turn().mode}), web_display_scope(build_web_display(round_state.over_text, mode=current_turn().mode)):
                                await safe_send_message(context, update.effective_chat.id,
                                    markdown_to_telegram_html(round_state.over_text), parse_mode=constants.ParseMode.HTML)
                        continue

                    if block_type == 'run':
                        await context.bot.start_command_display(update.effective_chat.id, build_stop_keyboard())
                    if protocol_index in prefetched_operations:
                        standard_operation = prefetched_operations.pop(protocol_index)
                    else:
                        standard_operation = await dispatch_standard_protocol(
                            block,
                            executor=AgentExecutor,
                            provider_api_format=provider_api_format,
                            stop_event_factory=get_or_create_stop_event,
                            logger=logger,
                            search_api_key=BotConfig.TAVILY_API_KEY,
                            permission_mode=_effective_perm,
                            hooks_config_path=hooks_cfg,
                            subagent_runtime={
                                'chat_id': BotConfig.AUTHORIZED_USER_ID,
                                'timezone': SelfTriggerManager.DEFAULT_TIMEZONE,
                                'activate_trigger': (
                                    SelfTriggerManager._activate_task
                                    if SelfTriggerManager._scheduler is not None else None
                                ),
                                'cancel_trigger': SelfTriggerManager.cancel,
                                'delete_conversation': delete_conversation,
                                'deliver_progress': SelfTriggerManager.deliver_subagent_progress,
                                'require_report': (
                                    native_session.mode == 'toolcall'
                                    if native_session is not None
                                    else UserDataManager.get('agent_call_mode', 'fence') == 'toolcall'
                                ),
                            },
                        )
                    if standard_operation is not None:
                        if not standard_operation.get('success'):
                            round_state.over_blocked = True
                        elif (
                            block_type == 'subagent_report'
                            and standard_operation.get('final_report')
                            and round_state.over_text is None
                        ):
                            round_state.over_text = str(standard_operation.get('summary') or '已提交最终报告')
                        operation_notice = standard_operation['notice']
                        operation_presentation = build_standard_operation_presentation(
                            standard_operation
                        )
                        await persist_standard_operation_result(
                            recorder=GlobalRecorder,
                            message_type=MessageType.AGENT_RESULT,
                            database=db, conversation_id=cid,
                            chat_id=update.effective_chat.id,
                            operation=standard_operation, presentation=operation_presentation,
                        )
                        await add_tool_context(
                            _ctx_with_notice(standard_operation['context_message'], smart_notice)
                        )
                        # An operation has already happened. Save it and make it
                        # visible to the model before attempting any UI output.
                        if operation_presentation is not None:
                            await safe_send_message(
                                context,
                                update.effective_chat.id,
                                operation_presentation,
                                parse_mode=constants.ParseMode.HTML,
                            )
                        round_state.should_continue = True
                        await _sync_protocol_states(context)
                        continue

                    if block_type == 'sendfile':
                        from xgent_app.conversation_branching import record_operation
                        await record_operation(db, 'sendfile', 'external')
                        sendfile_notice = await execute_sendfile_protocol(
                            block['body'],
                            executor=AgentExecutor,
                            context=context,
                            chat_id=update.effective_chat.id,
                            api_base_url=BotConfig.API_BASE_URL,
                            local_api_host_data_dir=_LOCAL_API_HOST_DATA_DIR,
                            local_api_container_data_dir=_LOCAL_API_CONTAINER_DATA_DIR,
                            max_file_size=AgentExecutor.MAX_FILE_SIZE,
                            safe_send_message=safe_send_message,
                            safe_text=safe_text,
                            logger=logger,
                            cancel_task_quietly=cancel_task_quietly,
                        )
                        if sendfile_notice:
                            file_record_id = await persist_agent_result(
                                recorder=GlobalRecorder,
                                message_type=MessageType.AGENT_RESULT,
                                database=db,
                                conversation_id=cid,
                                chat_id=update.effective_chat.id,
                                notice=sendfile_notice,
                            )
                            from types import SimpleNamespace
                            sender = current_turn().last_message
                            file_reply = (SimpleNamespace(presentation_message_ids=[sender.message_id])
                                          if sender and getattr(sender, 'file_delivery', None) else None)
                            await publish_saved_reply(context, file_record_id, file_reply)
                            await add_tool_context(
                                _ctx_with_notice(build_sendfile_context_message(sendfile_notice), smart_notice)
                            )
                            round_state.should_continue = True
                        continue

                    if block_type == 'file':
                        from xgent_app.conversation_branching import record_operation
                        await record_operation(db, 'file', 'local_reversible', {'path': block.get('path', '')})
                        filename = block['path']
                        file_notice = ""
                        try:
                            written_file = await write_text_protocol_file(
                                block, executor=AgentExecutor
                            )
                            current_turn().observe_operation({'success': True})
                            file_notice = await present_written_agent_file(
                                written_file,
                                protocol="file",
                                context=context,
                                chat_id=update.effective_chat.id,
                                safe_send_message=safe_send_message,
                                safe_text=safe_text,
                                html_parse_mode=constants.ParseMode.HTML,
                            )
                        except Exception as e:
                            logger.error(f"Agent写入文件失败: {e}")
                            current_turn().observe_operation({'success': False})
                            round_state.over_blocked = True
                            from xgent_app.error_reporting import error_text
                            file_notice = error_text(f"[file结果] 写入失败: {filename}。错误: {redact_sensitive_text(str(e))}")
                            await safe_send_message(context, update.effective_chat.id,
                                                    html.escape(file_notice), parse_mode=constants.ParseMode.HTML)

                        if file_notice:
                            await persist_agent_result(
                                recorder=GlobalRecorder,
                                message_type=MessageType.AGENT_RESULT,
                                database=db,
                                conversation_id=cid,
                                chat_id=update.effective_chat.id,
                                notice=file_notice,
                            )
                            await add_tool_context(
                                _ctx_with_notice(build_file_context_message(file_notice), smart_notice)
                            )
                            round_state.should_continue = True
                        continue

                    if block_type == 'file_base64':
                        from xgent_app.conversation_branching import record_operation
                        await record_operation(db, 'file_base64', 'local_reversible', {'path': block.get('path', '')})
                        filename = block['path']
                        file_notice = ""
                        try:
                            written_file = await write_base64_protocol_file(
                                block, executor=AgentExecutor
                            )
                            current_turn().observe_operation({'success': True})
                            file_notice = await present_written_agent_file(
                                written_file,
                                protocol="file:base64",
                                context=context,
                                chat_id=update.effective_chat.id,
                                safe_send_message=safe_send_message,
                                safe_text=safe_text,
                                html_parse_mode=constants.ParseMode.HTML,
                            )
                        except Exception as e:
                            logger.error(f"Agent base64 写入文件失败: {e}")
                            current_turn().observe_operation({'success': False})
                            round_state.over_blocked = True
                            from xgent_app.error_reporting import error_text
                            file_notice = error_text(f"[file:base64结果] 写入失败: {filename}。错误: {redact_sensitive_text(str(e))}")
                            await safe_send_message(context, update.effective_chat.id,
                                                    html.escape(file_notice), parse_mode=constants.ParseMode.HTML)

                        if file_notice:
                            await persist_agent_result(
                                recorder=GlobalRecorder,
                                message_type=MessageType.AGENT_RESULT,
                                database=db,
                                conversation_id=cid,
                                chat_id=update.effective_chat.id,
                                notice=file_notice,
                            )
                            await add_tool_context(
                                _ctx_with_notice(build_file_context_message(file_notice, protocol="file:base64"), smart_notice)
                            )
                            round_state.should_continue = True
                        continue

                    if block_type == 'ask':
                        from xgent_app.conversation_branching import record_operation
                        await record_operation(db, 'ask', 'read_only')
                        ask_form, ask_err = (block['ask_form'], None) if block.get('ask_form') else parse_ask_form(block.get('body') or '')
                        if ask_err:
                            # 格式错误：回灌给模型让它改正，不阻断、不抛异常。
                            await safe_send_message(
                                context, update.effective_chat.id, f"⚠️ {ask_err}",
                            )
                            await persist_agent_result(
                                recorder=GlobalRecorder,
                                message_type=MessageType.AGENT_RESULT,
                                database=db,
                                conversation_id=cid,
                                chat_id=update.effective_chat.id,
                                notice=f"[ask结果] {ask_err}",
                            )
                            await add_tool_context(
                                _ctx_with_notice(build_ask_context_message(f"[ask结果] {ask_err}"), smart_notice)
                            )
                            round_state.should_continue = True
                            continue
                        # 解析成功：快照当前内存历史（含 readx 多模态），存挂起表单，
                        # 发出表单消息，本轮就此结束——释放锁，等用户在任一端提交后恢复。
                        ask_id = PENDING_ASKS.new_id()
                        pending = PendingAsk(
                            ask_id=ask_id,
                            conversation_id=cid,
                            form=ask_form,
                            generation=attachment_generation,
                            turn_history_snapshot=list(agent_turn_history) + list(round_state.continuation_messages),
                            agent_iteration=agent_iteration,
                            chat_id=update.effective_chat.id,
                            origin=AgentTurnOrigin.ask(),
                            form_bot=context.bot.original,
                            native_session=native_session,
                            reply_group_id=current_turn().reply_group_id,
                        )
                        if native_session is not None and native_session.mode == 'toolcall':
                            native_session.remaining = list(protocol_blocks[protocol_index + 1:])
                            native_session.trace('tool_waiting', response_id=native_session.current_response_id,
                                                 call_id=native_session.current, ask_id=ask_id,
                                                 remaining_calls=len(native_session.remaining))
                            import copy
                            native_session.presentation = {'replies': copy.deepcopy(current_turn().replies),
                                'operations': copy.deepcopy(current_turn().operations), 'started_at': current_turn().started_at}
                        form_header = (
                            "📝 需要你的输入：填好后点「✅ 提交」。\n"
                            "🔒 密钥不发送给 AI。"
                        )
                        PENDING_ASKS.put(pending)
                        with message_presentation({'kind': 'agent_result', 'mode': current_turn().mode, 'ask_id': ask_id, 'purpose': 'form'}):
                            form_msg = await context.bot.send_message(
                                chat_id=update.effective_chat.id, text=form_header,
                                reply_markup=ask_form.build_keyboard(ask_id, pending.draft))
                        with contextlib.suppress(Exception):
                            pending.form_message_id = form_msg.message_id
                        queue = get_text_queue()
                        await queue.start()
                        await db.queue_wait_ask(current_scope(), queue.instance)
                        mark_outcome('ask')
                        await persist_agent_result(
                            recorder=GlobalRecorder,
                            message_type=MessageType.AGENT_RESULT,
                            database=db,
                            conversation_id=cid,
                            chat_id=update.effective_chat.id,
                            notice=f"[ask] 已向用户弹出表单（{len(ask_form.questions)} 个问题），等待提交。",
                            display_metadata={'ask_form': pending.web_snapshot(), **({'web_live': {
                                'epoch': context.bot.outbox.snapshot()['epoch'], 'message_ids': [form_msg.message_id]}}
                                if getattr(context.bot, 'outbox', None) is not None else {})},
                        )
                        pending.form_record_id = current_turn().last_record_id
                        await publish_saved_reply(context, pending.form_record_id)
                        form_shown = True
                        if current_turn() is not None:
                            current_turn().reason = '📝 等待填写表单。'
                        round_state.should_continue = False
                        break  # 一条消息只处理第一个 ask 表单，其余忽略

                    if block_type in {'shell', 'stdin', 'shellkill'}:
                        from xgent_app.conversation_branching import record_operation
                        await record_operation(db, block_type, 'unknown')
                        shell_execution = await execute_shell_protocol(
                            block,
                            shell_manager=AgentShellSessionManager,
                            executor=AgentExecutor,
                            stop_event_factory=get_or_create_stop_event,
                            stop_requested=is_stop_requested,
                        )
                        shell_result = shell_execution['result']
                        if not shell_result.get('success'):
                            round_state.over_blocked = True
                        session_id = shell_execution['session_id']
                        command = shell_execution['command']
                        output = shell_execution['output']
                        if not shell_result.get('success'):
                            from xgent_app.error_reporting import error_text
                            output = error_text(output)
                        # 人看的结果保留本次捕获内容；模型上下文仍由 build_shell_notice 限长。
                        display_output = output

                        action_label = {
                            'shell': '启动会话',
                            'stdin': '输入会话',
                            'shellkill': '关闭会话',
                        }[block_type]
                        pause_note = ""
                        pause_display_text, round_state.pause_message = get_shell_pause_messages(
                            str(shell_result.get('pause_reason') or '')
                        )
                        if shell_result.get('running'):
                            pause_note = "\n" + pause_display_text

                        shell_presentation = build_shell_presentation(
                            action_label=action_label,
                            shell_result=shell_result,
                            session_id=session_id,
                            display_output=display_output,
                            pause_note=pause_note,
                        )
                        shell_notice = build_shell_notice(
                            action_label,
                            shell_result,
                            session_id,
                            command,
                            output
                        )
                        await persist_agent_result(
                            recorder=GlobalRecorder,
                            message_type=MessageType.AGENT_RESULT,
                            database=db,
                            conversation_id=cid,
                            chat_id=update.effective_chat.id,
                            notice=shell_notice,
                            display_metadata={"display": {
                                "content": shell_presentation, "parse_mode": "HTML",
                            }},
                        )
                        await add_tool_context(
                            _ctx_with_notice(build_shell_context_message(
                                shell_notice, running=bool(shell_result.get('running')),
                            ), smart_notice)
                        )
                        await safe_send_message(
                            context,
                            update.effective_chat.id,
                            shell_presentation,
                            parse_mode=constants.ParseMode.HTML
                        )
                        round_state.should_continue = True
                        # A running shell still allows later stdin/shellkill
                        # blocks in this response, in their original order.
                        continue

                    if block_type == 'media':
                        from xgent_app.conversation_branching import record_operation
                        await record_operation(db, 'media', 'external')
                        media_prompt = block['body']
                        await GlobalRecorder.record(
                            msg_type=MessageType.AGENT_CMD,
                            role='system',
                            content=f"[Agent媒体生成] {redact_media_data(media_prompt)}",
                            chat_id=update.effective_chat.id
                        )

                        async def finalize_media_result(result):
                            notice, artifacts = build_external_media_output(result, media_prompt)
                            metadata = await generated_image_metadata(artifacts, attachment_generation) or {}
                            metadata['attachment_generation'] = attachment_generation
                            metadata['ai_generation'] = {'provider':result.get('provider_name',''), 'model':result.get('model_name',''), 'generated_at':time.time()}
                            if result.get('input_files'):
                                metadata['media_inputs'] = result['input_files']
                            result['record_id'] = await persist_media_result(
                                recorder=GlobalRecorder,
                                database=db,
                                conversation_id=cid,
                                chat_id=update.effective_chat.id,
                                notice=notice,
                                metadata=metadata,
                            )
                            result['image_attachment_ids'] = [
                                ref['id'] for ref in (metadata or {}).get('attachments', [])
                            ]
                            result['persisted_notice'] = notice
                            result['artifacts'] = artifacts

                        async def generate_requested_media(body):
                            return await run_media_protocol(
                                body, conversation_generation=attachment_generation,
                            )

                        try:
                            media_execution = await execute_media_generation(
                                media_prompt,
                                context=context,
                                chat_id=update.effective_chat.id,
                                generate_media=generate_requested_media,
                                keep_typing=keep_typing_while_waiting,
                                stop_event_factory=get_or_create_stop_event,
                                stop_requested=is_stop_requested,
                                build_stop_keyboard=build_stop_keyboard,
                                safe_edit_text=safe_edit_text,
                                cancel_task_quietly=cancel_task_quietly,
                                finalize_result=finalize_media_result,
                            )
                        except AttachmentContextError as exc:
                            mark_outcome('failed')
                            failure = await GlobalRecorder.record_error(exc, update.effective_chat.id, source='media_save')
                            await safe_edit_text(agent_stop_msg, failure, reply_markup=None)
                            return
                        if media_execution['stopped']:
                            round_state.should_continue = False
                            break
                        media_result = media_execution['result']

                        media_notice = media_result['persisted_notice']
                        media_artifacts = media_result['artifacts']

                        await send_media_generation_result(
                            media_result,
                            media_artifacts,
                            media_notice,
                            context=context,
                            chat_id=update.effective_chat.id,
                            send_artifacts=send_generated_media_artifacts,
                            safe_send_message=safe_send_message,
                            safe_text=safe_text,
                            logger=logger,
                        )
                        await publish_saved_reply(context, media_result.get('record_id'))

                        await add_tool_context(
                            _ctx_with_notice(await build_media_continuation_message(media_result, media_prompt), smart_notice)
                        )
                        round_state.should_continue = True
            
            finally:
                active_tool_result.reset(scope_token)
                # 放进 finally：run 分支抛错时（磁盘满等）如果不清理，
                # typing 状态会空转到 max_duration 才停。
                typing_stop.set()
                await cancel_task_quietly(typing_task)
                await _sync_protocol_states(context, terminal=True)

            # ask 表单已弹出：本轮到此结束，释放锁，等用户在任一端提交后由
            # resume_from_ask 重新进入。把"进行中"状态改成"等待填写"，不再叫模型。
            if form_shown:
                current_turn().awaiting_input = True
                if not getattr(agent_stop_msg, 'hidden', False):
                    with contextlib.suppress(Exception):
                        await safe_edit_text(
                            agent_stop_msg,
                            build_agent_round_status(
                                operation_iteration,
                                "completed",
                                origin=agent_origin,
                                operation_count=len(protocol_blocks),
                            ),
                            reply_markup=None,
                        )
                break

            # over 协议的拦截点，全局就这一处：模型说了不必回灌，且这一轮每个操作都成功，
            # 就把回灌载荷丢掉，让下面的协调器落到"没有新上下文"那条既有分支——正常收尾、
            # 不再叫一次模型。该发的结果已经发了，该落库的也已经落库了。
            round_status_text = build_agent_round_status(
                operation_iteration, 'failed' if any(op.get('success') is False for op in current_turn().operations if op.get('reply_record_id') == current_turn().replies[-1].get('record_id')) else 'completed', origin=agent_origin,
                operation_count=len(protocol_blocks))
            if resume_tools:
                # This batch follows ask in the same model response, so over
                # cannot become eligible merely because the form was submitted.
                round_state.over_blocked = True
                resume_tools = False
            completion_sent = False
            if not form_shown:
                await finish_native_operation()
            # Finish this operation round before claiming another user input.
            # Both durable timestamps and live delivery then place the count
            # before a queued message, rather than underneath that new message.
            if round_state.should_continue and not is_stop_requested():
                with contextlib.suppress(Exception):
                    await GlobalRecorder.record(MessageType.AGENT_STATUS, 'assistant', round_status_text,
                        chat_id=update.effective_chat.id)
                await _move_status_message_to_bottom(agent_stop_msg, context,
                    update.effective_chat.id, round_status_text)
                completion_sent = True
            batch = []
            if (round_state.should_continue and round_state.has_context and not is_stop_requested()
                    and agent_iteration + 1 <= max_agent_iterations and get_conversations().text_queue is not None):
                batch = await get_text_queue().claim_continuation()
                if batch:
                    await publish_queued_users(context, batch)
                    for message in batch_messages(batch):
                        round_state.add_context(message)
            if not batch:
                round_state.apply_over()

            round_decision = plan_agent_round_transition(
                round_state,
                stop_requested=is_stop_requested(),
                agent_turn_history=agent_turn_history,
            )
            if is_stop_requested():
                round_decision['status_text'] = '⏹ 已停止，已有结果保留。'

            if round_decision['status_text'] is not None:
                with contextlib.suppress(Exception):
                    with message_presentation({'kind': 'agent_status',
                            **({'terminal_status': 'stopped'} if is_stop_requested() else {})}):
                        await safe_edit_text(agent_stop_msg, round_decision['status_text'], reply_markup=None)
                if not round_decision['continue_loop']:
                    # 终态状态（停止/超限/失败）是这条消息最终呈现的文字，落库一份
                    with contextlib.suppress(Exception):
                        status_row_id = await GlobalRecorder.record(
                            MessageType.AGENT_STATUS, 'assistant',
                            round_decision['status_text'],
                            chat_id=update.effective_chat.id,
                        )
                        if is_stop_requested() and current_turn() is not None:
                            current_turn().last_record_id = status_row_id

            # 每轮的 ✅ 状态行是用户在 Telegram/网页上真实看到的内容，落库一份：
            # 刷新后的历史显示与实时流逐字一致（AGENT_STATUS 只进显示，不进 AI 上下文）。
            if round_decision['show_completion_status'] and not is_stop_requested() and not completion_sent:
                with contextlib.suppress(Exception):
                    await GlobalRecorder.record(
                        MessageType.AGENT_STATUS, 'assistant', round_status_text,
                        chat_id=update.effective_chat.id,
                    )

            if not round_decision['continue_loop']:
                if round_decision['show_completion_status'] and round_decision['status_text'] is None and not completion_sent:
                    # 完成状态紧跟本轮执行结果，不再原地编辑
                    await _move_status_message_to_bottom(
                        agent_stop_msg,
                        context,
                        update.effective_chat.id,
                        round_status_text,
                    )
                break

            # 轮次继续：立刻把本轮 ✅ 发到执行结果之后
            if not completion_sent:
                await _move_status_message_to_bottom(agent_stop_msg, context,
                    update.effective_chat.id, round_status_text)

            # Continue from this turn's in-memory transcript. Re-reading global history here would
            # duplicate just-recorded Agent results and make prompt caching worse.
            agent_iteration = await _reserve_agent_turn_iteration(db)
            if agent_iteration > max_agent_iterations:
                mark_outcome('failed')
                await safe_send_message(
                    context,
                    update.effective_chat.id,
                    build_agent_round_status(
                        agent_iteration,
                        "limit",
                        origin=agent_origin,
                        max_iterations=max_agent_iterations,
                    ),
                )
                break

            next_history = round_decision['next_history']
            # 等待 AI 期间不再发临时提示，保持聊天只有"进行中/已完成"两条状态；
            # 顶栏 typing 保活已足够提示系统仍在工作。
            pending_round_status_msg = None
            pending_round_iteration = None

            stop_partial = []
            token_text = []
            generated_reply = make_generated_reply_persistence(
                db, cid, update.effective_chat.id, attachment_generation, prov_name, model,
            )
            if stream_mode:
                response = await send_streaming_response(
                    update, context,
                    prov_name, prov_data, model,
                    system_prompt, next_history,
                    stopped_partial_sink=stop_partial,
                    token_text_sink=token_text,
                    generated_reply=generated_reply,
                )
            else:
                response = await send_non_streaming_response(
                    update, context,
                    prov_name, prov_data, model,
                    system_prompt, next_history,
                    stopped_partial_sink=stop_partial,
                    token_text_sink=token_text,
                    generated_reply=generated_reply,
                )
            
            if not response:
                mark_outcome('stopped' if is_stop_requested() else 'failed')
                if is_stop_requested():
                    # Agent 后续回复期间被用户手动停止：记录“当前回复已被用户手动停止”后结束本轮。
                    if pending_round_status_msg is not None and pending_round_iteration is not None:
                        with contextlib.suppress(Exception):
                            await safe_edit_text(
                                pending_round_status_msg,
                                build_agent_round_status(
                                    pending_round_iteration,
                                    "stopped",
                                    origin=agent_origin,
                                ),
                                reply_markup=None,
                            )
                        pending_round_status_msg = None
                        pending_round_iteration = None
                    if (not generated_reply.recorded
                            and attachment_generation == await db.get_attachment_generation()):
                        await _record_user_stopped_reply(
                            db, cid, update.effective_chat.id,
                            stop_partial[0] if stop_partial else "",
                            provider=prov_name, model=model, reply=generated_reply, context=context,
                        )
                    break
                if pending_round_status_msg is not None and pending_round_iteration is not None:
                    with contextlib.suppress(Exception):
                        await safe_edit_text(
                            pending_round_status_msg,
                            build_agent_round_status(
                                pending_round_iteration,
                                "failed",
                                origin=agent_origin,
                            ),
                            reply_markup=None,
                        )
                    pending_round_status_msg = None
                    pending_round_iteration = None
                break

            if not generated_reply.recorded:
                generated_reply.record_id = await GlobalRecorder.record_ai_reply(
                    response, update.effective_chat.id,
                    provider=prov_name, model=model,
                    metadata={**(await generated_image_metadata(generated_reply.artifacts, attachment_generation) or {}),
                      **live_reply_metadata(generated_reply)},
                )
                await db.add_chat_message(cid, 'assistant', response)
            await publish_saved_reply(context, getattr(generated_reply, 'record_id', None), generated_reply)
            if token_text:
                _entry = token_text[0]
                token_row_id = await GlobalRecorder.record_token_usage(
                    _entry['text'] if isinstance(_entry, dict) else _entry,
                    update.effective_chat.id,
                    usage=_entry.get('usage') if isinstance(_entry, dict) else None,
                    model=model
                )
                if isinstance(_entry, dict) and _entry.get('message_ids'):
                    from types import SimpleNamespace
                    await publish_saved_reply(context, token_row_id, SimpleNamespace(presentation_message_ids=_entry['message_ids']))
            agent_turn_history = next_history
            agent_turn_history.append(response.capture.message(response) if isinstance(response, native_tools.ModelReply)
                                      else {'role': 'assistant', 'content': response})

    # 回合收尾：可选 Stop 生命周期 Hook 与可选后台自动记忆提炼（默认均关闭/无配置时零开销）
    _stop_hooks_cfg = str(DATA_PATHS.root / 'hooks.json') if 'DATA_PATHS' in globals() else None
    if (_stop_hooks_cfg and os.path.isfile(_stop_hooks_cfg)) or os.environ.get('XGENT_HOOKS_FILE'):
        try:
            from xgent_app.agent_hooks import run_lifecycle_hooks
            await run_lifecycle_hooks(
                'Stop',
                {'event': 'Stop', 'conversation_id': cid, 'agent_mode': bool(agent_mode)},
                config_path=_stop_hooks_cfg,
            )
        except Exception:
            logger.debug('Stop hook execution error', exc_info=True)

    if (
        resume_state is None
        and not is_stop_requested()
        and conversation_knowledge_enabled()
        and normalize_bool(UserDataManager.get('auto_memory_extract', False), False)
        and prov_name and prov_data and model
        and isinstance(response, str) and response.strip()
    ):
        _m_prov, _m_data, _m_model = ModelClient.resolve_role_provider_model('fast', prov_name, prov_data, model)
        _mem_dir = _conversation_state_dir('memory', MEMORY_DIR)
        _u_text, _a_text = str(text or ''), str(response or '')

        async def _bg_extract_memory():
            try:
                from xgent_app.auto_memory import extract_and_store_turn_memories

                async def _call_extractor(sys_p: str, hist: list):
                    reply_txt, _err = await ModelClient.think_and_reply(
                        _m_prov, get_next_api_key(_m_prov, _m_data['api_key']), _m_data['base_url'],
                        _m_model, sys_p, hist, api_format=_m_data.get('api_format', 'openai'),
                    )
                    return reply_txt

                saved = await extract_and_store_turn_memories(_mem_dir, _u_text, _a_text, llm_call=_call_extractor)
                if saved:
                    logger.info(f"Auto-memory extracted {len(saved)} durable fact(s)")
            except Exception:
                logger.debug('Background auto-memory extraction skipped', exc_info=True)

        asyncio.create_task(_bg_extract_memory())


async def persist_ask_answer(text, chat_id, generation, native_session=None, *, cancelled=False):
    return await _persist_ask_answer_impl(
        globals(), text, chat_id, generation, native_session=native_session, cancelled=cancelled,
    )


@conversation_entry(execution=True)
async def resume_from_ask(ask_id: str) -> str:
    """用户提交（或取消）ask 表单后恢复 Agent 循环。"""
    return await _resume_from_ask_impl(globals(), ask_id)


@conversation_entry(execution=True)
async def cancel_ask(ask_id: str) -> str:
    """用户取消 ask 表单：丢弃挂起表单，把"用户取消"回灌给模型让它自行收尾。"""
    return await _cancel_ask_impl(globals(), ask_id)


async def _handle_ask_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                 state: str, text: str) -> None:
    return await _handle_ask_text_input_impl(globals(), update, context, state, text)


# --- ☆ 命令函数 ☆ ---
