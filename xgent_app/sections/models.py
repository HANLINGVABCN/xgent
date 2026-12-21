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

from xgent_app.media_response import separate as separate_media, reply as provider_reply
from xgent_app.thinking_display import capture_stream, capture_complete, observe as observe_thinking
from xgent_app import tool_calls as native_tools
from xgent_app.prompt_cache import (
    apply_claude_prompt_cache,
    is_prompt_cache_rejection,
    strip_claude_prompt_cache,
)
import copy

class ModelClient:
    _VALID_ROLES = {'user', 'assistant', 'system'}
    _http_client: Optional[Any] = None
    _http_client_lock = None  # 延迟创建，避免在导入阶段绑定事件循环
    _discovered_model_limits: Dict[str, Dict[str, Any]] = {}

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
        request = ConversationRequest(history, limits, system_prompt)
        request.require_complete = frozen
        return request, reserved_output_tokens(limits, max_tokens)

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

    _GEMINI_SAFETY_SETTINGS = [
        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    ]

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
        error_text = redact_sensitive_text(raw_error or '')
        trace_payload: Dict[str, Any] = {
            "trace_id": trace_id,
            "provider_format": provider_format,
            "model": model,
            "status_code": status_code,
            "error": error_text,
        }
        if prov_name:
            trace_payload["provider"] = prov_name
        if stream or provider_format == "openai_compatible_http":
            trace_payload["stream"] = stream
        write_model_trace("model_error", trace_payload)
        formatted = f"{label} API error ({status_code}): {error_text}"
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

    @staticmethod
    def _build_gemini_request_body(
        *,
        system_prompt: str,
        history: list,
        model: str,
        base_url: str,
        prov_name: str,
        max_tokens: Optional[int],
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        generation_config: Dict[str, Any] = {"temperature": 0.7}
        if max_tokens is not None:
            generation_config["maxOutputTokens"] = max_tokens
        body: Dict[str, Any] = {
            "contents": ModelClient._build_gemini_contents(history),
            "generationConfig": generation_config,
            "safetySettings": [dict(item) for item in ModelClient._GEMINI_SAFETY_SETTINGS],
        }
        if system_prompt:
            body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        thinking_params = ModelClient._build_thinking_params('gemini', model, base_url, prov_name)
        ModelClient._merge_thinking_params(body, thinking_params)
        ModelClient._validate_conversation_request(body, history)
        return body, thinking_params

    @staticmethod
    def _build_claude_request_body(
        *,
        system_prompt: str,
        history: list,
        model: str,
        base_url: str,
        prov_name: str,
        max_tokens: Optional[int],
        stream: bool,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        body: Dict[str, Any] = {
            "model": model,
            "messages": ModelClient._build_claude_messages(history),
            "max_tokens": max_tokens if max_tokens is not None else CLAUDE_DEFAULT_MAX_TOKENS,
        }
        if stream:
            body["stream"] = True
            if system_prompt:
                body["system"] = system_prompt
        else:
            body["system"] = system_prompt
        thinking_params = ModelClient._build_thinking_params('claude', model, base_url, prov_name)
        if thinking_params and max_tokens is not None:
            budget = thinking_params["thinking"]["budget_tokens"]
            thinking_params["max_tokens"] = max(max_tokens, budget + CLAUDE_THINKING_ANSWER_HEADROOM)
        ModelClient._merge_thinking_params(body, thinking_params)
        cache_state: Dict[str, Any] = {}

        def _prepare_claude_body(req_body: Dict[str, Any]) -> None:
            if ModelClient._should_apply_claude_prompt_cache(prov_name, model):
                cache_state.update(apply_claude_prompt_cache(req_body))

        ModelClient._validate_conversation_request(body, history, prepare_body=_prepare_claude_body)
        return body, thinking_params, cache_state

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
    def _to_openai_responses_content(content: Any, *, role: str = 'user') -> List[Dict[str, Any]]:
        text_type = 'output_text' if role == 'assistant' else 'input_text'
        if isinstance(content, str):
            return [{"type": text_type, "text": content}] if content else []

        parts: List[Dict[str, Any]] = []
        for part in content or []:
            part_type = part.get('type')
            if part_type == 'text':
                parts.append({"type": text_type, "text": part['text']})
            elif role == 'assistant':
                continue
            elif part_type == 'image':
                mime_type = part.get('mime_type', 'image/jpeg')
                parts.append({
                    "type": "input_image",
                    "image_url": f"data:{mime_type};base64,{part['data']}",
                })
            elif part_type == 'binary':
                try:
                    native_binary_kind('openai_responses', part.get('mime_type', 'application/octet-stream'))
                except MediaInputError:
                    if not part.get('degrade_if_unsupported'):
                        raise
                    parts.append({"type": text_type, "text": ModelClient._binary_unavailable_note(part)})
                    continue
                parts.append({
                    "type": "input_file",
                    "filename": part.get('filename', 'document.pdf'),
                    "file_data": f"data:application/pdf;base64,{part['data']}",
                })
        return parts

    @staticmethod
    def _build_openai_responses_input(history: list) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for msg in ModelClient.clean_memories(history):
            role = 'developer' if msg['role'] == 'system' else msg['role']
            parts = ModelClient._to_openai_responses_content(msg['content'], role=role)
            if parts:
                items.append({
                    "type": "message",
                    "role": role,
                    "content": parts,
                })
        return items

    @staticmethod
    def _openai_responses_url(base_url: str) -> str:
        clean = (base_url or '').rstrip('/')
        if clean.endswith('/responses'):
            return clean
        return f"{clean}/responses"

    @staticmethod
    def _responses_model_disallows_temperature(model: str) -> bool:
        tail = str(model or '').strip().lower().rsplit('/', 1)[-1]
        return bool(re.match(r'^(?:o[134](?:$|[-.])|gpt-5(?:$|[-.])|codex(?:$|[-.]))', tail))

    @staticmethod
    def _to_gemini_parts(content: Any) -> List[Dict[str, Any]]:
        if isinstance(content, str):
            return [{"text": content}]

        gemini_parts = []
        for part in content or []:
            part_type = part.get('type')
            if part_type == 'text':
                gemini_parts.append({"text": part['text']})
            elif part_type == 'image':
                gemini_parts.append({
                    "inline_data": {
                        "mime_type": part.get('mime_type', 'image/jpeg'),
                        "data": part['data']
                    }
                })
            elif part_type == 'binary':
                gemini_parts.append({
                    "inline_data": {
                        "mime_type": part.get('mime_type', 'application/octet-stream'),
                        "data": part['data']
                    }
                })

        return gemini_parts

    @staticmethod
    def _to_claude_content(content: Any) -> Any:
        if isinstance(content, str):
            return content

        claude_parts = []
        for part in content or []:
            part_type = part.get('type')
            if part_type == 'text':
                claude_parts.append({"type": "text", "text": part['text']})
            elif part_type == 'image':
                claude_parts.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": part.get('mime_type', 'image/jpeg'),
                        "data": part['data']
                    }
                })
            elif part_type == 'binary':
                try:
                    native_binary_kind('claude', part.get('mime_type', 'application/octet-stream'))
                except MediaInputError:
                    if not part.get('degrade_if_unsupported'):
                        raise
                    claude_parts.append({"type": "text", "text": ModelClient._binary_unavailable_note(part)})
                    continue
                claude_parts.append({
                    "type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": part['data']},
                    "title": part.get('filename', 'document.pdf'),
                })

        return claude_parts

    @staticmethod
    def _build_gemini_contents(history: list) -> List[Dict[str, Any]]:
        contents = []
        for msg in ModelClient.clean_memories(history):
            role = 'model' if msg['role'] == 'assistant' else 'user'
            parts = ModelClient._to_gemini_parts(msg['content'])
            if parts:
                if contents and contents[-1]['role'] == 'model' and role == 'model':
                    contents[-1]['parts'].extend(parts)
                else:
                    contents.append({"role": role, "parts": parts})
        return contents

    @staticmethod
    def _build_claude_messages(history: list) -> List[Dict[str, Any]]:
        messages = []
        for msg in ModelClient.clean_memories(history):
            # Claude 消息仅支持 user/assistant；系统旁白（[系统操作] 前缀）降级为 user 保留内容
            role = 'user' if msg['role'] == 'system' else msg['role']
            content = ModelClient._to_claude_content(msg['content'])
            if messages and messages[-1]['role'] == 'assistant' and role == 'assistant':
                prev = messages[-1]['content']
                prev_parts = prev if isinstance(prev, list) else [{'type': 'text', 'text': prev}]
                next_parts = content if isinstance(content, list) else [{'type': 'text', 'text': content}]
                messages[-1]['content'] = prev_parts + next_parts
            else:
                messages.append({
                    "role": role,
                    "content": content
                })
        return messages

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
    def _extract_gemini_text_response(data: Dict[str, Any]) -> Optional[str]:
        native_tools.observe(data, 'gemini')
        observe_thinking(data, 'gemini')
        data = separate_media(data, 'gemini')
        candidates = data.get('candidates', [])
        if not candidates:
            return None

        text_parts = []
        for part in candidates[0].get('content', {}).get('parts', []):
            if not isinstance(part, dict):
                continue
            if part.get('thought') is True:
                continue
            text = ModelClient._model_content_to_text(part)
            if text:
                text_parts.append(text)

        full_text = '\n'.join(text_parts).strip()
        return provider_reply(full_text) or None

    @staticmethod
    def _extract_claude_text_response(data: Dict[str, Any]) -> Optional[str]:
        native_tools.observe(data, 'claude')
        observe_thinking(data, 'claude')
        text_parts = []
        for block in data.get('content', []):
            if not isinstance(block, dict):
                continue
            if block.get('type') != 'text':
                continue
            text = block.get('text', '')
            if text:
                text_parts.append(text)

        full_text = ''.join(text_parts).strip()
        return full_text or None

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
    def _should_apply_claude_prompt_cache(prov_name: str, model: str) -> bool:
        if not normalize_bool(UserDataManager.get('claude_prompt_caching', True), True):
            return False
        if prov_name and ModelClient._thinking_reject_key(prov_name, model) in ModelClient._prompt_cache_unsupported:
            return False
        return True

    @staticmethod
    def _strip_claude_prompt_cache(
        body: Dict[str, Any],
        cache_state: Dict[str, Any],
        prov_name: str,
        model: str,
    ) -> bool:
        if not strip_claude_prompt_cache(body, cache_state):
            return False
        if prov_name:
            ModelClient._prompt_cache_unsupported.add(
                ModelClient._thinking_reject_key(prov_name, model)
            )
        logger.info(
            f"Provider {prov_name or '?'} / {model} 不支持 Claude Prompt Caching，已降级重试并记住该组合"
        )
        return True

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
    def _openai_compatible_headers(api_key: str, accept: str = "application/json") -> Dict[str, str]:
        return {
            **PROVIDER_HTTP_HEADERS,
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": accept,
        }

    @staticmethod
    def _build_openai_messages(system_prompt: str, history: list) -> List[Dict[str, Any]]:
        messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
        for msg in ModelClient.clean_memories(history):
            messages.append({
                "role": msg['role'],
                "content": ModelClient._to_openai_content(msg['content'])
            })
        return messages

    @staticmethod
    def _openai_message_media_data_urls(message: Any) -> List[str]:
        """提取 message/delta 顶层的 images 数组（画图网关的常见返回形状）。

        OpenAI 官方 chat.completion 没有 images 字段；new-api 系、vertex
        中转等画图网关会把生成图放在 message.images[].image_url.url 里，
        正文 content 留空。不提取就会把含整张图 base64 的 JSON 当错误
        文本吐给用户，媒体生成必然失败。
        """
        if not isinstance(message, dict):
            return []
        images = message.get('images')
        if not isinstance(images, list):
            return []

        urls: List[str] = []
        for part in images:
            if not isinstance(part, dict):
                continue
            data_url = ModelClient._media_part_to_data_url(part)
            if not data_url:
                # OpenAI Images API 惯例：b64_json 裸数据不带 mime，按 png。
                b64 = part.get('b64_json')
                if isinstance(b64, str) and b64:
                    data_url = f"data:image/png;base64,{b64}"
            if data_url and data_url not in urls:
                urls.append(data_url)
        return urls

    @staticmethod
    def _extract_openai_compatible_text(data: Dict[str, Any], *, stream: bool = False) -> str:
        native_tools.observe(data, stream=stream)
        observe_thinking(data)
        data = separate_media(data)
        texts: List[str] = []
        media_urls: List[str] = []
        structured_media = False
        _seen_b64 = set()
        for choice in data.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message") or {}
            delta = choice.get("delta") or {}
            for value in (message.get("content"), delta.get("content"), choice.get("text")):
                text = ModelClient._model_content_to_text(value)
                if text:
                    texts.append(text)
                    if not isinstance(value, str) and contains_inline_generated_media(text):
                        structured_media = True
            # 画图网关把生成图放在 message/delta 顶层的 images 数组里，
            # content 留空；只读 content 会把整份 JSON 当错误文本吐出去。
            # 按 base64 内容去重：同一张图可能以不同 mime（image/png vs
            # image/jpeg）出现两份，按完整 data URL 比较会漏过去重，
            # 导致同一张图存盘/发送两次。
            for entry in (message, delta):
                for data_url in ModelClient._openai_message_media_data_urls(entry):
                    b64_key = data_url.split(';base64,', 1)[-1] if ';base64,' in data_url else data_url
                    if b64_key not in _seen_b64:
                        _seen_b64.add(b64_key)
                        media_urls.append(data_url)
        combined_text = "".join(texts)
        # 同一张图可能同时出现在 content 和 images 里，别重复拼两份。按完整
        # data URL 比较会漏掉跨 mime 的同图（content 里 png、images 里 jpeg），
        # 所以改比 base64 内容：content 里出现的 base64，images 里就别再拼了。
        content_b64_keys = {
            part.split(';base64,', 1)[-1]
            for part in combined_text.split('\n')
            if ';base64,' in part
        }
        deduped_urls = [
            u for u in media_urls
            if (u.split(';base64,', 1)[-1] if ';base64,' in u else u) not in content_b64_keys
        ]
        # 多个 data URL 必须用换行分隔：''.join 会让下游正则贪婪吃掉下一个
        # data URL 的 "data" 前缀、在 ":" 处断裂，残留整段 base64 进 text，
        # 撑爆对话上下文（实测 4.6MB 图残留 230 万字符 base64）。
        if deduped_urls:
            media_text = "\n".join(deduped_urls)
            combined_text = f"{combined_text}\n{media_text}" if combined_text else media_text
        if stream and (media_urls or structured_media):
            return f"\n{combined_text}\n"
        return provider_reply(combined_text)

    @staticmethod
    def _openai_sdk_message_text(message: Any, *, stream: bool = False) -> str:
        try:
            dumped = message.model_dump()
        except Exception:
            dumped = {}
        if not isinstance(dumped, dict):
            dumped = {}
        content = _value_from_obj(message, 'content')
        if content is not None:
            dumped['content'] = content
        # Use the same content/images extraction for SDK replies and deltas.
        return ModelClient._extract_openai_compatible_text(
            {"choices": [{"message": dumped}]}, stream=stream,
        )

    @staticmethod
    def _extract_openai_compatible_sse_text(text: str, usage_sink: Optional[List[Dict[str, int]]] = None,
                                           history: Optional[list] = None) -> str:
        texts: List[str] = []
        finished = False
        for raw_line in (text or "").splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                finished = True
                continue
            if not payload:
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                if getattr(history, 'require_complete', False) or native_tools.current_response() is not None:
                    raise AttachmentContextError('模型响应包含损坏的数据，原文归档保留，可手动重试。')
                continue
            if data.get("error"):
                ModelClient._raise_conversation_request_error(history, data["error"])
            record_token_usage(usage_sink, data.get("usage"))
            for choice in data.get('choices') or []:
                reason = choice.get('finish_reason')
                ModelClient._check_compression_completion(history, reason)
                finished = finished or reason is not None
            chunk_text = ModelClient._extract_openai_compatible_text(data, stream=True)
            if chunk_text:
                texts.append(chunk_text)
        if getattr(history, 'require_complete', False) and not finished:
            raise AttachmentContextError('压缩响应中途结束，原文归档保留，可手动重试。')
        native_tools.note_finish(finished=finished)
        return provider_reply("".join(texts))

    @staticmethod
    async def _fetch_openai_compatible_models(api_key: str, base_url: str) -> Tuple[list, Optional[str]]:
        import httpx
        clean_url = (base_url or "").rstrip('/')
        if not clean_url:
            return [], "Base URL 为空，无法获取模型列表"

        candidates = [f"{clean_url}/models"]
        if clean_url.endswith('/v1'):
            candidates.append(f"{clean_url[:-3].rstrip('/')}/models")
        else:
            candidates.append(f"{clean_url}/v1/models")
        candidates.append(f"{clean_url}/api/tags")      # Ollama
        candidates.append(f"{clean_url}/api/v1/models")  # OpenRouter / Proxies

        last_error = None
        headers = ModelClient._openai_compatible_headers(api_key)

        async with ModelClient._http_client_context() as client:
            for url in candidates:
                try:
                    resp = await client.get(url, headers=headers, timeout=12.0)
                    if resp.status_code == 200:
                        try:
                            data = resp.json()
                        except Exception:
                            continue

                        items = []
                        if isinstance(data, list):
                            items = data
                        elif isinstance(data, dict):
                            items = data.get("data") or data.get("models") or data.get("tags") or data.get("model_list") or []
                            if isinstance(items, dict):
                                items = list(items.values())

                        model_ids = []
                        for m in items:
                            mid = None
                            if isinstance(m, dict):
                                mid = m.get("id") or m.get("name") or m.get("model")
                            elif isinstance(m, str):
                                mid = m
                            else:
                                mid = str(m)
                            if mid:
                                mid_str = str(mid).strip()
                                if mid_str.startswith("models/"):
                                    mid_str = mid_str[len("models/"):]
                                if mid_str:
                                    model_ids.append(mid_str)

                        chat_models = [
                            m for m in model_ids
                            if 'embedding' not in m.lower() and 'rerank' not in m.lower() and 'bge-' not in m.lower()
                        ]
                        final_models = sorted(set(chat_models if chat_models else model_ids))
                        if final_models:
                            await ModelClient._remember_model_limits(base_url, items)
                            return final_models, None
                    elif resp.status_code in {401, 403}:
                        err_text = redact_sensitive_text(resp.text or "")[:400]
                        last_error = f"HTTP {resp.status_code} 鉴权失败：{err_text or 'API Key 无效或未授权'}"
                        break
                    elif resp.status_code != 404:
                        last_error = f"HTTP {resp.status_code}：{redact_sensitive_text(resp.text or '')[:400]}"
                except httpx.TimeoutException:
                    last_error = "请求超时，未能从提供商接口获取模型列表"
                except Exception as e:
                    last_error = format_provider_exception(e)

        if last_error:
            return [], last_error
        return [], "未在提供商接口端点发现模型列表服务 (HTTP 404)。您可以点击『➕ 手写』直接手动添加模型名称。"

    @staticmethod
    def _apply_openai_chat_params(body: Dict[str, Any], model: str, max_tokens: Optional[int]) -> None:
        """按模型家族设置 temperature 与 max_tokens / max_completion_tokens。"""
        if ModelClient._responses_model_disallows_temperature(model):
            if max_tokens is not None:
                body["max_completion_tokens"] = max_tokens
        else:
            body["temperature"] = 0.7
            if max_tokens is not None:
                body["max_tokens"] = max_tokens

    @staticmethod
    def _retry_adjust_openai_chat_body(body: Dict[str, Any], thinking_params: Dict[str, Any],
                                       error_text: str, prov_name: str, model: str) -> bool:
        """针对 Chat Completions 上游 4xx 自动转换 max_tokens/max_completion_tokens、剔除 temperature 或思考参数。"""
        lowered = str(error_text or "").lower()
        if "max_tokens" in body and "max_completion_tokens" in lowered:
            body["max_completion_tokens"] = body.pop("max_tokens")
            logger.info(f"Provider {prov_name or '?'} / {model} 要求使用 max_completion_tokens，已自动切换重试")
            return True
        if "max_completion_tokens" in body and "max_completion_tokens" in lowered:
            body["max_tokens"] = body.pop("max_completion_tokens")
            logger.info(f"Provider {prov_name or '?'} / {model} 不支持 max_completion_tokens，已回退为 max_tokens 重试")
            return True
        if "temperature" in body and "temperature" in lowered:
            body.pop("temperature", None)
            logger.info(f"Provider {prov_name or '?'} / {model} 不支持 temperature 参数，已移除重试")
            return True
        if ModelClient._is_thinking_rejection(lowered):
            if ModelClient._strip_thinking_params(body, thinking_params, prov_name, model):
                return True
        return False

    @staticmethod
    async def _complete_openai_compatible_http(api_key: str, base_url: str, model: str,
                                              system_prompt: str, history: list,
                                              max_tokens: Optional[int] = None,
                                              usage_sink: Optional[List[Dict[str, int]]] = None,
                                              trace_id: Optional[str] = None,
                                              prov_name: str = "") -> Tuple[Optional[str], Optional[str]]:
        import httpx
        url = f"{base_url.rstrip('/')}/chat/completions"
        body: Dict[str, Any] = {
            "model": model,
            "messages": ModelClient._build_openai_messages(system_prompt, history),
            "stream": False,
        }
        ModelClient._apply_openai_chat_params(body, model, max_tokens)
        thinking_params = ModelClient._build_thinking_params(
            'openai_compatible', model, base_url, prov_name
        )
        ModelClient._merge_thinking_params(body, thinking_params)

        ModelClient._validate_conversation_request(body, history)
        write_model_trace("model_request", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": "openai_compatible_http",
            "model": model,
            "stream": False,
            "request": body,
        })

        try:
            async with ModelClient._http_client_context() as client:
                resp = None
                for attempt in range(4):
                    await ModelClient._before_request(history)
                    resp = await client.post(
                        url,
                        json=body,
                        headers=ModelClient._openai_compatible_headers(api_key),
                        timeout=ModelClient._build_stream_timeout(),
                    )
                    if resp.status_code >= 400 and attempt < 3:
                        if ModelClient._retry_adjust_openai_chat_body(
                            body, thinking_params, resp.text or '', prov_name, model
                        ):
                            continue
                    break
            if resp.status_code >= 400:
                return None, ModelClient._record_http_error(
                    label="OpenAI compatible",
                    provider_format="openai_compatible_http",
                    model=model,
                    status_code=resp.status_code,
                    raw_error=resp.text or '',
                    history=history,
                    trace_id=trace_id,
                    prov_name=prov_name,
                    stream=False,
                )

            raw_text = resp.text or ""
            if raw_text.lstrip().startswith("data:"):
                text = ModelClient._extract_openai_compatible_sse_text(raw_text, usage_sink, history)
                if text or native_tools.has_calls():
                    ModelClient._trace_model_response(
                        provider_format="openai_compatible_http",
                        model=model, response=text, usage_sink=usage_sink,
                        trace_id=trace_id, prov_name=prov_name,
                    )
                    return text, None
                error = raw_text[:2000] or "对方暂时没反应，用户稍后再试试？"
                ModelClient._raise_conversation_request_error(history, error)
                return None, error

            data = resp.json()
            if data.get("error"):
                ModelClient._raise_conversation_request_error(history, data["error"])
            record_token_usage(usage_sink, data.get("usage"))
            for choice in data.get('choices') or []:
                ModelClient._check_compression_completion(history, choice.get('finish_reason'))
            text = ModelClient._extract_openai_compatible_text(data)
            if text or native_tools.has_calls():
                ModelClient._trace_model_response(
                    provider_format="openai_compatible_http",
                    model=model, response=text, usage_sink=usage_sink,
                    trace_id=trace_id, prov_name=prov_name,
                )
                return text, None
            error = ModelClient._provider_response_error(data)
            ModelClient._raise_conversation_request_error(history, error)
            return None, error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout:
            ModelClient._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            return None, "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e, log_prefix="OpenAI compatible Non-Stream Error",
                provider_format="openai_compatible_http", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=False, log_error=False,
            )
            return None, formatted

    @staticmethod
    async def _stream_openai_compatible_http(api_key: str, base_url: str, model: str,
                                            system_prompt: str, history: list,
                                            max_tokens: Optional[int] = None,
                                            usage_sink: Optional[List[Dict[str, int]]] = None,
                                            trace_id: Optional[str] = None,
                                            prov_name: str = ""):
        import httpx
        url = f"{base_url.rstrip('/')}/chat/completions"
        body: Dict[str, Any] = {
            "model": model,
            "messages": ModelClient._build_openai_messages(system_prompt, history),
            "stream": True,
        }
        ModelClient._apply_openai_chat_params(body, model, max_tokens)
        thinking_params = ModelClient._build_thinking_params(
            'openai_compatible', model, base_url, prov_name
        )
        ModelClient._merge_thinking_params(body, thinking_params)

        ModelClient._validate_conversation_request(body, history)
        write_model_trace("model_request", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": "openai_compatible_http",
            "model": model,
            "stream": True,
            "request": body,
        })

        yielded_any_text = False
        finished = False
        last_response = None
        try:
            async with ModelClient._http_client_context() as client:
                # 最多 4 轮：按需依次兼容 max_completion_tokens / temperature / 思考参数拒绝。
                for attempt in range(4):
                    await ModelClient._before_request(history)
                    async with client.stream(
                        "POST",
                        url,
                        json=body,
                        headers=ModelClient._openai_compatible_headers(api_key, "text/event-stream"),
                        timeout=ModelClient._build_stream_timeout(),
                    ) as resp:
                        if resp.status_code >= 400:
                            error_body = await resp.aread()
                            error_text = redact_sensitive_text(error_body.decode(errors='replace'))
                            if attempt < 3 and ModelClient._retry_adjust_openai_chat_body(
                                body, thinking_params, error_text, prov_name, model
                            ):
                                continue
                            yield ModelClient._record_http_error(
                                label="OpenAI compatible",
                                provider_format="openai_compatible_http",
                                model=model,
                                status_code=resp.status_code,
                                raw_error=error_text,
                                history=history,
                                trace_id=trace_id,
                                prov_name=prov_name,
                                stream=True,
                            )
                            return

                        async for payload in ModelClient._iter_sse_payloads(resp):
                            if payload == '[DONE]':
                                finished = True
                                break
                            data = ModelClient._parse_sse_json(payload, history, "OpenAI compatible")
                            if data is None:
                                continue
                            if data.get("error"):
                                ModelClient._raise_conversation_request_error(history, data["error"])
                            if data.get('choices'):
                                last_response = data
                            record_token_usage(usage_sink, data.get("usage"))
                            for choice in (data.get('choices') or [])[:1]:
                                reason = choice.get('finish_reason')
                                ModelClient._check_compression_completion(history, reason)
                                finished = finished or reason is not None
                            text = ModelClient._extract_openai_compatible_text(data, stream=True)
                            if text:
                                yielded_any_text = True
                                yield text
                            elif any((c.get('delta') or {}).get('reasoning_content') or (c.get('delta') or {}).get('reasoning') or (c.get('delta') or {}).get('reasoning_details') for c in data.get('choices', [])):
                                yield ''
                    # 流正常跑完，不要进入第二轮重试。
                    break

            ModelClient._check_compression_stream_end(history, finished)
            if not yielded_any_text and not native_tools.has_calls():
                if last_response is not None:
                    error = ModelClient._provider_response_error(last_response)
                    ModelClient._raise_conversation_request_error(history, error)
                    yield error
                    return
                ModelClient._raise_conversation_request_error(history, "模型未返回有效内容。")
                text, error = await ModelClient._complete_openai_compatible_http(
                    api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name
                )
                if text:
                    yield text
                elif error:
                    ModelClient._raise_conversation_request_error(history, error)
                    yield error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout:
            ModelClient._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            yield "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e, log_prefix="OpenAI compatible Stream Error",
                provider_format="openai_compatible_http", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=True, log_error=False,
            )
            yield formatted

    @staticmethod
    def _responses_cache_key(prov_name: str, model: str) -> Optional[str]:
        if prov_name and ModelClient._thinking_reject_key(prov_name, model) in ModelClient._responses_cache_key_unsupported:
            return None
        from xgent_app.conversations import current_scope
        scope = current_scope(required=False)
        if scope is None or not scope.conversation_id:
            return None
        digest = hashlib.sha256(f"{prov_name}\x00{model}\x00{scope.conversation_id}".encode("utf-8")).hexdigest()[:24]
        return f"xgent-{digest}"

    @staticmethod
    def _build_openai_responses_body(model: str, system_prompt: str, history: list,
                                     max_tokens: Optional[int], base_url: str, prov_name: str,
                                     *, stream: bool) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        body: Dict[str, Any] = {
            "model": model,
            "input": ModelClient._build_openai_responses_input(history),
            "stream": stream,
        }
        if system_prompt:
            body["instructions"] = system_prompt
        if max_tokens is not None:
            body["max_output_tokens"] = max_tokens
        cache_key = ModelClient._responses_cache_key(prov_name, model)
        if cache_key:
            body["prompt_cache_key"] = cache_key
        thinking_params = ModelClient._build_thinking_params(
            'openai_responses', model, base_url, prov_name
        )
        ModelClient._merge_thinking_params(body, thinking_params)
        if not thinking_params and not ModelClient._responses_model_disallows_temperature(model):
            body["temperature"] = 0.7
        ModelClient._validate_conversation_request(body, history)
        return body, thinking_params

    @staticmethod
    def _retry_adjust_openai_responses_body(body: Dict[str, Any], thinking_params: Dict[str, Any],
                                            error_text: str, prov_name: str, model: str) -> bool:
        lowered = str(error_text or '').lower()
        if 'prompt_cache_key' in body and 'prompt_cache_key' in lowered:
            body.pop('prompt_cache_key', None)
            if prov_name:
                ModelClient._responses_cache_key_unsupported.add(
                    ModelClient._thinking_reject_key(prov_name, model)
                )
            logger.info(f"Provider {prov_name or '?'} / {model} 不支持 prompt_cache_key，已移除重试并记住该组合")
            return True
        reasoning = body.get('reasoning')
        if isinstance(reasoning, dict) and 'summary' in reasoning and 'summary' in lowered:
            updated = {k: v for k, v in reasoning.items() if k != 'summary'}
            if updated:
                body['reasoning'] = updated
            else:
                body.pop('reasoning', None)
            logger.info(f"Provider {prov_name or '?'} / {model} 不支持 reasoning.summary，已去掉摘要字段重试")
            return True
        if ModelClient._is_thinking_rejection(lowered):
            if ModelClient._strip_thinking_params(body, thinking_params, prov_name, model):
                return True
        if 'temperature' in body and 'temperature' in lowered:
            body.pop('temperature', None)
            logger.info(f"Provider {prov_name or '?'} / {model} 不支持 temperature 参数，已移除重试")
            return True
        return False

    @staticmethod
    def _extract_openai_responses_text(data: Dict[str, Any], *, observe_hooks: bool = True) -> str:
        if observe_hooks:
            native_tools.observe(data, 'openai_responses', stream=False)
            observe_thinking(data, 'openai_responses')
            data = separate_media(data, 'openai_responses')
        texts: List[str] = []
        for item in data.get('output') or []:
            if not isinstance(item, dict):
                continue
            if item.get('type') == 'message':
                for part in item.get('content') or []:
                    if not isinstance(part, dict):
                        continue
                    part_type = part.get('type')
                    if part_type in {'output_text', 'text'} and isinstance(part.get('text'), str) and part['text']:
                        texts.append(part['text'])
                    elif part_type == 'refusal' and isinstance(part.get('refusal'), str) and part['refusal']:
                        texts.append(part['refusal'])
        if not texts and isinstance(data.get('output_text'), str) and data['output_text']:
            texts.append(data['output_text'])
        return provider_reply(''.join(texts))

    @staticmethod
    def _extract_openai_responses_sse_text(raw_text: str,
                                           usage_sink: Optional[List[Dict[str, int]]] = None,
                                           history: Optional[list] = None) -> str:
        texts: List[str] = []
        finished = False
        completed_resp = None
        for raw_line in (raw_text or '').splitlines():
            line = raw_line.strip()
            if not line.startswith('data:'):
                continue
            payload = line[5:].strip()
            if payload == '[DONE]':
                finished = True
                continue
            if not payload:
                continue
            data = ModelClient._parse_sse_json(payload, history, 'OpenAI Responses')
            if data is None:
                continue
            if data.get('type') == 'error' or data.get('error'):
                ModelClient._raise_conversation_request_error(history, data.get('error') or data)
            if data.get('type') == 'response.failed':
                err = (data.get('response') or {}).get('error') or '模型响应失败'
                ModelClient._raise_conversation_request_error(history, err)
            native_tools.observe(data, 'openai_responses', stream=True)
            observe_thinking(data, 'openai_responses')
            separate_media(data, 'openai_responses')
            resp_obj = data.get('response') if isinstance(data.get('response'), dict) else {}
            record_token_usage(usage_sink, data.get('usage') or resp_obj.get('usage'))
            event_type = data.get('type')
            if event_type in {'response.output_text.delta', 'response.refusal.delta'}:
                delta = data.get('delta')
                if isinstance(delta, str) and delta:
                    texts.append(delta)
            elif event_type == 'response.completed':
                completed_resp = resp_obj
                ModelClient._check_compression_completion(history, 'stop')
                finished = True
            elif event_type == 'response.incomplete':
                reason = (resp_obj.get('incomplete_details') or {}).get('reason') or 'incomplete'
                ModelClient._check_compression_completion(history, reason)
                finished = True
        if not texts and isinstance(completed_resp, dict):
            fallback_text = ModelClient._extract_openai_responses_text(completed_resp, observe_hooks=False)
            if fallback_text:
                texts.append(str(fallback_text))
        if getattr(history, 'require_complete', False) and not finished:
            raise AttachmentContextError('压缩响应中途结束，原文归档保留，可手动重试。')
        native_tools.note_finish(finished=finished)
        return provider_reply(''.join(texts))

    @staticmethod
    async def _complete_openai_responses(api_key: str, base_url: str, model: str,
                                         system_prompt: str, history: list,
                                         max_tokens: Optional[int] = None,
                                         usage_sink: Optional[List[Dict[str, int]]] = None,
                                         trace_id: Optional[str] = None,
                                         prov_name: str = "") -> Tuple[Optional[str], Optional[str]]:
        import httpx
        url = ModelClient._openai_responses_url(base_url)
        body, thinking_params = ModelClient._build_openai_responses_body(
            model, system_prompt, history, max_tokens, base_url, prov_name, stream=False
        )
        write_model_trace("model_request", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": "openai_responses",
            "model": model,
            "stream": False,
            "request": body,
        })

        try:
            async with ModelClient._http_client_context() as client:
                resp = None
                for attempt in range(4):
                    await ModelClient._before_request(history)
                    resp = await client.post(
                        url,
                        json=body,
                        headers=ModelClient._openai_compatible_headers(api_key),
                        timeout=ModelClient._build_stream_timeout(),
                    )
                    if resp.status_code >= 400 and attempt < 3:
                        if ModelClient._retry_adjust_openai_responses_body(
                            body, thinking_params, resp.text or '', prov_name, model
                        ):
                            continue
                    break

            if resp.status_code >= 400:
                return None, ModelClient._record_http_error(
                    label="OpenAI Responses",
                    provider_format="openai_responses",
                    model=model,
                    status_code=resp.status_code,
                    raw_error=resp.text or '',
                    history=history,
                    trace_id=trace_id,
                    prov_name=prov_name,
                    stream=False,
                )

            raw_text = resp.text or ''
            if raw_text.lstrip().startswith(('data:', 'event:')):
                text = ModelClient._extract_openai_responses_sse_text(raw_text, usage_sink, history)
                if text or native_tools.has_calls():
                    ModelClient._trace_model_response(
                        provider_format="openai_responses",
                        model=model, response=text, usage_sink=usage_sink,
                        trace_id=trace_id, prov_name=prov_name,
                    )
                    return text, None
                error = raw_text[:2000] or "对方暂时没反应，用户稍后再试试？"
                ModelClient._raise_conversation_request_error(history, error)
                return None, error

            data = resp.json()
            if data.get('error'):
                ModelClient._raise_conversation_request_error(history, data['error'])
            if str(data.get('status') or '').lower() == 'failed':
                err = data.get('error') or '模型响应失败'
                ModelClient._raise_conversation_request_error(history, err)
            record_token_usage(usage_sink, data.get('usage'))
            status = str(data.get('status') or '').lower()
            if status == 'incomplete':
                reason = (data.get('incomplete_details') or {}).get('reason') or 'incomplete'
                ModelClient._check_compression_completion(history, reason)
            elif status == 'completed':
                ModelClient._check_compression_completion(history, 'stop')
            text = ModelClient._extract_openai_responses_text(data)
            if text or native_tools.has_calls():
                ModelClient._trace_model_response(
                    provider_format="openai_responses",
                    model=model, response=text, usage_sink=usage_sink,
                    trace_id=trace_id, prov_name=prov_name,
                )
                return text, None
            error = ModelClient._provider_response_error(data)
            ModelClient._raise_conversation_request_error(history, error)
            return None, error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout:
            ModelClient._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            return None, "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e, log_prefix="OpenAI Responses Non-Stream Error",
                provider_format="openai_responses", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=False, log_error=False,
            )
            return None, formatted

    @staticmethod
    async def _stream_openai_responses(api_key: str, base_url: str, model: str,
                                       system_prompt: str, history: list,
                                       max_tokens: Optional[int] = None,
                                       usage_sink: Optional[List[Dict[str, int]]] = None,
                                       trace_id: Optional[str] = None,
                                       prov_name: str = ""):
        import httpx
        url = ModelClient._openai_responses_url(base_url)
        body, thinking_params = ModelClient._build_openai_responses_body(
            model, system_prompt, history, max_tokens, base_url, prov_name, stream=True
        )
        write_model_trace("model_request", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": "openai_responses",
            "model": model,
            "stream": True,
            "request": body,
        })

        yielded_any_text = False
        finished = False
        last_response = None
        try:
            async with ModelClient._http_client_context() as client:
                for attempt in range(4):
                    await ModelClient._before_request(history)
                    async with client.stream(
                        "POST",
                        url,
                        json=body,
                        headers=ModelClient._openai_compatible_headers(api_key, "text/event-stream"),
                        timeout=ModelClient._build_stream_timeout(),
                    ) as resp:
                        if resp.status_code >= 400:
                            error_body = await resp.aread()
                            error_text = redact_sensitive_text(error_body.decode(errors='replace'))
                            if attempt < 3 and ModelClient._retry_adjust_openai_responses_body(
                                body, thinking_params, error_text, prov_name, model
                            ):
                                continue
                            yield ModelClient._record_http_error(
                                label="OpenAI Responses",
                                provider_format="openai_responses",
                                model=model,
                                status_code=resp.status_code,
                                raw_error=error_text,
                                history=history,
                                trace_id=trace_id,
                                prov_name=prov_name,
                                stream=True,
                            )
                            return

                        async for payload in ModelClient._iter_sse_payloads(resp):
                            if payload == '[DONE]':
                                finished = True
                                break
                            data = ModelClient._parse_sse_json(payload, history, "OpenAI Responses")
                            if data is None:
                                continue
                            event_type = data.get('type')
                            if event_type == 'error' or data.get('error'):
                                err = data.get('error') or data
                                ModelClient._raise_conversation_request_error(history, err)
                                yield f"API错误: {ModelClient._provider_response_error({'error': err})}"
                                return
                            if event_type == 'response.failed':
                                err = (data.get('response') or {}).get('error') or '模型响应失败'
                                ModelClient._raise_conversation_request_error(history, err)
                                yield f"API错误: {ModelClient._provider_response_error({'error': err})}"
                                return

                            native_tools.observe(data, 'openai_responses', stream=True)
                            observe_thinking(data, 'openai_responses')
                            separate_media(data, 'openai_responses')

                            resp_obj = data.get('response') if isinstance(data.get('response'), dict) else None
                            if resp_obj is not None:
                                last_response = resp_obj
                                record_token_usage(usage_sink, resp_obj.get('usage'))
                            if data.get('usage'):
                                record_token_usage(usage_sink, data.get('usage'))

                            if event_type in {'response.output_text.delta', 'response.refusal.delta'}:
                                delta = data.get('delta')
                                if isinstance(delta, str) and delta:
                                    yielded_any_text = True
                                    yield delta
                            elif event_type in {'response.reasoning_summary_text.delta', 'response.reasoning_text.delta'}:
                                yield ''
                            elif event_type == 'response.completed':
                                ModelClient._check_compression_completion(history, 'stop')
                                finished = True
                                if not yielded_any_text and not native_tools.has_calls() and resp_obj:
                                    fallback_text = ModelClient._extract_openai_responses_text(resp_obj, observe_hooks=False)
                                    if fallback_text:
                                        yielded_any_text = True
                                        yield str(fallback_text)
                            elif event_type == 'response.incomplete':
                                reason = ((resp_obj or {}).get('incomplete_details') or {}).get('reason') or 'incomplete'
                                ModelClient._check_compression_completion(history, reason)
                                finished = True
                    break

            ModelClient._check_compression_stream_end(history, finished)
            if not yielded_any_text and not native_tools.has_calls():
                if last_response is not None:
                    fallback_text = ModelClient._extract_openai_responses_text(last_response, observe_hooks=False)
                    if fallback_text:
                        yield str(fallback_text)
                        return
                    error = ModelClient._provider_response_error(last_response)
                    ModelClient._raise_conversation_request_error(history, error)
                    yield error
                    return
                ModelClient._raise_conversation_request_error(history, "模型未返回有效内容。")
                text, error = await ModelClient._complete_openai_responses(
                    api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name
                )
                if text:
                    yield text
                elif error:
                    ModelClient._raise_conversation_request_error(history, error)
                    yield error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout:
            ModelClient._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            yield "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e, log_prefix="OpenAI Responses Stream Error",
                provider_format="openai_responses", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=True, log_error=False,
            )
            yield formatted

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
    async def _complete_gemini(api_key: str, base_url: str, model: str,
                               system_prompt: str, history: list,
                               max_tokens: Optional[int] = None,
                               usage_sink: Optional[List[Dict[str, int]]] = None,
                               trace_id: Optional[str] = None,
                               prov_name: str = "") -> Tuple[Optional[str], Optional[str]]:
        import httpx

        url = f"{base_url.rstrip('/')}/models/{model}:generateContent"
        headers = {**PROVIDER_HTTP_HEADERS, "Accept": "application/json", "x-goog-api-key": api_key}
        try:
            async with ModelClient._http_client_context() as client:
                body, thinking_params = ModelClient._build_gemini_request_body(
                    system_prompt=system_prompt, history=history,
                    model=model, base_url=base_url, prov_name=prov_name,
                    max_tokens=max_tokens,
                )
                write_model_trace("model_request", {
                    "trace_id": trace_id,
                    "provider_format": "gemini",
                    "model": model,
                    "stream": False,
                    "request_body": body,
                })
                await ModelClient._before_request(history)
                resp = await client.post(
                    url,
                    json=body,
                    headers=headers,
                    timeout=ModelClient._build_stream_timeout(),
                )
                if resp.status_code != 200 and ModelClient._is_thinking_rejection(resp.text or ''):
                    if ModelClient._strip_thinking_params(body, thinking_params, prov_name, model):
                        await ModelClient._before_request(history)
                        resp = await client.post(
                            url,
                            json=body,
                            headers=headers,
                            timeout=ModelClient._build_stream_timeout(),
                        )

                if resp.status_code != 200:
                    return None, ModelClient._record_http_error(
                        label="Gemini", provider_format="gemini", model=model,
                        status_code=resp.status_code, raw_error=resp.text or '',
                        history=history, trace_id=trace_id, stream=False,
                    )

                data = resp.json()
                if data.get("error"):
                    ModelClient._raise_conversation_request_error(history, data["error"])
                record_token_usage(usage_sink, data.get('usageMetadata'))
                candidates = data.get('candidates', [])
                finish_reason = candidates[0].get('finishReason') if candidates else None
                ModelClient._check_compression_completion(history, finish_reason)
                text = ModelClient._extract_gemini_text_response(data)
                logger.info(
                    f"Gemini non-stream completed: model={model}, "
                    f"finishReason={finish_reason}, text_len={len(text or '')}, "
                    f"candidates={len(candidates)}, max_tokens_param={max_tokens}"
                )

                if text or native_tools.has_calls():
                    ModelClient._trace_model_response(
                        provider_format="gemini", model=model,
                        response=text, usage_sink=usage_sink, trace_id=trace_id,
                    )
                    return text, None

                logger.warning(
                    f"Gemini non-stream returned no text; finishReason={finish_reason}, keys={list(data.keys())[:5]}"
                )
                error = ModelClient._provider_response_error(data)
                ModelClient._raise_conversation_request_error(history, error)
                return None, error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Gemini Non-Stream Read Timeout: {e}")
            ModelClient._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            return None, "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e, log_prefix="Gemini Non-Stream Error",
                provider_format="gemini", model=model,
                history=history, trace_id=trace_id, stream=False,
            )
            return None, formatted

    @staticmethod
    async def _complete_claude(api_key: str, base_url: str, model: str,
                               system_prompt: str, history: list,
                               max_tokens: Optional[int] = None,
                               usage_sink: Optional[List[Dict[str, int]]] = None,
                               trace_id: Optional[str] = None,
                               prov_name: str = "") -> Tuple[Optional[str], Optional[str]]:
        import httpx

        url = f"{base_url.rstrip('/')}/messages"
        headers = {
            **PROVIDER_HTTP_HEADERS,
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "application/json"
        }
        try:
            async with ModelClient._http_client_context() as client:
                body, thinking_params, cache_state = ModelClient._build_claude_request_body(
                    system_prompt=system_prompt, history=history,
                    model=model, base_url=base_url, prov_name=prov_name,
                    max_tokens=max_tokens, stream=False,
                )
                write_model_trace("model_request", {
                    "trace_id": trace_id,
                    "provider_format": "claude",
                    "model": model,
                    "stream": False,
                    "request_body": body,
                })
                resp = None
                for attempt in range(3):
                    await ModelClient._before_request(history)
                    resp = await client.post(
                        url,
                        json=body,
                        headers=headers,
                        timeout=ModelClient._build_stream_timeout(),
                    )
                    if resp.status_code == 200 or attempt >= 2:
                        break
                    raw_err = resp.text or ''
                    if (
                        ModelClient._is_thinking_rejection(raw_err)
                        and ModelClient._strip_thinking_params(body, thinking_params, prov_name, model)
                    ):
                        if max_tokens is not None:
                            body["max_tokens"] = max_tokens
                        continue
                    if (
                        is_prompt_cache_rejection(raw_err, cache_state)
                        and ModelClient._strip_claude_prompt_cache(body, cache_state, prov_name, model)
                    ):
                        continue
                    break

                if resp.status_code != 200:
                    return None, ModelClient._record_http_error(
                        label="Claude", provider_format="claude", model=model,
                        status_code=resp.status_code, raw_error=resp.text or '',
                        history=history, trace_id=trace_id, stream=False,
                    )

                data = resp.json()
                if data.get("error"):
                    ModelClient._raise_conversation_request_error(history, data["error"])
                record_token_usage(usage_sink, data.get('usage'))
                stop_reason = data.get('stop_reason')
                ModelClient._check_compression_completion(history, stop_reason)
                text = ModelClient._extract_claude_text_response(data)
                logger.info(
                    f"Claude non-stream completed: model={model}, "
                    f"stop_reason={stop_reason}, text_len={len(text or '')}, "
                    f"max_tokens_param={max_tokens}"
                )

                if text or native_tools.has_calls():
                    ModelClient._trace_model_response(
                        provider_format="claude", model=model,
                        response=text, usage_sink=usage_sink, trace_id=trace_id,
                    )
                    return text, None

                logger.warning(
                    f"Claude non-stream returned no text; stop_reason={stop_reason}, keys={list(data.keys())[:5]}"
                )
                error = ModelClient._provider_response_error(data)
                ModelClient._raise_conversation_request_error(history, error)
                return None, error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Claude Non-Stream Read Timeout: {e}")
            ModelClient._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            return None, "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = ModelClient._record_provider_exception(
                e, log_prefix="Claude Non-Stream Error",
                provider_format="claude", model=model,
                history=history, trace_id=trace_id, stream=False,
            )
            return None, formatted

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
    def _format_gemini_models_error(status_code: int, response_text: str) -> str:
        """把 Gemini models.list 错误转换为不泄露 Key 的可操作提示。"""
        redacted = redact_sensitive_text(response_text or '')
        message = ''
        reason = ''
        try:
            payload = json.loads(response_text or '{}')
            error = payload.get('error') or {}
            message = str(error.get('message') or '').strip()
            for detail in error.get('details') or []:
                if isinstance(detail, dict) and detail.get('reason'):
                    reason = str(detail['reason']).strip()
                    break
        except (TypeError, ValueError, json.JSONDecodeError):
            pass

        if status_code == 401 and reason == 'ACCESS_TOKEN_TYPE_UNSUPPORTED':
            return (
                "Google Gemini 鉴权失败（401 / ACCESS_TOKEN_TYPE_UNSUPPORTED）。"
                "这通常是因为该端点是原生 Gemini 接口，但 Key 包含了多余符号，或反向代理网关未正确放行。"
                "请检查并重新粘贴原始 Key。"
            )

        detail = message or redacted[:800] or '响应正文为空'
        suffix = f" / {reason}" if reason else ''
        return f"Gemini 模型列表请求失败（HTTP {status_code}{suffix}）：{detail}"

    @staticmethod
    async def _fetch_gemini_models(api_key: str, base_url: str) -> list:
        """获取 Google 原生 Gemini 模型列表，并处理分页及真实鉴权错误。"""
        import httpx

        clean_url = (base_url or "").rstrip('/')
        if 'generativelanguage.googleapis.com' in clean_url:
            if not clean_url.endswith('/v1beta') and not clean_url.endswith('/v1') and '/openai' not in clean_url:
                clean_url = f"{clean_url}/v1beta"
        url = f"{clean_url}/models"
        headers = {**PROVIDER_HTTP_HEADERS, "Accept": "application/json", "x-goog-api-key": api_key}
        models: List[str] = []
        page_token: Optional[str] = None
        seen_tokens: set = set()

        async with ModelClient._http_client_context() as client:
            for _ in range(20):
                params: Dict[str, Any] = {"pageSize": 1000}
                if page_token:
                    params["pageToken"] = page_token
                resp = await client.get(url, headers=headers, params=params, timeout=15.0)
                if resp.status_code != 200:
                    # 尝试带 ?key= 查询参数
                    resp = await client.get(url, headers={**PROVIDER_HTTP_HEADERS, "Accept": "application/json"}, params={**params, "key": api_key}, timeout=15.0)
                if resp.status_code != 200:
                    error = ModelClient._format_gemini_models_error(resp.status_code, resp.text or '')
                    logger.error(error)
                    raise RuntimeError(error)

                data = resp.json()
                raw_models = data.get('models', []) if isinstance(data, dict) else []
                await ModelClient._remember_model_limits(base_url, raw_models)
                for model_data in raw_models:
                    if not isinstance(model_data, dict):
                        if isinstance(model_data, str):
                            name = model_data.split('/')[-1]
                            if name and 'embedding' not in name.lower():
                                models.append(name)
                        continue
                    supported_methods = model_data.get('supportedGenerationMethods') or []
                    if supported_methods and not any(
                        method in supported_methods
                        for method in ('generateContent', 'streamGenerateContent')
                    ):
                        continue
                    name = str(model_data.get('name') or '')
                    if '/' in name:
                        name = name.split('/')[-1]
                    if name and 'embedding' not in name.lower():
                        models.append(name)

                next_token = data.get('nextPageToken') if isinstance(data, dict) else None
                if not next_token or next_token in seen_tokens:
                    break
                seen_tokens.add(next_token)
                page_token = next_token

        return sorted(set(models))

    _CLAUDE_FALLBACK_MODELS = (
        'claude-opus-4-5',
        'claude-sonnet-4-5',
        'claude-haiku-4-5',
        'claude-sonnet-4-20250514',
        'claude-opus-4-20250514',
        'claude-3-7-sonnet-20250219',
        'claude-3-5-sonnet-20241022',
        'claude-3-5-haiku-20241022',
    )

    @staticmethod
    async def _fetch_claude_models(api_key: str = "", base_url: str = "") -> list:
        """优先调用 Anthropic /models 分页接口动态拉取模型，不兼容网关自动回退常用列表。"""
        fallback = list(ModelClient._CLAUDE_FALLBACK_MODELS)
        clean_url = (base_url or "").rstrip('/')
        if not api_key or not clean_url:
            return fallback

        if 'api.anthropic.com' in clean_url and not clean_url.endswith('/v1'):
            clean_url = f"{clean_url}/v1"
        url = f"{clean_url}/models"
        headers = {
            **PROVIDER_HTTP_HEADERS,
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "accept": "application/json",
        }
        models: List[str] = []
        raw_items: List[Any] = []
        after_id: Optional[str] = None
        seen_cursors: set = set()

        try:
            async with ModelClient._http_client_context() as client:
                for _ in range(10):
                    params: Dict[str, Any] = {"limit": 1000}
                    if after_id:
                        params["after_id"] = after_id
                    resp = await client.get(
                        url,
                        headers=headers,
                        params=params,
                        timeout=MODEL_LIST_TIMEOUT_SECONDS,
                    )
                    if resp.status_code == 401:
                        body_text = resp.text or ''
                        lowered = body_text.lower()
                        if 'authentication_error' in lowered or 'invalid x-api-key' in lowered:
                            raise RuntimeError(
                                f"Claude 鉴权失败（HTTP 401）：{redact_sensitive_text(body_text)[:600]}"
                            )
                        logger.debug(f"Claude /models returned 401 without auth error marker, falling back: {url}")
                        return fallback
                    if resp.status_code != 200:
                        logger.debug(f"Claude /models returned HTTP {resp.status_code}, falling back to default list")
                        return fallback

                    data = resp.json()
                    items = data.get('data', []) if isinstance(data, dict) else []
                    if not isinstance(items, list):
                        return fallback
                    for item in items:
                        if isinstance(item, dict):
                            raw_items.append(item)
                            model_id = str(item.get('id') or '').strip()
                        elif isinstance(item, str):
                            model_id = item.strip()
                        else:
                            continue
                        low = model_id.lower()
                        if model_id and 'embedding' not in low and 'rerank' not in low:
                            models.append(model_id)

                    has_more = bool(data.get('has_more')) if isinstance(data, dict) else False
                    next_cursor = str(data.get('last_id') or '').strip() if isinstance(data, dict) else ''
                    if not has_more or not next_cursor or next_cursor in seen_cursors:
                        break
                    seen_cursors.add(next_cursor)
                    after_id = next_cursor
        except RuntimeError:
            raise
        except Exception as exc:
            logger.debug(f"Claude /models probe failed, falling back to default list: {exc}")
            return fallback

        if not models:
            return fallback
        if raw_items:
            await ModelClient._remember_model_limits(base_url, raw_items)
        return list(dict.fromkeys(models))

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
    async def _stream_gemini(api_key: str, base_url: str, model: str,
                              system_prompt: str, history: list, max_tokens: Optional[int] = None,
                              usage_sink: Optional[List[Dict[str, int]]] = None,
                              trace_id: Optional[str] = None,
                              prov_name: str = ""):
        """Google 原生 Gemini 流式回复（Gemini / Vertex 通用）"""
        import httpx

        url = f"{base_url.rstrip('/')}/models/{model}:streamGenerateContent?alt=sse"
        headers = {**PROVIDER_HTTP_HEADERS, "Accept": "text/event-stream", "x-goog-api-key": api_key}
        body, thinking_params = ModelClient._build_gemini_request_body(
            system_prompt=system_prompt, history=history,
            model=model, base_url=base_url, prov_name=prov_name,
            max_tokens=max_tokens,
        )
        write_model_trace("model_request", {
            "trace_id": trace_id,
            "provider_format": "gemini",
            "model": model,
            "stream": True,
            "request_body": body,
        })

        try:
            event_count = 0
            text_event_count = 0
            finished = False
            last_response = None
            last_payload_time = time.monotonic()
            async with ModelClient._http_client_context() as client:
              # 最多两轮：第一轮带思考参数，被拒时去掉参数重开一次流。
              for attempt in range(2):
                await ModelClient._before_request(history)
                async with client.stream(
                    'POST',
                    url,
                    json=body,
                    headers=headers,
                    timeout=ModelClient._build_stream_timeout(),
                ) as resp:
                    if resp.status_code != 200:
                        error_body = await resp.aread()
                        error_text = redact_sensitive_text(error_body.decode(errors='replace'))
                        if (
                            attempt == 0
                            and ModelClient._is_thinking_rejection(error_text)
                            and ModelClient._strip_thinking_params(body, thinking_params, prov_name, model)
                        ):
                            continue
                        yield ModelClient._record_http_error(
                            label="Gemini", provider_format="gemini", model=model,
                            status_code=resp.status_code, raw_error=error_text,
                            history=history, trace_id=trace_id, stream=True,
                        )
                        return
                    
                    async for payload in ModelClient._iter_sse_payloads(resp):
                        now = time.monotonic()
                        gap = now - last_payload_time
                        last_payload_time = now
                        event_count += 1
                        if gap >= 1.5:
                            logger.warning(f"Gemini SSE gap {gap:.2f}s before event #{event_count}")

                        if payload == '[DONE]':
                            finished = True
                            logger.info(f"Gemini stream done after {event_count} events, {text_event_count} text events")
                            break

                        data = ModelClient._parse_sse_json(payload, history, "Gemini")
                        if data is None:
                            continue

                        if data.get("error"):
                            ModelClient._raise_conversation_request_error(history, data["error"])
                        if data.get('candidates') or data.get('promptFeedback'):
                            last_response = data
                        native_tools.observe(data, 'gemini', stream=True)
                        thought_event = observe_thinking(data, 'gemini')
                        if thought_event:
                            yield ''
                        record_token_usage(usage_sink, data.get('usageMetadata'))

                        data = separate_media(data, 'gemini')
                        from xgent_app.media_response import current_media
                        if current_media.get() and current_media.get().parts:
                            yield ''
                        candidates = data.get('candidates', [])
                        if candidates:
                            reason = candidates[0].get('finishReason')
                            ModelClient._check_compression_completion(history, reason)
                            finished = finished or reason is not None
                            parts = candidates[0].get('content', {}).get('parts', [])
                            yielded_any_text = False
                            for part in parts:
                                if isinstance(part, dict) and part.get('thought') is True:
                                    continue
                                text = ModelClient._model_content_to_text(part)
                                if text:
                                    yielded_any_text = True
                                    text_event_count += 1
                                    if isinstance(part, dict) and ModelClient._media_part_to_data_url(part):
                                        text = f"\n{text}\n"
                                    yield text
                            if not yielded_any_text and not native_tools.has_calls():
                                finish_reason = candidates[0].get('finishReason')
                                part_shapes = [sorted(part.keys()) for part in parts if isinstance(part, dict)]
                                logger.warning(
                                    f"Gemini event #{event_count} had no text parts; finishReason={finish_reason}, part_keys={part_shapes[:3]}"
                                )
                        else:
                            logger.warning(f"Gemini event #{event_count} had no candidates: {payload[:200]}")
                # 流正常跑完，不要进入第二轮重试。
                break
            ModelClient._check_compression_stream_end(history, finished)
            from xgent_app.media_response import current_media
            if not text_event_count and not native_tools.has_calls() and not (current_media.get() and current_media.get().parts):
                error = ModelClient._provider_response_error(last_response) if last_response is not None else 'Gemini 未返回有效内容。'
                ModelClient._raise_conversation_request_error(history, error)
                yield error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Gemini Stream Read Timeout: {e}")
            ModelClient._raise_conversation_request_error(history, "Gemini 流式连接超时。")
            yield "📖 Gemini 流式连接超时，像是线路在回复途中被中断了，请稍后再试试"
        except Exception as e:
            _, safe_err = ModelClient._record_provider_exception(
                e, log_prefix="Gemini Stream Error",
                provider_format="gemini", model=model,
                history=history, trace_id=trace_id, stream=True,
            )
            yield f"Gemini 连接失败: {safe_err[:150]}"
    
    @staticmethod
    async def _stream_claude(api_key: str, base_url: str, model: str,
                              system_prompt: str, history: list, max_tokens: Optional[int] = None,
                              usage_sink: Optional[List[Dict[str, int]]] = None,
                              trace_id: Optional[str] = None,
                              prov_name: str = ""):
        """Claude (Anthropic) 流式回复"""
        import httpx

        url = f"{base_url.rstrip('/')}/messages"
        headers = {
            **PROVIDER_HTTP_HEADERS,
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        body, thinking_params, cache_state = ModelClient._build_claude_request_body(
            system_prompt=system_prompt, history=history,
            model=model, base_url=base_url, prov_name=prov_name,
            max_tokens=max_tokens, stream=True,
        )
        write_model_trace("model_request", {
            "trace_id": trace_id,
            "provider_format": "claude",
            "model": model,
            "stream": True,
            "request_body": body,
        })

        yielded_any_text = False
        finished = False
        last_response = None
        try:
            async with ModelClient._http_client_context() as client:
              # 最多三轮：思考参数与 Prompt Caching 各自独立降级，互不干扰。
              for attempt in range(3):
                await ModelClient._before_request(history)
                async with client.stream(
                    'POST',
                    url,
                    json=body,
                    headers=headers,
                    timeout=ModelClient._build_stream_timeout(),
                ) as resp:
                    if resp.status_code != 200:
                        error_body = await resp.aread()
                        error_text = redact_sensitive_text(error_body.decode(errors='replace'))
                        if (
                            attempt < 2
                            and ModelClient._is_thinking_rejection(error_text)
                            and ModelClient._strip_thinking_params(body, thinking_params, prov_name, model)
                        ):
                            if max_tokens is not None:
                                body["max_tokens"] = max_tokens
                            continue
                        if (
                            attempt < 2
                            and is_prompt_cache_rejection(error_text, cache_state)
                            and ModelClient._strip_claude_prompt_cache(body, cache_state, prov_name, model)
                        ):
                            continue
                        yield ModelClient._record_http_error(
                            label="Claude", provider_format="claude", model=model,
                            status_code=resp.status_code, raw_error=error_text,
                            history=history, trace_id=trace_id, stream=True,
                        )
                        return
                    
                    async for payload in ModelClient._iter_sse_payloads(resp):
                        if payload == '[DONE]':
                            finished = True
                            break

                        data = ModelClient._parse_sse_json(payload, history, "Claude")
                        if data is None:
                            continue

                        if data.get("error"):
                            ModelClient._raise_conversation_request_error(history, data["error"])
                        if data.get('message') or data.get('delta', {}).get('stop_reason'):
                            last_response = data
                        native_tools.observe(data, 'claude', stream=True)
                        if observe_thinking(data, 'claude'):
                            yield ''
                        if data.get('type') == 'message_start':
                            message = data.get('message') or {}
                            record_token_usage(usage_sink, message.get('usage'))
                        record_token_usage(usage_sink, data.get('usage'))
                        if data.get('type') == 'message_delta':
                            reason = (data.get('delta') or {}).get('stop_reason')
                            ModelClient._check_compression_completion(history, reason)
                            finished = finished or reason is not None
                        if data.get('type') == 'message_stop':
                            finished = True

                        if data.get('type') == 'content_block_delta':
                            delta = data.get('delta') or {}
                            # thinking_delta 的文本在 delta.thinking 里，不是 delta.text。
                            # 思考内容不展示也不写入记忆，这里显式跳过，避免以后被"顺手"
                            # 改成读整个 delta 而把思考混进正文。
                            if delta.get('type') in {'thinking_delta', 'signature_delta'}:
                                continue
                            text = delta.get('text', '')
                            if text:
                                yielded_any_text = True
                                yield text
                # 流正常跑完，不要进入第二轮重试。
                break
            ModelClient._check_compression_stream_end(history, finished)
            if not yielded_any_text and not native_tools.has_calls():
                error = ModelClient._provider_response_error(last_response) if last_response is not None else 'Claude 未返回有效内容。'
                ModelClient._raise_conversation_request_error(history, error)
                yield error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Claude Stream Read Timeout: {e}")
            ModelClient._raise_conversation_request_error(history, "Claude 流式连接超时。")
            yield "📖 Claude 流式连接超时，线路可能在回复途中被打断了，请稍后再试试"
        except Exception as e:
            _, safe_err = ModelClient._record_provider_exception(
                e, log_prefix="Claude Stream Error",
                provider_format="claude", model=model,
                history=history, trace_id=trace_id, stream=True,
            )
            yield f"Claude 连接失败: {safe_err[:150]}"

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
