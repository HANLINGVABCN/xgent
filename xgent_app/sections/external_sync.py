# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

# --- ☆ 消息队列与跨端外部同步 ☆ ---

def get_text_queue():
    from xgent_app.message_queue import MessageQueue
    manager = get_conversations()
    if manager.text_queue is None:
        manager.text_queue = MessageQueue(manager, globals().get('_cli_queue_dispatch', _dispatch_queued_batch),
                                           _queue_notify_changed, _queue_sync_receipts)
    return manager.text_queue


async def _queue_notify_changed(revision):
    outbox = get_web_outbox() or globals().get('_web_external_outbox')
    if outbox is not None:
        outbox.put({'type': 'queue_state', 'revision': revision})
    notifier = globals().get('_cli_queue_notifier')
    if notifier is not None:
        await notifier()


async def publish_queued_users(context, batch):
    """Durable user snapshots replace pending UI, never masquerade as tool results."""
    db = await BotMemoryDB.get_instance()
    outbox = getattr(context.bot, 'outbox', None) or get_web_outbox() or _web_external_outbox
    cli = bool(getattr(context.bot, '_is_xgent_cli_bot', False))
    for item in batch:
        row = await db.get_display_message(item['record_id'])
        if row is None:
            continue
        message = build_history_message(row, ArtifactManager.ROOT_DIR, AgentExecutor.WORK_DIR)
        frame = {**message, 'type': 'record_snapshot', 'record_id': row['id'], 'text': message['content'],
                 'queue_id': item['id'], 'ui_generation': current_scope().generation}
        frame.pop('content', None)
        if outbox is not None:
            outbox.put(frame)
        if cli:
            from xgent_app.cli_bridge import relay_conversation_event, relay_user_message
            relay_conversation_event(frame)
            relay_user_message(item['text'], queue_origin=item['origin'], queue_id=item['id'], record_id=row['id'])
        elif item['origin'] != 'telegram':
            await mirror_user_record_to_telegram(('🖥 [CLI]' if item['origin'] == 'cli' else '💬 [网页]') + '\n' + item['text'], record_id=row['id'], metadata=row['metadata'])


async def _dispatch_queued_batch(batch):
    outbox = get_web_outbox() or globals().get('_web_external_outbox')
    if current_scope().origin == 'telegram' and _web_real_bot is not None:
        update, context = _SelfTriggerUpdate(_web_real_bot, BotConfig.AUTHORIZED_USER_ID), _SelfTriggerContext(_web_real_bot)
    else:
        update, context, _ = build_web_mirror_objects(BotConfig.AUTHORIZED_USER_ID, outbox,
                                                     _web_real_bot, channel=telegram_channel())
    try:
        await publish_queued_users(context, batch)
        await process_conversation(update, context, batch[-1]['text'], queued_messages=batch)
        outbox.put({'type': 'turn_end'})
    except Exception as exc:
        from xgent_app.message_queue import mark_outcome
        mark_outcome('failed')
        failure = await GlobalRecorder.record_error(exc, BotConfig.AUTHORIZED_USER_ID, source='queue')
        outbox.put({'type': 'turn_error', 'text': failure})
        raise


_queue_receipt_offered = {}


async def _queue_sync_receipts(db):
    if _web_real_bot is None:
        return
    from xgent_app.conversations import ConversationScope
    from xgent_app.interaction import interaction
    for item in await db.queue_receipts():
        if _queue_receipt_offered.get(item['id']) == item['revision']:
            continue
        # The outbox re-reads authoritative text/revision on delivery. Native ID
        # is stored with the queue item so restart edits, rather than re-sends.
        with interaction('telegram', 'management'), bind_conversation(ConversationScope(
                item['conversation_id'], item['generation'], origin='telegram', purpose='management', telegram_delivery=True)):
            channel = telegram_channel()
            channel.ensure_started()
            channel.offer(Op(OP_SEND, logical_id=-(10**12 + item['seq']), chat_id=item['chat_id'],
                             payload={'queue_receipt': item['id']}))
        _queue_receipt_offered[item['id']] = item['revision']


async def submit_ordinary_text(text, *, chat_id, request_key=None):
    queue = get_text_queue()
    item = await queue.submit(text, chat_id=chat_id, request_key=request_key)
    get_conversations().start()
    # Schedule only after persistence. The HTTP response is not held for a model.
    try:
        await queue.poll()
    except Exception:
        logger.exception('待发消息已保存，唤醒暂失败；后台轮询将重试')
    return item


