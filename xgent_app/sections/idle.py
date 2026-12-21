# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

from xgent_app.web_bridge import _without_reverse_mirror

async def check_and_send_idle_message(context: ContextTypes.DEFAULT_TYPE):
    if get_conversations().busy():
        return
    try:
        from xgent_app.interaction import interaction
        selector = 'telegram' if globals().get('_web_real_bot') is not None else 'shared'
        if selector == 'telegram' and (await get_conversations().state()).get('telegram_conversation_id') is None:
            return
        with interaction('idle', 'notification'):
            async with conversation_operation(execution=True, fresh=True, selector=selector):
                await _check_and_send_idle_message(context)
    except ConversationError:
        return


async def _check_and_send_idle_message(context: ContextTypes.DEFAULT_TYPE):
    """检查是否需要发送提醒消息"""
    try:
        await UserDataManager.init()

        db = await BotMemoryDB.get_instance()
        
        idle_interval = normalize_idle_message_interval(
            UserDataManager.get('idle_message_interval', DEFAULT_IDLE_MESSAGE_INTERVAL)
        )
        if idle_interval <= 0:
            return

        # 获取用户最后发消息的时间
        last_time = await db.get_last_user_message_time()
        if not last_time:
            return
        
        # 检查是否超过配置的空闲提醒间隔
        hours_passed = (time.time() - last_time) / 3600
        if time.time() - last_time < idle_interval:
            return
        
        # 同一个间隔内最多发一次
        last_idle_notice_time = await db.get_config('last_idle_notice_time', 0)
        if time.time() - last_idle_notice_time < idle_interval:
            return
        
        # 获取Provider
        prov_name, prov_data = get_current_provider()
        if not prov_data:
            return
        
        model = UserDataManager.get('default_model')
        if not model:
            return
        if prov_name is None:
            logger.warning("空闲提醒跳过：当前 provider 名称为空")
            return

        # 获取全局对话记忆
        global_depth = max(1, int(UserDataManager.get('global_depth', 30)))
        global_history = await db.get_conversation_messages(global_depth)
        generated_reply = make_generated_reply_persistence(
            db, None, BotConfig.AUTHORIZED_USER_ID, await db.get_attachment_generation(),
            prov_name, model, record_prefix="[空闲提醒] ",
        )
        idle_prompt = (
            build_conversation_system_prompt(False, notification_only=True) +
            format_prompt_template('idle_message_prompt', hours_passed=int(hours_passed))
        )

        # 生成提醒消息。必须有硬上限：AI 回复超时设为“不限”时底层 HTTP 也不会
        # 超时，提供商静默挂起会让这个后台任务永远卡住，之后的空闲提醒全部停摆。
        async def generate_idle_reply():
            response, error = await ModelClient.think_and_reply(
                prov_name, get_next_api_key(prov_name, prov_data['api_key']), prov_data['base_url'],
                model, idle_prompt, global_history,
                api_format=prov_data.get('api_format', 'openai'),
                conversation_context=True,
            )
            media_artifacts = []
            if response and not error and (getattr(response, 'media', None) or 'data:image/' in response.lower()):
                response, media_artifacts = await generated_reply.prepare(response)
            return response, error, media_artifacts

        try:
            response, error, media_artifacts = await asyncio.wait_for(
                generate_idle_reply(),
                timeout=IDLE_MESSAGE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"空闲提醒生成超时（>{int(IDLE_MESSAGE_TIMEOUT_SECONDS)}s）: "
                f"provider={prov_name}, model={model}"
            )
            return
        except AttachmentContextError as exc:
            failure = await GlobalRecorder.record_error(exc, BotConfig.AUTHORIZED_USER_ID, source='idle',
                                                       detail='空闲提醒失败：' + format_provider_exception(exc))
            await context.bot.send_message(chat_id=BotConfig.AUTHORIZED_USER_ID, text=failure)
            await db.set_config('last_idle_notice_time', time.time())
            return

        response_text = (response or "").strip()
        if not response_text:
            logger.warning(
                f"空闲提醒生成空内容: provider={prov_name}, model={model}, "
                f"error={redact_sensitive_text(error or '')}"
            )
            return
        
        if response_text:
            # 发送给用户
            idle_message = f"系统提醒\n\n{response_text}"
            idle_chunks = split_text_for_telegram(idle_message)
            with media_presentation_scope(build_media_presentation(idle_message, media_artifacts)):
                for idle_chunk in idle_chunks:
                    await context.bot.send_message(
                        chat_id=BotConfig.AUTHORIZED_USER_ID,
                        text=idle_chunk
                    )
            if media_artifacts:
                await send_generated_media_artifacts(
                    context, BotConfig.AUTHORIZED_USER_ID, media_artifacts,
                    caption=idle_message,
                )
            
            # 记录发送时间
            await db.set_config('last_idle_notice_time', time.time())
            
            # 记录到全局消息
            if not generated_reply.recorded:
                row_id = await GlobalRecorder.record_ai_reply(
                    f"[空闲提醒] {response_text}", provider=prov_name, model=model,
                )
                await publish_saved_reply(context, row_id, generated_reply)
            
            logger.info("已发送提醒消息给用户")
    
    except Exception as e:
        logger.error(f"发送提醒消息失败: {e}")


