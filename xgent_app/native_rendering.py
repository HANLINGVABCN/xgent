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
    blocks = markdown_blocks(str(text)) if text else []
    from .web_history import _section_ns
    namespace = _section_ns()
    legacy = namespace['markdown_to_telegram_html'](str(text)) if namespace and text else html.escape(str(text or ''))
    tool_entries = []
    for call in calls:
        block = tool_calls.display_operation(call)
        if block['type']=='render':
            blocks.append(Block(text='渲染页面',inline=True));legacy+=('\n' if legacy else '')+'渲染页面';continue
        if block['type']=='over':
            continue
        name = 'file-x' if block['type'] == 'file_base64' else block['type'] + '-x'
        tool_entries.append((name, str(block.get('body') or ''), str(block.get('path') or '')))
    if len(tool_entries) == 1:
        name, body, path = tool_entries[0]
        preview, note = ProtocolParser._telegram_preview(body)
        snip = _one_line_preview(body, path, 42)
        snip_html = (' · <code>' + html.escape(snip) + '</code>') if snip else ''
        header = '<b>' + html.escape(name) + '</b> · ' + str(body.count('\n') + 1) + ' 行' + snip_html + '<br>'
        blocks.append(Block('blockquote', {'expandable': True}, children=[
            Block(text=header, inline=True), Block('code', children=[Block(text=preview, inline=True)]), Block(text=note, inline=True)]))
        legacy += ('\n' if legacy else '') + '<blockquote expandable>' + header.replace('<br>', '\n') + '<code>' + preview + '</code>' + note + '</blockquote>'
    elif len(tool_entries) >= 2:
        combined_lines = []
        unique_names = []
        for idx, (name, body, path) in enumerate(tool_entries, 1):
            if name not in unique_names:
                unique_names.append(name)
            snip = _one_line_preview(body, path, 64)
            combined_lines.append(f'{idx}. {name}' + (f'  {snip}' if snip else ''))
        combined_text = '\n'.join(combined_lines)
        preview, note = ProtocolParser._telegram_preview(combined_text)
        summary_names = ' / '.join(unique_names[:3]) + (' 等' if len(unique_names) > 3 else '')
        header = f'<b>⚙️ 已调用 {len(tool_entries)} 个操作 · {html.escape(summary_names)}</b><br>'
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
    parts = [prose_renderer(str(text))] if text else []
    rendered_calls = []
    for call in calls:
        try:
            block = tool_calls.display_operation(call)
            if block['type'] == 'over':
                continue
            body = str(block.get('body') or '')
            path = str(block.get('path') or '')
            icon, default_label = LABELS.get(block['type'], ('⚙️', call.get('name', '工具调用')))
            label = {'run': '执行命令', 'read': '读取文件'}.get(block['type'], default_label)
        except (KeyError, TypeError, ValueError):
            body = json.dumps(call.get('arguments') or {}, ensure_ascii=False, indent=2)
            path = ''
            icon, label = '⚙️', str(call.get('name') or '工具调用')
        matched = next((op for op in operations if op.get('native_call_id') == call.get('id')), None)
        raw_state = (matched or {}).get('state')
        state = {'pending': '准备执行', 'running': '执行中', 'success': '已完成',
                 'failed': '失败', 'stopped': '已停止'}.get(raw_state, '')
        badge = {'success': '✓', 'failed': '✗', 'running': '…', 'stopped': '⏹'}.get(raw_state, '·')
        rendered_calls.append((icon, label, state, badge, body, path))
    if len(rendered_calls) == 1:
        icon, label, state, _badge, body, path = rendered_calls[0]
        title = label + (' · ' + state if state else '')
        snip = _one_line_preview(body, path, 48)
        snip_part = (' · ' + html.escape(snip)) if snip else ''
        parts.append('<blockquote expandable data-compact="1"><b>' + html.escape(f'{icon} {title}') + '</b>'
            + snip_part + ' · ' + str(body.count('\n') + 1) + ' 行\n<pre>' + html.escape(body) + '</pre></blockquote>')
    elif len(rendered_calls) >= 2:
        summary_lines = []
        unique_labels = []
        for idx, (_icon, label, state, badge, body, path) in enumerate(rendered_calls, 1):
            if label not in unique_labels:
                unique_labels.append(label)
            snip = _one_line_preview(body, path, 64)
            st = f' ({state})' if state else ''
            summary_lines.append(f'{idx}. {badge} {label}{st}' + (f'  {snip}' if snip else ''))
        merged = '\n'.join(summary_lines)
        verb_summary = ' / '.join(unique_labels[:3]) + (' 等' if len(unique_labels) > 3 else '')
        parts.append('<blockquote expandable data-compact="1"><b>⚙️ ' + html.escape(verb_summary)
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
        reply.record_id = await ns['GlobalRecorder'].record_ai_reply(
            text, chat_id, provider=capture.session.provider_name, model=capture.session.model, metadata=metadata)
        if reply.record_id is None:
            raise ns['AttachmentContextError']('工具调用记录保存失败，未执行。')
        reply.recorded = True
    turn = ns['current_turn']()
    if turn and turn.active_reply is not None:
        turn.active_reply['native_calls'] = capture.calls
    display = {'version': 1, 'segments': segments(text, capture.calls), 'presentation_mode': 'folded'}
    hint = {'kind': 'ai_reply', 'mode': 'folded', 'native_calls': capture.calls, 'record_id': reply.record_id,
            'telegram_content': {'raw': text, 'complete': True, 'owner_id': getattr(msg, 'message_id', None)}}
    # The visible card is a projection. DB/model text remains the exact prose.
    legacy = '\n'.join(ns['markdown_to_telegram_html'](s['text']) if s['kind'] == 'markdown' else s['text']
                       for s in display['segments'])
    with message_presentation(hint), web_display_scope(display):
        await ns['finalize_html_response'](context, chat_id, msg, legacy, 3900)
    if artifacts:
        with ns['media_presentation_scope'](ns['build_media_presentation'](text, artifacts)):
            await ns['send_generated_media_artifacts'](context, chat_id, artifacts, caption=text)
    await ns['send_token_usage_message'](context, chat_id, usage_sink[0] if usage_sink else None,
        time.monotonic() - started, token_text_sink=token_sink)
    return tool_calls.ModelReply(text, capture)
