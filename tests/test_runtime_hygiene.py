"""Regression tests for CallbackDataStore LRU, bounded file receipts, and file_scan error handling."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from tests.test_external_sync import SectionsProbeMixin
from xgent_app import file_scan


class RuntimeHygieneTests(unittest.TestCase):
    def test_callback_data_store_is_true_lru_and_receipts_are_bounded(self):
        result = SectionsProbeMixin().run_probe(
            SectionsProbeMixin.SECTIONS_PREAMBLE + r'''
from concurrent.futures import Future
store = ns['CallbackDataStore']
store._store.clear()
orig_max = store.MAX_SIZE
store.MAX_SIZE = 3
try:
    k1 = store.store('a' * 80)
    k2 = store.store('b' * 80)
    k3 = store.store('c' * 80)
    # Touch k1 via get() so it becomes most-recently-used.
    assert store.get(k1) == 'a' * 80
    k4 = store.store('d' * 80)
    # k2 (oldest untouched) must be evicted; k1 must remain!
    lru_ok = (k1 in store._store) and (k2 not in store._store) and (k3 in store._store) and (k4 in store._store)
finally:
    store.MAX_SIZE = orig_max
    store._store.clear()

# Verify _web_file_receipts bounds completed entries cleanly.
receipts = ns['_web_file_receipts']
receipts.clear()
orig_cap = ns['_MAX_WEB_FILE_RECEIPTS']
ns['_MAX_WEB_FILE_RECEIPTS'] = 2
try:
    for i in range(4):
        f = Future()
        f.set_result({'ok': True})
        receipts[('c', f'k{i}')] = (f'sig{i}', f)
    # Trigger one submit that sees no loop (will add and evict done entries above cap, then pop itself)
    from types import SimpleNamespace
    tmp = SimpleNamespace(cleanup=lambda: None)
    ns['_web_chat_server'] = None
    ns['_web_submit_file_batch'](
        {'files': [{'filename': 'a.txt', 'size': 1, 'sha256': '00'}], 'text': '', '_temporary': tmp, 'idempotency_key': 'k_new'},
        'attachment', None, conversation_id='c',
    )
    bounded_ok = len(receipts) <= 2
finally:
    ns['_MAX_WEB_FILE_RECEIPTS'] = orig_cap
    receipts.clear()

print(json.dumps({'lru_ok': lru_ok, 'bounded_ok': bounded_ok}))
'''
        )
        self.assertTrue(result['lru_ok'])
        self.assertTrue(result['bounded_ok'])

    def test_file_scan_reports_clean_error_when_subprocess_returns_invalid_json(self):
        class FakeProc:
            returncode = 137

            async def communicate(self, _payload):
                return b'', b'Killed'

            def kill(self):
                pass

            async def wait(self):
                return 137

        async def go():
            with patch('asyncio.create_subprocess_exec', AsyncMock(return_value=FakeProc())):
                with self.assertRaises(ValueError) as ctx:
                    await file_scan.run({'kind': 'read', 'path': '/tmp/x'})
                self.assertIn('读取子进程异常退出', str(ctx.exception))
                self.assertIn('Killed', str(ctx.exception))

        asyncio.run(go())

    def test_extract_token_usage_supports_responses_api_and_deepseek_keys(self):
        result = SectionsProbeMixin().run_probe(
            SectionsProbeMixin.SECTIONS_PREAMBLE + r'''
extract = ns['extract_token_usage']
responses_api = extract({
    'input_tokens': 1200,
    'output_tokens': 450,
    'input_tokens_details': {'cached_tokens': 900},
    'output_tokens_details': {'reasoning_tokens': 250},
    'total_tokens': 1650,
})
deepseek = extract({
    'prompt_tokens': 2000,
    'completion_tokens': 300,
    'prompt_cache_hit_tokens': 1500,
    'reasoning_tokens': 120,
})
anthropic = extract({
    'input_tokens': 100,
    'output_tokens': 50,
    'cache_read_input_tokens': 800,
    'cache_creation_input_tokens': 200,
})
print(json.dumps({'responses_api': responses_api, 'deepseek': deepseek, 'anthropic': anthropic}))
'''
        )
        self.assertEqual(result['responses_api']['cached_tokens'], 900)
        self.assertEqual(result['responses_api']['reasoning_tokens'], 250)
        self.assertEqual(result['deepseek']['cached_tokens'], 1500)
        self.assertEqual(result['deepseek']['reasoning_tokens'], 120)
        self.assertEqual(result['deepseek']['total_tokens'], 2300)
        self.assertEqual(result['anthropic']['cached_tokens'], 800)
        self.assertEqual(result['anthropic']['cache_creation_tokens'], 200)
        self.assertEqual(result['anthropic']['total_tokens'], 1150)

    def test_portal_manager_clear_all_closes_evicted_clients(self):
        result = SectionsProbeMixin().run_probe(
            SectionsProbeMixin.SECTIONS_PREAMBLE + r'''
import asyncio
pm = ns['PortalManager']
pm._portals.clear()
closed = []

class FakeClient:
    def __init__(self, name):
        self.name = name
    async def close(self):
        closed.append(self.name)

async def run():
    pm._portals['p1|k1'] = {'client': FakeClient('c1'), 'hash': 'h1'}
    pm._portals['p2|k2'] = {'client': FakeClient('c2'), 'hash': 'h2'}
    pm.clear_all()
    await asyncio.sleep(0.05)
    return {'remaining': len(pm._portals), 'closed': sorted(closed)}

print(json.dumps(asyncio.run(run())))
'''
        )
        self.assertEqual(result['remaining'], 0)
        self.assertEqual(result['closed'], ['c1', 'c2'])

    def test_shell_session_terminate_closes_fd_and_pipes_after_normal_exit(self):
        result = SectionsProbeMixin().run_probe(
            SectionsProbeMixin.SECTIONS_PREAMBLE + r'''
import os
from unittest.mock import patch

session = ns['AgentShellSession']('s-exit', 'true')
closed_pipes = []
closed_fds = []

class FakePipe:
    def __init__(self, name):
        self.name = name
    def close(self):
        closed_pipes.append(self.name)

class ExitedProc:
    pid = 99999
    stdin = FakePipe('stdin')
    stdout = FakePipe('stdout')
    def poll(self):
        return 0  # Process has already exited cleanly!

session.process = ExitedProc()
session.controller_fd = 4242

with patch.object(os, 'close', side_effect=lambda fd: closed_fds.append(fd)):
    session.terminate()

print(json.dumps({
    'controller_fd': session.controller_fd,
    'closed_fds': closed_fds,
    'closed_pipes': sorted(closed_pipes),
}))
'''
        )
        self.assertIsNone(result['controller_fd'])
        self.assertEqual(result['closed_fds'], [4242])
        self.assertEqual(result['closed_pipes'], ['stdin', 'stdout'])