async def _web_accept_new_text(text, *, token, group_id, request_id):
    from xgent_app.interaction import interaction
    from xgent_app.message_queue import public_item
    if not request_id:
        raise ConversationError('首次发送需要请求标识，请重新发送。')
    with interaction('web', 'chat'), bind_conversation(None):
        await UserDataManager.init()
        db = await BotMemoryDB.get_instance()
        _ensure_web_command_map()
        command = text.strip().split(' ', 1)[0].lstrip('/').split('@', 1)[0].lower() if text.startswith('/') else None
        request_key = 'web:' + request_id
        if command in _WEB_COMMAND_MAP:
            scope, accepted, revision = await db.accept_new_web_command(token=token, group_id=group_id, request_key=request_key)
            if accepted:
                outbox = get_web_outbox() or _web_external_outbox
                task = asyncio.create_task(_web_scoped_call(_web_handle_command(text, outbox), scope.conversation_id,
                    outbox, execution=command == 'compress', purpose='management'))
                get_conversations().track_background(task)
            return {'ok': True, 'management': True, 'new_conversation': True,
                    'conversation_id': scope.conversation_id, 'generation': scope.generation,
                    'conversation_revision': revision}
        queue = get_text_queue()
        item = await queue.submit_new_web(text, token=token, group_id=group_id,
                                          chat_id=BotConfig.AUTHORIZED_USER_ID, request_key=request_key)
        get_conversations().start()
        try:
            await queue.poll()
        except Exception:
            logger.exception('新对话消息已保存，后台轮询将继续处理')
        return {'ok': True, 'queued': True, 'new_conversation': True, **public_item(item)}


async def _web_accept_text(text, *, conversation_id=None, request_id=None, generation=None,
                           new_conversation=None, group_id='ungrouped'):
    from xgent_app.interaction import interaction
    from xgent_app.message_queue import public_item
    if new_conversation is not None:
        if conversation_id or generation is not None:
            raise ConversationError('首次发送不能指定已有对话或上下文版本。')
        return await _web_accept_new_text(text, token=new_conversation, group_id=group_id, request_id=request_id)
    # Each browser tab supplies its target; the shared selection is a fallback.
    with interaction('web', 'management'):
        async with conversation_operation(conversation_id, fresh=True, selector='shared'):
            await UserDataManager.init()
            db = await BotMemoryDB.get_instance()
            request_key = 'web:' + request_id if request_id else None
            previous = await db.queue_request(request_key) if request_key else None
            if previous:
                if previous['conversation_id'] != current_scope().conversation_id:
                    raise ConversationChanged('请求标识已属于另一会话。')
                if previous['kind'] == 'chat':
                    if previous['item']['text'] != text:
                        raise ConversationChanged('请求标识已用于另一条消息。')
                    return {'ok': True, 'queued': True, **public_item(previous['item'])}
                return {'ok': True, 'management': True}
            if UserDataManager.bind_ui_state():
                raise ConversationChanged('之前的录入已取消；请重新提交。')
            if generation is not None and generation != current_scope().generation:
                raise ConversationChanged('上下文已改变，输入已保留，请确认后重新发送。')
            if UserDataManager.get('state') != BotState.IDLE:
                # State/secret input is deliberately not persisted in the queue.
                expected_state = UserDataManager.get('state')
                if request_key:
                    receipt = await db.queue_accept_management(current_scope(), request_key)
                    if not receipt['new']:
                        return ({'ok': True, 'queued': True, **public_item(receipt['item'])} if receipt['kind'] == 'chat'
                                else {'ok': True, 'management': True})
                task = asyncio.create_task(_web_scoped_call(_web_run_conversation(text, get_web_outbox() or _web_external_outbox,
                    expected_state=expected_state),
                    conversation_id, get_web_outbox() or _web_external_outbox, purpose='management'))
                get_conversations().track_background(task)
                return {'ok': True, 'management': True}
            with interaction('web', 'chat'):
                scope = await get_conversations().resolve(conversation_id, selector='shared')
                with bind_conversation(scope):
                    item = await submit_ordinary_text(text, chat_id=BotConfig.AUTHORIZED_USER_ID,
                        request_key=request_key)
                    return {'ok': True, 'queued': True, **public_item(item)}


