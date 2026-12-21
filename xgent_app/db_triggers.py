"""后台触发任务（trigger_tasks / trigger_runs）与临时表清理存储 Mixin。

从 `xgent_app/sections/database.py` 拆出，由 `BotMemoryDB` 继承。
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from xgent_app.conversations import ConversationError


class TriggerStoreMixin:
    """持久化触发任务、执行记录投递状态机与过期临时表清理逻辑。"""

    # --- 持久化后台触发任务 ---
    async def create_trigger_task(self, task: Dict[str, Any]):
        async with self._transaction() as conn:
            await self._insert_trigger_task(conn, task)

    @staticmethod
    async def _insert_trigger_task(conn, task):
        owner = await conn.execute('SELECT id FROM chat_sessions WHERE id=? AND deleting=0', (task['conversation_id'],))
        if await owner.fetchone() is None:
            raise ConversationError('任务来源会话已不存在，未创建任务。')
        await conn.execute('''
                INSERT INTO trigger_tasks (
                    id, chat_id, conversation_id, command, summary, schedule_type, schedule_expr,
                    timezone, next_run_at, condition_expr, repeat, status,
                    origin_user_text, origin_assistant_text, created_at, updated_at,
                    last_started_at, last_finished_at, fire_count, failure_count,
                    recovery_count, last_result_hash, duplicate_count, backoff_seconds,
                    backoff_until, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            task['id'], task['chat_id'], task['conversation_id'], task['command'],
            task.get('summary'), task['schedule_type'], task.get('schedule_expr'), task['timezone'],
            task.get('next_run_at'), task.get('condition_expr'), int(bool(task.get('repeat'))),
            task['status'], task.get('origin_user_text'), task.get('origin_assistant_text'),
            task['created_at'], task['updated_at'], task.get('last_started_at'),
            task.get('last_finished_at'), int(task.get('fire_count', 0)),
            int(task.get('failure_count', 0)), int(task.get('recovery_count', 0)),
            task.get('last_result_hash'), int(task.get('duplicate_count', 0)),
            float(task.get('backoff_seconds', 0) or 0), task.get('backoff_until'),
            task.get('last_error'),
        ))

    async def get_trigger_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT * FROM trigger_tasks WHERE id = ?', (task_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_trigger_tasks(self, active_only: bool = True) -> List[Dict[str, Any]]:
        conn = await self._get_conn()
        if active_only:
            cursor = await conn.execute('''
                SELECT * FROM trigger_tasks
                WHERE status NOT IN ('completed', 'cancelled', 'failed', 'paused')
                ORDER BY created_at ASC
            ''')
        else:
            cursor = await conn.execute('SELECT * FROM trigger_tasks ORDER BY created_at ASC')
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def update_trigger_task(self, task_id: str, **fields: Any):
        allowed = {
            'schedule_expr', 'next_run_at', 'status', 'updated_at', 'last_started_at',
            'last_finished_at', 'fire_count', 'failure_count', 'recovery_count', 'last_error',
            'last_result_hash', 'duplicate_count', 'backoff_seconds', 'backoff_until',
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        updates.setdefault('updated_at', time.time())
        assignments = ', '.join(f'{key} = ?' for key in updates)
        async with self._write() as conn:
            await conn.execute(
                f"UPDATE trigger_tasks SET {assignments} WHERE id = ? AND status<>'cancelled'",
                (*updates.values(), task_id),
            )

    async def cancel_trigger_tasks(self, task_id: Optional[str] = None) -> int:
        now = time.time()
        async with self._transaction() as conn:
            if task_id is None:
                cursor = await conn.execute('''
                    UPDATE trigger_tasks
                    SET status = 'cancelled', next_run_at = NULL, updated_at = ?
                    WHERE status NOT IN ('completed', 'cancelled', 'failed')
                ''', (now,))
            else:
                cursor = await conn.execute('''
                    UPDATE trigger_tasks
                    SET status = 'cancelled', next_run_at = NULL, updated_at = ?
                    WHERE id = ? AND status NOT IN ('completed', 'cancelled', 'failed')
                ''', (now, task_id))
            if task_id is None:
                await conn.execute('''
                    UPDATE trigger_runs
                    SET delivered_at = COALESCE(delivered_at, ?)
                    WHERE delivered_at IS NULL
                      AND task_id IN (
                          SELECT id FROM trigger_tasks WHERE status = 'cancelled'
                      )
                ''', (now,))
            else:
                await conn.execute('''
                    UPDATE trigger_runs
                    SET delivered_at = COALESCE(delivered_at, ?)
                    WHERE task_id = ? AND delivered_at IS NULL
                ''', (now, task_id))
            return max(0, int(cursor.rowcount or 0))

    async def resume_legacy_auto_paused_repeat_tasks(self) -> int:
        async with self._write() as conn:
            now = time.time()
            cursor = await conn.execute('''
                UPDATE trigger_tasks
                SET status = 'pending', next_run_at = ?, updated_at = ?, last_error = NULL,
                    failure_count = MAX(failure_count - 1, 0),
                    duplicate_count = 0, backoff_seconds = 0, backoff_until = NULL
                WHERE repeat = 1 AND status = 'failed'
                  AND (
                      last_error LIKE 'repeat 任务在 %已自动暂停%'
                      OR last_error LIKE '%消息风暴%自动暂停%'
                  )
            ''', (now, now))
            return max(0, int(cursor.rowcount or 0))

    async def create_trigger_run(
        self,
        task_id: str,
        scheduled_at: float,
        trigger_reason: str,
    ) -> Tuple[Dict[str, Any], bool]:
        # INSERT 之后要按 (task_id, scheduled_at) 把同一行读回来，必须同事务。
        async with self._transaction() as conn:
            owner = await conn.execute(
                "SELECT t.id FROM trigger_tasks t JOIN chat_sessions s ON s.id=t.conversation_id "
                "WHERE t.id=? AND t.status<>'cancelled' AND s.deleting=0",
                (task_id,),
            )
            if await owner.fetchone() is None:
                raise ConversationError('任务已取消或来源会话已删除。')
            run_id = f"trun_{uuid.uuid4().hex[:10]}"
            now = time.time()
            cursor = await conn.execute('''
                INSERT OR IGNORE INTO trigger_runs (
                    run_id, task_id, scheduled_at, started_at, status,
                    trigger_reason, created_at
                ) VALUES (?, ?, ?, ?, 'running', ?, ?)
            ''', (run_id, task_id, scheduled_at, now, trigger_reason, now))
            created = bool(cursor.rowcount)
            row_cursor = await conn.execute(
                'SELECT * FROM trigger_runs WHERE task_id = ? AND scheduled_at = ?',
                (task_id, scheduled_at),
            )
            row = await row_cursor.fetchone()
            if row is None:
                raise RuntimeError(f'无法创建 trigger run: {task_id}')
            return dict(row), created

    async def finish_trigger_run(self, run_id: str, **fields: Any):
        allowed = {
            'finished_at', 'status', 'trigger_reason', 'matched_conditions',
            'exit_code', 'output', 'output_path', 'error', 'notice_started_at',
            'notice_sent_at', 'delivery_started_at', 'delivered_at',
            'delivery_state', 'delivery_record_id', 'delivery_conversation_run_id',
            'delivery_error', 'delivery_retry_at', 'delivery_attempts',
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        assignments = ', '.join(f'{key} = ?' for key in updates)
        async with self._write() as conn:
            await conn.execute(
                f'UPDATE trigger_runs SET {assignments} WHERE run_id = ?',
                (*updates.values(), run_id),
            )

    async def claim_trigger_run_delivery(self, run_id: str, claimed_at: float) -> bool:
        """Atomically claim one finished trigger run for exactly-once delivery."""
        async with self._write() as conn:
            cursor = await conn.execute('''
                UPDATE trigger_runs
                SET delivery_started_at = ?, delivery_state = 'generating',
                    delivery_attempts = delivery_attempts + 1
                WHERE run_id = ?
                  AND finished_at IS NOT NULL
                  AND delivered_at IS NULL
                  AND delivery_started_at IS NULL
                  AND COALESCE(delivery_state, '') != 'paused'
                  AND (delivery_retry_at IS NULL OR delivery_retry_at <= ?)
            ''', (claimed_at, run_id, claimed_at))
            return bool(cursor.rowcount)

    async def trigger_delivery_has_progress(self, run: Dict[str, Any]) -> bool:
        """Never automatically replay a reply that may already have run tools."""
        owner = run.get('delivery_conversation_run_id')
        if not owner:
            return True  # Old interrupted deliveries have no trustworthy checkpoint.
        conn = await self._get_conn()
        cursor = await conn.execute('''SELECT EXISTS(
            SELECT 1 FROM global_messages WHERE
            json_extract(metadata, '$.run_id') = ?
            AND msg_type IN ('ai_reply', 'agent_result', 'media_reply', 'presentation_note')
            AND json_extract(metadata, '$.trigger_result') IS NULL
        ) OR EXISTS(
            SELECT 1 FROM turn_operations o JOIN conversation_turns t ON t.id=o.turn_id
            WHERE t.run_id=?
        )''', (owner, owner))
        row = await cursor.fetchone()
        await cursor.close()
        return bool(row[0])

    async def defer_trigger_delivery(self, run_id: str, reason: str, *, paused: bool = False):
        run = await self.get_trigger_run(run_id)
        if not run or run.get('delivered_at') is not None:
            return
        paused = paused or int(run.get('delivery_attempts') or 0) >= 3 or await self.trigger_delivery_has_progress(run)
        delay = min(300, 20 * 2 ** min(4, max(0, int(run.get('delivery_attempts') or 1) - 1)))
        await self.finish_trigger_run(
            run_id,
            delivery_started_at=None,
            delivery_state='paused' if paused else 'retry',
            delivery_error=reason[:1000],
            delivery_retry_at=None if paused else time.time() + delay,
        )

    async def get_trigger_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT * FROM trigger_runs WHERE run_id = ?', (run_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_latest_delivered_trigger_run(self, task_id: str) -> Optional[Dict[str, Any]]:
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT * FROM trigger_runs
            WHERE task_id = ? AND status = 'condition_matched' AND delivered_at IS NOT NULL
              AND (error IS NULL OR error = '')
            ORDER BY delivered_at DESC
            LIMIT 1
        ''', (task_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def suppress_trigger_runs(self, run_ids: List[str], reason: str) -> int:
        if not run_ids:
            return 0
        async with self._write() as conn:
            placeholders = ', '.join('?' for _ in run_ids)
            now = time.time()
            cursor = await conn.execute(
                f'''
                UPDATE trigger_runs
                SET delivered_at = COALESCE(delivered_at, ?),
                    status = 'suppressed',
                    trigger_reason = 'backlog_suppressed',
                    error = CASE WHEN error IS NULL OR error = '' THEN ? ELSE error END
                WHERE run_id IN ({placeholders}) AND delivered_at IS NULL
                ''',
                (now, reason, *run_ids),
            )
            return max(0, int(cursor.rowcount or 0))

    async def list_undelivered_trigger_runs(self) -> List[Dict[str, Any]]:
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT r.*, t.chat_id, t.conversation_id, t.command, t.schedule_type,
                   t.schedule_expr, t.timezone, t.condition_expr, t.repeat,
                   t.origin_user_text, t.origin_assistant_text
            FROM trigger_runs r
            JOIN trigger_tasks t ON t.id = r.task_id
            WHERE r.finished_at IS NOT NULL AND r.delivered_at IS NULL
              AND r.status IN ('completed', 'condition_matched', 'condition_unmatched', 'failed', 'interrupted')
              AND t.status != 'cancelled'
              AND COALESCE(r.delivery_state, '') != 'paused'
              AND (r.delivery_retry_at IS NULL OR r.delivery_retry_at <= ?)
            ORDER BY r.finished_at ASC
        ''', (time.time(),))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def finalize_interrupted_trigger_deliveries(self) -> List[Dict[str, Any]]:
        # 恢复领取状态，不把“开始投递”当成“已经送达”。
        async with self._transaction() as conn:
            cursor = await conn.execute('''
                SELECT r.*
                FROM trigger_runs r
                JOIN trigger_tasks t ON t.id = r.task_id
                WHERE r.finished_at IS NOT NULL
                  AND r.delivered_at IS NULL
                  AND r.delivery_started_at IS NOT NULL
                  AND t.status != 'cancelled'
                ORDER BY r.delivery_started_at ASC
            ''')
            rows = [dict(row) for row in await cursor.fetchall()]
            if not rows:
                return []
        for row in rows:
            await self.defer_trigger_delivery(row['run_id'], '服务重启中断回执，执行结果仍保留')
        return rows

    async def interrupt_running_trigger_runs(self) -> int:
        now = time.time()
        # 两条 UPDATE 必须同事务：第二条靠 delivered_at = now 关联第一条改过的行，
        # 中途崩溃会让 run 标成 interrupted 而 task 仍停在 running，之后
        # scheduled_at 撞 UNIQUE 约束、INSERT OR IGNORE 静默失败，任务永久不再执行。
        async with self._transaction() as conn:
            cursor = await conn.execute('''
                UPDATE trigger_runs
                SET status = 'interrupted', finished_at = ?,
                    delivered_at = ?,
                    error = COALESCE(error, 'Bot 进程退出，操作系统子进程不可恢复')
                WHERE status = 'running' AND finished_at IS NULL
            ''', (now, now))
            await conn.execute('''
                UPDATE trigger_tasks
                SET status = 'recovering', recovery_count = recovery_count + 1,
                    updated_at = ?, last_error = 'Bot 重启后重新执行任务'
                WHERE status = 'running'
                  AND EXISTS (
                      SELECT 1 FROM trigger_runs r
                      WHERE r.task_id = trigger_tasks.id
                        AND r.status = 'interrupted'
                        AND r.delivered_at = ?
                  )
            ''', (now, now))
            return max(0, int(cursor.rowcount or 0))

    async def prune_ephemeral_tables(self, now: Optional[float] = None) -> Dict[str, int]:
        """安全清理长期堆积的过期临时表记录，绝不触碰对话历史、用量统计、封禁记录与活跃状态。"""
        ts = float(time.time() if now is None else now)
        counts = {'sessions': 0, 'session_migrations': 0, 'clients': 0, 'queue': 0, 'mutations': 0}
        async with self._transaction() as conn:
            cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {row['name'] for row in await cur.fetchall()}
            await cur.close()
            if 'web_login_sessions' in tables:
                res = await conn.execute(
                    'DELETE FROM web_login_sessions WHERE revoked=1 OR expires_at < ?',
                    (ts - 7 * 86400,),
                )
                counts['sessions'] = max(0, int(res.rowcount or 0))
            if 'web_session_migrations' in tables and 'web_login_sessions' in tables:
                res = await conn.execute(
                    'DELETE FROM web_session_migrations WHERE session_id NOT IN (SELECT id FROM web_login_sessions)'
                )
                counts['session_migrations'] = max(0, int(res.rowcount or 0))
            if 'web_access_clients' in tables:
                res = await conn.execute(
                    'DELETE FROM web_access_clients WHERE blocked=0 AND failures=0 AND wait_until<=? AND last_seen<?',
                    (ts, ts - 30 * 86400),
                )
                counts['clients'] = max(0, int(res.rowcount or 0))
            if 'message_queue' in tables:
                res = await conn.execute(
                    "DELETE FROM message_queue WHERE status IN ('completed','cancelled','interrupted','edited','invalid') AND updated_at<?",
                    (ts - 30 * 86400,),
                )
                counts['queue'] = max(0, int(res.rowcount or 0))
            if 'conversation_mutation_requests' in tables:
                res = await conn.execute(
                    'DELETE FROM conversation_mutation_requests WHERE created_at<?',
                    (ts - 7 * 86400,),
                )
                counts['mutations'] = max(0, int(res.rowcount or 0))
            if 'global_messages_fts_dirty' in tables:
                from xgent_app.conversation_search import sync_fts_backfill_batch, sync_fts_dirty_batch
                await sync_fts_dirty_batch(conn, batch_size=500)
                await sync_fts_backfill_batch(conn, batch_size=2000)
        return counts
