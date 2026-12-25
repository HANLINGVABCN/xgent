"""Google Gemini / Vertex 原生 API 协议适配 Mixin。

从 `xgent_app/sections/models.py` 拆出，由 `ModelClient` 继承并在运行时通过 `cls._ns`
动态解析共享 section 命名空间符号（兼容测试中的 monkeypatch 行为）。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from xgent_app import tool_calls as native_tools
from xgent_app.attachments import AttachmentContextError
from xgent_app.media_response import current_media
from xgent_app.media_response import reply as provider_reply
from xgent_app.media_response import separate as separate_media
from xgent_app.prompt_cache import build_gemini_stable_system_parts
from xgent_app.thinking_display import observe as observe_thinking


class GeminiProviderMixin:
    """Google Gemini / Vertex 原生接口请求构造、模型列表、流式与非流式调用实现。"""

    _GEMINI_SAFETY_SETTINGS = [
        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
    ]

    @classmethod
    def _build_gemini_request_body(
        cls,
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
            "contents": cls._build_gemini_contents(history),
            "generationConfig": generation_config,
            "safetySettings": [dict(item) for item in cls._GEMINI_SAFETY_SETTINGS],
        }
        if system_prompt:
            body["systemInstruction"] = {"parts": build_gemini_stable_system_parts(system_prompt)}
        thinking_params = cls._build_thinking_params('gemini', model, base_url, prov_name)
        cls._merge_thinking_params(body, thinking_params)
        cls._validate_conversation_request(body, history)
        return body, thinking_params

    @classmethod
    def _to_gemini_parts(cls, content: Any) -> List[Dict[str, Any]]:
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

    @classmethod
    def _build_gemini_contents(cls, history: list) -> List[Dict[str, Any]]:
        contents = []
        for msg in cls.clean_memories(history):
            role = 'model' if msg['role'] == 'assistant' else 'user'
            parts = cls._to_gemini_parts(msg['content'])
            if parts:
                if contents and contents[-1]['role'] == 'model' and role == 'model':
                    contents[-1]['parts'].extend(parts)
                else:
                    contents.append({"role": role, "parts": parts})
        return contents

    @classmethod
    def _extract_gemini_text_response(cls, data: Dict[str, Any]) -> Optional[str]:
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
            text = cls._model_content_to_text(part)
            if text:
                text_parts.append(text)

        full_text = '\n'.join(text_parts).strip()
        return provider_reply(full_text) or None

    @classmethod
    async def _complete_gemini(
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
        url = f"{base_url.rstrip('/')}/models/{model}:generateContent"
        headers = {**cls._ns['PROVIDER_HTTP_HEADERS'], "Accept": "application/json", "x-goog-api-key": api_key}
        try:
            async with cls._http_client_context() as client:
                body, thinking_params = cls._build_gemini_request_body(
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
                await cls._before_request(history)
                resp = await client.post(
                    url,
                    json=body,
                    headers=headers,
                    timeout=cls._build_stream_timeout(),
                )
                if resp.status_code != 200 and cls._is_thinking_rejection(resp.text or ''):
                    if cls._strip_thinking_params(body, thinking_params, prov_name, model):
                        await cls._before_request(history)
                        resp = await client.post(
                            url,
                            json=body,
                            headers=headers,
                            timeout=cls._build_stream_timeout(),
                        )

                if resp.status_code != 200:
                    return None, cls._record_http_error(
                        label="Gemini", provider_format="gemini", model=model,
                        status_code=resp.status_code, raw_error=resp.text or '',
                        history=history, trace_id=trace_id, stream=False,
                    )

                data = resp.json()
                if data.get("error"):
                    cls._raise_conversation_request_error(history, data["error"])
                record_token_usage(usage_sink, data.get('usageMetadata'))
                candidates = data.get('candidates', [])
                finish_reason = candidates[0].get('finishReason') if candidates else None
                cls._check_compression_completion(history, finish_reason)
                text = cls._extract_gemini_text_response(data)
                logger.info(
                    f"Gemini non-stream completed: model={model}, "
                    f"finishReason={finish_reason}, text_len={len(text or '')}, "
                    f"candidates={len(candidates)}, max_tokens_param={max_tokens}"
                )

                if text or native_tools.has_calls():
                    cls._trace_model_response(
                        provider_format="gemini", model=model,
                        response=text, usage_sink=usage_sink, trace_id=trace_id,
                    )
                    return text, None

                logger.warning(
                    f"Gemini non-stream returned no text; finishReason={finish_reason}, keys={list(data.keys())[:5]}"
                )
                error = cls._provider_response_error(data)
                cls._raise_conversation_request_error(history, error)
                return None, error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Gemini Non-Stream Read Timeout: {e}")
            cls._raise_conversation_request_error(history, "网络超时了，用户稍后再试试")
            return None, "网络超时了，用户稍后再试试"
        except Exception as e:
            formatted, _ = cls._record_provider_exception(
                e, log_prefix="Gemini Non-Stream Error",
                provider_format="gemini", model=model,
                history=history, trace_id=trace_id, stream=False,
            )
            return None, formatted

    @classmethod
    def _format_gemini_models_error(cls, status_code: int, response_text: str) -> str:
        """把 Gemini models.list 错误转换为不泄露 Key 的可操作提示。"""
        redact_sensitive_text = cls._ns['redact_sensitive_text']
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

        from .error_reporting import summarize_http_error_body
        detail = message or summarize_http_error_body(redacted, max_chars=600) or '响应正文为空'
        suffix = f" / {reason}" if reason else ''
        return f"Gemini 模型列表请求失败（HTTP {status_code}{suffix}）：{detail}"

    @classmethod
    async def _fetch_gemini_models(cls, api_key: str, base_url: str) -> list:
        """获取 Google 原生 Gemini 模型列表，并处理分页及真实鉴权错误。"""
        provider_headers = cls._ns['PROVIDER_HTTP_HEADERS']
        logger = cls._ns['logger']
        clean_url = (base_url or "").rstrip('/')
        if 'generativelanguage.googleapis.com' in clean_url:
            if not clean_url.endswith('/v1beta') and not clean_url.endswith('/v1') and '/openai' not in clean_url:
                clean_url = f"{clean_url}/v1beta"
        url = f"{clean_url}/models"
        headers = {**provider_headers, "Accept": "application/json", "x-goog-api-key": api_key}
        models: List[str] = []
        page_token: Optional[str] = None
        seen_tokens: set = set()

        async with cls._http_client_context() as client:
            for _ in range(20):
                params: Dict[str, Any] = {"pageSize": 1000}
                if page_token:
                    params["pageToken"] = page_token
                resp = await client.get(url, headers=headers, params=params, timeout=15.0)
                if resp.status_code != 200:
                    # 尝试带 ?key= 查询参数
                    resp = await client.get(
                        url,
                        headers={**provider_headers, "Accept": "application/json"},
                        params={**params, "key": api_key},
                        timeout=15.0,
                    )
                if resp.status_code != 200:
                    error = cls._format_gemini_models_error(resp.status_code, resp.text or '')
                    logger.error(error)
                    raise RuntimeError(error)

                data = resp.json()
                raw_models = data.get('models', []) if isinstance(data, dict) else []
                await cls._remember_model_limits(base_url, raw_models)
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

    @classmethod
    async def _stream_gemini(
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
        """Google 原生 Gemini 流式回复（Gemini / Vertex 通用）"""
        import httpx

        write_model_trace = cls._ns['write_model_trace']
        redact_sensitive_text = cls._ns['redact_sensitive_text']
        record_token_usage = cls._ns['record_token_usage']
        logger = cls._ns['logger']
        url = f"{base_url.rstrip('/')}/models/{model}:streamGenerateContent?alt=sse"
        headers = {**cls._ns['PROVIDER_HTTP_HEADERS'], "Accept": "text/event-stream", "x-goog-api-key": api_key}
        body, thinking_params = cls._build_gemini_request_body(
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
            async with cls._http_client_context() as client:
                # 最多两轮：第一轮带思考参数，被拒时去掉参数重开一次流。
                for attempt in range(2):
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
                                attempt == 0
                                and cls._is_thinking_rejection(error_text)
                                and cls._strip_thinking_params(body, thinking_params, prov_name, model)
                            ):
                                continue
                            yield cls._record_http_error(
                                label="Gemini", provider_format="gemini", model=model,
                                status_code=resp.status_code, raw_error=error_text,
                                history=history, trace_id=trace_id, stream=True,
                            )
                            return

                        async for payload in cls._iter_sse_payloads(resp):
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

                            data = cls._parse_sse_json(payload, history, "Gemini")
                            if data is None:
                                continue

                            if data.get("error"):
                                cls._raise_conversation_request_error(history, data["error"])
                            if data.get('candidates') or data.get('promptFeedback'):
                                last_response = data
                            native_tools.observe(data, 'gemini', stream=True)
                            thought_event = observe_thinking(data, 'gemini')
                            if thought_event:
                                yield ''
                            record_token_usage(usage_sink, data.get('usageMetadata'))

                            data = separate_media(data, 'gemini')
                            if current_media.get() and current_media.get().parts:
                                yield ''
                            candidates = data.get('candidates', [])
                            if candidates:
                                reason = candidates[0].get('finishReason')
                                cls._check_compression_completion(history, reason)
                                finished = finished or reason is not None
                                parts = candidates[0].get('content', {}).get('parts', [])
                                yielded_any_text = False
                                for part in parts:
                                    if isinstance(part, dict) and part.get('thought') is True:
                                        continue
                                    text = cls._model_content_to_text(part)
                                    if text:
                                        yielded_any_text = True
                                        text_event_count += 1
                                        if isinstance(part, dict) and cls._media_part_to_data_url(part):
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
            cls._check_compression_stream_end(history, finished)
            if not text_event_count and not native_tools.has_calls() and not (current_media.get() and current_media.get().parts):
                error = cls._provider_response_error(last_response) if last_response is not None else 'Gemini 未返回有效内容。'
                cls._raise_conversation_request_error(history, error)
                yield error
        except AttachmentContextError:
            raise
        except httpx.ReadTimeout as e:
            logger.error(f"Gemini Stream Read Timeout: {e}")
            cls._raise_conversation_request_error(history, "Gemini 流式连接超时。")
            yield "📖 Gemini 流式连接超时，像是线路在回复途中被中断了，请稍后再试试"
        except Exception as e:
            _, safe_err = cls._record_provider_exception(
                e, log_prefix="Gemini Stream Error",
                provider_format="gemini", model=model,
                history=history, trace_id=trace_id, stream=True,
            )
            yield f"Gemini 连接失败: {safe_err[:150]}"