async def queue_api(action, conversation_id, data=None):
    from xgent_app.interaction import interaction
    from xgent_app.message_queue import public_item
    data = data or {}
    queue = get_text_queue()
    with interaction('web', 'management'):
        scope = await get_conversations().resolve(conversation_id, allow_archived=action != 'resume')
        with bind_conversation(scope):
            if action == 'list':
                return await queue.snapshot(scope.conversation_id)
            db = await BotMemoryDB.get_instance()
            if action == 'status':
                item = await db.queue_item(data.get('id'))
                if item is None or item['conversation_id'] != scope.conversation_id:
                    return {'state': 'unavailable'}
                if item['status'] in {'edited', 'cancelled'}:
                    return {'state': 'recovered' if item.get('edit_request_id') == data.get('request_id') else 'settled',
                            'item': public_item(item)}
                return {'state': 'waiting' if item['status'] in {'pending', 'paused', 'invalid'} else 'already_started',
                        'item': public_item(item)}
            if action == 'resume':
                if data.get('generation') != scope.generation or type(data.get('revision')) is not int or not data.get('request_id'):
                    raise ConversationChanged('上下文已改变，请刷新队列。')
                await queue.start()
                await db.queue_resume(scope, queue.instance, revision=data['revision'], request_key='resume:' + data['request_id'])
                result = {'ok': True}
            elif action in {'cancel', 'edit'}:
                if type(data.get('generation')) is not int or type(data.get('revision')) is not int:
                    raise ConversationError('队列版本参数无效。')
                if action == 'edit' and not data.get('request_id'):
                    raise ConversationError('取回编辑需要请求标识。')
                item = await db.queue_change(scope.conversation_id, data['generation'], data.get('id'),
                                             data['revision'], action, data.get('request_id'))
                result = {'ok': True, **public_item(item)}
            else:
                raise ConversationError('未知队列操作。')
            try:
                await queue.poll()
            except Exception:
                logger.exception('队列操作已保存，状态通知暂失败')
            return result

@conversation_entry()
async def _web_read_history(limit: int) -> List[Dict[str, Any]]:
    db = await BotMemoryDB.get_instance()
    rows = await db.get_display_history(limit)
    messages = await asyncio.to_thread(
        lambda: [build_history_message(row, ArtifactManager.ROOT_DIR, os.path.join(AgentExecutor.WORK_DIR, 'workspace'))
                 for row in rows]
    )
    result = UiHistorySnapshot(messages, generation=getattr(rows, 'generation', None),
                               tombstones=getattr(rows, 'tombstones', ()))
    result.conversation_id = current_scope().conversation_id
    return result


async def _web_read_history_message(row_id: int, *, conversation_id=None) -> Optional[Dict[str, Any]]:
    # Downloading from a library or archived source is a scoped read, not a
    # conversation switch or an archived execution attempt.
    from xgent_app.interaction import interaction
    with interaction('web', 'management'):
        async with conversation_operation(conversation_id, allow_archived=True, fresh=True, selector='shared'):
            db = await BotMemoryDB.get_instance()
            row = await db.get_display_message(row_id)
            if row is None:
                return None
            return await asyncio.to_thread(
                build_history_message, row, ArtifactManager.ROOT_DIR, os.path.join(AgentExecutor.WORK_DIR, 'workspace'),
            )


def _relay_markup_to_telegram(rows: Any) -> Optional[Any]:
    """中继过来的扁平按钮结构 -> InlineKeyboardMarkup。

    web_bridge._markup_to_frame 的逆运算：CLI 进程里对话核心构造的是真的
    InlineKeyboardMarkup，跨进程只能传 JSON，回放时必须还原回来——"带停止
    按钮的占位消息"能不能在 Telegram 上真的带着按钮出现，全看这一步。
    """
    if not rows:
        return None
    return markup_from_frame([
        [{**button, 'callback_data': CallbackDataStore.store(button['callback_action'])}
         if button.get('callback_action') else button for button in row]
        for row in rows
    ])


# --- ☆ Telegram 出站通道 ☆ ---
# 进程级共享一条通道：熔断状态描述的是"这台机器现在连不连得上 Telegram"，
# 属于进程级事实。每个 MirrorBot 各带一个熔断器的话，每轮对话都要重新花
# 3×15s 去发现一次 TG 断了，熔断等于没有。
_TELEGRAM_CHANNEL_NAME = "telegram"
# 待发库封顶：一台连不上 Telegram 好几天的机器不该把这张表涨到几十万行，
# 而三天前某轮对话的流式编辑补发过去只是噪音。
_CHANNEL_OUTBOX_MAX_AGE = 7 * 24 * 3600.0
_CHANNEL_OUTBOX_MAX_ROWS = 20000
_channel_outbox_writes = 0


