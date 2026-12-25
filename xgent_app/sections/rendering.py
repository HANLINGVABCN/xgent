from xgent_app.telegram_presentation import telegram_label, label_enabled, stream_part, presentation_mode, conversation_reply
# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

from xgent_app.protocols import ProtocolParser
from xgent_app import tool_calls as native_tools
from xgent_app.native_rendering import finish as finish_native_reply
from xgent_app.reply_presentation import track_reply_presentation, bind_reply_message_ids, remember_reply_messages
from xgent_app.web_display import web_text_response, web_stream_display
from xgent_app.presentation import current_turn, normalize_mode, ai_html, message_presentation


def _presentation_mode() -> str:
    turn = current_turn()
    return turn.mode if turn is not None else normalize_mode(UserDataManager.get('presentation_mode', 'folded'))


def _should_hide_protocol_blocks() -> bool:
    """当前会话是否开启「折叠协议代码块」。

    只影响「显示」这一层：开启后把 AI 回复正文里的 *-x 协议块折成可展开控件
    （Web/TUI 展开完整正文；Telegram 出口单独限制预览长度），绝不触碰被落库 /
    执行 / 镜像的原始文本。默认 True（开）。
    """
    # Both new modes use semantic protocol cards. The old raw protocol view is retired.
    return True


def _begin_telegram_generation(context, mode):
    begin = getattr(context.bot, 'begin_telegram_generation', None)
    if callable(begin):
        begin(mode)

async def keep_typing_while_waiting(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                                    stop_event: asyncio.Event, interval: float = 4.0,
                                    max_duration: Optional[float] = None,
                                    watch_task: Optional[asyncio.Task] = None):
    """Keep Telegram typing status alive while the model is still working.

    ``max_duration`` 是防泄漏兜底：调用方异常退出而未设置 stop_event 时，
    任务也会在超时后自行结束，不会无限发送 typing 状态。
    """
    started_at = time.monotonic()
    while not stop_event.is_set():
        if watch_task is not None and watch_task.done():
            return
        if max_duration is not None and time.monotonic() - started_at >= max_duration:
            return
        try:
            await context.bot.send_chat_action(
                chat_id=chat_id,
                action=constants.ChatAction.TYPING
            )
        except Exception as e:
            logger.debug(f"typing 状态续期失败: {e}")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue


# --- ☆ Rich Messages (Bot API 10.1) ☆ ---
# Telegram Bot API 10.1 (2026-06-11) 原生支持表格、标题、引用块、分割线、嵌套列表等富文本。
# 使用 sendRichMessage / sendRichMessageDraft 直接发送结构化 JSON，
# 彻底解决旧 HTML 模式下表格被包在 <pre> 里、链接嵌套失效、引用块不渲染、--- 显示原文等问题。

# Rich Message 字符上限（API 10.1 提升至 32768）
RICH_MESSAGE_CHAR_LIMIT = 32000

class TelegramRichAPI:
    """Retired direct gateway; legacy callers fall back into the delivery facade."""

    _client: Optional[httpx.AsyncClient] = None

    @classmethod
    async def send_rich_message(cls, chat_id: int, text: str,
                                 reply_markup: Optional[Dict] = None,
                                 reply_to_message_id: Optional[int] = None) -> Dict:
        raise TelegramError('Rich messages must use the Telegram delivery channel')

    @classmethod
    async def send_rich_message_draft(cls, chat_id: int, text: str,
                                       draft_id: int) -> Dict:
        raise TelegramError('Rich drafts must use the Telegram delivery channel')

@without_ui_history
@web_text_response
async def rich_finalize_text_response(context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                                       msg: Any, response: str, limit: int = RICH_MESSAGE_CHAR_LIMIT):
    """使用 Rich Message 发送最终回复。失败时 fallback 到旧 HTML 编辑模式。"""
    from xgent_app.visual_pages import scan_pages
    if any(part['kind']=='page' for part in scan_pages(response)):
        from xgent_app.telegram_rich import legacy_chunks
        await finalize_html_response(context,chat_id,msg,'\n'.join(legacy_chunks(response)),3900)
        return
    # 隐藏协议代码块：只改「显示」，另起 display 变量，绝不重绑 response——
    # 落库 / 执行 / 镜像用的是调用方各自的返回值局部变量，与这里无关。
    if _should_hide_protocol_blocks():
        # 折叠开：把 *-x 协议块渲染成原生可展开的 <blockquote expandable>，强制走
        # HTML 通道——原生 expandable 只有 HTML sendMessage 渲染得出，rich 网关
        # （sendRichMessage 吃 markdown）不认这个标签。display 已是最终 HTML，
        # 直发不再过 markdown_to_telegram_html（否则 <blockquote>/<pre> 被二次转义）。
        # 定稿 hide_unclosed=False：即便模型截断，未闭合块也原样完整显示、不折叠。
        # 标准形态（网页形态）一份到底：网页/镜像/刷新一致；打到 Telegram 时由
        # bot 出口适配（protocols.to_telegram_html）转换，见 runtime.build_application。
        display_html = _folded_display_html(response, hide_unclosed=False)
        await finalize_html_response(context, chat_id, msg, display_html, min(limit, 4000))
        return
    # 折叠关：完全保持原 rich 路（逐字节不变）。
    display = response
    # sendRichMessage 直连 Telegram Bot API，绕过 context.bot。网页会话用的是
    # WebBot / MirrorBot（_is_xgent_web_bot），直连既不会往网页 outbox 推帧，又
    # 会对纯网页会话误发到 Telegram。网页端改走 finalize_text_response：经
    # context.bot 发 edit/message 帧，网页看得到回复，MirrorBot 也能正常镜像到
    # TG（表格等仍以 <pre> 等宽块呈现，仅失去原生 RichBlock 排版）。
    if getattr(context.bot, "_is_xgent_web_bot", False):
        await finalize_text_response(context, chat_id, msg, display, min(limit, 4000))
        return
    try:
        await TelegramRichAPI.send_rich_message(
            chat_id=chat_id,
            text=display,
        )
        # 删除原来的占位消息
        try:
            await msg.delete()
        except Exception:
            pass
        logger.info(f"Rich Message 发送成功: chat_id={chat_id}")
    except Exception as e:
        logger.warning(f"Rich Message 最终发送失败，降级为 HTML 编辑模式: {e}")
        await finalize_text_response(context, chat_id, msg, display, min(limit, 4000))



from xgent_app.telegram_markdown import (
    _HTML_TAG_NAME_RE,
    _HTML_TOKEN_RE,
    _HTML_VOID_TAGS,
    _build_table_pre_block,
    _cell_to_plain_text,
    _extract_markdown_tables,
    _inline_markdown_to_html,
    _is_table_separator_row,
    _list_indent_level,
    _parse_markdown_table_row,
    _sanitize_telegram_html,
    _split_html_balanced,
    _table_column_aligns,
    _tg_len,
    _try_parse_text_table_in_codeblock,
    _utf16_len,
    _utf16_prefix_index,
    markdown_to_telegram_html,
    plain_text_from_html,
    split_html_for_telegram,
    split_text_for_telegram,
)

async def safe_send_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: Any,
                            limit: int = 3900, **kwargs: Any) -> List[Any]:
    """Send text without letting Telegram's per-message limit break the handler."""
    limit = min(limit, 3900)  # Reserve UTF-16 room for an 80-character source name.
    raw_text = str(text if text is not None else "")
    if not raw_text:
        raw_text = " "
    parse_mode = kwargs.get('parse_mode')
    if parse_mode == constants.ParseMode.HTML:
        # 已渲染好的 Telegram-HTML：必须按【标签边界】切、按出口形态计长
        # （split_html_for_telegram / _tg_len）。绝不能用 split_text_for_telegram 按
        # 【原始字符位置】硬切——折叠块标准形态里巨大的 data-raw 属性会把原始长度顶爆，
        # 硬切会落在 data-raw 或任意标签中间 → 残缺 <blockquote>/<pre> → Telegram 400
        # → 退回纯文本 → 满屏裸标签。这正是 2026-09-28 事故：finalize 已在块边界把 HTML
        # 切好，chunks[1:] 走到这里却被按【原始长度】重新切碎（data-raw 令原始长度远大于
        # 出口长度，必超 3900 而触发硬切）。改为按标签边界重切，天然幂等、不会切坏。
        chunks = split_html_for_telegram(raw_text, limit)
    else:
        chunks = split_text_for_telegram(raw_text, limit)
    sent: List[Any] = []

    for index, chunk in enumerate(chunks):
        with telegram_label(presentation_mode()):
            send_kwargs = dict(kwargs)
            if index > 0:
                send_kwargs.pop('reply_markup', None)
            try:
                sent.append(await context.bot.send_message(chat_id=chat_id, text=chunk, **send_kwargs))
            except RetryAfter as e:
                await asyncio.sleep(_retry_after_seconds(e) + 0.1)
                sent.append(await context.bot.send_message(chat_id=chat_id, text=chunk, **send_kwargs))
            except BadRequest as e:
                message = str(e).lower()
                if parse_mode and "can't parse entities" in message:
                    # 先尝试清理 HTML 保留格式，而非直接降级到纯文本
                    logger.warning(f"HTML 解析失败，尝试清理后重发: {e}")
                    sanitized = _sanitize_telegram_html(chunk)
                    try:
                        sent.append(await context.bot.send_message(
                            chat_id=chat_id, text=sanitized, **send_kwargs
                        ))
                        continue
                    except BadRequest:
                        pass  # 清理后仍失败，降级到纯文本
                    fallback_kwargs = dict(send_kwargs)
                    fallback_kwargs.pop('parse_mode', None)
                    fallback_text = plain_text_from_html(chunk)
                    for fallback_chunk in split_text_for_telegram(fallback_text, limit):
                        sent.append(await context.bot.send_message(
                            chat_id=chat_id,
                            text=fallback_chunk,
                            **fallback_kwargs
                        ))
                    continue
                if parse_mode and "message is too long" in message:
                    fallback_kwargs = dict(send_kwargs)
                    fallback_kwargs.pop('parse_mode', None)
                    fallback_text = plain_text_from_html(chunk)
                    for fallback_chunk in split_text_for_telegram(fallback_text, limit):
                        sent.append(await context.bot.send_message(
                            chat_id=chat_id,
                            text=fallback_chunk,
                            **fallback_kwargs
                        ))
                    continue
                if "message is too long" in message:
                    fallback_kwargs = dict(send_kwargs)
                    fallback_kwargs.pop('parse_mode', None)
                    for fallback_chunk in split_text_for_telegram(plain_text_from_html(chunk), 3000):
                        sent.append(await context.bot.send_message(
                            chat_id=chat_id,
                            text=fallback_chunk,
                            **fallback_kwargs
                        ))
                    continue
                raise

    return sent

@without_ui_history
@web_text_response
async def finalize_text_response(context: ContextTypes.DEFAULT_TYPE, chat_id: int, msg: Any,
                                 response: str, limit: int = 4000):
    limit = min(limit, 3900)
    html_response = markdown_to_telegram_html(response)
    # 按标签边界切（split_html_for_telegram），不用 split_text_for_telegram：后者会在
    # 恰好 limit 处硬切，可能落在 <pre>/<code>/<a href="…"> 标签中间 → 400。此处 html_response
    # 已是 Telegram-HTML（含代码块 <pre>），按单元切更安全，且与折叠路径统一。
    chunks = split_html_for_telegram(html_response, limit)
    logger.info(
        f"Sending final Telegram response: chat_id={chat_id}, "
        f"text_len={len(response)}, html_len={len(html_response)}, chunks={len(chunks)}"
    )
    await safe_edit_text(msg, chunks[0], reply_markup=None, parse_mode=constants.ParseMode.HTML)
    with telegram_label('auto'):
        for extra_chunk in chunks[1:]:
            sent = await safe_send_message(context, chat_id, extra_chunk, limit=limit, parse_mode=constants.ParseMode.HTML)
            remember_reply_messages(sent)


