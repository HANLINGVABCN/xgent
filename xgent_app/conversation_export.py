"""Authenticated browser download of scoped conversation archives (ZIP) and readable Markdown."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from .compression import _text, metadata_of
from .message_policy import new_policy, record_policy
from .presentation import reply_usage_facts, usage_line
from .readable_export import _arguments, _content, _messages, _result_state
from .ui_history import hide_audit_record


@dataclass(frozen=True)
class ConversationDownload:
    path: Optional[Path] = None
    filename: str = '系统记忆.zip'
    mime_type: str = 'application/zip'
    content: Optional[bytes] = None


def _safe_filename(name: str, fallback: str = 'conversation', suffix: str = '.md') -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', '_', str(name or '').strip()).strip(' .')
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip(' ._')
    return f'{cleaned}{suffix}'


def _format_local_time(ts: Any, tz: ZoneInfo) -> str:
    if type(ts) in {int, float} and math.isfinite(ts):
        try:
            return datetime.fromtimestamp(float(ts), tz).strftime('%Y-%m-%d %H:%M:%S')
        except (OverflowError, OSError, ValueError):
            pass
    return '时间未记录'


def _safe_fence(body: str, lang: str = '') -> str:
    runs = re.findall(r'`{3,}', body or '')
    fence = '`' * max(3, max((len(r) for r in runs), default=2) + 1)
    return f'{fence}{lang}\n{body}\n{fence}'


def _format_attachments(meta: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    seen = set()
    for key in ('attachments', 'server_uploads', 'display_media'):
        items = meta.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get('name') or item.get('filename') or '').strip()
            path = str(item.get('path') or '').strip()
            identity = path or name
            if not identity or identity in seen:
                continue
            seen.add(identity)
            kind = str(item.get('kind') or item.get('mime_type') or '').strip()
            meta_bits = [b for b in (kind, f'`{path}`' if path else '') if b]
            label = name or Path(path).name or '附件'
            lines.append(f"- 📎 **{label}**" + (f"（{' · '.join(meta_bits)}）" if meta_bits else ''))
    return lines


def render_conversation_markdown(
    session: Dict[str, Any],
    records: List[Dict[str, Any]],
    *,
    timezone_name: str = 'Asia/Shanghai',
) -> str:
    """Render visible conversation messages as clean, lossless human-readable Markdown."""
    tz = ZoneInfo(timezone_name)
    title = str(session.get('name') or '新对话').strip() or '新对话'
    cid = str(session.get('id') or '')
    exported_at = datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')

    visible_rows: List[Dict[str, Any]] = []
    for row in records:
        meta = metadata_of(row)
        kind = str(row.get('msg_type') or '')
        role = str(row.get('role') or '')
        policy = (
            record_policy({'msg_type': kind, 'role': role, 'metadata': meta})
            if 'message_policy' in meta
            else new_policy(kind, role, metadata=meta)
        )
        if kind != 'token_usage' and not policy.allows('web'):
            continue
        if hide_audit_record({'msg_type': kind, 'content': row.get('content'), 'metadata': meta}):
            continue
        if kind == 'agent_status':
            continue
        visible_rows.append(row)

    sections: List[str] = [
        f'# {title}',
        f'> 会话 ID：`{cid}` · 导出时间：{exported_at} ({timezone_name}) · 可见记录：{len(visible_rows)} 条',
        '---',
    ]

    role_headings = {
        'user': '👤 用户',
        'assistant': '🤖 AI 回复',
        'system': '⚙️ 系统',
    }

    for row in visible_rows:
        meta = metadata_of(row)
        kind = str(row.get('msg_type') or '')
        role = str(row.get('role') or '')
        ts_str = _format_local_time(row.get('timestamp'), tz)

        if kind == 'token_usage':
            facts = reply_usage_facts(meta, row=row)
            summary = usage_line(facts) if facts else str(row.get('content') or '').strip()
            if summary:
                sections.append(f'> 📊 Token 统计（{ts_str}）：{summary}')
            continue

        if kind == 'agent_result':
            heading = f'## 🛠️ 工具结果 · {ts_str}'
        elif kind == 'runtime_error':
            heading = f'## ⚠️ 运行错误 · {ts_str}'
        else:
            heading = f"## {role_headings.get(role, role or '消息')} · {ts_str}"

        block: List[str] = [heading]

        # Reply metadata (model / provider / tokens / timing)
        usage_meta = meta.get('token_usage') or meta.get('usage_facts') or (meta if meta.get('usage') else None)
        if usage_meta and kind in {'ai_reply', 'media_reply'}:
            facts = reply_usage_facts(usage_meta, row=row)
            if facts:
                block.append(f'> 📊 {usage_line(facts)}')
        elif isinstance(meta.get('ai_generation'), dict) and kind in {'ai_reply', 'media_reply'}:
            gen = meta['ai_generation']
            prov = gen.get('provider') or ''
            model = gen.get('model') or ''
            if prov or model:
                block.append(f"> 🤖 模型：{prov}{'/' if prov and model else ''}{model}")

        # Thinking collapsible block
        thinking = meta.get('thinking')
        if isinstance(thinking, dict) and isinstance(thinking.get('text'), str) and thinking['text'].strip():
            elapsed = thinking.get('elapsed_seconds')
            dur = f'（{elapsed:g}s）' if type(elapsed) in {int, float} and math.isfinite(elapsed) and elapsed >= 0 else ''
            block.append(f'<details>\n<summary>💭 思考过程{dur}</summary>\n\n{thinking["text"].strip()}\n\n</details>')

        # Main text body
        raw_content = str(row.get('content') or '')
        web_file_msg = meta.get('web_file_message')
        if role == 'user' and isinstance(web_file_msg, dict) and isinstance(web_file_msg.get('text'), str):
            body_text = web_file_msg['text']
        else:
            body_text = _text(raw_content)

        if kind == 'agent_result':
            op = (meta.get('presentation') or {}).get('operation') or {}
            op_label = op.get('label') or op.get('kind') or ''
            op_state = _result_state(row, {'native_result': meta.get('native_result') or {}})
            archive_path = meta.get('output_archive_path') or op.get('output_path') or ''
            meta_line = ' · '.join(bit for bit in (op_label, op_state, f'存档：`{archive_path}`' if archive_path else '') if bit)
            if meta_line:
                block.append(f'> {meta_line}')
            if body_text.strip():
                block.append(_safe_fence(body_text.rstrip(), 'text'))
        else:
            if body_text.strip():
                block.append(body_text.strip())

        # Native tool calls (if attached on assistant turn)
        calls: List[Dict[str, Any]] = []
        for msg in _messages(row):
            for call in msg.get('native_calls') or []:
                if isinstance(call, dict) and isinstance(call.get('name'), str):
                    calls.append(call)
        if calls:
            call_lines: List[str] = []
            for idx, call in enumerate(calls, 1):
                args_text = _arguments(call.get('arguments'))
                call_lines.append(f"### {idx}. `{call['name']}`\n\n{_safe_fence(args_text, 'text')}")
            block.append(
                f"<details>\n<summary>🔧 工具调用（{len(calls)} 项）</summary>\n\n"
                + '\n\n'.join(call_lines)
                + '\n\n</details>'
            )

        # Attachments & media references
        att_lines = _format_attachments(meta)
        if att_lines:
            block.append('\n'.join(att_lines))

        sections.append('\n\n'.join(block))

    return '\n\n'.join(sections).rstrip() + '\n'


async def export_conversation(namespace):
    _, bundle = await namespace['create_conversation_export']()
    return ConversationDownload(Path(bundle['archive_path']), filename='系统记忆.zip', mime_type='application/zip')


async def export_conversation_markdown(namespace, db, conversation_id: str) -> ConversationDownload:
    session = await db.get_session(conversation_id)
    if session is None or session.get('deleting'):
        raise ValueError('导出目标对话不存在')
    conn = await db._get_conn()
    cols = {row[1] for row in await (await conn.execute('PRAGMA table_info(global_messages)')).fetchall()}
    where = 'session_id=? AND withdrawn=0' if 'withdrawn' in cols else 'session_id=?'
    cur = await conn.execute(f'SELECT * FROM global_messages WHERE {where} ORDER BY id ASC', (conversation_id,))
    records = [dict(row) for row in await cur.fetchall()]
    await cur.close()
    tz_name = getattr(namespace.get('SelfTriggerManager'), 'DEFAULT_TIMEZONE', 'Asia/Shanghai')
    markdown = render_conversation_markdown(session, records, timezone_name=tz_name)
    short_id = conversation_id[:6]
    base_name = f"{session.get('name') or '新对话'}_{short_id}"
    return ConversationDownload(
        filename=_safe_filename(base_name, fallback=f'chat_{short_id}', suffix='.md'),
        mime_type='text/markdown; charset=utf-8',
        content=markdown.encode('utf-8'),
    )
