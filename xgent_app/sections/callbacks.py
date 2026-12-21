# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

# --- ☆ 点击来源 ☆ ---
# 三个入口（Telegram / 网页 / CLI）共用同一套回调 handler。绝大多数按钮不关心自己
# 是从哪儿被点的，但"关掉 Web / 清掉密码"这类会切断入口的操作必须关心：在网页里点
# 等于当场把自己锁在外面，在 CLI 里点则完全安全——人就在这台机器的 shell 前，随时
# 能开回来。
CLICK_ORIGIN_TELEGRAM = "telegram"
CLICK_ORIGIN_WEB = "web"
CLICK_ORIGIN_CLI = "cli"

# 拦下来之后要告诉用户去哪儿关，别只说"不能"。
WEB_LOCKOUT_HINT = (
    "网页是这台机器当前唯一的远程入口，在网页里关掉就只能回服务器上开回来。"
    "要关请在服务器上运行 xgent → /web，或 ./install.sh → 1 → 2。"
)


def click_origin(update: Any) -> str:
    """这次点击来自哪个入口。

    标记由各自的桥挂在 update / callback_query 上（cli_bridge、web_bridge）；
    没有标记的就是真正的 Telegram 更新。
    """
    query = getattr(update, "callback_query", None)
    return str(
        getattr(query, "xgent_origin", "")
        or getattr(update, "xgent_origin", "")
        or CLICK_ORIGIN_TELEGRAM
    )


def _would_lock_out_caller(update: Any) -> bool:
    """关掉之后，点这一下的人自己还有路进来吗？

    只有"从网页点、且没有 Telegram 兜底"这一种组合会失联。以前的判据是
    ``BotConfig.WEB_ONLY``（即"没有 BOT_TOKEN"）一个布尔，它看不见 CLI——于是
    cli+web 部署的用户在 xgent 里点关闭，只拿到一句"这是你唯一的入口"，而他明明
    正坐在那台机器的终端前。
    """
    return bool(BotConfig.WEB_ONLY) and click_origin(update) == CLICK_ORIGIN_WEB


async def _sync_web_switches(query: Any, app: Any = None) -> None:
    """开关写库之后，让监听状态跟上，并在需要时给用户一句说明。

    真正的活儿交给 idle.apply_web_config_change：托管进程立刻对账一次，CLI 只写库
    （由服务进程的对账任务几秒内跟上）。CLI 自己去起停的后果是抢服务进程的端口拿
    EADDRINUSE，而且失败是静音的，见 idle._web_managed_here。
    """
    note = await apply_web_config_change(app)
    if note:
        await query.answer(note)


@without_ui_history
async def _dispatch_ask_callback(update: Any, context: Any, data: str) -> None:
    parts=data.split(':')
    pending=PENDING_ASKS.get(parts[1] if len(parts)>1 else '')
    if pending is not None and parts[0] not in {'askd','askx'}:
        async with pending.lock:
            if pending.status!='pending' or pending.generation!=current_scope().generation:
                await update.callback_query.answer('表单已提交或失效，请刷新。',show_alert=True)
                return
            return await _dispatch_ask_callback_inner(update,context,data)
    return await _dispatch_ask_callback_inner(update,context,data)


async def _dispatch_ask_callback_inner(update: Any, context: Any, data: str) -> None:
    """处理 ask 协议表单的按钮：选项切换 / 自定义或密钥录入 / 提交 / 取消。

    三端共用：Telegram 真按钮、网页可点按钮、CLI 数字菜单点进来的 data 一致。
    草稿状态存在 PENDING_ASKS（进程内），提交前的切换只改草稿并原地重画键盘，
    提交/取消才调 resume_from_ask / cancel_ask 恢复 Agent 循环。
    """
    query = update.callback_query
    parts = data.split(":")
    action = parts[0]

    # 提交 / 取消：交给 messages 侧恢复循环，然后撤掉表单键盘。
    if action in ("askd", "askx"):
        ask_id = parts[1] if len(parts) > 1 else ""
        msg = await (resume_from_ask(ask_id) if action == "askd" else cancel_ask(ask_id))
        with contextlib.suppress(Exception):
            await query.answer(msg)
        return

    ask_id = parts[1] if len(parts) > 1 else ""
    pending = PENDING_ASKS.get(ask_id)
    if pending is None:
        with contextlib.suppress(Exception):
            await query.answer("这个表单已失效，请让 AI 重新发起。")
        return

    if pending.conversation_id != current_scope().conversation_id:
        await query.answer('请先切回该表单所属会话。', show_alert=True)
        return

    qid = parts[2] if len(parts) > 2 else ""
    question = pending.form.question(qid)
    if question is None:
        with contextlib.suppress(Exception):
            await query.answer("找不到这个问题。")
        return

    if action == "asks":  # 单选：选中即互斥，清掉旧的自定义
        idx = int(parts[3])
        if question.qtype!='single' or not 0<=idx<len(question.options):
            await query.answer('无效的选项。',show_alert=True)
            return
        entry = pending.ensure_entry(qid)
        entry["selected"] = [idx]
        entry.pop("custom", None)
        with contextlib.suppress(Exception):
            await query.answer("已选择")
    elif action == "askm":  # 多选：切换
        idx = int(parts[3])
        if question.qtype!='multi' or not 0<=idx<len(question.options):
            await query.answer('无效的选项。',show_alert=True)
            return
        entry = pending.ensure_entry(qid)
        sel = set(entry.get("selected") or [])
        sel.discard(idx) if idx in sel else sel.add(idx)
        entry["selected"] = sorted(sel)
        with contextlib.suppress(Exception):
            await query.answer("已切换")
    elif action in ("asko", "askk"):  # 自定义文本 / 密钥：进状态机，等用户下一条消息
        if (action == 'askk' and question.qtype != 'secret') or (action == 'asko' and not question.allows_custom):
            await query.answer('此字段不能这样录入。', show_alert=True)
            return
        from xgent_app.ask_presentation import cleanup_input
        for notices in pending.input_notices.values():
            for actor, mid in notices:
                await cleanup_input(actor, pending.chat_id, [mid])
        pending.input_notices.clear()
        state = BotState.ASK_SECRET_INPUT if action == "askk" else BotState.ASK_FIELD_INPUT
        UserDataManager.set("state", state)
        UserDataManager.set("ask_input_target", {"ask_id": ask_id, "qid": qid})
        hint = "\n🔒 内容只写进环境变量，绝不会发给 AI。" if action == "askk" else ""
        with contextlib.suppress(Exception):
            await query.answer()
        with contextlib.suppress(Exception):
            # 不用 ForceReply：录入靠状态机捕获下一条消息即可（见 messages.py 的
            # ASK_FIELD_INPUT/ASK_SECRET_INPUT 分支），无需强制回复。ForceReply 会在
            # 客户端把「回复某条消息」的草稿粘在输入框上——用户若没回而是点了别的按钮，
            # 这条草稿就一直挂着，每次进聊天都弹，故去掉。
            from xgent_app.ask_presentation import send_ask_input_notice
            notice = await send_ask_input_notice(query.message,
                f"请填写：{question.prompt}{hint}\n（直接发一条消息即可；发 cancel 取消录入）",
                form_id=ask_id, field_id=qid,
            )
            pending.input_notices.setdefault(qid, []).append((context.bot, getattr(notice, 'message_id', None)))
        return  # 不重画键盘，等用户把内容发进来再重画

    # 选项类：原地重画键盘反映最新草稿（Telegram 可靠；其它端草稿已存服务端，提交照样对）。
    pending.revision += 1
    from xgent_app.web_ask import sync_ask
    await sync_ask(globals(), pending)


async def handle_conversation_action(update, context, data):
    """Shared single-card navigation, also usable from an unselected Bot chooser."""
    query = update.callback_query
    manager = get_conversations()
    if data in {'conv_create', 'cmd_new_chat'}:
        await manager.manage('create')
    elif data.startswith('conv_switch:'):
        await manager.manage('switch', data.split(':', 1)[1])
    elif data.startswith('conv_restore:'):
        cid = data.split(':', 1)[1]
        await manager.manage('restore', cid)
        await manager.manage('switch', cid)
    elif data == 'conv_archive':
        await manager.manage('archive', current_scope().conversation_id)
    elif data in {'conv_rename', 'cmd_rename_chat'}:
        scope = current_scope()
        UserDataManager.set('state', BotState.RENAME_CHAT)
        UserDataManager.set('temp_conversation_rename', {'conversation_id': scope.conversation_id,
                            'generation': scope.generation, 'message': query.message})
        await edit_conversation_card(update, context,
            f'🗂 {safe_text(scope.name)} · {scope.conversation_id[:6]}\n请输入新名称（1–80 字），或 cancel 取消。',
            InlineKeyboardMarkup([[InlineKeyboardButton('🔙 返回', callback_data='conv_cancel_rename')]]))
        from xgent_app.ui_history import saved_ui_binding
        UserDataManager.get('temp_conversation_rename')['ui_binding'] = saved_ui_binding()
        return
    elif data == 'conv_cancel_rename':
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('temp_conversation_rename', None)
    elif data.startswith(('conv_delete:', 'conv_reset:')):
        action, cid = data.split(':', 1)
        db = await BotMemoryDB.get_instance()
        info = await db.conversation_delete_info(cid)
        deleting = action == 'conv_delete'
        text = (f"🗂 {safe_text(info['name'])} · {cid[:6]}\n" +
                (f"永久删除该会话、历史和任务记录，并终止 {info['active_tasks']} 个未完成任务？此操作不可恢复。"
                 if deleting else '重置该会话的模型上下文？历史、附件和定时任务仍保留。'))
        await edit_conversation_card(update, context, text, InlineKeyboardMarkup([
            [InlineKeyboardButton('🗑 确认永久删除' if deleting else '🧹 确认重置', callback_data=f"conv_confirm_{'delete' if deleting else 'reset'}:{cid}")],
            [InlineKeyboardButton('🔙 返回', callback_data='conv_list')]]))
        return
    elif data.startswith('conv_confirm_delete:'):
        await delete_conversation(data.split(':', 1)[1])
    elif data.startswith('conv_confirm_reset:'):
        await reset_conversation_context(data.split(':', 1)[1])
    archived, page = data == 'conv_archived', 1
    if data.startswith('conv_page:'):
        _, archived_flag, page_number = data.split(':', 2)
        archived, page = archived_flag == '1', int(page_number)
    await show_conversation_menu(update, context, archived=archived, page=page)
    return