# --- ☆ Web Chat 运行时接线 ☆ ---
# 放在这里是因为要同时用到 messages.py 的 process_conversation（更早加载）
# 和被 lifecycle.py 调用（更晚加载）。

_web_chat_server: Optional[Any] = None
# 跨端同步观察者任务（CLI→Web 实时帧 + CLI→TG 镜像），随 bot 启停、
# 不随 Web 服务启停（见 start_external_sync_watcher）。
_web_external_watch_task: Optional[asyncio.Task] = None
# 观察者当前推送的 outbox。Web 服务开着时是它的 outbox（帧直达网页），
# 没开时是一个无订阅者的独立 outbox（put 落空，等 Web 启动后换接）。
_web_external_outbox: Any = WebOutbox()
# 真实 PTB bot 引用。网页发起对话时，MirrorBot 用它把消息同时投递到 Telegram。
_web_real_bot: Optional[Any] = None
_web_application: Optional[Any] = None
# 本进程是否**托管** Web 服务器。只有服务进程（runtime._start_web_component）会
# 置位；CLI（xgent）和 tools/xgent_config.py 是另外的进程，它们不该去起停监听。
#
# 不置位的后果实测过：CLI 里改一次 Web 密码，messages.py 会调
# restart_web_chat(None)，stop_web_chat 因为本进程 _web_chat_server 是 None 而空转
# （服务器在服务进程里，停不掉），紧接着 start 去 bind 服务进程占着的端口，
# 拿一个 [Errno 98] Address already in use，被 logger.error 吞掉。用户那边表现为
# "密码怎么改都不生效"，日志里一行提示都不给他。
_web_managed_here: bool = False

# 配置对账任务。见 _web_config_reconciler。
_web_config_watch_task: Optional[asyncio.Task] = None

def get_web_outbox() -> Optional[Any]:
    """返回当前网页 SSE 队列；Web 未运行时返回 None。

    Telegram 侧对话用它把消息镜像到网页（TG -> Web 方向）。
    """
    if _web_chat_server is None:
        return None
    return _web_chat_server.outbox


def get_web_real_bot() -> Optional[Any]:
    """返回真实 PTB bot 引用，供 TG 侧构建 MirrorBot 镜像到网页。"""
    return _web_real_bot


