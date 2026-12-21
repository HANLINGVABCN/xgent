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


if __name__ == '__main__':
    unittest.main()
