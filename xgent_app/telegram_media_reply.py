"""One generated reply containing media and following prose, via the SDK request."""
from contextlib import ExitStack
from html import escape
from pathlib import Path

from .telegram_rich import render_rich, legacy_chunks


async def _attach_fallback_markup(bot, op, markup, routing, request_options):
    """When standard send_media_group cannot carry inline buttons, attach them to
    the round's reply message (falling back to a compact button prompt if needed)."""
    record_id = op.payload.get('fallback_markup_record_id')
    if isinstance(record_id, int):
        try:
            from .presentation import metadata_dict
            from .visual_pages import _merge_markup
            from .web_history import _section_ns
            ns = _section_ns()
            if ns:
                db = await ns['BotMemoryDB'].get_instance()
                row = await db.get_display_message(record_id)
                if row:
                    meta = metadata_dict(row.get('metadata'))
                    native_ids = (meta.get('telegram_native_parts') or {}).get('ids') or []
                    delivery_ids = (meta.get('telegram_delivery') or {}).get('ids') or []
                    target_mid = native_ids[-1] if native_ids else (delivery_ids[-1] if delivery_ids else None)
                    if target_mid:
                        cached_msg = getattr(bot, 'messages', {}).get(target_mid)
                        existing = cached_msg.get('reply_markup') if isinstance(cached_msg, dict) else getattr(cached_msg, 'reply_markup', None)
                        merged = _merge_markup(existing, getattr(markup, 'inline_keyboard', ()) or ())
                        if merged is not None:
                            await bot.edit_message_reply_markup(
                                chat_id=op.chat_id,
                                message_id=target_mid,
                                reply_markup=merged,
                                **request_options,
                            )
                            return None
        except Exception:
            pass
    sent = await bot.send_message(
        chat_id=op.chat_id,
        text='<i>点击下方按钮打开独立交互视图</i>',
        parse_mode='HTML',
        reply_markup=markup,
        **routing,
        **request_options,
    )
    return getattr(sent, 'message_id', None)