async def _handle_presentation_callback(update, context, data):
    from xgent_app.presentation import metadata_dict, footer_html, usage_details, legacy_operation
    query = update.callback_query
    parts = data.split(':')
    if len(parts) < 2 or not parts[1].isdigit():
        await query.answer('无效的明细入口。', show_alert=True)
        return
    row_id = int(parts[1])
    db = await BotMemoryDB.get_instance()
    row = await db.get_display_message(row_id)
    if row is None:
        await query.answer('这条记录已删除或不属于当前会话。', show_alert=True)
        return
    metadata = metadata_dict(row.get('metadata'))
    presentation = metadata.get('presentation') or {}
    if parts[0] == 'present_output':
        from xgent_app.output_archive import read_output_page, OutputArchiveError
        path = (presentation.get('operation') or legacy_operation(row['content'], metadata) or {}).get('output_path')
        try:
            page = await asyncio.to_thread(read_output_page, path)
            if page['size'] > AgentExecutor.MAX_FILE_SIZE:
                await query.answer('输出超过文件发送限制，请在 Web 或 CLI 分页查看。', show_alert=True)
                return
            await query.answer()
            with open(page['path'], 'rb') as document:
                await context.bot.send_document(chat_id=update.effective_chat.id, document=document, filename=page['filename'])
        except (OutputArchiveError, TypeError, OSError) as exc:
            await query.answer('完整输出不存在或无法读取。', show_alert=True)
        return
    if not presentation.get('usage'):
        await query.answer('上游未提供本轮用量数据。', show_alert=True)
        return
    expanded = len(parts) > 2 and parts[2] == '1'
    base = presentation.get('footer_base_html') or _folded_display_html(row['content'])
    closed = presentation.get('footer_message_html') or base + '\n\n' + footer_html(presentation)
    text = closed + ('\n<pre>' + html.escape(usage_details(presentation)) + '</pre>' if expanded else '')
    if _tg_len(text) > 3900:
        text = '<b>用量详情</b>\n<pre>' + html.escape(usage_details(presentation)) + '</pre>' if expanded else closed
    markup = _presentation_buttons(row_id, expanded=expanded)
    old_markup = getattr(query.message, 'reply_markup', None)
    stop_rows = [buttons for buttons in getattr(old_markup, 'inline_keyboard', ())
                 if any(_is_presentation_stop(button) for button in buttons)]
    if stop_rows:
        markup = InlineKeyboardMarkup([*markup.inline_keyboard, *stop_rows])
    await query.answer()
    with message_presentation({'kind': 'ai_reply', 'telegram_display': {'remove_stop': True}}):
        await safe_edit_text(query.message, text, parse_mode=constants.ParseMode.HTML, reply_markup=markup)



