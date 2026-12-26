"""Workbench/menu/task-form errors must never leak into conversation history."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests.test_external_sync import SectionsProbeMixin
from xgent_app.conversation_search import visible_text
from xgent_app.message_policy import (
    NON_CONVERSATION_ERROR_SOURCES,
    is_non_conversation_error,
    new_policy,
    record_policy,
)
from xgent_app.ui_history import hide_audit_record
from xgent_app.web_history import build_history_message


class WorkbenchErrorPolicyUnitTests(unittest.TestCase):
    def test_legacy_workbench_runtime_errors_are_hidden_from_web_search_and_context(self):
        legacy_visible_policy = {
            'version': 1,
            'purpose': 'status',
            'speaker': 'system',
            'audience': ['web', 'telegram', 'cli'],
            'model_context': True,
            'origin': 'web',
            'transient': False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for source in sorted(NON_CONVERSATION_ERROR_SOURCES):
                meta = {
                    'error_source': source,
                    'error_type': 'WorkbenchError',
                    'ui_only': source != 'task_create',
                    'message_policy': legacy_visible_policy,
                }
                row = {
                    'id': 40515,
                    'timestamp': 1798211657.0,
                    'msg_type': 'runtime_error',
                    'role': 'user',
                    'content': f'⚠️ WorkbenchError: {source} failure',
                    'session_id': 'conv-1',
                    'metadata': json.dumps(meta, ensure_ascii=False),
                }
                self.assertTrue(is_non_conversation_error('runtime_error', meta))
                self.assertTrue(hide_audit_record(row))

                policy = record_policy(row)
                self.assertEqual(policy.purpose, 'audit')
                self.assertEqual(policy.audience, ())
                self.assertFalse(policy.model_context)

                fresh = new_policy('runtime_error', 'user', metadata={'error_source': source}, origin='web')
                self.assertEqual(fresh.purpose, 'audit')
                self.assertEqual(fresh.audience, ())
                self.assertFalse(fresh.model_context)

                rendered = build_history_message(row, root, root)
                self.assertTrue(rendered.get('hidden'))
                self.assertNotIn('conversation_actions', rendered)
                self.assertEqual(visible_text('runtime_error', 'user', row['content'], row['metadata']), '')

    def test_real_model_errors_and_context_boundaries_remain_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model_err_meta = {
                'error_source': 'model_stream',
                'error_type': 'RuntimeError',
                'model_error': True,
                'message_policy': new_policy('runtime_error', 'user', origin='web').to_dict(),
            }
            model_err_row = {
                'id': 100,
                'timestamp': 100.0,
                'msg_type': 'runtime_error',
                'role': 'user',
                'content': '⚠️ 上游连接超时',
                'session_id': 'conv-1',
                'metadata': json.dumps(model_err_meta, ensure_ascii=False),
            }
            self.assertFalse(hide_audit_record(model_err_row))
            self.assertTrue(record_policy(model_err_row).allows('web'))
            rendered_err = build_history_message(model_err_row, root, root)
            self.assertFalse(rendered_err.get('hidden'))
            self.assertEqual(rendered_err.get('conversation_actions'), {'branch_mode': 'assistant'})
            self.assertIn('上游连接超时', visible_text('runtime_error', 'user', model_err_row['content'], model_err_row['metadata']))

            boundary_meta = {
                'ui_only': True,
                'context_boundary': 'reset',
                'message_policy': new_policy('system_op', 'system', metadata={'ui_only': True}, origin='web').to_dict(),
            }
            boundary_row = {
                'id': 101,
                'timestamp': 101.0,
                'msg_type': 'system_op',
                'role': 'system',
                'content': '── 上下文已重置，此前消息不再提供给模型 ──',
                'session_id': 'conv-1',
                'metadata': json.dumps(boundary_meta, ensure_ascii=False),
            }
            self.assertFalse(hide_audit_record(boundary_row))
            self.assertTrue(record_policy(boundary_row).allows('web'))
            self.assertFalse(record_policy(boundary_row).model_context)
            rendered_boundary = build_history_message(boundary_row, root, root)
            self.assertFalse(rendered_boundary.get('hidden'))
            self.assertNotIn('conversation_actions', rendered_boundary)


class WorkbenchErrorIsolationIntegrationTests(SectionsProbeMixin, unittest.TestCase):
    def test_workbench_and_task_failures_never_write_chat_rows_and_legacy_rows_are_hidden(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
import json
from unittest.mock import AsyncMock, patch
from xgent_app.conversation_export import export_conversation_markdown
from xgent_app.workbench import Workbench, WorkbenchError

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    conn = await db._get_conn()
    cid = 'global_memory'

    # Normal conversation messages
    await db.record_global_message(
        1, 1, 'user_text', 'user', '测试提问',
        session_id=cid,
        metadata={'message_policy': {'version': 1, 'purpose': 'chat', 'speaker': 'user',
                                     'audience': ['web', 'telegram', 'cli'], 'model_context': True,
                                     'origin': 'web', 'transient': False}},
    )
    reply_id = await db.record_global_message(
        1, 0, 'ai_reply', 'assistant', '正常回答',
        session_id=cid,
        metadata={'message_policy': {'version': 1, 'purpose': 'chat', 'speaker': 'assistant',
                                     'audience': ['web', 'telegram', 'cli'], 'model_context': True,
                                     'origin': 'web', 'transient': False}},
    )

    # 1) Expected WorkbenchError from MCP/provider management must redact secrets and never write global_messages
    secret = 'sk-workbench-secret-987654321'
    wb_status = None
    wb_msg = ''
    try:
        await w.handle('POST', 'mcp/oauth/start', {'oauth': {'client_secret': secret}})
    except WorkbenchError as exc:
        wb_status = exc.status
        wb_msg = str(exc)

    # 2) Unexpected internal error (e.g. KeyError) in workbench must return 500 without polluting chat
    key_status = None
    key_msg = ''
    with patch.object(Workbench, 'mcp_servers', AsyncMock(side_effect=KeyError('notion'))):
        try:
            await w.handle('GET', 'mcp', {})
        except WorkbenchError as exc:
            key_status = exc.status
            key_msg = str(exc)

    # 3) Task creation failure in workbench must not write global_messages
    with patch.object(ns['SelfTriggerManager'], 'register_from_fields', AsyncMock(side_effect=ValueError('cron expression invalid'))):
        task_res = await w.handle('POST', 'tasks/create', {
            'conversation_id': cid,
            'request_id': 'req_task_fail_12345678',
            'command': 'echo hi',
            'cron': 'bad-cron',
        })

    # 4) Direct GlobalRecorder.record_error guard for non-conversation sources
    direct_msg = await ns['GlobalRecorder'].record_error(RuntimeError('direct workbench err'), 1, source='workbench')

    cur = await conn.execute("SELECT COUNT(*) FROM global_messages WHERE session_id=? AND msg_type='runtime_error'", (cid,))
    new_error_rows = int((await cur.fetchone())[0])
    await cur.close()

    # 5) Inject legacy polluted rows (as found in older production DBs) and verify full hiding
    legacy_wb_id = await db.record_global_message(
        1, 0, 'runtime_error', 'user', '⚠️ WorkbenchError: 未开放 DCR',
        session_id=cid,
        metadata={
            'error_source': 'workbench',
            'error_type': 'WorkbenchError',
            'ui_only': True,
            'message_policy': {
                'version': 1, 'purpose': 'status', 'speaker': 'system',
                'audience': ['web', 'telegram', 'cli'], 'model_context': False,
                'origin': 'web', 'transient': False,
            },
        },
    )
    legacy_task_id = await db.record_global_message(
        1, 0, 'runtime_error', 'user', '⚠️ ValueError: legacy task error',
        session_id=cid,
        metadata={
            'error_source': 'task_create',
            'error_type': 'ValueError',
            'message_policy': {
                'version': 1, 'purpose': 'status', 'speaker': 'system',
                'audience': ['web', 'telegram', 'cli'], 'model_context': True,
                'origin': 'web', 'transient': False,
            },
        },
    )

    history = await w.handle('GET', 'history', {'conversation_id': cid, 'limit': 50})
    history_ids = [m['id'] for m in history['messages']]
    by_id = {m['id']: m for m in history['messages']}

    inc = await w.handle('GET', 'history', {
        'conversation_id': cid,
        'presentation_ids': f'{reply_id},{legacy_wb_id},{legacy_task_id}',
    })
    inc_by_id = {m['id']: m for m in inc['messages']}

    search = await w.handle('GET', 'search', {'conversation_id': cid, 'q': 'DCR'})
    exported = await export_conversation_markdown(ns, db, cid)
    export_text = exported.content.decode('utf-8')

    all_rows = await db.get_global_messages(100, active_context=True)
    ctx_msgs = db.conversation_records_to_messages(all_rows)

    await db.close()
    print(json.dumps({
        'wb_status': wb_status,
        'wb_secret_leaked': secret in wb_msg,
        'key_status': key_status,
        'key_has_notion': 'notion' in key_msg,
        'task_ok': task_res.get('ok'),
        'task_error': task_res.get('error', ''),
        'direct_msg': direct_msg,
        'new_error_rows': new_error_rows,
        'reply_id': reply_id,
        'legacy_wb_id': legacy_wb_id,
        'legacy_task_id': legacy_task_id,
        'history_ids': history_ids,
        'reply_actions': by_id.get(reply_id, {}).get('conversation_actions'),
        'inc_wb_hidden': inc_by_id.get(legacy_wb_id, {}).get('hidden'),
        'inc_wb_actions': inc_by_id.get(legacy_wb_id, {}).get('conversation_actions'),
        'inc_task_hidden': inc_by_id.get(legacy_task_id, {}).get('hidden'),
        'inc_task_actions': inc_by_id.get(legacy_task_id, {}).get('conversation_actions'),
        'search_count': len(search['messages']),
        'export_has_dcr': 'DCR' in export_text,
        'export_has_legacy_task': 'legacy task error' in export_text,
        'export_has_reply': '正常回答' in export_text,
        'ctx_contents': [m.get('content', '') for m in ctx_msgs],
    }, ensure_ascii=False))

asyncio.run(run())
''')
        self.assertEqual(result['wb_status'], 400)
        self.assertFalse(result['wb_secret_leaked'])
        self.assertEqual(result['key_status'], 500)
        self.assertTrue(result['key_has_notion'])
        self.assertFalse(result['task_ok'])
        self.assertIn('cron expression invalid', result['task_error'])
        self.assertIn('direct workbench err', result['direct_msg'])
        self.assertEqual(result['new_error_rows'], 0)
        self.assertNotIn(result['legacy_wb_id'], result['history_ids'])
        self.assertNotIn(result['legacy_task_id'], result['history_ids'])
        self.assertEqual(result['reply_actions'], {'branch_mode': 'assistant', 'retry': True})
        self.assertTrue(result['inc_wb_hidden'])
        self.assertIsNone(result['inc_wb_actions'])
        self.assertTrue(result['inc_task_hidden'])
        self.assertIsNone(result['inc_task_actions'])
        self.assertEqual(result['search_count'], 0)
        self.assertFalse(result['export_has_dcr'])
        self.assertFalse(result['export_has_legacy_task'])
        self.assertTrue(result['export_has_reply'])
        for text in result['ctx_contents']:
            self.assertNotIn('DCR', text)
            self.assertNotIn('legacy task error', text)
