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


if __name__ == '__main__':
    unittest.main()