def telegram_entry(handler):
    """Bind native input before persistence; presentation works even without Web."""
    @wraps(handler)
    async def wrapped(update, context):
        if not await authorize_before_conversation(update, context):
            return
        from xgent_app.interaction import interaction
        from xgent_app.web_bridge import install_tg_to_web_mirror
        restore = install_tg_to_web_mirror(context.bot, get_web_outbox() or globals().get('_web_external_outbox'))
        try:
            with interaction('telegram', 'management'), bind_conversation(None), contextlib.ExitStack() as input_guards:
                await UserDataManager.init()
                manager = get_conversations()
                topics = manager.topics
                message = getattr(update,'effective_message',None) or getattr(update,'message',None) or getattr(getattr(update,'callback_query',None),'message',None)
                if topics is not None and topics.enabled and update.effective_chat.id==topics.chat_id:
                    from xgent_app.telegram_topics import bind_input_route
                    thread_id = getattr(message,'message_thread_id',None)
                    input_guards.enter_context(bind_input_route(topics.bot_id,topics.chat_id,thread_id))
                    if thread_id:
                        try:
                            service_event=any(getattr(message,name,None) is not None for name in (
                                'forum_topic_created','forum_topic_edited','forum_topic_closed','forum_topic_reopened'))
                            mapped=next((row for row in await topics.rows() if row['thread_id']==int(thread_id)),None)
                            if service_event and mapped:
                                db=await BotMemoryDB.get_instance()
                                if await db.get_session(mapped['conversation_id']):
                                    await topics.incoming_event(mapped['conversation_id'],int(thread_id),message)
                                return
                            created=getattr(message,'forum_topic_created',None)
                            cid=await topics.admit(int(thread_id),getattr(created,'name',None))
                            db=await BotMemoryDB.get_instance()
                            await db.manage_conversation('switch',cid,selector='telegram')
                            if any(getattr(message,name,None) is not None for name in (
                                    'forum_topic_created','forum_topic_edited','forum_topic_closed','forum_topic_reopened')):
                                await topics.incoming_event(cid,int(thread_id),message)
                                return
                        except ConversationError as exc:
                            if getattr(update,'callback_query',None):await update.callback_query.answer(str(exc),show_alert=True)
                            else:await context.bot.send_message(chat_id=topics.chat_id,text=str(exc),message_thread_id=thread_id)
                            return
                state = await manager.state()
                query = getattr(update, 'callback_query', None)
                text = str(getattr(getattr(update, 'message', None), 'text', '') or '')
                pending_new = state.get('telegram_new_conversation') or {}
                if (query is None and state.get('telegram_conversation_id') is None and pending_new.get('token') and not pending_new.get('conversation_id')
                        and not text.startswith('/') and (text.strip() or any(getattr(message, key, None) for key in
                        ('document', 'photo', 'video', 'audio', 'voice', 'animation', 'sticker', 'video_note')))):
                    await (await BotMemoryDB.get_instance()).materialize_bot_new_conversation(pending_new['token'])
                    state = await manager.state()
                action = str(getattr(query, 'data', '') or '')
                if action.startswith('q:'):
                    from xgent_app.ui_history import telegram_shell_ui
                    with telegram_shell_ui(True):
                        return await handle_queue_callback(update, context, action)
                for _ in range(8):
                    resolved = CallbackDataStore._store.get(action, action)
                    if resolved == action:
                        break
                    action = resolved
                if action.startswith('act_stop_generation'):
                    from xgent_app.stop_targets import active_target
                    target = action.split(':', 2)
                    run_id = target[1] if len(target)>1 else ''
                    ref = target[2] if len(target)>2 else None
                    accepted = await manager.request_stop(run_id, reason='stop_button') if run_id and (
                        ref is None or active_target(run_id,ref)) else False
                    await query.answer('已收到停止请求' if accepted else '该回合已结束，停止按钮已失效。')
                    return
                chooser = action.startswith('tn:')
                if chooser:
                    _, nonce, action = action.split(':', 2)
                    if state.get('telegram_conversation_id') is not None or nonce != globals().get('_telegram_unselected_nonce'):
                        await query.answer('这个菜单已失效，请重新打开 /chats。', show_alert=True, cache_time=0)
                        return
                if state.get('telegram_conversation_id') is None:
                    command = text.split(maxsplit=1)[0].split('@')[0].lower() if text else ''
                    if command in {'/topics','/topic_bind'}:
                        from xgent_app.ui_history import telegram_shell_ui
                        with telegram_shell_ui(True):
                            await (cmd_topics if command=='/topics' else cmd_topic_bind)(update,context)
                        return
                    if query is not None:
                        if not chooser:
                            await query.answer('这个按钮属于旧会话，请重新打开 /chats 选择对话。', show_alert=True, cache_time=0)
                            return
                        await query.answer()
                        if action == 'conv_home':
                            await show_unselected_telegram_home(update, context)
                        else:
                            await handle_conversation_action(update, context, action)
                        return
                    if command == '/new':
                        parts = text.split(maxsplit=1)
                        await manager.manage('create', name=parts[1].strip() if len(parts) > 1 else None)
                    await show_conversation_menu(update, context,
                        notice='' if (await manager.state()).get('telegram_conversation_id') else
                               '请先选择或新建 Bot 对话；未提交的内容不会自动重发。')
                    return
                async with conversation_operation(selector='telegram', fresh=True):
                    expired = UserDataManager.bind_ui_state()
                    if expired and query is None and not text.startswith('/'):
                        await context.bot.send_message(chat_id=update.effective_chat.id,
                            text='之前的录入已因上下文变化取消；本次内容未提交，请重新操作。')
                        return
                    purpose = ('management' if query is not None or text.startswith('/') or
                               UserDataManager.get('state') != BotState.IDLE else 'chat')
                    scope = current_scope()
                    from dataclasses import replace
                    with interaction('telegram', purpose), bind_conversation(replace(scope, purpose=purpose)):
                        if (purpose=='chat' and UserDataManager.get('telegram_reactions',False)
                                and getattr(message,'message_id',None)):
                            from telegram import ReactionTypeEmoji
                            with contextlib.suppress(Exception):
                                await context.bot.set_message_reaction(chat_id=update.effective_chat.id,
                                    message_id=message.message_id,reaction=[ReactionTypeEmoji('👀')])
                        return await handler(update, context)
        finally:
            restore()
    return wrapped