class _ChannelOutboxStore:
    """fanout.ChannelWorker 的持久层适配：待发操作落在 channel_outbox 表。

    单独一层是为了让 fanout.py 保持"只用标准库、不认识数据库"——它只知道
    append/fetch/delete/count 四个 await。
    """

    async def append(self, channel: str, op: Any) -> int:
        global _channel_outbox_writes
        db = await BotMemoryDB.get_instance()
        row_id = await db.append_channel_op(channel, op.to_row())
        _channel_outbox_writes += 1
        # 每 500 次写做一次封顶清理。不每次都清：断连期间写入很密集，每条都
        # 跑一遍 DELETE 会把写锁占满。
        if _channel_outbox_writes % 500 == 0:
            with contextlib.suppress(Exception):
                removed = await db.purge_stale_channel_ops(
                    channel, max_age_seconds=_CHANNEL_OUTBOX_MAX_AGE,
                    max_rows=_CHANNEL_OUTBOX_MAX_ROWS)
                if removed:
                    logger.warning("待发库封顶：通道 %s 丢弃了 %d 条过旧/超量的操作",
                                   channel, removed)
        return row_id

    async def fetch(self, channel: str, limit: int = 1000) -> List[Dict[str, Any]]:
        db = await BotMemoryDB.get_instance()
        return await db.fetch_channel_ops(channel, limit)

    async def delete(self, row_ids: List[int]) -> None:
        db = await BotMemoryDB.get_instance()
        await db.delete_channel_ops(row_ids)

    async def count(self, channel: str) -> int:
        db = await BotMemoryDB.get_instance()
        return await db.count_channel_ops(channel)

    async def record_attempt(self, row_id: int, attempts: int, error: str) -> None:
        db = await BotMemoryDB.get_instance()
        await db.record_channel_op_attempt(row_id, attempts, error)

    async def deadletter(self, channel: str, op: Any, error: str) -> None:
        db = await BotMemoryDB.get_instance()
        await db.deadletter_channel_op(channel, op.to_row(), error)


async def _telegram_channel_recovered(replayed: int, skipped: int) -> None:
    """Telegram 通道恢复、待发操作补投完之后给用户一句交代。

    不发这句的话，用户看到的是"消息突然一次性涌进来"，分不清是补发还是重复。
    """
    bot = _web_real_bot
    if bot is None or not replayed:
        return
    with contextlib.suppress(Exception):
        await bot.send_message(
            chat_id=BotConfig.AUTHORIZED_USER_ID,
            text=f"🔌 Telegram 连接已恢复，断连期间的 {replayed} 条消息已补发。",
        )


def telegram_channel() -> Any:
    """进程级共享的 Telegram 出站通道（惰性创建 + 注册）。"""
    registry = get_channel_registry()
    existing = registry.get(_TELEGRAM_CHANNEL_NAME)
    if existing is not None:
        return existing

    async def _deliver(op: Any, native_id: Optional[int]) -> Any:
        # bot 引用每次取最新：Telegram 可能在通道创建之后才就绪
        # （set_telegram_channel），也可能重连后换了对象。
        return await deliver_op_to_bot(
            _web_real_bot, op, native_id,
            markup_builder=_relay_markup_to_telegram,
        )

    worker = ChannelWorker(
        _TELEGRAM_CHANNEL_NAME, _deliver,
        # Native Telegram replies also use this worker. CLI mirroring is an
        # admission preference, not a switch for the actual Bot transport.
        is_configured=lambda: bool(BotConfig.TOKEN) and _web_real_bot is not None,
        timeout=15.0, maxsize=4000,
        store=_ChannelOutboxStore(),
        on_recovered=_telegram_channel_recovered,
    )
    return registry.register(worker)


def telegram_channel_stats() -> Dict[str, Any]:
    """通道健康快照，供 /api/health 与 /status 读。"""
    worker = get_channel_registry().get(_TELEGRAM_CHANNEL_NAME)
    return worker.stats() if worker is not None else {"configured": False}


def mirror_user_line_to_telegram(text: str, *, record_id: Optional[int] = None) -> None:
    """把用户在网页/CLI 里说的那句话镜像到 Telegram。同步、非阻塞。

    走出站通道而不是直接 await：原先两处都是 `await _web_real_bot.send_message(...)`
    包在 suppress 里，TG 不通时每条要等满 read_timeout（30s）才继续——而这一步正好
    在"发起一轮对话"的最前面，用户看到的就是点了发送之后半分钟毫无反应。
    走通道之后它还顺便变成可持久重放的：断连期间说的话，恢复后照样补到 Telegram。

    只发 Telegram，不推网页帧：用户自己那条气泡网页早就画出来了。
    """
    from xgent_app.interaction import telegram_delivery_allowed
    if not _web_external_tg_mirror_enabled() or not telegram_delivery_allowed():
        return
    channel = telegram_channel()
    channel.ensure_started()
    from xgent_app.telegram_presentation import telegram_label, presentation_mode
    from xgent_app.web_bridge import _allocate_web_message_id
    for index, chunk in enumerate(split_text_for_telegram(text)):
        with telegram_label(presentation_mode()):
            channel.offer(Op(OP_SEND, logical_id=_allocate_web_message_id(), chat_id=BotConfig.AUTHORIZED_USER_ID,
                             payload={"text": chunk, **({'_record_id': record_id} if record_id is not None else {})}))


