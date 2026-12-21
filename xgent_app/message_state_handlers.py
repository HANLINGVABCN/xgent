"""Text configuration state-machine handlers extracted from messages.py."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, constants
from telegram.ext import ContextTypes


async def handle_state_text_input(
    ns: Dict[str, Any],
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    state: Any,
    text: str,
) -> bool:
    """Handle all non-IDLE text management states. Returns True if consumed."""
    user_data_manager = ns['UserDataManager']
    bot_state = ns['BotState']
    global_recorder = ns['GlobalRecorder']
    safe_text = ns['safe_text']
    logger = ns['logger']

    if state == bot_state.RENAME_CHAT:
        pending = user_data_manager.get('temp_conversation_rename') or {}
        scope = ns['current_scope']()
        if pending.get('conversation_id') != scope.conversation_id or pending.get('generation') != scope.generation:
            user_data_manager.set('state', bot_state.IDLE)
            user_data_manager.set('temp_conversation_rename', None)
            await update.message.reply_text('重命名操作已过期，请重新打开 /chats；本条输入未提交给模型。')
            return True
        from xgent_app.ui_history import restore_ui_binding, saved_ui_binding
        with restore_ui_binding(pending.get('ui_binding')):
            try:
                if text.lower() == 'cancel':
                    user_data_manager.set('state', bot_state.IDLE)
                    user_data_manager.set('temp_conversation_rename', None)
                    await ns['show_conversation_menu'](update, context, message=pending.get('message'), notice='已取消重命名。')
                    return True
                try:
                    await ns['get_conversations']().manage('rename', pending['conversation_id'], text.strip())
                except ns['ConversationError'] as exc:
                    await ns['edit_conversation_card'](
                        update,
                        context,
                        f'🗂 {safe_text(scope.name)} · {scope.conversation_id[:6]}\n{safe_text(str(exc))}\n请重新输入，或 cancel 取消。',
                        InlineKeyboardMarkup([[InlineKeyboardButton('🔙 返回', callback_data='conv_cancel_rename')]]),
                        message=pending.get('message'),
                    )
                    return True
                user_data_manager.set('state', bot_state.IDLE)
                user_data_manager.set('temp_conversation_rename', None)
                await global_recorder.record_system_op('会话已重命名', {'conversation_id': pending['conversation_id'], 'ui_only': True})
                await ns['show_conversation_menu'](update, context, message=pending.get('message'), notice='🏷️ 会话已重命名。')
                return True
            finally:
                pending['ui_binding'] = saved_ui_binding()

    if state == bot_state.SET_UPDATE_TOKEN:
        await ns['handle_update_token_input'](update, context, text)
        return True

    # 取消操作
    if text.lower() == 'cancel' and state != bot_state.IDLE:
        user_data_manager.set('state', bot_state.IDLE)
        user_data_manager.set('pending_update_zip_url', "")
        user_data_manager.set('editing_prompt_key', "")
        user_data_manager.set('prompt_buffer', "")
        user_data_manager.set('command_blacklist_buffer', "")
        user_data_manager.set('memory_buffer', "")
        user_data_manager.set('provider_import_mode', None)
        user_data_manager.set('mcp_import_mode', None)
        user_data_manager.set('editing_provider', None)
        await update.message.reply_text(
            "🚫 操作已取消。",
            reply_markup=ns['get_main_menu'](),
        )
        return True

    # --- 状态机处理 ---
    if state == bot_state.IMPORT_MCP_CONFIG:
        from xgent_app.mcp_commands import handle_mcp_import_payload
        await handle_mcp_import_payload(update, text, ns, source_label="文本")
        return True

    if state == bot_state.IMPORT_PROVIDER_CONFIG:
        status_msg = await update.message.reply_text("📥 正在校验并导入提供商配置...")
        try:
            providers, defaults = ns['parse_provider_config_import'](text.encode('utf-8'))
            import_mode = user_data_manager.get('provider_import_mode')
            if import_mode not in {'merge', 'replace'}:
                raise ValueError('请先选择合并导入或覆盖导入')
            result = await ns['apply_provider_config_import'](providers, defaults, import_mode)
            user_data_manager.set('state', bot_state.IDLE)
            user_data_manager.set('provider_import_mode', None)
            restored = '、'.join(result['restored_defaults']) or '无'
            skipped = (
                f"\n⚠️ 未恢复：{'、'.join(result['skipped_defaults'])}（提供商或模型不存在）"
                if result['skipped_defaults'] else ''
            )
            dangling = (
                f"\n🧹 已清空失效选择：{'、'.join(result['cleared_dangling'])}（原模型已不在新配置中，请重新选择）"
                if result.get('cleared_dangling') else ''
            )
            await global_recorder.record_system_op(
                "通过文本导入提供商配置",
                {
                    'count': result['count'],
                    'added': result['added'],
                    'overwritten': result['overwritten'],
                    'removed': result['removed'],
                    'mode': result['mode'],
                },
            )
            mode_label = '覆盖导入' if result['mode'] == 'replace' else '合并导入'
            removed_line = f"删除旧提供商：{result['removed']} 个\n" if result['mode'] == 'replace' else ''
            await status_msg.edit_text(
                f"✅ 提供商配置导入完成。\n"
                f"方式：{mode_label}\n"
                f"新增：{result['added']} 个\n"
                f"更新同名：{result['overwritten']} 个\n"
                f"{removed_line}"
                f"默认项：{safe_text(restored)}{safe_text(skipped)}{safe_text(dangling)}",
                reply_markup=ns['get_providers_menu'](),
                parse_mode=constants.ParseMode.HTML,
            )

            await global_recorder.record_system_message(
                f"✅ 已成功通过文本导入 {result['count']} 个提供商配置（方式：{mode_label}，新增 {result['added']} 个，更新 {result['overwritten']} 个）。",
                update.effective_chat.id,
            )
        except ValueError as e:
            await status_msg.edit_text(
                f"❌ 导入失败：{safe_text(await global_recorder.record_error(e, update.effective_chat.id, source='message_handler'))}\n\n请重新发送完整 JSON，或发送 cancel 取消。",
                parse_mode=constants.ParseMode.HTML,
            )
        except Exception as e:
            logger.exception("Provider config text import failed")
            await status_msg.edit_text(
                f"❌ 导入失败：{safe_text(await global_recorder.record_error(e, update.effective_chat.id, source='message_handler'))}",
                parse_mode=constants.ParseMode.HTML,
            )
        return True

    if state == bot_state.SET_SEARCH_KEY:
        api_key = text.strip()
        if not api_key:
            await update.message.reply_text("⚠️ API Key 不能为空。请重新发送，或发送 cancel 取消。")
            return True
        try:
            await asyncio.to_thread(ns['persist_search_api_key'], api_key)
        except Exception as e:
            logger.exception("保存搜索 API Key 失败")
            await update.message.reply_text(
                f"❌ 保存失败：<code>{safe_text(await global_recorder.record_error(e, update.effective_chat.id, source='message_handler'))}</code>",
                parse_mode=constants.ParseMode.HTML,
            )
            return True

        user_data_manager.set('state', bot_state.IDLE)
        masked_key = ns['mask_search_api_key'](api_key)
        await global_recorder.record_system_op(
            "保存搜索 API Key",
            {"masked": masked_key},
            update.effective_chat.id,
        )
        status_msg = await update.message.reply_text(
            f"✅ 已保存 <code>{safe_text(masked_key)}</code>，正在验证...",
            parse_mode=constants.ParseMode.HTML,
        )
        try:
            result = await ns['run_search']("hello world\nmax: 1", ns['BotConfig'].TAVILY_API_KEY)
        except Exception as e:
            logger.exception("搜索 Key 验证失败")
            result = {"success": False, "output": await global_recorder.record_error(e, update.effective_chat.id, source='message_handler')}
        if result.get('success'):
            await status_msg.edit_text(
                "✅ 搜索 API Key 已保存并验证通过。\n"
                "Agent 现在可以使用 search-x 联网搜索、fetch-x 抓取网页正文了。",
                reply_markup=ns['get_search_settings_menu'](),
            )
        else:
            await status_msg.edit_text(
                "⚠️ Key 已保存，但验证未通过：\n"
                f"<code>{safe_text(str(result.get('output') or '')[:600])}</code>\n\n"
                "请检查 Key 是否正确，或稍后用“测试搜索”重试。",
                reply_markup=ns['get_search_settings_menu'](),
                parse_mode=constants.ParseMode.HTML,
            )
        return True

    if state == bot_state.SET_WEB_PASSWORD:
        try:
            await ns['persist_web_password'](text.strip())
        except ValueError as e:
            await update.message.reply_text(f"⚠️ {e}。请重新发送，或发送 cancel 取消。")
            return True
        user_data_manager.set('state', bot_state.IDLE)
        await global_recorder.record_system_op("设置 Web 访问密码")
        note = await ns['apply_web_config_change'](context.application)
        await update.message.reply_text(
            ns['build_web_text']() + (f"\n\n{note}" if note else ""),
            reply_markup=ns['get_web_menu'](),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.SET_WEB_PORT:
        try:
            port = ns['parse_web_port'](text)
        except ValueError:
            await update.message.reply_text(
                f"⚠️ 请输入 {ns['MIN_WEB_PORT']}-{ns['MAX_WEB_PORT']} 之间的端口号。"
            )
            return True
        user_data_manager.set('web_port', port)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('web_port', port)
        await global_recorder.record_system_op(f"设置 Web 端口: {port}")
        note = await ns['apply_web_config_change'](context.application)
        await update.message.reply_text(
            ns['build_web_text']() + (f"\n\n{note}" if note else ""),
            reply_markup=ns['get_web_menu'](),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.SET_WEB_PUBLIC_URL:
        try:
            url = ns['normalize_web_public_url'](text)
        except ValueError:
            await update.message.reply_text(
                "⚠️ 地址必须以 https:// 开头。\n"
                "Telegram 的内嵌网页按钮只接受 HTTPS 地址。"
            )
            return True
        user_data_manager.set('web_public_url', url)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('web_public_url', url)
        await global_recorder.record_system_op("设置 Web 公开地址", {"url": url})
        await update.message.reply_text(
            ns['build_web_text'](),
            reply_markup=ns['get_web_menu'](),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.SET_PROMPT:
        current_buffer = user_data_manager.get('prompt_buffer', "")
        current_buffer = current_buffer + "\n" + text if current_buffer else text
        user_data_manager.set('prompt_buffer', current_buffer)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成输入", callback_data="act_confirm_normal_prompt")]
        ])
        await update.message.reply_text(
            f"📥 收到！(当前累计 {len(current_buffer)} 字)\n继续发送或点完成。",
            reply_markup=kb,
        )
        return True

    if state == bot_state.SET_GLOBAL_PROMPT:
        current_buffer = user_data_manager.get('prompt_buffer', "")
        current_buffer = current_buffer + "\n" + text if current_buffer else text
        user_data_manager.set('prompt_buffer', current_buffer)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成输入", callback_data="act_confirm_global_prompt")]
        ])
        await update.message.reply_text(
            f"📥 收到！(当前累计 {len(current_buffer)} 字)\n继续发送或点完成。",
            reply_markup=kb,
        )
        return True

    if state == bot_state.SET_ANY_PROMPT:
        prompt_key = ns['get_editing_prompt_key'](state)
        current_buffer = user_data_manager.get('prompt_buffer', "")
        separator = "\n---\n" if prompt_key == 'unauthorized_reply_messages' else "\n"
        current_buffer = current_buffer + separator + text if current_buffer else text
        user_data_manager.set('prompt_buffer', current_buffer)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成输入", callback_data=f"act_confirm_prompt:{prompt_key}")]
        ])
        if prompt_key == 'unauthorized_reply_messages':
            reply_text = (
                f"📥 收到！当前累计 {len(current_buffer)} 字。\n"
                "未授权回复语录可以一次发送一条并多次发送；也可以一次发送多条，"
                "条目之间用独立一行三个横杠 --- 分隔。最后点完成。"
            )
        else:
            reply_text = f"📥 收到！(当前累计 {len(current_buffer)} 字)\n继续发送或点完成。"
        await update.message.reply_text(reply_text, reply_markup=kb)
        return True

    if state == bot_state.SET_COMMAND_BLACKLIST:
        current_buffer = user_data_manager.get('command_blacklist_buffer', "")
        current_buffer = current_buffer + "\n" + text if current_buffer else text
        user_data_manager.set('command_blacklist_buffer', current_buffer)
        parsed_count = len(ns['AgentCommandBlacklist'].parse_user_input(current_buffer))
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成添加", callback_data="act_confirm_command_blacklist")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_command_blacklist")],
        ])
        await update.message.reply_text(
            f"📥 收到！当前累计 {parsed_count} 条可用黑名单。\n"
            "可以继续发送；批量内容每条一行，或用独立一行三个横杠 --- 分隔。最后点完成。",
            reply_markup=kb,
        )
        return True

    if state == bot_state.SET_MEMORY:
        current_buffer = user_data_manager.get('memory_buffer', "")
        current_buffer = current_buffer + "\n" + text if current_buffer else text
        user_data_manager.set('memory_buffer', current_buffer)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ 完成并保存", callback_data="act_confirm_memory")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_memory")],
        ])
        await update.message.reply_text(
            f"📥 收到！当前累计 {len(current_buffer)} 字。\n"
            "可继续发送下一段，会自动拼接为一条；全部发完后点完成并保存。",
            reply_markup=kb,
        )
        return True

    if state == bot_state.SET_AI_TIMEOUT:
        try:
            timeout_val = ns['parse_timeout_seconds'](text, minimum=1)
        except ValueError:
            await update.message.reply_text("⚠️ 请输入秒数，例如 45、180、300s。")
            return True
        user_data_manager.set('stream_timeout', timeout_val)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('stream_timeout', timeout_val)
        ns['PortalManager'].clear_all()
        fmt_timeout = ns['_fmt_timeout'](timeout_val)
        await global_recorder.record_system_op(f"设置 AI 回复超时: {fmt_timeout}")
        await update.message.reply_text(
            f"✅ AI回复超时已设为 {fmt_timeout}。",
            reply_markup=ns['get_timeout_settings_menu'](),
        )
        return True

    if state == bot_state.SET_COMMAND_TIMEOUT:
        min_cmd_timeout = ns['MIN_AGENT_COMMAND_TIMEOUT']
        try:
            timeout_val = ns['parse_timeout_seconds'](text, minimum=min_cmd_timeout)
        except ValueError:
            await update.message.reply_text(
                f"⚠️ 请输入不小于 {min_cmd_timeout} 的秒数，"
                "例如 90、300、600s。"
            )
            return True
        user_data_manager.set('agent_command_timeout', timeout_val)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('agent_command_timeout', timeout_val)
        fmt_cmd_timeout = ns['_fmt_command_timeout'](timeout_val)
        await global_recorder.record_system_op(f"设置命令等待窗口: {fmt_cmd_timeout}")
        await update.message.reply_text(
            f"✅ 命令等待窗口已设为 {fmt_cmd_timeout}。",
            reply_markup=ns['get_timeout_settings_menu'](),
        )
        return True

    if state == bot_state.SET_AUTO_RETRY_MAX_ATTEMPTS:
        try:
            attempts = ns['parse_auto_retry_max_attempts'](text)
        except ValueError as exc:
            await update.message.reply_text(f"⚠️ {exc}，例如 3、5次。")
            return True
        user_data_manager.set('auto_retry_max_attempts', attempts)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('auto_retry_max_attempts', attempts)
        await global_recorder.record_system_op(f"设置报错自动重试次数: {attempts} 次")
        await update.message.reply_text(
            ns['build_auto_retry_settings_text'](),
            reply_markup=ns['get_auto_retry_settings_menu'](),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.SET_AUTO_RETRY_KEYWORDS:
        keywords = ns['normalize_auto_retry_keywords'](text, default="")
        user_data_manager.set('auto_retry_keywords', keywords)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('auto_retry_keywords', keywords)
        await global_recorder.record_system_op(f"设置报错自动重试关键词: {keywords or '（空）'}")
        await update.message.reply_text(
            ns['build_auto_retry_settings_text'](),
            reply_markup=ns['get_auto_retry_settings_menu'](),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.SET_AGENT_MAX_ITERATIONS:
        min_iters = ns['MIN_AGENT_MAX_ITERATIONS']
        try:
            iterations = ns['parse_agent_max_iterations'](text)
        except ValueError:
            await update.message.reply_text(
                f"⚠️ 请输入不小于 {min_iters} 的轮数，"
                "例如 8、15、25轮。"
            )
            return True
        user_data_manager.set('agent_max_iterations', iterations)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('agent_max_iterations', iterations)
        fmt_iters = ns['_fmt_agent_max_iterations'](iterations)
        await global_recorder.record_system_op(f"设置 Agent 最大轮数: {fmt_iters}")
        await update.message.reply_text(
            f"✅ Agent最大轮数已设为 {fmt_iters}。",
            reply_markup=ns['get_timeout_settings_menu'](),
        )
        return True

    if state == bot_state.SET_IDLE_MESSAGE_INTERVAL:
        try:
            interval = ns['parse_idle_message_interval'](text)
        except ValueError:
            await update.message.reply_text(
                "⚠️ 请输入有效的时间，例如 90m、2h、3天、7200s；发送 0、∞ 或 关闭 可停用。"
            )
            return True
        user_data_manager.set('idle_message_interval', interval)
        user_data_manager.set('state', bot_state.IDLE)
        await user_data_manager.save_config('idle_message_interval', interval)
        fmt_interval = ns['_fmt_idle_message_interval'](interval)
        await global_recorder.record_system_op(f"设置空闲提醒间隔: {fmt_interval}")
        await update.message.reply_text(
            f"✅ 空闲提醒间隔已设为 {fmt_interval}。",
            reply_markup=ns['get_timeout_settings_menu'](),
        )
        return True

    if state == bot_state.SET_GLOBAL_DEPTH:
        if text.isdigit() and int(text) >= 1:
            depth = int(text)
            user_data_manager.set('global_depth', depth)
            user_data_manager.set('state', bot_state.IDLE)
            await user_data_manager.save_config('global_depth', depth)
            await global_recorder.record_system_op(f"设置记忆深度: {depth}")
            await update.message.reply_text(
                f"✅ 记忆深度已设为 {depth} 条。",
                reply_markup=ns['get_timeout_settings_menu'](),
            )
        else:
            await update.message.reply_text("⚠️ 请输入大于 0 的数字。")
        return True

    if state == bot_state.SET_SMART_MATCH:
        if text.isdigit() and int(text) >= 0:
            pct = int(text)
            user_data_manager.set('smart_match_threshold', pct)
            user_data_manager.set('state', bot_state.IDLE)
            await user_data_manager.save_config('smart_match_threshold', pct)
            await global_recorder.record_system_op(f"设置智能匹配阈值: {pct}%")
            await update.message.reply_text(
                f"✅ 智能匹配阈值已设为 {pct}%。",
                reply_markup=ns['get_timeout_settings_menu'](),
            )
        else:
            await update.message.reply_text("⚠️ 请输入不小于 0 的数字。")
        return True

    if state in (bot_state.SET_PRICE_MODEL, bot_state.SET_MERGE_MAP):
        if await ns['handle_price_table_state'](update, context, text):
            return True

    if state == bot_state.ADD_PROV_NAME:
        providers = user_data_manager.get('providers', {})
        if text in providers:
            await update.message.reply_text("⚠️ 该名称已存在，请更换。")
            return True
        if len(text) > 20:
            await update.message.reply_text("⚠️ 名字太长了。最多20个字符。")
            return True
        user_data_manager.set('temp_prov_name', text)

        preset_url = user_data_manager.get('temp_prov_url')
        api_format = user_data_manager.get('temp_prov_format', 'openai')
        if preset_url:
            user_data_manager.set('state', bot_state.ADD_PROV_KEY)
            await update.message.reply_text(
                f"🔑 <b>请输入 API Key</b>\n\n"
                f"提供商名称: <b>{safe_text(text)}</b>\n"
                f"接口模式: <b>{safe_text(ns['get_provider_mode_label'](api_format, preset_url))}</b>\n"
                f"Base URL: <code>{safe_text(preset_url)}</code>\n"
                f"请求形式: <code>{safe_text(ns['get_provider_request_hint'](api_format, preset_url))}</code>\n\n"
                f"{safe_text(ns['get_provider_key_hint'](api_format, preset_url))}",
                parse_mode=constants.ParseMode.HTML,
            )
        else:
            user_data_manager.set('state', bot_state.ADD_PROV_URL)
            await update.message.reply_text(
                "🔗 <b>请输入兼容接口的 Base URL</b>\n\n"
                "这一项用于 <b>OpenAI 兼容</b> 提供商。\n"
                "常见示例：\n"
                "• 深求: <code>https://api.deepseek.com/v1</code>\n"
                "• 魔塔社区: <code>https://api-inference.modelscope.cn/v1</code>\n"
                "• 月之暗面: <code>https://api.moonshot.cn/v1</code>\n"
                "• 其他兼容接口: <code>https://example.com/v1</code>\n\n"
                "⚠️ <b>填 URL 输到 /v1 就行</b>，不需要加模型名\n"
                "实际请求路径例如：\n"
                "<code>https://api.openai.com/v1/chat/completions</code>\n"
                "<i>↑ /chat/completions 部分由 系统自动拼接</i>",
                parse_mode=constants.ParseMode.HTML,
            )
        return True

    if state == bot_state.ADD_PROV_URL:
        try:
            text, url_warning = ns['validate_provider_base_url'](text)
        except ValueError as exc:
            await update.message.reply_text(f"⚠️ {exc}")
            return True
        if url_warning:
            await update.message.reply_text(url_warning)
        user_data_manager.set('temp_prov_url', text)
        user_data_manager.set('state', bot_state.ADD_PROV_KEY)
        api_format = user_data_manager.get('temp_prov_format', 'openai_compatible')
        await update.message.reply_text(
            f"🔑 <b>请输入 API Key</b>\n\n"
            f"接口模式: <b>{safe_text(ns['get_provider_mode_label'](api_format, text))}</b>\n"
            f"Base URL: <code>{safe_text(text)}</code>\n"
            f"请求形式: <code>{safe_text(ns['get_provider_request_hint'](api_format, text))}</code>\n\n"
            f"{safe_text(ns['get_provider_key_hint'](api_format, text))}\n\n"
            f"💡 支持填写多个 Key，用英文逗号 <code>,</code> 隔开即可轮询调用，空格会被自动忽略。",
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.ADD_PROV_KEY:
        name = user_data_manager.get('temp_prov_name')
        url = user_data_manager.get('temp_prov_url')
        api_format = user_data_manager.get('temp_prov_format', 'openai')
        text = ','.join(ns['parse_api_keys'](text))
        providers = user_data_manager.get('providers', {})
        providers[name] = {'base_url': url, 'api_key': text, 'models': [], 'api_format': api_format}
        db = await ns['BotMemoryDB'].get_instance()
        await db.save_provider(name, url, text, [], api_format=api_format)
        await user_data_manager.reload_providers()
        user_data_manager.set('state', bot_state.IDLE)
        user_data_manager.set('temp_prov_format', None)
        await global_recorder.record_system_op(f"添加Provider: {name}", {"base_url": url, "format": api_format})

        format_label = ns['get_provider_mode_label'](api_format, url)
        await update.message.reply_text(
            f"🎉 提供商 <b>{safe_text(name)}</b> 已保存。\n"
            f"🔗 {safe_text(url)}\n"
            f"📌 模式: {safe_text(format_label)}",
            reply_markup=ns['get_providers_menu'](),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.EDIT_PROV_NAME:
        old_name = user_data_manager.get('editing_provider')
        new_name = text.strip()
        providers = user_data_manager.get('providers', {}) or {}
        if not old_name or old_name not in providers:
            user_data_manager.set('state', bot_state.IDLE)
            user_data_manager.set('editing_provider', None)
            await update.message.reply_text("⚠️ 原提供商不存在，请重新打开提供商菜单。", reply_markup=ns['get_providers_menu']())
            return True
        if not new_name or len(new_name) > 20 or any(ord(ch) < 32 for ch in new_name):
            await update.message.reply_text("⚠️ 名称不能为空、最多 20 个字符，且不能包含控制字符。请重新发送。")
            return True
        if new_name != old_name and new_name in providers:
            await update.message.reply_text("⚠️ 该名称已存在，请换一个名称。")
            return True
        if new_name == old_name:
            user_data_manager.set('state', bot_state.IDLE)
            user_data_manager.set('editing_provider', new_name)
            await update.message.reply_text("✅ 名称未改变。", reply_markup=ns['get_provider_detail_menu'](new_name))
            return True

        db = await ns['BotMemoryDB'].get_instance()
        try:
            await db.rename_provider(old_name, new_name)
        except ValueError as e:
            await update.message.reply_text(
                f"⚠️ {safe_text(await global_recorder.record_error(e, update.effective_chat.id, source='message_handler'))}",
                parse_mode=constants.ParseMode.HTML,
            )
            return True
        ns['PortalManager'].remove_portal(old_name)
        if user_data_manager.get('active_provider_key') == old_name:
            user_data_manager.set('active_provider_key', new_name)
        if user_data_manager.get('default_media_provider_key') == old_name:
            user_data_manager.set('default_media_provider_key', new_name)
        await user_data_manager.reload_providers()
        user_data_manager.set('editing_provider', new_name)
        user_data_manager.set('state', bot_state.IDLE)
        await global_recorder.record_system_op(
            f"重命名Provider: {old_name} -> {new_name}",
            {'old_name': old_name, 'new_name': new_name},
        )
        await update.message.reply_text(
            f"✅ 提供商已重命名为 <b>{safe_text(new_name)}</b>。",
            reply_markup=ns['get_provider_detail_menu'](new_name),
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.EDIT_PROV_KEY:
        p = user_data_manager.get('editing_provider')
        text = ','.join(ns['parse_api_keys'](text))
        providers = user_data_manager.get('providers', {})
        if p and p in providers:
            providers[p]['api_key'] = text
            prov = providers[p]
            db = await ns['BotMemoryDB'].get_instance()
            await db.save_provider(
                p,
                prov['base_url'],
                text,
                prov.get('models', []),
                api_format=prov.get('api_format', 'openai'),
            )
            await global_recorder.record_system_op(f"更新Provider API Key: {p}")
            ns['PortalManager'].remove_portal(p)
        user_data_manager.set('state', bot_state.IDLE)
        await update.message.reply_text(
            "✅ 新的 Key 已更新。",
            reply_markup=ns['get_provider_detail_menu'](p),
        )
        return True

    if state == bot_state.EDIT_PROV_URL:
        p = user_data_manager.get('editing_provider')
        providers = user_data_manager.get('providers', {})
        try:
            text, url_warning = ns['validate_provider_base_url'](text)
        except ValueError as exc:
            await update.message.reply_text(f"⚠️ {exc}")
            return True
        if url_warning:
            await update.message.reply_text(url_warning)
        if p and p in providers:
            providers[p]['base_url'] = text
            prov = providers[p]
            db = await ns['BotMemoryDB'].get_instance()
            await db.save_provider(
                p,
                text,
                prov['api_key'],
                prov.get('models', []),
                api_format=prov.get('api_format', 'openai'),
            )
            await global_recorder.record_system_op(f"更新Provider URL: {p}", {"new_url": text})
        user_data_manager.set('state', bot_state.IDLE)
        await update.message.reply_text(
            "✅ 新的 URL 已更新。",
            reply_markup=ns['get_provider_detail_menu'](p),
        )
        return True

    if state == bot_state.ADD_MODEL_MANUAL:
        p = user_data_manager.get('editing_provider')
        providers = user_data_manager.get('providers', {})
        if p and p in providers:
            model_names = ns['parse_manual_model_names'](text)
            if not model_names:
                await update.message.reply_text(
                    "⚠️ 没读到模型代号。可以输入一个模型，或用英文逗号 <code>,</code> 批量分隔。",
                    parse_mode=constants.ParseMode.HTML,
                )
                return True

            if 'models' not in providers[p]:
                providers[p]['models'] = []
            existing_models = providers[p]['models']
            added_models: List[str] = []
            skipped_models: List[str] = []
            for model_name in model_names:
                if model_name in existing_models:
                    skipped_models.append(model_name)
                    continue
                existing_models.append(model_name)
                added_models.append(model_name)

            if added_models:
                db = await ns['BotMemoryDB'].get_instance()
                await db.update_provider_models(p, existing_models)
                await global_recorder.record_system_op(
                    f"手动添加模型: {', '.join(added_models)}",
                    {
                        "provider": p,
                        "count": len(added_models),
                        "skipped_existing": skipped_models,
                    },
                )
            user_data_manager.set('state', bot_state.IDLE)
            kb = ns['build_saved_models_keyboard'](p)
            if added_models:
                added_preview = "、".join(safe_text(name) for name in added_models[:8])
                if len(added_models) > 8:
                    added_preview += f" 等 {len(added_models)} 个"
                reply_text = f"✅ 已记住 {len(added_models)} 个模型: {added_preview}"
                if skipped_models:
                    reply_text += f"\nℹ️ 已跳过 {len(skipped_models)} 个重复模型。"
            else:
                reply_text = "ℹ️ 这些模型以前都保存过了。"
            reply_text += ns['format_fetch_status_note'](p, compact=True)
            await update.message.reply_text(
                reply_text,
                reply_markup=kb,
                parse_mode=constants.ParseMode.HTML,
            )
        return True

    if state == bot_state.SEARCH_SAVED:
        user_data_manager.set('temp_saved_filter', text)
        user_data_manager.set('temp_page', 1)
        user_data_manager.set('state', bot_state.IDLE)
        pname = user_data_manager.get('temp_viewing_prov')
        providers = user_data_manager.get('providers', {})
        if not pname or pname not in providers:
            await update.message.reply_text(
                "⚠️ 已保存模型列表已失效，请重新选择提供商。",
                reply_markup=ns['get_providers_menu'](),
            )
            return True
        title, kb = ns['build_saved_models_view'](pname)
        await update.message.reply_text(
            title,
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML,
        )
        return True

    if state == bot_state.SEARCH_FETCHED:
        user_data_manager.set('temp_filter', text)
        user_data_manager.set('temp_page', 1)
        user_data_manager.set('state', bot_state.IDLE)
        pname = user_data_manager.get('temp_viewing_prov')
        title, kb = ns['build_fetched_models_view'](pname)
        await update.message.reply_text(title, reply_markup=kb)
        return True

    return False