def mirror_to_web(handler, *, telegram_only: bool = False):
    """装饰器：让 TG 端命令/按钮 handler 的输出同步镜像到 web。

    process_conversation 内部已装 install_tg_to_web_mirror，但命令和按钮回调不走
    process_conversation，所以 web 端看不到 TG 端的菜单切换/按钮变化。本装饰器在
    handler 入口装镜像，finally restore，让 handler 里的
    send_message / edit_text / edit_reply_markup 等也推网页 SSE 帧。

    当 ``telegram_only=True`` 且调用来自原生 Telegram（``identity()[0] == 'telegram'``）时，
    输出保留在 Telegram 本端显示与编辑，不再写入对话 ``ui_messages`` 或推送到网页聊天区。

    Web 未运行时仍保存菜单状态，之后开启网页可恢复。重入安全由镜像计数保证。
    """
    @conversation_entry(guard=authorize_before_conversation)
    async def wrapped(update, context):
        from xgent_app.web_bridge import install_tg_to_web_mirror
        from xgent_app.interaction import identity
        from xgent_app.ui_history import telegram_shell_ui
        outbox = get_web_outbox() or _web_external_outbox
        real_bot = get_web_real_bot() or context.bot
        restore = install_tg_to_web_mirror(real_bot, outbox)
        try:
            if str(getattr(getattr(update, 'callback_query', None), 'data', '') or '').startswith('act_stop_generation'):
                return await handler(update, context)
            authorized = getattr(getattr(update, 'effective_user', None), 'id', None) == BotConfig.AUTHORIZED_USER_ID
            from xgent_app.telegram_presentation import telegram_label
            with telegram_label('menu'), telegram_shell_ui(telegram_only and identity()[0] == 'telegram'):
                async with ui_operation(capture_text=authorized):
                    return await handler(update, context)
        finally:
            restore()
    wrapped.__name__ = getattr(handler, "__name__", "wrapped")
    return wrapped


async def _web_request_stop(run_id=None, conversation_id=None):
    return await get_conversations().request_stop(run_id, conversation_id, reason='web_stop')


def _web_is_busy() -> bool:
    return _conversation_processing_lock.locked() or get_conversations().busy()