async def mirror_user_record_to_telegram(text, *, record_id=None, metadata=None, queued=True):
    """Queue the complete user record, including reused server originals."""
    from xgent_app.interaction import telegram_delivery_allowed
    from xgent_app.presentation import metadata_dict
    from xgent_app.attachments import resolve_upload_path
    if queued and (not _web_external_tg_mirror_enabled() or not telegram_delivery_allowed()):
        return
    if record_id is not None and metadata is None:
        row = await (await BotMemoryDB.get_instance()).get_display_message(record_id)
        if row is None:
            return
        metadata = row['metadata']
    metadata = metadata_dict(metadata)
    refs = [(ref, mode) for key, mode in (('attachments', 'attachment'), ('server_uploads', 'server_upload'))
            for ref in (metadata.get(key) or []) if isinstance(ref, dict)]
    refs = sorted(enumerate(refs), key=lambda item: item[1][0].get('order')
                  if type(item[1][0].get('order')) is int else item[0])
    if not refs:
        mirror_user_line_to_telegram(text, record_id=record_id)
        return
    display_text = text.partition('\n')[2] if text.startswith(('💬 [网页]\n', '🖥 [CLI]\n')) else text
    file_message = metadata.get('web_file_message')
    if isinstance(file_message, dict) and isinstance(file_message.get('text'), str):
        display_text = file_message['text']
    for index, (_, (ref, mode)) in enumerate(refs):
        caption = str(ref.get('caption') or '')
        if index == 0 and display_text:
            caption = display_text + ('\n\n' + caption if caption and caption != display_text else '')
        try:
            storage = ref.get('storage', 'uploads')
            if storage not in {'uploads', 'generated_media'}:
                raise ValueError('附件存储位置无效')
            root = ArtifactManager.UPLOAD_DIR if storage == 'uploads' else ArtifactManager.GENERATED_MEDIA_DIR
            path = resolve_upload_path(ref['path'], root)
            await sync_web_attachment_to_telegram(str(path), ref['name'], caption,
                ingress_mode=mode, record_id=record_id, queued=queued)
        except (OSError, ValueError, KeyError) as exc:
            if caption:
                mirror_user_line_to_telegram(caption, record_id=record_id)
            mirror_user_line_to_telegram(f"⚠️ 附件 {ref.get('name', '文件')} 未同步到 Telegram：{exc}", record_id=record_id)
            logger.warning('附件同步准备失败: %s', exc)


# 每个 CLI 会话一个 MirrorBot。它持有 CLI 的 message_id -> 真实 Telegram
# message_id 的映射，回放 edit/delete 时靠它定位目标消息；丢了映射，流式回复
# 的每一次编辑都会变成新发一条消息（历史上的"无限刷屏"）。
# 会话结束没有明确信号（CLI 可能直接被 kill），按数量上限淘汰最旧的。
_relay_mirrors: "OrderedDict[str, Any]" = OrderedDict()
_RELAY_MIRROR_MAX_SESSIONS = 8


def build_trigger_delivery_bot(chat_id: int) -> Any:
    """给 shell_triggers 投递用的双通道 bot（TG + Web SSE）。

    MirrorBot（web_bridge）原生支持 real_bot=None：纯 Web 模式退化为纯网页
    输出，正常部署则 TG/网页同时收到 trigger 结果——可见提醒此前只发
    Telegram，网页要刷新才看得到；走这里之后网页是实时帧。
    outbox/real_bot 走模块级引用而不在构造时固化：Web 服务与 bot 都可能
    晚于第一个 trigger 就绪，投递发生在未来任意时刻，必须每次取最新值。
    Telegram 通道随 CLI 镜像开关（XGENT_CLI_NO_TG_MIRROR）一起关：用户
    显式要"不打扰 Telegram"时，trigger 结果不该破例往里发。
    """
    tg_bot = _web_real_bot if _web_external_tg_mirror_enabled() else None
    return MirrorBot(_web_external_outbox, chat_id, real_bot=tg_bot,
                     channel=telegram_channel())


def _relay_mirror_for(session_id: str, chat_id: int) -> Any:
    # real_bot 按 Telegram 通道开关取：关掉（或纯 Web 模式没有真实 bot）时传
    # None，MirrorBot 原生退化成只推网页帧——网页那一路照常同步。
    tg_bot = _web_real_bot if _web_external_tg_mirror_enabled() else None
    mirror = _relay_mirrors.get(session_id)
    if mirror is None:
        mirror = MirrorBot(_web_external_outbox, chat_id, real_bot=tg_bot,
                           channel=telegram_channel(), ui_source='cli:' + session_id)
        while len(_relay_mirrors) >= _RELAY_MIRROR_MAX_SESSIONS:
            _relay_mirrors.popitem(last=False)
        _relay_mirrors[session_id] = mirror
    else:
        # outbox 和 real_bot 都可能在会话中途才就绪（Web 服务后启动、bot 重连），
        # 每次取用时刷新，否则一个长命 CLI 会话会一直抱着启动时的空引用。
        mirror.outbox = _web_external_outbox
        mirror.real_bot = tg_bot
    return mirror


