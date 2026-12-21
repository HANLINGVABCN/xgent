"""上下文压缩快照、原子提交与归档展示修复存储 Mixin。

从 `xgent_app/sections/database.py` 拆出，由 `BotMemoryDB` 继承并通过 `self._ns`
访问共享 section 命名空间符号（`MessageType`、`BotConfig`）。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Dict, Optional

from xgent_app.conversations import advance_generation


class CompressionStoreMixin:
    """上下文压缩任务状态机、导出快照与历史压缩种子迁移存储操作。"""

    async def _compression_snapshot(self, conn, *, full_history=False) -> Dict[str, Any]:
        from xgent_app.compression import metadata_of

        start = 0 if full_history else await self._context_start(conn)
        cursor = await conn.execute(
            'SELECT * FROM global_messages WHERE session_id = ? AND withdrawn=0 AND id>=? ORDER BY timestamp, id',
            (self._conversation_id(), start),
        )
        records = [dict(row) for row in await cursor.fetchall()]
        if not full_history:
            from xgent_app.message_policy import record_policy
            records = [
                r for r in records
                if not (
                    metadata_of(r).get('ui_audit')
                    or metadata_of(r).get('ui_only')
                    or r['msg_type'] in {'button_click', 'command', 'management_input', 'token_usage', 'agent_status'}
                    or not record_policy(r).model_context
                )
            ]
        cursor = await conn.execute(
            'SELECT * FROM chat_messages WHERE session_id = ? ORDER BY id',
            (self._conversation_id(),),
        )
        mirror = [dict(row) for row in await cursor.fetchall()]
        cursor = await conn.execute('SELECT * FROM chat_sessions WHERE id = ?', (self._conversation_id(),))
        sessions = [dict(row) for row in await cursor.fetchall()]
        epoch = int(sessions[0]['context_epoch'])
        cursor = await conn.execute(
            'SELECT payload FROM context_compressions WHERE session_id = ?'
            + ('' if full_history else ' AND context_epoch=?')
            + ' ORDER BY sequence',
            (self._conversation_id(),) if full_history else (self._conversation_id(), epoch),
        )
        rounds = [json.loads(row['payload']) for row in await cursor.fetchall()]
        cursor = await conn.execute(
            'SELECT COALESCE(MAX(sequence),0)+1 n FROM context_compressions WHERE session_id=?',
            (self._conversation_id(),),
        )
        next_sequence = int((await cursor.fetchone())['n'])
        return {
            'conversation_id': self._conversation_id(),
            'context_epoch': epoch,
            'context_start_record_id': int(sessions[0]['context_start_record_id']),
            'next_sequence': next_sequence,
            'full_history': full_history,
            'generation': await self._conversation_generation(conn),
            'records': records,
            'mirror_records': mirror,
            'sessions': sessions,
            'compressions': rounds,
        }

    async def get_compression_snapshot(self) -> Dict[str, Any]:
        async with self._transaction() as conn:
            return await self._compression_snapshot(conn)

    async def get_export_snapshot(self):
        async with self._transaction() as conn:
            return await self._compression_snapshot(conn, full_history=True)

    async def get_latest_compression(self) -> Optional[Dict[str, Any]]:
        conn = await self._get_conn()
        cursor = await conn.execute(
            'SELECT payload FROM context_compressions WHERE session_id = ? '
            'AND context_epoch=(SELECT context_epoch FROM chat_sessions WHERE id=context_compressions.session_id) '
            'ORDER BY sequence DESC LIMIT 1',
            (self._conversation_id(),),
        )
        row = await cursor.fetchone()
        return json.loads(row['payload']) if row else None

    @classmethod
    def _compression_identity(cls, snapshot, ignore_job=None):
        from xgent_app.compression import metadata_of

        records = [
            r for r in snapshot['records']
            if not (ignore_job and metadata_of(r).get('compression_task', {}).get('id') == ignore_job)
        ]
        return (
            snapshot['generation'],
            cls.conversation_records_to_messages(records),
            [
                (r['id'], metadata_of(r).get('attachments'))
                for r in records
                if metadata_of(r).get('attachments')
            ],
        )

    async def begin_compression(
        self,
        snapshot: Dict,
        bundle: Dict,
        chat_id: int,
        provider: str,
        model: str,
        source: str,
        stop_event: asyncio.Event,
    ) -> Dict:
        from xgent_app.compression import CompressionError

        MessageType = self._ns['MessageType']
        async with self._transaction() as conn:
            if stop_event.is_set():
                raise CompressionError('用户已停止压缩，原上下文已保留。')
            if self._compression_identity(await self._compression_snapshot(conn)) != self._compression_identity(snapshot):
                raise CompressionError('导出期间对话已变化或清空，原上下文未替换，请重试。')
            entry = {
                **bundle,
                'conversation_id': self._conversation_id(),
                'version': 3,
                'sequence': snapshot.get('next_sequence', len(snapshot['compressions']) + 1),
                'context_epoch': snapshot.get('context_epoch', 0),
                'job_id': uuid.uuid4().hex,
                'created_at': time.time(),
                'status': 'pending',
                'generation': snapshot['generation'],
                'summary': '',
                'error': '',
                'source_records': snapshot['records'],
                'mirror_records': snapshot['mirror_records'],
                'sessions': snapshot['sessions'],
                'chat_id': chat_id,
                'src': source,
                'provider': provider,
                'model': model,
            }
            await conn.execute(
                'INSERT INTO context_compression_jobs (job_id, payload, session_id, context_epoch) VALUES (?, ?, ?, ?)',
                (entry['job_id'], json.dumps(entry, ensure_ascii=False), self._conversation_id(), entry['context_epoch']),
            )
            metadata = self._compression_archive_metadata(entry)
            entry['archive_row_id'] = await self._insert_global_record(
                conn, chat_id, 0, MessageType.SYSTEM_OP, 'system', '导出完成。',
                entry['created_at'], self._conversation_id(), metadata,
            )
            await self._save_compression_job(conn, entry)
        return entry

    @staticmethod
    def _compression_archive_metadata(entry):
        from xgent_app.web_history import display_media_reference

        return {
            'src': entry.get('src'),
            'compression_auxiliary': True,
            'compression_archive': {'id': entry['job_id'], 'sequence': entry['sequence']},
            'display_media': [display_media_reference(entry['archive_path'], '系统记忆.zip')],
        }

    async def repair_compression_archive_presentations(self):
        """Separate old archive media from its completion notice without changing summaries."""
        async with self._transaction() as conn:
            cursor = await conn.execute(
                'SELECT j.job_id,j.payload,j.session_id FROM context_compression_jobs j '
                'JOIN chat_sessions s ON s.id=j.session_id WHERE s.deleting=0'
            )
            jobs = await cursor.fetchall()
            await cursor.close()
            repaired = 0
            for saved in jobs:
                try:
                    entry = json.loads(saved['payload'])
                except (ValueError, TypeError):
                    continue
                if (
                    not isinstance(entry, dict)
                    or entry.get('status') != 'completed'
                    or entry.get('archive_row_id')
                    or entry.get('conversation_id') != saved['session_id']
                    or type(entry.get('sequence')) is not int
                    or not entry.get('notice_row_id')
                    or not entry.get('archive_path')
                ):
                    continue
                cursor = await conn.execute(
                    'SELECT metadata,timestamp FROM global_messages WHERE id=? AND session_id=? AND withdrawn=0',
                    (entry['notice_row_id'], saved['session_id']),
                )
                notice = await cursor.fetchone()
                await cursor.close()
                if notice is None:
                    continue
                try:
                    metadata = json.loads(notice['metadata'] or '{}')
                except (ValueError, TypeError):
                    continue
                if not isinstance(metadata, dict) or not metadata.get('display_media'):
                    continue
                timestamp = entry.get('created_at')
                if not isinstance(timestamp, (int, float)) or not 0 < timestamp <= notice['timestamp']:
                    continue
                archive_metadata = self._compression_archive_metadata(entry)
                archive_metadata['display_media'] = metadata.pop('display_media')
                from xgent_app.message_policy import new_policy, record_policy
                origin = record_policy({'metadata': metadata}).origin
                archive_metadata['message_policy'] = new_policy(
                    'system_op', 'system', metadata=archive_metadata, origin=origin
                ).to_dict()
                entry['archive_row_id'] = await self._insert_global_record(
                    conn, entry.get('chat_id') or 0, 0,
                    'system_op', 'system', '导出完成。', timestamp, saved['session_id'], archive_metadata,
                )
                await conn.execute(
                    'UPDATE global_messages SET metadata=? WHERE id=? AND session_id=?',
                    (json.dumps(metadata, ensure_ascii=False), entry['notice_row_id'], saved['session_id']),
                )
                await self._save_compression_job(conn, entry)
                await conn.execute(
                    'UPDATE context_compressions SET payload=? WHERE session_id=? AND sequence=? AND context_epoch=?',
                    (json.dumps(entry, ensure_ascii=False), saved['session_id'], entry['sequence'], entry.get('context_epoch', 0)),
                )
                repaired += 1
        return repaired

    async def commit_compression(self, entry, summary, stop_event):
        from xgent_app.compression import CompressionError, validate_summary

        MessageType = self._ns['MessageType']
        summary = validate_summary(summary)
        async with self._transaction() as conn:
            current = await self._require_compression_job(conn, entry['job_id'], entry.get('attempt'))
            if current['status'] != 'running' or stop_event.is_set():
                raise CompressionError('压缩已停止或已提交，原上下文未替换。')
            live = await self._compression_snapshot(conn)
            source = {'generation': current['generation'], 'records': current['source_records']}
            if self._compression_identity(live, current['job_id']) != self._compression_identity(source):
                raise CompressionError('压缩期间出现新消息或内容变化，原上下文已保留，请重试。')
            await self._clear_conversation_memory(conn, preserve_compressions=True)
            now = time.time()
            current.update(
                status='completed',
                summary=summary,
                completed_at=now,
                error='',
                generation=await self._conversation_generation(conn),
            )
            metadata = {
                'compression_job_id': current['job_id'],
                'compression_complete': True,
                'generated_media_processed': True,
                'ai_generation': {
                    'provider': current.get('provider', ''),
                    'model': current.get('model', ''),
                    'generated_at': now,
                },
                'compression_sequence': current['sequence'],
                'attachment_generation': current['generation'],
                'src': current.get('src'),
            }
            row_id = await self._insert_global_record(
                conn, current['chat_id'], 0, MessageType.AI_REPLY, 'assistant', summary,
                now, self._conversation_id(), metadata,
            )
            await conn.execute(
                'INSERT INTO chat_messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)',
                (self._conversation_id(), 'assistant', summary, now),
            )
            current['response_row_id'] = row_id
            notice, metadata = self._compression_notice(current)
            current['notice_row_id'] = await self._insert_global_record(
                conn, current['chat_id'], 0, MessageType.SYSTEM_OP, 'system', notice,
                now, self._conversation_id(), metadata,
            )
            await conn.execute(
                'INSERT INTO context_compressions (session_id, sequence, payload, context_epoch) VALUES (?, ?, ?, ?)',
                (
                    self._conversation_id(),
                    current['sequence'],
                    json.dumps(current, ensure_ascii=False),
                    current.get('context_epoch', 0),
                ),
            )
            await self._save_compression_job(conn, current)
            if stop_event.is_set():
                raise CompressionError('用户已停止压缩，原上下文已保留。')
        advance_generation(current['generation'])
        return current

    async def _require_compression_job(self, conn, job_id: str, attempt: Optional[str] = None) -> Dict:
        from xgent_app.compression import CompressionError

        cursor = await conn.execute(
            'SELECT payload FROM context_compression_jobs WHERE job_id = ? AND session_id = ?',
            (job_id, self._conversation_id()),
        )
        row = await cursor.fetchone()
        if row is None:
            cursor = await conn.execute(
                'SELECT payload FROM context_compressions WHERE session_id = ? ORDER BY sequence DESC LIMIT 1',
                (self._conversation_id(),),
            )
            row = await cursor.fetchone()
        entry = json.loads(row['payload']) if row else {}
        generation = await self._conversation_generation(conn)
        if (
            entry.get('job_id') != job_id
            or entry.get('generation') != generation
            or attempt is not None and entry.get('attempt') != attempt
        ):
            raise CompressionError('该压缩任务已失效，旧结果不会写回当前对话。')
        return entry

    @staticmethod
    async def _save_compression_job(conn, entry):
        table = 'context_compression_jobs' if entry.get('version', 1) >= 3 else 'context_compressions'
        key = 'job_id' if table == 'context_compression_jobs' else 'sequence'
        await conn.execute(
            f'UPDATE {table} SET payload = ? WHERE {key} = ? AND session_id = ?',
            (json.dumps(entry, ensure_ascii=False), entry[key], entry.get('conversation_id', 'global_memory')),
        )

    @staticmethod
    def _compression_notice(entry):
        from xgent_app.web_history import display_media_reference

        states = {
            'pending': '备份已保存，原上下文保留',
            'running': '正在压缩，原上下文保留',
            'completed': '压缩完成',
            'failed': '压缩失败，原上下文已保留',
            'stopped': '压缩已停止，原上下文已保留',
        }
        text = (
            f"上下文归档（第 {entry['sequence']} 段）：{states.get(entry['status'], entry['status'])}。\n"
            f"归档：{entry['archive_path']}\n文本记录：{entry['text_dir']}"
        )
        if entry.get('error'):
            text += '\n' + entry['error']
        metadata = {
            'src': entry.get('src'),
            'compression_auxiliary': entry['status'] not in {'failed', 'stopped'},
            'compression_task': {'id': entry['job_id'], 'status': entry['status'], 'sequence': entry['sequence']},
        }
        if not entry.get('archive_row_id'):
            metadata['display_media'] = [display_media_reference(entry['archive_path'], '系统记忆.zip')]
        from xgent_app.message_policy import stamp_record_metadata
        return text, stamp_record_metadata('system_op', 'system', metadata)

    async def _update_compression_notice(self, conn, entry):
        text, metadata = self._compression_notice(entry)
        if entry.get('notice_row_id') is not None:
            await conn.execute(
                'UPDATE global_messages SET content = ?, metadata = ?, timestamp = ? WHERE id = ?',
                (text, json.dumps(metadata, ensure_ascii=False), time.time(), entry['notice_row_id']),
            )

    async def start_compression_attempt(self, job_id: str, provider: str, model: str) -> Dict:
        from xgent_app.compression import CompressionError

        async with self._transaction() as conn:
            entry = await self._require_compression_job(conn, job_id)
            if entry['status'] == 'completed':
                raise CompressionError('该段已经恢复完成，不会重复调用模型。')
            entry.update(status='running', attempt=uuid.uuid4().hex, provider=provider, model=model, error='')
            await self._save_compression_job(conn, entry)
            await self._update_compression_notice(conn, entry)
        return entry

    async def fail_compression_attempt(self, entry: Dict, status: str, error: str) -> Optional[Dict]:
        from xgent_app.compression import CompressionError
        from xgent_app.error_reporting import error_text

        error = error_text(error)
        async with self._transaction() as conn:
            try:
                current = await self._require_compression_job(conn, entry['job_id'], entry.get('attempt'))
            except CompressionError:
                return None
            if current['status'] != 'completed':
                current.update(status=status, error=error)
                if current.get('notice_row_id') is None:
                    MessageType = self._ns['MessageType']
                    notice, metadata = self._compression_notice(current)
                    current['notice_row_id'] = await self._insert_global_record(
                        conn, current['chat_id'], 0, MessageType.SYSTEM_OP, 'system', notice,
                        time.time(), self._conversation_id(), metadata,
                    )
                await self._save_compression_job(conn, current)
                await self._update_compression_notice(conn, current)
            return current

    async def _migrate_compression_seed(self):
        """Materialize only the active legacy seed, once, without relinking its paths."""
        async with self._transaction() as conn:
            cursor = await conn.execute(
                'SELECT payload FROM context_compressions WHERE session_id=? ORDER BY sequence DESC LIMIT 1',
                (self._conversation_id(),),
            )
            row = await cursor.fetchone()
            entry = json.loads(row['payload']) if row else {}
            if not entry.get('summary') or entry.get('version', 1) >= 2 or entry.get('seed_materialized'):
                return
            MessageType = self._ns['MessageType']
            BotConfig = self._ns['BotConfig']
            cursor = await conn.execute(
                'SELECT MIN(timestamp) AS ts FROM global_messages WHERE session_id=?',
                (self._conversation_id(),),
            )
            first = await cursor.fetchone()
            timestamp = min(
                float(entry.get('created_at') or time.time()),
                float(first['ts'] or time.time()) - 0.000001,
            )
            metadata = {
                'generated_media_processed': True,
                'compression_sequence': entry['sequence'],
                'compression_job_id': entry.setdefault('job_id', uuid.uuid4().hex),
                'compression_complete': True,
                'compression_legacy_seed': True,
            }
            entry['response_row_id'] = await self._insert_global_record(
                conn, BotConfig.AUTHORIZED_USER_ID, 0, MessageType.AI_REPLY, 'assistant', entry['summary'],
                timestamp, self._conversation_id(), metadata,
            )
            await conn.execute(
                'INSERT INTO chat_messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)',
                (self._conversation_id(), 'assistant', entry['summary'], timestamp),
            )
            entry.update(seed_materialized=True, status='completed')
            await self._save_compression_job(conn, entry)