async def start_web_chat_if_enabled(app: Optional[Any] = None, *,
                                    force: bool = False) -> Optional[str]:
    """按开关启动 Web 服务。失败只记日志，绝不影响任何其他组件。

    ``app`` 只用来记 ``_web_application``（网页里改密码/端口时状态处理器要取
    ``context.application``）。**不**从它身上取 bot 引用——Telegram 通道由
    ``set_telegram_channel`` 在真正就绪时登记，见那里的说明。所以本函数在
    Telegram 完全不通时也能正常跑完。

    ``force=True`` 时跳过 ``web_enabled`` 开关检查。**只**给"库里从没写过这个
    开关"的迁移路径用（见 runtime._start_web_component）——以前这里是"没有
    BOT_TOKEN 就一律强制启动"，于是用户显式关掉 Web 之后一重启就被无声打开。

    返回 ``None`` 表示起来了、或按开关本就不该起；返回字符串表示**想起却没起
    成**的原因，调用方可以直接把它显示给用户。以前这条路径全静音：网页/CLI 里
    改完配置看不到任何反馈，日志里那行 error 只有翻日志的人才看得见。
    """
    global _web_chat_server, _web_application
    if _web_chat_server is not None:
        return None
    # 跨端同步观察者无论 Web 开不开都要跑（它还承担 CLI→TG 镜像），先启动；
    # Web 开着时下面再把新服务器的 outbox 接给它。
    await start_external_sync_watcher()
    web_on = normalize_bool(UserDataManager.get('web_enabled', False), False)
    term_on = normalize_bool(UserDataManager.get('terminal_enabled', False), False)
    if not force and not (web_on or term_on):
        return None

    # 记下 application：网页触发配置状态（设密码/端口需 restart_web_chat）时，
    # 状态处理器会取 context.application，mirror context 默认没有该属性。
    _web_application = app

    password_hash = await read_web_password_hash(fresh=True)
    if not password_hash:
        logger.warning("Web Chat 已开启但未设置密码，跳过启动")
        _notify_owner_soon(
            "⚠️ Web/终端服务已开启但没有设置密码，未启动。请在 /start → 🌐 Web 里设置密码。"
        )
        return "没有设置访问密码，Web 服务不会启动"

    config = WebChatConfig(
        host=DEFAULT_WEB_HOST,
        port=normalize_web_port(UserDataManager.get('web_port', DEFAULT_WEB_PORT)),
        password_hash=password_hash,
        bot_token=BotConfig.TOKEN,
        authorized_user_id=BotConfig.AUTHORIZED_USER_ID,
        session_secret=await web_auth.load_session_secret(await BotMemoryDB.get_instance()),
        loop=asyncio.get_running_loop(),
        submit_message=_web_submit_message,
        accept_text=_web_accept_text,
        queue_api=queue_api,
        submit_callback=_web_submit_callback,
        submit_ui_callback=_web_submit_ui_callback,
        submit_command=_web_submit_command,
        submit_upload=_web_submit_upload,
        submit_file_batch=_web_submit_file_batch,
        file_transfer_directory=os.path.join(ArtifactManager.ROOT_DIR, 'file_transfers'),
        read_history=_web_read_history,
        read_conversations=get_conversations().state,
        read_history_message=_web_read_history_message,
        read_settings=_web_read_settings,
        read_settings_revision=_web_read_settings_revision,
        read_branding=_web_read_branding,
        write_setting=_web_write_setting,
        # 分通道健康详情。同步回调（runtime.runtime_health 不 await 任何东西）：
        # 这个接口最需要被用到的时刻，正是事件循环或某个通道出问题的时刻。
        read_health=runtime_health,
        request_stop=_web_request_stop,
        is_busy=_web_is_busy,
        is_terminal_enabled=lambda: normalize_bool(UserDataManager.get('terminal_enabled', False), False),
        # /api/media/resolve 的白名单根：本应用自己的数据目录。xgent_storage
        # 覆盖 uploads/generated_media/exports；workspace 是 Agent 的默认
        # 工作目录（sendfile/file 协议产出的文件大多在这里）。除此之外的
        # 服务器路径一律不给换 token——那等于开放任意文件读取。
        media_allowed_roots=[
            ArtifactManager.ROOT_DIR,
            os.path.join(AgentExecutor.WORK_DIR, 'workspace'),
        ],
        # 纯 Web 模式（force=True）下 Web 服务本身就是唯一入口，不受
        # web_enabled 开关影响，始终视为已开启。
        # force=True 是"无视开关强行起"，那时把 is_web_enabled 也接成常真——
        # 否则监听起来了、每个请求又被 _require_web_enabled 403 掉，等于起了一个
        # 没用的服务。正常路径不再走 force，见 runtime._start_web_component。
        is_web_enabled=(
            (lambda: True) if force
            else (lambda: normalize_bool(UserDataManager.get('web_enabled', False), False))
        ),
    )
    from xgent_app.workbench import Workbench
    config.workbench = Workbench(globals()).handle
    from xgent_app.web_two_factor import WebTwoFactor
    config.security_api = WebTwoFactor(lambda: BotMemoryDB.get_instance()).handle
    from xgent_app.web_access import WebAccess
    access=WebAccess(lambda:BotMemoryDB.get_instance(),notify_web_access_incident)
    await access.initialize()
    globals()['_web_access_control']=access
    config.access_api=access.handle
    server = WebChatServer(config)
    try:
        await asyncio.to_thread(server.start)
    except Exception as e:
        logger.error(f"Web Chat 启动失败: {e}")
        _notify_owner_soon(f"⚠️ Web Chat 启动失败：{safe_text(str(e)[:200])}")
        return f"启动失败：{str(e)[:200]}"
    _web_chat_server = server
    # 跨端同步观察者已在函数开头启动，这里把新服务器的 outbox 接给它：
    # 此后 CLI 写库的实时帧直达当前在线的网页订阅者。
    await start_external_sync_watcher(server.outbox)
    return None