async def _replay_relay_op(mirror: Any, op: str, payload: Dict[str, Any]) -> None:
    if 'conversation_context' not in payload:
        db = await BotMemoryDB.get_instance()
        session = await db.get_session('global_memory')
        if session is None or session.get('deleting'):
            return
        payload = {**payload, 'conversation_context': {'conversation_id': 'global_memory',
                   'generation': session['generation'], 'run_id': None, 'name': session['name']}}
    from xgent_app.conversations import conversation_still_exists
    from xgent_app.telegram_presentation import replay_presentation
    from xgent_app.web_display import web_display_scope
    from xgent_app.presentation import message_presentation
    if not await conversation_still_exists(payload.get('conversation_context')):
        return
    with replay_presentation(payload.get('telegram_presentation')), replay_conversation(payload.get('conversation_context')), media_presentation_scope(payload.get('media_presentation')), replay_ui_context(payload.get('ui_context')), web_display_scope(payload.get('web_display')), message_presentation(payload.get('message_presentation')):
        await _replay_relay_op_with_presentation(mirror, op, payload)


async def _replay_relay_op_with_presentation(mirror: Any, op: str, payload: Dict[str, Any]) -> None:
    """把 CLI 侧的一次 bot 调用原样重放到 Telegram + 网页。

    这里**不做任何过滤、不改写任何文案**：CLI 里对话核心发了什么，Telegram
    和网页就看到什么，与在 Telegram 里直接对话逐条一致——占位消息带着停止
    按钮出现、编辑就地更新、跑完被删掉，Agent 每轮的状态行、工具/命令返回、
    token 用量行全都在。唯一的例外是 user_echo（用户自己的那句话），它是全
    流程里唯一带来源标识的地方。
    """
    from xgent_app.message_policy import current_policy
    policy = current_policy()
    if policy is not None and policy.purpose=='form_input':
        return
    message_id = payload.get('message_id')

    if op == 'user_echo':
        text = str(payload.get('text') or '')
        if not text:
            return
        # 唯一加来源标识的地方。走出站通道（非阻塞 + 断连可补投），而不是直接
        # await 真实 bot——那样 TG 不通时每条都要等满一个超时，把整条回放流拖住。
        if mirror.real_bot is not None and payload.get('queue_origin') != 'telegram':
            prefix = '💬 [网页]' if payload.get('queue_origin') == 'web' else '🖥 [CLI]'
            record_id = payload.get('record_id')
            if record_id is None and payload.get('queue_id'):
                item = await (await BotMemoryDB.get_instance()).queue_item(payload['queue_id'])
                if item is not None and item['conversation_id'] == current_scope().conversation_id:
                    record_id = item.get('record_id')
            await mirror_user_record_to_telegram(f"{prefix}\n{text}", record_id=record_id)
        outbox = _web_external_outbox
        if outbox is not None and not payload.get('queue_id'):
            # user_message 帧让网页渲染成用户气泡（右侧），而不是 AI 气泡。
            outbox.put({"type": "user_message", "text": text,
                        "ts": time.time(), "external": True})
        return

    if op == 'conversation_event':
        frame = payload.get('frame')
        if (isinstance(frame, dict) and frame.get('type') in {'history_reset', 'compression_state', 'generation_end', 'record_snapshot'}
                and _web_external_outbox is not None):
            _web_external_outbox.put(frame)
        return

    if op == 'send_message':
        await mirror.send_message(
            chat_id=mirror.chat_id,
            text=str(payload.get('text') or ''),
            reply_markup=_relay_markup_to_telegram(payload.get('reply_markup')),
            parse_mode=payload.get('parse_mode'),
            relay_message_id=message_id,
        )
        return

    if op == 'edit_message_text':
        await mirror.edit_message_text(
            text=str(payload.get('text') or ''),
            chat_id=mirror.chat_id,
            message_id=message_id,
            reply_markup=_relay_markup_to_telegram(payload.get('reply_markup')),
            parse_mode=payload.get('parse_mode'),
        )
        return

    if op == 'edit_message_reply_markup':
        await mirror.edit_message_reply_markup(
            chat_id=mirror.chat_id, message_id=message_id,
            reply_markup=_relay_markup_to_telegram(payload.get('reply_markup')),
        )
        return

    if op == 'delete_message':
        await mirror.delete_message(chat_id=mirror.chat_id, message_id=message_id)
        return

    if op == 'send_chat_action':
        await mirror.send_chat_action(
            chat_id=mirror.chat_id, action=payload.get('action') or 'typing',
        )
        return

    if op in ('send_document', 'send_photo'):
        # CLI 与服务端在同一台机器上（共享同一个数据库文件），中继传的是本地
        # 路径，这里按路径把真文件发给 Telegram。文件没了就跳过——CLI 那边
        # 早就把路径打在终端上了，为一个临时文件中断整条流不值得。
        path = payload.get('path')
        if path:
            path = resolve_stored_path(path)
        if not path or not os.path.exists(str(path)):
            return
        caption = payload.get('caption')
        with open(str(path), 'rb') as handle:
            if op == 'send_document':
                await mirror.send_document(
                    chat_id=mirror.chat_id, document=handle,
                    filename=payload.get('filename'), caption=caption,
                    relay_message_id=message_id,
                    read_timeout=120, write_timeout=120,
                    native_media=payload.get('native_media'),
                )
            else:
                await mirror.send_photo(
                    chat_id=mirror.chat_id, photo=handle, caption=caption,
                    relay_message_id=message_id,
                    read_timeout=120, write_timeout=120,
                )
        return

    logger.debug("未知的 CLI 中继操作，已跳过: %s", op)


