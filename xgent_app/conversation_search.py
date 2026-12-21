"""Read-only, literal global search over saved conversations and visible messages.

No model context, attachment bytes, credentials or transient UI menus are indexed.
Use a separate SQLite reader so a cancelled/slow search never holds the bot writer.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from html.parser import HTMLParser
from pathlib import Path

from .ui_history import hide_audit_record


class SearchError(ValueError):
    pass


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.hidden += 1
        if tag in {'br', 'p', 'div', 'pre', 'blockquote', 'li', 'tr'}:
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in {'script', 'style'}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {'p', 'div', 'pre', 'blockquote', 'li', 'tr'}:
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


_DATA_URI = re.compile(r'data:[\w.+/-]+;base64,[A-Za-z0-9+/=]+', re.IGNORECASE)

SEARCHABLE_MSG_TYPES = (
    'user_text',
    'ai_reply',
    'user_file',
    'user_photo',
    'media_reply',
    'agent_result',
    'runtime_error',
)
_SEARCHABLE_SQL = ','.join(f"'{kind}'" for kind in SEARCHABLE_MSG_TYPES)
FTS_INDEX_VERSION = 1


def fts_phrase(folded_query: str) -> str:
    """Escape a casefolded query as an exact FTS5 trigram literal phrase."""
    return '"' + folded_query.replace('"', '""') + '"'


async def ensure_fts_index(conn) -> bool:
    """Create the FTS5 trigram index, dirty queue, state table and triggers if supported."""
    try:
        await conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS global_messages_fts "
            "USING fts5(body, tokenize='trigram')"
        )
    except sqlite3.OperationalError:
        return False

    await conn.execute(
        'CREATE TABLE IF NOT EXISTS global_messages_fts_dirty '
        '(msg_id INTEGER PRIMARY KEY)'
    )
    await conn.execute(
        'CREATE TABLE IF NOT EXISTS global_messages_fts_state '
        '(id INTEGER PRIMARY KEY CHECK (id = 1), '
        'version INTEGER NOT NULL DEFAULT 1, '
        'indexed_max_id INTEGER NOT NULL DEFAULT 0)'
    )
    await conn.execute(
        f'CREATE TRIGGER IF NOT EXISTS trg_global_messages_fts_ai '
        f'AFTER INSERT ON global_messages '
        f'WHEN NEW.msg_type IN ({_SEARCHABLE_SQL}) '
        f'BEGIN '
        f'INSERT OR REPLACE INTO global_messages_fts_dirty(msg_id) VALUES (NEW.id); '
        f'END'
    )
    await conn.execute(
        'CREATE TRIGGER IF NOT EXISTS trg_global_messages_fts_au '
        'AFTER UPDATE OF content, metadata, msg_type, role, withdrawn ON global_messages '
        'BEGIN '
        'INSERT OR REPLACE INTO global_messages_fts_dirty(msg_id) VALUES (NEW.id); '
        'END'
    )
    await conn.execute(
        'CREATE TRIGGER IF NOT EXISTS trg_global_messages_fts_ad '
        'AFTER DELETE ON global_messages '
        'BEGIN '
        'DELETE FROM global_messages_fts WHERE rowid = OLD.id; '
        'DELETE FROM global_messages_fts_dirty WHERE msg_id = OLD.id; '
        'END'
    )

    cur = await conn.execute(
        'SELECT version, indexed_max_id FROM global_messages_fts_state WHERE id = 1'
    )
    row = await cur.fetchone()
    await cur.close()
    if row is None or int(row[0]) != FTS_INDEX_VERSION:
        await conn.execute('DELETE FROM global_messages_fts')
        await conn.execute('DELETE FROM global_messages_fts_dirty')
        await conn.execute(
            'INSERT OR REPLACE INTO global_messages_fts_state(id, version, indexed_max_id) '
            'VALUES (1, ?, 0)',
            (FTS_INDEX_VERSION,),
        )
    return True


async def sync_fts_row(conn, row_id: int, msg_type: str, role: str, content: str,
                       raw_metadata, *, withdrawn: int = 0) -> None:
    """Synchronize a single newly written global_messages row into FTS5."""
    if not row_id or msg_type not in SEARCHABLE_MSG_TYPES:
        return
    body = '' if withdrawn else visible_text(msg_type, role, content, raw_metadata).casefold()
    try:
        # Ordering preserves read-snapshot monotonicity even outside explicit transactions:
        # row_id remains in global_messages_fts_dirty until global_messages_fts is updated.
        await conn.execute('DELETE FROM global_messages_fts WHERE rowid = ?', (row_id,))
        if body:
            await conn.execute(
                'INSERT INTO global_messages_fts(rowid, body) VALUES (?, ?)',
                (row_id, body),
            )
        await conn.execute(
            'DELETE FROM global_messages_fts_dirty WHERE msg_id = ?',
            (row_id,),
        )
        await conn.execute(
            f'UPDATE global_messages_fts_state SET indexed_max_id = ? '
            f'WHERE id = 1 AND indexed_max_id < ? '
            f'AND NOT EXISTS (SELECT 1 FROM global_messages '
            f'WHERE id > indexed_max_id AND id < ? AND msg_type IN ({_SEARCHABLE_SQL}))',
            (row_id, row_id, row_id),
        )
    except sqlite3.OperationalError:
        pass


async def sync_fts_dirty_batch(conn, *, batch_size: int = 500) -> int:
    """Drain up to batch_size dirty message IDs into global_messages_fts."""
    try:
        cur = await conn.execute(
            'SELECT msg_id FROM global_messages_fts_dirty ORDER BY msg_id ASC LIMIT ?',
            (int(batch_size),),
        )
        dirty_rows = await cur.fetchall()
        await cur.close()
    except sqlite3.OperationalError:
        return 0
    if not dirty_rows:
        return 0

    msg_ids = [int(r[0]) for r in dirty_rows]
    placeholders = ','.join('?' for _ in msg_ids)
    cur = await conn.execute(
        f'SELECT id, msg_type, role, content, metadata, withdrawn '
        f'FROM global_messages WHERE id IN ({placeholders})',
        msg_ids,
    )
    existing = {int(r[0]): r for r in await cur.fetchall()}
    await cur.close()

    to_delete = [(mid,) for mid in msg_ids]
    to_insert = []
    for mid in msg_ids:
        row = existing.get(mid)
        if row is None or row[5] or row[1] not in SEARCHABLE_MSG_TYPES:
            continue
        body = visible_text(row[1], row[2], row[3], row[4]).casefold()
        if body:
            to_insert.append((mid, body))

    await conn.executemany('DELETE FROM global_messages_fts WHERE rowid = ?', to_delete)
    if to_insert:
        await conn.executemany(
            'INSERT INTO global_messages_fts(rowid, body) VALUES (?, ?)',
            to_insert,
        )
    await conn.executemany('DELETE FROM global_messages_fts_dirty WHERE msg_id = ?', to_delete)
    return len(msg_ids)


async def sync_fts_backfill_batch(conn, *, batch_size: int = 2000) -> int:
    """Backfill up to batch_size rows beyond indexed_max_id into global_messages_fts."""
    try:
        cur = await conn.execute(
            'SELECT version, indexed_max_id FROM global_messages_fts_state WHERE id = 1'
        )
        state = await cur.fetchone()
        await cur.close()
    except sqlite3.OperationalError:
        return 0
    if state is None or int(state[0]) != FTS_INDEX_VERSION:
        return 0

    indexed_max_id = int(state[1])
    cur = await conn.execute(
        'SELECT id, msg_type, role, content, metadata, withdrawn '
        'FROM global_messages WHERE id > ? ORDER BY id ASC LIMIT ?',
        (indexed_max_id, int(batch_size)),
    )
    rows = await cur.fetchall()
    await cur.close()
    if not rows:
        return 0

    new_max_id = int(rows[-1][0])
    to_delete = []
    to_insert = []
    for row in rows:
        mid = int(row[0])
        if row[5] or row[1] not in SEARCHABLE_MSG_TYPES:
            continue
        body = visible_text(row[1], row[2], row[3], row[4]).casefold()
        to_delete.append((mid,))
        if body:
            to_insert.append((mid, body))

    if to_delete:
        await conn.executemany('DELETE FROM global_messages_fts WHERE rowid = ?', to_delete)
    if to_insert:
        await conn.executemany(
            'INSERT INTO global_messages_fts(rowid, body) VALUES (?, ?)',
            to_insert,
        )
    await conn.execute(
        'DELETE FROM global_messages_fts_dirty WHERE msg_id > ? AND msg_id <= ?',
        (indexed_max_id, new_max_id),
    )
    await conn.execute(
        'UPDATE global_messages_fts_state SET indexed_max_id = ? WHERE id = 1 AND indexed_max_id < ?',
        (new_max_id, new_max_id),
    )
    return len(rows)


def _fts_plan(conn: sqlite3.Connection, folded_query: str, snapshot: int):
    """Return (indexed_max_id, dirty_count) when FTS5 trigram pre-filtering can be used safely."""
    if len(folded_query) < 3 or '\x00' in folded_query:
        return None
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('global_messages_fts','global_messages_fts_dirty','global_messages_fts_state')"
        )
    }
    if len(tables) < 3:
        return None
    state = conn.execute(
        'SELECT version, indexed_max_id FROM global_messages_fts_state WHERE id = 1'
    ).fetchone()
    if state is None or int(state['version']) != FTS_INDEX_VERSION:
        return None
    indexed_max_id = int(state['indexed_max_id'])
    if snapshot > 0 and indexed_max_id <= 0:
        return None
    if snapshot - indexed_max_id > 5000:
        return None
    dirty_count = int(conn.execute('SELECT COUNT(*) FROM global_messages_fts_dirty').fetchone()[0])
    if dirty_count > 5000:
        return None
    return (indexed_max_id, dirty_count)


def visible_text(kind, role, content, raw_metadata):
    """Search displayed text/filenames, never JSON metadata or encoded payloads."""
    try:
        meta = json.loads(raw_metadata) if isinstance(raw_metadata, str) else raw_metadata
    except (ValueError, TypeError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    from .message_policy import record_policy
    if not record_policy({'msg_type': kind, 'role': role, 'metadata': meta}).allows('web'):
        return ''
    if (hide_audit_record({'msg_type': kind, 'content': content, 'metadata': meta})
            or meta.get('attachment_purpose') == 'configuration'):
        return ''
    text = str(content or '')
    if kind in {'user_file', 'user_photo'} and text.startswith(('[提供商配置文件]', '[黑名单文件]', '[记忆文件]')):
        return ''
    display = meta.get('display')
    html = False
    if isinstance(display, dict) and isinstance(display.get('content'), str):
        text = display['content']
        html = display.get('parse_mode') == 'HTML'
    presentation = meta.get('web_file_message')
    if role == 'user' and isinstance(presentation, dict) and isinstance(presentation.get('text'), str):
        text, html = presentation['text'], False
    if html or role != 'user' and re.search(r'</?(?:b|i|pre|code|blockquote|a)(?:\s|>)', text, re.IGNORECASE):
        parser = _PlainText()
        parser.feed(text)
        text = ''.join(parser.parts)
    names = []
    for key in ('attachments', 'server_uploads', 'display_media'):
        refs = meta.get(key)
        if isinstance(refs, list):
            for ref in refs:
                if isinstance(ref, dict):
                    names.extend(str(ref.get(field) or '') for field in ('name', 'filename', 'caption', 'path'))
    return ' '.join(_DATA_URI.sub('[文件数据]', text + ' ' + ' '.join(names)).split())


def _excerpt(text, query):
    folded = text.casefold()
    at = folded.find(query.casefold())
    # casefold can expand characters (Straße -> strasse); keep original offsets.
    if len(folded) != len(text):
        folded_end, position, original_start = at + len(query.casefold()), 0, None
        for index, char in enumerate(text):
            next_position = position + len(char.casefold())
            if original_start is None and next_position > at:
                original_start = index
            if next_position >= folded_end:
                at, end = original_start, index + 1
                break
            position = next_position
    else:
        end = at + len(query.casefold())
    start, stop = max(0, at - 55), min(len(text), max(end + 100, at + 150))
    return ('…' if start else '') + text[start:stop] + ('…' if stop < len(text) else ''), text[at:end]


def _options(data):
    query = str(data.get('q') or '').strip()
    if len(query) > 200:
        raise SearchError('搜索关键词最多 200 个字符，请缩短后重试。')
    archive, kind = str(data.get('archive') or 'all'), str(data.get('kind') or 'all')
    if archive not in {'all', 'active', 'archived'} or kind not in {'all', 'title', 'user', 'assistant', 'tool'}:
        raise SearchError('搜索筛选条件无效。')
    try:
        limit = min(50, max(1, int(data.get('limit') or 30)))
    except (TypeError, ValueError, OverflowError):
        raise SearchError('搜索分页大小无效。') from None
    fingerprint = hashlib.sha256(json.dumps([query, archive, kind], ensure_ascii=False).encode()).hexdigest()
    boundary, snapshot = None, None
    if data.get('cursor'):
        try:
            if len(str(data['cursor'])) > 4096:
                raise ValueError()
            value = json.loads(base64.urlsafe_b64decode(str(data['cursor'])))
            version, signature, snapshot, boundary = value
            if (version != 1 or signature != fingerprint or type(snapshot) is not int or snapshot < 0
                    or not isinstance(boundary, list) or len(boundary) != 3
                    or boundary[0] not in (0, 1) or type(boundary[1]) not in (int, float)
                    or not math.isfinite(boundary[1])
                    or not isinstance(boundary[2], str)):
                raise ValueError()
        except (ValueError, TypeError, KeyError, IndexError):
            raise SearchError('搜索游标无效或关键词已改变，请重新搜索。') from None
    return query, archive, kind, limit, fingerprint, snapshot, boundary


def _read(path, options, cancelled):
    query, archive, kind, limit, fingerprint, snapshot, boundary = options
    deadline = time.monotonic() + 20
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
    try:
        conn.row_factory = sqlite3.Row
        conn.set_progress_handler(lambda: int(cancelled.is_set() or time.monotonic() > deadline), 2000)
        conn.create_function('search_text', 4, visible_text, deterministic=True)
        conn.create_function('casefold', 1, lambda text: str(text or '').casefold(), deterministic=True)
        conn.execute('BEGIN')
        message_columns = {row[1] for row in conn.execute('PRAGMA table_info(global_messages)')}
        active_messages = ' AND m.withdrawn=0' if 'withdrawn' in message_columns else ''
        if snapshot is None:
            snapshot = conn.execute('SELECT COALESCE(MAX(id),0) FROM global_messages').fetchone()[0]
        scope = 's.deleting=0'
        if archive != 'all':
            scope += ' AND s.archived=' + ('1' if archive == 'archived' else '0')
        folded_query = query.casefold()
        fts_info = _fts_plan(conn, folded_query, snapshot) if kind != 'title' else None
        cte_parts, cte_params = [], []
        candidates, params = [], []
        if kind in {'all', 'title'}:
            candidates.append(f"""SELECT 0 rank,s.last_active timestamp,s.id result_key,s.id conversation_id,
                s.name conversation_name,s.archived,'title' kind,NULL message_key,'title' role,s.name text
                FROM chat_sessions s WHERE {scope}""")
        if kind != 'title':
            role = ''
            role_params = []
            if kind == 'tool':
                role = " AND m.msg_type='agent_result'"
            elif kind in {'user', 'assistant'}:
                role = " AND m.role=? AND m.msg_type!='agent_result'"
                role_params.append(kind)
            if fts_info is not None:
                indexed_max_id, dirty_count = fts_info
                phrase = fts_phrase(folded_query)
                if dirty_count == 0 and indexed_max_id >= snapshot:
                    params.append(phrase)
                    params.extend(role_params)
                    candidates.append(f"""SELECT 1 rank,m.timestamp,printf('%020d',m.id) result_key,s.id conversation_id,
                        s.name conversation_name,s.archived,'message' kind,'history:'||m.id message_key,
                        CASE WHEN m.msg_type='agent_result' THEN 'tool' ELSE m.role END role,
                        search_text(m.msg_type,m.role,m.content,m.metadata) text
                        FROM global_messages_fts f
                        CROSS JOIN global_messages m ON m.id=f.rowid
                        JOIN chat_sessions s ON m.session_id=s.id
                        WHERE f.global_messages_fts MATCH ?
                        AND {scope}{active_messages} AND m.id<={snapshot} {role}
                        AND m.msg_type IN ({_SEARCHABLE_SQL})""")
                else:
                    unions = ['SELECT rowid AS id FROM global_messages_fts WHERE global_messages_fts MATCH ?']
                    cte_params.append(phrase)
                    if dirty_count > 0:
                        unions.append('SELECT msg_id AS id FROM global_messages_fts_dirty')
                    if indexed_max_id < snapshot:
                        unions.append('SELECT id FROM global_messages WHERE id>? AND id<=?')
                        cte_params.extend([indexed_max_id, snapshot])
                    mat = 'AS MATERIALIZED' if sqlite3.sqlite_version_info >= (3, 35, 0) else 'AS'
                    cte_parts.append(f"fts_ids(id) {mat} ({' UNION '.join(unions)})")
                    params.extend(role_params)
                    candidates.append(f"""SELECT 1 rank,m.timestamp,printf('%020d',m.id) result_key,s.id conversation_id,
                        s.name conversation_name,s.archived,'message' kind,'history:'||m.id message_key,
                        CASE WHEN m.msg_type='agent_result' THEN 'tool' ELSE m.role END role,
                        search_text(m.msg_type,m.role,m.content,m.metadata) text
                        FROM fts_ids fi
                        CROSS JOIN global_messages m ON m.id=fi.id
                        JOIN chat_sessions s ON m.session_id=s.id
                        WHERE {scope}{active_messages} AND m.id<={snapshot} {role}
                        AND m.msg_type IN ({_SEARCHABLE_SQL})""")
            else:
                params.extend(role_params)
                candidates.append(f"""SELECT 1 rank,m.timestamp,printf('%020d',m.id) result_key,s.id conversation_id,
                    s.name conversation_name,s.archived,'message' kind,'history:'||m.id message_key,
                    CASE WHEN m.msg_type='agent_result' THEN 'tool' ELSE m.role END role,
                    search_text(m.msg_type,m.role,m.content,m.metadata) text
                    FROM global_messages m JOIN chat_sessions s ON m.session_id=s.id
                    WHERE {scope}{active_messages} AND m.id<={snapshot} {role}
                    AND m.msg_type IN ({_SEARCHABLE_SQL})""")
        where = 'instr(casefold(text),?)>0'
        params.append(folded_query)
        if boundary is not None:
            rank, timestamp, key = boundary
            where += ' AND (rank>? OR (rank=? AND (timestamp<? OR (timestamp=? AND result_key<?))))'
            params.extend([rank, rank, timestamp, timestamp, key])
        cte_parts.append('candidates AS (' + ' UNION ALL '.join(candidates) + ')')
        sql = 'WITH ' + ', '.join(cte_parts) + ' SELECT * FROM candidates WHERE ' + where
        rows = conn.execute(sql + ' ORDER BY rank,timestamp DESC,result_key DESC LIMIT ?', [*cte_params, *params, limit + 1]).fetchall()
        items = []
        for row in rows[:limit]:
            snippet, match = _excerpt(row['text'], query)
            items.append({key: row[key] for key in ('conversation_id', 'conversation_name', 'archived', 'kind', 'message_key', 'role', 'timestamp')}
                         | {'snippet': snippet, 'match': match})
        cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            cursor = base64.urlsafe_b64encode(json.dumps([1, fingerprint, snapshot,
                [last['rank'], last['timestamp'], last['result_key']]], separators=(',', ':')).encode()).decode()
        return {'items': items, 'next_cursor': cursor, 'query': query}
    except sqlite3.OperationalError as exc:
        if 'interrupt' in str(exc):
            raise SearchError('搜索耗时较长，请缩短关键词或筛选消息类型后重试。') from None
        raise SearchError('暂时无法读取搜索数据，请稍后重试。') from exc
    finally:
        conn.close()


async def global_search(conn, data):
    options = _options(data)
    if not options[0]:
        return {'items': [], 'next_cursor': None, 'query': ''}
    cursor = await conn.execute('PRAGMA database_list')
    databases = await cursor.fetchall()
    await cursor.close()
    path = next(row[2] for row in databases if row[1] == 'main')
    cancelled = threading.Event()
    try:
        return await asyncio.to_thread(_read, path, options, cancelled)
    finally:
        cancelled.set()