async def stop_web_chat() -> None:
    global _web_chat_server, _web_external_outbox
    if _web_chat_server is None:
        return
    server, _web_chat_server = _web_chat_server, None
    with contextlib.suppress(Exception):
        await asyncio.to_thread(server.stop)
    # 观察者**不**随 Web 服务停止：CLI→Telegram 镜像与 Web 开关无关。
    # 只把 outbox 换回无订阅者的独立实例——旧 outbox 已 close，继续用它
    # 会让后续帧全部落空；等下次 Web 启动再接新的。
    _web_external_outbox = WebOutbox()


async def restart_web_chat(app: Optional[Any] = None, *,
                           force: bool = False) -> Optional[str]:
    """改端口后重启，让新配置立即生效。返回值同 start_web_chat_if_enabled。

    以前 ``force`` 省略时按 ``app is None`` 推断，意思是"没有 PTB Application 就
    当纯 Web 模式，强制起服务"。但 ``app is None`` 同样成立于 **CLI 进程**（见
    cli_bridge.CliContext.application），于是在 CLI 里改一次密码就会让 CLI 自己去
    抢服务进程占着的端口。判据换成显式传参，不再猜。
    """
    await stop_web_chat()
    return await start_web_chat_if_enabled(app, force=force)


def is_web_chat_running() -> bool:
    return _web_chat_server is not None and _web_chat_server.running


def set_web_managed_here(managed: bool = True) -> None:
    """标记"本进程托管 Web 服务器"。只由服务进程的组件启动流程调用。"""
    global _web_managed_here
    _web_managed_here = managed


def web_managed_here() -> bool:
    """本进程是不是那个持有监听 socket 的进程。

    CLI（xgent）里改 Web 配置时用它决定是"自己起停服务器"还是"只写库，交给
    服务进程去对账"。CLI 自己起停的后果见 _web_managed_here 的注释。
    """
    return _web_managed_here


def web_service_reachable(port: Optional[int] = None) -> bool:
    """Web 端口上有没有人在听——跨进程的、可信的那个答案。

    is_web_chat_running() 只知道**本进程**有没有服务器对象，在 CLI 里永远是
    False。拿它当"Web 在不在跑"显示给用户，cli+web 部署下就固定显示"🟡 已开启
    但未运行"，而网页明明好得很。跨进程的事实只能问端口。

    用连接而不是 ss/netstat：Android（含 Termux）不给普通应用读 /proc/net/tcp，
    那两个工具在那儿答不上话，理由同 tools/xgent_config.py 的 _probe_port。
    超时 0.3s——127.0.0.1 上连不上是立刻 ECONNREFUSED，慢就是别的问题。
    """
    if _web_managed_here:
        return is_web_chat_running()
    if port is None:
        port = normalize_web_port(UserDataManager.get('web_port', DEFAULT_WEB_PORT))
    probe_host = "127.0.0.1" if DEFAULT_WEB_HOST in {"0.0.0.0", "::"} else DEFAULT_WEB_HOST
    try:
        with socket.create_connection((probe_host, int(port)), timeout=0.3):
            return True
    except OSError:
        return False


# 配置对账间隔。用户在 CLI/install.sh 里按下开关之后最多等这么久看到效果。
_WEB_CONFIG_POLL_SECONDS = 3.0


