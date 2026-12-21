# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

import inspect
from contextvars import ContextVar
from xgent_app.conversation_store import ConversationStore
from xgent_app.conversations import current_scope, advance_generation, ConversationError, ConversationScope, bind_conversation
from xgent_app.ui_history import (
    UiHistoryError, UiHistorySnapshot, hide_audit_record,
    is_hidden_telegram_shell_ui, ui_record, EXPIRED, CHANGED,
)
from xgent_app.data_lock import DataLease
from xgent_app.db_channel_ops import ChannelOpsStoreMixin
from xgent_app.db_compression import CompressionStoreMixin
from xgent_app.db_config_providers import ConfigProvidersStoreMixin
from xgent_app.db_schema import SchemaBootstrapMixin
from xgent_app.db_triggers import TriggerStoreMixin


class BotMemoryDB(
    SchemaBootstrapMixin,
    CompressionStoreMixin,
    ChannelOpsStoreMixin,
    ConfigProvidersStoreMixin,
    TriggerStoreMixin,
    ConversationStore,
):
    """Bot的永久记忆系统 - 异步SQLite + 连接池"""

    _ns = globals()
    _instance = None
    _lock = None  # 延迟创建，避免事件循环问题
    
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._fresh_database = not os.path.exists(db_path)
        self._connection: Optional[aiosqlite.Connection] = None
        self._writer_connection: Optional[aiosqlite.Connection] = None
        self._active_writer = ContextVar('xgent_database_writer', default=None)
        self._connection_lock = asyncio.Lock()
        # 写连接由这把锁串行化；普通历史读取使用独立连接。
        # 事务内部的读取保留写连接绑定，其他任务不会读到未提交的变化。
        self._write_lock = asyncio.Lock()
        self._initialized = False
        self._data_lease = None
        # 内存缓存
        self._config_cache: Dict[str, Any] = {}
        self._providers_cache: Optional[Dict] = None
        self._cache_dirty = False

    @contextlib.asynccontextmanager
    async def _transaction(self):
        """持写锁的显式事务：整段串行化，保证不会混入其他协程的写。"""
        async with self._write_lock:
            conn = await self._get_writer_conn()
            token = self._active_writer.set((asyncio.current_task(), conn))
            try:
                # Cancellation can arrive after SQLite starts BEGIN but before
                # aiosqlite delivers its result; that path must also roll back.
                await conn.execute('BEGIN IMMEDIATE')
                yield conn
                await conn.commit()
            except BaseException:
                try:
                    rollback = asyncio.create_task(conn.rollback())
                    while not rollback.done():
                        try:
                            await asyncio.shield(rollback)
                        except asyncio.CancelledError:
                            continue
                    rollback.result()
                except Exception as rollback_err:
                    logger.error(f"事务回滚失败: {rollback_err}")
                raise
            finally:
                self._active_writer.reset(token)

    @contextlib.asynccontextmanager
    async def _write(self):
        """单语句写：持锁即可，自动提交模式下每条语句自成事务。"""
        async with self._write_lock:
            conn = await self._get_writer_conn()
            token = self._active_writer.set((asyncio.current_task(), conn))
            try:
                yield conn
            finally:
                self._active_writer.reset(token)
    
    @classmethod
    async def get_instance(cls) -> 'BotMemoryDB':
        if cls._lock is None:
            cls._lock = asyncio.Lock()
        async with cls._lock:
            if cls._instance is None:
                cls._instance = BotMemoryDB(BotConfig.DB_FILE)
                try:
                    await cls._instance._init_db()
                except BaseException:
                    await cls._instance.close()
                    cls._instance = None
                    raise
            return cls._instance
    
    async def _get_conn(self) -> aiosqlite.Connection:
        active = self._active_writer.get()
        if active is not None and active[0] is asyncio.current_task():
            return active[1]
        # 热路径直接复用连接，避免每次真实 SQL 前额外执行 SELECT 1。
        connection = self._connection
        if connection is not None:
            return connection

        async with self._connection_lock:
            connection = self._connection
            if connection is not None:
                return connection

            if self.db_path != ':memory:':
                self._data_lease = DataLease(os.path.dirname(os.path.abspath(self.db_path)))
                if not self._data_lease.acquire():
                    raise RuntimeError('数据目录正在维护，暂不能打开数据库。')
            try:
                connection = await aiosqlite.connect(self.db_path, isolation_level=None)
            except BaseException:
                if self._data_lease is not None:
                    self._data_lease.release()
                raise
            try:
                connection.row_factory = aiosqlite.Row
                # WAL 提升读写并发；busy_timeout 避免短暂写锁直接报错。
                await connection.execute("PRAGMA journal_mode=WAL")
                await connection.execute("PRAGMA synchronous=NORMAL")
                await connection.execute("PRAGMA cache_size=10000")
                await connection.execute("PRAGMA temp_store=MEMORY")
                await connection.execute("PRAGMA busy_timeout=5000")
                # 注意：这里刻意没有开启 PRAGMA foreign_keys。表里声明的
                # FOREIGN KEY 目前不生效，开启会让历史库中已存在的孤儿行相关
                # 写入开始报错，需要配套的数据清理和回归测试再动。
            except Exception:
                await connection.close()
                if self._data_lease is not None:
                    self._data_lease.release()
                raise

            self._connection = connection
            return connection

    async def _get_writer_conn(self) -> aiosqlite.Connection:
        # A history cursor may hold an old WAL snapshot while another process
        # commits. It must never be upgraded to a write transaction (SQLITE_BUSY_SNAPSHOT).
        # Transaction-local reads still use this writer through _active_writer.
        reader = await self._get_conn()
        if self.db_path == ':memory:':
            return reader
        if self._writer_connection is not None:
            return self._writer_connection
        connection = await aiosqlite.connect(self.db_path, isolation_level=None)
        try:
            connection.row_factory = aiosqlite.Row
            await connection.execute('PRAGMA busy_timeout=5000')
            await connection.execute('PRAGMA synchronous=NORMAL')
            await connection.execute('PRAGMA cache_size=10000')
            await connection.execute('PRAGMA temp_store=MEMORY')
        except BaseException:
            await connection.close()
            raise
        self._writer_connection = connection
        return connection

    async def _init_db(self):
        """保留于本命名空间的薄入口，确保测试向 `BotMemoryDB._init_db.__globals__` 注入的符号可见。"""
        return await super()._init_db()

    # --- 全局消息记录（仅全局模式使用）---
    async def record_global_message(self, chat_id: int, user_id: int, msg_type: str,
                                     role: str, content: str, session_id: Optional[str] = None,
                                     metadata: Optional[Dict[str, Any]] = None,
                                     stop_event: Optional[asyncio.Event] = None) -> Optional[int]:
        """记录一条全局消息，返回新行 rowid（供 token 统计双写关联去重）。"""
        title_changed = False
        compression = (metadata or {}).get('compression_job_id')
        ui_scoped = metadata is not None and 'ui_generation' in metadata
        auto_title = msg_type == 'user_text' and role == 'user' and not str(content).startswith(('[后台任务结果]', '[用户已取消表单]', '/'))
        async with (self._transaction() if compression or ui_scoped or auto_title else self._write()) as conn:
            try:
                session_id = await self._validate_conversation_write(conn, session_id)
            except ConversationError as exc:
                if ui_scoped:
                    raise UiHistoryError(EXPIRED) from exc
                raise
            if metadata and ('attachments' in metadata or 'attachment_generation' in metadata or ui_scoped):
                generation = await self._conversation_generation(conn)
                if ui_scoped and metadata['ui_generation'] != generation:
                    raise UiHistoryError(EXPIRED)
                if metadata.get('attachment_generation', generation) != generation:
                    raise ValueError("对话已在附件处理期间清空，旧附件未关联到新对话。")
            if compression:
                from xgent_app.compression import CompressionError
                entry = await self._require_compression_job(conn, compression, metadata.get('compression_attempt'))
                if entry.get('version', 1) >= 3:
                    raise CompressionError('新版压缩只能通过原子提交接口保存完整摘要。')
                if entry['status'] != 'running':
                    raise CompressionError('恢复任务已结束，本次未重复写入回复。')
                if metadata.get('compression_complete') and stop_event is not None and stop_event.is_set():
                    raise CompressionError('用户已停止恢复，未登记为完整压缩结果。')
            now = time.time()
            row_id = await self._insert_global_record(
                conn, chat_id, user_id, msg_type, role, content, now, session_id, metadata,
            )
            if auto_title:
                # Persist the first real prompt as a compact title, without another
                # model call. Custom names win; compression/clearing retains it.
                title = ' '.join(str(content or '').split()).strip()
                if title:
                    title = title[:32] + ('…' if len(title) > 32 else '')
                    changed = await conn.execute("UPDATE chat_sessions SET name=?,title_auto_pending=0 WHERE id=? AND title_auto_pending=1 AND archived=0",
                                                 (title, session_id))
                    title_changed = changed.rowcount > 0
                    if title_changed:
                        await self._bump_conversation_revision(conn)
            if compression:
                await conn.execute('''
                    INSERT INTO chat_messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)
                ''', (session_id, role, content, now))
                await conn.execute('UPDATE chat_sessions SET last_active = ? WHERE id = ?', (now, session_id))
                if metadata.get('compression_complete'):
                    entry.update(status='completed', summary=content, response_row_id=row_id, completed_at=now, error='')
                    await self._save_compression_job(conn, entry)
                    await self._update_compression_notice(conn, entry)
                    if stop_event is not None and stop_event.is_set():
                        raise CompressionError('用户已停止恢复，未登记为完整压缩结果。')
        if title_changed:
            from xgent_app.conversations import refresh_scope_name, notify_conversation_metadata
            refresh_scope_name(title)
            await notify_conversation_metadata(self)
        return row_id

    @staticmethod
    async def _insert_global_record(conn, chat_id, user_id, msg_type, role, content, timestamp, session_id, metadata):
        from xgent_app.conversation_branching import active_turn_id
        from xgent_app.conversation_search import sync_fts_row
        from xgent_app.message_policy import stamp_record_metadata
        metadata = stamp_record_metadata(msg_type, role, metadata)
        metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata else None
        cursor = await conn.execute('''
            INSERT INTO global_messages (chat_id, user_id, msg_type, role, content, timestamp, session_id, metadata, turn_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (chat_id, user_id, msg_type, role, content, timestamp, session_id,
              metadata_json, active_turn_id()))
        row_id = cursor.lastrowid
        await sync_fts_row(conn, row_id, msg_type, role, content, metadata_json, withdrawn=0)
        return row_id

    # --- token 用量统计（独立表，/stats 数据源）---
    async def add_token_stat(self, model: str, usage: Dict[str, Any],
                             ts: float, source_rowid: Optional[int] = None) -> None:
        """写入一条 token 用量统计。INSERT OR IGNORE 靠 UNIQUE(source_rowid) 去重。"""
        async with self._write() as conn:
            await conn.execute('''
                INSERT OR IGNORE INTO token_usage_stats
                (ts, model, input_tokens, output_tokens, cached_tokens,
                 reasoning_tokens, visible_output_tokens, total_tokens, source_rowid)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                ts, model or '',
                int(usage.get('input_tokens') or 0),
                int(usage.get('output_tokens') or 0),
                int(usage.get('cached_tokens') or 0),
                int(usage.get('reasoning_tokens') or 0),
                int(usage.get('visible_output_tokens') or 0),
                int(usage.get('total_tokens') or 0),
                source_rowid,
            ))

    async def get_token_stats(self, start_ts: Optional[float] = None,
                              end_ts: Optional[float] = None,
                              limit: int = 200000) -> List[Dict]:
        """读取 token 用量统计行（升序），字段与旧 /stats 记录结构一致。"""
        conn = await self._get_conn()
        conditions, params = [], []
        if start_ts is not None:
            conditions.append('ts >= ?')
            params.append(start_ts)
        if end_ts is not None:
            conditions.append('ts <= ?')
            params.append(end_ts)
        where = f'WHERE {" AND ".join(conditions)}' if conditions else ''
        cursor = await conn.execute(
            f'SELECT ts, model, input_tokens, output_tokens, cached_tokens, '
            f'reasoning_tokens, visible_output_tokens, total_tokens '
            f'FROM token_usage_stats {where} ORDER BY ts LIMIT ?',
            (*params, limit)
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    
    async def get_global_messages(self, limit: int = 50,
                                   include_types: Optional[List[str]] = None, *, active_context: bool = False) -> List[Dict]:
        """读取完整会话记录；active_context 只读当前有效范围（含 UI 类型记录）。"""
        conn = await self._get_conn()
        start = await self._context_start(conn) if active_context else 0
        
        if include_types:
            placeholders = ','.join('?' * len(include_types))
            query = f'''
                SELECT msg_type, role, content, timestamp, session_id, metadata 
                FROM global_messages
                WHERE session_id = ? AND id>=? AND withdrawn=0 AND msg_type IN ({placeholders})
                ORDER BY timestamp DESC LIMIT ?
            '''
            cursor = await conn.execute(query, (self._conversation_id(), start, *include_types, limit))
        else:
            cursor = await conn.execute('''
                SELECT msg_type, role, content, timestamp, session_id, metadata 
                FROM global_messages WHERE session_id = ? AND id>=? AND withdrawn=0
                ORDER BY timestamp DESC LIMIT ?
            ''', (self._conversation_id(), start, limit,))
        
        rows = await cursor.fetchall()
        messages = [dict(row) for row in reversed(rows)]
        return [
            msg for msg in messages
            if not is_redundant_agent_command_record(msg.get('msg_type'), msg.get('content'))
        ]
    
    async def get_conversation_messages(self, limit: int = 50, *, before_record_id=None) -> List[Dict]:
        """获取所有消息（用于AI上下文）- 包含对话和系统操作"""
        if limit <= 0:
            return []
        # Filter before applying the model-message limit: UI rows do not consume it.
        conn = await self._get_conn()
        start = await self._context_start(conn)
        if before_record_id is None:
            upper = await conn.execute('SELECT COALESCE(MAX(id),0)+1 FROM global_messages WHERE session_id=?',
                                       (self._conversation_id(),))
            before_record_id = (await upper.fetchone())[0]
            await upper.close()
        cursor = await conn.execute("SELECT id, role, content, timestamp, msg_type, metadata "
                                    "FROM global_messages WHERE session_id = ? AND withdrawn=0 AND id >= ? AND id<? "
                                    "ORDER BY timestamp DESC, id DESC",
                                    (self._conversation_id(), start, before_record_id))
        entries = []
        try:
            while len(entries) < limit:
                rows = await cursor.fetchmany(max(128, min(limit, 1024)))
                if not rows:
                    break
                for row in rows:
                    messages = self.conversation_records_to_messages([row])
                    entries.extend((row['timestamp'], row['id'], index, messages[index])
                                   for index in reversed(range(len(messages))))
                    if len(entries) >= limit:
                        break
        finally:
            await cursor.close()
        entries = list(reversed(entries[:limit]))
        from xgent_app.native_history import message_groups
        groups = message_groups([entry[3] for entry in entries])
        if not groups:
            return [entry[3] for entry in entries]
        linked = {}
        checked = set()
        while groups - checked:
            wanted = sorted(groups - checked)
            checked.update(wanted)
            # Fixed metadata paths only. Complete the selected response's calls
            # and all result fragments, without reading other chats or later rows.
            cursor = await conn.execute('''
                WITH wanted AS (
                    SELECT json_extract(value,'$[0]') run, json_extract(value,'$[1]') response FROM json_each(?)
                )
                SELECT DISTINCT g.id, g.role, g.content, g.timestamp, g.msg_type, g.metadata
                FROM global_messages g
                JOIN json_each(CASE WHEN json_valid(g.metadata) THEN g.metadata ELSE '{}' END,
                               '$.model_context.messages') m
                WHERE g.session_id=? AND g.withdrawn=0 AND g.id>=? AND g.id<? AND m.type='object'
                  AND EXISTS (
                    SELECT 1 FROM wanted w WHERE
                      (json_extract(m.value,'$.native_result.run_id')=w.run AND
                       json_extract(m.value,'$.native_result.response_id')=w.response)
                      OR EXISTS (SELECT 1 FROM json_each(m.value,'$.native_calls') c WHERE c.type='object'
                           AND json_extract(c.value,'$.run_id')=w.run AND json_extract(c.value,'$.response_id')=w.response)
                  )
                ORDER BY g.timestamp, g.id
            ''', (json.dumps(wanted), self._conversation_id(), start, before_record_id))
            try:
                while rows := await cursor.fetchmany(128):
                    for row in rows:
                        if row['id'] not in linked:
                            messages = self.conversation_records_to_messages([row])
                            linked[row['id']] = [(row['timestamp'], row['id'], index, message)
                                                  for index, message in enumerate(messages)]
                            groups.update(message_groups(messages))
            finally:
                await cursor.close()
        if start != await self._context_start(conn):
            raise AttachmentContextError('对话上下文已变化，请重新发起请求。')
        completed = [entry for entry in entries if entry[1] not in linked]
        completed.extend(entry for values in linked.values() for entry in values)
        completed.sort(key=lambda entry: entry[:3])
        return [entry[3] for entry in completed]

    @staticmethod
    def conversation_records_to_messages(rows, *, include_all: bool = False) -> List[Dict]:
        from xgent_app.compression import metadata_of
        from xgent_app.message_policy import record_policy

        # 转换格式，系统操作转为 user 角色以便 AI 理解
        result = []
        for row in rows:
            msg = dict(row)
            metadata = metadata_of(msg)
            if not include_all and not record_policy(msg).model_context:
                continue
            if not include_all and (metadata.get('ui_audit') or metadata.get('ui_only') or msg.get('msg_type') in {'button_click', 'command', 'management_input'}):
                continue
            if not include_all and (metadata.get('model_context_superseded') or msg.get('msg_type') == 'presentation_note'):
                continue
            if not include_all and metadata.get('model_context') is not None:
                from xgent_app.tool_context import messages_from_metadata
                result.extend(messages_from_metadata(metadata, msg.get('id')))
                continue
            if not include_all and metadata.get('compression_auxiliary'):
                continue
            msg_type = msg.get('msg_type')
            if msg_type == 'runtime_error':
                from xgent_app.error_reporting import context_error_text
                result.append({'role': 'assistant', 'content': context_error_text(msg['content'])})
                continue
            if not include_all and is_redundant_agent_command_record(msg_type, msg.get('content')):
                continue
            # token 用量提示是给用户看的 UI 信息，不喂给模型，否则「↑ N tokens」这类
            # 文本会混进上下文污染对话。
            if not include_all and msg_type == MessageType.TOKEN_USAGE:
                continue
            # 轮次状态行（✅ Agent 第 N 轮…）同理：纯 UI，不进上下文。
            if not include_all and msg_type == MessageType.AGENT_STATUS:
                continue
            
            # 系统操作以 system 角色注入（OpenAI 格式原样支持；Gemini/Claude 在各自构建器里降级为 user），
            # 避免系统旁白伪装成用户消息、破坏对话轮换结构
            if msg_type == MessageType.SYSTEM_OP:
                result.append({
                    'role': 'system',
                    'content': f"[系统操作] {msg['content']}"
                })
            elif msg_type == MessageType.BUTTON_CLICK:
                result.append({
                    'role': 'user', 
                    'content': f"[操作] {msg['content']}"
                })
            elif msg_type == MessageType.COMMAND:
                # 命令是系统执行的，不是用户打在聊天框里的话。不加标记时，
                # 它和紧随其后的普通消息在上下文里看起来像被拼在一起，
                # 模型会误读成"用户把命令和闲话黏成一条发出"。
                result.append({
                    'role': 'user',
                    'content': f"[命令] {msg['content']}"
                })
            elif msg_type == MessageType.AGENT_CMD:
                result.append({
                    'role': 'user',
                    'content': f"[Agent执行] {msg['content']}"
                })
            elif msg_type == MessageType.AGENT_RESULT:
                result.append({
                    'role': 'user',
                    'content': f"[系统结果] {msg['content']}"
                })
            elif msg_type == MessageType.MEDIA_REPLY:
                result.append({
                    'role': 'user',
                    'content': f"[外部媒体模块回复] {msg['content']}"
                })
            else:
                result.append({
                    'role': msg['role'],
                    'content': msg['content']
                })
        
        return result

    async def get_attachment_records(self) -> List[Dict]:
        """所有未清空的上传和生成图片记录，不受普通对话窗口限制。"""
        from xgent_app.attachments import is_attachment_record

        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT id, chat_id, msg_type, role, content, timestamp, metadata FROM global_messages
            WHERE session_id = ? AND withdrawn=0 AND id >= (SELECT context_start_record_id FROM chat_sessions WHERE id=global_messages.session_id) AND ((role = 'user' AND msg_type IN (?, ?))
               OR (role = 'assistant' AND msg_type = ?)
               OR (role = 'media_module' AND msg_type = ?))
            ORDER BY id
        ''', (self._conversation_id(), MessageType.USER_FILE, MessageType.USER_PHOTO,
              MessageType.AI_REPLY, MessageType.MEDIA_REPLY))
        return [record for row in await cursor.fetchall()
                if is_attachment_record(record := dict(row))]

    async def get_tool_context_records(self) -> List[Dict]:
        conn = await self._get_conn()
        cursor = await conn.execute("SELECT * FROM global_messages WHERE session_id = ? AND withdrawn=0 AND id >= "
                                    "(SELECT context_start_record_id FROM chat_sessions WHERE id=global_messages.session_id) AND "
                                    "CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.model_context') END IS NOT NULL "
                                    "ORDER BY timestamp, id", (self._conversation_id(),))
        return [dict(row) for row in await cursor.fetchall()]

    async def persist_tool_context(self, row_ids, payload, chat_id, generation):
        from xgent_app.compression import metadata_of
        from xgent_app.attachments import AttachmentContextError
        async with self._transaction() as conn:
            await self._validate_conversation_write(conn)
            if await self._conversation_generation(conn) != generation:
                raise AttachmentContextError('对话已清空，工具结果未写入新对话。')
            records = []
            for row_id in dict.fromkeys(row_ids):
                cursor = await conn.execute('SELECT id, metadata FROM global_messages WHERE id = ? AND session_id = ?', (row_id, self._conversation_id()))
                row = await cursor.fetchone()
                if row is not None:
                    records.append(dict(row))
            if len(records) != len(set(row_ids)):
                raise AttachmentContextError('工具展示记录已变化，未调用下一轮模型。')
            if not records:
                row_id = await self._insert_global_record(
                    conn, chat_id, 0, MessageType.AGENT_RESULT, 'system', '[工具结果]',
                    time.time(), self._conversation_id(), {'model_context': payload})
                return row_id
            for record in records:
                metadata = metadata_of(record)
                if record is records[-1]:
                    metadata['model_context'] = payload
                else:
                    metadata['model_context_superseded'] = True
                await conn.execute('UPDATE global_messages SET metadata = ? WHERE id = ?',
                                   (json.dumps(metadata, ensure_ascii=False), record['id']))
            return records[-1]['id']

    async def get_attachment_generation(self) -> int:
        return await self._conversation_generation(await self._get_conn())

    async def backfill_attachment_metadata(self, row_id: int, previous: Optional[str],
                                           metadata: Dict[str, Any]) -> bool:
        """只更新仍存在且未被其他协程修改的记录，绝不复活已清空的关联。"""
        async with self._write() as conn:
            await self._validate_conversation_write(conn)
            cursor = await conn.execute('''
                UPDATE global_messages SET metadata = ?
                WHERE id = ? AND metadata IS ? AND session_id = ? AND id>=?
            ''', (json.dumps(metadata, ensure_ascii=False), row_id, previous, self._conversation_id(), await self._context_start(conn)))
            return cursor.rowcount == 1

    async def patch_display_metadata(self, row_id, changes):
        """Merge display fields atomically without replacing attachment/model fields."""
        async with self._write() as conn:
            await self._validate_conversation_write(conn)
            cursor = await conn.execute('SELECT metadata FROM global_messages WHERE id=? AND session_id=? '
                'AND withdrawn=0 AND id>=?', (row_id, self._conversation_id(), await self._context_start(conn)))
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return False
            value = json.loads(row['metadata'] or '{}')
            old_instance = value.get('telegram_logical_instance')
            for key, item in changes.items():
                if key == 'telegram_logical_ids' and old_instance == changes.get('telegram_logical_instance'):
                    item = list(dict.fromkeys([*value.get(key, []), *item]))
                elif key == 'telegram_delivery':
                    previous = value.get(key) or {}
                    if previous.get('bot_id') == item.get('bot_id'):
                        item = {**item, 'ids': list(dict.fromkeys([*previous.get('ids', []), *item.get('ids', [])]))}
                value[key] = item
            await conn.execute('UPDATE global_messages SET metadata=? WHERE id=?',
                               (json.dumps(value, ensure_ascii=False), row_id))
            from xgent_app.conversation_search import sync_fts_dirty_batch
            await sync_fts_dirty_batch(conn, batch_size=32)
            return True

    async def get_display_history(self, limit: int = 50) -> List[Dict]:
        """供 web 前端显示用的历史。与 get_conversation_messages（给模型上下文）解耦：

        模型上下文里执行结果要当 user 喂给 AI；但前端显示时这些是「AI/系统侧产出的结果」，
        应显示在 AI 一侧。这里把 AGENT_RESULT/MEDIA_REPLY 映射成 assistant，其余按真实
        role。冗余记录过滤与 get_conversation_messages 保持一致。
        AGENT_CMD 不显示协议原文，轮次状态使用单独保存的 AGENT_STATUS。
        保留记录 ID、时间和元数据，供显示层恢复原始格式与附件。
        """
        async with self._transaction() as conn:
            cursor = await conn.execute('''
                SELECT id, role, content, timestamp, msg_type, metadata, session_id, turn_id FROM global_messages
                WHERE session_id = ? AND withdrawn=0 ORDER BY timestamp ASC, id ASC
            ''', (self._conversation_id(),))
            rows = await cursor.fetchall()
            cursor = await conn.execute('SELECT * FROM ui_messages WHERE conversation_id=? AND withdrawn=0 ORDER BY timestamp, ui_message_id', (self._conversation_id(),))
            ui_rows = [dict(row) for row in await cursor.fetchall()]
            generation = await self._conversation_generation(conn)

        result = []
        for row in rows:
            msg = dict(row)
            msg_type = msg.get('msg_type')
            if hide_audit_record(msg):
                continue
            if is_redundant_agent_command_record(msg_type, msg.get('content')):
                continue
            if msg_type == MessageType.AGENT_CMD:
                # 协议块原文/[Agent媒体生成]提示词：bot 界面从不把它们当独立
                # 消息显示（用户看到的是 AI 正文 + 每轮的 AGENT_STATUS 状态行），
                # 刷新后的历史同样不显示。
                continue
            msg['role'] = 'assistant' if msg_type in (
                MessageType.AGENT_RESULT, MessageType.MEDIA_REPLY, MessageType.AGENT_STATUS,
            ) else msg['role']
            result.append(msg)
        tombstones = []
        for row in ui_rows:
            if is_hidden_telegram_shell_ui(row):
                continue
            item = ui_record(row, active_generation=generation)
            if item.pop('deleted'):
                tombstones.append({key: item[key] for key in ('ui_message_id', 'revision', 'ui_generation')})
            else:
                result.append(item)
        result.sort(key=lambda item: (item['timestamp'], item.get('id') or 0, item.get('ui_message_id', '')))
        from xgent_app.presentation import link_usage_records
        link_usage_records(result)
        return UiHistorySnapshot(result[-limit:] if limit > 0 else result,
                                 generation=generation, tombstones=tombstones)

    async def get_ui_message(self, ui_message_id: str) -> Optional[Dict]:
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT * FROM ui_messages WHERE ui_message_id = ? AND generation = ?',
                                    (ui_message_id, await self.get_attachment_generation()))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def apply_ui_frame(self, source: str, chat_id: int, frame: Dict, markup: List,
                             *, generation: int, create: bool, guard: str,
                             ui_message_id: Optional[str] = None,
                             expected_revision: Optional[int] = None) -> Optional[Dict]:
        async with self._transaction() as conn:
            current_generation = await self._conversation_generation(conn)
            if generation != current_generation:
                raise UiHistoryError(EXPIRED)
            if ui_message_id:
                cursor = await conn.execute('SELECT * FROM ui_messages WHERE ui_message_id = ?', (ui_message_id,))
            else:
                cursor = await conn.execute('''
                    SELECT * FROM ui_messages
                    WHERE source = ? AND chat_id = ? AND message_id = ? AND generation = ?
                ''', (source, chat_id, int(frame.get('message_id') or 0), generation))
            saved = await cursor.fetchone()
            if saved:
                row = dict(saved)
                payload = json.loads(row['payload'])
                if row['generation'] != generation or payload.get('deleted'):
                    raise UiHistoryError(EXPIRED)
                if expected_revision is not None and row['revision'] != expected_revision:
                    raise UiHistoryError(CHANGED)
            else:
                if ui_message_id:
                    raise UiHistoryError(EXPIRED)
                if not create or frame['type'] not in {'message', 'edit'}:
                    return None
                row = {
                    'ui_message_id': uuid.uuid4().hex, 'source': source, 'chat_id': chat_id,
                    'message_id': int(frame.get('message_id') or 0), 'generation': generation,
                    'revision': 0, 'timestamp': float(frame.get('ts') or time.time()),
                }
                payload = {}
            row['conversation_id'] = self._conversation_id()
            from xgent_app.conversation_branching import active_turn_id
            row['turn_id'] = active_turn_id()
            if frame['type'] in {'message', 'edit'}:
                payload.update(content=str(frame.get('text') or ''), parse_mode=frame.get('parse_mode'))
            if frame['type'] in {'message', 'edit', 'edit_markup'}:
                payload.update(reply_markup=markup, guard=guard)
            if frame['type'] == 'delete':
                payload.update(deleted=True, reply_markup=[])
            from xgent_app.message_policy import new_policy
            if 'message_policy' not in payload:
                payload['message_policy'] = new_policy('ui_message', metadata={
                    'message_policy': frame['message_policy']} if 'message_policy' in frame else None).to_dict()
            row['revision'] += 1
            row['payload'] = json.dumps(payload, ensure_ascii=False)
            await conn.execute('''
                INSERT INTO ui_messages
                    (ui_message_id, source, chat_id, message_id, generation, revision, timestamp, payload, conversation_id, turn_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ui_message_id) DO UPDATE SET revision = excluded.revision, payload = excluded.payload,
                    turn_id=COALESCE(ui_messages.turn_id,excluded.turn_id)
            ''', tuple(row[key] for key in (
                'ui_message_id', 'source', 'chat_id', 'message_id', 'generation', 'revision', 'timestamp', 'payload', 'conversation_id', 'turn_id',
            )))
            return row

    async def get_display_message(self, row_id: int) -> Optional[Dict]:
        """下载历史附件时重新读取关联；清空后旧地址立即失效。"""
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT id, role, content, timestamp, msg_type, metadata, session_id FROM global_messages
            WHERE id = ? AND session_id = ? AND withdrawn=0
        ''', (row_id, self._conversation_id()))
        try:
            row = await cursor.fetchone()
        finally:
            await cursor.close()
        return dict(row) if row else None

    async def get_max_global_rowid(self) -> int:
        """global_messages 的最大 rowid，作为增量游标的起点。"""
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT MAX(rowid) AS max_id FROM global_messages')
        row = await cursor.fetchone()
        return int(row['max_id'] or 0) if row else 0

    async def get_records_since_rowid(self, after_rowid: int, limit: int = 200) -> List[Dict]:
        """按 rowid 增量取全局记录（含 metadata 解析出的 src/origin）。

        跨端同步的通用增量读取。CLI 的界面同步**不**走这里——那条路读的是
        cli_relay_ops 里的 bot 操作流（见 fetch_relay_ops），因为按消息记录
        重编文本必然丢掉占位消息、流式编辑、消息删除这类非"一条文本"的东西。
        本方法保留给需要按对话记录增量拉取的场景（如 TG/Web → CLI 的反向
        历史同步）。origin=cli-chat 标记"这是 CLI 的对话文本"（区别于状态机
        输入）。冗余记录过滤与 get_conversation_messages 一致。
        """
        conn = await self._get_conn()
        # rowid AS rowid 的别名**不可省**：global_messages 的 id 是 INTEGER
        # PRIMARY KEY，rowid 是它的别名——SQLite 对「SELECT rowid」返回的
        # 结果列名用的是真实列名 id，不是 rowid。调用方（跨端观察者）按
        # row.get('rowid') 取游标，取不到就永远是 None→0，游标永远不前进，
        # 每个轮询周期把全部记录重读重发一遍——"CLI 一条消息在 Telegram
        # 出现 12 遍"的生产事故就是这个。显式 AS 强制结果列名为 rowid。
        cursor = await conn.execute('''
            SELECT rowid AS rowid, msg_type, role, content, timestamp, metadata
            FROM global_messages
            WHERE rowid > ? AND withdrawn=0
            ORDER BY rowid ASC LIMIT ?
        ''', (int(after_rowid), int(limit)))
        rows = await cursor.fetchall()

        result = []
        for row in rows:
            msg = dict(row)
            if is_redundant_agent_command_record(msg.get('msg_type'), msg.get('content')):
                continue
            src = None
            origin = None
            try:
                meta = json.loads(msg.get('metadata') or '{}')
                if isinstance(meta, dict):
                    src = meta.get('src')
                    origin = meta.get('origin')
            except (json.JSONDecodeError, TypeError):
                src = None
            msg['src'] = src
            msg['origin'] = origin
            result.append(msg)
        return result

    async def get_last_user_message_time(self) -> Optional[float]:
        """获取用户最后一次发消息的时间"""
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT MAX(timestamp) as last_time FROM global_messages
            WHERE role = 'user' AND session_id = ? AND withdrawn=0
        ''', (self._conversation_id(),))
        row = await cursor.fetchone()
        return row['last_time'] if row and row['last_time'] else None
    
    # --- 会话管理 ---
    async def create_session(self, session_id: str, model: Optional[str] = None) -> str:
        """Compatibility creation; never replace a session or reset its version."""
        async with self._transaction() as conn:
            cursor = await conn.execute('SELECT id FROM chat_sessions WHERE id=?', (session_id,))
            if await cursor.fetchone() is None:
                generation = await self._allocate_conversation_generation(conn)
                now = time.time()
                await conn.execute('INSERT INTO chat_sessions (id,name,created_at,last_active,generation) VALUES(?,?,?,?,?)',
                                   (session_id, '新对话', now, now, generation))
                await conn.execute('UPDATE chat_sessions SET title_auto_pending=1 WHERE id=?', (session_id,))
        return session_id

    async def get_session(self, session_id: str) -> Optional[Dict]:
        """获取会话信息"""
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT * FROM chat_sessions WHERE id = ?', (session_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None
    
    _ALLOWED_SESSION_COLUMNS = {'name', 'model', 'last_active', 'created_at'}

    async def update_session(self, session_id: str, **kwargs):
        """更新会话信息"""
        async with self._transaction() as conn:
            if 'name' in kwargs:
                row=await (await conn.execute('SELECT archived FROM chat_sessions WHERE id=?',(session_id,))).fetchone()
                if row is not None and row['archived']:
                    raise ConversationError('归档对话名称固定，恢复后可以重命名。')
            for key, value in kwargs.items():
                if key not in self._ALLOWED_SESSION_COLUMNS:
                    logger.warning(f"尝试更新非法列名: {key}，已拒绝")
                    continue
                await conn.execute(f'UPDATE chat_sessions SET {key} = ? WHERE id = ?', (value, session_id))
                if key == 'name':
                    await conn.execute('UPDATE chat_sessions SET title_auto_pending=0 WHERE id=?', (session_id,))
    
    async def get_all_sessions(self) -> List[Dict]:
        """List titles are presentation-only; selecting a chat must not reorder it."""
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT s.*,
                CASE WHEN s.title_auto_pending=1 THEN
                    (SELECT substr(m.content, 1, 160) FROM global_messages m
                     WHERE m.session_id=s.id AND m.withdrawn=0 AND m.role='user' AND m.msg_type='user_text'
                       AND m.content NOT LIKE '[后台任务结果]%'
                       AND m.content NOT LIKE '[用户已取消表单]%'
                       AND m.content NOT LIKE '/%'
                     ORDER BY m.timestamp, m.id LIMIT 1)
                ELSE NULL END AS first_user_text,
                COALESCE((SELECT m.timestamp FROM global_messages m
                          WHERE m.session_id=s.id AND m.withdrawn=0 AND m.msg_type IN
                            ('user_text','user_file','user_photo','ai_reply','media_reply')
                          ORDER BY m.timestamp DESC, m.id DESC LIMIT 1),
                         s.created_at, s.last_active, 0) AS activity_at
            FROM chat_sessions s WHERE s.deleting=0 ORDER BY activity_at DESC, s.id
        ''')
        rows = await cursor.fetchall()
        await cursor.close()
        result = []
        for row in rows:
            item = dict(row)
            from xgent_app.archive_conversations import archive_origin
            if item.get('archived'):
                item['archive_origin']=archive_origin(item)
            first = ' '.join(str(item.pop('first_user_text') or '').split()).strip()
            name = item.get('name') or '新对话'
            item['display_title'] = (first[:32] + ('…' if len(first) > 32 else '')) if item.get('title_auto_pending') and first else name
            result.append(item)
        return result
    
    async def delete_session(self, session_id: str, delete_global_messages: bool = False) -> int:
        """删除会话及其消息，可选同时删除关联的全局记忆"""
        deleted_global_messages = 0
        async with self._transaction() as conn:
            if delete_global_messages:
                cursor = await conn.execute(
                    'SELECT COUNT(*) AS count FROM global_messages WHERE session_id = ?',
                    (session_id,)
                )
                row = await cursor.fetchone()
                deleted_global_messages = int(row['count']) if row and row['count'] is not None else 0
                await conn.execute('DELETE FROM global_messages WHERE session_id = ?', (session_id,))
            await conn.execute('DELETE FROM chat_messages WHERE session_id = ?', (session_id,))
            await conn.execute('DELETE FROM chat_sessions WHERE id = ?', (session_id,))
        return deleted_global_messages

    async def clear_all_conversation_memory(self) -> Dict[str, int]:
        """清空对话相关记忆，保留 providers、config、prompts 等配置"""
        async with self._transaction() as conn:
            counts = await self._clear_conversation_memory(conn, preserve_compressions=False)
            generation = await self._conversation_generation(conn)
        advance_generation(generation)
        return counts

    async def _clear_conversation_memory(self, conn, *, preserve_compressions: bool) -> Dict[str, int]:
        cid = await self._validate_conversation_write(conn)
        start = await self._context_start(conn)
        cursor = await conn.execute('SELECT COUNT(*) n FROM global_messages WHERE session_id=? AND id>=?', (cid,start))
        counts = {'global_messages': int((await cursor.fetchone())['n']), 'chat_sessions': 0}
        cursor = await conn.execute('SELECT COUNT(*) n FROM chat_messages WHERE session_id=?', (cid,))
        counts['chat_messages'] = int((await cursor.fetchone())['n'])
        await conn.execute('DELETE FROM chat_messages WHERE session_id=?', (cid,))
        await conn.execute('DELETE FROM text_stitch_drafts WHERE conversation_id=?',(cid,))
        cursor = await conn.execute('SELECT COALESCE(MAX(id),0)+1 n FROM global_messages')
        boundary = int((await cursor.fetchone())['n'])
        generation = await self._allocate_conversation_generation(conn)
        await conn.execute('UPDATE chat_sessions SET generation=?,agent_iteration=0,context_start_record_id=?,context_epoch=context_epoch+? WHERE id=?',
                           (generation,boundary,0 if preserve_compressions else 1,cid))
        await self._bump_conversation_revision(conn)
        await self._insert_global_record(conn, 0, 0, MessageType.SYSTEM_OP, 'system',
            '── 上下文已压缩，历史保留 ──' if preserve_compressions else '── 上下文已重置，此前消息不再提供给模型 ──',
            time.time(), cid, {'ui_only': True, 'context_boundary': 'compression' if preserve_compressions else 'reset',
                              'generation': generation})
        return {**counts, 'history_preserved': True, 'generation': generation}

    async def add_chat_message(self, session_id: str, role: str, content: str,
                               *, attachment_generation: Optional[int] = None):
        """添加消息到内部兼容镜像"""
        async with self._transaction() as conn:
            session_id = await self._validate_conversation_write(conn, session_id)
            if attachment_generation is not None:
                generation = await self._conversation_generation(conn)
                if attachment_generation != generation:
                    raise ValueError("对话已在附件处理期间清空，旧回复未写回新对话。")
            await conn.execute('''
                INSERT INTO chat_messages (session_id, role, content, timestamp)
                VALUES (?, ?, ?, ?)
            ''', (session_id, role, content, time.time()))
            await conn.execute('UPDATE chat_sessions SET last_active = ? WHERE id = ?',
                               (time.time(), session_id))
    
    async def get_chat_messages(self, session_id: str, limit: Optional[int] = None) -> List[Dict]:
        """获取内部兼容镜像消息"""
        session_id = self._conversation_id(session_id)
        conn = await self._get_conn()
        if limit:
            cursor = await conn.execute('''
                SELECT role, content FROM chat_messages 
                WHERE session_id = ? ORDER BY timestamp DESC LIMIT ?
            ''', (session_id, limit))
            rows = await cursor.fetchall()
            return [dict(row) for row in reversed(rows)]
        else:
            cursor = await conn.execute('''
                SELECT role, content FROM chat_messages 
                WHERE session_id = ? ORDER BY timestamp ASC
            ''', (session_id,))
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
    
    async def remove_last_chat_message(self, session_id: str):
        """移除最后一条消息"""
        async with self._write() as conn:
            session_id = await self._validate_conversation_write(conn, session_id)
            await conn.execute('''
                DELETE FROM chat_messages WHERE id = (
                    SELECT id FROM chat_messages WHERE session_id = ? 
                    ORDER BY timestamp DESC LIMIT 1
                )
            ''', (session_id,))

    async def close(self):
        """关闭连接"""
        async with self._connection_lock:
            connection = self._connection
            writer = self._writer_connection
            self._connection = None
            self._writer_connection = None
            # 复位初始化标记：否则关闭后任何迟到的调用都会静默新建一条
            # 永远不会被关闭的连接。
            self._initialized = False
            self._config_cache = {}
            self._providers_cache = None
            if writer is not None and writer is not connection:
                with contextlib.suppress(Exception):
                    await writer.execute('PRAGMA optimize')
                await writer.close()
            if connection is not None:
                if writer is None or writer is connection:
                    with contextlib.suppress(Exception):
                        await connection.execute('PRAGMA optimize')
                await connection.close()
            if self._data_lease is not None:
                self._data_lease.release()
                self._data_lease = None

