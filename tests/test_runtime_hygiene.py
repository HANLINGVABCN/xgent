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
