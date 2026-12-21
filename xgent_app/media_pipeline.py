"""External media generation, inline media extraction, and delivery helpers."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import mimetypes
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from telegram.ext import ContextTypes

from xgent_app.agent_context import build_media_context_message_async
from xgent_app.attachments import AttachmentContextError, create_generated_image_references, inspect_payload
from xgent_app.generated_media import GeneratedMediaReply
from xgent_app.media_inputs import MediaInputError, load_media_files, parse_media_request, redact_media_data
from xgent_app.web_history import display_media_reference
from xgent_app.web_media import build_media_presentation, current_media_presentation, media_presentation_scope

EXTERNAL_MEDIA_SPEAKER = "外部媒体模块"
MEDIA_GENERATION_TIMEOUT = 180

DATA_MEDIA_MARKDOWN_RE = re.compile(
    r'!\[[^\]]*]\(\s*data:((?:image|video|audio)/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/_=-]+)\s*\)',
    re.IGNORECASE,
)
DATA_MEDIA_URL_RE = re.compile(
    r'data:((?:image|video|audio)/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/_=-]+)',
    re.IGNORECASE,
)
INLINE_MEDIA_PREFIXES = ('data:image/', 'data:video/', 'data:audio/')
_MEDIA_AUTOSAVE_NOTICE_RE = re.compile(r'【系统自动生成：本(?:图片|视频|音频|媒体).*?】')


def build_external_media_prompt(kind: str, prompt: str) -> str:
    return (
        f"你是{EXTERNAL_MEDIA_SPEAKER}，不是当前聊天助手本人。"
        f"你的任务是根据用户提示直接生成{kind}，可以附带简短中文说明。"
        "你和聊天模块使用同一套模型接口；如果模型原生支持媒体输出，请直接输出媒体。"
        "请通过接口原生图片字段返回媒体，不要手写图片编码或示例。"
        "不要只返回提示词，不要要求用户再调用其他工具。\n\n"
        f"请根据下面提示直接生成{kind}。\n\n{prompt}"
    )


async def generate_media_with_provider_impl(
    ns: Dict[str, Any],
    provider_name: str,
    provider_data: Dict[str, Any],
    model_name: str,
    prompt: str,
    kind: str = "图片",
    input_files: Any = None,
    *,
    stop_requested: Any = None,
    conversation_generation: Optional[int] = None,
) -> Dict[str, Any]:
    parts, input_metadata = [], []
    model_client = ns['ModelClient']
    try:
        api_format = provider_data.get('api_format', 'openai')
        base_url = str(provider_data.get('base_url', ''))
        limits = model_client.request_limits(provider_name, base_url, model_name)
        parts, input_metadata = await load_media_files(
            input_files or (), api_format, limits, stop_requested,
        )
        instruction = ns['build_external_media_prompt'](kind, prompt)
        history = ns['ConversationRequest']([{
            'role': 'user',
            'content': [*parts, {'type': 'text', 'text': instruction}] if parts else instruction,
        }], limits, "")
        history.explicit_media = True
        max_tokens = ns['reserved_output_tokens'](limits, None)

        async def require_active_media_request():
            if conversation_generation is not None:
                db = await ns['BotMemoryDB'].get_instance()
                if conversation_generation != await db.get_attachment_generation():
                    raise asyncio.CancelledError
            if stop_requested is not None and stop_requested():
                raise asyncio.CancelledError

        history.before_request = require_active_media_request
        await require_active_media_request()
        response, error = await asyncio.wait_for(
            model_client.think_and_reply(
                provider_name,
                ns['get_next_api_key'](provider_name, str(provider_data.get('api_key', ''))),
                base_url,
                model_name,
                "",
                history,
                max_tokens=max_tokens,
                api_format=api_format,
            ),
            timeout=ns['MEDIA_GENERATION_TIMEOUT'],
        )
    except asyncio.TimeoutError:
        return {
            'success': False,
            'error': f'{EXTERNAL_MEDIA_SPEAKER}执行超时 ({ns["MEDIA_GENERATION_TIMEOUT"]}秒)',
        }
    except (MediaInputError, AttachmentContextError, OSError, ValueError) as exc:
        return {
            'success': False,
            'error': redact_media_data(exc, parts),
        }

    if error:
        return {
            'success': False,
            'error': redact_media_data(error, parts),
            'text': redact_media_data(response, parts),
        }

    if not response:
        return {
            'success': False,
            'error': f'{EXTERNAL_MEDIA_SPEAKER}没有返回内容',
        }

    processed_text, artifacts = ns['extract_inline_generated_media'](response, append_notices=False)
    for artifact in artifacts:
        artifact['source'] = 'external_media_module'
        artifact['provider_name'] = provider_name
        artifact['model_name'] = model_name
        artifact['prompt'] = redact_media_data(prompt)

    result: Dict[str, Any] = {
        'success': bool(artifacts),
        'text': redact_media_data(processed_text, parts),
        'raw_response': response,
        'artifacts': artifacts,
        'input_files': input_metadata,
    }
    if artifacts:
        first_artifact = artifacts[0]
        result['file_path'] = first_artifact.get('path')
        result['mime_type'] = first_artifact.get('mime_type')
    else:
        result['error'] = f'{EXTERNAL_MEDIA_SPEAKER}没有返回可保存的{kind}内容'

    return result


async def run_default_media_generation_impl(
    ns: Dict[str, Any],
    prompt: str,
    input_files: Any = None,
    *,
    conversation_generation: Optional[int] = None,
) -> Dict[str, Any]:
    provider_name, provider_data = ns['get_model_target_provider']('media')
    model_name = ns['get_model_target_name']('media')

    if not provider_name or not provider_data or not model_name:
        return {
            'success': False,
            'error': '还没有设置默认媒体模型，请先到【默认模型】里选择媒体模型。',
        }

    if conversation_generation is None:
        db = await ns['BotMemoryDB'].get_instance()
        conversation_generation = await db.get_attachment_generation()
    result = await ns['generate_media_with_provider'](
        provider_name,
        provider_data,
        model_name,
        prompt,
        kind="媒体",
        input_files=input_files,
        stop_requested=ns['is_stop_requested'],
        conversation_generation=conversation_generation,
    )
    result['provider_name'] = provider_name
    result['model_name'] = model_name
    result['api_format'] = provider_data.get('api_format', 'openai')
    return result


async def run_media_protocol_impl(
    ns: Dict[str, Any], body: str, *, conversation_generation: Optional[int] = None,
) -> Dict[str, Any]:
    try:
        request = parse_media_request(body)
    except MediaInputError as exc:
        return {'success': False, 'error': redact_media_data(exc)}
    result = await ns['run_default_media_generation'](
        request.prompt,
        input_files=request.files,
        conversation_generation=conversation_generation,
    )
    result['prompt'] = redact_media_data(request.prompt)
    return result


async def send_generated_media_file_to_user(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    media_path: str,
    mime_type: str,
    caption: Optional[str],
):
    caption = fit_media_caption(caption)
    send_as_photo = (
        mime_type in {'image/png', 'image/jpeg', 'image/jpg'}
        and os.path.getsize(media_path) <= 10 * 1024 * 1024
    )
    with open(media_path, 'rb') as f:
        if send_as_photo:
            await context.bot.send_photo(chat_id=chat_id, photo=f, caption=caption)
        else:
            await context.bot.send_document(
                chat_id=chat_id,
                document=f,
                filename=os.path.basename(media_path),
                caption=caption,
            )


def contains_inline_generated_media(text: str) -> bool:
    lowered = (text or '').lower()
    return any(prefix in lowered for prefix in INLINE_MEDIA_PREFIXES)


def media_kind_from_mime(mime_type: str) -> str:
    if (mime_type or '').startswith('image/'):
        return "图片"
    if (mime_type or '').startswith('video/'):
        return "视频"
    if (mime_type or '').startswith('audio/'):
        return "音频"
    return "媒体"


def build_media_autosave_notice(kind: str, display_path: str) -> str:
    if kind == "图片":
        return (
            f"【系统自动生成：本图片已自动存入 {display_path}，"
            "原图自动进入当前未清空对话的每轮上下文，无需再次read】"
        )
    capability_hint = {
        "图片": "无识图能力时请勿read以免报错",
        "视频": "无识视频能力时请勿read以免报错",
        "音频": "无识音频能力时请勿read以免报错",
    }.get(kind, "无识别该媒体能力时请勿read以免报错")
    return f"【系统自动生成：本{kind}已自动存入 {display_path}，需要时请read以返回上下文，{capability_hint}】"


def build_media_autosave_notice_text_impl(
    ns: Dict[str, Any], artifacts: List[Dict[str, Any]], existing_text: str = "",
) -> str:
    to_display_path = ns['to_display_path']
    notices = [
        build_media_autosave_notice(
            str(artifact.get('kind') or media_kind_from_mime(str(artifact.get('mime_type') or ''))),
            to_display_path(str(artifact.get('path') or artifact.get('rel_path') or '')),
        )
        for artifact in artifacts
        if artifact.get('path') or artifact.get('rel_path')
    ]
    if existing_text:
        notices = [notice for notice in notices if notice not in existing_text]
    return "\n".join(notices)


def append_media_autosave_notices_impl(
    ns: Dict[str, Any], text: str, artifacts: List[Dict[str, Any]],
) -> str:
    suffix = ns['build_media_autosave_notice_text'](artifacts, text or '')
    if not suffix:
        return text
    base = (text or '').rstrip()
    return f"{base}\n\n{suffix}" if base else suffix


def build_generated_media_reply_text_impl(
    ns: Dict[str, Any], text: str, artifacts: List[Dict[str, Any]], fallback: str = "",
) -> str:
    base = (text or '').strip() or fallback
    return ns['append_media_autosave_notices'](base, artifacts)


def append_external_media_notices_to_response_impl(
    ns: Dict[str, Any], response: str, artifacts: Optional[List[Dict[str, Any]]] = None,
) -> str:
    if not artifacts:
        return response
    return ns['build_generated_media_reply_text'](response, artifacts)


def has_media_artifacts(artifacts: Optional[List[Dict[str, Any]]]) -> bool:
    return bool(artifacts)


def fit_media_caption(caption: Optional[str], limit: int = 1000) -> Optional[str]:
    if not caption:
        return caption
    text = caption.strip()
    if len(text) <= limit:
        return text

    notice_matches = list(re.finditer(r'【系统自动生成：本(?:图片|视频|音频|媒体).*?】', text))
    if notice_matches:
        notice = notice_matches[-1].group(0)
        if len(notice) + 8 < limit:
            head_limit = limit - len(notice) - 6
            return text[:head_limit].rstrip() + "\n...\n" + notice

    return text[:limit - 3].rstrip() + "..."


def extension_for_mime(mime_type: str) -> str:
    ext = mimetypes.guess_extension(mime_type or '')
    if ext == '.jpe':
        ext = '.jpg'
    return ext or '.bin'


def image_content_fingerprint(media_bytes: bytes, mime_type: str) -> str:
    if mime_type.startswith('image/'):
        try:
            from PIL import Image
            with Image.open(io.BytesIO(media_bytes)) as image:
                if image.width * image.height <= 16_000_000:
                    return 'pixels:' + hashlib.sha256(image.convert('RGBA').tobytes()).hexdigest()
        except Exception:
            pass
    return 'raw:' + hashlib.sha256(media_bytes).hexdigest()


def save_inline_generated_media_impl(
    ns: Dict[str, Any], mime_type: str, data_b64: str = "", *, decoded: Any = None,
) -> Dict[str, Any]:
    mime_type = mime_type.lower()
    compact_b64 = ''.join((data_b64 or '').split())
    padding = '=' * (-len(compact_b64) % 4)
    media_bytes = (
        decoded
        if decoded is not None
        else base64.b64decode(compact_b64 + padding, altchars=b'-_', validate=True)
    )
    if mime_type.startswith('image/'):
        mime_type = inspect_payload(
            media_bytes, "generated_image", mime_type, expected_image=True,
        )['mime_type']
    kind = media_kind_from_mime(mime_type)
    filename_prefix = {
        "图片": "assistant_image",
        "视频": "assistant_video",
        "音频": "assistant_audio",
    }.get(kind, "assistant_media")
    saved = ns['ArtifactManager'].save_generated_media(
        f"{filename_prefix}{extension_for_mime(mime_type)}",
        media_bytes,
        mime_type,
    )
    return {
        'kind': kind,
        'path': saved['abs_path'],
        'rel_path': saved['rel_path'],
        'mime_type': saved['mime_type'],
        'size': saved['size'],
        'source': 'chat_native_media',
    }


def extract_inline_generated_media_impl(
    ns: Dict[str, Any],
    response: Any,
    append_notices: bool = True,
    *,
    partial: bool = False,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Save inline data-url media and remove raw media payloads from the text reply."""
    save_inline = ns['_save_inline_generated_media']
    build_reply = ns['build_generated_media_reply_text']
    if getattr(response, 'media', None):
        artifacts, failures, seen = [], [], set()
        for part in response.media:
            try:
                data = part['data']
                decoded = base64.b64decode(data + '=' * (-len(data) % 4), altchars=b'-_', validate=True)
                fingerprint = image_content_fingerprint(decoded, part['mime_type'])
                if fingerprint in seen:
                    continue
                saved = save_inline(part['mime_type'], decoded=decoded)
                saved['source_field'] = part.get('source_field')
                artifacts.append(saved)
                seen.add(fingerprint)
            except OSError:
                failures.append('一份图片保存失败，请检查磁盘空间与写入权限。')
            except Exception:
                failures.append('一份图片数据无效，未保存该图片。')
        text = DATA_MEDIA_MARKDOWN_RE.sub('', str(response))
        text = DATA_MEDIA_URL_RE.sub('', text).strip()
        if failures:
            text = (text + '\n' + ('部分图片生成失败：' if artifacts else '图片生成失败：') + failures[0]).strip()
        return (build_reply(text, artifacts) if append_notices else text), artifacts
    if not response or not contains_inline_generated_media(response):
        return response, []

    artifacts = []
    seen_fingerprints: set = set()
    logger = ns['logger']

    def replace_match(match: re.Match) -> str:
        prefix = response[:match.start()]
        if prefix.count('```') % 2 or (prefix.rsplit('\n', 1)[-1].count('`') % 2):
            return '[图片编码示例]'
        mime_type = (match.group(1) or match.group(3)).lower()
        data_b64 = match.group(2) or match.group(4)
        try:
            compact_b64 = ''.join((data_b64 or '').split())
            padding = '=' * (-len(compact_b64) % 4)
            media_bytes = base64.b64decode(compact_b64 + padding, altchars=b'-_', validate=True)
            fingerprint = image_content_fingerprint(media_bytes, mime_type)
            if fingerprint in seen_fingerprints:
                return ""
            artifact = save_inline(mime_type, decoded=media_bytes)
            seen_fingerprints.add(fingerprint)
            artifacts.append(artifact)
            return ""
        except Exception as e:
            logger.error(f"保存模型内联媒体失败: {e}")
            if partial:
                return "[媒体未完整接收或无法解析，未作为成功生成的图片保留]"
            return "[一份图片数据无法解析，未保存该图片]"

    combined_pattern = re.compile(
        DATA_MEDIA_MARKDOWN_RE.pattern + "|" + DATA_MEDIA_URL_RE.pattern,
        re.IGNORECASE,
    )
    processed = combined_pattern.sub(replace_match, response)
    processed = re.sub(
        r'data:(?:image|video|audio)/[^\s)]*',
        "[媒体数据不完整，未保存]",
        processed,
        flags=re.IGNORECASE,
    )
    processed = re.sub(r'\n{3,}', '\n\n', processed).strip()
    if append_notices:
        processed = build_reply(processed, artifacts)
    return processed.strip(), artifacts


