"""Regression tests for underlying reliability, security, and resource-lifecycle fixes."""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from tests.test_external_sync import SectionsProbeMixin
from xgent_app.agent_search import _post_json, close_search_client
from xgent_app.web_server import WebChatServer


class UnderlyingHardeningTests(SectionsProbeMixin, unittest.TestCase):
    def test_redaction_longest_first_and_thread_safe_and_stop_events_bounded(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, threading
from types import SimpleNamespace
from xgent_app.conversations import ConversationScope, bind_conversation

# 1. Substring-order redaction: shorter secret must NOT break redaction of longer secret
ns['register_runtime_secret_raw']('short_tok')
ns['register_runtime_secret_raw']('short_tok_with_tail_SECRET999')
redacted = ns['redact_sensitive_text']('leaked=short_tok_with_tail_SECRET999 and short_tok')
tail_leaked = 'SECRET999' in redacted or 'short_tok' in redacted

# 2. Concurrent registration & redaction must not raise Set changed size during iteration
errors = []
def writer():
    try:
        for i in range(200):
            ns['register_runtime_secret_raw'](f'concurrent_secret_{i}_abcdef')
            ns['unregister_runtime_secret_raw'](f'concurrent_secret_{i}_abcdef')
    except Exception as exc:
        errors.append(str(exc))

def reader():
    try:
        for _ in range(200):
            ns['redact_sensitive_text']('test concurrent_secret_50_abcdef payload')
    except Exception as exc:
        errors.append(str(exc))

threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
for t in threads:
    t.start()
for t in threads:
    t.join()

# 3. _scoped_stop_events must stay bounded
ns['_scoped_stop_events'].clear()
for i in range(400):
    scope = ConversationScope(conversation_id='c1', generation=1, run_id=f'run_{i}')
    with bind_conversation(scope):
        ns['get_or_create_stop_event']()
stop_count = len(ns['_scoped_stop_events'])

print(json.dumps({
    'tail_leaked': tail_leaked,
    'redacted': redacted,
    'thread_errors': errors,
    'stop_count': stop_count,
    'stop_limit': ns['_MAX_SCOPED_STOP_EVENTS'],
}))
''')
        self.assertFalse(result['tail_leaked'], result['redacted'])
        self.assertEqual([], result['thread_errors'])
        self.assertLessEqual(result['stop_count'], result['stop_limit'])
        self.assertEqual(256, result['stop_count'])

    def test_gemini_pagination_cycle_guard_and_streaming_before_request_and_redaction(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio
from unittest.mock import AsyncMock

async def run():
    # 1. Gemini pagination repeating nextPageToken must break instead of looping forever
    calls = 0
    class FakeResp:
        status_code = 200
        def json(self):
            return {
                'models': [{'name': 'models/gemini-2.5-pro', 'supportedGenerationMethods': ['generateContent']}],
                'nextPageToken': 'REPEAT_FOREVER_TOKEN',
            }
    class FakeClient:
        async def get(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            return FakeResp()

    from contextlib import asynccontextmanager
    @asynccontextmanager
    async def fake_ctx():
        yield FakeClient()

    orig_ctx = ns['ModelClient']._http_client_context
    ns['ModelClient']._http_client_context = staticmethod(fake_ctx)
    try:
        models = await ns['ModelClient']._fetch_gemini_models('AIzaSyFakeKey12345678', 'https://example.invalid/v1beta')
    finally:
        ns['ModelClient']._http_client_context = orig_ctx

    # 2. Streaming paths invoke _before_request(history) and redact leaked secrets on error
    ns['register_runtime_secret']('sk-stream-secret-999888777')
    guard_hits = []
    class GuardedHistory(list):
        async def before_request(self):
            guard_hits.append('hit')

    class FailingStreamClient:
        def stream(self, *args, **kwargs):
            raise RuntimeError('upstream rejected sk-stream-secret-999888777')

    @asynccontextmanager
    async def failing_ctx():
        yield FailingStreamClient()

    ns['ModelClient']._http_client_context = staticmethod(failing_ctx)
    try:
        h_gem = GuardedHistory([{'role': 'user', 'content': 'hi'}])
        gem_out = [chunk async for chunk in ns['ModelClient']._stream_gemini('sk-stream-secret-999888777', 'https://example.invalid', 'gemini-2.5-pro', '', h_gem)]
        h_cla = GuardedHistory([{'role': 'user', 'content': 'hi'}])
        cla_out = [chunk async for chunk in ns['ModelClient']._stream_claude('sk-stream-secret-999888777', 'https://example.invalid', 'claude-sonnet', '', h_cla)]
        h_oai = GuardedHistory([{'role': 'user', 'content': 'hi'}])
        oai_out = [chunk async for chunk in ns['ModelClient']._stream_openai_compatible_http('sk-stream-secret-999888777', 'https://example.invalid', 'gpt-test', '', h_oai)]
    finally:
        ns['ModelClient']._http_client_context = orig_ctx

    joined = ''.join(gem_out + cla_out + oai_out)
    print(json.dumps({
        'gemini_fetch_calls': calls,
        'gemini_models': models,
        'guard_hits': len(guard_hits),
        'secret_leaked': 'sk-stream-secret-999888777' in joined,
        'has_redacted': '[REDACTED_API_KEY]' in joined,
    }))

asyncio.run(run())
''')
        self.assertEqual(2, result['gemini_fetch_calls'])
        self.assertEqual(['gemini-2.5-pro'], result['gemini_models'])
        self.assertEqual(3, result['guard_hits'])
        self.assertFalse(result['secret_leaked'])
        self.assertTrue(result['has_redacted'])

    def test_workbench_background_logging_pruning_and_sqlite_pragmas(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, logging, time
from xgent_app.workbench import Workbench, _logger

async def run():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    db = await w.db()
    conn = await db._get_conn()

    # Verify temp_store=MEMORY (2) and wb_history_session_active index exist
    cur = await conn.execute('PRAGMA temp_store')
    temp_store = (await cur.fetchone())[0]
    await cur.close()
    cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='wb_history_session_active'")
    has_idx = (await cur.fetchone()) is not None
    await cur.close()

    # Verify stale completed workbench_requests are pruned while recent/pending remain
    old_ts = time.time() - 10 * 86400
    now_ts = time.time()
    async with db._write() as wconn:
        await wconn.execute("INSERT INTO workbench_requests VALUES('old_done_1234567890','fp','{\"ok\":true}',?)", (old_ts,))
        await wconn.execute("INSERT INTO workbench_requests VALUES('old_pending_1234567','fp',NULL,?)", (old_ts,))
        await wconn.execute("INSERT INTO workbench_requests VALUES('new_done_1234567890','fp','{\"ok\":true}',?)", (now_ts,))
    w._ready = False
    await w.db()
    cur = await conn.execute('SELECT request_id FROM workbench_requests ORDER BY request_id')
    remaining = [r[0] for r in await cur.fetchall()]
    await cur.close()

    # Verify background() logs exceptions instead of swallowing silently
    logged = []
    class CaptureHandler(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage())
    handler = CaptureHandler()
    _logger.addHandler(handler)
    try:
        async def boom():
            raise RuntimeError('bg_task_failure_marker')
        task = w.background(boom())
        try:
            await task
        except RuntimeError:
            pass
        await asyncio.sleep(0)
    finally:
        _logger.removeHandler(handler)

    print(json.dumps({
        'temp_store': temp_store,
        'has_idx': has_idx,
        'remaining': remaining,
        'logged': logged,
    }))
    await db.close()

asyncio.run(run())
''')
        self.assertEqual(2, result['temp_store'])
        self.assertTrue(result['has_idx'])
        self.assertEqual(['new_done_1234567890', 'old_pending_1234567'], result['remaining'])
        self.assertTrue(any('bg_task_failure_marker' in msg for msg in result['logged']), result['logged'])

    def test_web_server_stop_cleans_temporary_transfer_directory(self):
        from types import SimpleNamespace

        server = WebChatServer(SimpleNamespace())  # type: ignore[arg-type]
        server._transfer_temporary = tempfile.TemporaryDirectory(prefix='xgent-file-transfers-test-')
        temp_path = server._transfer_temporary.name
        self.assertTrue(os.path.isdir(temp_path))
        server.stop()
        self.assertIsNone(server._transfer_temporary)
        self.assertFalse(os.path.exists(temp_path))


class SearchClientPoolingRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_post_json_retries_transient_503_and_closes_cleanly(self):
        req = httpx.Request("POST", "https://api.tavily.com/search")
        responses = [
            httpx.Response(503, request=req),
            httpx.Response(200, request=req, json={"results": [{"title": "ok"}]}),
        ]
        fake_client = AsyncMock()
        fake_client.is_closed = False
        fake_client.post = AsyncMock(side_effect=responses)

        with patch("xgent_app.agent_search._get_search_client", return_value=fake_client), \
             patch("xgent_app.agent_search._RETRY_BACKOFF_SECONDS", 0.0):
            data = await _post_json("https://api.tavily.com/search", {"query": "hi"}, "tvly-key")
        self.assertEqual([{"title": "ok"}], data["results"])
        self.assertEqual(2, fake_client.post.await_count)

    async def test_post_json_does_not_retry_timeout(self):
        fake_client = AsyncMock()
        fake_client.is_closed = False
        fake_client.post = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))

        with patch("xgent_app.agent_search._get_search_client", return_value=fake_client), \
             patch("xgent_app.agent_search._RETRY_BACKOFF_SECONDS", 0.0):
            with self.assertRaises(httpx.ReadTimeout):
                await _post_json("https://api.tavily.com/search", {"query": "hi"}, "tvly-key")
        self.assertEqual(1, fake_client.post.await_count)
        await close_search_client()


class PartAStabilityTests(SectionsProbeMixin, unittest.TestCase):
    def test_atomic_write_and_trigger_output_file_cap(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, os, sys
from pathlib import Path

async def run():
    # 1. Atomic write_file + edit_file leaves zero temp files and preserves exact content
    work = Path(ns['AgentExecutor'].WORK_DIR) / 'workspace'
    work.mkdir(parents=True, exist_ok=True)
    target = work / 'atomic_probe.txt'
    res_w = await ns['AgentExecutor'].write_file(str(target), 'line1\nline2\n', native_content=True)
    res_e = await ns['AgentExecutor'].edit_file('', explicit_path=str(target), native_edit=('line2', 'line2_updated'))
    leftover_tmp = [p.name for p in work.glob('.xgent-write-*')]
    final_content = target.read_text(encoding='utf-8')

    # 2. Trigger command output file is capped cleanly and cleans _processes
    orig_cap = ns['SelfTriggerManager'].MAX_OUTPUT_FILE_BYTES
    ns['SelfTriggerManager'].MAX_OUTPUT_FILE_BYTES = 4096
    try:
        cmd = f'"{sys.executable}" -c "print(\'X\' * 20000)"'
        task = {'id': 'cap_task_1', 'command': cmd, 'chat_id': 1, 'conversation_id': 'global_memory', 'condition_expr': ''}
        trig_res = await ns['SelfTriggerManager']._run_trigger_command(task, 'run_cap_1')
        out_file = Path(trig_res['output_path'])
        out_text = out_file.read_text(encoding='utf-8')
        proc_cleaned = 'cap_task_1' not in ns['SelfTriggerManager']._processes
    finally:
        ns['SelfTriggerManager'].MAX_OUTPUT_FILE_BYTES = orig_cap

    print(json.dumps({
        'write_bytes': res_w['bytes'],
        'edit_ok': res_e['success'],
        'leftover_tmp': leftover_tmp,
        'final_content': final_content,
        'trig_status': trig_res['status'],
        'has_cap_notice': '上限，后续输出已省略写入磁盘' in out_text,
        'out_file_size': len(out_text.encode('utf-8')),
        'proc_cleaned': proc_cleaned,
    }))

asyncio.run(run())
''')
        self.assertTrue(result['edit_ok'])
        self.assertEqual([], result['leftover_tmp'])
        self.assertEqual('line1\nline2_updated\n', result['final_content'])
        self.assertEqual('completed', result['trig_status'])
        self.assertTrue(result['has_cap_notice'])
        self.assertLess(result['out_file_size'], 12000)
        self.assertTrue(result['proc_cleaned'])

    def test_web_outbox_deleted_conversations_is_bounded(self):
        from xgent_app.web_bridge import WebOutbox

        outbox = WebOutbox()
        for i in range(700):
            outbox.put({'type': 'conversation_deleted', 'conversation_id': f'cid_{i}'})
        self.assertLessEqual(len(outbox._deleted_conversations), outbox._max_deleted_conversations)
        self.assertEqual(512, len(outbox._deleted_conversations))
        self.assertIn('cid_699', outbox._deleted_conversations)
        self.assertNotIn('cid_0', outbox._deleted_conversations)
        outbox.close()

    def test_mcp_stdio_terminate_process_group_exists_and_handles_exited_proc(self):
        from types import SimpleNamespace
        from xgent_app.mcp_client import StdioMcpTransport

        exited = SimpleNamespace(returncode=0, pid=999999)
        asyncio.run(StdioMcpTransport._terminate_process_group(exited, force=False))
        asyncio.run(StdioMcpTransport._terminate_process_group(exited, force=True))

