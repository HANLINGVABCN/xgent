# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

# --- ☆ Web Chat 设置与执行运行时 ☆ ---

# 网页可改的参数白名单。刻意不含提供商增删改和 API Key——那些留在 Telegram 里。
from xgent_app.web_appearance import FONT_SETTINGS, read_appearance, write_appearance
from xgent_app.web_branding import BRANDING_KEY, BRANDING_DELETE_KEY, read_branding, delete_avatar

WEB_EDITABLE_SETTINGS = {
    *FONT_SETTINGS,
    BRANDING_KEY,
    'thinking_level', 'stream_mode', 'response_mode', 'web_response_mode', 'telegram_response_mode', 'agent_mode', 'agent_call_mode', 'text_stitch_mode',
    'global_depth', 'agent_max_iterations', 'stream_timeout', 'chat_model',
    'auto_retry_enabled', 'auto_retry_max_attempts', 'auto_retry_keywords',
    'disabled_skills', 'hidden_skills', 'skill_state', 'agent_command_timeout', 'idle_message_interval',
    'smart_match_threshold',
    # 现代化自治与缓存控制（除 parallel_read_tools 与 mcp_deferred_threshold 外，均默认关闭由用户手动掌控）
    'auto_micro_compact', 'auto_full_compress', 'openai_prompt_cache',
    'memory_budget_enabled', 'memory_hot_budget_chars', 'auto_memory_extract',
    'model_auto_fallback_enabled', 'model_fallbacks',
    'model_role_routing_enabled', 'model_routes',
    'agent_permission_mode', 'sandbox_mode', 'sandbox_strict',
    'parallel_read_tools', 'mcp_deferred_threshold',
    # token 统计相关：价格表 / 手动合并表 / 报表默认选项
    'model_price_table', 'model_merge_map', 'stats_auto_merge', 'stats_metric',
}


@conversation_entry()
async def _web_read_settings_revision() -> int:
    """只读外观 revision 的轻量回调，供 /api/config?since= 做未变化短路。

    完整的 _web_read_settings 要跑 providers 循环、技能目录扫描和价格表解析；
    跨端同步轮询大多数时候只需要知道"变没变"。
    """
    appearance = await read_appearance(await BotMemoryDB.get_instance(), include_branding=False)
    return appearance['revision']


@conversation_entry()
async def _web_read_settings() -> Dict[str, Any]:
    """返回当前值 + 下拉框选项，供网页渲染设置面板。"""
    await UserDataManager.init()
    providers = UserDataManager.get('providers', {}) or {}
    prov_name = get_model_target_provider_name('chat')
    model_options = []
    for name, data in providers.items():
        # 🟢 有效 / 🔴 失效：依据该提供商最近一次联网拉取结果（与 Telegram 端同一份数据）。
        fetch_record = get_provider_fetch_record(name) or {}
        fetched_models = set(fetch_record.get('models') or [])
        for model in (data.get('models') or []):
            if fetch_record:
                status_icon = '🟢 ' if model in fetched_models else '🔴 '
            else:
                status_icon = ''
            model_options.append({'value': f"{name}|{model}", 'label': f"{status_icon}{name} / {model}"})

    current_model = UserDataManager.get('default_model') or ''
    # skill 列表供前端渲染勾选项：每个 skill 的相对路径 + 显示名（stem）
    skill_files = list_skill_files()
    skill_list = [
        {
            'path': rp,
            'label': os.path.splitext(os.path.basename(rp))[0],
            'source': 'private' if rp.startswith('private/') else 'public',
        }
        for rp in skill_files
    ]
    disabled_raw = UserDataManager.get('disabled_skills', [])
    disabled_skills = disabled_raw if isinstance(disabled_raw, list) else []

    # token 统计相关：价格表 / 手动合并表 / 报表默认选项
    price_table_raw = UserDataManager.get('model_price_table', {}) or {}
    if isinstance(price_table_raw, str):
        try:
            price_table_raw = json.loads(price_table_raw)
        except Exception:
            price_table_raw = {}
    model_price_table = {}
    if isinstance(price_table_raw, dict):
        for k, v in price_table_raw.items():
            if isinstance(v, dict):
                model_price_table[k] = {
                    'input': float(v.get('input', 0) or 0),
                    'output': float(v.get('output', 0) or 0),
                    'cached': float(v.get('cached', 0) or 0),
                }
    merge_map_raw = UserDataManager.get('model_merge_map', {}) or {}
    if isinstance(merge_map_raw, str):
        try:
            merge_map_raw = json.loads(merge_map_raw)
        except Exception:
            merge_map_raw = {}
    model_merge_map = {}
    if isinstance(merge_map_raw, dict):
        for k, v in merge_map_raw.items():
            if isinstance(v, list):
                model_merge_map[k] = [str(x) for x in v if x]

    stats_auto_merge_val = UserDataManager.get('stats_auto_merge', True)
    stats_auto_merge = bool(stats_auto_merge_val) if not isinstance(stats_auto_merge_val, str) \
        else str(stats_auto_merge_val).lower() in {'1', 'true', 'yes', 'on'}
    stats_metric = UserDataManager.get('stats_metric', 'token') or 'token'

    appearance = await read_appearance(await BotMemoryDB.get_instance(), include_branding=False)
    from xgent_app.response_modes import public_values
    response_values = public_values(await UserDataManager.refresh_response_modes())
    return {
        'revision': appearance['revision'],
        'branding_revision': appearance['branding_revision'],
        'values': {
            **appearance['values'],
            'thinking_level': normalize_thinking_level(UserDataManager.get('thinking_level')),
            **response_values,
            'presentation_mode': normalize_mode(UserDataManager.get('presentation_mode', 'folded')),
            'hide_protocol_blocks': True,
            'agent_mode': bool(UserDataManager.get('agent_mode', False)),
            'agent_call_mode': UserDataManager.get('agent_call_mode', 'fence'),
            'text_stitch_mode': normalize_text_stitch_mode(UserDataManager.get('text_stitch_mode')),
            'global_depth': int(UserDataManager.get('global_depth', 30) or 30),
            'agent_max_iterations': normalize_agent_max_iterations(
                UserDataManager.get('agent_max_iterations', DEFAULT_AGENT_MAX_ITERATIONS)
            ),
            'auto_retry_enabled': normalize_bool(
                UserDataManager.get('auto_retry_enabled', DEFAULT_AUTO_RETRY_ENABLED),
                DEFAULT_AUTO_RETRY_ENABLED,
            ),
            'auto_retry_max_attempts': normalize_auto_retry_max_attempts(
                UserDataManager.get('auto_retry_max_attempts', DEFAULT_AUTO_RETRY_MAX_ATTEMPTS)
            ),
            'auto_retry_keywords': normalize_auto_retry_keywords(
                UserDataManager.get('auto_retry_keywords', DEFAULT_AUTO_RETRY_KEYWORDS)
            ),
            'stream_timeout': int(normalize_stream_timeout(UserDataManager.get('stream_timeout', 0))),
            'agent_command_timeout': normalize_command_timeout(
                UserDataManager.get('agent_command_timeout', DEFAULT_AGENT_COMMAND_TIMEOUT)
            ),
            'idle_message_interval': normalize_idle_message_interval(
                UserDataManager.get('idle_message_interval', DEFAULT_IDLE_MESSAGE_INTERVAL)
            ),
            'smart_match_threshold': normalize_smart_match_threshold(UserDataManager.get('smart_match_threshold', 90)),
            'auto_micro_compact': normalize_bool(UserDataManager.get('auto_micro_compact', False), False),
            'auto_full_compress': normalize_bool(UserDataManager.get('auto_full_compress', False), False),
            'openai_prompt_cache': normalize_bool(UserDataManager.get('openai_prompt_cache', False), False),
            'memory_budget_enabled': normalize_bool(UserDataManager.get('memory_budget_enabled', False), False),
            'memory_hot_budget_chars': max(200, min(50000, int(UserDataManager.get('memory_hot_budget_chars', 2400) or 2400))),
            'auto_memory_extract': normalize_bool(UserDataManager.get('auto_memory_extract', False), False),
            'model_auto_fallback_enabled': normalize_bool(UserDataManager.get('model_auto_fallback_enabled', False), False),
            'model_fallbacks': UserDataManager.get('model_fallbacks', []) if isinstance(UserDataManager.get('model_fallbacks', []), list) else [],
            'model_role_routing_enabled': normalize_bool(UserDataManager.get('model_role_routing_enabled', False), False),
            'model_routes': UserDataManager.get('model_routes', {}) if isinstance(UserDataManager.get('model_routes', {}), dict) else {},
            'agent_permission_mode': str(UserDataManager.get('agent_permission_mode', 'full_auto') or 'full_auto'),
            'sandbox_mode': str(UserDataManager.get('sandbox_mode', 'off') or 'off'),
            'sandbox_strict': normalize_bool(UserDataManager.get('sandbox_strict', False), False),
            'parallel_read_tools': normalize_bool(UserDataManager.get('parallel_read_tools', True), True),
            'mcp_deferred_threshold': max(0, min(500, int(UserDataManager.get('mcp_deferred_threshold', 24) if UserDataManager.get('mcp_deferred_threshold', 24) is not None else 24))),
            'bwrap_available': __import__('xgent_app.sandbox', fromlist=['bwrap_available']).bwrap_available(),
            'chat_model': f"{prov_name}|{current_model}" if prov_name and current_model else '',
            'disabled_skills': disabled_skills,
            'hidden_skills': sorted(get_hidden_skills()),
            'model_price_table': model_price_table,
            'model_merge_map': model_merge_map,
            'stats_auto_merge': stats_auto_merge,
            'stats_metric': stats_metric,
        },
        'options': {
            'agent_call_mode': [{'value': 'toolcall', 'label': 'Tool call'}, {'value': 'fence', 'label': '正则围栏'}],
            'agent_permission_mode': [
                {'value': 'full_auto', 'label': '全自动（沿用原有模式）'},
                {'value': 'approve_writes', 'label': '写入与命令需人工确认（HITL）'},
                {'value': 'read_only', 'label': '仅允许只读工具'},
            ],
            'sandbox_mode': [
                {'value': 'off', 'label': '关闭（默认）'},
                {'value': 'bwrap', 'label': 'bwrap（文件系统与进程隔离）'},
                {'value': 'bwrap_no_net', 'label': 'bwrap_no_net（额外断网隔离）'},
            ],
            'response_mode': [{'value': 'foreground', 'label': '流式'},
                              {'value': 'nonstream', 'label': '非流式'}],
            'telegram_response_mode': [{'value': 'background', 'label': '后台流式'},
                                       {'value': 'nonstream', 'label': '非流式'}],
            'thinking_level': [
                {'value': level, 'label': THINKING_LEVEL_LABELS[level]}
                for level in THINKING_LEVEL_ORDER
            ],
            'text_stitch_mode': [
                {'value': TEXT_STITCH_MODE_AUTO, 'label': '自动判断'},
                {'value': TEXT_STITCH_MODE_FORCE, 'label': '强制拼接'},
                {'value': TEXT_STITCH_MODE_OFF, 'label': '不拼接'},
            ],
            'chat_model': model_options,
            'skill_list': skill_list,
            'stats_metric': [
                {'value': 'token', 'label': 'Token 用量'},
                {'value': 'cost', 'label': '费用 (USD)'},
            ],
        },
    }