async def _handle_main_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """主菜单、价格/合并表、更多设置、备份、MCP、Skill 列表与运行状态回调。"""
    # --- 主菜单 ---
    if data == "act_main_menu":
        await show_start_card(query.message, edit=True)

    elif data in {"menu_price_table", "add_price_model", "menu_merge_map"} or data.startswith("edit_price_"):
        await handle_price_table_callbacks(update, context)

    elif data in {"menu_more_settings", "menu_more_settings:2"}:
        await query.message.edit_text(
            build_settings_menu_text(),
            reply_markup=get_more_settings_menu(2 if data.endswith(':2') else 1),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith(('menu_backup_', 'backup_export:', 'backup_import:', 'backup_page:', 'backup_status:')):
        from xgent_app.bot_data import handle
        await handle(globals(), context, query, data)

    elif data == "menu_mcp" or data.startswith("mcp_"):
        from xgent_app.mcp_commands import handle_mcp_callback
        await handle_mcp_callback(query, data, globals())

    elif data == "menu_skills":
        await query.message.edit_text(
            build_skills_menu_text(), reply_markup=get_skills_menu(),
            parse_mode=constants.ParseMode.HTML,
        )

    elif data.startswith('set_skill_state:'):
        _, state, safe_key = data.split(':', 2)
        rel_path = safe_key.replace('|', '/')
        await save_skill_state(rel_path, state)
        await GlobalRecorder.record_system_op(
            f'Skill 状态已更新: {rel_path}', {'skill_state': state},
        )
        await query.message.edit_text(
            build_skills_menu_text(), reply_markup=get_skills_menu(),
            parse_mode=constants.ParseMode.HTML,
        )

    elif data.startswith(('toggle_skill:', 'hide_skill:')):
        safe_key = data.split(":", 1)[1]
        rel_path = safe_key.replace("|", "/")
        if rel_path not in list_skill_files():
            await query.message.reply_text('技能文件已不存在，请重新打开技能菜单。')
            return
        hidden_toggle = data.startswith('hide_skill:')
        if not hidden_toggle and rel_path in get_hidden_skills():
            await query.message.reply_text('请先关闭该技能的隐藏开关。')
            return
        key = 'hidden_skills' if hidden_toggle else 'disabled_skills'
        selected = get_hidden_skills() if hidden_toggle else get_disabled_skills()
        if rel_path in selected:
            selected.discard(rel_path)
        else:
            selected.add(rel_path)
        await UserDataManager.save_config(key, sorted(selected))
        await GlobalRecorder.record_system_op(
            f'Skill 设置已更新: {rel_path}', {key: sorted(selected)},
        )
        with contextlib.suppress(Exception):
            await query.message.edit_text(
                build_skills_menu_text(),
                reply_markup=get_skills_menu(),
                parse_mode=constants.ParseMode.HTML,
            )

    elif data == "menu_text_stitch_mode":
        await query.message.edit_text(
            build_text_stitch_mode_text(),
            reply_markup=get_text_stitch_mode_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("set_text_stitch_mode:"):
        mode = normalize_text_stitch_mode(data.split(":", 1)[1])
        UserDataManager.set('text_stitch_mode', mode)
        await UserDataManager.save_config('text_stitch_mode', mode)
        if mode == TEXT_STITCH_MODE_OFF:
            key = get_text_conversation_buffer_key(update)
            with _pending_text_conversations_lock:
                pending = _pending_text_conversations.get(key)
                if pending and (pending.attachments or pending.receiving_ids):
                    pending = None  # File-triggered stitching remains explicit Done/Clear.
                else:
                    _pending_text_conversations.pop(key, None)
            if pending:
                await remove_text_stitch(pending)
                await delete_text_stitch_prompts(pending)
        await GlobalRecorder.record_system_op(
            f"文字拼接模式切换为: {get_text_stitch_mode_label(mode)}",
            {"text_stitch_mode": mode}
        )
        await query.message.edit_text(
            build_text_stitch_mode_text(),
            reply_markup=get_text_stitch_mode_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "noop":
        return

    elif data == "select_update_source_normal":
        await validate_update_card(query.message, phase='source', claim='selecting')
        set_update_source(BotConfig.NORMAL_UPDATE_ZIP_URL)
        UserDataManager.set('pending_update_zip_url', "")
        await GlobalRecorder.record_system_op(
            "选择正常 bot 项目更新源",
            {"update_source": BotConfig.UPDATE_ZIP_URL},
            update.effective_chat.id
        )
        await send_update_confirmation_message(query.message)
        return

    elif data == "select_update_source_test":
        await validate_update_card(query.message, phase='source', claim='selecting')
        set_update_source(BotConfig.TEST_UPDATE_ZIP_URL)
        await GlobalRecorder.record_system_op(
            "选择 test 私有目录更新源",
            {"update_source": BotConfig.UPDATE_ZIP_URL},
            update.effective_chat.id
        )
        if not BotConfig.UPDATE_GITHUB_TOKEN:
            await request_update_github_token(query.message, BotConfig.TEST_UPDATE_ZIP_URL)
            return
        UserDataManager.set('pending_update_zip_url', "")
        await send_update_confirmation_message(query.message)
        return

    elif data == "do_update_keep_custom_files":
        await perform_update_system(update, context, overwrite_local_custom_files=False)
        return

    elif data == "do_update_overwrite_custom_files":
        await perform_update_system(update, context, overwrite_local_custom_files=True)
        return

    elif data == "menu_command_blacklist":
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('command_blacklist_buffer', "")
        await query.message.edit_text(
            build_command_blacklist_text(),
            reply_markup=get_command_blacklist_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_add_command_blacklist":
        UserDataManager.set('state', BotState.SET_COMMAND_BLACKLIST)
        UserDataManager.set('command_blacklist_buffer', "")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成添加", callback_data="act_confirm_command_blacklist")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_command_blacklist")]
        ])
        await query.message.reply_text(
            "🚫 <b>批量添加 Agent 命令黑名单</b>\n"
            "━━━━━━━━━━━━━━\n"
            "每行写一个禁止片段；命令中包含该片段就会被拦截。\n"
            "可以一次粘贴多条，也可以多次发送。\n"
            "批量输入时，每条一行；如果想分组或分隔，也可以用独立一行三个横杠 <code>---</code>。\n"
            "最后点“完成添加”。\n"
            "━━━━━━━━━━━━━━\n"
            "<i>发送 cancel 取消。保存后立即生效，无需重启。</i>",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_confirm_command_blacklist":
        buffer = UserDataManager.get('command_blacklist_buffer', "")
        patterns = AgentCommandBlacklist.parse_user_input(buffer)
        if not patterns:
            await query.answer("⚠️ 还没有可添加的黑名单内容", show_alert=True)
            return
        added = AgentCommandBlacklist.add(patterns)
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('command_blacklist_buffer', "")
        await GlobalRecorder.record_system_op(
            "添加 Agent 命令黑名单",
            {"input_count": len(patterns), "added_count": added}
        )
        await query.message.reply_text(
            f"✅ 已添加 {added} 条黑名单，当前共 {len(AgentCommandBlacklist.get_patterns())} 条。\n"
            "已立即生效，无需重启。",
            reply_markup=get_command_blacklist_menu()
        )

        # 记录到上下文，让 AI 知道用户添加了黑名单
        await GlobalRecorder.record_system_message(
            f"✅ 已成功添加 {added} 条 Agent 命令黑名单（当前共 {len(AgentCommandBlacklist.get_patterns())} 条），已立即生效。",
            query.message.chat.id
        )

    elif data == "view_recommended_blacklist":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ 追加推荐名单", callback_data="act_add_recommended_blacklist")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_command_blacklist")]
        ])
        await query.message.edit_text(
            build_recommended_blacklist_text(),
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_add_recommended_blacklist":
        added = AgentCommandBlacklist.add(AgentCommandBlacklist.RECOMMENDED_PATTERNS)
        await GlobalRecorder.record_system_op(
            "追加推荐 Agent 命令黑名单",
            {"added_count": added}
        )
        await query.message.edit_text(
            f"✅ 已追加推荐名单，新增 {added} 条。\n\n"
            + build_command_blacklist_text("Agent 命令黑名单（已更新）"),
            reply_markup=get_command_blacklist_menu(),
            parse_mode=constants.ParseMode.HTML
        )

        # 记录到上下文
        await GlobalRecorder.record_system_message(
            f"✅ 已成功追加推荐 Agent 命令黑名单，新增 {added} 条。",
            query.message.chat.id
        )

    elif data == "act_reload_command_blacklist":
        AgentCommandBlacklist.reload()
        await GlobalRecorder.record_system_op(
            "从文件重载 Agent 命令黑名单",
            {"count": len(AgentCommandBlacklist.get_patterns())}
        )
        await query.message.edit_text(
            build_command_blacklist_text("Agent 命令黑名单（已重载）"),
            reply_markup=get_command_blacklist_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "confirm_clear_command_blacklist":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 确认清空", callback_data="do_clear_command_blacklist")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_command_blacklist")]
        ])
        await query.message.edit_text(
            "⚠️ <b>确认清空 Agent 命令黑名单？</b>\n\n"
            "清空后，内置危险命令关键词也不会拦截；仍会保留交互/阻塞命令保护。",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "do_clear_command_blacklist":
        AgentCommandBlacklist.clear()
        await GlobalRecorder.record_system_op("清空 Agent 命令黑名单")
        await query.message.edit_text(
            build_command_blacklist_text("Agent 命令黑名单（已清空）"),
            reply_markup=get_command_blacklist_menu(),
            parse_mode=constants.ParseMode.HTML
        )

        # 记录到上下文
        await GlobalRecorder.record_system_message(
            "✅ 已成功清空 Agent 命令黑名单。",
            query.message.chat.id
        )
    else:
        return _CALLBACK_UNHANDLED


async def _handle_credentials_and_search_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """凭据配置与联网搜索设置回调。"""
    # --- 凭据配置 ---
    if data == "menu_credentials":
        UserDataManager.set('state', BotState.IDLE)
        await query.message.edit_text(
            build_credentials_text(),
            reply_markup=get_credentials_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "menu_github_token":
        UserDataManager.set('state', BotState.IDLE)
        await query.message.edit_text(
            build_github_token_text(),
            reply_markup=get_github_token_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_set_github_token":
        UserDataManager.set('state', BotState.SET_UPDATE_TOKEN)
        UserDataManager.set('pending_update_zip_url', BotConfig.UPDATE_ZIP_URL)
        await query.message.reply_text(
            "🔑 <b>设置 GitHub Token</b>\n"
            "━━━━━━━━━━━━━━\n"
            "请发送 Fine-grained GitHub Token（<code>github_pat_</code> 开头）。\n\n"
            "生成时必须同时满足：\n"
            "1️⃣ <b>Repository access</b> → <code>Only select repositories</code> "
            "→ 勾上目标仓库\n"
            "2️⃣ <b>Permissions</b> → <code>Repository permissions</code> → "
            "<code>Contents</code> → <b>Read-only</b>\n\n"
            "<i>第 2 条默认是 No access，最容易漏。</i>\n"
            "━━━━━━━━━━━━━━\n"
            "保存时会自动验证，聊天记录里只保留掩码形式。\n"
            "<i>发送 cancel 取消。</i>",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_test_github_token":
        status_msg = await query.message.reply_text("🔍 正在验证 Token...")
        result = await asyncio.to_thread(
            verify_update_github_token,
            BotConfig.UPDATE_GITHUB_TOKEN,
            BotConfig.UPDATE_ZIP_URL,
        )
        icon = "✅" if result['ok'] else "❌"
        await status_msg.edit_text(
            f"{icon} {result['message']}",
            reply_markup=get_github_token_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "confirm_clear_github_token":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 确认清除", callback_data="do_clear_github_token")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_github_token")]
        ])
        await query.message.edit_text(
            "⚠️ <b>确认清除 GitHub Token？</b>\n\n"
            "清除后无法从私有仓库拉取更新（会返回 404）。\n"
            "正常更新源不受影响。",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "do_clear_github_token":
        await asyncio.to_thread(clear_update_github_token)
        await GlobalRecorder.record_system_op("清除 GitHub Token")
        await query.message.edit_text(
            build_github_token_text(),
            reply_markup=get_github_token_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    # --- 联网搜索设置 ---
    elif data == "menu_search_settings":
        UserDataManager.set('state', BotState.IDLE)
        await query.message.edit_text(
            build_search_settings_text(),
            reply_markup=get_search_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_set_search_key":
        UserDataManager.set('state', BotState.SET_SEARCH_KEY)
        await query.message.reply_text(
            "🔑 <b>设置搜索 API Key</b>\n"
            "━━━━━━━━━━━━━━\n"
            "请发送 Tavily API Key（通常以 <code>tvly-</code> 开头）。\n\n"
            "获取方式：访问 <code>tavily.com</code> 注册账号，"
            "在 Dashboard 复制 API Key，免费额度 1000 次/月。\n\n"
            "Key 会写入 <code>.env</code>，保存后立即生效，无需重启。\n"
            "为安全起见，收到后聊天记录里只会保留掩码形式。\n"
            "━━━━━━━━━━━━━━\n"
            "<i>发送 cancel 取消。</i>",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_test_search":
        status_msg = await query.message.reply_text("🔍 正在测试搜索...")
        try:
            result = await run_search("hello world\nmax: 2", BotConfig.TAVILY_API_KEY)
        except Exception as e:
            logger.exception("搜索测试失败")
            await status_msg.edit_text(
                f"❌ 测试失败：<code>{safe_text(await GlobalRecorder.record_error(e, update.effective_chat.id, source='callback'))}</code>",
                parse_mode=constants.ParseMode.HTML
            )
            return
        if result.get('success'):
            hits = len(result.get('results') or [])
            await status_msg.edit_text(
                f"✅ 搜索可用，返回 {hits} 条结果。\n"
                "Agent 现在可以使用 search-x 和 fetch-x 了。",
                reply_markup=get_search_settings_menu()
            )
        else:
            await status_msg.edit_text(
                f"⚠️ 搜索不可用：\n<code>{safe_text(str(result.get('output') or '')[:600])}</code>",
                reply_markup=get_search_settings_menu(),
                parse_mode=constants.ParseMode.HTML
            )

    elif data == "confirm_clear_search_key":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 确认清除", callback_data="do_clear_search_key")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_search_settings")]
        ])
        await query.message.edit_text(
            "⚠️ <b>确认清除搜索 API Key？</b>\n\n"
            "清除后 Agent 无法联网搜索，search-x 会返回未配置提示。\n"
            "其他功能不受影响。",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "do_clear_search_key":
        await asyncio.to_thread(clear_search_api_key)
        await GlobalRecorder.record_system_op("清除搜索 API Key")
        await query.message.edit_text(
            build_search_settings_text(),
            reply_markup=get_search_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )
    else:
        return _CALLBACK_UNHANDLED


async def _handle_memory_and_modes_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """记忆管理、Agent 模式与流式/请求模式切换回调。"""
    # --- 记忆管理 ---
    if data == "menu_memory":
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('memory_buffer', "")
        await query.message.edit_text(
            build_memory_menu_text(),
            reply_markup=get_memory_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_add_memory":
        UserDataManager.set('state', BotState.SET_MEMORY)
        UserDataManager.set('memory_buffer', "")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成并保存", callback_data="act_confirm_memory")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_memory")]
        ])
        await query.message.reply_text(
            "🧠 <b>添加记忆</b>\n"
            "━━━━━━━━━━━━━━\n"
            "发送你希望 AI 牢记的内容（事实、偏好、背景等）。\n"
            "单条无长度限制：可以一次发送完整内容，也可以分多条发送，"
            "系统会自动拼接成一条后再保存。\n"
            "也可以发送 txt / md / text 文件，内容会追加到当前拼接。\n"
            "━━━━━━━━━━━━━━\n"
            "<i>全部发送完后点“完成并保存”。发送 cancel 取消。</i>",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_confirm_memory":
        buffer = UserDataManager.get('memory_buffer', "")
        buffer = buffer.strip()
        if not buffer:
            await query.answer("⚠️ 还没有输入任何内容", show_alert=True)
            return
        filename = save_memory_file(buffer)
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('memory_buffer', "")
        await GlobalRecorder.record_system_op(
            "添加用户记忆",
            {"filename": filename, "chars": len(buffer)}
        )
        await query.message.reply_text(
            f"✅ 已保存 1 条记忆（{len(buffer)} 字），已立即拼入 system prompt。",
            reply_markup=get_memory_menu()
        )

        # 记录到上下文，让 AI 知道用户添加了记忆
        await GlobalRecorder.record_system_message(
            f"✅ 已成功添加 1 条用户记忆（{len(buffer)} 字）到 system prompt。",
            query.message.chat.id
        )

    elif data == "act_list_memory":
        files = list_memory_files()
        if not files:
            await query.answer("暂无记忆", show_alert=True)
            return
        # 完整列出每条内容（每条之间用分隔线）
        lines = []
        for idx, filename in enumerate(files, start=1):
            content = read_memory_file(filename).strip()
            lines.append(f"#{idx} [{filename}]\n{safe_text(content)}")
        full_text = "\n\n━━━━━━━━\n\n".join(lines)
        # Telegram 单条消息 4096 字符上限，超长则分段发送
        MAX_MSG = 3800
        chunks = [full_text[i:i + MAX_MSG] for i in range(0, len(full_text), MAX_MSG)] if full_text else ["（空）"]
        await query.message.reply_text(
            f"📋 <b>全部记忆（共 {len(files)} 条）</b>",
            parse_mode=constants.ParseMode.HTML
        )
        for chunk in chunks:
            await query.message.reply_text(
                f"<pre>{chunk}</pre>",
                parse_mode=constants.ParseMode.HTML
            )
        await query.message.reply_text(
            build_memory_menu_text(),
            reply_markup=get_memory_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("act_delete_memory_menu:"):
        page_str = data.split(":", 1)[1]
        page = int(page_str) if page_str.isdigit() else 1
        files = list_memory_files()
        if not files:
            await query.answer("暂无记忆，无法删除", show_alert=True)
            return
        await query.message.edit_text(
            "🗑️ <b>删除记忆</b>\n点击要删除的条目：",
            reply_markup=get_memory_delete_keyboard(page),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("act_delete_memory:"):
        filename = data.split(":", 1)[1]
        ok = delete_memory_file(filename)
        if ok:
            await GlobalRecorder.record_system_op(
                "删除用户记忆",
                {"filename": filename}
            )
            await query.answer(f"已删除: {filename}", show_alert=False)

            # 记录到上下文
            await GlobalRecorder.record_system_message(
                f"✅ 已成功删除 1 条用户记忆（文件：{filename}）。",
                query.message.chat.id
            )
        else:
            await query.answer("删除失败：文件不存在", show_alert=True)
        # 回到删除菜单或记忆主页
        files = list_memory_files()
        if not files:
            await query.message.edit_text(
                build_memory_menu_text("记忆管理（已无记忆）"),
                reply_markup=get_memory_menu(),
                parse_mode=constants.ParseMode.HTML
            )
        else:
            await query.message.edit_text(
                "🗑️ <b>删除记忆</b>\n点击要删除的条目：",
                reply_markup=get_memory_delete_keyboard(1),
                parse_mode=constants.ParseMode.HTML
            )

    elif data == "confirm_clear_user_memory":
        files = list_memory_files()
        if not files:
            await query.answer("暂无记忆", show_alert=True)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 确认清空", callback_data="do_clear_user_memory")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_memory")]
        ])
        await query.message.edit_text(
            f"⚠️ <b>确认清空全部 {len(files)} 条记忆？</b>\n\n"
            "清空后不可恢复，且记忆会立即从 system prompt 移除。",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "do_clear_user_memory":
        count = clear_all_memory()
        await GlobalRecorder.record_system_op(
            "清空全部用户记忆",
            {"cleared_count": count}
        )
        await query.message.edit_text(
            build_memory_menu_text(f"记忆管理（已清空 {count} 条）"),
            reply_markup=get_memory_menu(),
            parse_mode=constants.ParseMode.HTML
        )

        # 记录到上下文
        await GlobalRecorder.record_system_message(
            f"✅ 已成功清空全部 {count} 条用户记忆。",
            query.message.chat.id
        )


    # --- Agent模式切换 ---
    elif data == 'menu_agent_call_mode':
        await query.edit_message_text(build_agent_call_mode_text(), reply_markup=get_agent_call_mode_menu())
    elif data.startswith('set_agent_call_mode:'):
        from xgent_app.tool_calls import normalize_mode as normalize_call_mode
        value = normalize_call_mode(data.split(':', 1)[1])
        await UserDataManager.save_config('agent_call_mode', value)
        UserDataManager.set('agent_call_mode', value)
        await query.edit_message_text(build_agent_call_mode_text(), reply_markup=get_agent_call_mode_menu())
    elif data == "toggle_agent_mode":
        current = UserDataManager.get('agent_mode', False)
        new_mode = not current
        UserDataManager.set('agent_mode', new_mode)
        await UserDataManager.save_config('agent_mode', new_mode)

        await GlobalRecorder.record_system_op(
            f"Agent模式切换为: {'开启' if new_mode else '关闭'}",
            {"agent_mode": new_mode}
        )

        await show_start_card(query.message, edit=True)

    # --- 请求模式切换 ---
    elif data == "toggle_stream_mode":
        await UserDataManager.refresh_response_modes()
        current = normalize_bool(UserDataManager.get('stream_mode', True), True)
        new_mode = not current
        await UserDataManager.save_config('stream_mode', new_mode)

        await GlobalRecorder.record_system_op(
            f"流式输出切换为: {'开启' if new_mode else '关闭'}",
            {"stream_mode": new_mode}
        )

        await show_start_card(query.message, edit=True)

    # Older saved buttons now toggle the same shared stream switch.
    elif data == "toggle_stream_style":
        values = await UserDataManager.refresh_response_modes()
        await UserDataManager.save_config('stream_mode', not values['stream_mode'])

        await GlobalRecorder.record_system_op(
            f"回复方式切换为: {get_stream_style_label()}",
            {"stream_mode": UserDataManager.get('stream_mode')}
        )

        await query.message.edit_text(
            build_settings_menu_text(),
            reply_markup=get_more_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )
    else:
        return _CALLBACK_UNHANDLED


async def _handle_web_chat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """Web Chat 菜单、开关、密码与监听配置回调。"""
    # --- Web Chat ---
    if data == "menu_web":
        UserDataManager.set('state', BotState.IDLE)
        await query.message.edit_text(
            build_web_text(),
            reply_markup=get_web_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "web_need_password":
        # Web/终端已开启但没设密码：start_web_chat_if_enabled 直接跳过启动，
        # 地址上没有服务在监听。_build_web_open_button 这时给的是回调按钮
        # 而不是 url 按钮，就是为了能在这里说明原因——否则点了毫无反应。
        await query.answer("请先设置访问密码：/web → 🔑 密码", show_alert=True)
        return

    elif data == "toggle_web_enabled":
        enabled = not normalize_bool(UserDataManager.get('web_enabled', False), False)
        if enabled and not UserDataManager.get('_web_has_password', False):
            await query.answer("请先设置访问密码", show_alert=True)
            return
        if not enabled and _would_lock_out_caller(update):
            await query.answer(WEB_LOCKOUT_HINT, show_alert=True)
            return
        UserDataManager.set('web_enabled', enabled)
        await UserDataManager.save_config('web_enabled', enabled)
        await _sync_web_switches(query, context.application)
        await GlobalRecorder.record_system_op(
            f"Web Chat {'开启' if enabled else '关闭'}",
            {"web_enabled": enabled}
        )
        await query.message.edit_text(
            build_web_text(),
            reply_markup=get_web_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_set_web_password":
        UserDataManager.set('state', BotState.SET_WEB_PASSWORD)
        await query.message.reply_text(
            "🔑 <b>设置 Web 访问密码</b>\n"
            "━━━━━━━━━━━━━━\n"
            "请发送新密码（至少 6 位）。\n\n"
            "密码只以 PBKDF2 哈希形式存进数据库，聊天记录里不会保留原文。\n"
            "保存后会自动重启 Web 服务；所有网页登录失效，现有网页终端会话关闭。\n"
            "━━━━━━━━━━━━━━\n"
            "<i>发送 cancel 取消。</i>",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_set_web_port":
        UserDataManager.set('state', BotState.SET_WEB_PORT)
        await query.message.reply_text(
            f"🔌 请输入监听端口（{MIN_WEB_PORT}-{MAX_WEB_PORT}）。\n"
            f"当前：{normalize_web_port(UserDataManager.get('web_port', DEFAULT_WEB_PORT))}。\n"
            "发送 cancel 取消。"
        )

    elif data == "act_set_web_public_url":
        UserDataManager.set('state', BotState.SET_WEB_PUBLIC_URL)
        await query.message.reply_text(
            "🌐 <b>设置公开访问地址</b>\n"
            "━━━━━━━━━━━━━━\n"
            "请发送反向代理的完整地址，必须以 <code>https://</code> 开头。\n"
            "例如：<code>https://chat.example.com</code>\n\n"
            "Telegram 的内嵌网页按钮只接受 HTTPS 地址；配置后 /start 里的 Web 按钮"
            "就能直接在 Telegram 内弹出页面。\n"
            "━━━━━━━━━━━━━━\n"
            "<i>发送 cancel 取消。</i>",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "confirm_clear_web_password":
        if _would_lock_out_caller(update):
            await query.answer(WEB_LOCKOUT_HINT, show_alert=True)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 确认清除", callback_data="do_clear_web_password")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_web")]
        ])
        await query.message.edit_text(
            "⚠️ <b>确认清除 Web 访问密码？</b>\n\n"
            "清除后 Web 服务会立即停止，直到重新设置密码。",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "do_clear_web_password":
        if _would_lock_out_caller(update):
            # 防御性拦截：正常入口已经在 confirm 步骤挡住了，这里防止有人
            # 直接拼 callback_data 绕过确认步骤。
            await query.answer(WEB_LOCKOUT_HINT, show_alert=True)
            return
        await clear_web_password()
        # 没有密码就不能继续对外服务，连同开关一起关掉。
        UserDataManager.set('web_enabled', False)
        await UserDataManager.save_config('web_enabled', False)
        if web_managed_here():
            await stop_web_chat()
        await GlobalRecorder.record_system_op("清除 Web 访问密码并停止服务")
        await query.message.edit_text(
            build_web_text(),
            reply_markup=get_web_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "do_clear_web_public_url":
        UserDataManager.set('web_public_url', '')
        await UserDataManager.save_config('web_public_url', '')
        await GlobalRecorder.record_system_op("清除 Web 公开地址")
        await query.message.edit_text(
            build_web_text(),
            reply_markup=get_web_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "toggle_terminal_enabled":
        term_on = not normalize_bool(UserDataManager.get('terminal_enabled', False), False)
        if term_on and not UserDataManager.get('_web_has_password', False):
            await query.answer("请先设置访问密码", show_alert=True)
            return
        web_still_on = normalize_bool(UserDataManager.get('web_enabled', False), False)
        if not term_on and not web_still_on and _would_lock_out_caller(update):
            # 关终端时 web_enabled 也是关的，说明这一下会真的停掉唯一的服务
            # 入口——而点它的人此刻正从网页进来。
            await query.answer(WEB_LOCKOUT_HINT, show_alert=True)
            return
        UserDataManager.set('terminal_enabled', term_on)
        await UserDataManager.save_config('terminal_enabled', term_on)
        await _sync_web_switches(query, context.application)
        await GlobalRecorder.record_system_op(
            f"终端{'开启' if term_on else '关闭'}",
            {"terminal_enabled": term_on}
        )
        await query.message.edit_text(
            build_web_text(),
            reply_markup=get_web_menu(),
            parse_mode=constants.ParseMode.HTML
        )
    else:
        return _CALLBACK_UNHANDLED


async def _handle_runtime_params_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """思考深度、超时设置、记忆深度与智能匹配阈值回调。"""
    # --- 思考深度 ---
    if data == "menu_thinking_level":
        await query.message.edit_text(
            build_thinking_level_text(),
            reply_markup=get_thinking_level_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("set_thinking_level:"):
        level = normalize_thinking_level(data.split(":", 1)[1])
        UserDataManager.set('thinking_level', level)
        await UserDataManager.save_config('thinking_level', level)
        # 换档位后允许重新试探：之前被记为"不支持"的模型可能只是不支持旧档位。
        ModelClient._thinking_unsupported.clear()
        await GlobalRecorder.record_system_op(
            f"设置思考深度: {get_thinking_level_label(level)}",
            {"thinking_level": level}
        )
        await query.message.edit_text(
            build_thinking_level_text(),
            reply_markup=get_thinking_level_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    # --- 超时设置 ---
    elif data == "menu_timeout_settings":
        await query.message.edit_text(
            build_timeout_settings_text(),
            reply_markup=get_timeout_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data in {"cmd_set_ai_timeout", "cmd_set_stream_timeout"}:
        current_timeout = UserDataManager.get('stream_timeout', 0)
        await query.message.edit_text(
            f"💬 <b>AI回复超时</b>\n\n"
            f"当前: <b>{_fmt_timeout(current_timeout)}</b>\n"
            f"这决定等待模型下一段数据或完整结果时的最长时间。\n"
            f"设为 ∞ 表示不限制，适合慢模型或长任务。",
            reply_markup=get_ai_timeout_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "set_ai_timeout_custom":
        UserDataManager.set('state', BotState.SET_AI_TIMEOUT)
        await query.message.reply_text(
            "💬 请输入自定义 AI 回复超时秒数。\n"
            "例如: 45、180、300s。发送 cancel 取消。"
        )

    elif data.startswith("set_ai_timeout_") or data.startswith("set_timeout_"):
        timeout_val = int(data.rsplit("_", 1)[1])
        UserDataManager.set('stream_timeout', timeout_val)
        await UserDataManager.save_config('stream_timeout', timeout_val)
        # 清除 Portal 缓存并调度关闭旧连接池，使新超时生效
        PortalManager.clear_all()
        await GlobalRecorder.record_system_op(f"设置 AI 回复超时: {_fmt_timeout(timeout_val)}")
        await query.message.edit_text(
            f"✅ AI回复超时已设为 <b>{_fmt_timeout(timeout_val)}</b>。",
            reply_markup=get_timeout_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "cmd_set_command_timeout":
        current_timeout = UserDataManager.get('agent_command_timeout', DEFAULT_AGENT_COMMAND_TIMEOUT)
        await query.message.edit_text(
            f"⌨️ <b>命令等待窗口</b>\n\n"
            f"当前: <b>{_fmt_command_timeout(current_timeout)}</b>\n"
            f"run 命令会最多等待这个时间；shell/stdin 会结合输出活跃度、静默、交互提示和长驻预判决定何时回灌，等待窗口是硬上限。\n"
            f"系统会把有判断价值的 shell 结果交给 AI，AI 可继续自动执行下一步协议。",
            reply_markup=get_command_timeout_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "set_command_timeout_custom":
        UserDataManager.set('state', BotState.SET_COMMAND_TIMEOUT)
        await query.message.reply_text(
            f"⌨️ 请输入自定义命令等待窗口秒数（不小于 {MIN_AGENT_COMMAND_TIMEOUT}）。\n"
            "例如: 90、300、600s。发送 cancel 取消。"
        )

    elif data.startswith("set_command_timeout_"):
        timeout_val = normalize_command_timeout(data.rsplit("_", 1)[1])
        UserDataManager.set('agent_command_timeout', timeout_val)
        await UserDataManager.save_config('agent_command_timeout', timeout_val)
        await GlobalRecorder.record_system_op(f"设置命令等待窗口: {_fmt_command_timeout(timeout_val)}")
        await query.message.edit_text(
            f"✅ 命令等待窗口已设为 <b>{_fmt_command_timeout(timeout_val)}</b>。",
            reply_markup=get_timeout_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "cmd_auto_retry":
        await query.message.edit_text(
            build_auto_retry_settings_text(),
            reply_markup=get_auto_retry_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "toggle_auto_retry":
        new_flag = not normalize_bool(UserDataManager.get('auto_retry_enabled', DEFAULT_AUTO_RETRY_ENABLED), DEFAULT_AUTO_RETRY_ENABLED)
        UserDataManager.set('auto_retry_enabled', new_flag)
        await UserDataManager.save_config('auto_retry_enabled', new_flag)
        await GlobalRecorder.record_system_op(f"报错自动重试切换为: {'开启' if new_flag else '关闭'}")
        await query.message.edit_text(
            build_auto_retry_settings_text(),
            reply_markup=get_auto_retry_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "set_auto_retry_attempts_custom":
        UserDataManager.set('state', BotState.SET_AUTO_RETRY_MAX_ATTEMPTS)
        await query.message.reply_text(
            f"🔄 请输入自定义自动重试次数（{MIN_AUTO_RETRY_MAX_ATTEMPTS}–{MAX_AUTO_RETRY_MAX_ATTEMPTS}）。\n"
            "例如: 3、5次。发送 cancel 取消。"
        )

    elif data.startswith("set_auto_retry_attempts_"):
        attempts = normalize_auto_retry_max_attempts(data.rsplit("_", 1)[1])
        UserDataManager.set('auto_retry_max_attempts', attempts)
        await UserDataManager.save_config('auto_retry_max_attempts', attempts)
        await GlobalRecorder.record_system_op(f"设置报错自动重试次数: {attempts} 次")
        await query.message.edit_text(
            build_auto_retry_settings_text(),
            reply_markup=get_auto_retry_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "set_auto_retry_keywords_custom":
        UserDataManager.set('state', BotState.SET_AUTO_RETRY_KEYWORDS)
        current_kw = normalize_auto_retry_keywords(UserDataManager.get('auto_retry_keywords', DEFAULT_AUTO_RETRY_KEYWORDS))
        await query.message.reply_text(
            "🔄 请输入触发自动重试的报错关键词（逗号或换行分隔，大小写不敏感）。\n"
            f"当前：{current_kw or '（空）'}\n"
            "例如: 429, 502, 503, RESOURCE_EXHAUSTED, upstream stream closed\n"
            "发送 cancel 取消。"
        )

    elif data == "reset_auto_retry_keywords":
        UserDataManager.set('auto_retry_keywords', DEFAULT_AUTO_RETRY_KEYWORDS)
        await UserDataManager.save_config('auto_retry_keywords', DEFAULT_AUTO_RETRY_KEYWORDS)
        await GlobalRecorder.record_system_op("已恢复默认报错自动重试关键词")
        await query.message.edit_text(
            build_auto_retry_settings_text(),
            reply_markup=get_auto_retry_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "cmd_set_agent_max_iterations":
        current_iterations = UserDataManager.get('agent_max_iterations', DEFAULT_AGENT_MAX_ITERATIONS)
        await query.message.edit_text(
            f"🔁 <b>Agent最大轮数</b>\n\n"
            f"当前: <b>{_fmt_agent_max_iterations(current_iterations)}</b>\n"
            f"只有新的真实用户消息会把轮数重置为 0。工具结果和后台 trigger 结果会继续累计；"
            f"超出上限后仍显示系统结果，但不会继续请求 AI。",
            reply_markup=get_agent_max_iterations_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "set_agent_max_iterations_custom":
        UserDataManager.set('state', BotState.SET_AGENT_MAX_ITERATIONS)
        await query.message.reply_text(
            f"🔁 请输入自定义 Agent 最大轮数（不小于 {MIN_AGENT_MAX_ITERATIONS}）。\n"
            "例如: 8、15、25轮。发送 cancel 取消。"
        )

    elif data.startswith("set_agent_max_iterations_"):
        iterations = normalize_agent_max_iterations(data.rsplit("_", 1)[1])
        UserDataManager.set('agent_max_iterations', iterations)
        await UserDataManager.save_config('agent_max_iterations', iterations)
        await GlobalRecorder.record_system_op(f"设置 Agent 最大轮数: {_fmt_agent_max_iterations(iterations)}")
        await query.message.edit_text(
            f"✅ Agent最大轮数已设为 <b>{_fmt_agent_max_iterations(iterations)}</b>。",
            reply_markup=get_timeout_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "cmd_set_idle_message_interval":
        current_interval = UserDataManager.get('idle_message_interval', DEFAULT_IDLE_MESSAGE_INTERVAL)
        await query.message.edit_text(
            f"💭 <b>空闲提醒间隔</b>\n\n"
            f"当前: <b>{_fmt_idle_message_interval(current_interval)}</b>\n"
            f"到达这个时间没有收到你的消息后，系统会按正常聊天上下文额外追加空闲提醒提示词生成回复。\n"
            f"设为 ∞关闭 表示不自动触发空闲提醒。",
            reply_markup=get_idle_message_interval_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "set_idle_message_interval_custom":
        UserDataManager.set('state', BotState.SET_IDLE_MESSAGE_INTERVAL)
        await query.message.reply_text(
            "💭 请输入自定义空闲提醒间隔。\n"
            "例如: 90m、2h、3天、7200s；发送 0、∞ 或 关闭 可停用。发送 cancel 取消。"
        )

    elif data.startswith("set_idle_message_interval_"):
        interval = normalize_idle_message_interval(data.rsplit("_", 1)[1])
        UserDataManager.set('idle_message_interval', interval)
        await UserDataManager.save_config('idle_message_interval', interval)
        await GlobalRecorder.record_system_op(f"设置空闲提醒间隔: {_fmt_idle_message_interval(interval)}")
        await query.message.edit_text(
            f"✅ 空闲提醒间隔已设为 <b>{_fmt_idle_message_interval(interval)}</b>。",
            reply_markup=get_timeout_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    # --- 记忆深度设置 ---
    elif data == "cmd_set_global_depth":
        current_depth = UserDataManager.get('global_depth', 30)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("10条", callback_data="set_depth_10"),
             InlineKeyboardButton("20条", callback_data="set_depth_20"),
             InlineKeyboardButton("30条", callback_data="set_depth_30")],
            [InlineKeyboardButton("50条", callback_data="set_depth_50"),
             InlineKeyboardButton("100条", callback_data="set_depth_100"),
             InlineKeyboardButton("200条", callback_data="set_depth_200")],
            [InlineKeyboardButton("✍️ 自定义", callback_data="set_depth_custom")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_timeout_settings")]
        ])
        await query.message.edit_text(
            f"📊 <b>全局记忆深度设置</b>\n\n"
            f"当前深度: <b>{current_depth}条</b>\n"
            f"这决定了全局模式下系统能回顾多少条历史消息。",
            reply_markup=keyboard,
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("set_depth_"):
        depth_str = data.split("_")[2]
        if depth_str == "custom":
            UserDataManager.set('state', BotState.SET_GLOBAL_DEPTH)
            await query.message.reply_text("🔢 请输入自定义的记忆深度，或发送 'cancel' 取消:")
        else:
            depth = int(depth_str)
            UserDataManager.set('global_depth', depth)
            await UserDataManager.save_config('global_depth', depth)
            await GlobalRecorder.record_system_op(f"设置记忆深度: {depth}")
            await query.message.edit_text(
                f"✅ 记忆深度已设为 <b>{depth}条</b> 。",
                reply_markup=get_timeout_settings_menu(),
                parse_mode=constants.ParseMode.HTML
            )

    # --- 智能匹配阈值设置 ---
    elif data == "cmd_set_smart_match":
        await query.message.edit_text(
            build_smart_match_text(),
            reply_markup=get_smart_match_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("set_smart_match_"):
        pct_str = data.rsplit("_", 1)[1]
        if pct_str == "custom":
            UserDataManager.set('state', BotState.SET_SMART_MATCH)
            await query.message.reply_text(
                "🎯 请输入自定义智能匹配阈值（0-100 为有效百分比），例如: 88、92、100。\n"
                "100 = 只精确匹配，不做容错。发送 cancel 取消。"
            )
        else:
            pct = max(50, min(100, int(pct_str)))
            UserDataManager.set('smart_match_threshold', pct)
            await UserDataManager.save_config('smart_match_threshold', pct)
            await GlobalRecorder.record_system_op(f"设置智能匹配阈值: {pct}%")
            await query.message.edit_text(
                f"✅ 智能匹配阈值已设为 <b>{pct}%</b>。",
                reply_markup=get_timeout_settings_menu(),
                parse_mode=constants.ParseMode.HTML
            )
    else:
        return _CALLBACK_UNHANDLED


async def _handle_prompts_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """全局提示词与角色提示词管理菜单回调。"""
    # --- 提示词菜单 ---
    if data == "menu_prompts":
        await query.message.edit_text(
            "📝 <b>提示词设置</b>\n\n选择要查看或修改的提示词。",
            reply_markup=get_prompts_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "toggle_silent_unauthorized":
        # 未授权静默：开启后未授权用户发消息不回复（仍记录+通知授权用户）。
        on = not normalize_bool(UserDataManager.get('silent_unauthorized', False), False)
        UserDataManager.set('silent_unauthorized', on)
        await UserDataManager.save_config('silent_unauthorized', on)
        await GlobalRecorder.record_system_op(
            f"未授权静默模式{'开启' if on else '关闭'}",
            {"silent_unauthorized": on}
        )
        await query.answer(f"已{'开启' if on else '关闭'}静默", show_alert=False)
        await query.message.edit_text(
            build_settings_menu_text(),
            reply_markup=get_more_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "toggle_readx_persist_context":
        # 工具结果留存：开启后 所有工具回传的完整内容跨轮持久化进上下文
        # （文本走普通消息、图片/二进制走持久附件），关闭时只存摘要。
        on = not normalize_bool(UserDataManager.get('readx_persist_context', False), False)
        UserDataManager.set('readx_persist_context', on)
        await UserDataManager.save_config('readx_persist_context', on)
        await GlobalRecorder.record_system_op(
            f"工具结果留存{'开启' if on else '关闭'}",
            {"readx_persist_context": on}
        )
        await query.answer(f"已{'开启' if on else '关闭'} 工具结果留存", show_alert=False)
        await query.message.edit_text(
            build_settings_menu_text(),
            reply_markup=get_more_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data in {"toggle_presentation_mode", "toggle_hide_protocol_blocks"}:
        await UserDataManager.save_config('presentation_mode', 'folded')
        await query.answer('已统一为单行预览，点击代码块可展开。', show_alert=False)
        await query.message.edit_text(
            build_settings_menu_text(),
            reply_markup=get_more_settings_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("view_prompt:"):
        key = data.split(":", 1)[1]
        await show_prompt_detail(query, key)

    elif data.startswith("reload_prompt:"):
        key = data.split(":", 1)[1]
        if key not in PromptFileManager.FILES:
            await query.answer("提示词不存在", show_alert=True)
            return
        PromptFileManager.reload_all()
        if key in {'assistant_prompt', 'global_prompt_addon'}:
            await reload_runtime_prompt(key)
        await GlobalRecorder.record_system_op(
            f"从文件重载提示词: {PromptFileManager.get_label(key)}"
        )
        await query.answer("✅ 已从文件重载！", show_alert=True)
        await show_prompt_detail(query, key, " (已重载)")

    elif data.startswith("download_prompt:"):
        key = data.split(":", 1)[1]
        if key not in PromptFileManager.FILES:
            await query.answer("提示词不存在", show_alert=True)
            return
        path = PromptFileManager.get_abs_path(key)
        if not os.path.exists(path):
            await query.answer("提示词文件不存在", show_alert=True)
            return
        await query.answer("正在发送提示词文件")
        with open(path, 'rb') as f:
            await query.message.reply_document(
                document=InputFile(f, filename=os.path.basename(path)),
                caption=f"📥 {PromptFileManager.get_label(key)}"
            )

    elif data.startswith("modify_prompt:"):
        key = data.split(":", 1)[1]
        if key not in PromptFileManager.FILES:
            await query.answer("提示词不存在", show_alert=True)
            return
        UserDataManager.set('state', BotState.SET_ANY_PROMPT)
        UserDataManager.set('editing_prompt_key', key)
        UserDataManager.set('prompt_buffer', "")
        msg = (
            f"📝 <b>修改 {safe_text(PromptFileManager.get_label(key))}</b>\n"
            "━━━━━━━━━━━━━━\n"
            "1️⃣ 发送 .txt / .md 文件\n"
            "2️⃣ 或直接发送文字（可多次发送）\n"
            f"{get_prompt_edit_note(key)}\n"
            "━━━━━━━━━━━━━━\n"
            "<i>发送 'cancel' 取消</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成输入", callback_data=f"act_confirm_prompt:{key}")]
        ])
        await query.message.reply_text(msg, reply_markup=kb, parse_mode=constants.ParseMode.HTML)

    elif data == "view_normal_prompt":
        curr = get_runtime_prompt('assistant_prompt')
        preview = safe_text(curr)[:500] + "..." if len(curr) > 500 else safe_text(curr)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✍️ 修改提示词", callback_data="act_modify_normal_prompt")],
            [InlineKeyboardButton("🔄 从文件重载", callback_data="reset_normal_prompt")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_prompts")]
        ])
        await query.message.edit_text(
            f"📝 <b>助手提示词</b>\n"
            f"<i>文件: {safe_text(PromptFileManager.get_path('assistant_prompt'))}</i>\n\n<pre>{preview}</pre>",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "view_global_prompt":
        curr = get_runtime_prompt('global_prompt_addon')
        preview = safe_text(curr)[:500] + "..." if len(curr) > 500 else safe_text(curr)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✍️ 修改追加提示词", callback_data="act_modify_global_prompt")],
            [InlineKeyboardButton("🔄 从文件重载", callback_data="reset_global_prompt")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_prompts")]
        ])
        await query.message.edit_text(
            f"🌐 <b>全局追加提示词</b>\n"
            f"<i>文件: {safe_text(PromptFileManager.get_path('global_prompt_addon'))}</i>\n\n<pre>{preview}</pre>",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "view_agent_prompt":
        curr = PromptFileManager.get('agent_prompt_addon')
        preview = safe_text(curr)[:500] + "..." if len(curr) > 500 else safe_text(curr)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 从文件重载", callback_data="reload_agent_prompt")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_prompts")]
        ])
        await query.message.edit_text(
            f"🤖 <b>正则围栏模式提示词</b>\n"
            f"<i>文件: {safe_text(PromptFileManager.get_path('agent_prompt_addon'))}</i>\n"
            f"<i>(请直接编辑文件后点击重载)</i>\n\n<pre>{preview}</pre>",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "reload_agent_prompt":
        PromptFileManager.reload_all()
        await query.answer("✅ 正则围栏提示词已从文件重载！", show_alert=True)
        # 重新显示
        curr = PromptFileManager.get('agent_prompt_addon')
        preview = safe_text(curr)[:500] + "..." if len(curr) > 500 else safe_text(curr)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 从文件重载", callback_data="reload_agent_prompt")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_prompts")]
        ])
        await query.message.edit_text(
            f"🤖 <b>正则围栏模式提示词 (已重载)</b>\n"
            f"<i>文件: {safe_text(PromptFileManager.get_path('agent_prompt_addon'))}</i>\n\n<pre>{preview}</pre>",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_reload_prompts":
        PromptFileManager.reload_all()
        await reload_runtime_prompt('assistant_prompt')
        await reload_runtime_prompt('global_prompt_addon')
        await GlobalRecorder.record_system_op("从文件重载所有提示词")
        prompt_lengths = ''.join(
            f"📝 {safe_text(PromptFileManager.get_label(key))}: {len(PromptFileManager.get(key))}字\n"
            for key in PromptFileManager.FILES
        )
        await query.message.edit_text(
            "✅ <b>所有提示词已从文件重新加载！</b>\n\n"
            f"{prompt_lengths}",
            reply_markup=get_prompts_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_modify_normal_prompt":
        UserDataManager.set('state', BotState.SET_PROMPT)
        UserDataManager.set('prompt_buffer', "")
        msg = (
            "📝 <b>修改 助手提示词</b>\n"
            "━━━━━━━━━━━━━━\n"
            "1️⃣ 发送 .txt / .md 文件\n"
            "2️⃣ 或直接发送文字（可多次发送）\n"
            "━━━━━━━━━━━━━━\n"
            "<i>发送 'cancel' 取消</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成输入", callback_data="act_confirm_normal_prompt")]
        ])
        await query.message.reply_text(msg, reply_markup=kb, parse_mode=constants.ParseMode.HTML)

    elif data == "act_modify_global_prompt":
        UserDataManager.set('state', BotState.SET_GLOBAL_PROMPT)
        UserDataManager.set('prompt_buffer', "")
        msg = (
            "🌐 <b>修改全局追加提示词</b>\n"
            "━━━━━━━━━━━━━━\n"
            "1️⃣ 发送 .txt / .md 文件\n"
            "2️⃣ 或直接发送文字（可多次发送）\n"
            "━━━━━━━━━━━━━━\n"
            "<i>发送 'cancel' 取消</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成输入", callback_data="act_confirm_global_prompt")]
        ])
        await query.message.reply_text(msg, reply_markup=kb, parse_mode=constants.ParseMode.HTML)

    elif data.startswith("act_confirm_prompt:"):
        key = data.split(":", 1)[1]
        if key not in PromptFileManager.FILES:
            await query.answer("提示词不存在", show_alert=True)
            return
        buffer = UserDataManager.get('prompt_buffer', "")
        if not buffer:
            await query.answer("⚠️ 还没有输入内容。", show_alert=True)
            return
        if key in {'assistant_prompt', 'global_prompt_addon'}:
            await save_runtime_prompt(key, buffer)
        else:
            PromptFileManager.set(key, buffer)
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('editing_prompt_key', "")
        UserDataManager.set('prompt_buffer', "")
        await GlobalRecorder.record_system_op(
            f"修改提示词: {PromptFileManager.get_label(key)}",
            {"length": len(buffer)}
        )
        await query.message.reply_text(
            f"✅ {safe_text(PromptFileManager.get_label(key))}已更新！共 {len(buffer)} 字。\n"
            f"<i>(已同步到 {safe_text(PromptFileManager.get_path(key))})</i>",
            reply_markup=get_prompts_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_confirm_normal_prompt":
        buffer = UserDataManager.get('prompt_buffer', "")
        if not buffer:
            await query.answer("⚠️ 还没有输入内容。", show_alert=True)
            return
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('prompt_buffer', "")
        await save_runtime_prompt('assistant_prompt', buffer)
        await GlobalRecorder.record_system_op("修改Bot提示词", {"length": len(buffer)})
        await query.message.reply_text(
            f"✅ 助手提示词已更新！共 {len(buffer)} 字。\n<i>(已同步到 {safe_text(PromptFileManager.get_path('assistant_prompt'))})</i>",
            reply_markup=get_main_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_confirm_global_prompt":
        buffer = UserDataManager.get('prompt_buffer', "")
        if not buffer:
            await query.answer("⚠️ 还没有输入内容。", show_alert=True)
            return
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('prompt_buffer', "")
        await save_runtime_prompt('global_prompt_addon', buffer)
        await GlobalRecorder.record_system_op("修改全局追加提示词", {"length": len(buffer)})
        await query.message.reply_text(
            f"✅ 全局追加提示词已更新！共 {len(buffer)} 字。\n<i>(已同步到 {safe_text(PromptFileManager.get_path('global_prompt_addon'))})</i>",
            reply_markup=get_main_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "reset_normal_prompt":
        PromptFileManager.reload_all()
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('prompt_buffer', "")
        await reload_runtime_prompt('assistant_prompt')
        await GlobalRecorder.record_system_op("从文件重载Bot提示词")
        await query.message.reply_text(
            "✅ 助手提示词已从文件重新加载。",
            reply_markup=get_main_menu()
        )

    elif data == "reset_global_prompt":
        PromptFileManager.reload_all()
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('prompt_buffer', "")
        await reload_runtime_prompt('global_prompt_addon')
        await GlobalRecorder.record_system_op("从文件重载全局追加提示词")
        await query.message.reply_text(
            "✅ 全局追加提示词已从文件重新加载。",
            reply_markup=get_main_menu()
        )
    else:
        return _CALLBACK_UNHANDLED


async def _handle_chat_ops_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """会话清空确认、信息查看、导出、热更新与重启回调。"""
    # --- 聊天功能 ---
    if data == "cmd_delete":
        db = await BotMemoryDB.get_instance()
        global_count = len(await db.get_global_messages(10000))
        mirror_count = len(await db.get_chat_messages(current_scope().conversation_id))
        await query.message.edit_text(
            "⚠️ <b>确认重置当前会话的模型上下文吗？</b>\n\n"
            f"历史消息和附件会保留，旧内容不再提供给模型；其他会话不受影响。\n"
            f"📜 保留的会话历史: <b>{global_count}</b> 条\n"
            f"🪞 内部镜像消息: <b>{mirror_count}</b> 条\n\n"
            "不会删除 Provider 配置、.env、提示词文件，token 用量统计（/stats）也会保留。",
            parse_mode=constants.ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🧹 确认重置", callback_data="confirm_clear_memory")],
                [InlineKeyboardButton("🔙 返回主菜单", callback_data="act_main_menu")]
            ])
        )
    elif data == "cmd_info":
        await cmd_show_info(update, context)
    elif data == "cmd_export_all":
        await cmd_export_all(update, context)
    elif data == "cmd_update":
        await cmd_update_system(update, context)
    elif data == "cmd_restart":
        await cmd_restart_system(update, context)
    elif data == "confirm_clear_memory":
        await cmd_delete_chat(update, context)
    elif data in {"cmd_new_chat", "cmd_save", "cmd_list_chats", "cmd_rename_chat"} or data.startswith("load_chat_"):
        await query.answer("请使用 /chats 管理会话。", show_alert=True)
    else:
        return _CALLBACK_UNHANDLED


@conversation_entry()
async def handle_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await check_authorized_user_middleware(update, context):
        return

    from xgent_app.interaction import identity
    from xgent_app.ui_history import is_telegram_shell_callback, telegram_shell_ui
    is_telegram = identity()[0] == 'telegram'

    if str(query.data or '').startswith('q:'):
        with telegram_shell_ui(is_telegram):
            return await handle_queue_callback(update, context, query.data)

    # 停止按钮必须绕过普通菜单/记忆流程，尽快唤醒正在等待的生成或工具任务。
    try:
        data = CallbackDataStore.get(query.data or "")
    except (ConversationError, UiHistoryError) as exc:
        # Reject before acknowledging success, recording the click or mutating
        # any setting. answerCallbackQuery ends Telegram's spinner and shows
        # the reason without sending a new chat message or editing the old card.
        await query.answer(str(exc), show_alert=True, cache_time=0)
        return
    if data.startswith('webban:'):
        from xgent_app.web_access import WebAccess
        access=globals().get('_web_access_control') or WebAccess(lambda:BotMemoryDB.get_instance())
        await access.initialize()
        await access.handle('unblock',{'incident':data.split(':',1)[1],'confirm':True})
        await query.answer('已解除 IP 和设备封禁；再次访问仍需登录。')
        await query.message.edit_reply_markup(reply_markup=None)
        await GlobalRecorder.record_system_op('已解除网页陌生访问的 IP 和设备封禁')
        return
    if data == 'act_stop_generation' or data.startswith('act_stop_generation:'):
        from xgent_app.stop_targets import active_target
        target = data.split(':', 2)
        run_id = target[1] if len(target) > 1 else ''
        ref = target[2] if len(target) > 2 else None
        accepted = await get_conversations().request_stop(run_id, reason='stop_button') if run_id and (
            ref is None or active_target(run_id, ref)) else False
        await query.answer('已收到停止请求' if accepted else '该回合已结束，停止按钮已失效。')
        return

    if data.startswith(('present_usage:', 'present_output:')):
        await UserDataManager.init()
        await _handle_presentation_callback(update, context, data)
        return

    if data.startswith('conv_') or data in {'cmd_new_chat', 'cmd_list_chats', 'cmd_rename_chat'}:
        await query.answer()
        with telegram_shell_ui(is_telegram):
            await handle_conversation_action(update, context, data)
        return

    if data == 'cmd_compress':
        await query.answer()
        await cmd_compress(update, context)
        return

    if data.startswith('retry_compress:'):
        await query.answer()
        await run_context_compression(update, context, retry_job_id=data.split(':', 1)[1])
        return

    if data == "act_finish_text_stitch":
        await UserDataManager.init()
        await finish_text_conversation(update, context)
        return

    if data == "act_cancel_text_stitch":
        await UserDataManager.init()
        await cancel_text_conversation(update,context)
        return

    # ask 协议表单：选项切换 / 自定义或密钥录入 / 提交 / 取消。
    # 早于菜单流程处理：草稿切换是高频操作，不该走 record_button_click 刷屏。
    if data.split(":", 1)[0] in ("asks", "askm", "asko", "askk", "askd", "askx"):
        await UserDataManager.init()
        await _dispatch_ask_callback(update, context, data)
        return

    await UserDataManager.init()
    await query.answer()
    
    # 全局模式下记录按钮点击
    await GlobalRecorder.record_button_click(data, update.effective_chat.id)
    
    with telegram_shell_ui(is_telegram and is_telegram_shell_callback(data)):
        try:
            for _handler in (
                _handle_main_menu_callback,
                _handle_credentials_and_search_callback,
                _handle_memory_and_modes_callback,
                _handle_web_chat_callback,
                _handle_runtime_params_callback,
                _handle_prompts_callback,
                _handle_provider_callback,
                _handle_chat_ops_callback,
            ):
                if await _handler(update, context, query, data) is not _CALLBACK_UNHANDLED:
                    break
            else:
                # 没有任何分支命中。最常见的原因是重启后旧按钮里的短 ID 已经从
                # 内存映射表里消失（CallbackDataStore 是纯内存的）。以前这里
                # 直接静默结束：转圈已经被 query.answer() 清掉了，用户看到的是
                # 一个"点了但什么都没发生"的按钮。
                logger.warning(f"未识别的 callback data: {data!r}")
                await query.answer(
                    "这个按钮已失效（可能是重启前的旧消息）。请重新打开菜单。",
                    show_alert=True,
                )

        except UiHistoryError as e:
            await query.answer(str(e), show_alert=True)
        except Exception as e:
            logger.error(redact_sensitive_text(f"Callback Error: {e}\n{traceback.format_exc()}"))
            await query.message.reply_text("操作失败，请稍后重试。")

# --- ☆ 文档消息处理 ☆ ---