def _folded_display_html(response: str, hide_unclosed: bool = False, monospace: bool = True,
                         raw_copy: bool = True) -> str:
    """折叠开专用：response → 最终 Telegram-HTML（*-x 块折成 <blockquote expandable>）。

    散文段经 markdown_to_telegram_html（注入，保持全局一致渲染）；无任何协议块时
    render_folded_html 原样返回输入 → 这里退回 markdown→HTML，保证产物始终是 HTML。
    只改显示：绝不触碰落库 / 执行 / 镜像的原始文本。
    """
    session = native_tools.current_session()
    from xgent_app.visual_pages import scan_pages,telegram_page_block,telegram_page_summary
    parts=scan_pages(response,generating=hide_unclosed)
    if any(part['kind']!='text' for part in parts):
        rendered=[]
        for part in parts:
            if part['kind']=='page':rendered.append(telegram_page_block(part))
            elif part['kind']=='pending':rendered.append(telegram_page_summary(part,pending=True))
            else:
                piece=_folded_display_html(part['text'],hide_unclosed=hide_unclosed,monospace=monospace,raw_copy=raw_copy)
                if piece.strip():rendered.append(piece.strip('\n'))
        return '\n'.join(rendered)
    prose_renderer = (
        (lambda chunk: markdown_to_telegram_html(chunk, generating=True))
        if hide_unclosed else markdown_to_telegram_html
    )
    if session is not None and session.mode == 'toolcall':
        return prose_renderer(response)
    folded = ai_html(response, _presentation_mode(), prose_renderer,
                     hide_unclosed=hide_unclosed)
    if not raw_copy:
        folded = re.sub(r' data-raw="[^"]*"', '', folded)
    return folded if monospace else ProtocolParser.to_telegram_html(folded)


@without_ui_history
async def finalize_html_response(context: ContextTypes.DEFAULT_TYPE, chat_id: int, msg: Any,
                                 html_text: str, limit: int = 4000):
    """发送「已渲染好的」Telegram-HTML，不再过 markdown_to_telegram_html（避免二次转义）。

    折叠消息（含 <blockquote expandable>）走这条路：在块边界分段，parse_mode=HTML
    直发，原生 expandable / <pre> 属性原样到达 Telegram 与网页。
    """
    limit = min(limit, 3900)
    safe_html = html_text if (html_text and str(html_text).strip()) else " "
    chunks = split_html_for_telegram(safe_html, limit)
    logger.info(
        f"Sending final folded HTML: chat_id={chat_id}, html_len={len(safe_html)}, chunks={len(chunks)}"
    )
    await safe_edit_text(msg, chunks[0], reply_markup=None, parse_mode=constants.ParseMode.HTML)
    with telegram_label('auto'):
        for extra_chunk in chunks[1:]:
            sent = await safe_send_message(context, chat_id, extra_chunk, limit=limit, parse_mode=constants.ParseMode.HTML)
            remember_reply_messages(sent)


def _retry_after_seconds(exc: RetryAfter) -> float:
    retry_after = getattr(exc, 'retry_after', 1.0)
    if hasattr(retry_after, 'total_seconds'):
        return float(retry_after.total_seconds())
    try:
        return float(retry_after)
    except (TypeError, ValueError):
        return 1.0

async def safe_edit_text(msg: Any, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None,
                         parse_mode: Optional[str] = None,
                         retry_on_retry_after: bool = True) -> bool:
    """Edit a Telegram message while tolerating no-op edits, flood-wait pacing, and HTML parse failures.

    ``retry_on_retry_after=False`` 时，第一次撞 RetryAfter 不 sleep + 重试，
    而是直接抛 RetryAfter 给调用方处理。流式 append 用这个模式，配合冷却期
    跳过限流期间的 edit 调用，避免 sleep 阻塞流式 loop。
    """
    try:
        await msg.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        return True
    except RetryAfter as e:
        if not retry_on_retry_after:
            raise  # 流式模式：直接抛给调用方设冷却期，不内部 sleep
        await asyncio.sleep(_retry_after_seconds(e) + 0.1)
        try:
            await msg.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
            return True
        except BadRequest as retry_bad_request:
            msg_lower = str(retry_bad_request).lower()
            if "message is not modified" in msg_lower:
                return True
            if parse_mode and "can't parse entities" in msg_lower:
                logger.warning(f"HTML 解析失败，尝试清理后重发: {retry_bad_request}")
                # 先尝试清理 HTML 保留格式
                try:
                    await msg.edit_text(_sanitize_telegram_html(text), reply_markup=reply_markup, parse_mode=parse_mode)
                    return True
                except BadRequest:
                    pass  # 清理后仍失败，降级到纯文本
                try:
                    await msg.edit_text(plain_text_from_html(text), reply_markup=reply_markup)
                    return True
                except BadRequest as fallback_err:
                    if "message is not modified" in str(fallback_err).lower():
                        return True
                    raise
            raise
    except BadRequest as e:
        msg_lower = str(e).lower()
        if "message is not modified" in msg_lower:
            return True
        if parse_mode and "can't parse entities" in msg_lower:
            logger.warning(f"HTML 解析失败，尝试清理后重发: {e}")
            # 先尝试清理 HTML 保留格式
            try:
                await msg.edit_text(_sanitize_telegram_html(text), reply_markup=reply_markup, parse_mode=parse_mode)
                return True
            except BadRequest:
                pass  # 清理后仍失败，降级到纯文本
            try:
                await msg.edit_text(plain_text_from_html(text), reply_markup=reply_markup)
                return True
            except BadRequest as fallback_err:
                if "message is not modified" in str(fallback_err).lower():
                    return True
                raise
        raise

def _drain_task_result(task: asyncio.Task):
    """Consume a finished task's result so background cancellation never logs noisy warnings."""
    if not task.done():
        return
    with contextlib.suppress(asyncio.CancelledError, Exception):
        task.result()

async def cancel_task_quietly(task: Optional[asyncio.Task], timeout: float = 1.0):
    """Request cancellation without letting a stubborn network call freeze the stop button."""
    if task is None:
        return
    if task.done():
        _drain_task_result(task)
        return

    task.cancel()
    done, _pending = await asyncio.wait({task}, timeout=timeout)
    if task in done:
        _drain_task_result(task)
    else:
        task.add_done_callback(_drain_task_result)

