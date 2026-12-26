"""Trigger-task management mixin for Workbench."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time

from xgent_app.conversations import current_scope

from .workbench_common import (
    _WORKBENCH_REQUEST_TTL_SECONDS,
    WorkbenchError,
    task_timing,
)
from .workbench_sources import reference_anchor, source_info


class WorkbenchTasksMixin:
    async def tasks(self, data):
        db = await self.db(); conn = await db._get_conn(); task_id = str(data.get('id') or '')
        if task_id:
            task = await db.get_trigger_task(task_id)
            if task is None: raise WorkbenchError('任务不存在', 404)
            owner = await db.get_session(task['conversation_id'])
            if owner is None or owner.get('deleting'): raise WorkbenchError('任务不存在', 404)
            task['conversation_name'] = owner['name']
            task['conversation_archived'] = bool(owner['archived'])
            task['source'] = source_info(owner, await reference_anchor(conn, task['conversation_id'], task_id))
            task_timing(task, task=True)
            before = data.get('before')
            boundary = json.loads(before) if before else [time.time()+1, '\uffff']
            if not isinstance(boundary,list) or len(boundary)!=2: raise WorkbenchError('运行记录游标无效')
            cur = await conn.execute('SELECT * FROM trigger_runs WHERE task_id=? AND (created_at,run_id)<(?,?) ORDER BY created_at DESC,run_id DESC LIMIT 51', (task_id, *boundary))
            runs = [dict(row) for row in await cur.fetchall()]; await cur.close()
            for run in runs:
                run['source'] = source_info(owner, await reference_anchor(conn, task['conversation_id'], run['run_id']))
                task_timing(run)
            return {'task': task, 'runs': runs[:50], 'next_cursor': json.dumps([runs[49]['created_at'],runs[49]['run_id']]) if len(runs)>50 else None}
        status = str(data.get('status') or '')
        kind = str(data.get('kind') or '')
        search = str(data.get('q') or '').strip()[:200]
        try:
            offset = max(0, int(data.get('offset') or 0))
        except (ValueError, TypeError, OverflowError):
            raise WorkbenchError('任务分页位置无效') from None
        source = str(data.get('source_conversation_id') or '')
        clauses, params = ["conversation_id IN (SELECT id FROM chat_sessions WHERE deleting=0)"], []
        if source and source != 'all':
            clauses.append('conversation_id=?'); params.append(source)
        if kind == 'condition':
            clauses.append("COALESCE(condition_expr, '') != ''")
        elif kind in ('cron', 'once', 'immediate'):
            clauses.append('schedule_type=?'); params.append(kind)
        elif kind:
            raise WorkbenchError('触发方式无效')
        if search:
            # Treat SQL wildcard characters as literal search text.
            pattern = '%' + search.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
            clauses.append("(summary LIKE ? ESCAPE '!' OR command LIKE ? ESCAPE '!' OR id LIKE ? ESCAPE '!')")
            params.extend([pattern] * 3)
        count_clauses, count_params = list(clauses), list(params)
        if status:
            clauses.append('status=?'); params.append(status)
        condition = 'WHERE ' + ' AND '.join(clauses) if clauses else ''
        cur = await conn.execute(f'SELECT COUNT(*) FROM trigger_tasks {condition}', params)
        total = (await cur.fetchone())[0]; await cur.close()
        # A saved page can become empty after cross-channel cancellation/filter changes.
        offset = min(offset, max(0, (total - 1) // 50 * 50))
        cur = await conn.execute(f'SELECT * FROM trigger_tasks {condition} ORDER BY created_at DESC, id DESC LIMIT 51 OFFSET ?', (*params, offset))
        rows = [dict(r) for r in await cur.fetchall()]; await cur.close()
        cur = await conn.execute('SELECT status, COUNT(*) AS count FROM trigger_tasks WHERE ' + ' AND '.join(count_clauses) + ' GROUP BY status', count_params)
        counts = {r['status']: r['count'] for r in await cur.fetchall()}; await cur.close()
        sources = await db.get_all_sessions()
        owners = {item['id']: item for item in sources}
        for task in rows:
            task_timing(task, task=True)
            owner = owners.get(task['conversation_id'], {})
            task['conversation_name'] = owner.get('name', task['conversation_id'])
            task['conversation_archived'] = bool(owner.get('archived'))
            task['source'] = source_info(owner, await reference_anchor(conn, task['conversation_id'], task['id']))
        return {'sources': sources, 'source_conversation_id': source, 'items': rows[:50], 'offset': offset, 'total': total, 'counts': counts,
                'next_offset': offset+50 if len(rows)>50 else None,
                'timezone': self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE}

    async def create_task(self, data):
        request_id = str(data.get('request_id') or '')
        if not re.fullmatch(r'[a-zA-Z0-9_-]{16,80}', request_id): raise WorkbenchError('缺少有效的请求标识')
        fields = {key: data[key] for key in ('command','task','after','at','cron','when','repeat','timezone') if key in data}
        if not isinstance(fields.get('command'), str) or not fields['command'].strip(): raise WorkbenchError('命令不能为空')
        if 'repeat' in fields and not isinstance(fields['repeat'],bool): raise WorkbenchError('重复监控必须是布尔值')
        if any(not isinstance(v,str) for k,v in fields.items() if k!='repeat'): raise WorkbenchError('任务参数必须是文本')
        fingerprint = hashlib.sha256(json.dumps({'conversation_id': current_scope().conversation_id, **fields}, sort_keys=True).encode()).hexdigest(); db = await self.db()
        async with self._mutation_lock:
            async with db._transaction() as conn:
                await conn.execute('DELETE FROM workbench_requests WHERE created_at < ? AND result IS NOT NULL', (time.time() - _WORKBENCH_REQUEST_TTL_SECONDS,))
                cur = await conn.execute('SELECT * FROM workbench_requests WHERE request_id=?', (request_id,))
                previous = await cur.fetchone(); await cur.close()
                if previous:
                    if previous['fingerprint'] != fingerprint: raise WorkbenchError('请求标识已用于其他任务', 409)
                    if previous['result']: return json.loads(previous['result'])
                    raise WorkbenchError('此请求可能已执行，请先检查任务列表，不要重复创建', 409)
                await conn.execute('INSERT INTO workbench_requests VALUES (?,?,NULL,?)', (request_id,fingerprint,time.time()))
            async def perform():
                try:
                    result = await self.ns['SelfTriggerManager'].register_from_fields(**fields,
                        chat_id=self.ns['BotConfig'].AUTHORIZED_USER_ID, conversation_id=current_scope().conversation_id)
                    response = {'ok': True, 'message': result}
                except Exception as exc:
                    failure = self.ns['GlobalRecorder'].format_error(exc)
                    logger = self.ns.get('logger')
                    if logger is not None:
                        logger.warning('工作台创建定时任务失败: %s', failure)
                    response = {'ok': False, 'error': failure}
                async with db._write() as conn:
                    await conn.execute('UPDATE workbench_requests SET result=? WHERE request_id=?', (json.dumps(response),request_id))
                return response
            return await asyncio.shield(self.background(perform()))

    async def cancel_tasks(self, data):
        if data.get('confirm') is not True: raise WorkbenchError('取消任务需要确认')
        ids = data.get('ids')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100: raise WorkbenchError('请选择 1–100 个任务')
        db = await self.db()
        for task_id in ids:
            task = await db.get_trigger_task(str(task_id))
            if task is None:
                raise WorkbenchError('任务不存在', 404)
            owner = await db.get_session(task['conversation_id'])
            if owner is None or owner.get('deleting'):
                raise WorkbenchError('任务来源已不存在', 404)
        results = [await self.ns['SelfTriggerManager'].cancel(str(task_id)) for task_id in ids]
        return {'ok': True, 'messages': results}

    async def _require_owned_task(self, task_id: str):
        db = await self.db()
        task = await db.get_trigger_task(task_id)
        if task is None:
            raise WorkbenchError('任务不存在', 404)
        owner = await db.get_session(task['conversation_id'])
        if owner is None or owner.get('deleting'):
            raise WorkbenchError('任务来源已不存在', 404)
        return task

    async def pause_task(self, data):
        task_id = str(data.get('id') or '').strip()
        if not task_id:
            raise WorkbenchError('缺少任务 ID')
        await self._require_owned_task(task_id)
        try:
            msg = await self.ns['SelfTriggerManager'].pause(task_id)
        except ValueError as exc:
            raise WorkbenchError(str(exc), 409) from None
        return {'ok': True, 'message': msg, 'task': await (await self.db()).get_trigger_task(task_id)}

    async def resume_task(self, data):
        task_id = str(data.get('id') or '').strip()
        if not task_id:
            raise WorkbenchError('缺少任务 ID')
        await self._require_owned_task(task_id)
        try:
            msg = await self.ns['SelfTriggerManager'].resume(task_id)
        except ValueError as exc:
            raise WorkbenchError(str(exc), 409) from None
        return {'ok': True, 'message': msg, 'task': await (await self.db()).get_trigger_task(task_id)}

    async def run_task_now(self, data):
        if data.get('confirm') is not True:
            raise WorkbenchError('立即试跑任务需要确认')
        task_id = str(data.get('id') or '').strip()
        if not task_id:
            raise WorkbenchError('缺少任务 ID')
        await self._require_owned_task(task_id)
        try:
            msg = await self.ns['SelfTriggerManager'].run_now(task_id)
        except ValueError as exc:
            raise WorkbenchError(str(exc), 409) from None
        return {'ok': True, 'message': msg}