@conversation_entry()
async def _web_write_setting(key: str, value: Any) -> Dict[str, Any]:
    """写入前一律过 normalize_*，与 Telegram 菜单走同一套校验。"""
    if key in FONT_SETTINGS or key in {BRANDING_KEY, BRANDING_DELETE_KEY}:
        db = await BotMemoryDB.get_instance()
        appearance = await delete_avatar(db, value) if key == BRANDING_DELETE_KEY else await write_appearance(db, key, value)
        saved_key = BRANDING_KEY if key == BRANDING_DELETE_KEY else key
        UserDataManager.set(saved_key, appearance['values'][saved_key])
        await _sync_web_appearance(db, force=True)
        return await _web_read_settings()
    if key in {'presentation_mode', 'hide_protocol_blocks'}:
        # Older clients may still submit these settings. Keep their request
        # compatible while persisting the sole supported presentation.
        await UserDataManager.save_config('presentation_mode', 'folded')
        return await _web_read_settings()
    if key not in WEB_EDITABLE_SETTINGS:
        raise ValueError(f"不可修改的配置项: {key}")

    if key == 'chat_model':
        raw = str(value or '')
        prov_name, _, model = raw.partition('|')
        providers = UserDataManager.get('providers', {}) or {}
        if prov_name not in providers or model not in (providers[prov_name].get('models') or []):
            raise ValueError("提供商或模型不存在")
        await save_model_target_selection('chat', prov_name, model)
        # 会话绑定要一起换：发消息优先读 chat_sessions.model，只改全局层
        # 会出现"前台显示新模型、实际拿旧模型请求"的错配。
        await sync_chat_session_model(model)
    elif key == 'thinking_level':
        level = normalize_thinking_level(value)
        UserDataManager.set(key, level)
        await UserDataManager.save_config(key, level)
        ModelClient._thinking_unsupported.clear()
    elif key in {'response_mode', 'web_response_mode', 'telegram_response_mode'}:
        await UserDataManager.save_config(key, value)
    elif key == 'agent_call_mode':
        from xgent_app.tool_calls import normalize_mode as normalize_call_mode
        mode = normalize_call_mode(value)
        await UserDataManager.save_config(key, mode)
        UserDataManager.set(key, mode)
    elif key == 'stream_mode':
        await UserDataManager.save_config(key, normalize_bool(value, False))
    elif key == 'agent_mode':
        flag = normalize_bool(value, False)
        UserDataManager.set(key, flag)
        await UserDataManager.save_config(key, flag)
    elif key == 'text_stitch_mode':
        mode = normalize_text_stitch_mode(value)
        UserDataManager.set(key, mode)
        await UserDataManager.save_config(key, mode)
    elif key == 'global_depth':
        try:
            depth = int(value)
        except (TypeError, ValueError):
            raise ValueError("记忆深度必须是数字")
        if depth < 1:
            raise ValueError("记忆深度需大于 0")
        UserDataManager.set(key, depth)
        await UserDataManager.save_config(key, depth)
    elif key == 'agent_max_iterations':
        iterations = normalize_agent_max_iterations(value)
        UserDataManager.set(key, iterations)
        await UserDataManager.save_config(key, iterations)
    elif key == 'auto_retry_enabled':
        flag = normalize_bool(value, DEFAULT_AUTO_RETRY_ENABLED)
        UserDataManager.set(key, flag)
        await UserDataManager.save_config(key, flag)
    elif key == 'auto_retry_max_attempts':
        attempts = parse_auto_retry_max_attempts(str(value))
        UserDataManager.set(key, attempts)
        await UserDataManager.save_config(key, attempts)
    elif key == 'auto_retry_keywords':
        keywords = normalize_auto_retry_keywords(value, default="")
        UserDataManager.set(key, keywords)
        await UserDataManager.save_config(key, keywords)
    elif key == 'stream_timeout':
        timeout = normalize_stream_timeout(value)
        UserDataManager.set(key, timeout)
        await UserDataManager.save_config(key, timeout)
        PortalManager.clear_all()
    elif key == 'agent_command_timeout':
        timeout = normalize_command_timeout(value)
        UserDataManager.set(key, timeout)
        await UserDataManager.save_config(key, timeout)
    elif key == 'idle_message_interval':
        interval = normalize_idle_message_interval(value)
        UserDataManager.set(key, interval)
        await UserDataManager.save_config(key, interval)
    elif key == 'smart_match_threshold':
        try:
            pct = int(value)
        except (TypeError, ValueError):
            raise ValueError("智能匹配阈值必须是数字")
        if pct < 0:
            raise ValueError("智能匹配阈值需不小于 0")
        UserDataManager.set(key, pct)
        await UserDataManager.save_config(key, pct)
    elif key == 'skill_state':
        if not isinstance(value, dict):
            raise ValueError('无效的技能状态')
        await save_skill_state(str(value.get('path') or ''), str(value.get('state') or ''))
    elif key in {'disabled_skills', 'hidden_skills'}:
        # 前端传一个被禁用 skill 的相对路径列表。normalize 成 list[str]，去重。
        raw = value if isinstance(value, list) else []
        cleaned = sorted({str(item) for item in raw if item})
        UserDataManager.set(key, cleaned)
        await UserDataManager.save_config(key, cleaned)
    elif key == 'model_price_table':
        # 前端传 dict: {model: {input,output,cached}}。校验并落库。
        raw = value if isinstance(value, dict) else {}
        cleaned = {}
        for k, v in raw.items():
            if not isinstance(k, str) or not k.strip():
                continue
            if not isinstance(v, dict):
                continue
            try:
                cleaned[k.strip()] = {
                    'input': float(v.get('input', 0) or 0),
                    'output': float(v.get('output', 0) or 0),
                    'cached': float(v.get('cached', 0) or 0),
                }
            except (TypeError, ValueError):
                raise ValueError(f"模型 {k} 的价格必须是数字")
        UserDataManager.set(key, cleaned)
        await UserDataManager.save_config(key, cleaned)
    elif key == 'model_merge_map':
        # 前端传 dict: {规范名: [实际名...]}。校验并落库。
        raw = value if isinstance(value, dict) else {}
        cleaned = {}
        for k, v in raw.items():
            if not isinstance(k, str) or not k.strip():
                continue
            members = [str(x).strip() for x in (v if isinstance(v, list) else []) if str(x).strip()]
            if members:
                cleaned[k.strip()] = members
        UserDataManager.set(key, cleaned)
        await UserDataManager.save_config(key, cleaned)
    elif key == 'stats_auto_merge':
        flag = normalize_bool(value, True)
        UserDataManager.set(key, flag)
        await UserDataManager.save_config(key, flag)
    elif key == 'stats_metric':
        metric = str(value or 'token').strip().lower()
        if metric not in {'token', 'cost'}:
            raise ValueError("统计指标必须是 token 或 cost")
        UserDataManager.set(key, metric)
        await UserDataManager.save_config(key, metric)
    elif key in {
        'auto_micro_compact', 'auto_full_compress', 'openai_prompt_cache',
        'memory_budget_enabled', 'auto_memory_extract',
        'model_auto_fallback_enabled', 'model_role_routing_enabled',
        'sandbox_strict', 'parallel_read_tools',
    }:
        default_val = (key == 'parallel_read_tools')
        flag = normalize_bool(value, default_val)
        UserDataManager.set(key, flag)
        await UserDataManager.save_config(key, flag)
    elif key == 'memory_hot_budget_chars':
        try:
            chars = int(value)
        except (TypeError, ValueError):
            raise ValueError("热记忆字符上限必须是数字")
        if chars < 200 or chars > 50000:
            raise ValueError("热记忆字符上限需在 200 到 50000 之间")
        UserDataManager.set(key, chars)
        await UserDataManager.save_config(key, chars)
    elif key == 'mcp_deferred_threshold':
        try:
            thr = int(value)
        except (TypeError, ValueError):
            raise ValueError("MCP 延迟加载阈值必须是数字")
        if thr < 0 or thr > 500:
            raise ValueError("MCP 延迟加载阈值需在 0 到 500 之间")
        UserDataManager.set(key, thr)
        await UserDataManager.save_config(key, thr)
    elif key == 'agent_permission_mode':
        from xgent_app.agent_hooks import VALID_PERMISSION_MODES
        mode = str(value or 'full_auto').strip().lower()
        if mode not in VALID_PERMISSION_MODES:
            raise ValueError("无效的权限模式")
        UserDataManager.set(key, mode)
        await UserDataManager.save_config(key, mode)
    elif key == 'sandbox_mode':
        from xgent_app.sandbox import VALID_SANDBOX_MODES
        mode = str(value or 'off').strip().lower()
        if mode not in VALID_SANDBOX_MODES:
            raise ValueError("无效的沙箱模式")
        UserDataManager.set(key, mode)
        await UserDataManager.save_config(key, mode)
    elif key == 'model_fallbacks':
        raw = value if isinstance(value, list) else []
        providers = UserDataManager.get('providers', {}) or {}
        cleaned = []
        seen = set()
        for item in raw[:20]:
            if isinstance(item, str) and '|' in item:
                p, _, m = item.partition('|')
                entry = {'provider': p.strip(), 'model': m.strip()}
            elif isinstance(item, dict):
                entry = {'provider': str(item.get('provider') or '').strip(), 'model': str(item.get('model') or '').strip()}
            else:
                continue
            if not entry['provider'] or not entry['model']:
                continue
            if providers and entry['provider'] not in providers:
                raise ValueError(f"备用提供商不存在: {entry['provider']}")
            sig = (entry['provider'], entry['model'])
            if sig not in seen:
                seen.add(sig)
                cleaned.append(entry)
        UserDataManager.set(key, cleaned)
        await UserDataManager.save_config(key, cleaned)
    elif key == 'model_routes':
        from xgent_app.model_router import VALID_MODEL_ROLES
        raw = value if isinstance(value, dict) else {}
        providers = UserDataManager.get('providers', {}) or {}
        cleaned = {}
        for role, target in raw.items():
            r = str(role or '').strip().lower()
            if r not in VALID_MODEL_ROLES:
                continue
            if isinstance(target, str) and '|' in target:
                p, _, m = target.partition('|')
                entry = {'provider': p.strip(), 'model': m.strip()}
            elif isinstance(target, dict):
                entry = {'provider': str(target.get('provider') or '').strip(), 'model': str(target.get('model') or '').strip()}
            else:
                continue
            if not entry['provider'] or not entry['model']:
                continue
            if providers and entry['provider'] not in providers:
                raise ValueError(f"角色 {r} 的提供商不存在: {entry['provider']}")
            cleaned[r] = entry
        UserDataManager.set(key, cleaned)
        await UserDataManager.save_config(key, cleaned)

    await GlobalRecorder.record_system_op(f"[Web] 修改配置 {key}", {"key": key})
    return await _web_read_settings()


