"""Regressions for runtime_error assistant context, error-end branching, withdraw sync, auto-retry, and last-reply retry."""
import unittest

from tests.test_external_sync import ProbeMixin


class RetryAndErrorUxTests(ProbeMixin, unittest.TestCase):

    def test_runtime_error_context_is_prefixed_assistant_and_closes_tool_sequence(self):
        result = self.run_probe(r'''
import json
import xgent_server as bot
from xgent_app.error_reporting import CONTEXT_ERROR_PREFIX
from xgent_app.message_policy import stamp_record_metadata
from xgent_app.tool_calls import ToolSession, wire_history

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
assert history[3]['role'] == 'assistant', history
assert history[3]['content'].startswith(CONTEXT_ERROR_PREFIX) and '429' in history[3]['content']

session = ToolSession('openai_compatible', 'p', 'm', 'run_new', mode='toolcall')
wired = wire_history(history, session, lambda c: c)
assert [m['role'] for m in wired] == ['user', 'assistant', 'tool', 'assistant', 'user'], wired
assert wired[3]['content'].startswith(CONTEXT_ERROR_PREFIX)

history_no_error = [m for i, m in enumerate(history) if i != 3]
wired_fallback = wire_history(history_no_error, session, lambda c: c)
assert [m['role'] for m in wired_fallback] == ['user', 'assistant', 'tool', 'assistant', 'user'], wired_fallback

wired_active = wire_history(history[:3], session, lambda c: c)
assert [m['role'] for m in wired_active] == ['user', 'assistant', 'tool'], wired_active

print(json.dumps({'ok': True}))
''')
        self.assertTrue(result['ok'])

    def test_auto_retry_keyword_normalization_and_matching(self):
        result = self.run_probe(r'''
import json
import xgent_server as bot

assert bot.DEFAULT_AUTO_RETRY_ENABLED is True
assert bot.DEFAULT_AUTO_RETRY_MAX_ATTEMPTS == 3
assert bot.normalize_auto_retry_max_attempts(0) == 1
assert bot.normalize_auto_retry_max_attempts(99) == 20
assert bot.parse_auto_retry_max_attempts('5次') == 5
cleaned = bot.normalize_auto_retry_keywords('429， 502\n502; upstream stream closed')
assert cleaned == '429, 502, upstream stream closed', cleaned
assert bot.match_auto_retry_keyword('OpenAI compatible API error (429): RESOURCE_EXHAUSTED', cleaned) == '429'
assert bot.match_auto_retry_keyword('UPSTREAM STREAM CLOSED with zero output', cleaned) == 'upstream stream closed'
assert bot.match_auto_retry_keyword('invalid api key 401', cleaned) is None
print(json.dumps({'ok': True}))
''')
        self.assertTrue(result['ok'])

    def test_error_end_branching_withdraw_broadcast_and_last_reply_retry(self):
        result = self.run_probe(r'''
import asyncio, json, tempfile, time
from pathlib import Path
from unittest.mock import AsyncMock
import xgent_server as bot
from xgent_app.conversation_branching import BranchingError, ConversationBranchService
from xgent_app.conversations import configure_conversations, conversation_operation
from xgent_app.message_policy import stamp_record_metadata
from xgent_app.web_bridge import WebOutbox
from xgent_app.workbench import Workbench

async def main():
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
            configure_conversations(AsyncMock(return_value=db), str(db_path), code_root=str(root))

            async with conversation_operation(cid, fresh=True):
                hist = await wb.history({'conversation_id': cid, 'limit': 50})
            by_id = {m['id']: m for m in hist['messages']}
            assert 'conversation_actions' not in by_id[2], by_id[2]
            assert by_id[5].get('conversation_actions') == {'branch_mode': 'assistant', 'retry': True}, by_id[5]

            service = ConversationBranchService(db, code_root=root, storage_root=storage)
            try:
                await service.branch_preview(cid, 2, 'assistant')
                raise AssertionError('should have rejected branching from non-final ai_reply')
            except BranchingError:
                pass
            preview = await service.branch_preview(cid, 5, 'assistant')
            assert preview['conversation_id'] == cid
            branch = await service.create_branch(cid, 5, 'assistant', request_id='req-branch-err')
            assert branch['conversation_id']

            try:
                await service.prepare_retry_last_reply(cid, 2)
                raise AssertionError('should have rejected retrying non-final ai_reply')
            except BranchingError:
                pass
            prepared = await service.prepare_retry_last_reply(cid, 5)
            assert prepared['record_id'] == 5
            assert prepared['resume_turn_id'] == 'turn_1'

            conn = await db._get_conn()
            cur = await conn.execute(
                "SELECT id, withdrawn FROM global_messages WHERE session_id=? ORDER BY id",
                (cid,),
            )
            states = {int(r['id']): int(r['withdrawn']) for r in await cur.fetchall()}
            await cur.close()
            assert states == {1: 0, 2: 0, 3: 0, 4: 0, 5: 1}, states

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
            assert any(
                e['frame'].get('type') == 'conversation_withdrawn'
                and e['frame'].get('conversation_id') == cid
                for e in events
            ), events
            print(json.dumps({'ok': True}))
        finally:
            await db.close()

asyncio.run(main())
''')
        self.assertTrue(result['ok'])

    def test_streaming_auto_retry_recovers_on_matching_keyword(self):
        result = self.run_probe(r'''
import asyncio, json
from unittest.mock import AsyncMock, patch
import xgent_server as bot

async def main():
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
    assert str(reply) == '重试后成功回答', reply
    assert calls == [1, 2], calls
    assert recorded_errors == [], recorded_errors
    print(json.dumps({'ok': True}))

asyncio.run(main())
''')
        self.assertTrue(result['ok'])


if __name__ == '__main__':
    unittest.main()