def _web_external_tg_mirror_enabled() -> bool:
    """CLI->Telegram 通道开关：要有真实 bot（纯 Web 模式没有），且环境变量
    XGENT_CLI_NO_TG_MIRROR 未设（不想让 Telegram 被 CLI 刷屏时关掉）。

    只管 Telegram 这一路。回放循环本身由 _cli_relay_enabled 控制——纯 Web
    模式下没有真实 bot，但 CLI→网页仍然要同步（MirrorBot 原生支持
    real_bot=None，退化成纯网页输出）。
    """
    return (
        bool(BotConfig.TOKEN)
        and _web_real_bot is not None
        and not os.environ.get("XGENT_CLI_NO_TG_MIRROR")
    )


def _cli_relay_enabled() -> bool:
    """回放循环总开关。

    只要 XGENT_CLI_NO_TG_MIRROR 没设就跑：Telegram 和网页两条出口至少有一条
    能收就有意义，而 MirrorBot 对"没有真实 bot"和"outbox 没有订阅者"都是原生
    容错的（分别退化为纯网页输出 / put 落空）。用 Telegram 的有无来决定整个
    循环跑不跑，会让纯 Web 模式的用户在 CLI 里说的话完全到不了网页。
    """
    return not os.environ.get("XGENT_CLI_NO_TG_MIRROR")


async def _web_external_record_watcher() -> None:
    """跨进程回放：把 CLI 进程写入的 bot 操作流原样重放到 Telegram + 网页。

    CLI 与服务端是两个进程、只共享数据库。CLI 里对话核心对 bot 的每一次调用
    都按顺序落进 cli_relay_ops（见 cli_bridge._CliRelay），这里读出来回放到
    MirrorBot 上——MirrorBot 同时打真实 Telegram 和网页 SSE，正是 Telegram↔
    网页之所以天然一致的那套机制。结果就是：CLI 里对话，另外两端看到的东西
    和在 Telegram 里直接对话逐条一致。

    这里**刻意不做任何过滤**。早先的实现是读 global_messages 的行、按消息
    类型白名单重新编成文本再发——那必然丢东西：带停止按钮的占位消息、每轮的
    Agent 状态行、工具/命令返回卡片、流式编辑、消息删除，都不是"一条落库的
    文本"，重编不出来。丢了占位消息还得另造一条假的"生成中"提示去弥补。
    改成回放操作流之后，这些补丁全部删除。

    回放放在服务端而不是 CLI 进程里：服务端持有健康的 PTB 连接池（网页↔TG
    的秒同步走的就是它），而 CLI 进程自己开裸连接连 Telegram，每条消息重新
    TCP+TLS 握手，网络不好时逐条拖到 30 秒超时，就是"CLI→bot 同步极慢甚至
    不同步"的根因。

    轮询间隔比记录同步短：流式回复每秒要编辑好几次，间隔太长会把连续的编辑
    压成一跳一跳的。操作回放完即删，这张表稳态下几乎是空的。
    """
    db = await BotMemoryDB.get_instance()
    cursor_id = await db.seed_relay_cursor()
    idle_since = time.monotonic()
    while True:
        idle_elapsed = time.monotonic() - idle_since
        poll_interval = 0.15 if idle_elapsed < 3.0 else (0.35 if idle_elapsed < 15.0 else 1.0)
        await asyncio.sleep(poll_interval)
        if not _cli_relay_enabled():
            # 关掉同步时游标要跟着走，否则重新打开的瞬间会把积压的操作
            # 一次性全放出来（对着 Telegram 刷屏）。同样按时间划界——只丢
            # 足够旧的，亲手刚写的别误伤。
            with contextlib.suppress(Exception):
                cursor_id = await db.seed_relay_cursor()
            continue
        try:
            ops = await db.fetch_relay_ops(cursor_id)
        except Exception:
            logger.debug("CLI 中继轮询失败", exc_info=True)
            continue
        if not ops:
            continue
        idle_since = time.monotonic()
        for item in ops:
            cursor_id = max(cursor_id, int(item.get('id') or 0))
            payload = item.get('payload')
            if not isinstance(payload, dict):
                continue
            session_id = str(item.get('session_id') or '')
            chat_id = int(item.get('chat_id') or BotConfig.AUTHORIZED_USER_ID)
            try:
                mirror = _relay_mirror_for(session_id, chat_id)
                await _replay_relay_op(mirror, str(item.get('op') or ''), payload)
            except Exception:
                # 单个操作失败不能中断整条流：后面还有这轮对话的其余部分，
                # 与 MirrorBot._tg_call "TG 失败只记日志" 的取舍一致。
                logger.warning("CLI 中继操作回放失败: %s", item.get('op'), exc_info=True)
        with contextlib.suppress(Exception):
            await db.purge_relay_ops(cursor_id)


