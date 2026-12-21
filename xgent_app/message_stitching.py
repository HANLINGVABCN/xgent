"""Text and file stitching queue, persistence, prompts, and submission helpers."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import time
from typing import Any, Dict

from telegram import Update, constants
from telegram.ext import ContextTypes


async def handle_normal_text_conversation_impl(
    ns: Dict[str, Any], update: Update, context: ContextTypes.DEFAULT_TYPE, text: str,
):
    await ns['restore_text_stitch'](update, context)
    if (
        ns['has_pending_text_conversation'](update)
        or ns['_stitch_receiving'].get(ns['get_text_conversation_buffer_key'](update))
    ):
        await ns['queue_text_conversation'](update, context, text)
        return

    if not ns['should_stitch_text_message'](text):
        mid = getattr(update.message, 'message_id', None)
        await ns['submit_ordinary_text'](
            text,
            chat_id=update.effective_chat.id,
            request_key=(
                f'telegram:{update.effective_chat.id}:{mid}'
                if ns['current_scope']().origin == 'telegram' and mid is not None
                else None
            ),
        )
        return

    await ns['queue_text_conversation'](update, context, text)


async def queue_text_conversation_impl(
    ns: Dict[str, Any], update: Update, context: ContextTypes.DEFAULT_TYPE, text: str,
):
    key = ns['get_text_conversation_buffer_key'](update)
    pending_map = ns['_pending_text_conversations']

    with ns['_pending_text_conversations_lock']:
        pending = pending_map.get(key)
        if pending is None or pending.committing:
            pending = ns['PendingTextConversation'](update, context, text)
            pending_map[key] = pending
        else:
            pending.append(update, context, text)

    await ns['persist_text_stitch'](pending)
    await ns['show_or_update_text_stitch_prompt'](pending)


async def restore_text_stitch_impl(ns: Dict[str, Any], update: Any, context: Any):
    if ns['current_scope']().origin != 'telegram':
        return
    key = ns['get_text_conversation_buffer_key'](update)
    pending_map = ns['_pending_text_conversations']
    if key in pending_map:
        return
    from xgent_app.text_stitch import read
    async with ns['_stitch_restore_lock']:
        if key in pending_map:
            return
        saved = await read(await ns['BotMemoryDB'].get_instance(), key)
        if not saved:
            return
        pending = ns['PendingTextConversation'](update, context, '')
        pending.parts = saved.get('parts', [])
        pending.attachments = saved.get('attachments', [])
        pending.source_message_ids = saved.get('source_message_ids', [])
        pending.prompt_ids = saved.get('prompt_ids', [])
        pending.stitch_id = saved['id']
        # A restart can be resumed from a management callback. The stored input
        # still owns a chat submission, independent of the click's purpose.
        pending.conversation_context = {
            **ns['conversation_snapshot'](),
            **saved.get('conversation_context', {}),
            'origin': 'telegram',
            'purpose': 'chat',
            'run_id': None,
        }
        pending_map[key] = pending


async def persist_text_stitch_impl(ns: Dict[str, Any], pending: Any):
    if (pending.conversation_context or {}).get('origin') != 'telegram':
        return
    from xgent_app.text_stitch import write
    async with pending.persist_lock:
        key = ns['get_text_conversation_buffer_key'](pending.update)
        if ns['_pending_text_conversations'].get(key) is not pending:
            return
        if pending.committing:
            return
        await write(
            await ns['BotMemoryDB'].get_instance(),
            key,
            pending.stitch_id,
            {
                'parts': pending.parts,
                'attachments': pending.attachments,
                'source_message_ids': pending.source_message_ids,
                'prompt_ids': pending.prompt_ids,
                'conversation_context': pending.conversation_context,
            },
        )


async def remove_text_stitch_impl(ns: Dict[str, Any], pending: Any):
    if (pending.conversation_context or {}).get('origin') != 'telegram':
        return
    from xgent_app.text_stitch import remove
    await remove(
        await ns['BotMemoryDB'].get_instance(),
        ns['get_text_conversation_buffer_key'](pending.update),
        pending.stitch_id,
    )


async def receive_stitched_file_impl(
    ns: Dict[str, Any],
    update: Any,
    context: Any,
    media: Any,
    name: str,
    caption: str,
    *,
    expected_image: bool = False,
    received_at_ns: Any = None,
):
    """Persist bytes now, join the existing manual Done/Clear text buffer."""
    await ns['restore_text_stitch'](update, context)
    key = ns['get_text_conversation_buffer_key'](update)
    mid = getattr(update.message, 'message_id', None)
    part = getattr(update.message, 'xgent_attachment_part', 0)
    identity = (mid, part)
    pending_map = ns['_pending_text_conversations']
    stitch_receiving = ns['_stitch_receiving']
    stitch_cancellations = ns['_stitch_cancellations']
    artifact_manager = ns['ArtifactManager']

    with ns['_pending_text_conversations_lock']:
        pending = pending_map.get(key)
        if pending is None or pending.committing:
            pending = ns['PendingTextConversation'](update, context, '')
            pending.parts = []
            pending_map[key] = pending
        if identity in pending.receiving_ids or mid is not None and any(
            (p['attachment'].get('source_message_id'), p['attachment'].get('source_part', 0)) == identity
            for p in pending.attachments
        ):
            return
        pending.receiving_ids.add(identity)
        stitch_receiving[key] = stitch_receiving.get(key, 0) + 1
    payload = None
    retained = False
    current_scope = ns['current_scope']
    generation = current_scope().generation
    cancel_epoch = stitch_cancellations.get(key, 0)
    try:
        db = await ns['BotMemoryDB'].get_instance()
        for record in await db.get_attachment_records():
            metadata = record.get('metadata') or '{}'
            metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
            if mid is not None and any(
                (ref.get('source_message_id'), ref.get('source_part', 0)) == identity
                for ref in metadata.get('attachments', [])
            ):
                return
        from xgent_app.queue_store import item_metadata
        for item in (await db.queue_snapshot(current_scope().conversation_id))['items']:
            if mid is not None and any(
                (ref.get('source_message_id'), ref.get('source_part', 0)) == identity
                for ref in item_metadata(item).get('attachments', [])
            ):
                return
        await ns['show_or_update_text_stitch_prompt'](pending)
        with tempfile.TemporaryDirectory(prefix='telegram-incoming-') as directory:
            path = os.path.join(directory, 'file')
            downloaded = await ns['download_telegram_file'](media, path)
            if isinstance(downloaded, (bytes, bytearray)):
                with open(path, 'wb') as handle:
                    handle.write(downloaded)
            payload = await asyncio.to_thread(
                artifact_manager.adopt_upload, name, path, caption, source_message_id=mid,
            )
            payload['attachment']['context_prefix'] = ns['build_incoming_context_prefix'](update.message)
            payload['attachment']['source_part'] = part
            payload['attachment']['received_at_ns'] = received_at_ns or time.time_ns()
            if expected_image and payload['attachment']['kind'] != 'image':
                payload['attachment'].update(kind='invalid', error='Unsupported file format: 图片未能完整解码')
                payload['attachment'].pop('path_only', None)
        if generation != await db.get_attachment_generation() or cancel_epoch != stitch_cancellations.get(key, 0):
            raise ValueError('拼接已清空或会话已改变，此文件未提交')
        with ns['_pending_text_conversations_lock']:
            if pending_map.get(key) is not pending:
                raise ValueError('本次拼接已清空，此文件未提交')
            if mid is not None and any(
                (p['attachment'].get('source_message_id'), p['attachment'].get('source_part', 0)) == identity
                for p in pending.attachments
            ):
                from xgent_app.file_ingress import cleanup_payloads
                cleanup_payloads([payload], artifact_manager.UPLOAD_DIR)
                return
            pending.attachments.append(payload)
            pending.attachments.sort(
                key=lambda p: (p['attachment'].get('source_message_id') or 0, p['attachment'].get('source_part', 0))
            )
            if type(mid) is int and mid not in pending.source_message_ids:
                pending.source_message_ids.append(mid)
            retained = True
        await ns['persist_text_stitch'](pending)
        await ns['show_or_update_text_stitch_prompt'](pending)
    except Exception as exc:
        if payload is not None and not retained:
            from xgent_app.file_ingress import cleanup_payloads
            await asyncio.to_thread(cleanup_payloads, [payload], artifact_manager.UPLOAD_DIR)
        await update.message.reply_text(f'文件 {name} 未加入拼接：{exc}')
    finally:
        pending.receiving_ids.discard(identity)
        stitch_receiving[key] -= 1
        if not stitch_receiving[key]:
            stitch_receiving.pop(key, None)
        if pending_map.get(key) is pending:
            if not pending.attachments and not pending.parts and not pending.receiving_ids:
                pending_map.pop(key, None)
                await ns['remove_text_stitch'](pending)
                await ns['delete_text_stitch_prompts'](pending)
            else:
                await ns['show_or_update_text_stitch_prompt'](pending)


async def show_or_update_text_stitch_prompt_impl(ns: Dict[str, Any], pending: Any):
    async with pending.prompt_lock:
        if pending.committing:
            return
        await ns['_update_text_stitch_prompt'](pending)


async def update_text_stitch_prompt_impl(ns: Dict[str, Any], pending: Any):
    logger = ns['logger']
    text = ns['build_text_stitch_pending_text'](pending)
    reply_markup = ns['get_text_stitch_pending_keyboard']()

    if pending.prompt_message is not None:
        if pending.prompt_text == text:
            return
        try:
            await pending.prompt_message.edit_text(
                text,
                reply_markup=reply_markup,
                parse_mode=constants.ParseMode.HTML,
            )
            pending.prompt_text = text
            return
        except Exception as e:
            if 'message is not modified' in str(e).lower():
                pending.prompt_text = text
                return
            logger.debug(f"更新拼接提示失败，将重新发送提示: {e}")

    try:
        pending.prompt_message = await pending.update.message.reply_text(
            text,
            reply_markup=reply_markup,
            parse_mode=constants.ParseMode.HTML,
        )
        pending.prompt_messages.append(pending.prompt_message)
        pending.prompt_text = text
        prompt_id = getattr(pending.prompt_message, 'message_id', None)
        if type(prompt_id) is int and prompt_id not in pending.prompt_ids:
            pending.prompt_ids.append(prompt_id)
        await ns['persist_text_stitch'](pending)
    except Exception as e:
        logger.warning(f"发送拼接提示失败: {e}")


async def delete_text_stitch_prompts_impl(ns: Dict[str, Any], pending: Any):
    logger = ns['logger']
    async with pending.prompt_lock:
        messages = list(pending.prompt_messages)
        if pending.prompt_message is not None and pending.prompt_message not in messages:
            messages.append(pending.prompt_message)
        for message in messages:
            try:
                await message.delete()
            except Exception as exc:
                if 'not found' not in str(exc).lower():
                    logger.warning('拼接已发送，但旧提示删除失败：%s', type(exc).__name__)
                    with contextlib.suppress(Exception):
                        await message.edit_reply_markup(reply_markup=None)
        handled = {getattr(message, 'message_id', None) for message in messages}
        for mid in pending.prompt_ids:
            if mid not in handled:
                with contextlib.suppress(Exception):
                    await pending.context.bot.delete_message(
                        chat_id=pending.update.effective_chat.id,
                        message_id=mid,
                    )
        pending.prompt_message = None
        pending.prompt_messages.clear()


async def finish_text_conversation_impl(
    ns: Dict[str, Any], update: Update, context: ContextTypes.DEFAULT_TYPE,
):
    await ns['restore_text_stitch'](update, context)
    key = ns['get_text_conversation_buffer_key'](update)
    if ns['_stitch_receiving'].get(key):
        if update.callback_query:
            await update.callback_query.answer('附件仍在接收保存，请完成后再点发送。', show_alert=True)
        return
    pending_map = ns['_pending_text_conversations']
    logger = ns['logger']
    current_scope = ns['current_scope']
    pending = pending_map.get(key)
    if pending is not None and update.callback_query:
        with contextlib.suppress(Exception):
            await update.callback_query.answer()
    if pending is not None and pending.attachments:
        if pending.committing:
            return
        from xgent_app.conversations import replay_conversation
        with replay_conversation(pending.conversation_context):
            if pending_map.get(key) is not pending:
                return
            pending.committing = True
            submitted = False
            try:
                async with pending.persist_lock:
                    pass  # Finish any earlier draft write before handing it off.
                text = ns['merge_text_conversation_parts'](pending.parts)
                content = '\n\n'.join([text, *[p['index_text'] for p in pending.attachments]]).strip()
                refs = [dict(p['attachment'], order=i) for i, p in enumerate(pending.attachments)]
                if current_scope().origin == 'telegram':
                    queue = ns['get_text_queue']()
                    sources = ','.join(str(mid) for mid in sorted(set(pending.source_message_ids)))
                    metadata = {
                        'attachments': refs,
                        'attachment_generation': current_scope().generation,
                        'queue_file_message': True,
                        'web_file_message': {'version': 1, 'text': text},
                        'file_ingress_mode': 'attachment',
                        'attachment_received_at_ns': min(ref.get('received_at_ns', time.time_ns()) for ref in refs),
                    }
                    await queue.submit(
                        content,
                        chat_id=pending.update.effective_chat.id,
                        request_key=f'telegram:{pending.update.effective_chat.id}:{sources}' if sources else None,
                        metadata=metadata,
                    )
                    submitted = True
                    if pending_map.get(key) is pending:
                        pending_map.pop(key, None)
                    await ns['remove_text_stitch'](pending)
                    await ns['delete_text_stitch_prompts'](pending)
                    ns['get_conversations']().start()
                    try:
                        await queue.poll()
                    except Exception:
                        logger.exception('手动发送的拼接已保存，后台将继续处理')
                else:
                    async with ns['conversation_operation'](execution=True):
                        await ns['GlobalRecorder'].record_attachment_message(
                            content,
                            ns['MessageType'].USER_FILE,
                            pending.update.effective_chat.id,
                            refs,
                            current_scope().generation,
                        )
                        submitted = True
                        if pending_map.get(key) is pending:
                            pending_map.pop(key, None)
                        await ns['delete_text_stitch_prompts'](pending)
                        await ns['process_conversation'](pending.update, pending.context, content)
            except BaseException:
                if submitted:
                    raise
                newer = pending_map.get(key)
                if newer is None:
                    pending_map[key] = pending
                elif newer is not pending:
                    newer.parts[:0] = pending.parts
                    newer.attachments[:0] = pending.attachments
                    newer.source_message_ids[:0] = pending.source_message_ids
                    newer.prompt_messages[:0] = pending.prompt_messages
                    newer.prompt_ids = list(dict.fromkeys([*pending.prompt_ids, *newer.prompt_ids]))
                raise
            finally:
                pending.committing = False
        return
    with ns['_pending_text_conversations_lock']:
        pending = pending_map.pop(key, None)

    if pending is None:
        if update.callback_query:
            await update.callback_query.answer("没有正在拼接的内容", show_alert=True)
        return

    text = ns['merge_text_conversation_parts'](pending.parts)
    if not text:
        if update.callback_query:
            await update.callback_query.answer("拼接内容为空", show_alert=True)
        return

    try:
        from xgent_app.conversations import replay_conversation
        with replay_conversation(pending.conversation_context):
            chat_id = pending.update.effective_chat.id
            sources = ','.join(str(mid) for mid in pending.source_message_ids)
            queue = ns['get_text_queue']()
            await queue.submit(
                text,
                chat_id=chat_id,
                request_key=f'telegram:{chat_id}:{sources}' if current_scope().origin == 'telegram' and sources else None,
            )
    except BaseException:
        with ns['_pending_text_conversations_lock']:
            newer = pending_map.get(key)
            if newer is None:
                pending_map[key] = pending
            else:
                newer.parts[:0] = pending.parts
                newer.source_message_ids[:0] = pending.source_message_ids
                newer.prompt_messages[:0] = pending.prompt_messages
                newer.prompt_ids = list(dict.fromkeys([*pending.prompt_ids, *newer.prompt_ids]))
        raise
    await ns['delete_text_stitch_prompts'](pending)
    await ns['remove_text_stitch'](pending)
    ns['get_conversations']().start()
    try:
        await queue.poll()
    except Exception:
        logger.exception('手动发送的文字拼接已保存，后台将继续处理')
    logger.info(
        f"Finished stitched text conversation: parts={len(pending.parts)}, "
        f"chars={len(text)}, chat_id={key[0]}"
    )


async def cancel_text_conversation_impl(ns: Dict[str, Any], update: Update, context: Any = None):
    await ns['restore_text_stitch'](update, context)
    key = ns['get_text_conversation_buffer_key'](update)
    pending_map = ns['_pending_text_conversations']
    stitch_cancellations = ns['_stitch_cancellations']
    with ns['_pending_text_conversations_lock']:
        current = pending_map.get(key)
        if current is not None and current.committing:
            return
        pending = pending_map.pop(key, None)
        stitch_cancellations[key] = stitch_cancellations.get(key, 0) + 1

    if pending is None:
        if update.callback_query:
            await update.callback_query.answer("没有正在拼接的内容", show_alert=True)
        return

    if pending.attachments:
        from xgent_app.file_ingress import cleanup_payloads
        await asyncio.to_thread(cleanup_payloads, pending.attachments, ns['ArtifactManager'].UPLOAD_DIR)
    await ns['remove_text_stitch'](pending)

    try:
        if pending.prompt_message is not None:
            await pending.prompt_message.edit_text("🧹 已清空本次拼接内容。", reply_markup=None)
    except Exception as e:
        ns['logger'].debug(f"清空拼接提示更新失败: {e}")
