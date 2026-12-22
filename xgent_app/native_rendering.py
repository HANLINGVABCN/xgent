"""Display native calls using existing compact protocol cards and delivery IDs."""
from __future__ import annotations

import html
import json
import time

from . import tool_calls
from .web_display import web_block_html, web_display_scope
from .presentation import message_presentation
from .telegram_rich import Block, markdown_blocks, split_blocks, html_block
from .protocols import ProtocolParser


def _one_line_preview(body: str, path: str = '', limit: int = 48) -> str:
    raw = str(path or '').strip()
    if not raw:
        lines = [ln.strip() for ln in str(body or '').splitlines() if ln.strip()]
        raw = lines[0] if lines else ''
    raw = ' '.join(raw.split())
    if len(raw) > limit:
        return raw[:limit - 1] + '…'
    return raw


def rich_calls(text, calls, *, details=''):
    from .telegram_rich import _tables
    from .visual_pages import scan_pages, telegram_page_block
    from .web_history import _section_ns
    namespace = _section_ns()
    raw_text = str(text or '')
    blocks = []
    legacy_parts = []
    if raw_text:
        parts = scan_pages(raw_text)
        if any(part['kind'] != 'text' for part in parts):
            for part in parts:
                if part['kind'] == 'page':
                    summary = telegram_page_block(part)
                    blocks.append(html_block(summary))
                    legacy_parts.append(summary)
                elif part['text']:
                    blocks.extend(piece for block in markdown_blocks(part['text']) for piece in _tables(block))
                    rendered = (namespace['markdown_to_telegram_html'](part['text'])
                                if namespace else html.escape(part['text']))
                    if rendered.strip():
                        legacy_parts.append(rendered)
        else:
            blocks = [piece for block in markdown_blocks(raw_text) for piece in _tables(block)]
            legacy_parts.append(
                namespace['markdown_to_telegram_html'](raw_text) if namespace else html.escape(raw_text)
            )
    legacy = '\n'.join(legacy_parts)
    for call in calls:
        block = tool_calls.display_operation(call)
        if block['type']=='render':
            blocks.append(Block(text='渲染页面',inline=True));legacy+='\n渲染页面';continue
        if block['type']=='over':
            continue
        name = 'file-x' if block['type'] == 'file_base64' else block['type'] + '-x'
        body = block['body']
        preview, note = ProtocolParser._telegram_preview(body)
        header = '<b>' + html.escape(name) + '</b> · ' + str(body.count('\n') + 1) + ' 行<br>'
        blocks.append(Block('blockquote', {'expandable': True}, children=[
            Block(text=header, inline=True), Block('code', children=[Block(text=preview, inline=True)]), Block(text=note, inline=True)]))
        legacy += ('\n' if legacy else '') + '<blockquote expandable>' + header.replace('<br>', '\n') + '<code>' + preview + '</code>' + note + '</blockquote>'
    if details:
        blocks.append(html_block(details))
    fallback = namespace['split_html_for_telegram'](legacy or ' ', 3900) if namespace else split_blocks([Block(text=legacy, inline=True)], budget=3800)
    return split_blocks(blocks), fallback


def segments(text, calls, operations=()):
    from .visual_pages import display_parts
    values = display_parts(text) if text else []
    for call in calls:
        block = tool_calls.display_operation(call)
        if block['type']=='render':
            values.append({'kind':'html','text':'<span class="file-write-result">渲染页面</span>'});continue
        if block['type']=='over':
            continue
        matched = next((op for op in operations if op.get('native_call_id') == call['id']), None)
        from .command_output import command_descriptor
        info=command_descriptor(matched) if matched else None
        values.append({'kind': 'html', **({'command_info':info} if info else {}),'text': web_block_html(block['body'],
            protocol='file-x' if block['type'] == 'file_base64' else block['type'] + '-x',
            state=matched.get('state', 'pending') if matched else 'pending', path=block.get('path'),
            raw=json.dumps({'name': call['name'], 'arguments': call['arguments']}, ensure_ascii=False, indent=2),
            command_key='call:'+call['id'] if block['type'] in {'run','shell','stdin','shellkill'} else None)})
    return values