async def _web_run_conversation(text: str, outbox: Any, *, expected_state=None) -> None:
    """跑一轮完整对话，结束后给网页发一帧收尾信号。

    用 MirrorBot 而不是纯 WebBot：网页发的对话会同时投递到 Telegram，让两端
    保持同步。用户消息本身也单独发一条到 Telegram（标记来自网页），这样 TG
    那边能看到"网页问了什么"，而不只是 AI 的回复。
    """
    update, context, _bot = build_web_mirror_objects(
        BotConfig.AUTHORIZED_USER_ID, outbox, _web_real_bot,
        channel=telegram_channel(),
    )
    # 配置状态（设置密码/端口/地址/提示词/Key 等）：走 Telegram 同款状态机，
    # 不要当 AI 对话。否则网页输入 cancel 或配置值会被发给 AI（既有 bug）。
    state = UserDataManager.get('state')
    if expected_state is not None:
        if state != expected_state:
            outbox.put({'type': 'turn_error', 'text': '录入状态已变化，本次内容未发给 AI，请重新操作。'})
            return
        update.xgent_expected_state = expected_state
    if state != BotState.IDLE:
        try:
            update.message.text = text
        except Exception:
            pass
        # 状态处理器（设密码/端口）会读 context.application（apply_web_config_change
        # 要用它记 _web_application），mirror context 默认无该属性，这里补上。
        context.application = _web_application
        try:
            await handle_text_message(update, context)
        except Exception as e:
            logger.exception("Web 状态处理失败")
            outbox.put({"type": "turn_error", "text": await GlobalRecorder.record_error(e, BotConfig.AUTHORIZED_USER_ID, source='web'),
                    "record_id": getattr(e, '_xgent_error_record', (None, None, None))[2]})
        else:
            outbox.put({"type": "turn_end"})
        return
    try:
        # Persist identity before asynchronous delivery; withdrawal can suppress
        # a pending send or delete the exact IDs returned after reconnect.
        db = await BotMemoryDB.get_instance()
        cursor = await (await db._get_conn()).execute('SELECT * FROM conversation_branch_drafts WHERE conversation_id=?', (current_scope().conversation_id,))
        draft = await cursor.fetchone()
        await cursor.close()
        from xgent_app.presentation import metadata_dict
        draft_metadata = metadata_dict(draft['metadata']) if draft else {}
        if draft_metadata.get('attachments'):
            record_id = await GlobalRecorder.record_attachment_message(text, MessageType.USER_FILE,
                BotConfig.AUTHORIZED_USER_ID, draft_metadata['attachments'], await db.get_attachment_generation(),
                metadata={**draft_metadata, 'web_file_message': {'version': 1, 'text': text}})
        else:
            record_id = await GlobalRecorder.record_user_message(text, MessageType.USER_TEXT, BotConfig.AUTHORIZED_USER_ID,
                metadata={**draft_metadata, **({'web_file_message': {'version': 1, 'text': text}} if draft else {})})
        if draft and record_id is not None:
            async with db._write() as conn:
                await conn.execute('DELETE FROM conversation_branch_drafts WHERE conversation_id=? AND created_at=?',
                    (current_scope().conversation_id, draft['created_at']))
        await mirror_user_record_to_telegram(f"💬 [网页]\n{text}", record_id=record_id)
        await process_conversation(update, context, text)
        outbox.put({"type": "turn_end"})
    except Exception as e:
        logger.exception("Web 对话失败")
        outbox.put({"type": "turn_error", "text": await GlobalRecorder.record_error(e, BotConfig.AUTHORIZED_USER_ID, source='web'),
                    "record_id": getattr(e, '_xgent_error_record', (None, None, None))[2]})


