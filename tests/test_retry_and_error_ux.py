"""Regressions for runtime_error assistant context, error-end branching, withdraw sync, auto-retry, and last-reply retry."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault('AUTHORIZED_USER_ID', '1')
os.environ.setdefault('TELEGRAM_BOT_TOKEN', '123456:TESTTOKEN')

import xgent_server as bot
from xgent_app.conversation_branching import BranchingError, ConversationBranchService
from xgent_app.error_reporting import CONTEXT_ERROR_PREFIX
from xgent_app.message_policy import stamp_record_metadata
from xgent_app.tool_calls import ToolSession, wire_history
from xgent_app.web_bridge import WebOutbox
from xgent_app.workbench import Workbench


class RetryAndErrorUxTests(unittest.TestCase):
    def test_runtime_error_context_is_prefixed_assistant_and_closes_tool_sequence(self):
        rows = [
            {'id': 1, 'msg_type': 'user_text', 'role': 'user', 'content': '查一下',
             'metadata': json.dumps(stamp_record_metadata('user_text', 'user', {}), ensure_ascii=False)},
            {
                'id': 2,
                'msg_type': 'ai_reply',
                'role': 'assistant',
                'content': '',
                'metadata': json.dumps(stamp_record_metadata('ai_reply', 'assistant', {
                    'model_context': {
                        'version': 1,
                        'assets': [],
                        'messages': [{
                            'role': 'assistant',
                            'content': '',
                            'native_calls': [{
                                'id': 'call_1', 'name': 'exec_command', 'arguments': {'command': 'echo hi'},
                                'run_id': 'run_old', 'response_id': 'resp_1',
                            }],
                            'native_binding': ['openai_compatible', 'p', 'm', 'run_old'],
                        }],
                    }
                }), ensure_ascii=False),
            },
            {
                'id': 3,
                'msg_type': 'agent_result',
                'role': 'user',
                'content': 'hi',
                'metadata': json.dumps(stamp_record_metadata('agent_result', 'user', {
                    'model_context': {
                        'version': 1,
                        'assets': [],
                        'messages': [{
                            'role': 'user',
                            'content': 'hi',
                            'native_result': {'id': 'call_1', 'run_id': 'run_old', 'response_id': 'resp_1'},
                        }],
                    }
                }), ensure_ascii=False),
            },
            {
                'id': 4,
                'msg_type': 'runtime_error',
                'role': 'user',
                'content': '⚠️ OpenAI compatible API error (429): Resource exhausted',
                'metadata': json.dumps(stamp_record_metadata('runtime_error', 'user', {'model_error': True}), ensure_ascii=False),
            },
            {'id': 5, 'msg_type': 'user_text', 'role': 'user', 'content': '继续',
             'metadata': json.dumps(stamp_record_metadata('user_text', 'user', {}), ensure_ascii=False)},
        ]
        history = bot.BotMemoryDB.conversation_records_to_messages(rows)
        self.assertEqual('assistant', history[3]['role'])
        self.assertTrue(history[3]['content'].startswith(CONTEXT_ERROR_PREFIX))
        self.assertIn('429', history[3]['content'])

        session = ToolSession('openai_compatible', 'p', 'm', 'run_new', mode='toolcall')
        wired = wire_history(history, session, lambda c: c)
        roles = [m['role'] for m in wired]
        self.assertEqual(['user', 'assistant', 'tool', 'assistant', 'user'], roles)
        self.assertTrue(wired[3]['content'].startswith(CONTEXT_ERROR_PREFIX))

        # Fallback bridge when tool result is followed directly by a user turn without runtime_error.
        history_no_error = [m for i, m in enumerate(history) if i != 3]
        wired_fallback = wire_history(history_no_error, session, lambda c: c)
        self.assertEqual(['user', 'assistant', 'tool', 'assistant', 'user'], [m['role'] for m in wired_fallback])

        # Active round ending in tool result must NOT append a synthetic assistant bridge.
        active_round = history[:3]
        wired_active = wire_history(active_round, session, lambda c: c)
        self.assertEqual(['user', 'assistant', 'tool'], [m['role'] for m in wired_active])

    def test_auto_retry_keyword_normalization_and_matching(self):
        self.assertTrue(bot.DEFAULT_AUTO_RETRY_ENABLED)
        self.assertEqual(3, bot.DEFAULT_AUTO_RETRY_MAX_ATTEMPTS)
        self.assertEqual(1, bot.normalize_auto_retry_max_attempts(0))
        self.assertEqual(20, bot.normalize_auto_retry_max_attempts(99))
        self.assertEqual(5, bot.parse_auto_retry_max_attempts('5次'))
        cleaned = bot.normalize_auto_retry_keywords('429， 502\n502; upstream stream closed')
        self.assertEqual('429, 502, upstream stream closed', cleaned)
        self.assertEqual('429', bot.match_auto_retry_keyword('OpenAI compatible API error (429): RESOURCE_EXHAUSTED', cleaned))
        self.assertEqual('upstream stream closed', bot.match_auto_retry_keyword('UPSTREAM STREAM CLOSED with zero output', cleaned))
        self.assertIsNone(bot.match_auto_retry_keyword('invalid api key 401', cleaned))

    def test_error_end_branching_withdraw_broadcast_and_last_reply_retry(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                db_path = root / 'memory.db'
                storage = root / 'storage'
                db = bot.BotMemoryDB(str(db_path))
                await db._init_db()
                try:
                    cid = 'conv_test_1'
                    now = time.time()
                    m_user = json.dumps(stamp_record_metadata('user_text', 'user', {}), ensure_ascii=False)
                    m_ai = json.dumps(stamp_record_metadata('ai_reply', 'assistant', {}), ensure_ascii=False)
                    m_res = json.dumps(stamp_record_metadata('agent_result', 'user', {}), ensure_ascii=False)
                    m_status = json.dumps(stamp_record_metadata('agent_status', 'assistant', {}), ensure_ascii=False)
                    m_err = json.dumps(stamp_record_metadata('runtime_error', 'user', {'model_error': True}), ensure_ascii=False)
                    async with db._transaction() as conn:
                        await conn.execute(
                            "INSERT INTO chat_sessions(id,name,created_at,last_active,generation,context_start_record_id) "
                            "VALUES(?,?,?,?,0,0)",
                            (cid, '测试对话', now, now),
                        )
                        await conn.execute(
                            "INSERT INTO conversation_turns(id,conversation_id,run_id,status,started_at,finished_at,user_record_id,final_record_id,snapshot_complete) "
                            "VALUES('turn_1',?,'run_1','completed',?,?,1,2,0)",
                            (cid, now, now + 1),
                        )
                        # Simulate legacy turn where final_record_id pointed to round 1 ai_reply (id=2),
                        # followed by round 1 tool result (id=3), round 2 status (id=4), and round 2 429 error (id=5).
                        await conn.execute(
                            "INSERT INTO global_messages(id,chat_id,user_id,msg_type,role,content,timestamp,session_id,metadata,turn_id,withdrawn) "
                            "VALUES (1,1,1,'user_text','user','帮我查一下',?,?,?,'turn_1',0),"
                            " (2,1,0,'ai_reply','assistant','第一轮执行',?,?,?,'turn_1',0),"
                            " (3,1,0,'agent_result','user','命令输出',?,?,?,'turn_1',0),"
                            " (4,1,0,'agent_status','assistant','Agent 第 2 轮 · 1 个操作',?,?,?,'turn_1',0),"
                            " (5,1,0,'runtime_error','user','⚠️ OpenAI compatible API error (429)',?,?,?,'turn_1',0)",
                            (now, cid, m_user, now + 1, cid, m_ai, now + 2, cid, m_res, now + 3, cid, m_status, now + 4, cid, m_err),
                        )

                    outbox = WebOutbox()
                    ns = dict(vars(bot))
                    ns['get_web_outbox'] = lambda: outbox
                    ns['BotMemoryDB'] = type('FakeDBCls', (), {'get_instance': staticmethod(AsyncMock(return_value=db))})
                    ns['AgentExecutor'] = type('FakeExec', (), {'WORK_DIR': str(root)})
                    ns['ArtifactManager'] = type('FakeArt', (), {'ROOT_DIR': str(storage)})
                    ns['_delete_withdrawn_telegram'] = None
                    ns['_web_is_busy'] = lambda: False
                    wb = Workbench(ns)
                    from xgent_app.conversations import configure_conversations, conversation_operation
                    configure_conversations(AsyncMock(return_value=db), str(db_path), code_root=str(root))

                    # Workbench history must place assistant branch + retry ONLY on final error (id=5), NOT round 1 ai_reply (id=2).
                    async with conversation_operation(cid, fresh=True):
                        hist = await wb.history({'conversation_id': cid, 'limit': 50})
                    by_id = {m['id']: m for m in hist['messages']}
                    self.assertNotIn('conversation_actions', by_id[2])
                    self.assertEqual({'branch_mode': 'assistant', 'retry': True}, by_id[5].get('conversation_actions'))

                    service = ConversationBranchService(db, code_root=root, storage_root=storage)
                    # Branching from earlier round 1 ai_reply must be rejected because turn ended on id=5.
                    with self.assertRaises(BranchingError):
                        await service.branch_preview(cid, 2, 'assistant')
                    # Branching from final runtime_error (id=5) must succeed!
                    preview = await service.branch_preview(cid, 5, 'assistant')
                    self.assertEqual(cid, preview['conversation_id'])
                    branch = await service.create_branch(cid, 5, 'assistant', request_id='req-branch-err')
                    self.assertTrue(branch['conversation_id'])

                    # Retry must reject earlier ai_reply (id=2), and allow ONLY last record (id=5).
                    with self.assertRaises(BranchingError):
                        await service.prepare_retry_last_reply(cid, 2)
                    prepared = await service.prepare_retry_last_reply(cid, 5)
                    self.assertEqual(5, prepared['record_id'])
                    self.assertEqual('turn_1', prepared['resume_turn_id'])

                    # Verify id=5 is withdrawn, while user_text (1), ai_reply (2), agent_result (3) remain!
                    conn = await db._get_conn()
                    cur = await conn.execute(
                        "SELECT id, withdrawn FROM global_messages WHERE session_id=? ORDER BY id",
                        (cid,),
                    )
                    states = {int(r['id']): int(r['withdrawn']) for r in await cur.fetchall()}
                    await cur.close()
                    self.assertEqual({1: 0, 2: 0, 3: 0, 4: 0, 5: 1}, states)

                    # Verify withdraw broadcast via Workbench.
                    w_preview = await service.withdraw_preview(cid, 1)
                    await wb.handle('POST', 'conversations/withdraw', {
                        'conversation_id': cid,
                        'record_id': 1,
                        'turn_id': w_preview['turn_id'],
                        'current_digest': w_preview['current_digest'],
                        'confirm': True,
                        'request_id': 'req-withdraw-sync',
                    })
                    events = outbox.read_events(after=0, epoch=outbox.snapshot()['epoch'])['events']
                    self.assertTrue(any(
                        e['frame'].get('type') == 'conversation_withdrawn'
                        and e['frame'].get('conversation_id') == cid
                        for e in events
                    ))
                finally:
                    await db.close()

        asyncio.run(scenario())

    def test_streaming_auto_retry_recovers_on_matching_keyword(self):
        async def scenario():
            calls = []

            async def fake_stream(*args, **kwargs):
                calls.append(len(calls) + 1)
                if len(calls) == 1:
                    raise bot.AttachmentContextError('OpenAI compatible API error (429): RESOURCE_EXHAUSTED')
                yield '重试后成功回答'

            class FakeMsg:
                message_id = 101
                async def edit_text(self, *a, **k): return self
                async def delete(self): pass

            class FakeBot:
                _is_xgent_web_bot = True
                async def send_message(self, *a, **k): return FakeMsg()
                async def send_chat_action(self, *a, **k): pass
                async def edit_message_text(self, *a, **k): return FakeMsg()

            class FakeUpdate:
                effective_chat = type('Chat', (), {'id': 1})()

            class FakeContext:
                bot = FakeBot()

            recorded_errors = []

            async def fake_record_error(err, *a, **k):
                recorded_errors.append(str(err))
                return '⚠️ ' + str(err)

            old_data = dict(bot.UserDataManager._data)
            old_delay = bot.AUTO_RETRY_BASE_DELAY_SECONDS
            try:
                bot.UserDataManager._data.update({
                    'auto_retry_enabled': True,
                    'auto_retry_max_attempts': 3,
                    'auto_retry_keywords': '429, 502',
                })
                bot.AUTO_RETRY_BASE_DELAY_SECONDS = 0.0
                with patch.object(bot.ModelClient, 'think_and_reply_stream', side_effect=fake_stream), \
                     patch.object(bot.GlobalRecorder, 'record_error', side_effect=fake_record_error), \
                     patch.object(bot, 'send_token_usage_message', AsyncMock()), \
                     patch.object(bot, 'write_model_trace'), \
                     patch.object(bot, '_ensure_generated_reply', AsyncMock(return_value=type('GR', (), {
                         'media_capture': type('MC', (), {'parts': []})(),
                         'thinking': None,
                         'prepare': AsyncMock(side_effect=lambda text, **kw: (text, [])),
                         'recorded': False,
                         'artifacts': [],
                     })())):
                    reply = await bot.send_streaming_response(
                        FakeUpdate(), FakeContext(),
                        'p', {'api_key': 'k', 'base_url': 'http://x', 'api_format': 'openai_compatible'},
                        'm', 'sys', [{'role': 'user', 'content': 'hi'}],
                    )
                self.assertEqual('重试后成功回答', str(reply))
                self.assertEqual([1, 2], calls)
                self.assertEqual([], recorded_errors)
            finally:
                bot.AUTO_RETRY_BASE_DELAY_SECONDS = old_delay
                bot.UserDataManager._data = old_data

        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
