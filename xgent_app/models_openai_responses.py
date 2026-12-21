"""OpenAI Responses API (`/v1/responses`) 协议适配 Mixin。

从 `xgent_app/sections/models.py` 拆出，由 `ModelClient` 继承并在运行时通过 `cls._ns`
动态解析共享 section 命名空间符号（兼容测试中的 monkeypatch 行为）。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from xgent_app import tool_calls as native_tools
from xgent_app.attachments import AttachmentContextError
from xgent_app.conversations import current_scope
from xgent_app.media_inputs import MediaInputError, native_binary_kind
from xgent_app.media_response import reply as provider_reply
from xgent_app.media_response import separate as separate_media
from xgent_app.thinking_display import observe as observe_thinking


class OpenAIResponsesMixin:
    """OpenAI Responses API 请求构造、SSE 解析、流式与非流式调用实现。"""

    @classmethod
    def _to_openai_responses_content(cls, content: Any, *, role: str = 'user') -> List[Dict[str, Any]]:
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
                    parts.append({"type": text_type, "text": cls._binary_unavailable_note(part)})
                    continue
                parts.append({
                    "type": "input_file",
                    "filename": part.get('filename', 'document.pdf'),
                    "file_data": f"data:application/pdf;base64,{part['data']}",
                })
        return parts

    @classmethod
    def _build_openai_responses_input(cls, history: list) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for msg in cls.clean_memories(history):
            role = 'developer' if msg['role'] == 'system' else msg['role']
            parts = cls._to_openai_responses_content(msg['content'], role=role)
            if parts:
                items.append({
                    "type": "message",
                    "role": role,
                    "content": parts,
                })
        return items

    @classmethod
    def _openai_responses_url(cls, base_url: str) -> str:
        clean = (base_url or '').rstrip('/')
        if clean.endswith('/responses'):
            return clean
        return f"{clean}/responses"

    @classmethod
    def _responses_model_disallows_temperature(cls, model: str) -> bool:
        tail = str(model or '').strip().lower().rsplit('/', 1)[-1]
        return bool(re.match(r'^(?:o[134](?:$|[-.])|gpt-5(?:$|[-.])|codex(?:$|[-.]))', tail))

    @classmethod
    def _responses_cache_key(cls, prov_name: str, model: str) -> Optional[str]:
        if prov_name and cls._thinking_reject_key(prov_name, model) in cls._responses_cache_key_unsupported:
            return None
        scope = current_scope(required=False)
        if scope is None or not scope.conversation_id:
            return None
        digest = hashlib.sha256(f"{prov_name}\x00{model}\x00{scope.conversation_id}".encode("utf-8")).hexdigest()[:24]
        return f"xgent-{digest}"

    @classmethod
    def _build_openai_responses_body(
        cls,
        model: str,
        system_prompt: str,
        history: list,
        max_tokens: Optional[int],
        base_url: str,
        prov_name: str,
        *,
        stream: bool,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        body: Dict[str, Any] = {
            "model": model,
            "input": cls._build_openai_responses_input(history),
            "stream": stream,
        }
        if system_prompt:
            body["instructions"] = system_prompt
        if max_tokens is not None:
            body["max_output_tokens"] = max_tokens
        cache_key = cls._responses_cache_key(prov_name, model)
        if cache_key:
            body["prompt_cache_key"] = cache_key
        thinking_params = cls._build_thinking_params(
            'openai_responses', model, base_url, prov_name
        )
        cls._merge_thinking_params(body, thinking_params)
        if not thinking_params and not cls._responses_model_disallows_temperature(model):
            body["temperature"] = 0.7
        cls._validate_conversation_request(body, history)
        return body, thinking_params

    @classmethod
    def _retry_adjust_openai_responses_body(
        cls,
        body: Dict[str, Any],
        thinking_params: Dict[str, Any],
        error_text: str,
        prov_name: str,
        model: str,
    ) -> bool:
        logger = cls._ns['logger']
        lowered = str(error_text or '').lower()
        if 'prompt_cache_key' in body and 'prompt_cache_key' in lowered:
            body.pop('prompt_cache_key', None)
            if prov_name:
                cls._responses_cache_key_unsupported.add(
                    cls._thinking_reject_key(prov_name, model)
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
        if cls._is_thinking_rejection(lowered):
            if cls._strip_thinking_params(body, thinking_params, prov_name, model):
                return True
        if 'temperature' in body and 'temperature' in lowered:
            body.pop('temperature', None)
            logger.info(f"Provider {prov_name or '?'} / {model} 不支持 temperature 参数，已移除重试")
            return True
        return False

    @classmethod
    def _extract_openai_responses_text(cls, data: Dict[str, Any], *, observe_hooks: bool = True) -> str:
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

    @classmethod
    def _extract_openai_responses_sse_text(
        cls,
        raw_text: str,
        usage_sink: Optional[List[Dict[str, int]]] = None,
        history: Optional[list] = None,
    ) -> str:
        record_token_usage = cls._ns['record_token_usage']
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
            data = cls._parse_sse_json(payload, history, 'OpenAI Responses')
            if data is None:
                continue
            if data.get('type') == 'error' or data.get('error'):
                cls._raise_conversation_request_error(history, data.get('error') or data)
            if data.get('type') == 'response.failed':
                err = (data.get('response') or {}).get('error') or '模型响应失败'
                cls._raise_conversation_request_error(history, err)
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
                cls._check_compression_completion(history, 'stop')
                finished = True
            elif event_type == 'response.incomplete':
                reason = (resp_obj.get('incomplete_details') or {}).get('reason') or 'incomplete'
                cls._check_compression_completion(history, reason)
                finished = True
        if not texts and isinstance(completed_resp, dict):
            fallback_text = cls._extract_openai_responses_text(completed_resp, observe_hooks=False)
            if fallback_text:
                texts.append(str(fallback_text))
        if getattr(history, 'require_complete', False) and not finished:
            raise AttachmentContextError('压缩响应中途结束，原文归档保留，可手动重试。')
        native_tools.note_finish(finished=finished)
        return provider_reply(''.join(texts))

    @classmethod
    async def _complete_openai_responses(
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
        url = cls._openai_responses_url(base_url)
        body, thinking_params = cls._build_openai_responses_body(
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
                        if cls._retry_adjust_openai_responses_body(
                            body, thinking_params, resp.text or '', prov_name, model
                        ):
                            continue
                    break

            if resp.status_code >= 400:
                return None, cls._record_http_error(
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
                text = cls._extract_openai_responses_sse_text(raw_text, usage_sink, history)
                if text or native_tools.has_calls():
                    cls._trace_model_response(
                        provider_format="openai_responses",
                        model=model, response=text, usage_sink=usage_sink,
                        trace_id=trace_id, prov_name=prov_name,
                    )
                    return text, None
                error = raw_text[:2000] or "对方暂时没反应，用户稍后再试试？"
                cls._raise_conversation_request_error(history, error)
                return None, error

            data = resp.json()
            if data.get('error'):
                cls._raise_conversation_request_error(history, data['error'])
            if str(data.get('status') or '').lower() == 'failed':
                err = data.get('error') or '模型响应失败'
                cls._raise_conversation_request_error(history, err)
            record_token_usage(usage_sink, data.get('usage'))
            status = str(data.get('status') or '').lower()
            if status == 'incomplete':
                reason = (data.get('incomplete_details') or {}).get('reason') or 'incomplete'
                cls._check_compression_completion(history, reason)
            elif status == 'completed':
                cls._check_compression_completion(history, 'stop')
            text = cls._extract_openai_responses_text(data)
            if text or native_tools.has_calls():
                cls._trace_model_response(
                    provider_format="openai_responses",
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
                e, log_prefix="OpenAI Responses Non-Stream Error",
                provider_format="openai_responses", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=False, log_error=False,
            )
            return None, formatted

    @classmethod
    async def _stream_openai_responses(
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
        url = cls._openai_responses_url(base_url)
        body, thinking_params = cls._build_openai_responses_body(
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
            async with cls._http_client_context() as client:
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
                            if attempt < 3 and cls._retry_adjust_openai_responses_body(
                                body, thinking_params, error_text, prov_name, model
                            ):
                                continue
                            yield cls._record_http_error(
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

                        async for payload in cls._iter_sse_payloads(resp):
                            if payload == '[DONE]':
                                finished = True
                                break
                            data = cls._parse_sse_json(payload, history, "OpenAI Responses")
                            if data is None:
                                continue
                            event_type = data.get('type')
                            if event_type == 'error' or data.get('error'):
                                err = data.get('error') or data
                                cls._raise_conversation_request_error(history, err)
                                yield f"API错误: {cls._provider_response_error({'error': err})}"
                                return
                            if event_type == 'response.failed':
                                err = (data.get('response') or {}).get('error') or '模型响应失败'
                                cls._raise_conversation_request_error(history, err)
                                yield f"API错误: {cls._provider_response_error({'error': err})}"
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
                                cls._check_compression_completion(history, 'stop')
                                finished = True
                                if not yielded_any_text and not native_tools.has_calls() and resp_obj:
                                    fallback_text = cls._extract_openai_responses_text(resp_obj, observe_hooks=False)
                                    if fallback_text:
                                        yielded_any_text = True
                                        yield str(fallback_text)
                            elif event_type == 'response.incomplete':
                                reason = ((resp_obj or {}).get('incomplete_details') or {}).get('reason') or 'incomplete'
                                cls._check_compression_completion(history, reason)
                                finished = True
                    break

            cls._check_compression_stream_end(history, finished)
            if not yielded_any_text and not native_tools.has_calls():
                if last_response is not None:
                    fallback_text = cls._extract_openai_responses_text(last_response, observe_hooks=False)
                    if fallback_text:
                        yield str(fallback_text)
                        return
                    error = cls._provider_response_error(last_response)
                    cls._raise_conversation_request_error(history, error)
                    yield error
                    return
                cls._raise_conversation_request_error(history, "模型未返回有效内容。")
                text, error = await cls._complete_openai_responses(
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
                e, log_prefix="OpenAI Responses Stream Error",
                provider_format="openai_responses", model=model,
                history=history, trace_id=trace_id, prov_name=prov_name,
                stream=True, log_error=False,
            )
            yield formatted