def set_telegram_channel(bot: Optional[Any]) -> None:
    """登记（或清空）真实 PTB bot 引用——Telegram 通道的唯一开关点。

    只由 runtime.telegram_supervisor 在长轮询真的起来之后调用。**刻意不再从
    app.bot 顺手取**：Application 一建好 app.bot 就存在了，但那时 get_me() 还
    没成功，网络可能整个不通。此时把它登记进来会让
    _web_external_tg_mirror_enabled() 立刻变成 True，于是每一条 CLI 中继操作、
    每一次 trigger 投递都会去打一个注定超时的 HTTP 请求——TG 断连时网页反而
    被拖慢。用"通道已就绪"而不是"对象已存在"作为判据。

    就绪之后不因偶发失败清空：那属于"暂时打不通"，由 MirrorBot 的超时+熔断
    处理；清空会让上层误判成"这台机器没配 Telegram"。
    """
    global _web_real_bot
    _web_real_bot = bot


def _notify_owner_soon(text: str) -> None:
    """尽力给主人发一条 Telegram 通知，但绝不阻塞调用方。

    原先这些通知是 `await app.bot.send_message(...)` 包在 suppress 里——看着
    无害，实际上 TG 不通时每条要卡满一个 read_timeout（30s）才抛，而调用点正在
    启动流程中间。改成通道就绪才发、且丢进后台任务。
    """
    if _web_real_bot is None:
        return
    async def _send() -> None:
        with contextlib.suppress(Exception):
            await _web_real_bot.send_message(
                chat_id=BotConfig.AUTHORIZED_USER_ID, text=text,
            )
    with contextlib.suppress(RuntimeError):
        asyncio.get_running_loop().create_task(_send())


async def start_external_sync_watcher(outbox: Any = None, app: Any = None) -> None:
    """启动/接线跨端回放器（CLI 的 bot 操作流 → Telegram + 网页）。

    与 Web 服务开关**解耦**：Web 关着时网页帧没有订阅者（put 落空，无害），
    但 CLI→Telegram 同步仍然要工作，所以它跟随进程生命周期而不是 Web
    服务生命周期——此前它挂在 start_web_chat_if_enabled 里，Web 一关 CLI 的
    跨端同步就整个停摆。（这也是中继走数据库而不是走 Web 服务 HTTP 接口的
    原因：走 HTTP 会让关掉 Web 的用户直接失去 CLI→Telegram 同步。）
    outbox 给了就记住（Web 服务启动后把自己的 outbox 接进来）。

    ``app`` 参数保留只为兼容历史调用点，**不再**从它身上取 bot 引用：
    Telegram 通道由 set_telegram_channel 在真正就绪时单独登记。
    """
    global _web_external_watch_task, _web_external_outbox
    if outbox is not None:
        _web_external_outbox = outbox
    if _web_external_watch_task is None or _web_external_watch_task.done():
        _web_external_watch_task = asyncio.create_task(_web_external_record_watcher())


async def stop_external_sync_watcher() -> None:
    """停机时取消并等待跨端回放任务退出，避免关库后后台轮询重开 aiosqlite 线程阻塞进程退出。"""
    global _web_external_watch_task
    task, _web_external_watch_task = _web_external_watch_task, None
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