async def _web_run_retry(outbox: Any) -> None:
    """重试最后一条 AI 回复（不重复记录用户消息，保留前置工具轮次上下文）。"""
    update, context, _bot = build_web_mirror_objects(
        BotConfig.AUTHORIZED_USER_ID, outbox, _web_real_bot,
        channel=telegram_channel(),
    )
    try:
        await process_conversation(update, context, "", retry_last=True)
        outbox.put({"type": "turn_end"})
    except Exception as e:
        logger.exception("Web 重试最后一条回复失败")
        outbox.put({"type": "turn_error", "text": await GlobalRecorder.record_error(e, BotConfig.AUTHORIZED_USER_ID, source='web'),
                    "record_id": getattr(e, '_xgent_error_record', (None, None, None))[2]})


def _web_submit_retry(conversation_id: str, outbox: Any, *, resume_turn_id: Optional[str] = None) -> None:
    """在主事件循环中异步执行最后一条回复的重试。"""
    coro = _web_scoped_call(
        _web_run_retry(outbox), conversation_id, outbox,
        execution=True, purpose='chat', resume_turn_id=resume_turn_id,
    )
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    loop = running_loop or (_web_chat_server.config.loop if _web_chat_server else None)
    if loop is None:
        coro.close()
        if outbox is not None:
            outbox.put({"type": "turn_error", "text": "服务未就绪"})
        return
    if running_loop is loop:
        task = asyncio.create_task(coro)
        get_conversations().track_background(task)
    else:
        asyncio.run_coroutine_threadsafe(coro, loop)


async def _web_handle_callback(callback_data: str, message_id: int, outbox: Any) -> None:
    """网页按钮点击：复用 Telegram 的 handle_button_click 回调路由（纯网页，不回灌 TG）。"""
    update, context, _bot = build_web_callback_objects(
        BotConfig.AUTHORIZED_USER_ID, outbox, callback_data, message_id,
    )
    try:
        if callback_data == 'act_stop_generation':
            await handle_button_click(update, context)
        else:
            async with ui_operation(capture_text=True):
                await handle_button_click(update, context)
        outbox.put({"type": "callback_done"})
    except Exception as e:
        logger.exception("Web 回调失败")
        outbox.put({"type": "turn_error", "text": await GlobalRecorder.record_error(e, BotConfig.AUTHORIZED_USER_ID, source='web'),
                    "record_id": getattr(e, '_xgent_error_record', (None, None, None))[2]})


async def _web_handle_ui_callback(ui_message_id: str, revision: int, button_id: str, outbox: Any) -> None:
    from xgent_app.web_bridge import _allocate_web_message_id
    try:
        async with callback_lock(ui_message_id):
            db = await BotMemoryDB.get_instance()
            row, action = await validated_button(db, ui_message_id, revision, button_id)
            validate_saved_menu_action(action)
            message_id = _allocate_web_message_id()
            update, context, _bot = build_web_callback_objects(
                BotConfig.AUTHORIZED_USER_ID, outbox, action, message_id,
            )
            async with ui_operation(capture_text=True, binding=row, message_id=message_id):
                await handle_button_click(update, context)
    except UiHistoryError as exc:
        failure = str(exc)  # Stale clicks are UI feedback, not conversation records.
        outbox.put({'type': 'callback_answer', 'text': failure, 'show_alert': True})
    except Exception as exc:
        logger.exception('Web saved-menu callback failed')
        failure = await GlobalRecorder.record_error(exc, BotConfig.AUTHORIZED_USER_ID, source='web_menu')
        outbox.put({'type': 'callback_answer', 'text': failure, 'show_alert': True})
    finally:
        outbox.put({'type': 'callback_done', 'resync': True})


async def _web_handle_command(command: str, outbox: Any) -> None:
    """网页 /命令：路由到对应的 cmd_* 处理函数，输出同步到 Telegram。

    用 MirrorBot（带 real_bot）让命令的 send_message/edit_text 既推网页帧又发 TG。
    命令以 reply_text 新发消息为主，MirrorBot 的 _id_map 保证后续 edit_text 能
    通过假 id 找到 TG 真实 id 并更新，不像按钮点击那样编辑「别人发的旧消息」。
    """
    name = command.strip().split(" ", 1)[0].lstrip("/").split("@", 1)[0].lower()
    handler = _WEB_COMMAND_MAP.get(name)
    update, context, _bot = build_web_command_objects(
        BotConfig.AUTHORIZED_USER_ID, outbox, command, _web_real_bot,
        channel=telegram_channel(),
    )
    # 命令可能触发 restart_web_chat（设端口/密码），状态处理器会取 context.application。
    context.application = _web_application
    try:
        if handler is None:
            # 未知命令当成普通对话发出去，避免网页端 /xxx 没反应。
            await GlobalRecorder.record_user_message(
                command, MessageType.USER_TEXT, BotConfig.AUTHORIZED_USER_ID,
            )
            await process_conversation(update, context, command)
        else:
            async with ui_operation(capture_text=True):
                await handler(update, context)
        outbox.put({"type": "turn_end"})
    except Exception as e:
        logger.exception("Web 命令失败: %s", command)
        outbox.put({"type": "turn_error", "text": await GlobalRecorder.record_error(e, BotConfig.AUTHORIZED_USER_ID, source='web'),
                    "record_id": getattr(e, '_xgent_error_record', (None, None, None))[2]})


# 网页可用的 /命令 -> cmd_* 处理函数映射，与 main.py 的 CommandHandler 注册一致。
# 在模块加载完成前这些名字可能还没就绪，所以延迟到首次使用时构建。
_WEB_COMMAND_MAP: Dict[str, Any] = {}


def _ensure_web_command_map() -> None:
    if _WEB_COMMAND_MAP:
        return
    pairs = [
        ("start", "cmd_start"),
        ("chats", "cmd_chats"),
        ("queue", "cmd_queue"),
        ("new", "cmd_new_chat"),
        ("config", "cmd_settings_menu"),
        ("update", "cmd_update_system"),
        ("restart", "cmd_restart_system"),
        ("providers", "cmd_providers_menu"),
        ("provider_config", "cmd_provider_config"),
        ("models", "cmd_models_menu"),
        ("chat_model", "cmd_chat_model_menu"),
        ("media_model", "cmd_media_model_menu"),
        ("prompts", "cmd_prompts_menu"),
        ("clear", "cmd_delete_chat"),
        ("clear_memory", "cmd_delete_chat"),
        ("compress", "cmd_compress"),
        ("depth", "cmd_depth_menu"),
        ("params", "cmd_timeout_menu"),
        ("retry", "cmd_auto_retry"),
        ("thinking", "cmd_thinking_menu"),
        ("web", "cmd_web_menu"),
        ("agent", "cmd_toggle_agent"),
        ("blacklist", "cmd_blacklist_menu"),
        ("mcp", "cmd_mcp_menu"),
        ("stream", "cmd_toggle_stream"),
        ("skills", "cmd_skills_menu"),
        ("status", "cmd_show_info"),
        ("export", "cmd_export_all"),
        ("stats", "cmd_token_stats"),
        ("show_chat_info", "cmd_show_info"),
    ]
    g = globals()
    for cmd_name, fn_name in pairs:
        fn = g.get(fn_name)
        if fn is not None:
            _WEB_COMMAND_MAP[cmd_name] = fn


