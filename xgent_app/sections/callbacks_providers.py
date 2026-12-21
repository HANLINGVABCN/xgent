# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

# 未命中当前回调域的哨兵值：允许域处理器内任意提前 `return` 表示已处理。
_CALLBACK_UNHANDLED = object()


async def _handle_provider_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, query: Any, data: str):
    """Provider 渠道管理、模型列表拉取、模型选择与翻页回调。"""
    # --- Provider 管理 ---
    if data == "menu_providers":
        if UserDataManager.get('state') == BotState.IMPORT_PROVIDER_CONFIG:
            UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('provider_import_mode', None)
        await UserDataManager.reload_providers()
        await query.message.edit_text(
            "🔌 <b>提供商管理</b>\n\n"
            "这里管理连接信息，也管理每个提供商下面保存的模型列表。\n"
            "默认对话模型 / 媒体模型 请到【默认模型】里单独选择。",
            reply_markup=get_providers_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "export_provider_config":
        await send_provider_config_export(update, context)

    elif data == "import_provider_config":
        UserDataManager.set('state', BotState.IDLE)
        UserDataManager.set('provider_import_mode', None)
        await query.message.edit_text(
            "📥 <b>选择导入方式</b>\n\n"
            "➕ <b>合并导入</b>\n"
            "同名提供商覆盖，文件中没有的现有提供商继续保留。\n\n"
            "♻️ <b>覆盖导入</b>\n"
            "先删除全部现有提供商，再完全按导入文件重建。\n"
            "未包含在文件中的提供商会被删除。",
            parse_mode=constants.ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ 合并导入", callback_data="provider_import_mode_merge")],
                [InlineKeyboardButton("♻️ 覆盖导入", callback_data="provider_import_mode_replace")],
                [InlineKeyboardButton("🔙 返回", callback_data="menu_providers")]
            ])
        )

    elif data in {"provider_import_mode_merge", "provider_import_mode_replace"}:
        import_mode = 'replace' if data.endswith('_replace') else 'merge'
        UserDataManager.set('provider_import_mode', import_mode)
        UserDataManager.set('state', BotState.IMPORT_PROVIDER_CONFIG)
        mode_label = '覆盖导入' if import_mode == 'replace' else '合并导入'
        mode_note = (
            "⚠️ 覆盖导入会删除文件中没有的现有提供商。\n"
            if import_mode == 'replace'
            else "同名提供商会更新，其他现有提供商会保留。\n"
        )
        await query.message.edit_text(
            f"📥 <b>{mode_label}</b>\n\n"
            "💡 <b>支持两种导入方式</b>：\n"
            "1️⃣ <b>发送文件</b>：直接发送导出的 .json 文件\n"
            "2️⃣ <b>粘贴文本</b>：复制 JSON 内容，直接发送为文本消息\n\n"
            f"{mode_note}"
            "✅ <b>优势</b>：文本方式不受 Telegram 文件大小限制，适合大型配置。\n\n"
            "只有有效的默认模型选择才会恢复。\n"
            "配置内含 API Key，请仅在私聊中操作。\n\n"
            "发送 <code>cancel</code> 可取消。",
            parse_mode=constants.ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 重新选择方式", callback_data="import_provider_config")],
                [InlineKeyboardButton("取消导入", callback_data="menu_providers")]
            ])
        )

    elif data == "menu_default_models":
        await query.message.edit_text(
            "🎯 <b>默认模型</b>\n\n"
            f"💬 对话模型: <b>{safe_text(format_model_target_summary('chat'))}</b>\n"
            f"🖼️ 媒体模型: <b>{safe_text(format_model_target_summary('media'))}</b>\n\n"
            "这里只负责选择默认模型。\n"
            "新增 / 删除 / 联网获取模型，请去【提供商】里管理。",
            reply_markup=get_default_model_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "target_chat_models":
        UserDataManager.set('temp_model_target', 'chat')
        await query.message.edit_text(
            "💬 <b>选择默认对话模型</b>\n\n"
            f"当前设置: <b>{safe_text(format_model_target_summary('chat'))}</b>\n\n"
            "先挑一个提供商。",
            reply_markup=get_default_model_provider_menu('chat'),
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "target_media_models":
        UserDataManager.set('temp_model_target', 'media')
        await query.message.edit_text(
            "🖼️ <b>选择默认媒体模型</b>\n\n"
            f"当前设置: <b>{safe_text(format_model_target_summary('media'))}</b>\n\n"
            "先挑一个提供商。",
            reply_markup=get_default_model_provider_menu('media'),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("pick_model_provider_"):
        _, _, _, target, provider_name = data.split("_", 4)
        providers = UserDataManager.get('providers', {})
        if provider_name not in providers:
            await query.answer("⚠️ 找不到这个提供商", show_alert=True)
            return
        kb = build_model_selection_keyboard(provider_name, target)
        await query.message.edit_text(
            f"📚 <b>{safe_text(provider_name)}</b> 的{safe_text(get_model_target_label(target))}\n\n"
            f"当前默认: <b>{safe_text(format_model_target_summary(target))}</b>\n"
            "这里只能选择已保存模型。\n"
            "如果要新增、删除或联网获取模型，请回【提供商】里管理。"
            + format_fetch_status_note(provider_name, compact=True),
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("prov_models_"):
        name = data[len("prov_models_"):]
        providers = UserDataManager.get('providers', {})
        if name not in providers:
            await query.answer("⚠️ 找不到这个提供商", show_alert=True)
            return
        kb = build_saved_models_keyboard(name)
        await query.message.edit_text(
            f"🧰 <b>{safe_text(name)}</b> 的模型管理\n\n"
            "这里可以手写新增、联网获取、搜索，或点击模型进行设置。"
            + format_fetch_status_note(name),
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_add_provider":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✨ Gemini (原生)", callback_data="quick_add_gemini")],
            [InlineKeyboardButton("🌐 Vertex (原生)", callback_data="quick_add_vertex")],
            [InlineKeyboardButton("🧠 OpenAI (官方)", callback_data="quick_add_openai")],
            [InlineKeyboardButton("⚡ OpenAI Responses", callback_data="quick_add_openai_responses")],
            [InlineKeyboardButton("🔧 OpenAI 兼容", callback_data="quick_add_custom")],
            [InlineKeyboardButton("💜 Claude (原生)", callback_data="quick_add_claude")],
            [InlineKeyboardButton("🔙 返回", callback_data="menu_providers")]
        ])
        await query.message.edit_text(
            "🔌 <b>添加提供商</b>\n\n"
            "选择接口模式：\n\n"
            "✨ <b>Gemini</b> — Google AI Studio\n"
            "<i>Gemini 原生格式，URL 自动填写</i>\n"
            "请求: <code>.../models/模型名:streamGenerateContent</code>\n\n"
            "🌐 <b>Vertex</b> — Google Cloud\n"
            "<i>Vertex 的 Gemini 原生格式，URL 自动填写</i>\n"
            "请求: <code>.../models/模型名:streamGenerateContent</code>\n\n"
            "🧠 <b>OpenAI</b> — 官方接口\n"
            "<i>OpenAI 官方格式，URL 自动填写</i>\n"
            "请求: <code>.../chat/completions</code>\n\n"
            "⚡ <b>OpenAI Responses</b> — 新一代推理接口\n"
            "<i>原生支持推理摘要与缓存指标，URL 自动填写</i>\n"
            "请求: <code>.../responses</code>\n\n"
            "🔧 <b>OpenAI 兼容</b> — 手动填写\n"
            "<i>适合深求 / 魔塔社区 / 月之暗面等兼容接口</i>\n"
            "请求: <code>.../chat/completions</code>\n\n"
            "💜 <b>Claude</b> — Anthropic\n"
            "<i>Claude 原生格式，URL 自动填写</i>\n"
            "请求: <code>.../messages</code>",
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "quick_add_gemini":
        UserDataManager.set('temp_prov_url', 'https://generativelanguage.googleapis.com/v1beta')
        UserDataManager.set('temp_prov_format', 'gemini')
        UserDataManager.set('state', BotState.ADD_PROV_NAME)
        await query.message.reply_text(
            "✨ <b>添加 Gemini 提供商 (原生格式)</b>\n\n"
            "URL 已自动设置为：\n"
            "<code>https://generativelanguage.googleapis.com/v1beta</code>\n\n"
            "实际请求路径：\n"
            "<code>.../models/gemini-2.5-flash:streamGenerateContent</code>\n\n"
            "API Key 获取: https://aistudio.google.com/apikey\n\n"
            "请输入一个名字（如: Gemini），最多20字符：",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "quick_add_vertex":
        UserDataManager.set('temp_prov_url', 'https://aiplatform.googleapis.com/v1/publishers/google')
        UserDataManager.set('temp_prov_format', 'vertex')
        UserDataManager.set('state', BotState.ADD_PROV_NAME)
        await query.message.reply_text(
            "🌐 <b>添加 Vertex 提供商 (原生格式)</b>\n\n"
            "URL 已自动设置为：\n"
            "<code>https://aiplatform.googleapis.com/v1/publishers/google</code>\n\n"
            "实际请求路径：\n"
            "<code>.../models/gemini-2.5-flash:streamGenerateContent</code>\n\n"
            "请输入一个名字（如: Vertex），最多20字符：",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "quick_add_openai":
        UserDataManager.set('temp_prov_url', 'https://api.openai.com/v1')
        UserDataManager.set('temp_prov_format', 'openai')
        UserDataManager.set('state', BotState.ADD_PROV_NAME)
        await query.message.reply_text(
            "🧠 <b>添加 OpenAI 提供商 (官方接口)</b>\n\n"
            "URL 已自动设置为：\n"
            "<code>https://api.openai.com/v1</code>\n\n"
            "实际请求路径：\n"
            "<code>.../chat/completions</code>\n\n"
            "请输入一个名字（如: OpenAI），最多20字符：",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "quick_add_openai_responses":
        UserDataManager.set('temp_prov_url', 'https://api.openai.com/v1')
        UserDataManager.set('temp_prov_format', 'openai_responses')
        UserDataManager.set('state', BotState.ADD_PROV_NAME)
        await query.message.reply_text(
            "⚡ <b>添加 OpenAI Responses 提供商</b>\n\n"
            "URL 已自动设置为：\n"
            "<code>https://api.openai.com/v1</code>\n\n"
            "实际请求路径：\n"
            "<code>.../responses</code>\n\n"
            "请输入一个名字（如: OpenAI-Responses），最多20字符：",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "quick_add_claude":
        UserDataManager.set('temp_prov_url', 'https://api.anthropic.com/v1')
        UserDataManager.set('temp_prov_format', 'claude')
        UserDataManager.set('state', BotState.ADD_PROV_NAME)
        await query.message.reply_text(
            "💜 <b>添加 Claude 提供商</b>\n\n"
            "URL 已自动设置为：\n"
            "<code>https://api.anthropic.com/v1</code>\n\n"
            "实际请求路径：\n"
            "<code>https://api.anthropic.com/v1/messages</code>\n\n"
            "请输入一个名字（如: Claude），最多20字符：",
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "quick_add_custom":
        UserDataManager.set('temp_prov_url', None)
        UserDataManager.set('temp_prov_format', 'openai_compatible')
        UserDataManager.set('state', BotState.ADD_PROV_NAME)
        await query.message.reply_text(
            "🔧 <b>添加 OpenAI 兼容提供商</b>\n\n"
            "请输入一个名字（如: 深求），最多20字符：",
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("view_prov_"):
        name = data.split("_", 2)[2]
        providers = UserDataManager.get('providers', {})
        if name not in providers:
            await query.answer("⚠️ 找不到这个Provider", show_alert=True)
            return
        prov = providers[name]
        masked_key = prov['api_key'][:4] + "..." + prov['api_key'][-4:] if len(prov['api_key']) > 8 else "***"
        format_label = get_provider_mode_label(prov.get('api_format', 'openai'), prov.get('base_url', ''))
        platform_hint = get_provider_platform_hint(prov.get('api_format', 'openai'), prov.get('base_url', ''))
        request_hint = get_provider_request_hint(prov.get('api_format', 'openai'), prov.get('base_url', ''))
        info = (
            f"🏢 <b>{safe_text(name)}</b>\n"
            f"📌 模式: {safe_text(format_label)}\n"
            f"🧭 说明: {safe_text(platform_hint)}\n"
            f"🔗 Base URL: <code>{safe_text(prov['base_url'])}</code>\n"
            f"📨 请求形式: <code>{safe_text(request_hint)}</code>\n"
            f"🔑 API Key: {safe_text(masked_key)}"
        )
        await query.message.edit_text(
            info,
            reply_markup=get_provider_detail_menu(name),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("del_prov_"):
        name = data.split("_", 2)[2]
        providers = UserDataManager.get('providers', {})
        if name in providers:
            del providers[name]
            db = await BotMemoryDB.get_instance()
            await db.delete_provider(name)
            PortalManager.remove_portal(name)
            # 同步清掉该提供商的联网检测记录，避免日后同名新提供商继承旧状态。
            status_map = UserDataManager.get('model_fetch_status', {})
            if isinstance(status_map, dict) and name in status_map:
                status_map.pop(name, None)
                await UserDataManager.save_config('model_fetch_status', status_map)
            await UserDataManager.reload_providers()
            await GlobalRecorder.record_system_op(f"删除Provider: {name}")

        if UserDataManager.get('active_provider_key') == name:
            UserDataManager.set('active_provider_key', None)
            UserDataManager.set('default_model', None)
            await UserDataManager.save_config('active_provider', None)
            await UserDataManager.save_config('default_model', None)

        if UserDataManager.get('default_media_provider_key') == name:
            UserDataManager.set('default_media_provider_key', None)
            UserDataManager.set('default_media_model', None)
            await UserDataManager.save_config('default_media_provider', None)
            await UserDataManager.save_config('default_media_model', None)

        await query.message.edit_text(
            f"🗑️ 已删除 {safe_text(name)}，相关默认模型也一起解绑了。",
            reply_markup=get_providers_menu()
        )

    elif data.startswith("edit_pname_"):
        provider_name = data[len("edit_pname_"):]
        if provider_name not in (UserDataManager.get('providers', {}) or {}):
            await query.answer("⚠️ 找不到这个提供商", show_alert=True)
            return
        UserDataManager.set('editing_provider', provider_name)
        UserDataManager.set('state', BotState.EDIT_PROV_NAME)
        await query.message.reply_text(
            "✏️ 请输入新的提供商名称（最多 20 个字符，或发送 cancel）："
        )

    elif data.startswith("edit_pkey_"):
        UserDataManager.set('editing_provider', data.split("_", 2)[2])
        UserDataManager.set('state', BotState.EDIT_PROV_KEY)
        await query.message.reply_text("🔑 请发送新的 Key  (或 'cancel')\n💡 支持多个 Key，用英文逗号隔开即可轮询调用，空格会被忽略。")

    elif data.startswith("edit_purl_"):
        UserDataManager.set('editing_provider', data.split("_", 2)[2])
        UserDataManager.set('state', BotState.EDIT_PROV_URL)
        await query.message.reply_text("🔗 请发送新的 URL 地址 (或 'cancel'):")

    elif data.startswith("mng_saved_"):
        name = data.split("_", 2)[2]
        providers = UserDataManager.get('providers', {})
        if name not in providers:
            return
        kb = build_saved_models_keyboard(name)
        await query.message.edit_text(
            get_saved_models_title(name),
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("act_manual_mod_"):
        UserDataManager.set('editing_provider', data.split("_", 3)[3])
        UserDataManager.set('state', BotState.ADD_MODEL_MANUAL)
        await query.message.reply_text(
            "✍️ <b>手动添加模型</b>\n\n"
            "请输入模型代号，单个或批量都可以。\n"
            "批量输入时，用英文逗号 <code>,</code> 断开。\n\n"
            "例：\n"
            "<code>gpt-4.1,gpt-4.1-mini,gpt-4.1-nano</code>\n\n"
            "取消请输入 <code>cancel</code>。",
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("act_saved_"):
        content = data[len("act_saved_"):]
        prov_name = UserDataManager.get('temp_viewing_prov')
        if prov_name and content.startswith(prov_name + "_"):
            model_name = content[len(prov_name)+1:]
        else:
            model_name = content

        detail_back_callback = (
            "back_saved_models"
            if UserDataManager.get('temp_saved_filter')
            else f"mng_saved_{prov_name}"
        )
        detail_text, detail_kb = build_model_detail_menu(
            prov_name,
            model_name,
            back_callback=detail_back_callback
        )
        await query.message.edit_text(
            detail_text,
            reply_markup=detail_kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("pick_default_"):
        model_name = data[len("pick_default_"):]
        prov_name = UserDataManager.get('temp_viewing_prov')
        target = UserDataManager.get('temp_model_target') or 'chat'
        if not prov_name:
            await query.answer("⚠️ 当前没有选中的提供商", show_alert=True)
            return
        await save_model_target_selection(target, prov_name, model_name)

        if target == 'chat':
            await sync_chat_session_model(model_name)

        await GlobalRecorder.record_system_op(
            f"设置{get_model_target_label(target)}: {model_name}",
            {"provider": prov_name, "target": target}
        )

        await query.message.reply_text(
            f"✅ {get_model_target_label(target)} 已切换为 <b>{safe_text(prov_name)} / {safe_text(model_name)}</b>。",
            reply_markup=get_default_model_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("set_mdl|"):
        _, target, prov_name, model_name = data.split("|", 3)
        await save_model_target_selection(target, prov_name, model_name)

        if target == 'chat':
            await sync_chat_session_model(model_name)

        await GlobalRecorder.record_system_op(
            f"设置{get_model_target_label(target)}: {model_name}",
            {"provider": prov_name, "target": target}
        )

        target_label = get_model_target_label(target)
        await query.answer(f"✅ 已设为{target_label}")
        # 若详情页是从联网获取列表进入的，操作完成后回到联网列表，
        # 保留当前页码/搜索条件，而不是跳到已保存模型列表。
        if (
            UserDataManager.get('temp_list_type') == 'fetched'
            and UserDataManager.get('temp_viewing_prov') == prov_name
            and UserDataManager.get('fetched_cache')
        ):
            title, kb = build_fetched_models_view(prov_name)
            await query.message.edit_text(
                f"✅ <b>{safe_text(model_name)}</b> 已设为{target_label}！\n\n{title}",
                reply_markup=kb,
                parse_mode=constants.ParseMode.HTML
            )
        else:
            kb = build_saved_models_keyboard(prov_name)
            await query.message.edit_text(
                f"✅ <b>{safe_text(model_name)}</b> 已设为{target_label}！\n\n"
                + get_saved_models_title(prov_name),
                reply_markup=kb,
                parse_mode=constants.ParseMode.HTML
            )

    elif data.startswith("do_use|") or data.startswith("do_use_"):
        if data.startswith("do_use|"):
            _, target, prov_name, model_name = data.split("|", 3)
        else:
            parts = data.split("_", 4)
            target, prov_name, model_name = parts[2], parts[3], parts[4]
        await save_model_target_selection(target, prov_name, model_name)

        if target == 'chat':
            await sync_chat_session_model(model_name)

        await GlobalRecorder.record_system_op(
            f"设置{get_model_target_label(target)}: {model_name}",
            {"provider": prov_name, "target": target}
        )

        await query.message.reply_text(
            f"✅ {get_model_target_label(target)} 已切换为 <b>{safe_text(prov_name)} / {safe_text(model_name)}</b>。",
            reply_markup=get_default_model_menu(),
            parse_mode=constants.ParseMode.HTML
        )

    elif data.startswith("do_del|") or data.startswith("do_del_"):
        if data.startswith("do_del|"):
            _, pname, mname = data.split("|", 2)
        else:
            parts = data.split("_", 3)
            pname, mname = parts[2], parts[3]
        providers = UserDataManager.get('providers', {})
        if pname in providers and mname in providers[pname].get('models', []):
            providers[pname]['models'].remove(mname)
            db = await BotMemoryDB.get_instance()
            await db.update_provider_models(pname, providers[pname]['models'])
            await GlobalRecorder.record_system_op(f"删除模型: {mname}", {"provider": pname})
        await query.answer(f"🗑️ 已删除 {mname}")
        # 同上：从联网获取列表进入的详情页，删除后回到联网列表。
        if (
            UserDataManager.get('temp_list_type') == 'fetched'
            and UserDataManager.get('temp_viewing_prov') == pname
            and UserDataManager.get('fetched_cache')
        ):
            title, kb = build_fetched_models_view(pname)
            await query.message.edit_text(
                f"🗑️ <b>{safe_text(mname)}</b> 已从模型列表中删除！\n\n{title}",
                reply_markup=kb,
                parse_mode=constants.ParseMode.HTML
            )
        else:
            kb = build_saved_models_keyboard(pname)
            await query.message.edit_text(
                f"🗑️ <b>{safe_text(mname)}</b> 已从模型列表中删除！\n\n"
                + get_saved_models_title(pname),
                reply_markup=kb,
                parse_mode=constants.ParseMode.HTML
            )

    elif data.startswith("fetch_market_"):
        name = data.split("_", 2)[2]
        providers = UserDataManager.get('providers', {})
        if name not in providers:
            return
        prov = providers[name]
        UserDataManager.set('temp_viewing_prov', name)
        target = UserDataManager.get('temp_model_target') or 'chat'
        menu_mode = UserDataManager.get('temp_model_menu_mode') or 'manage'
        await query.message.reply_text("⏳ 正在获取模型列表...")
        models, fetch_error = await ModelClient.fetch_knowledge_detailed(
            name,
            prov['api_key'],
            prov['base_url'],
            api_format=prov.get('api_format', 'openai')
        )
        if not models:
            if fetch_error:
                await query.message.reply_text(f"⚠️ 模型列表获取失败。\n\n{fetch_error}")
            else:
                await query.message.reply_text(
                    "⚠️ 接口请求成功，但提供商未返回任何模型。\n\n"
                    "💡 提示：部分代理商/中继未开放 models 列表接口。\n"
                    "您可以点击『➕ 手写』直接手动添加模型名称（如 gpt-4o / deepseek-chat / claude-3-5-sonnet）。"
                )
            return
        UserDataManager.set('fetched_cache', models)
        # 记录本次拉取结果：已保存模型列表据此刷新 🟢 有效 / 🔴 失效 图标。
        status_map = UserDataManager.get('model_fetch_status', {})
        if not isinstance(status_map, dict):
            status_map = {}
        status_map[name] = {'models': models, 'ts': int(time.time())}
        await UserDataManager.save_config('model_fetch_status', status_map)
        UserDataManager.set('temp_page', 1)
        UserDataManager.set('temp_filter', None)
        UserDataManager.set('temp_list_type', 'fetched')
        back_callback = f"mng_saved_{name}" if menu_mode == 'manage' else f"target_{target}_models"
        UserDataManager.set('temp_back_callback', back_callback)
        title, kb = build_fetched_models_view(name)
        await query.message.reply_text(title, reply_markup=kb)

    elif data.startswith("pick_fetch_"):
        mname = data[len("pick_fetch_"):]
        pname = UserDataManager.get('temp_viewing_prov')
        target = UserDataManager.get('temp_model_target') or 'chat'
        menu_mode = UserDataManager.get('temp_model_menu_mode') or 'manage'
        providers = UserDataManager.get('providers', {})
        if pname and pname in providers:
            if 'models' not in providers[pname]:
                providers[pname]['models'] = []
            if mname not in providers[pname]['models']:
                providers[pname]['models'].append(mname)
                db = await BotMemoryDB.get_instance()
                await db.update_provider_models(pname, providers[pname]['models'])
                await GlobalRecorder.record_system_op(f"添加模型: {mname}", {"provider": pname})
                await query.answer(f"✅ 已保存。{mname}", show_alert=False)
            else:
                await query.answer("⚠️ 该模型已存在", show_alert=False)
            if menu_mode == 'manage':
                # 从联网获取列表进入详情时，返回按钮应回到缓存的获取结果，
                # 而不是跳到已保存模型列表并丢失当前页码/搜索条件。
                detail_text, detail_kb = build_model_detail_menu(
                    pname,
                    mname,
                    back_callback="back_fetched_models"
                )
                await query.message.edit_text(
                    f"✅ 模型已保存。\n\n{detail_text}",
                    reply_markup=detail_kb,
                    parse_mode=constants.ParseMode.HTML
                )
            else:
                await save_model_target_selection(target, pname, mname)
                if target == 'chat':
                    await sync_chat_session_model(mname)
                await GlobalRecorder.record_system_op(
                    f"设置{get_model_target_label(target)}: {mname}",
                    {"provider": pname, "target": target}
                )
                await query.message.reply_text(
                    f"✅ {get_model_target_label(target)} 已切换为 <b>{safe_text(pname)} / {safe_text(mname)}</b>。",
                    reply_markup=get_default_model_menu(),
                    parse_mode=constants.ParseMode.HTML
                )

    elif data == "back_saved_models":
        pname = UserDataManager.get('temp_viewing_prov')
        providers = UserDataManager.get('providers', {})
        if not pname or pname not in providers:
            await query.message.edit_text(
                "⚠️ 已保存模型列表已失效，请重新选择提供商。",
                reply_markup=get_providers_menu()
            )
            return
        UserDataManager.set('temp_list_type', 'saved')
        UserDataManager.set('temp_model_menu_mode', 'manage')
        title, kb = build_saved_models_view(pname)
        await query.message.edit_text(
            title,
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "back_saved_all_models":
        pname = UserDataManager.get('temp_viewing_prov')
        providers = UserDataManager.get('providers', {})
        if not pname or pname not in providers:
            await query.message.edit_text(
                "⚠️ 已保存模型列表已失效，请重新选择提供商。",
                reply_markup=get_providers_menu()
            )
            return
        UserDataManager.set('temp_saved_filter', None)
        UserDataManager.set('temp_page', 1)
        UserDataManager.set('temp_list_type', 'saved')
        UserDataManager.set('temp_model_menu_mode', 'manage')
        title, kb = build_saved_models_view(pname)
        await query.message.edit_text(
            title,
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "back_fetched_models":
        pname = UserDataManager.get('temp_viewing_prov')
        models = UserDataManager.get('fetched_cache', [])
        if not pname or not models:
            if pname:
                kb = build_saved_models_keyboard(pname)
                fallback_text = (
                    f"🧰 <b>{safe_text(pname)}</b> 已保存的模型\n\n"
                    "⚠️ 获取结果已失效，请点击【⚡ 联网获取】重新拉取。"
                    + format_fetch_status_note(pname, compact=True)
                )
            else:
                kb = get_providers_menu()
                fallback_text = "⚠️ 获取结果已失效，请重新选择提供商并联网获取。"
            await query.message.edit_text(
                fallback_text,
                reply_markup=kb,
                parse_mode=constants.ParseMode.HTML
            )
            return

        UserDataManager.set('temp_list_type', 'fetched')
        title, kb = build_fetched_models_view(pname)
        await query.message.edit_text(
            title,
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "back_fetched_all_models":
        pname = UserDataManager.get('temp_viewing_prov')
        models = UserDataManager.get('fetched_cache', [])
        if not pname or not models:
            if pname:
                kb = build_saved_models_keyboard(pname)
                fallback_text = (
                    f"🧰 <b>{safe_text(pname)}</b> 已保存的模型\n\n"
                    "⚠️ 获取结果已失效，请点击【⚡ 联网获取】重新拉取。"
                    + format_fetch_status_note(pname, compact=True)
                )
            else:
                kb = get_providers_menu()
                fallback_text = "⚠️ 获取结果已失效，请重新选择提供商并联网获取。"
            await query.message.edit_text(
                fallback_text,
                reply_markup=kb,
                parse_mode=constants.ParseMode.HTML
            )
            return

        UserDataManager.set('temp_filter', None)
        UserDataManager.set('temp_page', 1)
        UserDataManager.set('temp_list_type', 'fetched')
        title, kb = build_fetched_models_view(pname)
        await query.message.edit_text(
            title,
            reply_markup=kb,
            parse_mode=constants.ParseMode.HTML
        )

    elif data == "act_search_saved":
        UserDataManager.set('state', BotState.SEARCH_SAVED)
        await query.message.reply_text(
            "🔍 请输入要搜索的已保存模型名称 (或 'cancel'):"
        )

    elif data == "act_search_fetched":
        UserDataManager.set('state', BotState.SEARCH_FETCHED)
        await query.message.reply_text(
            "🔍 请输入搜索的内容 (或 'cancel'):"
        )

    elif data.startswith("page_"):
        parts = data.split("_")
        page = int(parts[1])
        prefix = "_".join(parts[2:])
        UserDataManager.set('temp_page', page)
        pname = UserDataManager.get('temp_viewing_prov')
        providers = UserDataManager.get('providers', {})

        if UserDataManager.get('temp_list_type') == 'saved':
            items = providers.get(pname, {}).get('models', [])
            menu_mode = UserDataManager.get('temp_model_menu_mode') or 'manage'
            if menu_mode == 'manage':
                _, kb = build_saved_models_view(pname)
            else:
                target = UserDataManager.get('temp_model_target') or 'chat'
                back_callback = f"target_{target}_models"
                kb = build_magic_keyboard(
                    items, page, prefix, back_callback,
                    marker_fn=make_select_marker_fn(target, pname),
                    prefix_fn=make_model_status_fn(pname)
                )
        else:
            _, kb = build_fetched_models_view(pname)
        try:
            await query.message.edit_reply_markup(kb)
        except Exception as e:
            logger.warning(f"翻页更新失败: {e}")
    else:
        return _CALLBACK_UNHANDLED