async def send(bot, op, extra, rich=True, markup=None):
    from telegram import InputFile, InputMediaPhoto, InputMediaDocument
    from .telegram_native import _unsupported
    artifacts = op.payload['artifacts']
    saved = op.payload.setdefault('_native_parts', [])
    routing = op.payload.get('kwargs') or {}
    routing = {key: value for key, value in {**extra, **routing}.items()
               if key in {'message_thread_id', 'disable_notification', 'protect_content', 'reply_parameters'}}
    request_options = {key: value for key, value in extra.items()
                       if key in {'read_timeout', 'write_timeout', 'connect_timeout', 'pool_timeout'}}
    editing = bool(op.payload.get('_edit'))
    keyboard = markup.to_dict() if hasattr(markup, 'to_dict') else markup
    has_prose = bool(op.payload.get('text') or op.payload.get('details_html'))
    if rich:
        groups, group, budget = [], [], 0
        for item in artifacts:
            cap_len = len(item.get('caption_html') or escape(str(item['path'])))
            size = cap_len + 180
            if group and (len(group) == 50 or budget+size > 24000):
                groups.append(group); group, budget = [], 0
            group.append(item); budget += size
        if group:
            groups.append(group)
        for index, group in enumerate(groups):
            if index < len(saved) and not editing:
                continue
            with ExitStack() as stack:
                data, media, figures = {'chat_id': op.chat_id, **routing}, [], []
                photos_only = True
                for n, artifact in enumerate(group):
                    path = Path(artifact['path']); name = 'file'+str(n); mid = 'm'+str(n)
                    photo = str(artifact.get('mime_type', '')).startswith('image/') and path.stat().st_size <= 10*1024*1024
                    kind = 'photo' if photo else 'document'
                    photos_only = photos_only and photo
                    data[name] = InputFile(stack.enter_context(path.open('rb')), filename=path.name, read_file_handle=False)
                    media.append({'id': mid, 'media': {'type': kind, 'media': 'attach://'+name}})
                    tag = '<img src="tg://photo?id='+mid+'"/>' if photo else '<tg-document src="tg://document?id='+mid+'"></tg-document>'
                    fig_cap = artifact.get('caption_html') or escape(str(path))
                    figures.append('<figure>'+tag+'<figcaption>'+fig_cap+'</figcaption></figure>')
                html = ('<tg-collage>'+''.join(figures)+'</tg-collage>' if len(figures)>1 and photos_only else ''.join(figures))
                if index == len(groups)-1 and has_prose:
                    prose = render_rich(op.payload.get('text') or '', details=op.payload.get('details_html'))
                    if len(html)+len(prose[0])<=32000:
                        html += prose.pop(0)
                    op.payload['_remaining_text'] = prose
                data['rich_message'] = {'html': html, 'media': media}
                if index == len(groups) - 1 and keyboard is not None and not op.payload.get('_remaining_text'):
                    data['reply_markup'] = keyboard
                try:
                    pages = op.payload.setdefault('_page_html', [])
                    if index < len(saved):
                        if index < len(pages) and pages[index] == html:
                            continue
                        data['message_id'] = saved[index]
                    result = await bot._post('editMessageText' if index < len(saved) else 'sendRichMessage', data, **request_options)
                except Exception as exc:
                    if not saved and _unsupported(exc):
                        return await send(bot, op, extra, rich=False, markup=markup)
                    raise
                if index >= len(saved):
                    saved.append(result['message_id'])
                while len(pages) <= index:
                    pages.append('')
                pages[index] = html
    else:
        op.payload['_fallback'] = True
        progress = int(op.payload.get('_media_sent', 0))
        while progress < len(artifacts):
            item = artifacts[progress]
            photo = str(item.get('mime_type', '')).startswith('image/') and Path(item['path']).stat().st_size<=10*1024*1024
            group = []
            for artifact in artifacts[progress:progress+10]:
                is_photo = str(artifact.get('mime_type', '')).startswith('image/') and Path(artifact['path']).stat().st_size<=10*1024*1024
                if is_photo != photo:
                    break
                group.append(artifact)
            is_last_batch = (progress + len(group)) >= len(artifacts)
            with ExitStack() as stack:
                items = []
                for a in group:
                    cap = a.get('caption') if a.get('caption') is not None else (str(a['path']) if len(str(a['path']))<=1000 else None)
                    item_kwargs = {'caption': cap}
                    if a.get('parse_mode'):
                        item_kwargs['parse_mode'] = a['parse_mode']
                    items.append((InputMediaPhoto if photo else InputMediaDocument)(
                        InputFile(stack.enter_context(Path(a['path']).open('rb')), read_file_handle=False),
                        **item_kwargs,
                    ))
                if len(items)>1:
                    messages = await bot.send_media_group(chat_id=op.chat_id, media=items, **routing, **request_options)
                else:
                    method = bot.send_photo if photo else bot.send_document
                    argument = {'photo' if photo else 'document': items[0].media}
                    single_extra = {'parse_mode': group[0]['parse_mode']} if group[0].get('parse_mode') else {}
                    if is_last_batch and keyboard is not None and not has_prose:
                        single_extra['reply_markup'] = markup
                    messages = [await method(chat_id=op.chat_id, **argument, caption=items[0].caption, **single_extra, **routing, **request_options)]
                saved.extend(message.message_id for message in messages)
            progress += len(group)
            op.payload['_media_sent'] = progress
            if is_last_batch and len(items) > 1 and keyboard is not None and not has_prose:
                extra_mid = await _attach_fallback_markup(bot, op, markup, routing, request_options)
                if extra_mid:
                    saved.append(extra_mid)
        if editing and op.payload.get('details_html'):
            op.payload['_remaining_text'] = [op.payload['details_html']]
        elif has_prose:
            op.payload.setdefault('_remaining_text', legacy_chunks(op.payload.get('text') or ''))
    remaining = op.payload.get('_remaining_text') or []
    position = len(groups) if rich else len(saved)
    while remaining:
        body = remaining[0]
        if body.strip():
            method = 'editMessageText' if rich and position < len(saved) else 'sendRichMessage' if rich else 'sendMessage'
            field = {'rich_message': {'html': body}} if rich else {'text': body, 'parse_mode': 'HTML'}
            data = {'chat_id': op.chat_id, **routing, **field}
            pages = op.payload.setdefault('_page_html', [])
            if rich and position < len(saved):
                data['message_id'] = saved[position]
                if position < len(pages) and pages[position] == body:
                    remaining.pop(0); position += 1; continue
            result = await bot._post(method, data, **request_options)
            if not rich or position >= len(saved):
                saved.append(result['message_id'])
            while len(pages) <= position:
                pages.append('')
            pages[position] = body
        remaining.pop(0)
        position += 1
    return saved[0] if saved else None