# --- ☆ 用户数据管理（内存缓存 + 数据库同步）☆ ---
class UserDataManager:
    """管理用户数据，内存缓存优先"""
    _ui_state_revision = 0
    _telegram_ui_revision = 0
    _telegram_ui_data = {}
    _ui_data_owner = None
    _ui_bindings = {}
    
    _data: Dict[str, Any] = {}
    _db: Optional[BotMemoryDB] = None
    _initialized = False
    _init_lock: Optional[asyncio.Lock] = None

    @classmethod
    def _require_db(cls) -> BotMemoryDB:
        db = cls._db
        if db is None:
            raise RuntimeError("UserDataManager 未初始化数据库")
        return db
    
    @classmethod
    def _get_init_lock(cls):
        if cls._init_lock is None:
            cls._init_lock = asyncio.Lock()
        return cls._init_lock

    @classmethod
    async def init(cls):
        if cls._initialized:
            return
        async with cls._get_init_lock():
            if cls._initialized:
                return
            cls._db = await BotMemoryDB.get_instance()
            await cls._load_from_db()
            cls._initialized = True
    
    @classmethod
    async def _load_from_db(cls):
        """从数据库加载数据到内存"""
        from xgent_app.presentation import normalize_mode
        mode = normalize_mode(await cls._require_db().ensure_presentation_mode())
        response_values = await cls._require_db().ensure_response_modes()
        fetch_status_raw = await cls._require_db().get_config('model_fetch_status', {})
        cls._data = {
            'state': BotState.IDLE,
            'providers': await cls._require_db().get_providers(),
            'active_provider_key': await cls._require_db().get_config('active_provider'),
            'default_model': await cls._require_db().get_config('default_model'),
            'default_media_provider_key': await cls._require_db().get_config('default_media_provider'),
            'default_media_model': await cls._require_db().get_config('default_media_model'),
            'current_chat_id': await cls._require_db().get_config('current_chat_id'),
            'assistant_prompt': await cls._require_db().get_config('assistant_prompt', PromptFileManager.get('assistant_prompt')),
            'global_prompt_addon': await cls._require_db().get_config('global_prompt_addon', PromptFileManager.get('global_prompt_addon')),
            'global_depth': await cls._require_db().get_config('global_depth', 30),
            'smart_match_threshold': normalize_smart_match_threshold(
                await cls._require_db().get_config('smart_match_threshold', 90)
            ),
            'model_request_limits': await cls._require_db().get_config('model_request_limits', {}),
            'discovered_model_limits': await cls._require_db().get_config('discovered_model_limits', {}),
            'agent_mode': await cls._require_db().get_config('agent_mode', False),
            'agent_call_mode': await cls._require_db().get_config('agent_call_mode', 'fence'),
            'agent_confirm': await cls._require_db().get_config('agent_confirm', False),
            **response_values,
            'text_stitch_mode': normalize_text_stitch_mode(
                await cls._require_db().get_config('text_stitch_mode', DEFAULT_TEXT_STITCH_MODE)
            ),
            'stream_timeout': normalize_stream_timeout(await cls._require_db().get_config('stream_timeout', 0)),
            'thinking_level': normalize_thinking_level(
                await cls._require_db().get_config('thinking_level', DEFAULT_THINKING_LEVEL)
            ),
            'web_enabled': normalize_bool(await cls._require_db().get_config('web_enabled', False), False),
            'web_port': normalize_web_port(await cls._require_db().get_config('web_port', DEFAULT_WEB_PORT)),
            'web_public_url': str(await cls._require_db().get_config('web_public_url', '') or ''),
            'terminal_enabled': normalize_bool(await cls._require_db().get_config('terminal_enabled', False), False),
            'silent_unauthorized': normalize_bool(await cls._require_db().get_config('silent_unauthorized', False), False),
            # read 留存：开启后 read 读到的完整内容跨轮持久化进上下文（文本走普通消息、图片/二进制走持久附件）。
            'readx_persist_context': normalize_bool(await cls._require_db().get_config('readx_persist_context', False), False),
            # 折叠协议代码块（默认开）：开启后 AI 回复正文里的 *-x 协议块在「显示」层折成
            # 可展开控件（收起→块头；展开→块头+前 50 行+「已折叠 N 行」标签，第 51 行起不显示）；
            # 落库 / 执行 / 镜像用的原始文本不受影响。
            'presentation_mode': mode,
            'hide_protocol_blocks': mode == 'folded',  # Deprecated public alias for one release.
            # 只缓存"有没有设密码"这个布尔，哈希本身按需读库，不进内存快照。
            '_web_has_password': bool(
                await cls._require_db().get_config(WEB_PASSWORD_CONFIG_KEY, '')
            ),
            'agent_command_timeout': normalize_command_timeout(
                await cls._require_db().get_config('agent_command_timeout', DEFAULT_AGENT_COMMAND_TIMEOUT)
            ),
            'agent_max_iterations': normalize_agent_max_iterations(
                await cls._require_db().get_config('agent_max_iterations', DEFAULT_AGENT_MAX_ITERATIONS)
            ),
            'auto_retry_enabled': normalize_bool(
                await cls._require_db().get_config('auto_retry_enabled', DEFAULT_AUTO_RETRY_ENABLED),
                DEFAULT_AUTO_RETRY_ENABLED,
            ),
            'auto_retry_max_attempts': normalize_auto_retry_max_attempts(
                await cls._require_db().get_config('auto_retry_max_attempts', DEFAULT_AUTO_RETRY_MAX_ATTEMPTS)
            ),
            'auto_retry_keywords': normalize_auto_retry_keywords(
                await cls._require_db().get_config('auto_retry_keywords', DEFAULT_AUTO_RETRY_KEYWORDS)
            ),
            'idle_message_interval': normalize_idle_message_interval(
                await cls._require_db().get_config('idle_message_interval', DEFAULT_IDLE_MESSAGE_INTERVAL)
            ),
            'disabled_skills': [
                str(s) for s in (await cls._require_db().get_config('disabled_skills', [])) or []
                if isinstance(s, str)
            ],
            'hidden_skills': [
                s for s in (await cls._require_db().get_config('hidden_skills', [])) or []
                if isinstance(s, str)
            ],
            # 各提供商最近一次联网拉取结果：{prov: {'models': [...], 'ts': int}}。
            # 已保存模型列表据此显示 🟢 有效 / 🔴 失效 图标。
            'model_fetch_status': (
                fetch_status_raw if isinstance(fetch_status_raw, dict) else {}
            ),
            # 临时数据（不需要持久化）
            'temp_viewing_prov': None,
            'temp_list_type': None,
            'temp_page': 1,
            'temp_filter': None,
            'temp_saved_filter': None,
            'fetched_cache': [],
            'editing_provider': None,
            'temp_prov_name': None,
            'temp_prov_url': None,
            'temp_prov_format': None,
            'temp_model_target': None,
            'temp_back_callback': None,
            'prompt_buffer': '',
            'editing_prompt_key': '',
            'provider_import_mode': None,
        }
    
    @classmethod
    def ui_data(cls, selector=None):
        from xgent_app.interaction import selection_key, is_temporary_key
        if cls._ui_data_owner is not cls._data:
            cls._ui_data_owner = cls._data
            cls._telegram_ui_data = {'state': BotState.IDLE, 'temp_page': 1, 'fetched_cache': [],
                                     'prompt_buffer': '', 'memory_buffer': '', 'editing_prompt_key': ''}
            cls._ui_bindings = {}
            cls._telegram_ui_revision = 0
        telegram = selection_key(selector) == 'telegram_conversation_id'
        data = cls._telegram_ui_data if telegram else cls._data
        return data

    @classmethod
    def bind_ui_state(cls):
        """Validate workflow identity once at user admission, never on background reads."""
        from xgent_app.interaction import selection_key
        side = {'telegram_conversation_id': 'telegram', 'terminal_conversation_id': 'terminal'}.get(selection_key(), 'shared')
        data = cls.ui_data(side)
        scope = current_scope()
        identity = (scope.conversation_id, scope.generation)
        previous = cls._ui_bindings.get(side)
        expired = previous is not None and previous != identity and data.get('state', BotState.IDLE) != BotState.IDLE
        if previous is not None and previous != identity:
            cls.clear_ui_state(side)
        cls._ui_bindings[side] = identity
        return expired

    @classmethod
    def clear_ui_state(cls, selector):
        from xgent_app.interaction import is_temporary_key
        data = cls.ui_data(selector)
        for key in list(data):
            if is_temporary_key(key):
                data.pop(key, None)
        data.update(state=BotState.IDLE, temp_page=1, fetched_cache=[], prompt_buffer='')
        cls._ui_bindings.pop(selector, None)
        if selector == 'telegram':
            cls._telegram_ui_revision += 1
        else:
            cls._ui_state_revision += 1

    @classmethod
    def get(cls, key: str, default: Any = None) -> Any:
        from xgent_app.interaction import is_temporary_key
        return (cls.ui_data() if is_temporary_key(key) else cls._data).get(key, default)

    @classmethod
    def set(cls, key: str, value: Any):
        from xgent_app.interaction import is_temporary_key, selection_key
        data = cls.ui_data() if is_temporary_key(key) else cls._data
        if key == 'state':
            if selection_key() == 'telegram_conversation_id':
                cls._telegram_ui_revision += 1
            else:
                cls._ui_state_revision += 1
        if key in {'hide_protocol_blocks', 'presentation_mode'}:
            cls._data['presentation_mode'] = 'folded'
            cls._data['hide_protocol_blocks'] = True
            return
        from xgent_app.response_modes import RESPONSE_KEYS, normalize_web_mode, shared_values
        if key in RESPONSE_KEYS:
            if key == 'stream_style':
                values = shared_values(cls._data)
            else:
                values = shared_values({'stream_mode': value} if key == 'stream_mode' else
                    {'stream_mode': normalize_web_mode(value) != 'nonstream'})
            cls._data.update(values)
            return
        data[key] = value

    @classmethod
    async def refresh_response_modes(cls):
        values = await cls._require_db().read_response_modes()
        cls._data.update(values)
        return values

    @classmethod
    async def save_config(cls, key: str, value: Any):
        """保存配置到数据库"""
        # 先落库再更新内存缓存，写库失败时不留下与 DB 不一致的缓存值。
        if key == 'hide_protocol_blocks':
            key, value = 'presentation_mode', 'folded'
        if key == 'presentation_mode':
            from xgent_app.presentation import normalize_mode
            value = normalize_mode(value)
        await cls._require_db().set_config(key, value)
        from xgent_app.response_modes import RESPONSE_KEYS
        if key in RESPONSE_KEYS:
            await cls.refresh_response_modes()
            if '_sync_web_appearance' in globals():
                await _sync_web_appearance(cls._require_db(), force=True)
            return
        cls.set(key, value)
        if key == 'presentation_mode':
            outbox = get_web_outbox() or globals().get('_web_external_outbox') or getattr(globals().get('_web_chat_server'), 'outbox', None)
            if outbox is not None:
                outbox.put({'type': 'presentation_changed', 'presentation_mode': value})
    
    @classmethod
    async def reload_providers(cls):
        """重新加载providers"""
        cls._data['providers'] = await cls._require_db().get_providers()