def _web_submit_message(text: str, outbox: Any, *, conversation_id=None) -> None:
    """HTTP 线程调用：把对话丢进事件循环，不等它跑完。

    一轮 Agent 对话可能跑几分钟，HTTP 请求不能挂在那里等。
    """
    loop = _web_chat_server.config.loop if _web_chat_server else None
    if loop is None:
        outbox.put({"type": "turn_error", "text": "服务未就绪"})
        return
    asyncio.run_coroutine_threadsafe(_web_scoped_call(_web_run_conversation(text, outbox), conversation_id, outbox, execution=lambda: UserDataManager.get('state') == BotState.IDLE, rejected_text=text), loop)


async def _web_deliver_file_to_tg(abs_path: str, filename: str, caption: str) -> None:
    await sync_web_attachment_to_telegram(abs_path, filename, caption)


@_without_reverse_mirror
async def sync_web_attachment_to_telegram(abs_path, filename, caption, *, chat_id=None, transport_capabilities=None,
                                          ingress_mode='attachment', record_id=None, queued=False):
    """Mirror Web files in either mode without changing their AI input policy."""
    from xgent_app.interaction import telegram_delivery_allowed
    if (_web_real_bot is None and not queued) or not telegram_delivery_allowed():
        return  # Filter before touching Telegram or creating a deferred upload.

    if queued:
        from xgent_app.fanout import OP_DOCUMENT
        from xgent_app.file_ingress import FileTransportCapabilities
        from xgent_app.web_bridge import _allocate_web_message_id
        from xgent_app.telegram_presentation import telegram_label, presentation_mode
        channel = telegram_channel()
        channel.ensure_started()
        source = '网页上传' if ingress_mode == 'server_upload' else '网页附件'
        summary = (f'[{source}] 仅向 AI 提供路径，未发送文件内容。' if ingress_mode == 'server_upload'
                   else f'[{source}] 按类型向 AI 提供内容或路径。')
        try:
            size = os.path.getsize(abs_path)
            capabilities = transport_capabilities or FileTransportCapabilities.configured(BotConfig.API_BASE_URL)
            if size > capabilities.document_upload_limit:
                if caption:
                    mirror_user_line_to_telegram(str(caption), record_id=record_id)
                mirror_user_line_to_telegram(f'⚠️ {filename} 已存服务器，超过 Bot 文件发送上限，未同步原文件。', record_id=record_id)
                return
            value = str(caption or '') + ('\n\n' if caption else '') + summary
            from xgent_app.telegram_presentation import render_telegram_caption
            _, overflow = await render_telegram_caption(value)
            if overflow is not None or len(value.encode('utf-16-le')) // 2 > 900:
                mirror_user_line_to_telegram(str(caption or ''), record_id=record_id)
                value = summary
            payload = {'path': str(abs_path), 'filename': filename, 'caption': value,
                       'kwargs': {'read_timeout': 120, 'write_timeout': 120},
                       **({'_record_id': record_id} if record_id is not None else {})}
            if size > 50 * 1024 * 1024 and capabilities.mode == 'local_bot_api':
                payload['local_api'] = {'host_data_dir': _LOCAL_API_HOST_DATA_DIR,
                                        'container_data_dir': _LOCAL_API_CONTAINER_DATA_DIR}
                timeout = max(120, min(1800, int(size / (50 * 1024 * 1024) * 60)))
                payload['kwargs'].update(read_timeout=timeout, write_timeout=timeout,
                                         connect_timeout=30, pool_timeout=30)
            with telegram_label(presentation_mode()):
                channel.offer(Op(OP_DOCUMENT, logical_id=_allocate_web_message_id(),
                    chat_id=chat_id or BotConfig.AUTHORIZED_USER_ID, payload=payload))
        except OSError as exc:
            if caption:
                mirror_user_line_to_telegram(str(caption), record_id=record_id)
            mirror_user_line_to_telegram(f'⚠️ {filename} 原文件不存在或无法读取，未同步到 Telegram：{exc}', record_id=record_id)
            logger.warning('附件同步准备失败: %s', exc)
        return

    # 这条路径刻意绕过出站通道（要处理 file:// 容器路径与硬链清理），所以必须
    # 自己看一眼熔断状态：这里的上传超时最高开到 1800s，通道明摆着不通时还硬试
    # 一次，会把整轮网页对话拖住半小时。
    if telegram_channel().is_open():
        logger.info("Telegram 通道熔断中，跳过网页文件同步: %s", filename)
        server_obj = _web_chat_server
        if server_obj is not None:
            server_obj.outbox.put({
                "type": "message",
                "text": f"⚠️ Telegram 暂时连不上，文件 {filename} 未同步到 Telegram（网页侧已正常处理）。",
                "ts": time.time(),
            })
        return

    chat_id = chat_id or BotConfig.AUTHORIZED_USER_ID
    async def remember(message):
        if record_id is not None:
            from xgent_app.telegram_records import bind_native_delivery
            await bind_native_delivery(await BotMemoryDB.get_instance(), record_id, _web_real_bot, chat_id, message)
    # Telegram-only status; never append these transport notes to the AI input.
    source = '网页上传' if ingress_mode == 'server_upload' else '网页附件'
    ai_notice = ('仅向 AI 提供路径，未发送文件内容。' if ingress_mode == 'server_upload'
                 else '按类型向 AI 提供内容或路径。')
    summary = f'[{source}] {ai_notice}'
    sync_caption = caption + '\n\n' + summary if caption else summary
    from xgent_app.telegram_presentation import render_telegram_caption, render_telegram_text
    tg_caption, overflow_caption = await render_telegram_caption(sync_caption)
    if overflow_caption is None and len(str(tg_caption or '').encode('utf-16-le')) // 2 > 1024:
        overflow_caption = sync_caption
    if overflow_caption is not None:
        tg_caption, _ = await render_telegram_caption(summary)
    async def send_text(text):
        # Leave room for a conversation label, including astral Unicode text.
        for offset in range(0, len(text), 1900):
            await remember(await _web_real_bot.send_message(chat_id=chat_id,
                text=await render_telegram_text(text[offset:offset + 1900])))
    try:
        file_size = os.path.getsize(abs_path)
        # AgentExecutor.MAX_FILE_SIZE 与发送侧同源（50MB），通过共享命名空间可见。
        from xgent_app.file_ingress import FileTransportCapabilities
        capabilities = transport_capabilities or FileTransportCapabilities.configured(BotConfig.API_BASE_URL)
        max_file_size = 50 * 1024 * 1024
        api_base_url = capabilities.mode == 'local_bot_api'
        if file_size > capabilities.document_upload_limit:
            if caption:
                await send_text(caption)
            limit_mb = capabilities.document_upload_limit // 1024 // 1024
            notice = (f'[{source}] {filename}（{file_size / 1024 / 1024:.2f} MB）已存服务器，'
                      f'超过 Bot 的 {limit_mb} MB 上限，未同步文件。\n{ai_notice}\n路径：{abs_path}')
            await remember(await _web_real_bot.send_message(chat_id=chat_id, text=await render_telegram_text(notice)))
            return

        if overflow_caption is not None:
            await send_text(overflow_caption)

        if file_size > max_file_size and api_base_url:
            # 大文件 + 本地 server：硬链到宿主机数据目录，用容器内 file:// 路径直发。
            # _LOCAL_API_HOST_DATA_DIR / _LOCAL_API_CONTAINER_DATA_DIR 来自 core.py。
            import uuid as _uuid
            suffix = os.path.splitext(ArtifactManager._safe_name(filename, 'upload'))[1]
            unique_name = f"web_{_uuid.uuid4().hex}{suffix}"
            temp_host_path = os.path.join(_LOCAL_API_HOST_DATA_DIR, unique_name)

            def _prepare() -> None:
                os.makedirs(_LOCAL_API_HOST_DATA_DIR, exist_ok=True)
                try:
                    if os.path.exists(temp_host_path):
                        os.remove(temp_host_path)
                    os.link(abs_path, temp_host_path)
                except OSError:
                    shutil.copy2(abs_path, temp_host_path)

            await asyncio.to_thread(_prepare)
            try:
                container_path = f"file://{_LOCAL_API_CONTAINER_DATA_DIR}/{unique_name}"
                read_timeout = max(120, min(1800, int(file_size / (50 * 1024 * 1024) * 60)))
                await remember(await _web_real_bot.send_document(
                    chat_id=chat_id,
                    document=container_path,
                    filename=filename,
                    caption=tg_caption,
                    read_timeout=read_timeout,
                    write_timeout=read_timeout,
                    connect_timeout=30,
                    pool_timeout=30,
                ))
            finally:
                try:
                    await asyncio.to_thread(
                        lambda: os.path.exists(temp_host_path) and os.remove(temp_host_path)
                    )
                except OSError:
                    logger.warning("清理 web 上传临时文件失败: %s", temp_host_path)
            return


        # 小文件：原生上传。
        with open(abs_path, "rb") as f:
            await remember(await _web_real_bot.send_document(
                chat_id=chat_id,
                document=f,
                filename=filename,
                caption=tg_caption,
                read_timeout=120,
                write_timeout=120,
            ))
    except Exception as exc:
        # TG 同步失败不阻断网页对话，与 MirrorBot._tg_call 容错策略一致。
        # 用 message 帧显示在 AI 侧（系统告警），不用 user_message 误显示在用户侧。
        logger.warning("Web 文件同步到 Telegram 失败: %s", exc)
        server_obj = _web_chat_server
        if server_obj is not None:
            server_obj.outbox.put({
                "type": "message",
                "text": await GlobalRecorder.record_error(exc, BotConfig.AUTHORIZED_USER_ID, source='file_delivery',
                    detail=f"文件 {filename} 同步到 Telegram 失败：{format_provider_exception(exc)}"),
                "ts": time.time(),
            })