class TelegramStreamRenderer:
    """Render upstream streaming chunks to Telegram using Rich Message drafts (Bot API 10.1).

    优先使用 sendRichMessageDraft 推送流式内容（不受 edit_message 频率限制），
    失败时自动降级为旧的 edit_message_text HTML 模式。
    """

    FLUSH_INTERVAL_SECONDS = 0.35
    MIN_CHARS_PER_FLUSH = 12

    def __init__(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, msg: Any,
                 reply_markup: InlineKeyboardMarkup, limit: int = RICH_MESSAGE_CHAR_LIMIT,
                 stop_event: Optional[asyncio.Event] = None):
        self.context = context
        self.chat_id = chat_id
        self.current_msg = msg
        self.message_ids = [getattr(msg, 'message_id', None)]
        self._web_messages = [msg]
        self._web_chunks = []
        self._web_final = False
        self._web_page_key = None
        self.reply_markup = reply_markup
        self.limit = limit
        self.stop_event = stop_event
        self.queue: asyncio.Queue = asyncio.Queue()
        self.response_parts: List[str] = []
        self.current_text = ""
        # 折叠协议代码块：只影响流式「显示」。current_text / response_parts / finish()
        # 恒为原始文本（落库 / 执行 / 镜像取的就是它们），折叠只在 _display_text() 临渲染时发生。
        self._hide_blocks = True
        self._presentation_mode = _presentation_mode()
        # 去重基准：脱敏后文本较上次没变则跳过这次 draft/edit，长代码块流式时消息静止、零 API 抖动。
        self._last_display: Optional[str] = None
        self.pending_text = ""
        self._task: Optional[asyncio.Task] = None
        self._closing = False
        self.live_edit_enabled = True
        # Rich Message Draft 模式
        # draft_id 由 bot 自行生成（API 要求非零整数），相同 draft_id 的调用会动画过渡更新
        self._draft_id: int = int(time.time() * 1000) % 0x7FFFFFFF + 1
        self._rich_draft_enabled = True  # 尝试使用 Rich Draft，失败则降级
        # HTML edit 冷却期：撞 429 RetryAfter 后，retry_after 秒内跳过 edit 调用，
        # 避免每个 chunk 都撞 429 浪费请求；冷却期过后再试，限流可能已解除。
        # 不永久关闭 live_edit_enabled，让 UI 在冷却期后能恢复更新。
        self._html_edit_cooldown_until: float = 0.0
        # sendRichMessage(Draft) 直连 Telegram Bot API，绕过 context.bot；网页会话
        # 走 WebBot/MirrorBot，直连既不往网页 outbox 推帧，又会把 draft 发到 TG。
        # 网页端禁用 Rich Draft，流式刷新与收尾都走 HTML edit（经 context.bot，
        # 网页收 edit 帧，MirrorBot 也正常镜像到 TG）。
        self._is_web_bot = bool(getattr(context.bot, "_is_xgent_web_bot", False))
        # 折叠开：原生 <blockquote expandable> 只有 HTML 通道渲染得出，rich 网关
        # （sendRichMessage(Draft) 吃 markdown）不认这个标签 → 强制走 HTML edit
        # （与网页会话同款），流式刷新与收尾都不走 rich。
        self._force_html = self._hide_blocks
        if self._is_web_bot or self._force_html:
            self._rich_draft_enabled = False

    def _display_text(self, raw: str, hide_unclosed: bool) -> str:
        """把要「显示」的原始文本按开关脱敏；关或无块时原样返回，绝不改累加器。

        仅用于「长度估算」与「去重基准」：折叠开时返回一行占位（短、静止），
        流式期间消息不抖动；HTML/SVG 渲染页面同步折叠为带字符数的纯文本摘要，
        防止长源码触发流式误分段。真正发送的 HTML 由 _display_html 产出。

        hide_unclosed=True 仅流式中途用（已 BEGIN 未 END 的尾巴折「生成中…」）；
        hide_unclosed=False 定稿用（未闭合 / 截断 / 写错的块原样完整显示、不折叠，
        防止把整段回复吞成一行）。
        """
        from xgent_app.visual_pages import collapse_mermaid_plain, scan_pages, telegram_page_plain_summary
        parts = scan_pages(raw, generating=hide_unclosed)
        if any(part['kind'] != 'text' for part in parts):
            collapsed = '\n'.join(
                telegram_page_plain_summary(part, pending=(part['kind'] == 'pending'))
                if part['kind'] != 'text' else part['text'].strip('\n')
                for part in parts
                if part['kind'] != 'text' or part['text'].strip()
            )
        else:
            collapsed = raw
        collapsed = collapse_mermaid_plain(collapsed, generating=hide_unclosed)
        if not self._hide_blocks:
            return collapsed
        return ProtocolParser.redact_protocol_blocks(collapsed, hide_unclosed=hide_unclosed)

    def _display_html(self, raw: str, hide_unclosed: bool) -> str:
        """要显示的原始文本 → 最终 Telegram-HTML（直发 parse_mode=HTML，不再二次转义）。

        折叠开：render_folded_html —— *-x 协议块折成 <blockquote expandable>（原生可
        展开），散文经 markdown_to_telegram_html；无协议块时退回 markdown→HTML。
        折叠关：markdown_to_telegram_html（与改版前逐字节一致）。
        只改显示：current_text / response_parts / finish() 恒为原始文本。
        """
        if not self._hide_blocks:
            return markdown_to_telegram_html(raw, generating=hide_unclosed)
        return _folded_display_html(raw, hide_unclosed=hide_unclosed)


    def start(self):
        self._task = asyncio.create_task(self._render_loop())

    async def _render_web_reply(self, *, final=False, stopped=False):
        """One semantic Web bubble, stable and size-safe Telegram transport parts.

        The model accumulator is untouched. Re-rendering the whole display keeps
        Markdown fences and folded protocols intact at transport split boundaries.
        """
        raw = ''.join(self.response_parts)
        display = self._display_html(raw, hide_unclosed=not final)
        if stopped:
            display += ('\n\n⏹️ 已停止，保留以上已生成内容。' if raw.strip() else
                        '⏹️ 已停止，还没有生成可保留的内容。')
        chunks = split_html_for_telegram(display or ' ', 3900)
        from xgent_app.web_display import current_web_display
        web=current_web_display() or {}
        page_key=tuple((s.get('visual_index'),s.get('visual_source'),s.get('visual_pending'))
                       for s in web.get('segments',[]) if 'visual_index' in s)
        pages_changed=page_key!=self._web_page_key
        for index, chunk in enumerate(chunks):
            active = not final and index == len(chunks) - 1
            markup = self.reply_markup if active else None
            if index == len(self._web_messages):
                with telegram_label('auto'):
                    message = await self.context.bot.send_message(
                        chat_id=self.chat_id, text=chunk, reply_markup=markup,
                        parse_mode=constants.ParseMode.HTML,
                    )
                self._web_messages.append(message)
                self.message_ids.append(message.message_id)
            elif final and not self._web_final or index >= len(self._web_chunks) or self._web_chunks[index] != (chunk, active) or pages_changed and index==0:
                # Earlier fragments can be unchanged on Web while Telegram still
                # shows background-generation placeholders. Finalize every part.
                await safe_edit_text(self._web_messages[index], chunk, reply_markup=markup,
                                     parse_mode=constants.ParseMode.HTML)
        for message in self._web_messages[len(chunks):]:
            await message.delete()
        del self._web_messages[len(chunks):]
        self._web_chunks = [(chunk, not final and i == len(chunks) - 1) for i, chunk in enumerate(chunks)]
        self._web_final = final
        self._web_page_key = page_key
        self.current_msg = self._web_messages[-1]

    async def append(self, text: str):
        if not text:
            return
        self.response_parts.append(text)
        await self.queue.put(text)

    async def finish(self) -> str:
        await self.queue.put(None)
        if self._task:
            await self._task
        await self.remove_controls()
        return ''.join(self.response_parts).strip()

    async def cancel(self):
        self._closing = True
        self.queue.put_nowait(None)
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    @stream_part
    @web_stream_display(final=True, stopped=True)
    async def stop_and_keep_partial(self) -> str:
        """Stop live rendering, flush pending text, and keep already generated content visible."""
        self._closing = True
        self.queue.put_nowait(None)
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        while not self.queue.empty():
            chunk = self.queue.get_nowait()
            if chunk is not None:
                self.pending_text += chunk
        if self.pending_text:
            await self._flush_pending()
        partial = ''.join(self.response_parts).strip()
        if self._is_web_bot:
            if self.live_edit_enabled:
                await self._render_web_reply(final=True, stopped=True)
            return partial
        # 折叠开：定稿显示走 <blockquote expandable> HTML + 块边界分段（HTML 通道）。
        # 返回值 partial 恒为原始文本，落库不受影响。
        if self._hide_blocks:
            display_html = self._display_html(self.current_text or partial, hide_unclosed=False)
            if display_html and display_html.strip():
                stopped_html = display_html + "\n\n⏹️ 已停止，保留以上已生成内容。"
            else:
                stopped_html = "⏹️ 已停止，还没有生成可保留的内容。"
            if self.live_edit_enabled:
                try:
                    await finalize_html_response(self.context, self.chat_id, self.current_msg,
                                                 stopped_html, min(self.limit, 4000))
                except Exception as e:
                    logger.debug(f"折叠停止保留失败: {e}")
            return partial
        # 定稿显示：未闭合 / 截断块原样完整显示（hide_unclosed=False），绝不折成「生成中…」。
        visible_text = self._display_text(self.current_text, hide_unclosed=False).strip() \
            or self._display_text(partial, hide_unclosed=False)
        if visible_text:
            # 用 Rich Message 固化已生成内容（网页会话绕过：见 __init__ 注释）
            if not self._is_web_bot:
                try:
                    await TelegramRichAPI.send_rich_message(chat_id=self.chat_id, text=visible_text + "\n\n⏹️ 已停止，保留以上已生成内容。")
                    try:
                        await self.current_msg.delete()
                    except Exception:
                        pass
                    return partial
                except Exception:
                    pass
            # 网页会话或 Rich 固化失败：降级为 HTML 编辑（经 context.bot）
            html_visible = self._display_html(self.current_text or partial, hide_unclosed=False)
            stopped_text = html_visible + "\n\n\u23f9\ufe0f 已停止，保留以上已生成内容。"
        else:
            stopped_text = "\u23f9\ufe0f 已停止，还没有生成可保留的内容。"
        if self.live_edit_enabled:
            try:
                await safe_edit_text(self.current_msg, stopped_text, reply_markup=None,
                                     parse_mode=constants.ParseMode.HTML)
            except Exception as e:
                logger.debug(f"停止时保留流式内容失败: {e}")
        return partial

    @stream_part
    @web_stream_display(final=True)
    async def remove_controls(self):
        """流式完成后：用 Rich Message 发送最终内容，删除旧占位消息。"""
        if not self.current_text.strip():
            return
        if self._is_web_bot:
            if self.live_edit_enabled:
                await self._render_web_reply(final=True)
            return
        # 折叠开：定稿产出最终 <blockquote expandable> HTML，走 HTML 通道并在块边界
        # 分段（单条 safe_edit_text 无法分段，故用 finalize_html_response）。current_text
        # 自身不动，落库 / 执行 / 镜像恒取原始文本。
        if self._hide_blocks:
            if self.live_edit_enabled:
                try:
                    display_html = self._display_html(self.current_text, hide_unclosed=False)
                    await finalize_html_response(self.context, self.chat_id, self.current_msg,
                                                 display_html, min(self.limit, 4000))
                except Exception as e:
                    logger.debug(f"折叠定稿 HTML 发送失败: {e}")
            return
        # 定稿显示：未闭合 / 截断 / 写错的块原样完整显示（hide_unclosed=False），
        # 绝不折成「生成中…」、绝不把整段回复吞成一行。current_text 自身不动。
        display = self._display_text(self.current_text, hide_unclosed=False)
        if self.live_edit_enabled and not self._is_web_bot:
            # 优先尝试 Rich Message 固化（网页会话绕过：见 __init__ 注释）
            try:
                await TelegramRichAPI.send_rich_message(chat_id=self.chat_id, text=display)
                try:
                    await self.current_msg.delete()
                except Exception:
                    pass
                return
            except Exception as e:
                logger.debug(f"Rich Message 固化失败，降级为 HTML: {e}")
        # 网页会话或 Rich 固化失败：降级为 HTML 编辑（经 context.bot，网页收 edit 帧）
        if self.live_edit_enabled:
            try:
                html_text = self._display_html(self.current_text, hide_unclosed=False)
                await safe_edit_text(self.current_msg, html_text, reply_markup=None,
                                     parse_mode=constants.ParseMode.HTML)
            except Exception as e:
                logger.debug(f"移除流式停止按钮失败: {e}")

    async def _render_loop(self):
        # Python 3.10/3.11 wait_for can swallow cancellation when queue.get()
        # completes concurrently. A persistent closing flag + sentinel prevents
        # entering a new wait forever after stop/cancel (CI regression).
        while not self._closing:
            if self.stop_event and self.stop_event.is_set():
                break
            try:
                chunk = await asyncio.wait_for(self.queue.get(), timeout=self.FLUSH_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                if self.pending_text:
                    await self._flush_pending()
                continue

            if chunk is None:
                if self.pending_text:
                    await self._flush_pending()
                break

            self.pending_text += chunk
            if len(self.pending_text) >= self.MIN_CHARS_PER_FLUSH or '\n' in chunk:
                await self._flush_pending()

    @stream_part
    @web_stream_display()
    async def _flush_pending(self):
        if not self.pending_text:
            return
        text = self.pending_text
        self.pending_text = ""
        if self._is_web_bot:
            self.current_text += text
            if self.live_edit_enabled:
                try:
                    await self._render_web_reply()
                except Exception as exc:
                    self.live_edit_enabled = False
                    logger.warning('Web 流式显示失败，结束后重发定稿: %s', exc)
            return

        # 溢出判定按「显示长度」：隐藏时折叠后的正文更短，分段更晚触发（合理）；
        # 不隐藏时 _display_text 原样返回，len 与原来完全一致，行为不变。
        if len(self._display_text(self.current_text + text, hide_unclosed=True)) > self.limit:
            if self.live_edit_enabled and self.current_text.strip():
                try:
                    html_text = self._display_html(self.current_text, hide_unclosed=True)
                    await safe_edit_text(self.current_msg, html_text, reply_markup=None,
                                         parse_mode=constants.ParseMode.HTML)
                except Exception as e:
                    self.live_edit_enabled = False
                    logger.warning(f"流式消息刷新失败，改为结束后一次性发送: {e}")
            self.current_text = text
            self._last_display = None  # 新段：重置去重基准
            if self.live_edit_enabled:
                try:
                    new_text = text if text.strip() else "…"
                    html_text = self._display_html(new_text, hide_unclosed=True)
                    with telegram_label('auto'):
                        self.current_msg = await self.context.bot.send_message(
                            chat_id=self.chat_id,
                            text=html_text,
                            reply_markup=self.reply_markup,
                            parse_mode=constants.ParseMode.HTML
                        )
                    self.message_ids.append(getattr(self.current_msg, 'message_id', None))
                except Exception as e:
                    self.live_edit_enabled = False
                    logger.warning(f"流式消息分段发送失败，改为结束后一次性发送: {e}")
            return

        self.current_text += text
        # 流式中途显示：折叠开时把已写的 *-x 块折成可展开 <blockquote>（含「已 BEGIN
        # 未 END」尾巴的「生成中…」占位），原始代码从不渲染到任何一端 → 不存在「代码
        # 先出现再折叠」的回流跳动。这里的 display 是脱敏「占位文本」，仅用于空判 / 去重
        # 基准 / rich draft；真正发送的 HTML 由 _display_html 在下面的 edit 分支产出。
        # current_text 累加器本身不动，落库 / 执行 / 镜像恒取原始文本。
        display = self._display_text(self.current_text, hide_unclosed=True)
        if not display.strip():
            return
        if not self.live_edit_enabled:
            return
        # 长块静默：脱敏后文本较上次没变，跳过这次 draft/edit，流式期间消息静止、零 API 抖动。
        if self._hide_blocks and display == self._last_display:
            return

        # 优先使用 Rich Message Draft 推送
        if self._rich_draft_enabled:
            try:
                # 文本较短时在开头添加 <tg-thinking> 思考块（API 10.1 Draft 专属）
                # 给用户"AI 正在思考"的视觉反馈，文本足够长后自动移除
                draft_text = display
                if len(draft_text.strip()) < 80:
                    draft_text = "<tg-thinking>正在思考…</tg-thinking>\n\n" + draft_text
                await TelegramRichAPI.send_rich_message_draft(
                    chat_id=self.chat_id,
                    text=draft_text,
                    draft_id=self._draft_id,
                )
                self._last_display = display
                return
            except RetryAfter as e:
                # Telegram 429 限流：永久降级到 HTML edit，避免后续 chunk 反复撞 429。
                # sleep retry_after+0.1 后继续走 HTML edit 路径（不 return），让本
                # 次 chunk 也能立刻可见。HTML edit 内部的 safe_edit_text 还会再
                # 兜底一次 RetryAfter。
                wait = _retry_after_seconds(e) + 0.1
                logger.warning(f"Rich Draft 被 Telegram 限流 (retry_after={wait:.1f}s)，永久降级为 HTML edit")
                self._rich_draft_enabled = False
                # sleep 期间监听 stop_event，set 了立即返回（不继续走 HTML edit）。
                # 这样流式 loop 不会被 sleep 阻塞，能立刻回到主循环响应停止。
                _stop_event = get_or_create_stop_event()
                sleep_task = asyncio.create_task(asyncio.sleep(wait))
                stop_task = asyncio.create_task(_stop_event.wait())
                done, _pending = await asyncio.wait({sleep_task, stop_task},
                                                     return_when=asyncio.FIRST_COMPLETED)
                if stop_task in done and _stop_event.is_set():
                    sleep_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await sleep_task
                    return
                stop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stop_task
            except Exception as e:
                logger.info(f"Rich Draft 推送失败，降级为 HTML edit: {e}")
                self._rich_draft_enabled = False

        # 降级为旧的 edit_message_text HTML 模式
        # 冷却期检查：撞 429 后 retry_after 秒内跳过 edit，避免每个 chunk 都撞 429
        if time.monotonic() < self._html_edit_cooldown_until:
            return  # 冷却期内，跳过这次 edit，下个 chunk 再试

        # 用 asyncio.wait 把 edit 和 stop_event.wait() 并发等待，stop_event set
        # 立即取消 edit_task 返回。safe_edit_text 用 retry_on_retry_after=False
        # 模式，第一次撞 RetryAfter 直接抛（不内部 sleep），让这里能立即设冷却期。
        try:
            html_text = self._display_html(self.current_text, hide_unclosed=True)
            _stop_event = get_or_create_stop_event()
            edit_task = asyncio.create_task(safe_edit_text(
                self.current_msg, html_text, reply_markup=self.reply_markup,
                parse_mode=constants.ParseMode.HTML,
                retry_on_retry_after=False))
            stop_task = asyncio.create_task(_stop_event.wait())
            done, _pending = await asyncio.wait({edit_task, stop_task},
                                                 return_when=asyncio.FIRST_COMPLETED)
            if stop_task in done and _stop_event.is_set():
                # 用户停止：取消 edit，让流式 loop 回到主循环响应停止
                edit_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await edit_task
                return
            # edit 完成，取消 stop_task
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
            # 重新 await edit_task 拿到异常（如果有）
            await edit_task
            self._last_display = display
        except RetryAfter as e:
            # HTML edit 撞 429：设冷却期，不永久关闭 live_edit_enabled
            # 冷却期过后下个 chunk 会再试，限流可能已解除
            wait = _retry_after_seconds(e) + 0.1
            self._html_edit_cooldown_until = time.monotonic() + wait
            logger.warning(f"HTML edit 被 Telegram 限流 (retry_after={wait:.1f}s)，进入冷却期，期间跳过 UI 更新")
        except Exception as e:
            self.live_edit_enabled = False
            logger.warning(f"流式消息刷新失败，改为结束后一次性发送: {e}")

def _stream_chunk_idle_timeout_seconds() -> float:
    """流式请求两个分片之间的最长静默时间（秒）。

    用户把 AI 回复超时设为“不限”（0）时，底层 HTTP 读超时也是 None，提供商
    建连后不发任何分片就会永久阻塞在 asyncio.wait 上，而这段代码持有全局
    对话锁，结果是整个 bot 对所有消息只回“仍在处理”。

    流式与非流式的区别在于：已经产出的增量值得保留，所以限制的是单次等待
    而不是整轮总时长——持续出字的长回复不会被误伤。
    """
    configured = normalize_stream_timeout(UserDataManager.get('stream_timeout', 0))
    if configured <= 0:
        return STREAM_CHUNK_IDLE_TIMEOUT_SECONDS
    return configured + 30.0


async def _ensure_generated_reply(generated_reply, chat_id, provider_name, model_name):
    from xgent_app.conversations import set_reply_generation
    set_reply_generation(provider_name, model_name)
    if generated_reply is not None:
        return generated_reply
    db = await BotMemoryDB.get_instance()
    return make_generated_reply_persistence(
        db, None, chat_id, await db.get_attachment_generation(), provider_name, model_name,
    )


def _remember_live_reply(reply, context, message_ids):
    bind_reply_message_ids(message_ids)
    if reply is not None:
        reply.presentation_message_ids = message_ids
    turn = current_turn()
    if turn is not None:
        turn.start_reply(reply, message_ids)
    outbox = getattr(context.bot, 'outbox', None) or get_web_outbox()
    if reply is not None and outbox is not None:
        reply.web_live = {'epoch': outbox.snapshot()['epoch'], 'message_ids': message_ids}
    if reply is not None:
        from xgent_app.thinking_display import ThinkingCapture
        reply.thinking = ThinkingCapture(outbox, message_ids[0] if message_ids else None)


def live_reply_metadata(reply):
    live = getattr(reply, 'web_live', None)
    thinking = getattr(reply, 'thinking', None)
    capture = getattr(reply, 'native_capture', None)
    return {**native_tools.metadata(capture, getattr(reply, 'text', '')), **({'web_live': live} if live else {}), **({'thinking': thinking.snapshot()} if thinking and thinking.snapshot() else {})}


async def finalize_reported_error(context, chat_id, msg, text):
    """A saved error is a permanent message, never a generation placeholder."""
    from xgent_app.web_display import web_display_scope
    turn = current_turn()
    record_id = getattr(turn, 'record_ids', {}).get('runtime_error')
    hint = {'kind': 'runtime_error', 'record_id': record_id,
            'telegram_error': str(text), 'error_owner_id': getattr(msg, 'message_id', None)}
    display = {'version': 1, 'plain_text': str(text), 'segments': [{'kind': 'html',
               'text': html.escape(str(text)).replace('\n', '<br>')}]}
    if record_id is not None:
        try:
            db = await BotMemoryDB.get_instance()
            record = await db.get_display_message(record_id)
            from xgent_app.presentation import metadata_dict
            metadata = metadata_dict((record or {}).get('metadata'))
            if metadata.get('model_error') is True:
                display['model_error'] = True
                hint['model_error'] = True
        except Exception:
            logger.warning('错误展示元数据暂不可读，仍投递原始错误', exc_info=True)
    if hint['error_owner_id'] is not None:
        display['reply_message_id'] = hint['error_owner_id']
    with message_presentation(hint), web_display_scope(display):
        try:
            if msg is not None:
                await finalize_html_response(context, chat_id, msg, html.escape(str(text)), 3900)
                return
        except Exception as exc:
            logger.warning('错误消息定稿失败，改为发送原始错误: %s', exc)
        hint.pop('error_owner_id', None)
        with message_presentation(hint):
            await safe_send_message(context, chat_id, html.escape(str(text)), parse_mode=constants.ParseMode.HTML)


async def _preserve_media_after_error(generated_reply, raw, *, stopped=False):
    if generated_reply is None:
        return "", None
    try:
        text, _artifacts = await generated_reply.prepare(raw, stopped=stopped, partial=True)
        return text, None
    except Exception as exc:
        text = generated_reply.text
        if not generated_reply.recorded:
            text = _MEDIA_AUTOSAVE_NOTICE_RE.sub('', text).strip()
        return text, exc


def _auto_retry_policy() -> Tuple[bool, int, str]:
    enabled = normalize_bool(
        UserDataManager.get('auto_retry_enabled', DEFAULT_AUTO_RETRY_ENABLED),
        DEFAULT_AUTO_RETRY_ENABLED,
    )
    attempts = normalize_auto_retry_max_attempts(
        UserDataManager.get('auto_retry_max_attempts', DEFAULT_AUTO_RETRY_MAX_ATTEMPTS)
    )
    keywords = normalize_auto_retry_keywords(
        UserDataManager.get('auto_retry_keywords', DEFAULT_AUTO_RETRY_KEYWORDS)
    )
    return enabled, attempts, keywords


def _build_fallback_chain(prov_name: str, prov_data: Dict[str, Any], model: str) -> List[Tuple[str, Dict[str, Any], str]]:
    """Build candidate (provider, data, model) list.

    Strictly returns ONLY the primary model unless the user has explicitly
    enabled ``model_auto_fallback_enabled`` in Settings (default OFF).
    """
    primary = (prov_name, prov_data, model)
    if not normalize_bool(UserDataManager.get('model_auto_fallback_enabled', False), False):
        return [primary]
    providers = UserDataManager.get('providers', {}) or {}
    if not isinstance(providers, dict):
        return [primary]
    chain: List[Tuple[str, Dict[str, Any], str]] = [primary]
    seen = {(prov_name, model)}
    for cand in ModelClient.resolve_model_candidates('chat', prov_name, model):
        pair = (cand.provider, cand.model)
        if pair in seen:
            continue
        cdata = providers.get(cand.provider)
        if isinstance(cdata, dict) and cdata.get('base_url'):
            chain.append((cand.provider, cdata, cand.model))
            seen.add(pair)
    return chain


async def _notify_fallback_switch(msg: Any, stop_kb: Any, from_label: str, to_label: str) -> None:
    if msg is None:
        return
    notice = f"⚠️ {from_label} 暂时不可用，已按备用链切换至 {to_label}…"
    with contextlib.suppress(Exception):
        with telegram_label(False), message_presentation({'kind': 'ai_reply', 'purpose': 'generation', 'transient': True}):
            await safe_edit_text(msg, notice, reply_markup=stop_kb)


def _reset_retry_attempt_state(usage_sink: List[Dict[str, int]], generated_reply: Optional[GeneratedMediaReply]) -> None:
    usage_sink.clear()
    response = native_tools.current_response()
    if response is not None:
        response.parts.clear()
        response.calls.clear()
        response.finished = False
        response.reason = None
        response.continuation = None
        response.invalid_error = None
        response._wire_response_id = None
        response._stream_sealed = False
        response._closed_slots.clear()
    if generated_reply is not None and getattr(generated_reply, 'media_capture', None):
        generated_reply.media_capture.parts.clear()


async def _wait_before_auto_retry(
    msg: Any, stop_kb: Any, stop_event: asyncio.Event,
    attempt_index: int, max_attempts: int, matched_keyword: str,
) -> bool:
    delay = min(8.0, float(AUTO_RETRY_BASE_DELAY_SECONDS) * (2 ** attempt_index))
    notice = f"⚠️ 检测到报错（{matched_keyword}），正在第 {attempt_index + 1}/{max_attempts} 次自动重试…"
    if msg is not None:
        with contextlib.suppress(Exception):
            with telegram_label(False), message_presentation({'kind': 'ai_reply', 'purpose': 'generation', 'transient': True}):
                await safe_edit_text(msg, notice, reply_markup=stop_kb)
    if delay <= 0:
        return not stop_event.is_set()
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
        return False
    except asyncio.TimeoutError:
        return not stop_event.is_set()


@without_ui_history
@track_reply_presentation
@native_tools.rendering_capture('foreground')
async def send_streaming_response(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                   prov_name: str, prov_data: Dict, model: str,
                                   system_prompt: str, history: List[Dict],
                                   extra_media_artifacts: Optional[List[Dict[str, Any]]] = None,
                                   stopped_partial_sink: Optional[List[str]] = None,
                                   token_text_sink: Optional[List[str]] = None,
                                   generated_reply: Optional[GeneratedMediaReply] = None) -> Optional[str]:
    """流式回复：上游边生成，Telegram 边按字符刷新显示。

    stopped_partial_sink：可选出参。用户中途手动停止时，把已经生成的部分文本
    append 进去（可能为空串），供调用方记录“当前回复已被用户手动停止”。
    token_text_sink：可选出参。token 用量文本 append 进去，供调用方在正文落库
    之后再落库，避免 token 记录 timestamp 早于正文导致刷新后顺序反序。"""
    global _stop_generation_event
    chat_id = update.effective_chat.id
    TELEGRAM_MSG_LIMIT = RICH_MESSAGE_CHAR_LIMIT

    msg = None
    renderer = None
    typing_stop = None
    typing_task = None
    stopped_by_user = False
    stop_notice_rendered = False
    raw_response_parts: List[str] = []
    native_media_detected = False
    media_detection_tail = ""
    usage_sink: List[Dict[str, int]] = []
    generation_started_at = time.monotonic()
    trace_id = make_trace_id("stream")

    stop_event = get_or_create_stop_event()
    logger.info(f"[停止诊断] 流式开始: stop_event id={id(stop_event)}")

    try:
        generated_reply = await _ensure_generated_reply(generated_reply, chat_id, prov_name, model)
        _begin_telegram_generation(context, 'foreground')
        stop_kb = build_stop_keyboard()
        with telegram_label(False), message_presentation({'kind':'ai_reply','purpose':'generation','transient':True}):
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="前台流式输出中...",
                reply_markup=stop_kb
            )
        renderer = TelegramStreamRenderer(context, chat_id, msg, stop_kb, TELEGRAM_MSG_LIMIT, stop_event)
        _remember_live_reply(generated_reply, context, renderer.message_ids)
        renderer.start()
        typing_stop = asyncio.Event()
        typing_task = asyncio.create_task(
            keep_typing_while_waiting(
                context, chat_id, typing_stop,
                max_duration=TYPING_MAX_DURATION_SECONDS
            )
        )

        retry_enabled, max_retries, retry_keywords = _auto_retry_policy()
        fallback_chain = _build_fallback_chain(prov_name, prov_data, model)
        cand_idx = 0
        stream_timed_out = False
        while True:
            prov_name, prov_data, model = fallback_chain[cand_idx]
            if hasattr(generated_reply, 'provider'):
                generated_reply.provider = prov_name
            if hasattr(generated_reply, 'model'):
                generated_reply.model = model
            fallback_triggered = False
            for retry_attempt in range((max_retries if retry_enabled else 0) + 1):
                stream_timed_out = False
                retry_exc = None
                stream_iter = ModelClient.think_and_reply_stream(
                    prov_name, get_next_api_key(prov_name, prov_data['api_key']), prov_data['base_url'],
                    model, system_prompt, history,
                    api_format=prov_data.get('api_format', 'openai'),
                    usage_sink=usage_sink,
                    trace_id=trace_id,
                    conversation_context=True,
                    thinking_sink=getattr(generated_reply, 'thinking', None),
                    media_sink=generated_reply.media_capture,
                ).__aiter__()
                stop_task = asyncio.create_task(stop_event.wait())
                next_chunk_task = None
                try:
                    while True:
                        next_chunk_task = asyncio.create_task(stream_iter.__anext__())
                        # 这个 wait 必须有超时：提供商建连后不发分片时 next_chunk_task 和
                        # stop_task 都不会完成，没有 timeout 就永久阻塞，而此处持有全局
                        # 对话锁，整个 bot 会对所有消息只回“仍在处理”。
                        done, _pending = await asyncio.wait(
                            {next_chunk_task, stop_task},
                            return_when=asyncio.FIRST_COMPLETED,
                            timeout=_stream_chunk_idle_timeout_seconds()
                        )
                        # 诊断日志：判断 asyncio.wait 是否响应了 stop_task 完成
                        _stop_set = stop_event.is_set()
                        _stop_in_done = stop_task in done
                        if _stop_set and not _stop_in_done and not done:
                            logger.warning(f"[停止诊断] BUG 信号: stop_event 已 set 但 asyncio.wait 超时未返回 stop_task, done 为空")
                        elif _stop_set and not _stop_in_done:
                            logger.warning(f"[停止诊断] 异常: stop_event 已 set 但 stop_task 不在 done 里, done={[type(t).__name__ for t in done]}")
                        else:
                            logger.info(f"[停止诊断] wait 返回: stop_set={_stop_set}, stop_in_done={_stop_in_done}, done_count={len(done)}")

                        if not done:
                            stream_timed_out = True
                            break

                        if stop_task in done and stop_event.is_set():
                            stopped_by_user = True
                            break

                        try:
                            chunk = next_chunk_task.result()
                        except StopAsyncIteration:
                            break
                        except Exception as exc:
                            retry_exc = exc
                            break
                        finally:
                            next_chunk_task = None

                        raw_response_parts.append(chunk)
                        if native_media_detected:
                            continue

                        detection_window = (media_detection_tail + chunk).lower()
                        if contains_inline_generated_media(detection_window) or generated_reply.media_capture.parts:
                            native_media_detected = True
                            if renderer:
                                await renderer.cancel()
                                renderer.live_edit_enabled = False
                            try:
                                await safe_edit_text(msg, "🖼️ 检测到模型返回了媒体内容，正在保存文件...", reply_markup=None)
                            except Exception:
                                pass
                            continue

                        await renderer.append(chunk)
                        media_detection_tail = (media_detection_tail + chunk)[-64:]
                finally:
                    # A completed chunk belongs to this reply even if stop/cancel won the wait.
                    await cancel_task_quietly(next_chunk_task, timeout=1.0)
                    if next_chunk_task is not None and next_chunk_task.done() and not next_chunk_task.cancelled():
                        with contextlib.suppress(Exception):
                            raw_response_parts.append(next_chunk_task.result())
                    await cancel_task_quietly(stop_task, timeout=0.2)
                    aclose = getattr(stream_iter, 'aclose', None)
                    if aclose is not None:
                        close_task = asyncio.ensure_future(aclose())
                        done, _pending = await asyncio.wait({close_task}, timeout=1.0)
                        if close_task in done:
                            _drain_task_result(close_task)
                        else:
                            await cancel_task_quietly(close_task, timeout=0.2)

                no_output_yet = (
                    not stopped_by_user
                    and not stop_event.is_set()
                    and not ''.join(raw_response_parts).strip()
                    and not native_tools.has_calls()
                    and not generated_reply.media_capture.parts
                )
                can_retry = retry_enabled and retry_attempt < max_retries and no_output_yet
                if retry_exc is not None:
                    matched = match_auto_retry_keyword(str(retry_exc), retry_keywords) if can_retry else None
                    if matched:
                        logger.warning(f"流式请求触发关键词自动重试 ({retry_attempt + 1}/{max_retries}, keyword={matched}): {retry_exc}")
                        raw_response_parts.clear()
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        if not await _wait_before_auto_retry(msg, stop_kb, stop_event, retry_attempt, max_retries, matched):
                            stopped_by_user = True
                            break
                        continue
                    if no_output_yet and cand_idx + 1 < len(fallback_chain):
                        from xgent_app.model_router import ModelTarget, get_model_router, is_transient_provider_error
                        if is_transient_provider_error(retry_exc):
                            get_model_router().mark_failure(ModelTarget(prov_name, model))
                            next_p, _, next_m = fallback_chain[cand_idx + 1]
                            logger.warning(f"流式主模型 {prov_name}/{model} 瞬时异常，按备用链切换至 {next_p}/{next_m}: {retry_exc}")
                            raw_response_parts.clear()
                            _reset_retry_attempt_state(usage_sink, generated_reply)
                            await _notify_fallback_switch(msg, stop_kb, f"{prov_name}/{model}", f"{next_p}/{next_m}")
                            cand_idx += 1
                            fallback_triggered = True
                            break
                    raise retry_exc
                if stream_timed_out:
                    matched = match_auto_retry_keyword("timeout", retry_keywords) if can_retry else None
                    if matched:
                        logger.warning(f"流式请求超时触发自动重试 ({retry_attempt + 1}/{max_retries}, keyword={matched})")
                        raw_response_parts.clear()
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        if not await _wait_before_auto_retry(msg, stop_kb, stop_event, retry_attempt, max_retries, matched):
                            stopped_by_user = True
                            break
                        continue
                    if no_output_yet and cand_idx + 1 < len(fallback_chain):
                        from xgent_app.model_router import ModelTarget, get_model_router
                        get_model_router().mark_failure(ModelTarget(prov_name, model))
                        next_p, _, next_m = fallback_chain[cand_idx + 1]
                        logger.warning(f"流式主模型 {prov_name}/{model} 首包超时，按备用链切换至 {next_p}/{next_m}")
                        raw_response_parts.clear()
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        await _notify_fallback_switch(msg, stop_kb, f"{prov_name}/{model}", f"{next_p}/{next_m}")
                        cand_idx += 1
                        fallback_triggered = True
                        break
                if len(fallback_chain) > 1 and not stopped_by_user:
                    from xgent_app.model_router import ModelTarget, get_model_router
                    get_model_router().mark_success(ModelTarget(prov_name, model))
                break
            if not fallback_triggered:
                break

        if stopped_by_user:
            partial, media_artifacts = await generated_reply.prepare(
                ''.join(raw_response_parts).strip(), stopped=True, partial=True,
            )
            if renderer and not stop_notice_rendered:
                await renderer.stop_and_keep_partial()
            if native_media_detected or media_artifacts:
                stop_notice = (
                    "⏹️ 已停止，已完成的图片保留在当前对话中。"
                    if generated_reply.recorded else
                    "⏹️ 已停止，未完成的媒体未作为成功结果保留。"
                )
                await safe_edit_text(
                    msg, (partial + "\n\n" + stop_notice).strip(),
                    reply_markup=None,
                )
            write_model_trace("model_stopped", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": True,
                "partial_response": partial,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            if stopped_partial_sink is not None:
                stopped_partial_sink.append(partial)
            return None

        if stream_timed_out:
            if getattr(generated_reply, 'thinking', None):
                generated_reply.thinking.finish('failed')
            from xgent_app.message_queue import mark_outcome
            mark_outcome('failed')
            waited = int(_stream_chunk_idle_timeout_seconds())
            timeout_notice = (
                f"\n\n⏱️ 已超过 {waited} 秒没有收到新内容，本次流式回复被中断。"
                "上面是已经收到的部分；可以直接重发这条消息重试。"
            )
            partial, _artifacts = await generated_reply.prepare(
                ''.join(raw_response_parts).strip() + timeout_notice, partial=True,
            )
            write_model_trace("model_error", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": True,
                "error": "stream chunk idle timeout",
                "partial_response": partial,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            if renderer and not native_media_detected:
                try:
                    await renderer.append(timeout_notice)
                except Exception as e:
                    logger.warning(f"流式超时提示追加失败: {e}")
                partial = (await renderer.finish()) or partial
            elif msg:
                try:
                    await safe_edit_text(msg, partial.strip(), reply_markup=None)
                except Exception as e:
                    logger.warning(f"流式超时提示发送失败: {e}")
            await send_token_usage_message(
                context, chat_id,
                usage_sink[0] if usage_sink else None,
                time.monotonic() - generation_started_at,
                token_text_sink=token_text_sink
            )
            return partial or timeout_notice.strip()

        if not native_media_detected and renderer and has_media_artifacts(extra_media_artifacts):
            notice_text = build_media_autosave_notice_text(
                extra_media_artifacts or [],
                ''.join(renderer.response_parts)
            )
            if notice_text:
                await renderer.append(f"\n\n{notice_text}")

        if getattr(generated_reply, 'text_only', False) and not stop_event.is_set():
            await generated_reply.prepare(''.join(raw_response_parts).strip())
        full_response = ''.join(raw_response_parts).strip() if native_media_detected else (await renderer.finish() if renderer else "")
        if stop_event.is_set():
            full_response, _artifacts = await generated_reply.prepare(
                full_response, stopped=True, partial=True,
            )
            if renderer:
                await renderer.stop_and_keep_partial()
            write_model_trace("model_stopped", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": True,
                "partial_response": full_response,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            if stopped_partial_sink is not None:
                stopped_partial_sink.append(full_response)
            return None

        if native_tools.has_calls():
            return await finish_native_reply(globals(), context, chat_id, msg, generated_reply,
                full_response, usage_sink, generation_started_at, token_text_sink, renderer=renderer)
        if full_response or generated_reply.media_capture.parts:
            full_response, media_artifacts = await generated_reply.prepare(full_response)
            full_response = append_external_media_notices_to_response(full_response, extra_media_artifacts)
            write_model_trace("model_response", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": True,
                "response": full_response,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            if media_artifacts:
                try:
                    with media_presentation_scope(build_media_presentation(
                        full_response, media_artifacts,
                        replace_message_ids=renderer.message_ids if renderer else [getattr(msg, 'message_id', None)],
                    )):
                        await send_generated_media_artifacts(context, chat_id, media_artifacts, caption=full_response)
                    if msg:
                        try:
                            await msg.delete()
                        except Exception:
                            pass
                    await send_token_usage_message(
                        context, chat_id,
                        usage_sink[0] if usage_sink else None,
                        time.monotonic() - generation_started_at,
                        token_text_sink=token_text_sink
                    )
                    return full_response
                except Exception as e:
                    logger.warning(f"发送模型原生媒体失败: {e}")
            if renderer and not renderer.live_edit_enabled and msg:
                try:
                    await rich_finalize_text_response(context, chat_id, msg, full_response, TELEGRAM_MSG_LIMIT)
                except Exception as e:
                    logger.warning(f"流式降级后的最终消息发送失败: {e}")
            await send_token_usage_message(
                context, chat_id,
                usage_sink[0] if usage_sink else None,
                time.monotonic() - generation_started_at,
                token_text_sink=token_text_sink
            )
            return full_response

        empty_text = await GlobalRecorder.record_error('模型未返回有效内容。', chat_id, source='model_empty')
        await finalize_reported_error(context, chat_id, msg, empty_text)
        return None

    except asyncio.CancelledError:
        if renderer:
            await renderer.cancel()
        partial, media_error = await _preserve_media_after_error(
            generated_reply, ''.join(raw_response_parts).strip(), stopped=True,
        )
        if media_error is not None:
            logger.error(f"取消流式回复时保存已完成图片失败: {media_error}")
            with contextlib.suppress(Exception):
                await safe_edit_text(
                    renderer.current_msg if renderer else msg,
                    format_provider_exception(media_error), reply_markup=None,
                )
        if stopped_partial_sink is not None:
            stopped_partial_sink.append(partial)
        raise
    except Exception as e:
        logger.error(f"流式响应错误: {e}")
        if getattr(generated_reply, 'text_only', False):
            generated_reply.error = str(e)
        partial, media_error = await _preserve_media_after_error(
            generated_reply, ''.join(raw_response_parts).strip(),
        )
        if media_error is not None:
            e = media_error
        error_text = await GlobalRecorder.record_error(e, chat_id, source='model_stream',
                                                        display_metadata=live_reply_metadata(generated_reply))
        write_model_trace("model_error", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": prov_data.get('api_format', 'openai'),
            "model": model,
            "stream": True,
            "error": error_text,
            "partial_response": partial,
            "usage": usage_sink[0] if usage_sink else None,
            "elapsed_seconds": time.monotonic() - generation_started_at,
        })
        if renderer:
            await renderer.cancel()
        # 异常退出兜底：保证占位消息"流式输出中..."被替换。
        # 优先发"已生成内容 + 错误提示"，让用户拿到 AI 已吐出的部分；
        # 任何路径失败都退到 context.bot.send_message 强制发一条新消息，
        # 绝不让 UI 卡在"流式输出中..."。
        fallback_text = (partial + "\n\n" + error_text).strip() if partial else error_text
        await finalize_reported_error(context, chat_id, renderer.current_msg if renderer else msg, fallback_text)
        return None
    finally:
        if typing_stop:
            typing_stop.set()
        if typing_task:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass


@without_ui_history
@track_reply_presentation
@native_tools.rendering_capture('background')
async def send_background_streaming_response(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                              prov_name: str, prov_data: Dict, model: str,
                                              system_prompt: str, history: List[Dict],
                                              extra_media_artifacts: Optional[List[Dict[str, Any]]] = None,
                                              stopped_partial_sink: Optional[List[str]] = None,
                                              token_text_sink: Optional[List[str]] = None,
                                              generated_reply: Optional[GeneratedMediaReply] = None) -> Optional[str]:
    """后台流式：底层用流式 API 拿 token，但不实时推送到 Telegram。

    只累积到字符串里，每隔几秒把占位消息更新为"已生成 N 字"（走 safe_edit_text
    兜底限流）。流式结束（或被停止/超时/异常）后，一次性发送完整回复。

    优点：完全避开 Rich Draft 实时推送的 429 限流问题；仍享受流式 API 的特性
    （更早开始返回、可中途停止、某些模型只支持流式）。
    签名与 send_streaming_response 完全一致，便于 messages.py 互换。
    """
    chat_id = update.effective_chat.id
    TELEGRAM_MSG_LIMIT = RICH_MESSAGE_CHAR_LIMIT

    msg = None
    typing_stop = None
    typing_task = None
    stopped_by_user = False
    stream_timed_out = False
    raw_response_parts: List[str] = []
    native_media_detected = False
    usage_sink: List[Dict[str, int]] = []
    generation_started_at = time.monotonic()
    trace_id = make_trace_id("bgstream")

    stop_event = get_or_create_stop_event()
    logger.info(f"[停止诊断] 后台流式开始: stop_event id={id(stop_event)}")

    # 进度更新周期（秒）。不实时推 = 不撞 draft 限流；周期性 edit 走 safe_edit_text
    # 自带 RetryAfter 兜底，即使被限流也只会暂停几秒，不会崩。
    progress_interval = 3.0
    last_progress_at = generation_started_at

    try:
        generated_reply = await _ensure_generated_reply(generated_reply, chat_id, prov_name, model)
        _begin_telegram_generation(context, 'background')
        stop_kb = build_stop_keyboard()
        with telegram_label(False), message_presentation({'kind':'ai_reply','purpose':'generation','transient':True}):
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="后台流式输出中...",
                reply_markup=stop_kb
            )
        _remember_live_reply(generated_reply, context, [getattr(msg, 'message_id', None)])
        typing_stop = asyncio.Event()
        typing_task = asyncio.create_task(
            keep_typing_while_waiting(
                context, chat_id, typing_stop,
                max_duration=TYPING_MAX_DURATION_SECONDS
            )
        )

        retry_enabled, max_retries, retry_keywords = _auto_retry_policy()
        fallback_chain = _build_fallback_chain(prov_name, prov_data, model)
        cand_idx = 0
        while True:
            prov_name, prov_data, model = fallback_chain[cand_idx]
            if hasattr(generated_reply, 'provider'):
                generated_reply.provider = prov_name
            if hasattr(generated_reply, 'model'):
                generated_reply.model = model
            fallback_triggered = False
            for retry_attempt in range((max_retries if retry_enabled else 0) + 1):
                stream_timed_out = False
                retry_exc = None
                stream_iter = ModelClient.think_and_reply_stream(
                    prov_name, get_next_api_key(prov_name, prov_data['api_key']), prov_data['base_url'],
                    model, system_prompt, history,
                    api_format=prov_data.get('api_format', 'openai'),
                    usage_sink=usage_sink,
                    trace_id=trace_id,
                    conversation_context=True,
                    thinking_sink=getattr(generated_reply, 'thinking', None),
                    media_sink=generated_reply.media_capture,
                ).__aiter__()
                stop_task = asyncio.create_task(stop_event.wait())
                next_chunk_task = None
                try:
                    while True:
                        next_chunk_task = asyncio.create_task(stream_iter.__anext__())
                        # 复用流式的 idle 超时：两个分片间最长静默时间。
                        done, _pending = await asyncio.wait(
                            {next_chunk_task, stop_task},
                            return_when=asyncio.FIRST_COMPLETED,
                            timeout=_stream_chunk_idle_timeout_seconds()
                        )

                        if not done:
                            stream_timed_out = True
                            break

                        if stop_task in done and stop_event.is_set():
                            stopped_by_user = True
                            break

                        try:
                            chunk = next_chunk_task.result()
                        except StopAsyncIteration:
                            break
                        except Exception as exc:
                            retry_exc = exc
                            break
                        finally:
                            next_chunk_task = None

                        raw_response_parts.append(chunk)

                        # 周期性进度更新。safe_edit_text 内部对 RetryAfter 会 sleep+重试，
                        # 即使被限流也只会让进度暂停几秒，不影响主流程。
                        now = time.monotonic()
                        if now - last_progress_at >= progress_interval:
                            last_progress_at = now
                            partial_len = len(''.join(raw_response_parts))
                            try:
                                await safe_edit_text(
                                    msg,
                                    f"后台流式输出中... 已生成 {partial_len} 字",
                                    reply_markup=stop_kb
                                )
                            except Exception as e:
                                logger.debug(f"进度更新失败（可忽略）: {e}")
                finally:
                    await cancel_task_quietly(next_chunk_task, timeout=1.0)
                    if next_chunk_task is not None and next_chunk_task.done() and not next_chunk_task.cancelled():
                        with contextlib.suppress(Exception):
                            raw_response_parts.append(next_chunk_task.result())
                    await cancel_task_quietly(stop_task, timeout=0.2)
                    aclose = getattr(stream_iter, 'aclose', None)
                    if aclose is not None:
                        close_task = asyncio.ensure_future(aclose())
                        done, _pending = await asyncio.wait({close_task}, timeout=1.0)
                        if close_task in done:
                            _drain_task_result(close_task)
                        else:
                            await cancel_task_quietly(close_task, timeout=0.2)

                no_output_yet = (
                    not stopped_by_user
                    and not stop_event.is_set()
                    and not ''.join(raw_response_parts).strip()
                    and not native_tools.has_calls()
                    and not generated_reply.media_capture.parts
                )
                can_retry = retry_enabled and retry_attempt < max_retries and no_output_yet
                if retry_exc is not None:
                    matched = match_auto_retry_keyword(str(retry_exc), retry_keywords) if can_retry else None
                    if matched:
                        logger.warning(f"后台流式触发关键词自动重试 ({retry_attempt + 1}/{max_retries}, keyword={matched}): {retry_exc}")
                        raw_response_parts.clear()
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        if not await _wait_before_auto_retry(msg, stop_kb, stop_event, retry_attempt, max_retries, matched):
                            stopped_by_user = True
                            break
                        continue
                    if no_output_yet and cand_idx + 1 < len(fallback_chain):
                        from xgent_app.model_router import ModelTarget, get_model_router, is_transient_provider_error
                        if is_transient_provider_error(retry_exc):
                            get_model_router().mark_failure(ModelTarget(prov_name, model))
                            next_p, _, next_m = fallback_chain[cand_idx + 1]
                            logger.warning(f"后台流式主模型 {prov_name}/{model} 异常，按备用链切换至 {next_p}/{next_m}: {retry_exc}")
                            raw_response_parts.clear()
                            _reset_retry_attempt_state(usage_sink, generated_reply)
                            await _notify_fallback_switch(msg, stop_kb, f"{prov_name}/{model}", f"{next_p}/{next_m}")
                            cand_idx += 1
                            fallback_triggered = True
                            break
                    raise retry_exc
                if stream_timed_out:
                    matched = match_auto_retry_keyword("timeout", retry_keywords) if can_retry else None
                    if matched:
                        logger.warning(f"后台流式超时触发自动重试 ({retry_attempt + 1}/{max_retries}, keyword={matched})")
                        raw_response_parts.clear()
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        if not await _wait_before_auto_retry(msg, stop_kb, stop_event, retry_attempt, max_retries, matched):
                            stopped_by_user = True
                            break
                        continue
                    if no_output_yet and cand_idx + 1 < len(fallback_chain):
                        from xgent_app.model_router import ModelTarget, get_model_router
                        get_model_router().mark_failure(ModelTarget(prov_name, model))
                        next_p, _, next_m = fallback_chain[cand_idx + 1]
                        logger.warning(f"后台流式主模型 {prov_name}/{model} 首包超时，按备用链切换至 {next_p}/{next_m}")
                        raw_response_parts.clear()
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        await _notify_fallback_switch(msg, stop_kb, f"{prov_name}/{model}", f"{next_p}/{next_m}")
                        cand_idx += 1
                        fallback_triggered = True
                        break
                if len(fallback_chain) > 1 and not stopped_by_user:
                    from xgent_app.model_router import ModelTarget, get_model_router
                    get_model_router().mark_success(ModelTarget(prov_name, model))
                break
            if not fallback_triggered:
                break

        partial = ''.join(raw_response_parts).strip()

        if stopped_by_user or stop_event.is_set():
            partial, _artifacts = await generated_reply.prepare(partial, stopped=True, partial=True)
            stop_text = (partial + "\n\n⏹️ 已停止，保留以上已生成内容。").strip() if partial else "⏹️ 已停止，还没有生成可保留的内容。"
            write_model_trace("model_stopped", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": True,
                "partial_response": partial,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            try:
                from xgent_app.web_display import stopped_web_display, web_display_scope
                with web_display_scope(stopped_web_display(partial, reply_message_id=msg.message_id)):
                    await rich_finalize_text_response(context, chat_id, msg, stop_text, TELEGRAM_MSG_LIMIT)
            except Exception as e:
                logger.warning(f"后台流式停止消息发送失败: {e}")
                try:
                    await safe_edit_text(msg, stop_text[:4000], reply_markup=None,
                                         parse_mode=constants.ParseMode.HTML)
                except Exception as e2:
                    logger.warning(f"safe_edit_text 也失败: {e2}")
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=stop_text[:4000])
                    except Exception:
                        pass
            if stopped_partial_sink is not None:
                stopped_partial_sink.append(partial)
            return None

        if stream_timed_out:
            if getattr(generated_reply, 'thinking', None):
                generated_reply.thinking.finish('failed')
            from xgent_app.message_queue import mark_outcome
            mark_outcome('failed')
            waited = int(_stream_chunk_idle_timeout_seconds())
            timeout_notice = (
                f"\n\n⏱️ 已超过 {waited} 秒没有收到新内容，本次流式回复被中断。"
                "上面是已经收到的部分；可以直接重发这条消息重试。"
            )
            partial, _artifacts = await generated_reply.prepare(
                partial + timeout_notice, partial=True,
            )
            timeout_text = partial.strip()
            write_model_trace("model_error", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": True,
                "error": "stream chunk idle timeout",
                "partial_response": partial,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            try:
                await rich_finalize_text_response(context, chat_id, msg, timeout_text, TELEGRAM_MSG_LIMIT)
            except Exception as e:
                logger.warning(f"后台流式超时消息发送失败: {e}")
                try:
                    await safe_edit_text(msg, timeout_text[:4000], reply_markup=None,
                                         parse_mode=constants.ParseMode.HTML)
                except Exception as e2:
                    logger.warning(f"safe_edit_text 也失败: {e2}")
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=timeout_text[:4000])
                    except Exception:
                        pass
            await send_token_usage_message(
                context, chat_id,
                usage_sink[0] if usage_sink else None,
                time.monotonic() - generation_started_at,
                token_text_sink=token_text_sink
            )
            return partial or timeout_notice.strip()

        # 正常完成
        if native_tools.has_calls():
            return await finish_native_reply(globals(), context, chat_id, msg, generated_reply,
                partial, usage_sink, generation_started_at, token_text_sink)
        if partial or generated_reply.media_capture.parts:
            partial, media_artifacts = await generated_reply.prepare(partial)
            partial = append_external_media_notices_to_response(partial, extra_media_artifacts)
            write_model_trace("model_response", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": True,
                "response": partial,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            if media_artifacts:
                try:
                    with media_presentation_scope(build_media_presentation(
                        partial, media_artifacts, replace_message_ids=[getattr(msg, 'message_id', None)],
                    )):
                        await send_generated_media_artifacts(context, chat_id, media_artifacts, caption=partial)
                    if msg:
                        try:
                            await msg.delete()
                        except Exception:
                            pass
                    await send_token_usage_message(
                        context, chat_id,
                        usage_sink[0] if usage_sink else None,
                        time.monotonic() - generation_started_at,
                        token_text_sink=token_text_sink
                    )
                    return partial
                except Exception as e:
                    logger.warning(f"发送模型原生媒体失败: {e}")
            try:
                await rich_finalize_text_response(context, chat_id, msg, partial, TELEGRAM_MSG_LIMIT)
            except Exception as e:
                logger.warning(f"后台流式最终消息发送失败: {e}")
                try:
                    await safe_edit_text(msg, partial[:4000], reply_markup=None,
                                         parse_mode=constants.ParseMode.HTML)
                except Exception as e2:
                    logger.warning(f"safe_edit_text 也失败: {e2}")
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=partial[:4000])
                    except Exception:
                        pass
            await send_token_usage_message(
                context, chat_id,
                usage_sink[0] if usage_sink else None,
                time.monotonic() - generation_started_at,
                token_text_sink=token_text_sink
            )
            return partial

        empty_text = await GlobalRecorder.record_error('模型未返回有效内容。', chat_id, source='model_empty')
        await finalize_reported_error(context, chat_id, msg, empty_text)
        return None

    except asyncio.CancelledError:
        partial, media_error = await _preserve_media_after_error(
            generated_reply, ''.join(raw_response_parts).strip(), stopped=True,
        )
        if media_error is not None:
            logger.error(f"取消后台流式回复时保存已完成图片失败: {media_error}")
            with contextlib.suppress(Exception):
                await finalize_reported_error(context, chat_id, msg, await GlobalRecorder.record_error(media_error, chat_id, source='media_save'))
        if stopped_partial_sink is not None:
            stopped_partial_sink.append(partial)
        raise
    except Exception as e:
        logger.error(f"后台流式响应错误: {e}")
        if getattr(generated_reply, 'text_only', False):
            generated_reply.error = str(e)
        partial, media_error = await _preserve_media_after_error(
            generated_reply, ''.join(raw_response_parts).strip(),
        )
        if media_error is not None:
            e = media_error
        error_text = await GlobalRecorder.record_error(e, chat_id, source='model_background',
                                                        display_metadata=live_reply_metadata(generated_reply))
        write_model_trace("model_error", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": prov_data.get('api_format', 'openai'),
            "model": model,
            "stream": True,
            "error": error_text,
            "partial_response": partial,
            "usage": usage_sink[0] if usage_sink else None,
            "elapsed_seconds": time.monotonic() - generation_started_at,
        })
        fallback_text = (partial + "\n\n" + error_text).strip() if partial else error_text
        await finalize_reported_error(context, chat_id, msg, fallback_text)
        return None
    finally:
        if typing_stop:
            typing_stop.set()
        if typing_task:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass


def _nonstream_hard_timeout_seconds() -> float:
    """非流式请求的兜底上限（秒）。

    用户把 AI 回复超时设为“不限”（0）时，底层 HTTP 也不会超时，一旦连接
    静默挂起就再也不会返回，界面永远停在“非流式输出中...”。非流式没有
    增量输出可以保留，所以这里给一个足够宽松的硬上限兜底。

    用户设了具体秒数时，在其基础上留余量，让底层 HTTP 超时先触发，
    保留原有的错误信息。
    """
    configured = normalize_stream_timeout(UserDataManager.get('stream_timeout', 0))
    if configured <= 0:
        return NONSTREAM_FALLBACK_TIMEOUT_SECONDS
    return configured + 30.0


@without_ui_history
@track_reply_presentation
@native_tools.rendering_capture('nonstream')
async def send_non_streaming_response(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                       prov_name: str, prov_data: Dict, model: str,
                                       system_prompt: str, history: List[Dict],
                                       extra_media_artifacts: Optional[List[Dict[str, Any]]] = None,
                                       stopped_partial_sink: Optional[List[str]] = None,
                                       token_text_sink: Optional[List[str]] = None,
                                       generated_reply: Optional[GeneratedMediaReply] = None) -> Optional[str]:
    """非流式回复：等待完整回复后一次性发送。

    stopped_partial_sink：可选出参，语义同流式版本。
    token_text_sink：可选出参，语义同流式版本。"""
    global _stop_generation_event
    chat_id = update.effective_chat.id
    TELEGRAM_MSG_LIMIT = RICH_MESSAGE_CHAR_LIMIT

    msg = None
    response = ""
    response_task = None
    stop_task = None
    typing_stop = None
    typing_task = None
    stop_event = get_or_create_stop_event()
    usage_sink: List[Dict[str, int]] = []
    generation_started_at = time.monotonic()
    trace_id = make_trace_id("nonstream")
    logger.info(f"[停止诊断] 非流式开始: stop_event id={id(stop_event)}")

    try:
        generated_reply = await _ensure_generated_reply(generated_reply, chat_id, prov_name, model)
        _begin_telegram_generation(context, 'nonstream')
        stop_kb = build_stop_keyboard()
        with telegram_label(False), message_presentation({'kind':'ai_reply','purpose':'generation','transient':True}):
            msg = await context.bot.send_message(
                chat_id=chat_id,
                text="非流式输出中...",
                reply_markup=stop_kb
            )
        _remember_live_reply(generated_reply, context, [getattr(msg, 'message_id', None)])
        typing_stop = asyncio.Event()
        typing_task = asyncio.create_task(
            keep_typing_while_waiting(
                context, chat_id, typing_stop,
                max_duration=TYPING_MAX_DURATION_SECONDS
            )
        )

        retry_enabled, max_retries, retry_keywords = _auto_retry_policy()
        fallback_chain = _build_fallback_chain(prov_name, prov_data, model)
        cand_idx = 0
        response, error = "", None
        while True:
            prov_name, prov_data, model = fallback_chain[cand_idx]
            if hasattr(generated_reply, 'provider'):
                generated_reply.provider = prov_name
            if hasattr(generated_reply, 'model'):
                generated_reply.model = model
            fallback_triggered = False
            for retry_attempt in range((max_retries if retry_enabled else 0) + 1):
                response_task = asyncio.create_task(ModelClient.think_and_reply(
                    prov_name, get_next_api_key(prov_name, prov_data['api_key']), prov_data['base_url'],
                    model, system_prompt, history,
                    api_format=prov_data.get('api_format', 'openai'),
                    usage_sink=usage_sink,
                    trace_id=trace_id,
                    conversation_context=True,
                    thinking_sink=getattr(generated_reply, 'thinking', None),
                    media_sink=generated_reply.media_capture,
                ))
                stop_task = asyncio.create_task(stop_event.wait())
                # 兜底硬上限必须加在这个 wait 上：模型无响应时 response_task 和
                # stop_task 都不会完成，没有 timeout 就会永久阻塞在这里，界面
                # 永远停在“非流式输出中...”。
                done, pending = await asyncio.wait(
                    {response_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=_nonstream_hard_timeout_seconds(),
                )
                # 诊断日志：判断 asyncio.wait 是否响应了 stop_task 完成
                _stop_set = stop_event.is_set()
                _stop_in_done = stop_task in done
                if _stop_set and not _stop_in_done and not done:
                    logger.warning(f"[停止诊断] 非流式 BUG 信号: stop_event 已 set 但 asyncio.wait 超时未返回 stop_task, done 为空")
                elif _stop_set and not _stop_in_done:
                    logger.warning(f"[停止诊断] 非流式 异常: stop_event 已 set 但 stop_task 不在 done 里, done={[type(t).__name__ for t in done]}")
                else:
                    logger.info(f"[停止诊断] 非流式 wait 返回: stop_set={_stop_set}, stop_in_done={_stop_in_done}, done_count={len(done)}")
                if not done:
                    await cancel_task_quietly(response_task, timeout=1.0)
                    await cancel_task_quietly(stop_task, timeout=0.2)
                    if response_task.done() and not response_task.cancelled():
                        response, error = response_task.result()
                        if response and not error:
                            await generated_reply.prepare(response)
                    matched = (
                        match_auto_retry_keyword("timeout", retry_keywords)
                        if retry_enabled and retry_attempt < max_retries and not stop_event.is_set()
                        else None
                    )
                    if matched:
                        logger.warning(f"非流式超时触发自动重试 ({retry_attempt + 1}/{max_retries}, keyword={matched})")
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        if not await _wait_before_auto_retry(msg, stop_kb, stop_event, retry_attempt, max_retries, matched):
                            try:
                                await safe_edit_text(msg, "⏹️ 已停止。非流式请求已取消，未产生可保留的增量内容。", reply_markup=None)
                            except Exception:
                                pass
                            if stopped_partial_sink is not None:
                                stopped_partial_sink.append("")
                            return None
                        continue
                    if not stop_event.is_set() and cand_idx + 1 < len(fallback_chain):
                        from xgent_app.model_router import ModelTarget, get_model_router
                        get_model_router().mark_failure(ModelTarget(prov_name, model))
                        next_p, _, next_m = fallback_chain[cand_idx + 1]
                        logger.warning(f"非流式主模型 {prov_name}/{model} 超时，按备用链切换至 {next_p}/{next_m}")
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        await _notify_fallback_switch(msg, stop_kb, f"{prov_name}/{model}", f"{next_p}/{next_m}")
                        cand_idx += 1
                        fallback_triggered = True
                        break
                    waited = int(time.monotonic() - generation_started_at)
                    timeout_text = (
                        f"⏱️ 等待模型回复超过 {waited} 秒仍无响应，已中断本次请求。\n"
                        "可以直接重发这条消息；如果经常发生，可在"
                        "「更多设置 → 超时」调整 AI 回复超时，或换一个提供商试试。"
                    )
                    write_model_trace("model_error", {
                        "trace_id": trace_id,
                        "provider": prov_name,
                        "provider_format": prov_data.get('api_format', 'openai'),
                        "model": model,
                        "stream": False,
                        "error": "non-stream hard timeout",
                        "usage": usage_sink[0] if usage_sink else None,
                        "elapsed_seconds": time.monotonic() - generation_started_at,
                    })
                    timeout_text = await GlobalRecorder.record_error(timeout_text, chat_id, source='model_timeout')
                    try:
                        await finalize_reported_error(context, chat_id, msg, timeout_text)
                    except Exception:
                        pass
                    return None
                if stop_task in done and stop_event.is_set():
                    partial = ""
                    await cancel_task_quietly(response_task, timeout=1.0)
                    if response_task.done() and not response_task.cancelled():
                        response, error = response_task.result()
                        if response and not error:
                            partial, _artifacts = await generated_reply.prepare(
                                response, stopped=True,
                            )
                    try:
                        stop_text = (
                            "⏹️ 已停止，已完成的内容已保留。" if partial else
                            "⏹️ 已停止。非流式请求已取消，未产生可保留的增量内容。"
                        )
                        await safe_edit_text(msg, stop_text, reply_markup=None)
                    except Exception:
                        pass
                    write_model_trace("model_stopped", {
                        "trace_id": trace_id,
                        "provider": prov_name,
                        "provider_format": prov_data.get('api_format', 'openai'),
                        "model": model,
                        "stream": False,
                        "usage": usage_sink[0] if usage_sink else None,
                        "elapsed_seconds": time.monotonic() - generation_started_at,
                    })
                    if stopped_partial_sink is not None:
                        stopped_partial_sink.append(partial)
                    return None

                await cancel_task_quietly(stop_task, timeout=0.2)
                try:
                    response, error = await response_task
                except Exception as exc:
                    matched = (
                        match_auto_retry_keyword(str(exc), retry_keywords)
                        if retry_enabled and retry_attempt < max_retries and not stop_event.is_set()
                        else None
                    )
                    if matched:
                        logger.warning(f"非流式请求触发关键词自动重试 ({retry_attempt + 1}/{max_retries}, keyword={matched}): {exc}")
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        if not await _wait_before_auto_retry(msg, stop_kb, stop_event, retry_attempt, max_retries, matched):
                            try:
                                await safe_edit_text(msg, "⏹️ 已停止。非流式请求已取消，未产生可保留的增量内容。", reply_markup=None)
                            except Exception:
                                pass
                            if stopped_partial_sink is not None:
                                stopped_partial_sink.append("")
                            return None
                        continue
                    if not stop_event.is_set() and cand_idx + 1 < len(fallback_chain):
                        from xgent_app.model_router import ModelTarget, get_model_router, is_transient_provider_error
                        if is_transient_provider_error(exc):
                            get_model_router().mark_failure(ModelTarget(prov_name, model))
                            next_p, _, next_m = fallback_chain[cand_idx + 1]
                            logger.warning(f"非流式主模型 {prov_name}/{model} 异常，按备用链切换至 {next_p}/{next_m}: {exc}")
                            _reset_retry_attempt_state(usage_sink, generated_reply)
                            await _notify_fallback_switch(msg, stop_kb, f"{prov_name}/{model}", f"{next_p}/{next_m}")
                            cand_idx += 1
                            fallback_triggered = True
                            break
                    raise
                if error:
                    matched = (
                        match_auto_retry_keyword(str(error), retry_keywords)
                        if retry_enabled and retry_attempt < max_retries and not stop_event.is_set()
                        else None
                    )
                    if matched:
                        logger.warning(f"非流式返回错误触发自动重试 ({retry_attempt + 1}/{max_retries}, keyword={matched}): {error}")
                        _reset_retry_attempt_state(usage_sink, generated_reply)
                        if not await _wait_before_auto_retry(msg, stop_kb, stop_event, retry_attempt, max_retries, matched):
                            try:
                                await safe_edit_text(msg, "⏹️ 已停止。非流式请求已取消，未产生可保留的增量内容。", reply_markup=None)
                            except Exception:
                                pass
                            if stopped_partial_sink is not None:
                                stopped_partial_sink.append("")
                            return None
                        continue
                    if not stop_event.is_set() and cand_idx + 1 < len(fallback_chain):
                        from xgent_app.model_router import ModelTarget, get_model_router, is_transient_provider_error
                        if is_transient_provider_error(error):
                            get_model_router().mark_failure(ModelTarget(prov_name, model))
                            next_p, _, next_m = fallback_chain[cand_idx + 1]
                            logger.warning(f"非流式主模型 {prov_name}/{model} 返回错误，按备用链切换至 {next_p}/{next_m}: {error}")
                            _reset_retry_attempt_state(usage_sink, generated_reply)
                            await _notify_fallback_switch(msg, stop_kb, f"{prov_name}/{model}", f"{next_p}/{next_m}")
                            cand_idx += 1
                            fallback_triggered = True
                            break
                if not error and len(fallback_chain) > 1:
                    from xgent_app.model_router import ModelTarget, get_model_router
                    get_model_router().mark_success(ModelTarget(prov_name, model))
                break
            if not fallback_triggered:
                break
        logger.info(
            f"Non-stream result ready: provider={prov_name}, model={model}, "
            f"api_format={prov_data.get('api_format', 'openai')}, "
            f"response_len={len(response or '')}, error={bool(error)}"
        )

        # 检查用户是否在等待期间停止了
        if stop_event.is_set():
            partial, _artifacts = await generated_reply.prepare(
                response or "", stopped=True, partial=True,
            )
            try:
                from xgent_app.web_display import stopped_web_display, web_display_scope
                with web_display_scope(stopped_web_display(partial, reply_message_id=msg.message_id)):
                    await safe_edit_text(msg, "⏹️ 已停止。", reply_markup=None)
            except Exception:
                pass
            if stopped_partial_sink is not None:
                stopped_partial_sink.append(partial)
            return None

        if error:
            error = await GlobalRecorder.record_error(error, chat_id, source='model_nonstream')
            write_model_trace("model_error", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": False,
                "error": error,
                "response": response,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            await finalize_reported_error(context, chat_id, msg, error)
            return None

        if native_tools.has_calls():
            return await finish_native_reply(globals(), context, chat_id, msg, generated_reply,
                response or '', usage_sink, generation_started_at, token_text_sink)
        if response:
            response, media_artifacts = await generated_reply.prepare(response)
            response = append_external_media_notices_to_response(response, extra_media_artifacts)
            write_model_trace("model_response", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": prov_data.get('api_format', 'openai'),
                "model": model,
                "stream": False,
                "response": response,
                "usage": usage_sink[0] if usage_sink else None,
                "elapsed_seconds": time.monotonic() - generation_started_at,
            })
            if media_artifacts:
                try:
                    with media_presentation_scope(build_media_presentation(
                        response, media_artifacts, replace_message_ids=[getattr(msg, 'message_id', None)],
                    )):
                        await send_generated_media_artifacts(context, chat_id, media_artifacts, caption=response)
                    if msg:
                        try:
                            await msg.delete()
                        except Exception:
                            pass
                    await send_token_usage_message(
                        context, chat_id,
                        usage_sink[0] if usage_sink else None,
                        time.monotonic() - generation_started_at,
                        token_text_sink=token_text_sink
                    )
                    return response
                except Exception as e:
                    logger.warning(f"发送模型原生媒体失败: {e}")
            try:
                await rich_finalize_text_response(context, chat_id, msg, response, TELEGRAM_MSG_LIMIT)
            except Exception as e:
                logger.warning(f"非流式最终消息更新失败: {e}")
            await send_token_usage_message(
                context, chat_id,
                usage_sink[0] if usage_sink else None,
                time.monotonic() - generation_started_at,
                token_text_sink=token_text_sink
            )
            return response

        empty_text = await GlobalRecorder.record_error("模型未返回有效内容。", chat_id, source='model_empty')
        await finalize_reported_error(context, chat_id, msg, empty_text)
        return None

    except asyncio.CancelledError:
        if getattr(generated_reply, 'thinking', None):
            generated_reply.thinking.finish('stopped')
        await cancel_task_quietly(response_task, timeout=1.0)
        if response_task is not None and response_task.done() and not response_task.cancelled():
            with contextlib.suppress(Exception):
                completed_response, error = response_task.result()
                if completed_response and not error:
                    response = completed_response
        partial, media_error = await _preserve_media_after_error(
            generated_reply, response or "", stopped=True,
        )
        if media_error is not None:
            logger.error(f"取消非流式回复时保存已完成图片失败: {media_error}")
            with contextlib.suppress(Exception):
                await finalize_reported_error(context, chat_id, msg, await GlobalRecorder.record_error(media_error, chat_id, source='media_save'))
        if stopped_partial_sink is not None:
            stopped_partial_sink.append(partial)
        raise
    except Exception as e:
        if getattr(generated_reply, 'thinking', None):
            generated_reply.thinking.finish('failed')
        logger.error(f"非流式响应错误: {e}")
        if getattr(generated_reply, 'text_only', False):
            generated_reply.error = str(e)
        _partial, media_error = await _preserve_media_after_error(generated_reply, response or "")
        if media_error is not None:
            e = media_error
        error_text = await GlobalRecorder.record_error(e, chat_id, source='model_nonstream',
                                                        display_metadata=live_reply_metadata(generated_reply))
        write_model_trace("model_error", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": prov_data.get('api_format', 'openai'),
            "model": model,
            "stream": False,
            "error": error_text,
            "usage": usage_sink[0] if usage_sink else None,
            "elapsed_seconds": time.monotonic() - generation_started_at,
        })
        await finalize_reported_error(context, chat_id, msg, error_text)
        return None
    finally:
        await cancel_task_quietly(response_task, timeout=1.0)
        await cancel_task_quietly(stop_task, timeout=0.2)
        if typing_stop:
            typing_stop.set()
        if typing_task:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass

# --- ☆ 命令处理 ☆ ---
