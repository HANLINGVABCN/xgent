# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

from xgent_app.context_limits import (
    ConversationRequest,
    limits_from_model_metadata,
    reserved_output_tokens,
    validate_limits,
    validate_request_body,
)
from xgent_app.compression import FrozenConversation
from xgent_app.media_inputs import MediaInputError, native_binary_kind, redact_media_data
from xgent_app.thinking_display import capture_stream, capture_complete
from xgent_app import tool_calls as native_tools
from xgent_app.models_claude import ClaudeProviderMixin
from xgent_app.models_gemini import GeminiProviderMixin
from xgent_app.models_openai_http import OpenAICompatibleHttpMixin
from xgent_app.models_openai_responses import OpenAIResponsesMixin
import copy


class ModelClient(
    OpenAIResponsesMixin,
    OpenAICompatibleHttpMixin,
    ClaudeProviderMixin,
    GeminiProviderMixin,
):
    _ns = globals()
    _VALID_ROLES = {'user', 'assistant', 'system'}
    _http_client: Optional[Any] = None
    _http_client_lock = None  # 延迟创建，避免在导入阶段绑定事件循环
    _discovered_model_limits: Dict[str, Dict[str, Any]] = {}
    _openai_cache_key_unsupported: set = set()

    @classmethod
    def _maybe_apply_openai_prompt_cache(
        cls,
        body: Dict[str, Any],
        prov_name: str,
        model: str,
        system_prompt: str,
    ) -> Dict[str, Any]:
        udm = globals().get('UserDataManager')
        if udm is None or not normalize_bool(udm.get('openai_prompt_cache', False), False):
            return {'applied': False}
        if prov_name and cls._thinking_reject_key(prov_name, model) in cls._openai_cache_key_unsupported:
            return {'applied': False}
        from xgent_app.conversations import current_scope
        from xgent_app.prompt_cache import apply_openai_prompt_cache
        scope = current_scope(required=False)
        cid = scope.conversation_id if scope is not None else 'default'
        return apply_openai_prompt_cache(body, conversation_id=cid, system_prompt=system_prompt)

    @staticmethod
    async def _remember_model_limits(base_url: str, models: list) -> None:
        updates = {}
        for item in models:
            if not isinstance(item, dict):
                continue
            name = str(item.get('id') or item.get('name') or item.get('model') or '')
            if name.startswith('models/'):
                name = name[len('models/'):]
            limits = limits_from_model_metadata(item)
            if name and limits:
                updates[f"{base_url.rstrip('/')}|{name}"] = limits
        if not updates:
            return
        ModelClient._discovered_model_limits.update(updates)
        if UserDataManager._initialized:
            stored = dict(UserDataManager.get('discovered_model_limits', {}))
            stored.update(updates)
            await UserDataManager.save_config('discovered_model_limits', stored)

    @staticmethod
    async def _prepare_conversation_request(prov_name: str, base_url: str, model: str,
                                            system_prompt: str, history: list,
                                            max_tokens: Optional[int]) -> Tuple[list, Optional[int]]:
        frozen = isinstance(history, FrozenConversation)
        limits = ModelClient.request_limits(prov_name, base_url, model)
        if frozen:
            db = await BotMemoryDB.get_instance()
            if history.generation != await db.get_attachment_generation():
                raise AttachmentContextError('压缩快照已失效，本轮未调用模型。')
        else:
            history = await build_model_conversation_history(history, file_limits=limits)
            if UserDataManager.get('auto_micro_compact', False) and limits:
                from xgent_app.auto_compact import evaluate_compaction_need, micro_compact_history
                plan = evaluate_compaction_need(history, system_prompt, limits)
                if plan.action in {'micro_compact', 'auto_compress'}:
                    compacted, stats = micro_compact_history(history)
                    if stats['messages_compacted'] > 0:
                        logger.info(
                            f"Auto micro-compact folded {stats['messages_compacted']} stale tool outputs "
                            f"(saved {stats['chars_saved']} chars, util={plan.utilization:.0%})"
                        )
                        history = compacted
        request = ConversationRequest(history, limits, system_prompt)
        request.require_complete = frozen
        return request, reserved_output_tokens(limits, max_tokens)

    @staticmethod
    def resolve_model_candidates(role: str, primary_provider: str, primary_model: str):
        """按任务角色与配置回退链解析候选模型列表（仅在对应开关开启时生效）。"""
        from xgent_app.model_router import ModelTarget, get_model_router
        udm = globals().get('UserDataManager')
        role_enabled = bool(udm and normalize_bool(udm.get('model_role_routing_enabled', False), False))
        fb_enabled = bool(udm and normalize_bool(udm.get('model_auto_fallback_enabled', False), False))
        if not role_enabled and not fb_enabled:
            return [ModelTarget(provider=primary_provider, model=primary_model, role=role)]
        role_routes = (udm.get('model_routes', {}) if role_enabled else {}) if udm else {}
        fallbacks = (udm.get('model_fallbacks', []) if fb_enabled else []) if udm else []
        providers = udm.get('providers', {}) if udm else {}
        return get_model_router().build_candidate_chain(
            role,
            primary_provider=primary_provider,
            primary_model=primary_model,
            role_routes=role_routes if isinstance(role_routes, dict) else {},
            fallbacks=fallbacks if isinstance(fallbacks, list) else [],
            available_providers=providers if isinstance(providers, dict) and providers else None,
        )

    @staticmethod
    def resolve_role_provider_model(role: str, default_prov: str, default_data: Dict[str, Any], default_model: str):
        """当用户开启按角色分流模型开关时，解析目标角色的 (provider, prov_data, model)；默认关闭返回主模型。"""
        udm = globals().get('UserDataManager')
        if not udm or not normalize_bool(udm.get('model_role_routing_enabled', False), False):
            return default_prov, default_data, default_model
        providers = udm.get('providers', {}) or {}
        routes = udm.get('model_routes', {}) or {}
        if not isinstance(providers, dict) or not isinstance(routes, dict):
            return default_prov, default_data, default_model
        from xgent_app.model_router import get_model_router
        target = get_model_router().resolve_role_target(
            role,
            primary_provider=default_prov,
            primary_model=default_model,
            role_routes=routes,
            available_providers=providers,
        )
        cand_data = providers.get(target.provider)
        if not isinstance(cand_data, dict):
            return default_prov, default_data, default_model
        models = cand_data.get('models') or []
        if models and target.model not in models:
            return default_prov, default_data, default_model
        return target.provider, cand_data, target.model

    @staticmethod
    def request_limits(prov_name: str, base_url: str, model: str) -> dict:
        key = f"{base_url.rstrip('/')}|{model}"
        discovered = UserDataManager.get('discovered_model_limits', {})
        configured = UserDataManager.get('model_request_limits', {})
        if not isinstance(discovered, dict) or not isinstance(configured, dict):
            raise AttachmentContextError("模型容量配置必须是 JSON 对象，未调用模型。")
        limits = validate_limits(discovered.get(key, {}))
        limits.update(ModelClient._discovered_model_limits.get(key, {}))
        limits.update(validate_limits(configured.get(f"{prov_name}/{model}", {})))
        return validate_limits(limits)

    @staticmethod
    def _check_compression_completion(history: list, reason: Any) -> None:
        native_tools.note_finish(reason=reason)
        if (getattr(history, 'require_complete', False) and reason is not None
                and str(reason).lower() not in {'stop', 'end_turn', 'stop_sequence', 'eos_token'}):
            raise AttachmentContextError(
                f'压缩恢复输出未正常完成（{reason}），原文归档保留，可手动重试。'
            )

    @staticmethod
    def _check_compression_stream_end(history: list, finished: bool) -> None:
        native_tools.note_finish(finished=finished)
        if getattr(history, 'require_complete', False) and not finished:
            raise AttachmentContextError('压缩恢复流未收到完整结束标记，原文归档保留，可手动重试。')

    @staticmethod
    def _validate_conversation_request(
        body: Dict[str, Any],
        history: list,
        *,
        prepare_body: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        native_tools.apply_request(body, history, {
            'openai': ModelClient._to_openai_content,
            'openai_compatible': ModelClient._to_openai_content,
            'openai_responses': ModelClient._to_openai_responses_content,
            'gemini': ModelClient._to_gemini_parts,
            'vertex': ModelClient._to_gemini_parts,
            'claude': ModelClient._to_claude_content,
        })
        if prepare_body is not None:
            prepare_body(body)
        try:
            validate_request_body(body, history)
        except AttachmentContextError as exc:
            raise AttachmentContextError(
                f"完整上下文检查未通过，未调用模型，也没有自动减少附件：\n{exc}"
            ) from exc

    @staticmethod
    async def _before_request(history: list) -> None:
        guard = getattr(history, 'before_request', None)
        if guard is not None:
            await guard()
        response = native_tools.current_response()
        if response is not None:
            response.request_attempt()

    @staticmethod
    def _raise_conversation_request_error(history: list, error: Any) -> None:
        from xgent_app.thinking_display import mark_failed
        mark_failed()
        if native_tools.current_response() is not None:
            detail = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
            native_tools.current_response().trace('tool_request_error', stage='provider_error', error=detail[:2000])
            if any(word in detail.lower() for word in ('tools', 'tool_choice', 'function calling', 'function_call')) and any(
                    word in detail.lower() for word in ('not supported', 'unsupported', 'unknown parameter', 'unrecognized', 'not allowed')):
                hint = '\n当前模型或接口不支持 Tool call，请切换“正则围栏”后重试。'
                error = detail[:max(0, 2000 - len(hint))] + hint
        if isinstance(history, ConversationRequest):
            detail = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
            if getattr(history, 'explicit_media', False):
                parts = [part for msg in history if isinstance(msg.get('content'), list)
                         for part in msg['content']]
                detail = redact_media_data(detail, parts)
            raise AttachmentContextError(redact_sensitive_text(detail))

    @staticmethod
    def _provider_response_error(data: Any) -> str:
        """Keep upstream diagnostics within the existing 2000-character budget."""
        raw = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        return redact_sensitive_text(redact_media_data(raw))[:2000]

    @staticmethod
    def _record_http_error(
        *,
        label: str,
        provider_format: str,
        model: str,
        status_code: int,
        raw_error: str,
        history: list,
        trace_id: Optional[str] = None,
        prov_name: str = "",
        stream: bool = False,
    ) -> str:
        """统一处理各模型接口 HTTP 错误的脱敏、trace 与异常抛出。"""
        from xgent_app.error_reporting import summarize_http_error_body, strip_huge_base64_uris
        redacted = redact_sensitive_text(raw_error or '')
        display_error = summarize_http_error_body(redacted)
        trace_error = strip_huge_base64_uris(redacted)
        if len(trace_error) > 4000:
            trace_error = trace_error[:4000] + f'…（原长 {len(redacted):,} 字符）'
        trace_payload: Dict[str, Any] = {
            "trace_id": trace_id,
            "provider_format": provider_format,
            "model": model,
            "status_code": status_code,
            "error": trace_error,
        }
        if prov_name:
            trace_payload["provider"] = prov_name
        if stream or provider_format == "openai_compatible_http":
            trace_payload["stream"] = stream
        write_model_trace("model_error", trace_payload)
        formatted = f"{label} API error ({status_code}): {display_error}"
        ModelClient._raise_conversation_request_error(history, formatted)
        return formatted

    @staticmethod
    def _record_provider_exception(
        exc: Exception,
        *,
        log_prefix: str,
        provider_format: str,
        model: str,
        history: list,
        trace_id: Optional[str] = None,
        prov_name: str = "",
        stream: bool = False,
        log_error: bool = True,
    ) -> Tuple[str, str]:
        """统一处理各模型接口未捕获异常的脱敏日志、trace 与异常抛出，返回 (formatted, safe_str)。"""
        safe_err = redact_sensitive_text(str(exc))
        formatted = format_provider_exception(exc)
        if log_error:
            logger.error(f"{log_prefix}: {safe_err}")
        trace_payload: Dict[str, Any] = {
            "trace_id": trace_id,
            "provider_format": provider_format,
            "model": model,
            "stream": stream,
            "error": formatted,
        }
        if prov_name:
            trace_payload["provider"] = prov_name
        write_model_trace("model_error", trace_payload)
        ModelClient._raise_conversation_request_error(history, formatted)
        return formatted, safe_err

    @staticmethod
    def _trace_model_response(
        *,
        provider_format: str,
        model: str,
        response: Any,
        usage_sink: Optional[List[Dict[str, int]]],
        trace_id: Optional[str] = None,
        prov_name: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "trace_id": trace_id,
            "provider_format": provider_format,
            "model": model,
            "stream": False,
            "response": response,
            "usage": usage_sink[0] if usage_sink else None,
        }
        if prov_name:
            payload["provider"] = prov_name
        if extra:
            payload.update(extra)
        write_model_trace("model_response", payload)

    @staticmethod
    def _parse_sse_json(payload: str, history: list, label: str) -> Optional[Dict[str, Any]]:
        """统一解析 SSE JSON 块；严格模式下损坏分片立即中断避免静默丢失。"""
        try:
            return json.loads(payload)
        except json.JSONDecodeError:
            if getattr(history, 'require_complete', False) or native_tools.current_response() is not None:
                raise AttachmentContextError('模型响应流包含损坏的数据，原文归档保留。')
            logger.debug(f"{label} SSE parse failed: {payload[:200]}")
            return None

    @classmethod
    async def _get_http_client(cls) -> Any:
        """获取进程级共享 HTTP 客户端，复用连接池与 TLS 会话。"""
        client = cls._http_client
        if client is not None and not client.is_closed:
            return client

        if cls._http_client_lock is None:
            cls._http_client_lock = asyncio.Lock()

        async with cls._http_client_lock:
            client = cls._http_client
            if client is None or client.is_closed:
                cls._http_client = httpx.AsyncClient(
                    # 各请求会显式传入自己的 timeout；这里的默认值只是兜底，
                    # 避免任何漏传 timeout 的调用点变成永不超时的静默挂起。
                    timeout=httpx.Timeout(
                        connect=20.0,
                        read=DEFAULT_HTTP_READ_TIMEOUT_SECONDS,
                        write=60.0,
                        pool=60.0,
                    ),
                    follow_redirects=True,
                    limits=httpx.Limits(
                        max_connections=32,
                        max_keepalive_connections=16,
                        keepalive_expiry=30.0,
                    ),
                )
            return cls._http_client

    @classmethod
    @contextlib.asynccontextmanager
    async def _http_client_context(cls):
        """借用共享客户端；退出上下文时只释放响应，不关闭连接池。"""
        yield await cls._get_http_client()

    @classmethod
    async def close_http_client(cls) -> None:
        """关闭共享连接池；后续请求会按需创建新客户端。"""
        client = cls._http_client
        cls._http_client = None
        if client is not None and not client.is_closed:
            await client.aclose()
    
    @staticmethod
    def clean_memories(history_list: list) -> list:
        clean_history = []
        for msg in history_list:
            role = msg.get('role')
            if role == 'model': 
                role = 'assistant'
            if role not in ModelClient._VALID_ROLES:
                continue  # 跳过无效角色
            content = msg.get('content', "") if native_tools.current_response() else native_tools.historical_content(msg)
            normalized_content = ModelClient._normalize_content(content)
            if normalized_content or msg.get('native_calls'):
                clean_history.append({"role": role, "content": normalized_content or '',
                    **{key: copy.deepcopy(msg[key]) for key in ('native_calls', 'native_result', 'native_binding', '_native_continuation') if key in msg}})
        return clean_history

    @staticmethod
    def _normalize_content(content: Any) -> Optional[Any]:
        if isinstance(content, list):
            normalized_parts = []
            for part in content:
                if not isinstance(part, dict):
                    continue

                part_type = part.get('type')
                if part_type == 'text':
                    text = str(part.get('text', '')).strip()
                    if text:
                        normalized_parts.append({"type": "text", "text": text})
                elif part_type == 'image':
                    data = part.get('data')
                    if not data:
                        continue
                    normalized_parts.append({
                        "type": "image",
                        "mime_type": str(part.get('mime_type') or 'image/jpeg'),
                        "data": str(data)
                    })
                elif part_type == 'binary':
                    data = part.get('data')
                    if not data:
                        continue
                    normalized_parts.append({
                        "type": "binary",
                        "mime_type": str(part.get('mime_type') or 'application/octet-stream'),
                        "filename": str(part.get('filename') or 'binary_file'),
                        "data": str(data)
                    })

            return normalized_parts or None

        if content is None:
            return None

        text = str(content)
        return text if text else None

    @staticmethod
    def _binary_unavailable_note(part: Dict[str, Any]) -> str:
        """当前模型无法原生消费该二进制时的占位文本（避免整轮请求硬失败）。"""
        return (
            f"[附件 {part.get('filename', '二进制文件')}"
            f"（{part.get('mime_type', '未知类型')}）无法被当前模型原生读取；"
            "原文件已在服务器磁盘，可用 shell 工具处理或切换到支持该格式的模型。]"
        )

    @staticmethod
    def _to_openai_content(content: Any) -> Any:
        if isinstance(content, str):
            return content

        openai_parts = []
        for part in content or []:
            part_type = part.get('type')
            if part_type == 'text':
                openai_parts.append({"type": "text", "text": part['text']})
            elif part_type == 'image':
                mime_type = part.get('mime_type', 'image/jpeg')
                openai_parts.append({
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{part['data']}"
                    }
                })
            elif part_type == 'binary':
                try:
                    kind = native_binary_kind('openai', part.get('mime_type', 'application/octet-stream'))
                except MediaInputError:
                    # 用户显式媒体输入不支持时必须报错（不能静默丢弃）；仅“恢复的历史附件”
                    # （带 degrade_if_unsupported）降级为文本占位，避免切模型后卡死对话。
                    if not part.get('degrade_if_unsupported'):
                        raise
                    openai_parts.append({"type": "text", "text": ModelClient._binary_unavailable_note(part)})
                    continue
                if kind == 'pdf':
                    openai_parts.append({
                        "type": "file", "file": {
                            "filename": part.get('filename', 'document.pdf'),
                            "file_data": f"data:application/pdf;base64,{part['data']}",
                        },
                    })
                else:
                    openai_parts.append({
                        "type": "input_audio", "input_audio": {"data": part['data'], "format": kind},
                    })

        return openai_parts

    @staticmethod
    def _media_part_to_data_url(part: Dict[str, Any]) -> Optional[str]:
        image_url = part.get('image_url')
        if isinstance(image_url, dict):
            url = str(image_url.get('url') or '')
            if url.lower().startswith(INLINE_MEDIA_PREFIXES):
                return url
        elif isinstance(image_url, str) and image_url.lower().startswith(INLINE_MEDIA_PREFIXES):
            return image_url

        inline_data = part.get('inline_data') or part.get('inlineData')
        if isinstance(inline_data, dict):
            data = inline_data.get('data')
            mime_type = inline_data.get('mime_type') or inline_data.get('mimeType')
            if data and mime_type:
                return f"data:{mime_type};base64,{data}"

        data = part.get('data') or part.get('base64') or part.get('b64_json')
        mime_type = (
            part.get('mime_type')
            or part.get('mimeType')
            or part.get('media_type')
            or part.get('mediaType')
        )
        if data and mime_type and str(mime_type).lower().startswith(('image/', 'video/', 'audio/')):
            return f"data:{mime_type};base64,{data}"

        url = part.get('url')
        if isinstance(url, str) and url.lower().startswith(INLINE_MEDIA_PREFIXES):
            return url

        return None

    @staticmethod
    def _model_content_to_text(content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            pieces = [ModelClient._model_content_to_text(part) for part in content]
            return "\n".join(piece for piece in pieces if piece)
        if isinstance(content, dict):
            # Gemini 的思考分片长得跟正文分片一模一样，只差一个 thought: true。
            # 不过滤就会把思考内容混进回复正文、写进记忆、下一轮再发回给模型。
            if content.get('thought') is True:
                return ""
            pieces: List[str] = []
            text = content.get('text') or content.get('output_text')
            if text:
                pieces.append(str(text))

            data_url = ModelClient._media_part_to_data_url(content)
            if data_url:
                pieces.append(data_url)

            for key in ('content', 'parts', 'images', 'image', 'output'):
                nested = content.get(key)
                if nested is not None:
                    nested_text = ModelClient._model_content_to_text(nested)
                    if nested_text:
                        pieces.append(nested_text)

            return "\n".join(piece for piece in pieces if piece)

        return str(content)

    @staticmethod
    def _chat_completions_api(client: AsyncOpenAI) -> Any:
        """兼容 OpenAI SDK 的动态重载，避免编辑器误报 create() 参数不匹配。"""
        return cast(Any, client.chat.completions)

    @staticmethod
    def _build_stream_timeout(read_timeout: Optional[float] = None) -> Any:
        import httpx
        if read_timeout is None:
            configured_timeout = normalize_stream_timeout(UserDataManager.get('stream_timeout', 0))
            read_timeout = None if configured_timeout <= 0 else configured_timeout
        return httpx.Timeout(connect=20.0, read=read_timeout, write=60.0, pool=60.0)

    # --- ☆ 思考深度参数 ☆ ---
    # 提供商拒绝过思考参数的 (provider_key, model) 组合。降级重试成功后记进来，
    # 后续同组合直接跳过，不再每轮白试一次。
    _thinking_unsupported: set = set()
    # 提供商拒绝过 Claude 显式 Prompt Caching (cache_control) 的 (provider_key, model) 组合。
    _prompt_cache_unsupported: set = set()
    # 提供商拒绝过 Responses API prompt_cache_key 的 (provider_key, model) 组合。
    _responses_cache_key_unsupported: set = set()

    @staticmethod
    def _thinking_reject_key(prov_name: str, model: str) -> str:
        return f"{prov_name}\x00{model}"

    @staticmethod
    def _is_thinking_rejection(error_text: str) -> bool:
        """判断报错是否由思考参数引起，用于决定要不要去掉参数重试。"""
        lowered = str(error_text or "").lower()
        markers = (
            "thinking", "budget_tokens", "thinkingbudget", "thinking_config",
            "reasoning_effort", "reasoning", "thinkingconfig",
        )
        return any(marker in lowered for marker in markers)

    @staticmethod
    def _build_thinking_params(api_format: str, model: str, base_url: str = "",
                               prov_name: str = "") -> Dict[str, Any]:
        """把全局思考档位翻译成当前提供商格式的请求字段。

        返回值直接合并进请求体。返回空字典表示「什么都不发」——AUTO 档位、
        已知不支持的 provider+model 组合，以及无法映射的格式都走这条路。

        Claude 的返回值里会带 max_tokens：Anthropic 要求 max_tokens > budget_tokens，
        沿用调用点硬编码的 4096 会直接 400。
        """
        level = normalize_thinking_level(UserDataManager.get('thinking_level'))
        if level == THINKING_LEVEL_AUTO:
            return {}

        if prov_name and ModelClient._thinking_reject_key(prov_name, model) in ModelClient._thinking_unsupported:
            return {}

        profile = classify_provider_mode(api_format, base_url)

        if profile in {'gemini', 'vertex'}:
            # Gemini 是唯一能显式关闭思考的格式（预算 0）。
            if level == THINKING_LEVEL_OFF:
                return {"generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}}
            budget = THINKING_LEVEL_SPECS[level]["budget"]
            # includeThoughts 保持关闭：思考内容不展示，只统计 token。
            return {"generationConfig": {"thinkingConfig": {"thinkingBudget": budget}}}

        if profile == 'claude':
            # Anthropic 没有「显式关闭」，不发字段就是关闭。
            if level == THINKING_LEVEL_OFF:
                return {}
            budget = THINKING_LEVEL_SPECS[level]["budget"]
            if budget < 0:
                budget = CLAUDE_THINKING_DYNAMIC_BUDGET
            return {
                "thinking": {"type": "enabled", "budget_tokens": budget},
                "max_tokens": max(budget + CLAUDE_THINKING_ANSWER_HEADROOM, CLAUDE_DEFAULT_MAX_TOKENS),
            }

        if profile == 'openai_responses':
            if level == THINKING_LEVEL_OFF:
                return {}
            effort = THINKING_LEVEL_SPECS[level]["effort"]
            mapped_effort = "xhigh" if effort == "max" else effort
            return {"reasoning": {"effort": mapped_effort, "summary": "auto"}}

        # 以下都是 OpenAI 兼容形状。
        if level == THINKING_LEVEL_OFF:
            # 只有 OpenRouter 能显式关闭；其余格式没有对应字段，不发即可。
            if 'openrouter.ai' in (base_url or '').lower():
                return {"reasoning": {"enabled": False}}
            return {}

        effort = THINKING_LEVEL_SPECS[level]["effort"]
        if 'openrouter.ai' in (base_url or '').lower():
            # OpenRouter 的 reasoning.effort 只认 low/medium/high。
            return {"reasoning": {"effort": "high" if effort in {"xhigh", "max"} else effort}}
        return {"reasoning_effort": effort}

    @staticmethod
    def _merge_thinking_params(body: Dict[str, Any], thinking: Dict[str, Any]) -> None:
        """把思考参数并进请求体；generationConfig 走深合并，别覆盖 temperature。"""
        for key, value in thinking.items():
            if key == "generationConfig" and isinstance(body.get(key), dict):
                for sub_key, sub_value in value.items():
                    body[key][sub_key] = sub_value
                continue
            body[key] = value

    @staticmethod
    def _strip_thinking_params(body: Dict[str, Any], thinking: Dict[str, Any],
                               prov_name: str, model: str) -> bool:
        """降级：从请求体里去掉思考参数，并记住这个组合不支持。

        返回 False 表示本来就没加过思考参数，调用方不该重试。
        """
        if not thinking:
            return False
        for key, value in thinking.items():
            if key == "generationConfig" and isinstance(body.get(key), dict):
                for sub_key in value:
                    body[key].pop(sub_key, None)
                continue
            if key == "max_tokens":
                # Claude 的 max_tokens 是伴随思考抬上去的，回落到原默认值。
                body[key] = CLAUDE_DEFAULT_MAX_TOKENS
                continue
            body.pop(key, None)
        if prov_name:
            ModelClient._thinking_unsupported.add(ModelClient._thinking_reject_key(prov_name, model))
        logger.info(f"Provider {prov_name or '?'} / {model} 不支持思考参数，已降级重试并记住该组合")
        return True

    @staticmethod
    async def _iter_sse_payloads(resp: Any):
        event_lines: List[str] = []

        async for line in resp.aiter_lines():
            if line == "":
                if event_lines:
                    payload_lines = []
                    for event_line in event_lines:
                        if event_line.startswith('data:'):
                            payload_lines.append(event_line[5:].lstrip())
                    event_lines.clear()
                    if payload_lines:
                        yield "\n".join(payload_lines)
                continue

            if line.startswith(':'):
                continue

            if line.startswith('data:'):
                event_lines.append(line)

        if event_lines:
            payload_lines = []
            for event_line in event_lines:
                if event_line.startswith('data:'):
                    payload_lines.append(event_line[5:].lstrip())
            if payload_lines:
                yield "\n".join(payload_lines)

    @staticmethod
    async def fetch_knowledge(prov_name: str, api_key: str, base_url: str, api_format: str = 'openai') -> list:
        """获取可用模型列表；兼容旧调用方，仅返回模型数组。"""
        models, _ = await ModelClient.fetch_knowledge_detailed(
            prov_name, api_key, base_url, api_format=api_format
        )
        return models

    @staticmethod
    async def fetch_knowledge_detailed(prov_name: str, api_key: str, base_url: str,
                                       api_format: str = 'openai') -> Tuple[list, Optional[str]]:
        """获取模型列表，同时返回适合展示给用户的失败原因。"""
        selected_key = get_next_api_key(prov_name, api_key)
        if not selected_key:
            return [], "没有可用的 API Key。"

        try:
            if api_format in {'gemini', 'vertex'}:
                models = await ModelClient._fetch_gemini_models(selected_key, base_url)
                return models, None
            if api_format == 'claude':
                return await ModelClient._fetch_claude_models(selected_key, base_url), None
            if api_format in {'openai_compatible', 'openai_responses'}:
                return await ModelClient._fetch_openai_compatible_models(selected_key, base_url)

            # 默认 openai 格式：先尝试通过 OpenAI SDK 获取
            try:
                client = PortalManager.get_portal(prov_name, selected_key, base_url)
                response = await client.models.list(timeout=MODEL_LIST_TIMEOUT_SECONDS)
                model_ids = []
                for m in (getattr(response, 'data', None) or []):
                    if hasattr(m, 'id'):
                        model_ids.append(m.id)
                    elif isinstance(m, dict) and 'id' in m:
                        model_ids.append(m['id'])
                    elif isinstance(m, str):
                        model_ids.append(m)
                    else:
                        model_ids.append(str(m))
                models = sorted([
                    m for m in model_ids
                    if 'embedding' not in m.lower() and 'audio' not in m.lower() and 'rerank' not in m.lower()
                ])
                if models:
                    await ModelClient._remember_model_limits(
                        base_url, [
                            item.model_dump() if hasattr(item, 'model_dump') else item
                            for item in (getattr(response, 'data', None) or [])
                        ],
                    )
                    return models, None
            except Exception as sdk_err:
                logger.debug(f"OpenAI SDK models.list failed for {prov_name}, falling back to HTTP probe: {sdk_err}")

            # 自动无缝降级：走多端点自适应 HTTP 获取
            return await ModelClient._fetch_openai_compatible_models(selected_key, base_url)
        except Exception as e:
            error_text = format_provider_exception(e)
            logger.error(f"Fetch Error ({prov_name}/{api_format}): {error_text}")
            return [], error_text

    @staticmethod
    @capture_stream
    async def think_and_reply_stream(prov_name: str, api_key: str, base_url: str,
                                      model: str, system_prompt: str, history: list,
                                      max_tokens: Optional[int] = None, api_format: str = 'openai',
                                      usage_sink: Optional[List[Dict[str, int]]] = None,
                                      trace_id: Optional[str] = None,
                                      conversation_context: bool = False):
        """流式回复生成器 - 支持多种 API 格式"""
        if conversation_context:
            history, max_tokens = await ModelClient._prepare_conversation_request(
                prov_name, base_url, model, system_prompt, history, max_tokens,
            )
        if api_format in {'gemini', 'vertex'}:
            async for chunk in ModelClient._stream_gemini(api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name):
                yield chunk
            return
        elif api_format == 'claude':
            async for chunk in ModelClient._stream_claude(api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name):
                yield chunk
            return
        elif api_format == 'openai_compatible':
            async for chunk in ModelClient._stream_openai_compatible_http(api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name):
                yield chunk
            return
        elif api_format == 'openai_responses':
            async for chunk in ModelClient._stream_openai_responses(api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name):
                yield chunk
            return

        # OpenAI 兼容格式
        client = PortalManager.get_portal(prov_name, api_key, base_url)
        messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
        for msg in ModelClient.clean_memories(history):
            messages.append({
                "role": msg['role'],
                "content": ModelClient._to_openai_content(msg['content'])
            })

        yielded_any_text = False
        finished = False
        last_response = None
        try:
            request_kwargs = {
                "model": model,
                "messages": messages,
                "stream": True,
            }
            ModelClient._apply_openai_chat_params(request_kwargs, model, max_tokens)
            ModelClient._maybe_apply_openai_prompt_cache(request_kwargs, prov_name, model, system_prompt)
            thinking_params = ModelClient._build_thinking_params(
                api_format, model, base_url, prov_name
            )
            ModelClient._merge_thinking_params(request_kwargs, thinking_params)
            ModelClient._validate_conversation_request(request_kwargs, history)
            ModelClient._validate_conversation_request(
                {**request_kwargs, "stream_options": {"include_usage": True}}, history,
            )
            write_model_trace("model_request", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": api_format,
                "model": model,
                "stream": True,
                "request": request_kwargs,
                "stream_options": {"include_usage": True},
            })
            include_stream_usage = True
            stream = None
            for attempt in range(5):
                try:
                    await ModelClient._before_request(history)
                    extra_opts = {"stream_options": {"include_usage": True}} if include_stream_usage else {}
                    stream = await ModelClient._chat_completions_api(client).create(
                        **request_kwargs,
                        **extra_opts,
                    )
                    break
                except Exception as e:
                    err_text = str(e).lower()
                    if attempt >= 4:
                        raise
                    if ModelClient._retry_adjust_openai_chat_body(
                        request_kwargs, thinking_params, err_text, prov_name, model
                    ):
                        if max_tokens is None:
                            request_kwargs.pop("max_tokens", None)
                            request_kwargs.pop("max_completion_tokens", None)
                        continue
                    if include_stream_usage and ("stream_options" in err_text or "include_usage" in err_text):
                        logger.info(f"Provider {prov_name} does not support stream usage metadata; retrying without it")
                        include_stream_usage = False
                        continue
                    raise
            
            # 用 async with 持有 stream：async for 中途抛错或生成器被提前关闭时，
            # 底层响应也能确定性释放，不依赖 GC。
            async with stream:
                async for chunk in stream:
                    record_token_usage(usage_sink, _value_from_obj(chunk, 'usage'))
                    if chunk.choices:
                        last_response = chunk.model_dump()
                        reason = getattr(chunk.choices[0], 'finish_reason', None)
                        ModelClient._check_compression_completion(history, reason)
                        finished = finished or reason is not None
                        chunk_text = ModelClient._openai_sdk_message_text(
                            chunk.choices[0].delta, stream=True,
                        )
                        if chunk_text:
                            yielded_any_text = True
                            yield chunk_text
                        elif (_value_from_obj(chunk.choices[0].delta, 'reasoning_content') or _value_from_obj(chunk.choices[0].delta, 'reasoning_details')):
                            yield ''
            ModelClient._check_compression_stream_end(history, finished)
            if not yielded_any_text and not native_tools.has_calls():
                error = ModelClient._provider_response_error(last_response) if last_response is not None else '模型未返回有效内容。'
                ModelClient._raise_conversation_request_error(history, error)
                yield error

        except AttachmentContextError:
            raise
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e, log_prefix="Stream Think Error",
                provider_format=api_format, model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=True,
            )
            yield formatted

    @staticmethod
    @capture_complete
    async def think_and_reply(prov_name: str, api_key: str, base_url: str,
                              model: str, system_prompt: str, history: list,
                              max_tokens: Optional[int] = None,
                              api_format: str = 'openai',
                              usage_sink: Optional[List[Dict[str, int]]] = None,
                              trace_id: Optional[str] = None,
                              conversation_context: bool = False) -> Tuple[Optional[str], Optional[str]]:
        """非流式回复（备用）"""
        if conversation_context:
            history, max_tokens = await ModelClient._prepare_conversation_request(
                prov_name, base_url, model, system_prompt, history, max_tokens,
            )
        if api_format in {'gemini', 'vertex'}:
            return await ModelClient._complete_gemini(
                api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name
            )
        if api_format == 'claude':
            return await ModelClient._complete_claude(
                api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name
            )
        if api_format == 'openai_compatible':
            return await ModelClient._complete_openai_compatible_http(
                api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name
            )
        if api_format == 'openai_responses':
            return await ModelClient._complete_openai_responses(
                api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name
            )

        client = PortalManager.get_portal(prov_name, api_key, base_url)
        messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
        for msg in ModelClient.clean_memories(history):
            messages.append({
                "role": msg['role'],
                "content": ModelClient._to_openai_content(msg['content'])
            })

        try:
            started_at = time.monotonic()
            request_kwargs = {
                "model": model,
                "messages": messages,
            }
            ModelClient._apply_openai_chat_params(request_kwargs, model, max_tokens)
            ModelClient._maybe_apply_openai_prompt_cache(request_kwargs, prov_name, model, system_prompt)
            thinking_params = ModelClient._build_thinking_params(
                api_format, model, base_url, prov_name
            )
            ModelClient._merge_thinking_params(request_kwargs, thinking_params)
            ModelClient._validate_conversation_request(request_kwargs, history)
            write_model_trace("model_request", {
                "trace_id": trace_id,
                "provider": prov_name,
                "provider_format": api_format,
                "model": model,
                "stream": False,
                "request": request_kwargs,
            })
            # 必须显式设超时：连接静默中断（TCP 半开、代理丢包）时 SDK 默认会
            # 一直挂着，非流式又没有增量输出，界面会永远停在“非流式输出中...”。
            completion = None
            for attempt in range(4):
                try:
                    await ModelClient._before_request(history)
                    completion = await ModelClient._chat_completions_api(client).create(
                        **request_kwargs,
                        timeout=ModelClient._build_stream_timeout(),
                    )
                    break
                except Exception as e:
                    if attempt >= 3 or not ModelClient._retry_adjust_openai_chat_body(
                        request_kwargs, thinking_params, str(e), prov_name, model
                    ):
                        raise
                    if max_tokens is None:
                        request_kwargs.pop("max_tokens", None)
                        request_kwargs.pop("max_completion_tokens", None)
            if not completion or not completion.choices:
                ModelClient._raise_conversation_request_error(history, "模型未返回有效内容。")
                return None, "对方暂时没反应，用户稍后再试试？"
            record_token_usage(usage_sink, _value_from_obj(completion, 'usage'))

            choice = completion.choices[0]
            content = ModelClient._openai_sdk_message_text(choice.message)
            if not content and not native_tools.has_calls():
                error = ModelClient._provider_response_error(completion.model_dump())
                ModelClient._raise_conversation_request_error(history, error)
                return None, error

            finish_reason = getattr(choice, 'finish_reason', None)
            ModelClient._check_compression_completion(history, finish_reason)
            logger.info(
                f"OpenAI non-stream completed: provider={prov_name}, model={model}, "
                f"finish_reason={finish_reason}, text_len={len(content)}, "
                f"elapsed={time.monotonic() - started_at:.2f}s, "
                f"max_tokens_param={max_tokens}"
            )
            ModelClient._trace_model_response(
                provider_format=api_format, model=model,
                response=content, usage_sink=usage_sink,
                trace_id=trace_id, prov_name=prov_name,
                extra={
                    "finish_reason": finish_reason,
                    "elapsed_seconds": time.monotonic() - started_at,
                },
            )
            return content, None
        except AttachmentContextError:
            raise
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e,
                log_prefix=f"Think Error: provider={prov_name}, model={model}, api_format={api_format}, error_type={type(e).__name__}",
                provider_format=api_format, model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=False,
            )
            return None, formatted

# --- ☆ 全局消息记录器 ☆ ---
