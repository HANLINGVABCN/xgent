"""Claude (Anthropic Messages API) 协议适配 Mixin。

从 `xgent_app/sections/models.py` 拆出，由 `ModelClient` 继承并在运行时通过 `cls._ns`
动态解析共享 section 命名空间符号（兼容测试中的 monkeypatch 行为）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from xgent_app import tool_calls as native_tools
from xgent_app.attachments import AttachmentContextError
from xgent_app.media_inputs import MediaInputError, native_binary_kind
from xgent_app.prompt_cache import (
    apply_claude_prompt_cache,
    is_prompt_cache_rejection,
    strip_claude_prompt_cache,
)
from xgent_app.thinking_display import observe as observe_thinking


class ClaudeProviderMixin:
    """Anthropic Claude Messages API 请求构造、缓存降级、模型列表、流式与非流式调用实现。"""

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

    @classmethod
    def _build_claude_request_body(
        cls,
        *,
        system_prompt: str,
        history: list,
        model: str,
        base_url: str,
        prov_name: str,
        max_tokens: Optional[int],
        stream: bool,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        default_max = cls._ns['CLAUDE_DEFAULT_MAX_TOKENS']
        thinking_headroom = cls._ns['CLAUDE_THINKING_ANSWER_HEADROOM']
        body: Dict[str, Any] = {
            "model": model,
            "messages": cls._build_claude_messages(history),
            "max_tokens": max_tokens if max_tokens is not None else default_max,
        }
        if stream:
            body["stream"] = True
            if system_prompt:
                body["system"] = system_prompt
        else:
            body["system"] = system_prompt
        thinking_params = cls._build_thinking_params('claude', model, base_url, prov_name)
        if thinking_params and max_tokens is not None:
            budget = thinking_params["thinking"]["budget_tokens"]
            thinking_params["max_tokens"] = max(max_tokens, budget + thinking_headroom)
        cls._merge_thinking_params(body, thinking_params)
        cache_state: Dict[str, Any] = {}

        def _prepare_claude_body(req_body: Dict[str, Any]) -> None:
            if cls._should_apply_claude_prompt_cache(prov_name, model):
                cache_state.update(apply_claude_prompt_cache(req_body))

        cls._validate_conversation_request(body, history, prepare_body=_prepare_claude_body)
        return body, thinking_params, cache_state

    @classmethod
    def _to_claude_content(cls, content: Any) -> Any:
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
                    claude_parts.append({"type": "text", "text": cls._binary_unavailable_note(part)})
                    continue
                claude_parts.append({
                    "type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": part['data']},
                    "title": part.get('filename', 'document.pdf'),
                })

        return claude_parts

    @classmethod
    def _build_claude_messages(cls, history: list) -> List[Dict[str, Any]]:
        messages = []
        for msg in cls.clean_memories(history):
            # Claude 消息仅支持 user/assistant；系统旁白（[系统操作] 前缀）降级为 user 保留内容
            role = 'user' if msg['role'] == 'system' else msg['role']
            content = cls._to_claude_content(msg['content'])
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

    @classmethod
    def _extract_claude_text_response(cls, data: Dict[str, Any]) -> Optional[str]:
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

    @classmethod
    def _should_apply_claude_prompt_cache(cls, prov_name: str, model: str) -> bool:
        normalize_bool = cls._ns['normalize_bool']
        UserDataManager = cls._ns['UserDataManager']
        if not normalize_bool(UserDataManager.get('claude_prompt_caching', True), True):
            return False
        if prov_name and cls._thinking_reject_key(prov_name, model) in cls._prompt_cache_unsupported:
            return False
        return True

    @classmethod
    def _strip_claude_prompt_cache(
        cls,
        body: Dict[str, Any],
        cache_state: Dict[str, Any],
        prov_name: str,
        model: str,
    ) -> bool:
        logger = cls._ns['logger']
        if not strip_claude_prompt_cache(body, cache_state):
            return False
        if prov_name:
            cls._prompt_cache_unsupported.add(
                cls._thinking_reject_key(prov_name, model)
            )
        logger.info(
            f"Provider {prov_name or '?'} / {model} 不支持 Claude Prompt Caching，已降级重试并记住该组合"
        )
        return True

    @classmethod
    async def _complete_claude(
        cls,
        api_key: str,
        base_url: str,
        model: str,
        system_prompt: str,
        history: list,
        max_tokens: Optional[int] = None,
        usage_sink: Optional[List[Dict[str, int]]] = None,
        trace_id: Optional[str] = None,
        prov_name: str = "",
    ) -> Tuple[Optional[str], Optional[str]]:
        import httpx

        write_model_trace = cls._ns['write_model_trace']
        record_token_usage = cls._ns['record_token_usage']
        logger = cls._ns['logger']
        url = f"{base_url.rstrip('/')}/messages"
        headers = {
            **cls._ns['PROVIDER_HTTP_HEADERS'],
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "application/json"
        }
        try:
            async with cls._http_client_context() as client:
                body, thinking_params, cache_state = cls._build_claude_request_body(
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
                    await cls._before_request(history)
                    resp = await client.post(
                        url,
                        json=body,
                        headers=headers,
                        timeout=cls._build_stream_timeout(),
                    )
                    if resp.status_code == 200 or attempt >= 2:
                        break
                    raw_err = resp.text or ''
                    if (
                        cls._is_thinking_rejection(raw_err)
                        and cls._strip_thinking_params(body, thinking_params, prov_name, model)
                    ):
                        if max_tokens is not None:
                            body["max_tokens"] = max_tokens
                        continue
                    if (
                        is_prompt_cache_rejection(raw_err, cache_state)
                        and cls._strip_claude_prompt_cache(body, cache_state, prov_name, model)
                    ):
                        continue
                    break

                if resp.status_code != 200:
                    return None, cls._record_http_error(
                        label="Claude", provider_format="claude", model=model,
                        status_code=resp.status_code, raw_error=resp.text or '',
                        history=history, trace_id=trace_id, stream=False,
                    )

                data = resp.json()
                if data.get("error"):
                    cls._raise_conversation_request_error(history, data["error"])
                record_token_usage(usage_sink, data.get('usage'))
                stop_reason = data.get('stop_reason')
                cls._check_compression_completion(history, stop_reason)
                text = cls._extract_claude_text_response(data)
                logger.info(
                    f"Claude non-stream completed: model={model}, "
                    f"stop_reason={stop_reason}, text_len={len(text or '')}, "
                    f"max_tokens_param={max_tokens}"
                )

                if text or native_tools.has_calls():
                    cls._trace_model_response(
                        provider_format="claude", model=model,
                        response=text, usage_sink=usage_sink, trace_id=trace_id,
                    )
                    return text, None

                logger.warning(
                    f"Claude non-stream returned no text; stop_reason={stop_reason}, keys={list(data.keys())[:5]}"
                )
                error = cls._provider_response_error(data)
                cls._raise_conversation_request_error(history, error)
                return None, error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Claude Non-Stream Read Timeout: {e}")
            cls._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            return None, "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = cls._record_provider_exception(
                e, log_prefix="Claude Non-Stream Error",
                provider_format="claude", model=model,
                history=history, trace_id=trace_id, stream=False,
            )
            return None, formatted

    @classmethod
    async def _fetch_claude_models(cls, api_key: str = "", base_url: str = "") -> list:
        """优先调用 Anthropic /models 分页接口动态拉取模型，不兼容网关自动回退常用列表。"""
        redact_sensitive_text = cls._ns['redact_sensitive_text']
        logger = cls._ns['logger']
        model_list_timeout = cls._ns['MODEL_LIST_TIMEOUT_SECONDS']
        fallback = list(cls._CLAUDE_FALLBACK_MODELS)
        clean_url = (base_url or "").rstrip('/')
        if not api_key or not clean_url:
            return fallback

        if 'api.anthropic.com' in clean_url and not clean_url.endswith('/v1'):
            clean_url = f"{clean_url}/v1"
        url = f"{clean_url}/models"
        headers = {
            **cls._ns['PROVIDER_HTTP_HEADERS'],
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "accept": "application/json",
        }
        models: List[str] = []
        raw_items: List[Any] = []
        after_id: Optional[str] = None
        seen_cursors: set = set()

        try:
            async with cls._http_client_context() as client:
                for _ in range(10):
                    params: Dict[str, Any] = {"limit": 1000}
                    if after_id:
                        params["after_id"] = after_id
                    resp = await client.get(
                        url,
                        headers=headers,
                        params=params,
                        timeout=model_list_timeout,
                    )
                    if resp.status_code == 401:
                        body_text = resp.text or ''
                        lowered = body_text.lower()
                        if 'authentication_error' in lowered or 'invalid x-api-key' in lowered:
                            from .error_reporting import summarize_http_error_body
                            raise RuntimeError(
                                f"Claude 鉴权失败（HTTP 401）：{summarize_http_error_body(redact_sensitive_text(body_text), max_chars=600)}"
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
            await cls._remember_model_limits(base_url, raw_items)
        return list(dict.fromkeys(models))

    @classmethod
    async def _stream_claude(
        cls,
        api_key: str,
        base_url: str,
        model: str,
        system_prompt: str,
        history: list,
        max_tokens: Optional[int] = None,
        usage_sink: Optional[List[Dict[str, int]]] = None,
        trace_id: Optional[str] = None,
        prov_name: str = "",
    ):
        """Claude (Anthropic) 流式回复"""
        import httpx

        write_model_trace = cls._ns['write_model_trace']
        redact_sensitive_text = cls._ns['redact_sensitive_text']
        record_token_usage = cls._ns['record_token_usage']
        logger = cls._ns['logger']
        url = f"{base_url.rstrip('/')}/messages"
        headers = {
            **cls._ns['PROVIDER_HTTP_HEADERS'],
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        body, thinking_params, cache_state = cls._build_claude_request_body(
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
            async with cls._http_client_context() as client:
                # 最多三轮：思考参数与 Prompt Caching 各自独立降级，互不干扰。
                for attempt in range(3):
                    await cls._before_request(history)
                    async with client.stream(
                        'POST',
                        url,
                        json=body,
                        headers=headers,
                        timeout=cls._build_stream_timeout(),
                    ) as resp:
                        if resp.status_code != 200:
                            error_body = await resp.aread()
                            error_text = redact_sensitive_text(error_body.decode(errors='replace'))
                            if (
                                attempt < 2
                                and cls._is_thinking_rejection(error_text)
                                and cls._strip_thinking_params(body, thinking_params, prov_name, model)
                            ):
                                if max_tokens is not None:
                                    body["max_tokens"] = max_tokens
                                continue
                            if (
                                attempt < 2
                                and is_prompt_cache_rejection(error_text, cache_state)
                                and cls._strip_claude_prompt_cache(body, cache_state, prov_name, model)
                            ):
                                continue
                            yield cls._record_http_error(
                                label="Claude", provider_format="claude", model=model,
                                status_code=resp.status_code, raw_error=error_text,
                                history=history, trace_id=trace_id, stream=True,
                            )
                            return

                        async for payload in cls._iter_sse_payloads(resp):
                            if payload == '[DONE]':
                                finished = True
                                break

                            data = cls._parse_sse_json(payload, history, "Claude")
                            if data is None:
                                continue

                            if data.get("error"):
                                cls._raise_conversation_request_error(history, data["error"])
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
                                cls._check_compression_completion(history, reason)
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
            cls._check_compression_stream_end(history, finished)
            if not yielded_any_text and not native_tools.has_calls():
                error = cls._provider_response_error(last_response) if last_response is not None else 'Claude 未返回有效内容。'
                cls._raise_conversation_request_error(history, error)
                yield error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Claude Stream Read Timeout: {e}")
            cls._raise_conversation_request_error(history, "Claude 流式连接超时。")
            yield "📖 Claude 流式连接超时，线路可能在回复途中被打断了，请稍后再试试"
        except Exception as e:
            _, safe_err = cls._record_provider_exception(
                e, log_prefix="Claude Stream Error",
                provider_format="claude", model=model,
                history=history, trace_id=trace_id, stream=True,
            )
            yield f"Claude 连接失败: {safe_err[:150]}"