def media_caption_body(caption: Optional[str]) -> str:
    """从 caption 里剥掉所有存盘路径说明，只留正文（模型回复/状态信息）。"""
    if not caption:
        return ""
    body = _MEDIA_AUTOSAVE_NOTICE_RE.sub('', caption or '')
    return re.sub(r'\n{3,}', '\n\n', body).strip()


def artifact_caption_impl(ns: Dict[str, Any], body_text: str, artifact: Dict[str, Any], *, first: bool) -> str:
    """给单张图拼 caption：第一张带正文 + 自己路径，后续图只带自己路径。"""
    notice = (
        build_media_autosave_notice(
            str(artifact.get('kind') or media_kind_from_mime(str(artifact.get('mime_type') or ''))),
            ns['to_display_path'](str(artifact.get('path') or artifact.get('rel_path') or '')),
        )
        if (artifact.get('path') or artifact.get('rel_path'))
        else ''
    )
    if first:
        base = body_text or ''
        return f"{base}\n\n{notice}".strip() if notice else base
    return notice


async def send_generated_media_artifacts_impl(
    ns: Dict[str, Any],
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    artifacts: List[Dict[str, Any]],
    caption: Optional[str] = None,
):
    presentation = current_media_presentation() or build_media_presentation(
        caption or ns['build_generated_media_reply_text']('', artifacts),
        artifacts,
    )
    with media_presentation_scope(presentation):
        await ns['_send_generated_media_artifacts'](context, chat_id, artifacts, caption)