# --- ☆ API Key 轮询（多 Key 支持）☆ ---
# 每个 provider 维护一个轮询计数器，按逗号分隔的多个 key 依次轮询调用。
_api_key_counters: Dict[str, int] = {}
_API_KEY_WHITESPACE_RE = re.compile(r'\s+')

def parse_api_keys(api_key_field: str) -> List[str]:
    """解析逗号分隔的 API Key，并移除复制粘贴时混入的空白字符。"""
    keys: List[str] = []
    for raw_key in str(api_key_field or '').split(','):
        key = _API_KEY_WHITESPACE_RE.sub('', raw_key)
        if key:
            keys.append(key)
    return keys


def get_next_api_key(prov_name: str, api_key_field: str) -> str:
    """从可能包含多个逗号分隔 key 的字段中取出下一个 key（轮询）。

    支持填写多个 API Key，用英文逗号隔开，忽略所有空白字符。
    单个 Key 时直接返回；多个 Key 时按轮询方式依次取出。
    """
    keys = parse_api_keys(api_key_field)
    if not keys:
        return re.sub(r'\s+', '', str(api_key_field or ''))
    if len(keys) == 1:
        return keys[0]
    idx = _api_key_counters.get(prov_name, 0) % len(keys)
    _api_key_counters[prov_name] = (idx + 1) % len(keys)
    return keys[idx]

