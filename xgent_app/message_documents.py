"""Incoming document processing and rich-message text extraction helpers."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, constants
from telegram.ext import ContextTypes


def build_document_attachment_payload_impl(
    ns: Dict[str, Any],
    doc_name: str,
    content_bytes: bytes,
    caption: str,
    context_prefix: str = "",
    mime_type: Optional[str] = None,
    source_message_id: Optional[int] = None,
) -> Dict[str, Any]:
    artifact_manager = ns['ArtifactManager']
    saved_file = artifact_manager.save_binary_upload(doc_name, content_bytes)
    reference = artifact_manager.attachment_reference(
        saved_file, doc_name, content_bytes, caption, context_prefix,
        mime_type=mime_type, source_message_id=source_message_id,
    )
    from xgent_app.attachment_versions import save_original_version
    save_original_version(reference, content_bytes, artifact_manager.UPLOAD_DIR)
    kind = "图片" if reference['kind'] == 'image' else "文件"
    note = artifact_manager.shorten_text(caption, 80) if caption else ""
    return {
        "saved_file": saved_file,
        "attachment": reference,
        "caption": caption,
        "saved_notice": artifact_manager.build_saved_notice(kind, saved_file['rel_path']),
        "index_text": artifact_manager.build_index_message(kind, doc_name, saved_file['rel_path'], note),
        "is_document": True,
    }


async def process_incoming_document_impl(
    ns: Dict[str, Any],
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    doc_name: str,
    content_bytes: bytes,
    caption: str,
    file_size: Optional[int] = None,
    mime_type: Optional[str] = None,
    sync_to_telegram: Optional[Callable[[str, str, str], Awaitable[None]]] = None,
    attachment_generation: Optional[int] = None,
    attachment_received_at_ns: Optional[int] = None,
) -> None:
    """处理一份已经拿到字节的文档，按当前状态机分流。"""
    def _looks_like_text_file(name: str) -> bool:
        return name.endswith('.txt') or name.endswith('.md') or bool(mime_type and 'text' in mime_type)

    user_data_manager = ns['UserDataManager']
    bot_state = ns['BotState']
    global_recorder = ns['GlobalRecorder']
    message_type = ns['MessageType']
    safe_text = ns['safe_text']
    logger = ns['logger']
    artifact_manager = ns['ArtifactManager']

    state = user_data_manager.get('state')

    if state == bot_state.IMPORT_MCP_CONFIG:
        await global_recorder.record_user_message(
            f"[MCP 配置文件] {doc_name}",
            message_type.USER_FILE,
            update.effective_chat.id,
            metadata={'attachment_purpose': 'configuration'},
        )
        if not doc_name.lower().endswith('.json'):
            await update.message.reply_text("⚠️ 请发送 JSON 配置文件，或发送 cancel 取消。")
            return
        from xgent_app.mcp_commands import handle_mcp_import_payload
        await handle_mcp_import_payload(update, content_bytes, ns, source_label="文件")
        return

    if state == bot_state.IMPORT_PROVIDER_CONFIG:
        await global_recorder.record_user_message(
            f"[提供商配置文件] {doc_name}",
            message_type.USER_FILE,
            update.effective_chat.id,
            metadata={'attachment_purpose': 'configuration'},
        )
        if not doc_name.lower().endswith('.json'):
            await update.message.reply_text("⚠️ 请发送 JSON 配置文件，或发送 cancel 取消。")
            return
        provider_max_bytes = ns['PROVIDER_CONFIG_MAX_BYTES']
        if file_size and file_size > provider_max_bytes:
            await update.message.reply_text(
                f"⚠️ 配置文件不能超过 {provider_max_bytes // 1024 // 1024} MB。"
            )
            return
        status_msg = await update.message.reply_text("📥 正在校验并导入提供商配置...")
        try:
            providers, defaults = ns['parse_provider_config_import'](content_bytes)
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
                "导入提供商配置",
                {
                    'count': result['count'],
                    'added': result['added'],
                    'overwritten': result['overwritten'],
                    'removed': result['removed'],
                    'mode': result['mode'],
                    'file_name': doc_name,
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

            # 记录导入成功到上下文，让 AI 知道用户已完成导入
            await global_recorder.record_system_message(
                f"✅ 已成功通过文件导入 {result['count']} 个提供商配置（方式：{mode_label}，新增 {result['added']} 个，更新 {result['overwritten']} 个）。",
                update.effective_chat.id,
            )
        except ValueError as e:
            await status_msg.edit_text(
                f"❌ 导入失败：{safe_text(await global_recorder.record_error(e, update.effective_chat.id, source='message_handler'))}\n\n请修正文件后重试，或发送 cancel 取消。",
                parse_mode=constants.ParseMode.HTML,
            )
        except Exception as e:
            logger.exception("Provider config import failed")
            await status_msg.edit_text(
                f"❌ 导入失败：{safe_text(await global_recorder.record_error(e, update.effective_chat.id, source='message_handler'))}\n\n请检查日志后重试。",
                parse_mode=constants.ParseMode.HTML,
            )
        return

    if state == bot_state.SET_COMMAND_BLACKLIST:
        await global_recorder.record_user_message(
            f"[黑名单文件] {doc_name}",
            message_type.USER_FILE,
            update.effective_chat.id,
            metadata={'attachment_purpose': 'configuration'},
        )
        if not _looks_like_text_file(doc_name):
            await update.message.reply_text("🫠 黑名单批量导入只接受 txt / md / text 文件。")
            return
        try:
            text_content = artifact_manager.try_decode_text(content_bytes)
            if text_content is None:
                raise ValueError("unsupported blacklist file encoding")
            current_buffer = user_data_manager.get('command_blacklist_buffer', "")
            current_buffer = current_buffer + "\n" + text_content if current_buffer else text_content
            user_data_manager.set('command_blacklist_buffer', current_buffer)
            parsed_count = len(ns['AgentCommandBlacklist'].parse_user_input(current_buffer))
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ 完成添加", callback_data="act_confirm_command_blacklist")],
                [InlineKeyboardButton("🔙 返回", callback_data="menu_command_blacklist")],
            ])
            await update.message.reply_text(
                f"📥 已读入 {safe_text(doc_name)}，当前累计 {parsed_count} 条可用黑名单。\n"
                "可以继续发送；批量内容每条一行，或用独立一行三个横杠 --- 分隔。最后点完成。",
                reply_markup=kb,
            )
        except Exception as e:
            logger.error(f"Blacklist file read error: {e}")
            await update.message.reply_text("黑名单文件读取失败。")
        return

    if state == bot_state.SET_MEMORY:
        await global_recorder.record_user_message(
            f"[记忆文件] {doc_name}",
            message_type.USER_FILE,
            update.effective_chat.id,
            metadata={'attachment_purpose': 'configuration'},
        )
        if not _looks_like_text_file(doc_name):
            await update.message.reply_text("🫠 记忆导入只接受 txt / md / text 文件。")
            return
        try:
            text_content = artifact_manager.try_decode_text(content_bytes)
            if text_content is None:
                raise ValueError("unsupported memory file encoding")
            current_buffer = user_data_manager.get('memory_buffer', "")
            current_buffer = current_buffer + "\n" + text_content if current_buffer else text_content
            user_data_manager.set('memory_buffer', current_buffer)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ 完成并保存", callback_data="act_confirm_memory")],
                [InlineKeyboardButton("🔙 返回", callback_data="menu_memory")],
            ])
            await update.message.reply_text(
                f"📥 已读入 {safe_text(doc_name)}，当前累计 {len(current_buffer)} 字。\n"
                "可继续发送文字或文件，会自动拼接为一条；全部发完后点完成并保存。",
                reply_markup=kb,
            )
        except Exception as e:
            logger.error(f"Memory file read error: {e}")
            await update.message.reply_text("记忆文件读取失败。")
        return

    if ns['is_prompt_edit_state'](state):
        await global_recorder.record_user_message(
            f"[文件] {doc_name}",
            message_type.USER_FILE,
            update.effective_chat.id,
            metadata={'attachment_purpose': 'configuration'},
        )

        if not _looks_like_text_file(doc_name):
            await update.message.reply_text("🫠 该文件类型仅可用于更新 txt / md 提示词。")
            return

        status_msg = await update.message.reply_text("📝 正在读取用户提供的提示词文件...")
        try:
            text_content = artifact_manager.try_decode_text(content_bytes)
            if text_content is None:
                raise ValueError("unsupported prompt file encoding")

            prompt_key = ns['get_editing_prompt_key'](state)
            prompt_file_manager = ns['PromptFileManager']
            if prompt_key in {'assistant_prompt', 'global_prompt_addon'}:
                await ns['save_runtime_prompt'](prompt_key, text_content)
            else:
                prompt_file_manager.set(prompt_key, text_content)

            user_data_manager.set('state', bot_state.IDLE)
            user_data_manager.set('editing_prompt_key', "")
            user_data_manager.set('prompt_buffer', "")
            prompt_type = prompt_file_manager.get_label(prompt_key)

            await global_recorder.record_system_op(
                f"通过文件更新{prompt_type}提示词",
                {"length": len(text_content), "file_name": doc_name},
            )
            await status_msg.edit_text(
                f"✅ {prompt_type}提示词已更新，共 {len(text_content)} 字。",
                reply_markup=ns['get_main_menu'](),
            )
        except Exception as e:
            logger.error(f"Prompt file read error: {e}")
            await status_msg.edit_text("提示词文件读取失败。")
        return

    # 默认：普通文件，喂给 AI 对话。
    try:
        if attachment_received_at_ns is None:
            attachment_received_at_ns = time.time_ns()
        if attachment_generation is None:
            db = await ns['BotMemoryDB'].get_instance()
            attachment_generation = await db.get_attachment_generation()
        context_prefix = ns['build_incoming_context_prefix'](update.message)
        payload = await asyncio.to_thread(
            ns['build_document_attachment_payload'],
            doc_name, content_bytes, caption, context_prefix, mime_type,
            source_message_id=getattr(update.message, 'message_id', None),
        )
        saved_file = payload["saved_file"]
        memory_text = payload["index_text"]
        if context_prefix:
            memory_text = f"{context_prefix}\n{memory_text}"

        await global_recorder.record_attachment_message(
            memory_text, message_type.USER_FILE, update.effective_chat.id, [payload["attachment"]],
            attachment_generation,
            metadata={'attachment_received_at_ns': attachment_received_at_ns},
        )
        if sync_to_telegram is not None:
            await sync_to_telegram(saved_file['abs_path'], doc_name, caption)

        await ns['process_conversation'](update, context, memory_text)
    except Exception as e:
        logger.error(f"File save/process error: {e}")
        await update.message.reply_text(
            f"文件 {safe_text(doc_name)} 未能完整交给模型：{safe_text(await global_recorder.record_error(e, update.effective_chat.id, source='message_handler'))}"
        )


def extract_rich_message_plain_text(msg: Any, *, rich_block_to_plain_text: Callable[[Any], str]) -> str:
    """提取 rich_message 的纯文本，避免把配置值变成 Markdown。"""
    extra = getattr(msg, 'api_kwargs', None) or {}
    rich = extra.get('rich_message')
    if not isinstance(rich, dict):
        try:
            rich = (msg.to_dict() if hasattr(msg, 'to_dict') else {}).get('rich_message')
        except Exception:
            rich = None
    if not isinstance(rich, dict) or not isinstance(rich.get('blocks'), list):
        return ''
    return chr(10).join(
        rich_block_to_plain_text(block)
        for block in rich['blocks']
        if isinstance(block, dict)
    )


def extract_rich_message_text(msg: Any, *, rich_block_to_text: Callable[[Any], str], logger: Any) -> str:
    """Extract text from rich_message (Telegram rich text format), preserving formatting as markdown."""
    extra = getattr(msg, 'api_kwargs', None) or {}
    rich = extra.get('rich_message')
    if not rich or not isinstance(rich, dict):
        try:
            msg_dict = msg.to_dict() if hasattr(msg, 'to_dict') else {}
            rich = msg_dict.get('rich_message')
        except Exception:
            rich = None
    if not rich or not isinstance(rich, dict):
        return ""
    md = rich.get('markdown')
    if md and isinstance(md, str) and md.strip():
        return md
    blocks = rich.get('blocks')
    if not blocks or not isinstance(blocks, list):
        return ""
    logger.warning(f"_extract_rich_message_text: found {len(blocks)} blocks")
    paragraphs = []
    for i, block in enumerate(blocks):
        if not isinstance(block, dict):
            continue
        btype = block.get('type', '')
        t = rich_block_to_text(block)
        if t:
            logger.warning(f"_extract_rich_message_text: block[{i}] ({btype}) len={len(t)}")
            paragraphs.append(t)
        else:
            logger.warning(f"_extract_rich_message_text: block[{i}] ({btype}) empty, keys={list(block.keys())}")
    result = chr(10).join(paragraphs)
    logger.warning(f"_extract_rich_message_text: total len={len(result)}, paragraphs={len(paragraphs)}")
    return result
