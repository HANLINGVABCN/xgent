"""Presentation footer, protocol state sync, and terminal presentation finalization."""
from __future__ import annotations

import contextlib
import html
from typing import Any, Dict

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, constants

from xgent_app.presentation import (
    current_turn,
    footer_html,
    message_presentation,
    metadata_dict,
    summary_line,
)
from xgent_app.web_display import build_web_display, web_display_scope


def presentation_buttons(
    ns: Dict[str, Any],
    row_id: Any,
    *,
    expanded: bool = False,
    stop: bool = False,
    output: bool = False,
):
    rows = []
    if row_id is not None:
        rows.append([
            InlineKeyboardButton(
                '收起用量详情' if expanded else '用量详情',
                callback_data=f'present_usage:{row_id}:{0 if expanded else 1}',
            )
        ])
        if output:
            rows.append([
                InlineKeyboardButton('完整输出', callback_data=f'present_output:{row_id}')
            ])
    if stop:
        rows.extend(ns['build_stop_keyboard']().inline_keyboard)
    return InlineKeyboardMarkup(rows) if rows else None


async def sync_presentation_footer(ns: Dict[str, Any], context: Any, row_id: Any, reply: Any):
    turn = current_turn()
    if turn is None:
        return
    facts = next((item for item in turn.replies if item.get('record_id') == row_id), None)
    if facts is None:
        return
    db = await ns['BotMemoryDB'].get_instance()
    row = await db.get_display_message(row_id)
    if row is None:
        return
    metadata = metadata_dict(row.get('metadata'))
    display_raw = (metadata.get('stopped_reply') or {}).get('partial', row['content'])
    presentation = {
        k: v for k, v in facts.items()
        if k not in {'record_id', 'message_ids', 'base_fragment'}
    }
    from xgent_app.presentation import reply_usage_facts
    presentation = reply_usage_facts(presentation, row=row)
    for key in ('provider', 'model', 'generated_at'):
        if key in presentation:
            facts[key] = presentation[key]
    presentation['revision'] = int((metadata.get('presentation') or {}).get('revision', 0)) + 1
    metadata['presentation'] = presentation
    footer = footer_html(presentation) if turn.folded else ''
    content = ns['_folded_display_html'](display_raw)
    markdown_to_telegram_html = ns['markdown_to_telegram_html']
    if presentation.get('native_calls'):
        from xgent_app.native_rendering import segments as native_segments
        content = '\n'.join(
            markdown_to_telegram_html(s['text']) if s['kind'] == 'markdown' else s['text']
            for s in native_segments(
                row['content'],
                presentation['native_calls'],
                presentation.get('operations', []),
            )
        )
    metadata['display'] = {'content': content + ('\n\n' + footer if footer else ''), 'parse_mode': 'HTML'}
    metadata['web_display'] = build_web_display(
        display_raw, fold=True, mode=turn.mode, presentation=presentation,
    )
    ids = facts.get('message_ids') or []
    context.bot.complete_telegram_reply(facts)
    message = next(
        (context.bot.messages.get(mid) for mid in reversed(ids)
         if context.bot.messages.get(mid) is not None),
        None,
    )
    if turn.folded and footer and message is not None:
        fixed_id = facts.setdefault('footer_message_id', message.message_id)
        message = context.bot.messages.get(fixed_id, message)
        base = facts.setdefault('base_fragment', message.base_text)
        if 'html' not in str(message.parse_mode).lower():
            base = facts['base_fragment'] = markdown_to_telegram_html(base)
        presentation['footer_base_html'] = base
        # One semantic Web reply, even if the Telegram transport needs another fragment.
        display = build_web_display(
            display_raw, fold=True, mode=turn.mode,
            reply_message_id=ids[0], presentation=presentation,
        )
        stop = (
            bool(ns['AgentExecutor'].extract_protocol_blocks(row['content']))
            and getattr(turn, 'agent_enabled', False)
            and not presentation.get('summary')
        )
        safe_edit_text = ns['safe_edit_text']
        safe_send_message = ns['safe_send_message']
        buttons_fn = ns['_presentation_buttons']
        with web_display_scope(display), message_presentation({
            'kind': 'ai_reply',
            'mode': turn.mode,
            **({'native_calls': presentation['native_calls']} if presentation.get('native_calls') else {}),
            'telegram_display': {
                'text': base,
                'parse_mode': 'HTML',
                'remove_stop': True,
                'raw_markdown': row['content'],
                'owner_id': ids[0] if ids else None,
            },
        }):
            chunks = ns['split_html_for_telegram'](base + '\n\n' + footer, 3900)
            presentation['footer_message_html'] = chunks[-1]
            await safe_edit_text(
                message,
                chunks[0],
                parse_mode=constants.ParseMode.HTML,
                reply_markup=buttons_fn(row_id, stop=stop) if len(chunks) == 1 else None,
            )
            extra_ids = facts.setdefault('footer_fragment_ids', [])
            for index, chunk in enumerate(chunks[1:]):
                extra = context.bot.messages.get(extra_ids[index]) if index < len(extra_ids) else None
                with message_presentation({
                    'kind': 'ai_reply',
                    'mode': turn.mode,
                    'telegram_display': {'skip': True},
                }):
                    if extra is not None:
                        await safe_edit_text(
                            extra,
                            chunk,
                            parse_mode=constants.ParseMode.HTML,
                            reply_markup=buttons_fn(row_id, stop=stop) if index == len(chunks) - 2 else None,
                        )
                    else:
                        sent = await safe_send_message(
                            context,
                            message.chat_id,
                            chunk,
                            parse_mode=constants.ParseMode.HTML,
                            reply_markup=buttons_fn(row_id, stop=stop) if index == len(chunks) - 2 else None,
                        )
                        for item in sent or []:
                            extra_ids.append(item.message_id)
                            if item.message_id not in ids:
                                ids.append(item.message_id)
        message.record_id = row_id
    live = metadata.get('web_live')
    if isinstance(live, dict):
        live['message_ids'] = list(ids)
    await db.backfill_attachment_metadata(row_id, row.get('metadata'), metadata)