async def send_generated_media_artifacts_inner_impl(
    ns: Dict[str, Any],
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    artifacts: List[Dict[str, Any]],
    caption: Optional[str] = None,
):
    body_text = media_caption_body(caption)
    sender = getattr(context.bot, 'send_generated_group', None)
    from xgent_app.telegram_native import request_capable
    target = getattr(getattr(context.bot, 'original', context.bot), 'real_bot', None)
    if callable(sender) and request_capable(target):
        await sender(chat_id, artifacts, body_text)
        return
    to_display_path = ns['to_display_path']
    for artifact in artifacts:
        path = str(artifact.get('path') or '')
        mime_type = str(artifact.get('mime_type') or 'application/octet-stream')
        if not path or not os.path.exists(path):
            if mime_type.startswith('image/'):
                raise AttachmentContextError(f"生成图片原件缺失，未发送：{path or '(无路径)'}")
            continue
        per_caption = to_display_path(str(artifact.get('path') or ''))
        media_caption = fit_media_caption(per_caption)
        if mime_type.startswith('image/'):
            await ns['send_generated_media_file_to_user'](context, chat_id, path, mime_type, media_caption)
        else:
            with open(path, 'rb') as f:
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=os.path.basename(path),
                    caption=media_caption,
                )
    if body_text:
        await ns['safe_send_message'](context, chat_id, body_text)


