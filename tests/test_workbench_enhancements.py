"""Tests for Workbench feature enhancements (provider testing, tasks controls, exports, logs, MCP call)."""
import unittest
from tests.test_external_sync import SectionsProbeMixin


class WorkbenchEnhancementTests(SectionsProbeMixin, unittest.TestCase):
    def test_provider_test_model_saved_unsaved_and_redaction(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from xgent_app.workbench import Workbench, WorkbenchError

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    await w.save_provider({
        'name': 'DemoRelay',
        'base_url': 'https://relay.example.invalid/v1',
        'api_format': 'openai',
        'models': ['gpt-test', 'gpt-alt'],
        'api_key': 'sk-SUPERSECRET-PROVIDER-KEY-999',
        'create': True,
    })

    calls = []

    async def fake_think_and_reply(*, prov_name, api_key, base_url, model, system_prompt, history, max_tokens, api_format, usage_sink, conversation_context):
        calls.append((prov_name, model, api_format, max_tokens, conversation_context))
        if model == 'fail-model':
            return None, f'Upstream rejected key {api_key} with HTTP 403'
        usage_sink.append({'input_tokens': 11, 'output_tokens': 3, 'cached_tokens': 5, 'total_tokens': 14})
        return 'OK.', None

    orig = ns['ModelClient'].think_and_reply
    ns['ModelClient'].think_and_reply = staticmethod(fake_think_and_reply)
    try:
        saved_res = await w.test_provider_model({'name': 'DemoRelay', 'model': 'gpt-alt'})
        unsaved_res = await w.test_provider_model({
            'model': 'claude-test',
            'connection': {
                'name': 'TransientTest',
                'base_url': 'https://claude.example.invalid/v1',
                'api_format': 'claude',
                'api_key': 'sk-TRANSIENT-KEY-777',
                'models': ['claude-test'],
            },
        })
        err_msg = ''
        try:
            await w.test_provider_model({'name': 'DemoRelay', 'model': 'fail-model'})
        except WorkbenchError as exc:
            err_msg = str(exc)
    finally:
        ns['ModelClient'].think_and_reply = orig
        await db.close()

    print(json.dumps({
        'saved_res': saved_res,
        'unsaved_res': unsaved_res,
        'err_msg': err_msg,
        'secret_leaked': 'sk-SUPERSECRET-PROVIDER-KEY-999' in err_msg,
        'calls': calls,
    }))

asyncio.run(run())
''')
        self.assertTrue(result['saved_res']['ok'])
        self.assertEqual(result['saved_res']['model'], 'gpt-alt')
        self.assertEqual(result['saved_res']['reply_preview'], 'OK.')
        self.assertTrue(result['saved_res']['has_usage'])
        self.assertEqual(result['saved_res']['usage']['input_tokens'], 11)
        self.assertEqual(result['saved_res']['usage']['cached_tokens'], 5)
        self.assertTrue(result['unsaved_res']['ok'])
        self.assertEqual(result['unsaved_res']['api_format'], 'claude')
        self.assertIn('模型测试失败', result['err_msg'])
        self.assertFalse(result['secret_leaked'])
        self.assertEqual(result['calls'][0], ['DemoRelay', 'gpt-alt', 'openai', 32, False])
        self.assertEqual(result['calls'][1], ['TransientTest', 'claude-test', 'claude', 32, False])

    def test_task_pause_resume_and_run_now_preserve_state(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from xgent_app.workbench import Workbench, WorkbenchError

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    mgr = ns['SelfTriggerManager']

    await w.create_task({
        'request_id': 'task_pause_test_000001',
        'command': 'echo trigger-ok',
        'cron': '0 9 * * *',
        'task': 'daily check',
    })
    tasks_before = (await w.tasks({}))['items']
    tid = tasks_before[0]['id']

    paused = await w.pause_task({'id': tid})
    active_while_paused = await db.list_trigger_tasks(active_only=True)

    # Confirm required for run-now
    denied = False
    try:
        await w.run_task_now({'id': tid})
    except WorkbenchError:
        denied = True

    # Run-now while paused must execute and preserve paused status afterwards
    async def fake_run_cmd(task, run_id):
        return {
            'status': 'completed', 'trigger_reason': 'manual_test',
            'matched_conditions': [], 'exit_code': 0, 'output': 'trigger-ok',
            'output_path': None, 'error': None,
        }

    orig_run = mgr._run_trigger_command
    orig_sched_delivery = mgr._schedule_delivery
    mgr._run_trigger_command = classmethod(lambda cls, task, run_id: fake_run_cmd(task, run_id))
    mgr._schedule_delivery = classmethod(lambda cls, run_id, task_id: None)
    try:
        await w.run_task_now({'id': tid, 'confirm': True})
        rt = mgr._runtime_tasks.get(tid)
        if rt:
            await rt
    finally:
        mgr._run_trigger_command = orig_run
        mgr._schedule_delivery = orig_sched_delivery

    after_manual = await db.get_trigger_task(tid)
    resumed = await w.resume_task({'id': tid})
    after_resume = await db.get_trigger_task(tid)
    active_after_resume = await db.list_trigger_tasks(active_only=True)
    await db.close()

    print(json.dumps({
        'paused_status': paused['task']['status'],
        'active_while_paused': len(active_while_paused),
        'denied_without_confirm': denied,
        'status_after_manual_while_paused': after_manual['status'],
        'fire_count_after_manual': after_manual['fire_count'],
        'resumed_status': resumed['task']['status'],
        'next_run_restored': after_resume['next_run_at'] is not None,
        'active_after_resume': len(active_after_resume),
    }))

asyncio.run(run())
''')
        self.assertEqual(result['paused_status'], 'paused')
        self.assertEqual(result['active_while_paused'], 0)
        self.assertTrue(result['denied_without_confirm'])
        self.assertEqual(result['status_after_manual_while_paused'], 'paused')
        self.assertEqual(result['fire_count_after_manual'], 1)
        self.assertEqual(result['resumed_status'], 'scheduled')
        self.assertTrue(result['next_run_restored'])
        self.assertEqual(result['active_after_resume'], 1)

    def test_conversation_markdown_export_and_usage_csv_export(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, time
from xgent_app.workbench import Workbench

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    conn = await db._get_conn()
    cid = 'conv_md_export_1'
    now = time.time()
    await conn.execute(
        "INSERT INTO chat_sessions(id, name, created_at, last_active, archived, deleting) VALUES(?, ?, ?, ?, 0, 0)",
        (cid, '排查/线上:问题', now - 10, now),
    )
    meta_ai = json.dumps({
        'ai_generation': {'provider': 'Demo', 'model': 'gpt-5', 'generated_at': now},
        'token_usage': {
            'usage': {'input_tokens': 120, 'cached_tokens': 80, 'output_tokens': 40},
            'elapsed_seconds': 2.0, 'provider': 'Demo', 'model': 'gpt-5', 'generated_at': now,
        },
        'thinking': {'text': '先检查日志再下结论', 'elapsed_seconds': 1.2, 'status': 'completed'},
    }, ensure_ascii=False)
    meta_tool = json.dumps({
        'output_archive_path': 'xgent_storage/outputs/sample.txt',
        'presentation': {'operation': {'label': 'run', 'state': 'success'}},
    }, ensure_ascii=False)
    await conn.executemany(
        "INSERT INTO global_messages(chat_id, user_id, msg_type, role, content, timestamp, session_id, metadata) VALUES(1,1,?,?,?,?,?,?)",
        [
            ('user_text', 'user', '帮我看下报错', now - 5, cid, '{}'),
            ('agent_result', 'assistant', '```bash\necho ok\n```', now - 4, cid, meta_tool),
            ('ai_reply', 'assistant', '已经查清原因了。', now - 3, cid, meta_ai),
        ],
    )
    await conn.commit()

    md_dl = await w.handle('POST', 'conversations/export', {'id': cid, 'format': 'markdown'})
    md_text = md_dl.content.decode('utf-8')

    await db.add_token_stat('gpt-5', {'input_tokens': 500, 'output_tokens': 100, 'cached_tokens': 300, 'reasoning_tokens': 20, 'total_tokens': 600}, now)
    csv_dl = await w.handle('GET', 'usage/export', {'range': '7'})
    csv_text = csv_dl.content.decode('utf-8-sig')
    await db.close()

    print(json.dumps({
        'md_filename': md_dl.filename,
        'md_mime': md_dl.mime_type,
        'md_text': md_text,
        'csv_filename': csv_dl.filename,
        'csv_mime': csv_dl.mime_type,
        'csv_has_bom': csv_dl.content.startswith(b'\xef\xbb\xbf'),
        'csv_text': csv_text,
    }))

asyncio.run(run())
''')
        self.assertTrue(result['md_filename'].endswith('.md'))
        self.assertNotIn('/', result['md_filename'])
        self.assertIn('text/markdown', result['md_mime'])
        self.assertIn('# 排查/线上:问题', result['md_text'])
        self.assertIn('帮我看下报错', result['md_text'])
        self.assertIn('思考过程', result['md_text'])
        self.assertIn('先检查日志再下结论', result['md_text'])
        self.assertIn('xgent_storage/outputs/sample.txt', result['md_text'])
        self.assertIn('````text', result['md_text'])  # safe fence around triple backticks
        self.assertIn('Demo/gpt-5', result['md_text'])
        self.assertTrue(result['csv_filename'].endswith('.csv'))
        self.assertTrue(result['csv_has_bom'])
        self.assertIn('原始模型', result['csv_text'])
        self.assertIn('gpt-5', result['csv_text'])
        self.assertIn('合计（1 次调用）', result['csv_text'])

    def test_system_logs_redaction_filtering_and_mcp_tool_call(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from xgent_app.workbench import Workbench, WorkbenchError

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    ns['register_runtime_secret']('sk-TOPSECRET-LOG-LEAK-888')

    server_log = Path(ns['DATA_PATHS'].logs) / 'xgent_server.log'
    server_log.parent.mkdir(parents=True, exist_ok=True)
    server_log.write_text(
        "2026-12-21 12:00:00,000 - [Bot] - INFO - normal startup ok\n"
        "2026-12-21 12:00:01,000 - [Bot] - WARNING - rate limit warning key=sk-TOPSECRET-LOG-LEAK-888\n"
        "2026-12-21 12:00:02,000 - [Bot] - ERROR - upstream fatal failure\n",
        encoding='utf-8',
    )
    trace_log = Path(ns['FULL_TRACE_LOG_FILE'])
    trace_log.write_text(
        json.dumps({'ts': '2026-12-21T12:00:03', 'event': 'model_request', 'model': 'gpt-5'}) + '\n' +
        json.dumps({'ts': '2026-12-21T12:00:04', 'event': 'model_error', 'provider': 'Demo', 'model': 'gpt-5', 'status_code': 503, 'error': 'busy sk-TOPSECRET-LOG-LEAK-888'}) + '\n',
        encoding='utf-8',
    )

    all_logs = await w.handle('GET', 'system/logs', {'source': 'server', 'level': 'all'})
    err_only = await w.handle('GET', 'system/logs', {'source': 'server', 'level': 'error'})
    warn_q = await w.handle('GET', 'system/logs', {'source': 'server', 'level': 'warning', 'q': 'rate limit'})
    trace_errs = await w.handle('GET', 'system/logs', {'source': 'trace_errors'})

    # MCP call_mcp_tool test via mocked manager
    mgr = w._mcp_manager()
    orig_call = mgr.call_tool
    mgr.call_tool = AsyncMock(return_value={
        'server': 'demo', 'tool': 'echo', 'elapsed_seconds': 0.12,
        'result': {'isError': False, 'content': [{'type': 'text', 'text': 'hello sk-TOPSECRET-LOG-LEAK-888'}]},
    })
    try:
        mcp_ok = await w.handle('POST', 'mcp/call', {'name': 'demo', 'tool': 'echo', 'arguments': {'msg': 'hi'}})
        bad_args = False
        try:
            await w.handle('POST', 'mcp/call', {'name': 'demo', 'tool': 'echo', 'arguments': ['not-an-obj']})
        except WorkbenchError:
            bad_args = True
    finally:
        mgr.call_tool = orig_call
        await db.close()

    print(json.dumps({
        'all_count': len(all_logs['lines']),
        'err_count': len(err_only['lines']),
        'warn_lines': warn_q['lines'],
        'trace_lines': trace_errs['lines'],
        'log_secret_leaked': 'sk-TOPSECRET-LOG-LEAK-888' in json.dumps(warn_q) + json.dumps(trace_errs),
        'mcp_ok': mcp_ok,
        'mcp_secret_leaked': 'sk-TOPSECRET-LOG-LEAK-888' in json.dumps(mcp_ok),
        'bad_args': bad_args,
    }))

asyncio.run(run())
''')
        self.assertGreaterEqual(result['all_count'], 3)
        self.assertEqual(result['err_count'], 1)
        self.assertEqual(len(result['warn_lines']), 1)
        self.assertEqual(len(result['trace_lines']), 1)
        self.assertIn('HTTP 503', result['trace_lines'][0])
        self.assertFalse(result['log_secret_leaked'])
        self.assertTrue(result['mcp_ok']['ok'])
        self.assertIn('hello', result['mcp_ok']['text'])
        self.assertFalse(result['mcp_secret_leaked'])
        self.assertTrue(result['bad_args'])

    def test_web_fetch_and_save_sync_model_fetch_status_for_telegram(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from unittest.mock import AsyncMock
from xgent_app.workbench import Workbench

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()

    # 1. Create a brand new provider in Web after fetching candidate models
    await w.save_provider({
        'create': True,
        'name': 'WebProv',
        'base_url': 'https://api.example.com/v1',
        'api_format': 'openai_compatible',
        'api_key': 'sk-web-123',
        'models': ['m-alpha', 'm-manual'],
        'fetched_models': ['m-alpha', 'm-beta'],
    })
    fn1 = ns['make_model_status_fn']('WebProv')
    s_new_alpha = fn1('m-alpha') if fn1 else None
    s_new_manual = fn1('m-manual') if fn1 else None

    # 2. Live connectivity test passing on m-manual upgrades it from red to green
    orig_think = ns['ModelClient'].think_and_reply
    ns['ModelClient'].think_and_reply = AsyncMock(return_value=('OK', None))
    try:
        await w.test_provider_model({'name': 'WebProv', 'model': 'm-manual'})
    finally:
        ns['ModelClient'].think_and_reply = orig_think
    fn2 = ns['make_model_status_fn']('WebProv')
    s_after_test = fn2('m-manual') if fn2 else None

    # 3. Web fetch_models on existing provider refreshes model_fetch_status directly
    orig_fetch = ns['ModelClient'].fetch_knowledge_detailed
    ns['ModelClient'].fetch_knowledge_detailed = AsyncMock(return_value=(['m-gamma', 'm-alpha'], None))
    try:
        await w.fetch_models({
            'name': 'WebProv',
            'connection': {'name': 'WebProv', 'base_url': 'https://api.example.com/v1', 'api_format': 'openai_compatible'},
        })
    finally:
        ns['ModelClient'].fetch_knowledge_detailed = orig_fetch
    fn3 = ns['make_model_status_fn']('WebProv')
    s_after_fetch_gamma = fn3('m-gamma') if fn3 else None
    s_after_fetch_beta = fn3('m-beta') if fn3 else None

    # 4. Rename migrates model_fetch_status cleanly; delete removes it
    await w.save_provider({
        'original_name': 'WebProv',
        'name': 'WebProv2',
        'base_url': 'https://api.example.com/v1',
        'api_format': 'openai_compatible',
        'models': ['m-gamma'],
    })
    fn4_old = ns['make_model_status_fn']('WebProv')
    fn4_new = ns['make_model_status_fn']('WebProv2')
    s_renamed = fn4_new('m-gamma') if fn4_new else None

    await w.delete_provider({'name': 'WebProv2', 'confirm': True})
    fn5 = ns['make_model_status_fn']('WebProv2')

    await db.close()
    print(json.dumps({
        'new_alpha': s_new_alpha,
        'new_manual': s_new_manual,
        'after_test': s_after_test,
        'after_fetch_gamma': s_after_fetch_gamma,
        'after_fetch_beta': s_after_fetch_beta,
        'old_cleared_on_rename': fn4_old is None,
        'renamed_green': s_renamed,
        'cleared_on_delete': fn5 is None,
    }, ensure_ascii=False))

asyncio.run(run())
''')
        self.assertEqual(result['new_alpha'], '🟢')
        self.assertEqual(result['new_manual'], '🔴')
        self.assertEqual(result['after_test'], '🟢')
        self.assertEqual(result['after_fetch_gamma'], '🟢')
        self.assertEqual(result['after_fetch_beta'], '🔴')
        self.assertTrue(result['old_cleared_on_rename'])
        self.assertEqual(result['renamed_green'], '🟢')
        self.assertTrue(result['cleared_on_delete'])

    def test_conversation_state_sse_frame_includes_groups_and_no_3s_poll(self):
        from pathlib import Path
        conv_js = Path('xgent_app/webui/assets/conversations.js').read_text(encoding='utf-8')
        self.assertNotIn('3000', conv_js)
        self.assertIn('xgent-live-state', conv_js)

        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from xgent_app.web_bridge import WebOutbox
from xgent_app.workbench import Workbench

async def run():
    await ns['UserDataManager'].init()
    outbox = WebOutbox()
    ns['_web_external_outbox'] = outbox
    w = Workbench(ns)
    db = await w.db()
    sub = outbox.subscribe()
    try:
        before = await w.conversations({})
        created_group = await w.handle('POST', 'conversation-groups/create', {
            'name': 'SSE 实时分组',
            'revision': before['revision'],
        })
        frames = []
        while True:
            item = sub.get(timeout=0.05)
            if item is None:
                break
            frames.append(item)
    finally:
        sub.close()
        ns['_web_external_outbox'] = None
        await db.close()
    conv_frames = [f for f in frames if f.get('type') == 'conversation_state']
    last = conv_frames[-1] if conv_frames else {}
    print(json.dumps({
        'frame_count': len(conv_frames),
        'has_groups': isinstance(last.get('groups'), list) and any(g.get('name') == 'SSE 实时分组' for g in last['groups']),
        'has_items': isinstance(last.get('items'), list) and len(last['items']) >= 1,
        'has_tg_flag': isinstance(last.get('telegram_configured'), bool),
        'revision_matches': last.get('revision') == created_group['revision'],
    }, ensure_ascii=False))

asyncio.run(run())
''')
        self.assertGreaterEqual(result['frame_count'], 1)
        self.assertTrue(result['has_groups'])
        self.assertTrue(result['has_items'])
        self.assertTrue(result['has_tg_flag'])
        self.assertTrue(result['revision_matches'])


if __name__ == '__main__':
    unittest.main()