def cli_html(text, calls, prose_renderer, operations=()):
    """Render saved/native decisions for CLI without inventing reply prose."""
    from .presentation import LABELS
    from .visual_pages import scan_pages, telegram_page_block
    raw_text = str(text or '')
    parts = []
    if raw_text:
        page_parts = scan_pages(raw_text)
        if any(part['kind'] != 'text' for part in page_parts):
            rendered_pieces = []
            for part in page_parts:
                if part['kind'] == 'page':
                    rendered_pieces.append(telegram_page_block(part))
                elif part['text']:
                    chunk = prose_renderer(part['text'])
                    if chunk:
                        rendered_pieces.append(chunk)
            if rendered_pieces:
                parts.append('\n'.join(rendered_pieces))
        else:
            parts.append(prose_renderer(raw_text))
    rendered_calls = []
    for call in calls:
        try:
            block = tool_calls.display_operation(call)
            if block['type'] == 'over':
                continue
            btype = str(block.get('type') or '')
            body = str(block.get('body') or '')
            path = str(block.get('path') or '')
            _icon, default_label = LABELS.get(btype, ('•', call.get('name', '工具调用')))
            label = {'run': '执行命令', 'read': '读取文件'}.get(btype, default_label)
            icon = '•'
        except (KeyError, TypeError, ValueError):
            btype = ''
            body = json.dumps(call.get('arguments') or {}, ensure_ascii=False, indent=2)
            path = ''
            icon, label = '•', str(call.get('name') or '工具调用')
        matched = next((op for op in operations if op.get('native_call_id') == call.get('id')), None)
        raw_state = (matched or {}).get('state')
        elapsed = (matched or {}).get('elapsed_seconds')
        state = {'pending': '准备执行', 'running': '执行中', 'success': '已完成',
                 'failed': '失败', 'stopped': '已停止'}.get(raw_state, '')
        badge = {'success': '✓', 'failed': '✗', 'running': '…', 'stopped': '■'}.get(raw_state, '·')
        rendered_calls.append((btype, icon, label, state, badge, body, path, elapsed))
    ops_meta = [
        {
            'kind': btype,
            'label': label,
            'state': state,
            'badge': badge,
            'preview': _one_line_preview(body, path, 64),
            'body': body[:16384],
            'path': path,
            **({'elapsed': elapsed} if isinstance(elapsed, (int, float)) else {}),
        }
        for btype, _icon, label, state, badge, body, path, elapsed in rendered_calls
    ]
    ops_attr = (
        ' data-ops="' + html.escape(json.dumps(ops_meta, ensure_ascii=False), quote=True) + '"'
        if ops_meta else ''
    )
    if len(rendered_calls) == 1:
        _btype, icon, label, state, _badge, body, path, _elapsed = rendered_calls[0]
        title = label + (' · ' + state if state else '')
        snip = _one_line_preview(body, path, 48)
        snip_part = (' · ' + html.escape(snip)) if snip else ''
        parts.append(f'<blockquote expandable data-compact="1"{ops_attr}><b>' + html.escape(f'{icon} {title}') + '</b>'
            + snip_part + ' · ' + str(body.count('\n') + 1) + ' 行\n<pre>' + html.escape(body) + '</pre></blockquote>')
    elif len(rendered_calls) >= 2:
        summary_lines = []
        unique_labels = []
        for idx, (_btype, _icon, label, state, badge, body, path, _elapsed) in enumerate(rendered_calls, 1):
            if label not in unique_labels:
                unique_labels.append(label)
            snip = _one_line_preview(body, path, 64)
            st = f' ({state})' if state else ''
            summary_lines.append(f'{idx}. {badge} {label}{st}' + (f'  {snip}' if snip else ''))
        merged = '\n'.join(summary_lines)
        verb_summary = ' / '.join(unique_labels[:3]) + (' 等' if len(unique_labels) > 3 else '')
        parts.append(f'<blockquote expandable data-compact="1"{ops_attr}><b>• ' + html.escape(verb_summary)
            + ' · ' + str(len(rendered_calls)) + ' 个操作</b> · '
            + str(len(summary_lines)) + ' 行\n<pre>' + html.escape(merged) + '</pre></blockquote>')
    return '\n'.join(parts)


async def finish(ns, context, chat_id, msg, reply, text, usage_sink, started, token_sink, *, renderer=None):
    capture = tool_calls.current_response()
    capture.finalize()
    capture.text = str(text)
    reply.native_capture = capture
    if renderer:
        await renderer.cancel()
    text, artifacts = await reply.prepare(str(text))
    capture.text = text
    if not reply.recorded:
        metadata = {**tool_calls.metadata(capture, text), **ns['live_reply_metadata'](reply)}
        if getattr(reply, 'pages', None):
            metadata['rendered_pages'] = reply.pages
        reply.record_id = await ns['GlobalRecorder'].record_ai_reply(
            text, chat_id, provider=capture.session.provider_name, model=capture.session.model, metadata=metadata)
        if reply.record_id is None:
            raise ns['AttachmentContextError']('工具调用记录保存失败，未执行。')
        reply.recorded = True
    elif reply.record_id is not None:
        db = await ns['BotMemoryDB'].get_instance()
        await db.patch_display_metadata(reply.record_id, tool_calls.metadata(capture, text))
    turn = ns['current_turn']()
    if turn and turn.active_reply is not None:
        turn.active_reply['native_calls'] = capture.calls
    display = {'version': 1, 'segments': segments(text, capture.calls), 'presentation_mode': 'folded'}
    hint = {'kind': 'ai_reply', 'mode': 'folded', 'native_calls': capture.calls, 'record_id': reply.record_id,
            'telegram_content': {'raw': text, 'complete': True, 'owner_id': getattr(msg, 'message_id', None)}}
    # The visible card is a projection. DB/model text remains the exact prose.
    from .visual_pages import telegram_page_summary
    legacy_parts = []
    for s in display['segments']:
        if s.get('visual_index') is not None:
            legacy_parts.append(telegram_page_summary({
                'format': s.get('visual_format'),
                'title': s.get('visual_title'),
                'source': s.get('visual_source'),
            }, pending=bool(s.get('visual_pending'))))
        elif s['kind'] == 'markdown':
            legacy_parts.append(ns['markdown_to_telegram_html'](s['text']))
        else:
            legacy_parts.append(s['text'])
    legacy = '\n'.join(legacy_parts)
    with message_presentation(hint), web_display_scope(display):
        await ns['finalize_html_response'](context, chat_id, msg, legacy, 3900)
    if artifacts:
        with ns['media_presentation_scope'](ns['build_media_presentation'](text, artifacts)):
            await ns['send_generated_media_artifacts'](context, chat_id, artifacts, caption=text)
    await ns['send_token_usage_message'](context, chat_id, usage_sink[0] if usage_sink else None,
        time.monotonic() - started, token_text_sink=token_sink)
    return tool_calls.ModelReply(text, capture)