async def _web_run_file_conversation(filename: str, content: bytes,
                                     caption: str, outbox: Any) -> None:
    """网页上传文件后跑一轮处理，复用 Telegram 端 process_incoming_document
    （messages.py）的状态机分流，保证提供商配置导入 / 黑名单导入 / 记忆导入 /
    提示词更新 / 普通文件对话这五条路径在网页和 Telegram 上行为完全一致。

    历史 bug：本函数曾经只硬编码"普通文件对话"这一条路径，完全不检查
    UserDataManager 的 state，导致网页上传 JSON 发起"覆盖导入提供商配置"
    时，文件被当成普通附件喂给了 AI，而不是真正触发导入。现在改为调用
    共享的 process_incoming_document，状态判断只维护一份。

    与 TG 端唯一的差别在「文件来源」：TG 端用 get_file 下载，这里直接拿
    上传字节。文件本体同步到 Telegram 这一步通过 sync_to_telegram 回调传入
    process_incoming_document，只会在“普通文件”分支被调用——提供商配置等
    配置类文件不会被转发进 Telegram 聊天记录（避免 API Key 泄露到聊天历史）。
    """
    try:
        update, context, _bot = build_web_mirror_objects(
            BotConfig.AUTHORIZED_USER_ID, outbox, _web_real_bot,
            channel=telegram_channel(),
        )

        async def _sync_to_tg(abs_path: str, file_name: str, file_caption: str) -> None:
            # 三段分流对齐 agent_sendfile.py:79-174，阈值用同源的
            # AgentExecutor.MAX_FILE_SIZE，保证两端「能发多大」一致。
            # abs_path 是 process_incoming_document 里 save_binary_upload
            # 已经落盘的路径，这里不重复存盘，避免同一份文件产生两个路径。
            await _web_deliver_file_to_tg(abs_path, file_name, file_caption)

        await process_incoming_document(
            update, context,
            doc_name=filename,
            content_bytes=content,
            caption=caption,
            file_size=len(content),
            sync_to_telegram=_sync_to_tg,
        )
        outbox.put({"type": "turn_end"})
    except Exception as e:
        logger.exception("Web 文件对话失败")
        outbox.put({"type": "turn_error", "text": await GlobalRecorder.record_error(e, BotConfig.AUTHORIZED_USER_ID, source='web'),
                    "record_id": getattr(e, '_xgent_error_record', (None, None, None))[2]})


async def _web_run_photo_conversation(filename: str, content: bytes,
                                      caption: str, outbox: Any) -> None:
    """网页图片与 Telegram 图片共用原件保存、附件关联和每轮组装逻辑。"""
    received_at_ns = time.time_ns()
    try:
        update, context, _bot = build_web_mirror_objects(
            BotConfig.AUTHORIZED_USER_ID, outbox, _web_real_bot,
            channel=telegram_channel(),
        )

        db = await BotMemoryDB.get_instance()
        generation = await db.get_attachment_generation()
        payload = await asyncio.to_thread(build_photo_multimodal_payload, content, caption, filename)
        saved_photo = payload["saved_photo"]
        memory_text = payload["index_text"]

        await GlobalRecorder.record_attachment_message(
            memory_text, MessageType.USER_PHOTO, BotConfig.AUTHORIZED_USER_ID,
            [payload["attachment"]], generation,
            metadata={'attachment_received_at_ns': received_at_ns},
        )

        # 同步和模型请求都使用已持久化的同一份原件。
        await _web_deliver_file_to_tg(saved_photo['abs_path'], filename, caption)
        await process_conversation(update, context, memory_text)
        outbox.put({"type": "turn_end"})
    except Exception as e:
        logger.exception("Web 图片对话失败")
        outbox.put({"type": "turn_error", "text": await GlobalRecorder.record_error(e, BotConfig.AUTHORIZED_USER_ID, source='web'),
                    "record_id": getattr(e, '_xgent_error_record', (None, None, None))[2]})


# 此白名单只决定入口；文档入口也会按原始字节识别图片并持久化。
_WEB_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}


async def _web_run_upload(filename, content, caption, outbox):
    # Choose only after the Web workflow has been bound, not in the HTTP thread.
    state = UserDataManager.get('state')
    if is_prompt_edit_state(state) or state in {
        BotState.IMPORT_PROVIDER_CONFIG, BotState.SET_COMMAND_BLACKLIST, BotState.SET_MEMORY,
    }:
        from xgent_app.attachment_versions import confirm_upload_received
        confirm_upload_received()  # Only the actual configuration-import routes bypass ordinary backup.
    ext = os.path.splitext(filename.lower())[1]
    handler = (_web_run_photo_conversation if ext in _WEB_IMAGE_EXTENSIONS and
               UserDataManager.get('state') == BotState.IDLE else _web_run_file_conversation)
    await handler(filename, content, caption, outbox)


def _web_submit_upload(filename: str, content: bytes, caption: str, outbox: Any, *, conversation_id=None):
    from concurrent.futures import Future
    from xgent_app.attachment_versions import upload_receipt_scope
    receipt = Future()
    loop = _web_chat_server.config.loop if _web_chat_server else None
    if loop is None:
        outbox.put({"type": "turn_error", "text": "服务未就绪"})
        receipt.set_result({'ok': False, 'error': '服务未就绪，附件尚未确认接收。'})
        return receipt
    async def receive():
        with upload_receipt_scope(receipt):
            try:
                await _web_scoped_call(_web_run_upload(filename, content, caption, outbox), conversation_id, outbox,
                                      execution=lambda: UserDataManager.get('state') == BotState.IDLE)
            finally:
                if not receipt.done():
                    receipt.set_result({'ok': False, 'error': '附件原件备份或关联保存未完成，请查看错误后重试；文件仍保留在输入区。'})
    task = asyncio.run_coroutine_threadsafe(receive(), loop)
    # Keep the scheduling future alive; input confirmation need not wait for AI.
    task.add_done_callback(lambda finished: finished.exception() if not finished.cancelled() else None)
    return receipt


_web_file_receipts = OrderedDict()
_MAX_WEB_FILE_RECEIPTS = 256
_web_file_receipts_lock = threading.RLock()