def build_media_artifact(
    kind: str,
    path: str,
    mime_type: str,
    source: str,
    provider_name: str = "",
    model_name: str = "",
    prompt: str = "",
) -> Dict[str, Any]:
    return {
        'kind': kind or media_kind_from_mime(mime_type),
        'path': path,
        'mime_type': mime_type or 'application/octet-stream',
        'source': source,
        'provider_name': provider_name,
        'model_name': model_name,
        'prompt': prompt,
    }


def build_media_reply_text_impl(
    ns: Dict[str, Any], speaker: str, body: str, artifacts: List[Dict[str, Any]],
) -> str:
    speaker_line = f"说话人: {speaker}" if speaker else ""
    text = "\n".join(part for part in (speaker_line, (body or '').strip()) if part)
    return ns['build_generated_media_reply_text'](text, artifacts)


def build_external_media_output_impl(
    ns: Dict[str, Any], result: Dict[str, Any], prompt: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    prompt = redact_media_data(result.get('prompt', prompt))
    provider_name = str(result.get('provider_name') or '未设置')
    model_name = str(result.get('model_name') or '未设置')
    if result.get('success'):
        raw_artifacts = result.get('artifacts')
        artifacts = [
            dict(artifact)
            for artifact in raw_artifacts
            if isinstance(artifact, dict)
        ] if isinstance(raw_artifacts, list) else []
        media_path = str(result.get('file_path') or '')
        mime_type = str(result.get('mime_type') or 'image/png')
        if not artifacts and media_path:
            artifacts = [
                build_media_artifact(
                    media_kind_from_mime(mime_type),
                    media_path,
                    mime_type,
                    source="external_media_module",
                    provider_name=provider_name,
                    model_name=model_name,
                    prompt=prompt,
                )
            ]
        for artifact in artifacts:
            artifact.setdefault('kind', media_kind_from_mime(str(artifact.get('mime_type') or 'image/png')))
            artifact.setdefault('source', 'external_media_module')
            artifact.setdefault('provider_name', provider_name)
            artifact.setdefault('model_name', model_name)
            artifact.setdefault('prompt', prompt)
        module_text = str(result.get('text') or '').strip()
        return ns['build_generated_media_reply_text'](module_text, artifacts, fallback="已生成媒体"), artifacts

    error_text = redact_media_data(result.get('error') or '未知错误')
    module_text = redact_media_data(result.get('text')).strip()
    module_reply_text = f"\n媒体模块回复:\n{module_text}" if module_text else ""
    body = (
        f"状态: 媒体生成失败\n"
        f"提供商: {provider_name}\n"
        f"模型: {model_name}\n"
        f"原始提示词: {prompt}\n"
        f"错误: {error_text}"
        f"{module_reply_text}"
    )
    return ns['build_media_reply_text'](EXTERNAL_MEDIA_SPEAKER, body, []), []


def build_media_result_notice_impl(ns: Dict[str, Any], result: Dict[str, Any], prompt: str) -> str:
    text, _ = ns['build_external_media_output'](result, prompt)
    return text


async def build_media_continuation_message_impl(
    ns: Dict[str, Any], result: Dict[str, Any], prompt: str,
) -> Dict[str, Any]:
    """Only the notice is transient; original images come from durable context."""
    notice = result.get('persisted_notice') or ns['build_media_result_notice'](result, prompt)
    return await build_media_context_message_async(result, notice)


async def generated_image_metadata_impl(
    ns: Dict[str, Any], artifacts: List[Dict[str, Any]], generation: int,
) -> Optional[Dict[str, Any]]:
    received_at = time.time_ns()
    references = await asyncio.to_thread(
        create_generated_image_references, artifacts, ns['ArtifactManager'].GENERATED_MEDIA_DIR,
    )
    display_media = [
        display_media_reference(str(artifact['path']), mime_type=artifact.get('mime_type'))
        for artifact in artifacts if artifact.get('path')
    ]
    if not references and not display_media:
        return None
    metadata: Dict[str, Any] = {
        'display_media': display_media,
        'attachment_generation': generation,
        'attachment_received_at_ns': received_at,
        'generated_media': {
            'version': 1,
            'items': [
                {
                    key: artifact.get(key)
                    for key in ('path', 'mime_type', 'size', 'source_field')
                    if artifact.get(key) is not None
                }
                for artifact in artifacts
            ],
        },
    }
    if references:
        metadata['attachments'] = references
    return metadata


def make_generated_reply_persistence_impl(
    ns: Dict[str, Any],
    db: Any,
    conversation_id: Any,
    chat_id: int,
    generation: int,
    provider_name: str,
    model_name: str,
    *,
    record_prefix: str = "",
) -> GeneratedMediaReply:
    from xgent_app.conversations import set_reply_generation
    set_reply_generation(provider_name, model_name)

    async def persist(text, artifacts, stopped):
        for artifact in artifacts:
            artifact.update(
                source='chat_native_media',
                provider_name=provider_name,
                model_name=model_name,
            )
        metadata = await ns['generated_image_metadata'](artifacts, generation)
        if reply.pages:
            metadata = {**(metadata or {}), 'rendered_pages': reply.pages}
        content = record_prefix + text
        if stopped:
            content = (content.rstrip() + "\n\n⏹️ 当前回复已被用户手动停止").strip()
        metadata = {**(metadata or {}), **ns['live_reply_metadata'](reply)}
        row_id = await ns['GlobalRecorder'].record_ai_reply(
            content, chat_id, metadata=metadata, provider=provider_name, model=model_name,
        )
        reply.record_id = row_id
        if row_id is None:
            raise AttachmentContextError("生成图片关联未成功保存，未调用后续模型。")
        reply.recorded = True
        if conversation_id is not None:
            try:
                await db.add_chat_message(
                    conversation_id, 'assistant', content, attachment_generation=generation,
                )
            except Exception as exc:
                raise AttachmentContextError(f"生成图片回复同步失败：{exc}") from exc

    def extract_reply(raw, **options):
        text, artifacts = ns['extract_inline_generated_media'](raw, **options)
        from xgent_app.visual_pages import save_reply_pages
        reply.pages = save_reply_pages(text, ns['ArtifactManager'].save_generated_media)
        return text, artifacts

    reply = GeneratedMediaReply(extract_reply, persist)
    reply.presentation_model = model_name
    return reply