async def sync_protocol_states(ns: Dict[str, Any], context: Any, *, terminal: bool = False):
    turn = current_turn()
    if turn is None:
        return
    is_stop_requested = ns['is_stop_requested']
    for operation in turn.operations:
        if terminal and operation.get('state') == 'running' and not operation.get('running'):
            operation['state'] = 'stopped' if is_stop_requested() else 'unknown'
        if operation.get('success') is not None:
            from xgent_app.web_display import operation_state
            operation['state'] = operation_state(operation)
    for reply in turn.replies:
        states = [
            {
                key: operation.get(key)
                for key in (
                    'kind', 'sequence', 'command', 'path', 'state',
                    'native_call_id', 'command_key', 'result_record_id',
                    'return_code', 'elapsed_seconds',
                )
            }
            for operation in turn.operations
            if operation.get('reply_record_id') == reply.get('record_id')
        ]
        if not states or reply.get('operations') == states:
            continue
        reply['operations'] = states
        await ns['_sync_presentation_footer'](context, reply['record_id'], None)
        await ns['publish_saved_reply'](context, reply['record_id'])


async def finish_presentation(ns: Dict[str, Any], context: Any, turn: Any):
    await ns['_finish_shared_presentation'](context, turn)
    await context.bot.finish_telegram_controls()
    if not turn.replies or getattr(turn, 'awaiting_input', False):
        return
    facts = turn.replies[-1]
    db = await ns['BotMemoryDB'].get_instance()
    row = await db.get_display_message(facts['record_id'])
    if row is None:
        return
    if turn.terminal_status == 'stopped':
        metadata = metadata_dict(row.get('metadata'))
        presentation = {**metadata_dict(metadata.get('presentation')), 'terminal_status': 'stopped'}
        await db.patch_display_metadata(row['id'], {'presentation': presentation})
        await ns['publish_saved_reply'](context, row['id'])
        row = await db.get_display_message(row['id'])
    if not str(row['content']).strip() and not metadata_dict(row.get('metadata')).get('attachments'):
        # Pure tool decisions are input cards, not an invented empty AI answer.
        for candidate in reversed(turn.replies[:-1]):
            previous = await db.get_display_message(candidate['record_id'])
            if previous and (str(previous['content']).strip() or metadata_dict(previous.get('metadata')).get('attachments')):
                facts, row = candidate, previous
                break
        else:
            return
    telegram_reply = await context.bot.finish_telegram_reply(row, facts, turn.summary() if turn.operations else None)
    metadata = metadata_dict(row.get('metadata'))
    metadata['telegram_reply'] = telegram_reply
    await db.patch_display_metadata(row['id'], {'telegram_reply': telegram_reply})
    from xgent_app.visual_pages import deliver_reply_pages
    logger = ns['logger']
    for saved in turn.replies:
        record = await db.get_display_message(saved['record_id'])
        if record:
            try:
                await deliver_reply_pages(ns, context, record, saved)
            except Exception as exc:
                logger.warning(
                    '网页回复已保存，电报页面入口投递未完成：%s',
                    str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                )