async def _web_prepare_file_batch(data, mode, draft_metadata, payloads, key, signature):
    from xgent_app.file_ingress import describe_file
    captions = json.loads(data.get('captions') or '[]')
    modes = json.loads(data.get('modes') or '[]')
    if not isinstance(modes, list) or modes and (len(modes) != len(data['files']) or any(m not in {'attachment', 'server_upload'} for m in modes)):
        raise ValueError('文件模式格式错误')
    if not isinstance(captions, list) or any(not isinstance(c, str) for c in captions):
        raise ValueError('文件说明格式错误')
    restored_refs = [*draft_metadata.get('attachments', []), *draft_metadata.get('server_uploads', [])]
    next_order = max((ref.get('order') if type(ref.get('order')) is int else i
                      for i, ref in enumerate(restored_refs) if isinstance(ref, dict)), default=-1) + 1
    for i, item in enumerate(data['files']):
        item_mode = modes[i] if modes else mode
        payloads.append(await asyncio.to_thread(ArtifactManager.adopt_upload,
            item['filename'], item['path'], captions[i] if i < len(captions) else '',
            order=next_order + i, backup=item_mode == 'attachment', path_only=item_mode == 'server_upload'))
        payloads[-1]['mode'] = item_mode
    refs = [p['attachment'] for p in payloads]
    content = '\n\n'.join(filter(None, [data.get('text', ''), *[
        describe_file(ref, ArtifactManager.UPLOAD_DIR) if p['mode'] == 'server_upload' else p['index_text']
        for ref, p in zip(refs, payloads)]]))
    metadata = {**draft_metadata, 'upload_request_key': key, 'upload_signature': signature, 'file_ingress_mode': mode,
                'web_file_message': {'version': 1, 'text': data.get('text', '')},
                'attachments': [*draft_metadata.get('attachments', []),
                                *[p['attachment'] for p in payloads if p['mode'] == 'attachment']]}
    upload_refs = [*draft_metadata.get('server_uploads', []), *[p['attachment'] for p in payloads if p['mode'] == 'server_upload']]
    if upload_refs:
        metadata['server_uploads'] = upload_refs
    return content, metadata


async def _web_accept_new_file_batch(data, mode, outbox, receipt, token, group_id):
    from xgent_app.file_ingress import cleanup_payloads
    from xgent_app.interaction import interaction
    from xgent_app.queue_store import item_metadata
    from xgent_app.message_queue import public_item
    payloads, committed = [], False
    try:
        with interaction('web', 'chat'), bind_conversation(None):
            await UserDataManager.init()
            db = await BotMemoryDB.get_instance()
            key = data['idempotency_key']
            signature = hashlib.sha256(json.dumps([mode, data.get('modes', ''), data.get('text', ''), data.get('captions', ''),
                [(f['filename'], f['size'], f['sha256']) for f in data['files']]], ensure_ascii=False).encode()).hexdigest()
            previous = await db.queue_request('web-file:' + key)
            if previous:
                target = await db.new_web_target(token)
                item = previous.get('item') or {}
                session = await db.get_session(target) if target else None
                if (previous['kind'] != 'chat' or item.get('conversation_id') != target or not session
                        or session['deleting'] or session['generation'] != item['generation']
                        or item_metadata(item).get('upload_signature') != signature):
                    raise ConversationError('本批上传标识已失效，请核对对话后重新发送。')
                receipt.set_result({'ok': True, 'queued': True, 'duplicate': True,
                                    'new_conversation': True, **public_item(item),
                                    'conversation_revision': (await db.get_conversation_state())['revision']})
                return
            content, metadata = await _web_prepare_file_batch(data, mode, {}, payloads, key, signature)
            metadata['queue_file_message'] = True
            queue = get_text_queue()
            item = await queue.submit_new_web(content, token=token, group_id=group_id,
                chat_id=BotConfig.AUTHORIZED_USER_ID, request_key='web-file:' + key, metadata=metadata)
            committed = True
            receipt.set_result({'ok': True, 'queued': True, 'new_conversation': True, **public_item(item)})
            get_conversations().start()
            try:
                await queue.poll()
            except Exception:
                logger.exception('新对话附件已保存，后台轮询将继续处理')
    except Exception as exc:
        if not receipt.done():
            receipt.set_result({'ok': False, 'error': str(exc)})
    finally:
        if payloads and not committed:
            await asyncio.to_thread(cleanup_payloads, payloads, ArtifactManager.UPLOAD_DIR)
        data['_temporary'].cleanup()


async def _web_run_file_batch(data, mode, outbox, receipt):
    from xgent_app.file_ingress import cleanup_payloads
    from xgent_app.attachment_versions import upload_receipt_scope
    payloads, committed = [], False
    try:
        db = await BotMemoryDB.get_instance()
        generation = await db.get_attachment_generation()
        if data.get('queue') in (True,'1') and data.get('generation') is not None and str(data['generation'])!=str(generation):
            raise ConversationChanged('上下文已改变，本批附件尚未入队，请确认后重新发送。')
        key = data.get('idempotency_key') or uuid.uuid4().hex
        signature = hashlib.sha256(json.dumps([mode, data.get('modes', ''), data.get('text', ''), data.get('captions', ''),
            [(f['filename'], f['size'], f['sha256']) for f in data['files']]], ensure_ascii=False).encode()).hexdigest()
        if key:
            queued=await db.queue_request('web-file:'+key)
            if queued and queued.get('kind')=='chat':
                from xgent_app.queue_store import item_metadata
                from xgent_app.message_queue import public_item
                item=queued['item']
                if item_metadata(item).get('upload_signature')!=signature:
                    raise ValueError('相同上传标识对应不同文件，请重新提交')
                receipt.set_result({'ok':True,'queued':True,'duplicate':True,**public_item(item)})
                return
            conn = await db._get_conn()
            cursor = await conn.execute("SELECT id,metadata FROM global_messages WHERE session_id=? AND json_extract(metadata,'$.upload_request_key')=? LIMIT 1",
                                       (current_scope().conversation_id, key))
            previous = await cursor.fetchone()
            await cursor.close()
            if previous:
                metadata = json.loads(previous['metadata'])
                if metadata.get('upload_signature') != signature:
                    raise ValueError('相同上传标识对应不同文件，请重新提交')
                receipt.set_result({'ok': True, 'duplicate': True, 'record_id': previous['id']})
                outbox.put({'type': 'turn_end'})
                return
        state = UserDataManager.get('state')
        configuration = is_prompt_edit_state(state) or state in {
            BotState.IMPORT_PROVIDER_CONFIG, BotState.SET_COMMAND_BLACKLIST, BotState.SET_MEMORY}
        if configuration:
            if mode != 'attachment' or len(data['files']) != 1:
                raise ValueError('配置录入请一次只提交一个附件；服务器上传请先退出配置录入')
            item = data['files'][0]
            # Configuration parsing has its own format/size limits, not transport limits.
            if item['size'] > PROVIDER_CONFIG_MAX_BYTES:
                raise ValueError('配置文件过大，请使用普通附件或服务器上传')
            with open(item['path'], 'rb') as handle:
                content = handle.read()
            with upload_receipt_scope(receipt):
                await _web_run_upload(item['filename'], content, data['text'], outbox)
            return
        conn = await db._get_conn()
        cursor = await conn.execute('SELECT * FROM conversation_branch_drafts WHERE conversation_id=?',
                                    (current_scope().conversation_id,))
        draft_row = await cursor.fetchone()
        await cursor.close()
        draft_metadata = {}
        if draft_row is not None:
            try:
                draft_metadata = json.loads(draft_row['metadata'] or '{}')
            except (TypeError, ValueError):
                draft_metadata = {}
            if not isinstance(draft_metadata, dict):
                draft_metadata = {}
        content, metadata = await _web_prepare_file_batch(data, mode, draft_metadata, payloads, key, signature)
        attachment_refs, upload_refs = metadata['attachments'], metadata.get('server_uploads', [])
        if state==BotState.IDLE and data.get('queue') in (True,'1'):
            from xgent_app.message_queue import public_item
            metadata.update(attachments=attachment_refs,attachment_generation=generation,queue_file_message=True)
            queue=get_text_queue()
            item=await queue.submit(content,chat_id=BotConfig.AUTHORIZED_USER_ID,request_key='web-file:'+key,
                metadata=metadata,draft_revision=draft_row['created_at'] if draft_row else None)
            committed=True
            receipt.set_result({'ok':True,'queued':True,**public_item(item)})
            get_conversations().start()
            try:
                await queue.poll()
            except Exception:
                logger.exception('附件已保存到待发队列，唤醒暂失败；后台轮询将重试')
            return
        if attachment_refs:
            row_id = await GlobalRecorder.record_attachment_message(content, MessageType.USER_FILE,
                BotConfig.AUTHORIZED_USER_ID, attachment_refs, generation, metadata=metadata)
        else:
            metadata.pop('attachments', None)
            row_id = await GlobalRecorder.record_user_message(content, MessageType.USER_TEXT,
                BotConfig.AUTHORIZED_USER_ID, metadata={**metadata, 'server_uploads': upload_refs,
                                                      'attachment_generation': generation})
            if row_id is None:
                raise ValueError('上传记录未保存')
        committed = True
        if draft_row is not None:
            async with db._write() as conn:
                await conn.execute('DELETE FROM conversation_branch_drafts WHERE conversation_id=?',
                                   (current_scope().conversation_id,))
        row = await db.get_display_message(row_id)
        message = build_history_message(row, ArtifactManager.ROOT_DIR, AgentExecutor.WORK_DIR)
        message['conversation_id'] = current_scope().conversation_id
        frame = {**message, 'type': 'record_snapshot', 'record_id': row_id,
                 'text': message['content'], 'ui_generation': generation}
        frame.pop('content', None)
        outbox.put(frame)
        receipt.set_result({'ok': True, 'record_id': row_id, 'message': message})
        update, context, _ = build_web_mirror_objects(BotConfig.AUTHORIZED_USER_ID, outbox, _web_real_bot,
                                                     channel=telegram_channel())
        await mirror_user_record_to_telegram('💬 [网页]\n' + data.get('text', ''),
                                             record_id=row_id, metadata=row['metadata'], queued=False)
        await process_conversation(update, context, content)
        outbox.put({'type': 'turn_end'})
    except Exception as exc:
        if not receipt.done():
            receipt.set_result({'ok': False, 'error': str(exc)})
        outbox.put({'type': 'turn_error', 'text': str(exc)})
    finally:
        if not committed and payloads:
            await asyncio.to_thread(cleanup_payloads, payloads, ArtifactManager.UPLOAD_DIR)
        data['_temporary'].cleanup()


