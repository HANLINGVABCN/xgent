"""OpenAI 兼容 HTTP (`/chat/completions` 与多端点 `/models` 探测) 协议适配 Mixin。

从 `xgent_app/sections/models.py` 拆出，由 `ModelClient` 继承并在运行时通过 `cls._ns`
动态解析共享 section 命名空间符号（兼容测试中的 monkeypatch 行为）。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from xgent_app import tool_calls as native_tools
from xgent_app.attachments import AttachmentContextError
from xgent_app.media_response import reply as provider_reply
from xgent_app.media_response import separate as separate_media
from xgent_app.thinking_display import observe as observe_thinking


class OpenAICompatibleHttpMixin:
    """OpenAI 兼容 HTTP 文本/媒体提取、模型探测、流式与非流式调用实现。"""

    @classmethod
    def _openai_compatible_headers(cls, api_key: str, accept: str = "application/json") -> Dict[str, str]:
        return {
            **cls._ns['PROVIDER_HTTP_HEADERS'],
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": accept,
        }

    @classmethod
    def _build_openai_messages(cls, system_prompt: str, history: list) -> List[Dict[str, Any]]:
        messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
        for msg in cls.clean_memories(history):
            messages.append({
                "role": msg['role'],
                "content": cls._to_openai_content(msg['content'])
            })
        return messages

    @classmethod
    def _openai_message_media_data_urls(cls, message: Any) -> List[str]:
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
            data_url = cls._media_part_to_data_url(part)
            if not data_url:
                # OpenAI Images API 惯例：b64_json 裸数据不带 mime，按 png。
                b64 = part.get('b64_json')
                if isinstance(b64, str) and b64:
                    data_url = f"data:image/png;base64,{b64}"
            if data_url and data_url not in urls:
                urls.append(data_url)
        return urls

    @classmethod
    def _extract_openai_compatible_text(cls, data: Dict[str, Any], *, stream: bool = False) -> str:
        contains_inline_generated_media = cls._ns['contains_inline_generated_media']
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
                text = cls._model_content_to_text(value)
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
                for data_url in cls._openai_message_media_data_urls(entry):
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

    @classmethod
    def _openai_sdk_message_text(cls, message: Any, *, stream: bool = False) -> str:
        _value_from_obj = cls._ns['_value_from_obj']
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
        return cls._extract_openai_compatible_text(
            {"choices": [{"message": dumped}]}, stream=stream,
        )

    @classmethod
    def _extract_openai_compatible_sse_text(
        cls,
        text: str,
        usage_sink: Optional[List[Dict[str, int]]] = None,
        history: Optional[list] = None,
    ) -> str:
        record_token_usage = cls._ns['record_token_usage']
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
                cls._raise_conversation_request_error(history, data["error"])
            record_token_usage(usage_sink, data.get("usage"))
            for choice in data.get('choices') or []:
                reason = choice.get('finish_reason')
                cls._check_compression_completion(history, reason)
                finished = finished or reason is not None
            chunk_text = cls._extract_openai_compatible_text(data, stream=True)
            if chunk_text:
                texts.append(chunk_text)
        if getattr(history, 'require_complete', False) and not finished:
            raise AttachmentContextError('压缩响应中途结束，原文归档保留，可手动重试。')
        native_tools.note_finish(finished=finished)
        return provider_reply("".join(texts))

    @classmethod
    async def _fetch_openai_compatible_models(cls, api_key: str, base_url: str) -> Tuple[list, Optional[str]]:
        import httpx

        redact_sensitive_text = cls._ns['redact_sensitive_text']
        format_provider_exception = cls._ns['format_provider_exception']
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
        headers = cls._openai_compatible_headers(api_key)

        async with cls._http_client_context() as client:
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
                            await cls._remember_model_limits(base_url, items)
                            return final_models, None
                    elif resp.status_code in {401, 403}:
                        from .error_reporting import summarize_http_error_body
                        err_text = summarize_http_error_body(redact_sensitive_text(resp.text or ""), max_chars=400)
                        last_error = f"HTTP {resp.status_code} 鉴权失败：{err_text or 'API Key 无效或未授权'}"
                        break
                    elif resp.status_code != 404:
                        from .error_reporting import summarize_http_error_body
                        err_text = summarize_http_error_body(redact_sensitive_text(resp.text or ""), max_chars=400)
                        last_error = f"HTTP {resp.status_code}：{err_text}"
                except httpx.TimeoutException:
                    last_error = "请求超时，未能从提供商接口获取模型列表"
                except Exception as e:
                    last_error = format_provider_exception(e)

        if last_error:
            return [], last_error
        return [], "未在提供商接口端点发现模型列表服务 (HTTP 404)。您可以点击『➕ 手写』直接手动添加模型名称。"

    @classmethod
    def _apply_openai_chat_params(cls, body: Dict[str, Any], model: str, max_tokens: Optional[int]) -> None:
        """按模型家族设置 temperature 与 max_tokens / max_completion_tokens。"""
        if cls._responses_model_disallows_temperature(model):
            if max_tokens is not None:
                body["max_completion_tokens"] = max_tokens
        else:
            body["temperature"] = 0.7
            if max_tokens is not None:
                body["max_tokens"] = max_tokens

    @classmethod
    def _retry_adjust_openai_chat_body(
        cls,
        body: Dict[str, Any],
        thinking_params: Dict[str, Any],
        error_text: str,
        prov_name: str,
        model: str,
    ) -> bool:
        """针对 Chat Completions 上游 4xx 自动转换 max_tokens/max_completion_tokens、剔除 temperature 或思考参数。"""
        logger = cls._ns['logger']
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
        if cls._is_thinking_rejection(lowered):
            if cls._strip_thinking_params(body, thinking_params, prov_name, model):
                return True
        if "prompt_cache_key" in body and ("prompt_cache_key" in lowered or ("unknown" in lowered and "cache" in lowered)):
            body.pop("prompt_cache_key", None)
            if prov_name and hasattr(cls, "_openai_cache_key_unsupported"):
                cls._openai_cache_key_unsupported.add(cls._thinking_reject_key(prov_name, model))
            logger.info(f"Provider {prov_name or '?'} / {model} 不支持 prompt_cache_key，已移除重试并记住该组合")
            return True
        return False

    @classmethod
    async def _complete_openai_compatible_http(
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
        url = f"{base_url.rstrip('/')}/chat/completions"
        body: Dict[str, Any] = {
            "model": model,
            "messages": cls._build_openai_messages(system_prompt, history),
            "stream": False,
        }
        cls._apply_openai_chat_params(body, model, max_tokens)
        if hasattr(cls, "_maybe_apply_openai_prompt_cache"):
            cls._maybe_apply_openai_prompt_cache(body, prov_name, model, system_prompt)
        thinking_params = cls._build_thinking_params(
            'openai_compatible', model, base_url, prov_name
        )
        cls._merge_thinking_params(body, thinking_params)

        cls._validate_conversation_request(body, history)
        write_model_trace("model_request", {
            "trace_id": trace_id,
            "provider": prov_name,
            "provider_format": "openai_compatible_http",
            "model": model,
            "stream": False,
            "request": body,
        })

        try:
            async with cls._http_client_context() as client:
                resp = None
                for attempt in range(4):
                    await cls._before_request(history)
                    resp = await client.post(
                        url,
                        json=body,
                        headers=cls._openai_compatible_headers(api_key),
                        timeout=cls._build_stream_timeout(),
                    )
                    if resp.status_code >= 400 and attempt < 3:
                        if cls._retry_adjust_openai_chat_body(
                            body, thinking_params, resp.text or '', prov_name, model
                        ):
                            continue
                    break
            if resp.status_code >= 400:
                return None, cls._record_http_error(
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
                text = cls._extract_openai_compatible_sse_text(raw_text, usage_sink, history)
                if text or native_tools.has_calls():
                    cls._trace_model_response(
                        provider_format="openai_compatible_http",
                        model=model, response=text, usage_sink=usage_sink,
                        trace_id=trace_id, prov_name=prov_name,
                    )
                    return text, None
                error = raw_text[:2000] or "对方暂时没反应，用户稍后再试试？"
                cls._raise_conversation_request_error(history, error)
                return None, error

            data = resp.json()
            if data.get("error"):
                cls._raise_conversation_request_error(history, data["error"])
            record_token_usage(usage_sink, data.get("usage"))
            for choice in data.get('choices') or []:
                cls._check_compression_completion(history, choice.get('finish_reason'))
            text = cls._extract_openai_compatible_text(data)
            if text or native_tools.has_calls():
                cls._trace_model_response(
                    provider_format="openai_compatible_http",
                    model=model, response=text, usage_sink=usage_sink,
                    trace_id=trace_id, prov_name=prov_name,
                )
                return text, None
            error = cls._provider_response_error(data)
            cls._raise_conversation_request_error(history, error)
            return None, error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout:
            cls._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            return None, "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = cls._record_provider_exception(
                e, log_prefix="OpenAI compatible Non-Stream Error",
                provider_format="openai_compatible_http", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=False, log_error=False,
            )
            return None, formatted

    @classmethod
    async def _stream_openai_compatible_http(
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
        import httpx

        write_model_trace = cls._ns['write_model_trace']
        redact_sensitive_text = cls._ns['redact_sensitive_text']
        record_token_usage = cls._ns['record_token_usage']
        url = f"{base_url.rstrip('/')}/chat/completions"
        body: Dict[str, Any] = {
            "model": model,
            "messages": cls._build_openai_messages(system_prompt, history),
            "stream": True,
        }
        cls._apply_openai_chat_params(body, model, max_tokens)
        if hasattr(cls, "_maybe_apply_openai_prompt_cache"):
            cls._maybe_apply_openai_prompt_cache(body, prov_name, model, system_prompt)
        thinking_params = cls._build_thinking_params(
            'openai_compatible', model, base_url, prov_name
        )
        cls._merge_thinking_params(body, thinking_params)

        cls._validate_conversation_request(body, history)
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
            async with cls._http_client_context() as client:
                # 最多 4 轮：按需依次兼容 max_completion_tokens / temperature / 思考参数拒绝。
                for attempt in range(4):
                    await cls._before_request(history)
                    async with client.stream(
                        "POST",
                        url,
                        json=body,
                        headers=cls._openai_compatible_headers(api_key, "text/event-stream"),
                        timeout=cls._build_stream_timeout(),
                    ) as resp:
                        if resp.status_code >= 400:
                            error_body = await resp.aread()
                            error_text = redact_sensitive_text(error_body.decode(errors='replace'))
                            if attempt < 3 and cls._retry_adjust_openai_chat_body(
                                body, thinking_params, error_text, prov_name, model
                            ):
                                continue
                            yield cls._record_http_error(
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

                        async for payload in cls._iter_sse_payloads(resp):
                            if payload == '[DONE]':
                                finished = True
                                break
                            data = cls._parse_sse_json(payload, history, "OpenAI compatible")
                            if data is None:
                                continue
                            if data.get("error"):
                                cls._raise_conversation_request_error(history, data["error"])
                            if data.get('choices'):
                                last_response = data
                            record_token_usage(usage_sink, data.get("usage"))
                            for choice in (data.get('choices') or [])[:1]:
                                reason = choice.get('finish_reason')
                                cls._check_compression_completion(history, reason)
                                finished = finished or reason is not None
                            text = cls._extract_openai_compatible_text(data, stream=True)
                            if text:
                                yielded_any_text = True
                                yield text
                            elif any(
                                (c.get('delta') or {}).get('reasoning_content')
                                or (c.get('delta') or {}).get('reasoning')
                                or (c.get('delta') or {}).get('reasoning_details')
                                for c in data.get('choices', [])
                            ):
                                yield ''
                    # 流正常跑完，不要进入第二轮重试。
                    break

            cls._check_compression_stream_end(history, finished)
            if not yielded_any_text and not native_tools.has_calls():
                if last_response is not None:
                    error = cls._provider_response_error(last_response)
                    cls._raise_conversation_request_error(history, error)
                    yield error
                    return
                cls._raise_conversation_request_error(history, "模型未返回有效内容。")
                text, error = await cls._complete_openai_compatible_http(
                    api_key, base_url, model, system_prompt, history, max_tokens, usage_sink, trace_id, prov_name
                )
                if text:
                    yield text
                elif error:
                    cls._raise_conversation_request_error(history, error)
                    yield error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout:
            cls._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            yield "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = cls._record_provider_exception(
                e, log_prefix="OpenAI compatible Stream Error",
                provider_format="openai_compatible_http", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=True, log_error=False,
            )
            yield formatted