async def reconcile_web_config_once() -> None:
    """把库里的 Web 配置对到本进程的运行状态上。

    这里存在的理由：Web 配置有三个写入方（服务进程自己、xgent CLI、install.sh），
    但每个进程读到的都是**自己启动时**那份快照——UserDataManager._data 和
    BotMemoryDB._config_cache 都是进程内的。于是"在 CLI 里把密码改了、网页登录
    还是报认证失败"，而 CLI 那边看着一切正常（哈希确实写进库了）。以前 CLI 试图
    自己 restart_web_chat 来解决，结果是去抢服务进程占着的端口、拿一个
    EADDRINUSE、被日志吞掉。

    只在托管 Web 的进程里跑（由 runtime 拉起），所以不会有两个进程抢端口。
    """
    db = await BotMemoryDB.get_instance()
    web_on = normalize_bool(await db.get_config_fresh('web_enabled', False), False)
    term_on = normalize_bool(await db.get_config_fresh('terminal_enabled', False), False)
    port = normalize_web_port(await db.get_config_fresh('web_port', DEFAULT_WEB_PORT))
    password_hash = await read_web_password_hash(fresh=True)

    # 1) 先对齐内存快照。菜单文案、/api/health、传给 WebChatServer 的
    #    is_web_enabled / is_terminal_enabled 回调读的都是它——单这一步就修好了
    #    "别的进程改完，这边还在报旧值"。
    UserDataManager.set('web_enabled', web_on)
    UserDataManager.set('terminal_enabled', term_on)
    UserDataManager.set('web_port', port)
    UserDataManager.set('_web_has_password', bool(password_hash))

    state = component_state("web")
    should_run = bool((web_on or term_on) and password_hash)

    # 2) 该开没开 / 该停还在跑。
    if should_run and not is_web_chat_running():
        error = await start_web_chat_if_enabled(_web_application)
        if error:
            state.set(COMPONENT_DOWN, error=error)
        else:
            state.set(COMPONENT_UP, host=DEFAULT_WEB_HOST, port=port)
        return
    if not should_run:
        if is_web_chat_running():
            await stop_web_chat()
            logger.info("Web 服务已按配置关闭（web_enabled=%s terminal_enabled=%s）",
                        web_on, term_on)
        state.set(COMPONENT_DISABLED, reason="未开启或未设置访问密码")
        return

    # 3) 端口或密码变化都重启 Web，清理旧 SSE 和终端。普通重启沿用签名，
    #    密码哈希参与签名派生，所以改密仍撤销旧 Cookie。
    server = _web_chat_server
    if server is None:
        return
    password_changed = str(getattr(server.config, 'password_hash', '') or '') != password_hash
    if int(getattr(server.config, 'port', port) or port) != int(port) or password_changed:
        logger.info("Web 端口或访问密码已变更，重启 Web 并撤销已有登录与终端会话")
        error = await restart_web_chat(_web_application)
        if error:
            state.set(COMPONENT_DOWN, error=error)
        else:
            state.set(COMPONENT_UP, host=DEFAULT_WEB_HOST, port=port)
        return


async def apply_web_config_change(app: Optional[Any] = None) -> str:
    """刚把 Web 配置写进库之后调它。返回一句给用户看的说明（不需要说就是空串）。

    托管 Web 的进程立刻对账一次：该起就起、该停就停、端口或密码变化时重启 Web，撤销旧会话。
    非托管进程（xgent CLI）什么都不做——服务进程的对账任务几秒内会做同样的事，而
    CLI 自己动手只会去抢服务进程占着的端口。
    """
    global _web_application
    if not web_managed_here():
        return "已保存。后台服务几秒内自动生效，不用重启。"
    if app is not None:
        _web_application = app
    await reconcile_web_config_once()
    return ""


async def _web_config_reconciler() -> None:
    while True:
        await asyncio.sleep(_WEB_CONFIG_POLL_SECONDS)
        try:
            await reconcile_web_config_once()
            db = await BotMemoryDB.get_instance()
            mode = normalize_mode(await db.get_config_fresh('presentation_mode', 'folded'))
            if mode != UserDataManager.get('presentation_mode', 'folded'):
                UserDataManager.set('presentation_mode', mode)
                server = globals().get('_web_chat_server')
                outbox = getattr(server, 'outbox', None) or globals().get('_web_external_outbox')
                if outbox is not None:
                    outbox.put({'type': 'presentation_changed', 'presentation_mode': mode})
        except Exception:
            # 单轮失败不能带走这个任务：下一轮照旧。取舍同
            # _web_external_record_watcher 的轮询。
            logger.debug("Web 配置对账失败", exc_info=True)


async def start_web_config_reconciler() -> None:
    global _web_config_watch_task
    if _web_config_watch_task is None or _web_config_watch_task.done():
        _web_config_watch_task = asyncio.create_task(
            _web_config_reconciler(), name="xgent-web-config-reconciler")


async def stop_web_config_reconciler() -> None:
    global _web_config_watch_task
    task, _web_config_watch_task = _web_config_watch_task, None
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task

