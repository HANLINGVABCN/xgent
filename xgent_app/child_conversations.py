"""Reusable child conversations and exact background-request results.

Children own their context and runs, but share files with their parent. Jobs are
admitted by the existing server queue; the CLI never runs a second model engine.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid

from .conversations import ConversationChanged, ConversationError
from .queue_store import one, rows


TERMINAL_STATUSES = {'completed', 'failed', 'stopped', 'interrupted', 'cancelled',
                     'invalidated', 'withdrawn', 'empty'}
VALID_SUBAGENT_ROLES = frozenset({'subagent', 'fast', 'chat'})
VALID_REPORT_STAGES = frozenset({'progress', 'final'})
VALID_FINAL_REPORT_STATUSES = frozenset({'completed', 'failed', 'blocked'})
VALID_PROGRESS_REPORT_STATUSES = frozenset({'running', 'in_progress', 'warning'})


def format_formal_subagent_report(report: dict) -> str:
    """Render a clean, zero-redundancy structured report submitted via ``report_to_parent``."""
    lines = [
        f"汇报状态: {report.get('status') or 'completed'}",
        f"核心结论: {report.get('summary') or ''}",
    ]
    details = str(report.get('details') or '').strip()
    if details:
        lines.append(f"详细结果:\n{details}")
    artifacts = report.get('artifacts') or []
    if artifacts:
        lines.append("关联产物:\n" + "\n".join(f"- {a}" for a in artifacts))
    blockers = str(report.get('blockers') or '').strip()
    if blockers:
        lines.append(f"阻塞/失败原因: {blockers}")
    return "\n".join(lines)

_REPORT_BLOCK_RE = re.compile(
    r'\[SUBAGENT_REPORT\]\s*(.*?)\s*\[/SUBAGENT_REPORT\]',
    re.IGNORECASE | re.DOTALL,
)
_REPORT_FIELD_RE = re.compile(r'^\s*([^\s:：]+)\s*[:：]\s*(.*)$')


def parse_subagent_report(reply: str) -> dict:
    """Parse optional structured ``[SUBAGENT_REPORT]`` block without rejecting plain prose."""
    text = str(reply or '').strip()
    if not text:
        return {'protocol': 'none', 'status': None, 'fields': {}}
    match = _REPORT_BLOCK_RE.search(text)
    if not match:
        return {'protocol': 'plain', 'status': None, 'fields': {}}
    fields: dict[str, str] = {}
    current_key: str | None = None
    key_map = {
        '状态': 'status', 'status': 'status',
        '结论': 'conclusion', 'conclusion': 'conclusion',
        '关键结果与产物': 'artifacts', '结果': 'artifacts', '产物': 'artifacts', 'artifacts': 'artifacts', 'results': 'artifacts',
        '未完成或阻塞项': 'blockers', '未完成项': 'blockers', '阻塞项': 'blockers', '问题': 'blockers', 'blockers': 'blockers',
    }
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _REPORT_FIELD_RE.match(line)
        if m:
            norm = key_map.get(m.group(1).strip().lower()) or key_map.get(m.group(1).strip())
            if norm:
                current_key = norm
                fields[norm] = m.group(2).strip()
                continue
        if current_key:
            fields[current_key] = (fields.get(current_key, '') + '\n' + line).strip()
    raw_status = str(fields.get('status') or '').strip().lower()
    declared = None
    if raw_status:
        token = re.split(r'[\s|,，/（(]+', raw_status)[0]
        if token in {'completed', 'done', 'ok', 'success', '已完成', '完成', '成功'}:
            declared = 'completed'
        elif token in {'failed', 'fail', 'error', '失败', '异常'}:
            declared = 'failed'
        elif token in {'blocked', 'block', 'incomplete', '受阻', '阻塞', '未完成'}:
            declared = 'blocked'
    return {'protocol': 'structured', 'status': declared, 'fields': fields}


def _shell_join_command(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if os.name == 'nt' else shlex.join(argv)


def build_subagent_callback_task(
    *,
    parent_id: str,
    request_id: str,
    prompt_text: str,
    chat_id: int,
    name: str | None = None,
    timezone: str | None = None,
    entry_script: Path | None = None,
) -> dict:
    """Build a durable SelfTriggerManager callback task that waits on one child job."""
    entry = (entry_script or (Path(__file__).resolve().parents[1] / 'xgent_conversation.py')).resolve()
    command = _shell_join_command([
        sys.executable, str(entry), 'wait', '--parent', str(parent_id), '--request-id', str(request_id),
    ])
    label = str(name).strip() if name and str(name).strip() else ' '.join(str(prompt_text or '').split())[:60]
    summary = (f'子智能体：{label}' if label else '子智能体任务')[:600]
    tz = str(timezone or os.getenv('TRIGGER_TIMEZONE') or 'Asia/Shanghai').strip() or 'Asia/Shanghai'
    now = time.time()
    return {
        'id': 'trg_' + uuid.uuid4().hex[:12],
        'chat_id': int(chat_id),
        'conversation_id': str(parent_id),
        'command': command,
        'summary': summary,
        'schedule_type': 'immediate',
        'schedule_expr': None,
        'timezone': tz,
        'next_run_at': now,
        'condition_expr': None,
        'repeat': False,
        'status': 'pending',
        'origin_user_text': str(prompt_text or '')[:4000],
        'created_at': now,
        'updated_at': now,
    }


def object_dict(value):
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value or '{}')
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


async def config(conn, key, default=None):
    row = await one(conn, 'SELECT value FROM config WHERE key=?', (key,))
    return json.loads(row['value']) if row else default


async def migrate_children(conn):
    columns = {row['name'] for row in await rows(conn, 'PRAGMA table_info(chat_sessions)')}
    if 'owner_conversation_id' not in columns:
        await conn.execute('ALTER TABLE chat_sessions ADD COLUMN owner_conversation_id TEXT')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_conversation_owner ON chat_sessions(owner_conversation_id)')
    await conn.execute('''CREATE TABLE IF NOT EXISTS conversation_jobs (
        id TEXT PRIMARY KEY,parent_conversation_id TEXT NOT NULL,parent_generation INTEGER NOT NULL,
        conversation_id TEXT NOT NULL,generation INTEGER NOT NULL,text TEXT NOT NULL,
        source_skill TEXT,status TEXT NOT NULL,queue_id TEXT,trigger_task_id TEXT UNIQUE,current_run_id TEXT,
        created_at REAL NOT NULL,updated_at REAL NOT NULL,error TEXT)''')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_conversation_jobs_pending ON conversation_jobs(status,created_at)')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_conversation_jobs_owner ON conversation_jobs(parent_conversation_id,conversation_id)')
    job_columns = {row['name'] for row in await rows(conn, 'PRAGMA table_info(conversation_jobs)')}
    if 'current_run_id' not in job_columns:
        await conn.execute('ALTER TABLE conversation_jobs ADD COLUMN current_run_id TEXT')
    if 'role' not in job_columns:
        await conn.execute('ALTER TABLE conversation_jobs ADD COLUMN role TEXT')
    if 'require_report' not in job_columns:
        await conn.execute('ALTER TABLE conversation_jobs ADD COLUMN require_report INTEGER NOT NULL DEFAULT 0')
    await conn.execute('''CREATE TABLE IF NOT EXISTS conversation_job_reports (
        id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        parent_conversation_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        run_id TEXT,
        stage TEXT NOT NULL,
        status TEXT NOT NULL,
        summary TEXT NOT NULL,
        details TEXT,
        artifacts_json TEXT,
        blockers TEXT,
        created_at REAL NOT NULL
    )''')
    await conn.execute('CREATE INDEX IF NOT EXISTS idx_job_reports_job ON conversation_job_reports(job_id,created_at)')


async def descendant_ids(conn, cid):
    # UNION also terminates malformed cycles in restored data. Branch provenance
    # (parent_conversation_id) deliberately does not participate in ownership.
    return [row['id'] for row in await rows(conn, '''WITH RECURSIVE children(id) AS (
        SELECT id FROM chat_sessions WHERE owner_conversation_id=? AND id<>?
        UNION SELECT s.id FROM chat_sessions s JOIN children c ON s.owner_conversation_id=c.id WHERE s.id<>?
        ) SELECT id FROM children''', (cid, cid, cid))]


class ChildConversationStore:
    async def _child_parent(self, conn, parent_id, generation=None):
        parent = await one(conn, 'SELECT * FROM chat_sessions WHERE id=?', (parent_id,))
        if not parent or parent['deleting']:
            raise ConversationChanged('父对话不存在或已删除。')
        if generation is not None and generation != parent['generation']:
            raise ConversationChanged('父对话上下文已改变，本次任务未提交。')
        return parent

    async def _new_child(self, conn, parent, name):
        if parent['archived'] and name is None:
            count=await one(conn,'SELECT COUNT(*) n FROM chat_sessions WHERE owner_conversation_id=?',(parent['id'],))
            name='子对话 '+str(count['n']+1)
        cid = await self._new_conversation(conn, name)
        await conn.execute('UPDATE chat_sessions SET owner_conversation_id=?,group_id=? WHERE id=?',
                           (parent['id'], parent['group_id'], cid))
        if parent['archived']:
            from .archive_conversations import archive_origin, ARCHIVE_GROUP_ID
            await conn.execute('UPDATE chat_sessions SET archived=1,group_id=?,archive_origin=?,title_auto_pending=0 WHERE id=?',
                               (ARCHIVE_GROUP_ID,json.dumps({**archive_origin(parent),'pinned':False},ensure_ascii=False),cid))
        return cid

    async def create_child_conversation(self, parent_id, name=None, *, generation=None, request_id=None):
        if name is not None and (not str(name).strip() or len(str(name).strip()) > 80):
            raise ConversationError('会话名称需要 1–80 个字符。')
        name = str(name).strip() if name is not None else None
        async with self._transaction() as conn:
            parent = await self._child_parent(conn, parent_id, generation)
            if request_id:
                old = await one(conn, 'SELECT * FROM conversation_mutation_requests WHERE request_id=?', (request_id,))
                if old:
                    response = object_dict(old['response'])
                    if (old['operation'] != 'create_child' or old['conversation_id'] != parent_id
                            or response.get('requested_name') != name):
                        raise ConversationChanged('请求标识已用于另一项操作。')
                    child = await one(conn, 'SELECT id FROM chat_sessions WHERE id=? AND deleting=0', (response.get('conversation_id'),))
                    if not child:
                        raise ConversationChanged('该请求创建的子对话已删除，不会重新创建。')
                    return response
            cid = await self._new_child(conn, parent, name)
            response = {'ok': True, 'conversation_id': cid, 'parent_conversation_id': parent_id,
                        'requested_name': name}
            if request_id:
                await conn.execute('INSERT INTO conversation_mutation_requests VALUES(?,?,?,?,?)',
                    (request_id, 'create_child', parent_id, json.dumps(response, ensure_ascii=False), time.time()))
            await self._bump_conversation_revision(conn)
            return response

    async def submit_conversation_job(self, parent_id, text, *, request_id=None, conversation_id=None,
                                      name=None, generation=None, source_skill=None, callback=None, role=None,
                                      require_report=False):
        if not isinstance(text, str) or not text.strip():
            raise ConversationError('任务内容不能为空。')
        if name is not None and (not str(name).strip() or len(str(name).strip()) > 80):
            raise ConversationError('会话名称需要 1–80 个字符。')
        norm_role = str(role or '').strip().lower() or None
        if norm_role is not None and norm_role not in VALID_SUBAGENT_ROLES:
            raise ConversationError(f'无效的子代理角色: {role}（支持 subagent / fast / chat）')
        request_id = request_id or uuid.uuid4().hex
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', request_id):
            raise ConversationError('请求标识格式无效。')
        async with self._transaction() as conn:
            old = await one(conn, 'SELECT * FROM conversation_jobs WHERE id=?', (request_id,))
            if old:
                if (old['parent_conversation_id'] != parent_id or old['text'] != text
                        or old['source_skill'] != source_skill
                        or conversation_id and old['conversation_id'] != conversation_id):
                    raise ConversationChanged('请求标识已用于另一条任务。')
                return old
            parent = await self._child_parent(conn, parent_id, generation)
            if source_skill and not await self._job_skill_enabled(conn, source_skill):
                raise ConversationError('该技能已关闭，未创建后台助手任务。')
            if conversation_id:
                child = await one(conn, 'SELECT * FROM chat_sessions WHERE id=?', (conversation_id,))
                if (not child or child['deleting']
                        or child['owner_conversation_id'] != parent_id):
                    raise ConversationChanged('目标不是这个父对话的可用子对话。')
            else:
                cid = await self._new_child(conn, parent, str(name).strip() if name is not None else None)
                child = await one(conn, 'SELECT * FROM chat_sessions WHERE id=?', (cid,))
            if callback:
                if callback['conversation_id'] != parent_id:
                    raise ConversationChanged('后台结果的目标父对话不匹配。')
                await self._insert_trigger_task(conn, callback)
            now = time.time()
            await conn.execute('''INSERT INTO conversation_jobs
                (id,parent_conversation_id,parent_generation,conversation_id,generation,text,source_skill,
                 status,trigger_task_id,role,require_report,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'pending',?,?,?,?,?)''',
                (request_id, parent_id, parent['generation'], child['id'], child['generation'], text,
                 source_skill, callback['id'] if callback else None, norm_role, int(bool(require_report)), now, now))
            await self._bump_conversation_revision(conn)
            return await one(conn, 'SELECT * FROM conversation_jobs WHERE id=?', (request_id,))

    async def resolve_active_child_job(self, child_id, run_id=None):
        """Find the active job in ``child_id`` matching ``run_id``, or the latest pending/queued job."""
        conn = await self._get_conn()
        if run_id:
            exact = await one(
                conn,
                "SELECT j.* FROM conversation_jobs j "
                "LEFT JOIN message_queue q ON q.request_key='conversation-job:'||j.id "
                "WHERE j.conversation_id=? AND (j.current_run_id=? OR q.run_id=?) "
                "ORDER BY j.created_at DESC LIMIT 1",
                (child_id, run_id, run_id),
            )
            if exact:
                return exact
        pending = await one(
            conn,
            "SELECT * FROM conversation_jobs WHERE conversation_id=? AND status IN ('pending','queued') "
            "ORDER BY created_at DESC LIMIT 1",
            (child_id,),
        )
        if pending:
            return pending
        return await one(
            conn,
            'SELECT * FROM conversation_jobs WHERE conversation_id=? ORDER BY created_at DESC LIMIT 1',
            (child_id,),
        )

    async def record_job_report(
        self,
        *,
        job_id: str,
        parent_conversation_id: str,
        conversation_id: str,
        run_id: str | None = None,
        stage: str = 'final',
        status: str = 'completed',
        summary: str = '',
        details: str = '',
        artifacts=None,
        blockers: str = '',
    ) -> dict:
        norm_stage = str(stage or 'final').strip().lower()
        if norm_stage not in VALID_REPORT_STAGES:
            raise ConversationError(f'无效的汇报阶段 stage={stage}（仅支持 progress / final）')
        norm_status = str(status or ('running' if norm_stage == 'progress' else 'completed')).strip().lower()
        if norm_stage == 'final':
            if norm_status not in VALID_FINAL_REPORT_STATUSES:
                raise ConversationError(f'最终汇报 status 必须为 completed / failed / blocked，当前: {status}')
        else:
            if norm_status not in VALID_PROGRESS_REPORT_STATUSES:
                norm_status = 'running'
        norm_summary = str(summary or '').strip()
        if not norm_summary:
            raise ConversationError('汇报摘要 summary 不能为空。')
        norm_details = str(details or '').strip()
        norm_blockers = str(blockers or '').strip()
        norm_artifacts = [str(item).strip() for item in (artifacts or []) if str(item).strip()][:50]
        report_id = 'rep_' + uuid.uuid4().hex[:12]
        now = time.time()
        async with self._transaction() as conn:
            await conn.execute(
                '''INSERT INTO conversation_job_reports
                (id,job_id,parent_conversation_id,conversation_id,run_id,stage,status,
                 summary,details,artifacts_json,blockers,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    report_id, job_id, parent_conversation_id, conversation_id, run_id,
                    norm_stage, norm_status, norm_summary[:4000], norm_details[:32000],
                    json.dumps(norm_artifacts, ensure_ascii=False), norm_blockers[:4000], now,
                ),
            )
        return {
            'id': report_id,
            'job_id': job_id,
            'parent_conversation_id': parent_conversation_id,
            'conversation_id': conversation_id,
            'run_id': run_id,
            'stage': norm_stage,
            'status': norm_status,
            'summary': norm_summary[:4000],
            'details': norm_details[:32000],
            'artifacts': norm_artifacts,
            'blockers': norm_blockers[:4000],
            'created_at': now,
        }

    async def list_job_reports(self, job_id: str) -> list[dict]:
        conn = await self._get_conn()
        fetched = await rows(
            conn,
            'SELECT * FROM conversation_job_reports WHERE job_id=? ORDER BY created_at,id',
            (job_id,),
        )
        items = []
        for row in fetched:
            try:
                artifacts = json.loads(row.get('artifacts_json') or '[]')
                if not isinstance(artifacts, list):
                    artifacts = []
            except (TypeError, ValueError):
                artifacts = []
            items.append({
                'id': row['id'],
                'job_id': row['job_id'],
                'parent_conversation_id': row['parent_conversation_id'],
                'conversation_id': row['conversation_id'],
                'run_id': row.get('run_id'),
                'stage': row['stage'],
                'status': row['status'],
                'summary': row['summary'],
                'details': row.get('details') or '',
                'artifacts': artifacts,
                'blockers': row.get('blockers') or '',
                'created_at': row['created_at'],
            })
        return items

    async def active_conversation_job_role(self, conversation_id):
        """Return the requested routing role for the latest job on a child conversation."""
        conn = await self._get_conn()
        row = await one(
            conn,
            "SELECT role FROM conversation_jobs WHERE conversation_id=? AND role IS NOT NULL "
            "ORDER BY CASE WHEN status IN ('pending','queued') THEN 0 ELSE 1 END, created_at DESC LIMIT 1",
            (conversation_id,),
        )
        role = str((row or {}).get('role') or '').strip().lower()
        return role if role in VALID_SUBAGENT_ROLES else 'subagent'

    async def list_child_conversations(self, parent_id, *, limit=30):
        """List non-deleting child conversations owned by ``parent_id`` with latest job info."""
        conn = await self._get_conn()
        cap = max(1, min(100, int(limit or 30)))
        children = await rows(
            conn,
            'SELECT id,name,generation,last_active,created_at FROM chat_sessions '
            'WHERE owner_conversation_id=? AND deleting=0 ORDER BY last_active DESC, created_at DESC LIMIT ?',
            (parent_id, cap),
        )
        runs = await config(conn, 'conversation_runs', {}) or {}
        items = []
        for child in children:
            cid = child['id']
            latest_job = await one(
                conn,
                'SELECT id,status,role,trigger_task_id,created_at,updated_at,error '
                'FROM conversation_jobs WHERE parent_conversation_id=? AND conversation_id=? '
                'ORDER BY created_at DESC LIMIT 1',
                (parent_id, cid),
            )
            running = runs.get(cid)
            if running:
                effective_status = 'running'
            elif latest_job and latest_job['status'] == 'queued':
                try:
                    live = await self.conversation_job_result(latest_job['id'], parent_id, include_content=False)
                    effective_status = live.get('status') or latest_job['status']
                except Exception:
                    effective_status = latest_job['status']
            elif latest_job:
                effective_status = latest_job['status']
            else:
                effective_status = 'idle'
            items.append({
                'conversation_id': cid,
                'name': child.get('name') or cid,
                'running': bool(running),
                'active_run_id': running.get('run_id') if isinstance(running, dict) else None,
                'latest_request_id': latest_job['id'] if latest_job else None,
                'latest_status': effective_status,
                'role': (latest_job.get('role') if latest_job else None) or 'subagent',
                'trigger_task_id': latest_job['trigger_task_id'] if latest_job else None,
                'updated_at': child.get('last_active'),
            })
        return items

    async def list_child_recent_messages(self, child_id, parent_id, *, limit=6):
        """Read the latest visible messages in a child conversation owned by ``parent_id``."""
        conn = await self._get_conn()
        child = await one(conn, 'SELECT id,name,owner_conversation_id,deleting FROM chat_sessions WHERE id=?', (child_id,))
        if not child or child['deleting'] or child['owner_conversation_id'] != parent_id:
            raise ConversationChanged('目标不是这个父对话的可用子对话。')
        cap = max(1, min(20, int(limit or 6)))
        fetched = await rows(
            conn,
            "SELECT id,msg_type,role,content,timestamp,metadata FROM global_messages "
            "WHERE session_id=? AND withdrawn=0 AND msg_type IN ('user_text','ai_reply','runtime_error','presentation_note') "
            "ORDER BY id DESC LIMIT ?",
            (child_id, cap * 2),
        )
        from .message_policy import is_non_conversation_error
        visible = []
        for row in fetched:
            meta = object_dict(row['metadata'])
            if meta.get('ui_only') or meta.get('ui_audit') or is_non_conversation_error(row['msg_type'], meta):
                continue
            visible.append({
                'record_id': row['id'],
                'msg_type': row['msg_type'],
                'role': row['role'],
                'text': str(row['content'] or ''),
                'timestamp': row['timestamp'],
            })
            if len(visible) >= cap:
                break
        visible.reverse()
        return {'conversation_id': child_id, 'name': child.get('name') or child_id, 'messages': visible}

    @staticmethod
    async def _job_skill_enabled(conn, skill):
        disabled = await config(conn, 'disabled_skills', [])
        hidden = await config(conn, 'hidden_skills', [])
        return skill not in (disabled if isinstance(disabled, list) else []) and skill not in (hidden if isinstance(hidden, list) else [])

    async def get_conversation_job(self, request_id, parent_id=None):
        job = await one(await self._get_conn(), 'SELECT * FROM conversation_jobs WHERE id=?', (request_id,))
        if job and parent_id is not None and job['parent_conversation_id'] != parent_id:
            raise ConversationChanged('该任务不属于这个父对话。')
        return job

    async def conversation_job_valid(self, job):
        conn = await self._get_conn()
        parent = await one(conn, 'SELECT generation,deleting FROM chat_sessions WHERE id=?', (job['parent_conversation_id'],))
        child = await one(conn, 'SELECT generation,deleting FROM chat_sessions WHERE id=?', (job['conversation_id'],))
        return bool(parent and child and not parent['deleting'] and not child['deleting']
                    and child['generation'] == job['generation']
                    and job['status'] not in {'cancelled', 'invalidated'}
                    and (not job['source_skill'] or await self._job_skill_enabled(conn, job['source_skill'])))

    async def conversation_job_for_trigger(self, task_id):
        return await one(await self._get_conn(), 'SELECT * FROM conversation_jobs WHERE trigger_task_id=?', (task_id,))

    async def conversation_job_for_form(self, pending):
        if not pending.reply_group_id:
            return None
        return await one(await self._get_conn(), '''SELECT j.* FROM conversation_jobs j
            JOIN message_queue q ON q.request_key='conversation-job:'||j.id
            WHERE j.conversation_id=? AND EXISTS (
                SELECT 1 FROM global_messages m WHERE m.session_id=j.conversation_id AND m.id>=q.record_id
                AND json_extract(CASE WHEN json_valid(m.metadata) THEN m.metadata ELSE '{}' END,'$.run_id')=q.run_id
                AND json_extract(CASE WHEN json_valid(m.metadata) THEN m.metadata ELSE '{}' END,'$.reply_group_id')=?)
            ORDER BY j.created_at DESC LIMIT 1''', (pending.conversation_id, pending.reply_group_id))

    async def bind_conversation_job_run(self, pending):
        job = await self.conversation_job_for_form(pending)
        if job is None:
            return
        from .conversations import current_scope
        scope = current_scope()
        async with self._transaction() as conn:
            fresh = await one(conn, 'SELECT status FROM conversation_jobs WHERE id=?', (job['id'],))
            if not fresh or fresh['status'] in {'cancelled', 'invalidated'}:
                raise ConversationChanged('后台任务已取消，表单不会继续执行。')
            if job['conversation_id'] != scope.conversation_id or job['generation'] != scope.generation:
                raise ConversationChanged('表单不属于当前后台任务。')
            await conn.execute('UPDATE conversation_jobs SET current_run_id=?,updated_at=? WHERE id=?',
                               (scope.run_id, time.time(), job['id']))

    async def pending_conversation_jobs(self):
        return await rows(await self._get_conn(), "SELECT * FROM conversation_jobs WHERE status IN ('pending','queued') ORDER BY created_at,id")

    async def bind_conversation_job_queue(self, request_id, queue_id):
        async with self._transaction() as conn:
            await conn.execute("UPDATE conversation_jobs SET queue_id=?,status='queued',updated_at=? WHERE id=? AND status='pending'",
                               (queue_id, time.time(), request_id))

    async def settle_conversation_job(self, request_id, status):
        if status not in TERMINAL_STATUSES:
            return
        async with self._transaction() as conn:
            await conn.execute("UPDATE conversation_jobs SET status=?,updated_at=? WHERE id=? AND status IN ('pending','queued')",
                               (status, time.time(), request_id))

    async def cancel_conversation_job(self, request_id, parent_id=None, *, reason='任务已取消'):
        result = await self.conversation_job_result(request_id, parent_id, include_content=False, _allow_invalid=True)
        async with self._transaction() as conn:
            job = await one(conn, 'SELECT * FROM conversation_jobs WHERE id=?', (request_id,))
            if not job or parent_id is not None and job['parent_conversation_id'] != parent_id:
                raise ConversationChanged('未找到这个父对话的任务。')
            await conn.execute("UPDATE conversation_jobs SET status='cancelled',error=?,updated_at=? WHERE id=?",
                               (reason, time.time(), request_id))
            if job['trigger_task_id']:
                await conn.execute("UPDATE trigger_tasks SET status='cancelled',next_run_at=NULL,updated_at=? WHERE id=?",
                                   (time.time(), job['trigger_task_id']))
            await conn.execute("UPDATE message_queue SET status='cancelled',revision=revision+1,updated_at=? "
                               "WHERE request_key=? AND status IN ('pending','paused','invalid')",
                               (time.time(), 'conversation-job:' + request_id))
            runs = await config(conn, 'conversation_runs', {})
            running = runs.get(job['conversation_id'])
            if running and result.get('run_id') == running['run_id']:
                running['stop_requested'] = True
                await conn.execute('UPDATE config SET value=? WHERE key=?',
                                   (json.dumps(runs, ensure_ascii=False), 'conversation_runs'))
            from .queue_store import bump
            await bump(conn)
        return {**job, 'status': 'cancelled', 'error': reason}

    async def conversation_job_result(self, request_id, parent_id=None, *, include_content=True, _allow_invalid=False):
        job = await self.get_conversation_job(request_id, parent_id)
        if not job:
            raise ConversationChanged('任务记录不存在；不会取其他回合的结果。')
        base = {'ok': True, 'request_id': job['id'], 'conversation_id': job['conversation_id'],
                'parent_conversation_id': job['parent_conversation_id'], 'trigger_task_id': job['trigger_task_id'],
                'role': job.get('role') or 'subagent', 'require_report': bool(job.get('require_report')),
                'status': job['status'], 'complete': False, 'reply': '', 'finish_note': '',
                'report': None, 'formal_report_text': '', 'progress_reports': [],
                'report_missing': False, 'report_protocol': 'none', 'report_status': job['status'],
                'replies': [], 'tool_results': [], 'media': [], 'errors': []}
        if not _allow_invalid and not await self.conversation_job_valid(job):
            status = 'cancelled' if job['status'] == 'cancelled' else 'invalidated'
            return {**base, 'ok': False, 'status': status, 'complete': True,
                    'error': job['error'] or '所属对话或上下文已改变，任务结果不会改投其他回合。'}
        conn = await self._get_conn()
        item = await one(conn, 'SELECT * FROM message_queue WHERE request_key=?', ('conversation-job:' + request_id,))
        if not item:
            if job['status'] != 'pending':
                return {**base, 'ok': False, 'status': 'interrupted', 'complete': True,
                        'error': '任务接收记录未恢复，不会自动重复发送。'}
            return base
        base.update(queue_id=item['id'], queue_status=item['status'], run_id=item['run_id'], reason=item['reason'])
        if not item['run_id'] or not item['record_id']:
            status = 'invalidated' if item['status'] == 'invalid' else item['status']
            return {**base, 'status': status, 'complete': status in TERMINAL_STATUSES,
                    'ok': status not in TERMINAL_STATUSES}
        cid = job['conversation_id']
        source = await one(conn, 'SELECT id FROM global_messages WHERE id=? AND session_id=? AND withdrawn=0', (item['record_id'], cid))
        if not source:
            return {**base, 'ok': False, 'status': 'withdrawn', 'complete': True, 'error': '任务输入已撤回。'}
        turn = await one(conn, 'SELECT * FROM conversation_turns WHERE conversation_id=? AND run_id=?', (cid, item['run_id']))
        continuing = await one(conn, 'SELECT * FROM conversation_turns WHERE conversation_id=? AND run_id=?',
                               (cid, job.get('current_run_id'))) if job.get('current_run_id') else None
        fields = '*' if include_content else "id,turn_id,json_extract(CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END,'$.reply_group_id') reply_group_id"
        records = await rows(conn, f'''SELECT {fields} FROM global_messages WHERE session_id=? AND id>=? AND withdrawn=0
            AND (json_extract(CASE WHEN json_valid(metadata) THEN metadata ELSE '{{}}' END,'$.run_id') IN (?,?) OR turn_id IN (?,?)) ORDER BY id''',
            (cid, item['record_id'], item['run_id'], job.get('current_run_id'), turn['id'] if turn else None,
             continuing['id'] if continuing else None))
        group = next((value for row in records if (value := (
            object_dict(row['metadata']).get('reply_group_id') if include_content else row['reply_group_id']))), None)
        if group:
            records = await rows(conn, f'''SELECT {fields} FROM global_messages WHERE session_id=? AND id>=? AND withdrawn=0
                AND (json_extract(CASE WHEN json_valid(metadata) THEN metadata ELSE '{{}}' END,'$.reply_group_id')=?
                    OR json_extract(CASE WHEN json_valid(metadata) THEN metadata ELSE '{{}}' END,'$.run_id')=? OR turn_id=?) ORDER BY id''',
                (cid, item['record_id'], group, job.get('current_run_id'), continuing['id'] if continuing else None))
            related = await one(conn, '''SELECT t.* FROM conversation_turns t WHERE t.conversation_id=? AND EXISTS (
                SELECT 1 FROM global_messages m WHERE m.session_id=? AND m.turn_id=t.id AND m.id>=? AND m.withdrawn=0
                AND json_extract(CASE WHEN json_valid(m.metadata) THEN m.metadata ELSE '{}' END,'$.reply_group_id')=?)
                ORDER BY t.started_at DESC,t.id DESC LIMIT 1''', (cid, cid, item['record_id'], group))
            turn = related or turn
        turn = continuing or turn
        base.update(reply_group_id=group, run_id=job.get('current_run_id') or (turn['run_id'] if turn else item['run_id']))
        from .message_policy import is_non_conversation_error
        seen_media = set()
        finish_notes = []
        for row in records if include_content else []:
            meta = object_dict(row['metadata'])
            if meta.get('ui_only') or meta.get('ui_audit') or is_non_conversation_error(row['msg_type'], meta):
                continue
            if row['msg_type'] == 'ai_reply':
                base['replies'].append({'record_id': row['id'], 'text': row['content']})
            elif row['msg_type'] == 'presentation_note':
                finish_notes.append({'record_id': row['id'], 'text': row['content']})
            if row['msg_type'] == 'runtime_error':
                base['errors'].append({'record_id': row['id'], 'text': row['content']})
            elif row['msg_type'] == 'agent_result':
                operation = object_dict(meta.get('presentation')).get('operation') or {}
                base['tool_results'].append({'record_id': row['id'], 'text': row['content'],
                    **{key: operation[key] for key in ('kind', 'output_path') if key in operation}})
                if operation.get('success') is False:
                    base['errors'].append({'record_id': row['id'], 'text': row['content'], 'intermediate': True})
            for media in meta.get('attachments') or []:
                if not isinstance(media, dict):
                    continue
                path = media.get('artifact_path') or media.get('path')
                if path and path not in seen_media:
                    seen_media.add(path)
                    base['media'].append({key: media[key] for key in ('path', 'artifact_path', 'storage', 'filename', 'mime_type') if key in media})
        final_id = turn.get('final_record_id') if turn else None
        final = next((reply for reply in base['replies'] if reply['record_id'] == final_id), None)
        if final is None and base['replies']:
            final = base['replies'][-1]
        base['reply'] = final['text'] if final else ''
        base['finish_note'] = finish_notes[-1]['text'] if finish_notes else ''
        status = turn['status'] if turn else item['status']
        active = (await config(conn, 'conversation_runs', {})).get(cid) or {}
        if active.get('run_id') == base['run_id'] or status in {'running', 'claimed'}:
            status = 'running'
        elif status == 'ask':
            status = 'waiting_form'
            control = await one(conn, 'SELECT state,reason FROM message_queue_controls WHERE conversation_id=?', (cid,))
            if control and control['state'] == 'paused' and control['reason'] == 'restart':
                status = 'interrupted'
        if item['status'] == 'interrupted' and status not in {'completed', 'failed', 'stopped'}:
            status = 'interrupted'
        base.update(status=status, complete=status in TERMINAL_STATUSES,
                    ok=status not in TERMINAL_STATUSES - {'completed'})
        if include_content:
            reports = await self.list_job_reports(job['id'])
            progress_reports = [r for r in reports if r['stage'] == 'progress']
            final_reports = [r for r in reports if r['stage'] == 'final']
            final_report = final_reports[-1] if final_reports else None
            base['progress_reports'] = progress_reports
            base['report'] = final_report
            require_report = bool(job.get('require_report'))

            if final_report is not None:
                base['report_protocol'] = 'tool'
                base['report_missing'] = False
                base['formal_report_text'] = format_formal_subagent_report(final_report)
                declared = final_report['status']
                base['report_status'] = declared if status == 'completed' else status
                if status == 'completed' and declared in {'failed', 'blocked'}:
                    base['ok'] = False
                    base['error'] = (
                        final_report.get('blockers')
                        or final_report.get('summary')
                        or f'子智能体主动汇报任务状态为 {declared}。'
                    )
                elif status == 'completed':
                    base['ok'] = True
            elif require_report:
                if status == 'completed':
                    base['report_missing'] = True
                    base['report_protocol'] = 'missing'
                    base['report_status'] = 'missing'
                    base['ok'] = False
                    base['error'] = '子智能体已停止运行，但未调用 report_to_parent 提交正式最终报告（可能异常退出、超出轮次或忘记交卷）。'
                else:
                    base['report_missing'] = status in TERMINAL_STATUSES
                    base['report_protocol'] = 'missing' if status in TERMINAL_STATUSES else 'none'
                    base['report_status'] = status
            else:
                parsed = parse_subagent_report(base['reply'])
                has_reply = bool(base['reply'].strip())
                has_finish_note = bool(base['finish_note'].strip())
                report_missing = status == 'completed' and not has_reply and not has_finish_note
                base['report_missing'] = report_missing
                base['report_protocol'] = (
                    parsed['protocol'] if has_reply else ('finish_task' if has_finish_note else 'none')
                )
                if parsed['fields']:
                    base['report_fields'] = parsed['fields']
                declared = parsed['status']
                if report_missing:
                    base['report_status'] = 'missing'
                    base['ok'] = False
                    base['error'] = '子智能体已停止运行，但未输出最终汇报（可能异常中断、超出轮次或遗漏汇报）。'
                elif status == 'completed' and declared in {'failed', 'blocked'}:
                    base['report_status'] = declared
                    base['ok'] = False
                    base['error'] = (
                        parsed['fields'].get('blockers')
                        or parsed['fields'].get('conclusion')
                        or f'子智能体主动汇报任务状态为 {declared}。'
                    )
                elif status == 'completed':
                    base['report_status'] = 'completed'
                else:
                    base['report_status'] = status
        else:
            base['report_status'] = status
        if not base['ok'] and not base.get('error'):
            base['error'] = (turn.get('error') if turn else None) or item['reason'] or '运行未正常完成'
        return base


async def poll_conversation_jobs(namespace):
    """Admit through the normal queue, including when Web/Telegram is disabled."""
    manager = namespace['get_conversations']()
    if not manager.job_admission_enabled:
        return
    lock = getattr(manager, '_child_admission_lock', None)
    if lock is None:
        lock = manager._child_admission_lock = asyncio.Lock()
    if lock.locked():
        return
    from .conversations import bind_conversation
    from .interaction import interaction
    async with lock:
        db = await manager.factory()
        for job in await db.pending_conversation_jobs():
            try:
                callback = await db.get_trigger_task(job['trigger_task_id']) if job['trigger_task_id'] else None
                invalid = not await db.conversation_job_valid(job)
                cancelled = bool(callback and callback['status'] == 'cancelled')
                if invalid or cancelled:
                    result = await db.conversation_job_result(job['id'], include_content=False, _allow_invalid=True)
                    await db.cancel_conversation_job(job['id'], reason='技能已关闭、任务已取消或所属上下文已改变')
                    if result.get('run_id'):
                        await manager.request_stop(result['run_id'], job['conversation_id'], reason='cancel_child_job')
                    continue
                if job['status'] == 'queued':
                    item = await db.queue_item(job['queue_id']) if job['queue_id'] else None
                    if not item or item['status'] in {'completed', 'interrupted', 'cancelled', 'invalid', 'edited'}:
                        result = await db.conversation_job_result(job['id'], include_content=False)
                        if result['complete']:
                            await db.settle_conversation_job(job['id'], result['status'])
                    continue
                session = await db.get_session(job['conversation_id'])
                # Only the serving process invokes this maintenance hook. Its
                # live queue instance owns admission; short-lived CLIs do not.
                with interaction('web', 'chat'), bind_conversation(None):
                    scope = await manager.resolve(job['conversation_id'])
                    with bind_conversation(scope):
                        item = await namespace['get_text_queue']().submit(job['text'],
                            chat_id=namespace['BotConfig'].AUTHORIZED_USER_ID,
                            request_key='conversation-job:' + job['id'])
                await db.bind_conversation_job_queue(job['id'], item['id'])
            except ConversationChanged:
                # A deletion/reset may win between checks and queue admission.
                continue
            except Exception:
                logging.getLogger(__name__).exception('子对话任务接纳待重试: %s', job['id'])
        from .agent_ask import PENDING_ASKS
        for pending in PENDING_ASKS.values():
            job = await db.conversation_job_for_form(pending)
            if job is None or await db.conversation_job_valid(job):
                continue
            try:
                scope = await manager.resolve(pending.conversation_id, allow_archived=True)
                with bind_conversation(scope):
                    async with pending.lock:
                        await reject_cancelled_job_form(namespace, pending)
            except ConversationChanged:
                pass  # Permanent deletion purges these forms in its own cleanup.


async def reject_cancelled_job_form(namespace, pending):
    if pending is None:
        return False
    db = await namespace['BotMemoryDB'].get_instance()
    job = await db.conversation_job_for_form(pending)
    if job is None or await db.conversation_job_valid(job):
        return False
    from .agent_ask import PENDING_ASKS
    from .web_ask import sync_ask
    PENDING_ASKS.pop(pending.ask_id)
    pending.status = 'cancelled'
    await sync_ask(namespace, pending, status='cancelled')
    queue = namespace['get_text_queue']()
    await queue.start()
    from .conversations import current_scope
    await db.queue_resume(current_scope(), queue.instance, ask=True, cancel_ask=True)
    return True