def _web_submit_file_batch(data, mode, outbox, *, conversation_id=None, new_conversation=None, group_id='ungrouped'):
    from concurrent.futures import Future
    key = data.get('idempotency_key') or data.get('batch_id') or uuid.uuid4().hex
    data['idempotency_key'] = key
    signature = hashlib.sha256(json.dumps([mode, data.get('modes', ''), data.get('text', ''), data.get('captions', ''),
        [(f['filename'], f['size'], f['sha256']) for f in data['files']]], ensure_ascii=False).encode()).hexdigest()
    cache_key = ('web-new:' + new_conversation if new_conversation else conversation_id, key)
    with _web_file_receipts_lock:
        existing = _web_file_receipts.get(cache_key)
        if existing:
            _web_file_receipts.move_to_end(cache_key)
            data['_temporary'].cleanup()
            if existing[0] != signature:
                failed = Future()
                failed.set_result({'ok': False, 'error': '上传标识已用于其他文件'})
                return failed
            if existing[1].done():
                duplicate = Future()
                duplicate.set_result({**existing[1].result(), 'duplicate': True})
                return duplicate
            return existing[1]
        receipt = Future()
        _web_file_receipts[cache_key] = (signature, receipt)
        while len(_web_file_receipts) > _MAX_WEB_FILE_RECEIPTS:
            evict_key = next((k for k, (_, fut) in _web_file_receipts.items() if fut.done()), None)
            if evict_key is None:
                break
            _web_file_receipts.pop(evict_key, None)
    loop = _web_chat_server.config.loop if _web_chat_server else None
    if loop is None:
        data['_temporary'].cleanup()
        receipt.set_result({'ok': False, 'error': '服务未就绪'})
        with _web_file_receipts_lock:
            _web_file_receipts.pop(cache_key, None)
        return receipt
    async def receive():
        try:
            if new_conversation:
                await _web_accept_new_file_batch(data, mode, outbox, receipt, new_conversation, group_id)
            else:
                await _web_scoped_call(_web_run_file_batch(data, mode, outbox, receipt), conversation_id,
                    outbox, execution=lambda:not(data.get('queue') in (True,'1') and UserDataManager.get('state')==BotState.IDLE))
        except Exception as exc:
            logger.exception('Web 文件批次接纳失败')
            if not receipt.done():
                receipt.set_result({'ok': False, 'error': str(exc)})
        finally:
            data['_temporary'].cleanup()
            if not receipt.done():
                receipt.set_result({'ok': False, 'error': '当前会话未接收文件，请稍后重试'})
            if not receipt.result().get('ok'):
                with _web_file_receipts_lock:
                    _web_file_receipts.pop(cache_key, None)
    asyncio.run_coroutine_threadsafe(receive(), loop)
    return receipt


def _web_submit_callback(callback_data: str, message_id: int, outbox: Any, *, conversation_id=None, request_id=None) -> None:
    """HTTP 线程调用：把网页按钮点击丢进事件循环。"""
    if request_id:
        from xgent_app.web_bridge import InteractionOutbox
        outbox = InteractionOutbox(outbox, request_id)
    loop = _web_chat_server.config.loop if _web_chat_server else None
    if loop is None:
        outbox.put({"type": "turn_error", "text": "服务未就绪"})
        return
    asyncio.run_coroutine_threadsafe(
        _web_scoped_call(_web_handle_callback(callback_data, message_id, outbox), conversation_id, outbox), loop,
    )


def _web_submit_ui_callback(ui_message_id: str, revision: int, button_id: str, outbox: Any, *, conversation_id=None, request_id=None) -> None:
    if request_id:
        from xgent_app.web_bridge import InteractionOutbox
        outbox = InteractionOutbox(outbox, request_id)
    loop = _web_chat_server.config.loop if _web_chat_server else None
    if loop is None:
        outbox.put({'type': 'callback_answer', 'text': '服务未就绪', 'show_alert': True})
        return
    asyncio.run_coroutine_threadsafe(
        _web_scoped_call(_web_handle_ui_callback(ui_message_id, revision, button_id, outbox), conversation_id, outbox), loop,
    )


def _web_submit_command(command: str, outbox: Any, *, conversation_id=None) -> None:
    """HTTP 线程调用：把网页 /命令丢进事件循环。"""
    _ensure_web_command_map()
    loop = _web_chat_server.config.loop if _web_chat_server else None
    if loop is None:
        outbox.put({"type": "turn_error", "text": "服务未就绪"})
        return
    name = command.strip().split(' ', 1)[0].lstrip('/').split('@', 1)[0].lower()
    asyncio.run_coroutine_threadsafe(_web_scoped_call(_web_handle_command(command, outbox), conversation_id, outbox, execution=name == 'compress' or name not in _WEB_COMMAND_MAP, rejected_text=command, purpose='management' if name in _WEB_COMMAND_MAP else 'chat'), loop)


async def _web_scoped_call(coro, conversation_id, outbox, *, execution=False, rejected_text=None, purpose=None, resume_turn_id=None):
    from xgent_app.interaction import interaction
    started = False
    try:
        with interaction('web', 'management'):
            async with conversation_operation(conversation_id,
                                               fresh=True, selector='shared') as scope:
                await UserDataManager.init()
                expired = UserDataManager.bind_ui_state()
                name = getattr(getattr(coro, 'cr_code', None), 'co_name', '')
                user_input = name in {'_web_run_conversation', '_web_run_upload', '_web_run_file_batch',
                                     '_web_run_photo_conversation', '_web_run_file_conversation'}
                if expired and user_input:
                    raise ConversationChanged('之前的录入已因上下文变化取消；本次内容未提交，请重新操作。')
                purpose = purpose or ('chat' if user_input and UserDataManager.get('state') == BotState.IDLE else 'management')
                execute = execution() if callable(execution) else execution
                with interaction('web', purpose):
                    admitted = await get_conversations().resolve(scope.conversation_id, selector='shared')
                    async with conversation_operation(admitted, execution=execute, resume_turn_id=resume_turn_id):
                        started = True
                        await coro
    except ConversationError as exc:
        outbox.put({'type': 'turn_rejected', 'conversation_id': conversation_id,
                    'generation': None, 'run_id': None, 'conversation_name': None,
                    'text': str(exc), 'rejected_text': rejected_text})
    finally:
        if not started:
            coro.close()


_web_appearance_revision = -1


async def _web_read_branding():
    return await read_branding(await BotMemoryDB.get_instance())

async def _sync_web_appearance(db, force=False):
    global _web_appearance_revision
    appearance = await read_appearance(db, include_branding=False)
    if force or appearance['revision'] != _web_appearance_revision:
        _web_appearance_revision = appearance['revision']
        from xgent_app.response_modes import public_values
        response_values = await db.read_response_modes()
        UserDataManager._data.update(response_values)
        frame = {'type': 'settings_state', **appearance, 'values': {**appearance['values'], **public_values(response_values)}}
        for outbox in dict.fromkeys((get_web_outbox(), globals().get('_web_external_outbox'))):
            if outbox is not None:
                outbox.put(frame)