async def finish_shared_presentation(ns: Dict[str, Any], context: Any, turn: Any):
    await ns['_sync_protocol_states'](context, terminal=True)
    if not turn.operations:
        return
    summary = turn.summary()
    last_reply = turn.replies[-1] if turn.replies else None
    publish_saved_reply = ns['publish_saved_reply']
    if last_reply and turn.last_record_id == last_reply['record_id']:
        last_reply['summary'] = summary
        await ns['_sync_presentation_footer'](context, last_reply['record_id'], None)
        await publish_saved_reply(context, last_reply['record_id'])
        return
    row_id, message = turn.last_record_id, turn.last_message
    if message is not None and getattr(message, 'media', False) and turn.folded:
        # A transport without caption editing still needs one readable terminal block.
        notice = turn.reason or '操作已结束。'
        note_presentation = {
            'version': 1,
            'mode': turn.mode,
            'kind': 'presentation_note',
            'summary': {**summary, 'reason': ''},
        }
        row_id = await ns['GlobalRecorder'].record(
            'presentation_note',
            'assistant',
            notice,
            chat_id=message.chat_id,
            metadata={'presentation': note_presentation},
        )
        with message_presentation({
            'kind': 'presentation_note',
            'mode': turn.mode,
            'telegram_display': {'text': notice, 'parse_mode': None},
        }), web_display_scope(build_web_display(notice, mode=turn.mode, presentation=note_presentation)):
            await ns['safe_send_message'](
                context,
                message.chat_id,
                html.escape(notice) + '\n<i>' + html.escape(summary_line({**summary, 'reason': ''})) + '</i>',
                parse_mode=constants.ParseMode.HTML,
            )
        await publish_saved_reply(context, row_id)
        return
    if row_id is None or message is None:
        return
    db = await ns['BotMemoryDB'].get_instance()
    row = await db.get_display_message(row_id)
    if row is None:
        return
    metadata = metadata_dict(row.get('metadata'))
    presentation = metadata.setdefault('presentation', {'version': 1, 'mode': turn.mode, 'kind': row['msg_type']})
    presentation['revision'] = int(presentation.get('revision', 0)) + 1
    presentation['summary'] = summary
    # A terminal status is sent before its record is saved. Bind that live slot
    # before editing the summary, so the durable snapshot updates the same row.
    if message.kind == row['msg_type'] and message.message_id is not None:
        message.record_id = row_id
        message.presentation_message_ids = [message.message_id]
        outbox = getattr(context.bot, 'outbox', None) or ns['get_web_outbox']()
        if outbox is not None:
            metadata['web_live'] = {
                'epoch': outbox.snapshot()['epoch'],
                'message_ids': message.presentation_message_ids,
            }
    if isinstance(metadata.get('ask_form'), dict) or getattr(turn, 'awaiting_input', False):
        await db.backfill_attachment_metadata(row_id, row.get('metadata'), metadata)
        await publish_saved_reply(context, row_id)
        return
    if turn.reason and row['msg_type'] == ns['MessageType'].AGENT_STATUS:
        presentation['summary'] = {**summary, 'reason': ''}
    if turn.folded and message.kind == row['msg_type']:
        base = message.base_text if 'html' in str(message.parse_mode).lower() else html.escape(message.base_text)
        display = base + '\n\n<i>' + html.escape(summary_line(presentation['summary'])) + '</i>'
        telegram_base = message.telegram_body if message.kind == 'agent_result' else base
        preview = ns['build_history_message'](
            {**row, 'metadata': metadata},
            ns['ArtifactManager'].ROOT_DIR,
            ns['AgentExecutor'].WORK_DIR,
        )
        with message_presentation({
            'kind': message.kind,
            'mode': turn.mode,
            'telegram_display': {'text': telegram_base, 'parse_mode': 'HTML'},
        }), web_display_scope(preview.get('web_display')):
            await ns['safe_edit_text'](
                message,
                display,
                parse_mode=constants.ParseMode.HTML,
                reply_markup=message.reply_markup,
            )
        metadata['display'] = {'content': display, 'parse_mode': 'HTML'}
    await db.backfill_attachment_metadata(row_id, row.get('metadata'), metadata)
    await publish_saved_reply(context, row_id, message if message.kind == row['msg_type'] else None)


def is_presentation_stop(ns: Dict[str, Any], button: Any) -> bool:
    action = str(button.callback_data or '')
    try:
        action = ns['CallbackDataStore'].get(action)
    except (ns['ConversationError'], ns['UiHistoryError']):
        pass
    return action == 'act_stop_generation' or action.startswith('act_stop_generation:')


async def clear_presentation_stops(ns: Dict[str, Any], context: Any):
    is_stop = ns['_is_presentation_stop']
    for message in list(context.bot.messages.values()):
        rows = getattr(message.reply_markup, 'inline_keyboard', ())
        kept = [row for row in rows if not any(is_stop(button) for button in row)]
        if len(kept) != len(rows):
            with contextlib.suppress(Exception):
                await context.bot.edit_message_reply_markup(
                    chat_id=message.chat_id,
                    message_id=message.message_id,
                    reply_markup=InlineKeyboardMarkup(kept) if kept else None,
                )