# --- ☆ OpenAI 客户端管理 ☆ ---
class PortalManager:
    _portals = {}

    @staticmethod
    def _schedule_close(client: Any) -> None:
        """在当前事件循环后台关闭被替换或移除的客户端。"""
        close_method = getattr(client, 'close', None)
        if not callable(close_method):
            return
        try:
            loop = asyncio.get_running_loop()
            close_result = close_method()
            if inspect.isawaitable(close_result):
                loop.create_task(close_result)
        except Exception:
            logger.debug("调度关闭 OpenAI 客户端失败", exc_info=True)

    @classmethod
    def get_portal(cls, provider_name: str, api_key: str, base_url: str) -> AsyncOpenAI:
        read_timeout = normalize_stream_timeout(UserDataManager.get('stream_timeout', 0))
        read_timeout_value = None if read_timeout <= 0 else read_timeout
        config_hash = f"{base_url}|{api_key}|read_timeout={read_timeout_value}"
        # 以 provider|api_key 作为缓存键，使多 Key 轮询时每个 Key 都有独立缓存，
        # 避免每次轮询都重建客户端。
        cache_key = f"{provider_name}|{api_key}"
        if cache_key in cls._portals:
            cached = cls._portals[cache_key]
            if cached['hash'] == config_hash:
                return cached['client']
            cls._portals.pop(cache_key, None)
            cls._schedule_close(cached.get('client'))

        import httpx
        client_timeout = httpx.Timeout(connect=20.0, read=read_timeout_value, write=60.0, pool=60.0)
        http_client = httpx.AsyncClient(
            timeout=client_timeout,
            headers=PROVIDER_HTTP_HEADERS,
            follow_redirects=True,
            limits=httpx.Limits(
                max_connections=16,
                max_keepalive_connections=8,
                keepalive_expiry=30.0,
            ),
        )
        new_client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=client_timeout,
            max_retries=2,
            default_headers=PROVIDER_HTTP_HEADERS,
            http_client=http_client,
        )
        cls._portals[cache_key] = {'client': new_client, 'hash': config_hash}
        return new_client

    @classmethod
    def remove_portal(cls, provider_name: str):
        """移除Provider的所有客户端（含多 Key 轮询缓存），释放资源"""
        prefix = f"{provider_name}|"
        keys_to_remove = [k for k in cls._portals if k.startswith(prefix) or k == provider_name]
        for key in keys_to_remove:
            entry = cls._portals.pop(key, None)
            if entry:
                client = entry.get('client')
                if client:
                    cls._schedule_close(client)
        _api_key_counters.pop(provider_name, None)

    @classmethod
    def clear_all(cls) -> None:
        """清空所有缓存的 OpenAI SDK 客户端并调度后台关闭，避免更改配置时泄漏连接池。"""
        entries = list(cls._portals.values())
        cls._portals.clear()
        _api_key_counters.clear()
        for entry in entries:
            client = entry.get('client')
            if client is not None:
                cls._schedule_close(client)

    @classmethod
    async def close_all(cls) -> None:
        """关闭所有缓存的 OpenAI SDK 客户端，供应用生命周期统一调用。"""
        entries = list(cls._portals.values())
        cls._portals.clear()
        _api_key_counters.clear()
        close_tasks = []
        for entry in entries:
            client = entry.get('client')
            if client is None:
                continue
            close_method = getattr(client, 'close', None)
            if callable(close_method):
                try:
                    close_result = close_method()
                    if inspect.isawaitable(close_result):
                        close_tasks.append(close_result)
                except Exception:
                    logger.debug("关闭 OpenAI 客户端失败", exc_info=True)
        if close_tasks:
            await asyncio.gather(*close_tasks, return_exceptions=True)

# --- ☆ Agent 命令执行器 ☆ ---
