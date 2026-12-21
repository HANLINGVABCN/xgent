"""Unit & integration tests for native OpenAI Responses API (/v1/responses)."""
from __future__ import annotations

import json
import unittest

import httpx

from xgent_app.media_inputs import MediaInputError, native_binary_kind
from xgent_app.thinking_display import ThinkingCapture, capture_complete, capture_stream
from xgent_app.tool_calls import (
    ResponseCapture,
    ToolSession,
    apply_request,
    definitions,
    session_scope,
)
from tests.test_external_sync import SectionsProbeMixin


class ResponsesToolAndThinkingTests(unittest.TestCase):
    def test_native_binary_kind_supports_pdf_for_openai_responses(self):
        self.assertEqual(native_binary_kind('openai_responses', 'application/pdf'), 'pdf')
        with self.assertRaises(MediaInputError):
            native_binary_kind('openai_responses', 'audio/mpeg')

    def test_flat_tool_definitions_for_openai_responses(self):
        tools = definitions('openai_responses')
        self.assertTrue(tools)
        first = tools[0]
        self.assertEqual(first['type'], 'function')
        self.assertIn('name', first)
        self.assertIn('parameters', first)
        self.assertNotIn('function', first)

    def test_streaming_tool_capture_and_wire_history_roundtrip(self):
        session = ToolSession('openai_responses', 'OpenAI', 'gpt-5', 'run_resp_1', mode='toolcall')
        cap = ResponseCapture(session)
        events = [
            {'type': 'response.created', 'response': {'id': 'resp_123', 'status': 'in_progress'}},
            {
                'type': 'response.output_item.added',
                'output_index': 0,
                'item': {'id': 'fc_1', 'type': 'function_call', 'call_id': 'call_abc', 'name': 'exec_command', 'arguments': ''},
            },
            {'type': 'response.function_call_arguments.delta', 'output_index': 0, 'item_id': 'fc_1', 'delta': '{"command":'},
            {'type': 'response.function_call_arguments.delta', 'output_index': 0, 'item_id': 'fc_1', 'delta': '"echo hi"}'},
            {'type': 'response.function_call_arguments.done', 'output_index': 0, 'item_id': 'fc_1', 'arguments': '{"command":"echo hi"}'},
            {
                'type': 'response.output_item.done',
                'output_index': 0,
                'item': {'id': 'fc_1', 'type': 'function_call', 'call_id': 'call_abc', 'name': 'exec_command', 'arguments': '{"command":"echo hi"}'},
            },
            {'type': 'response.completed', 'response': {'id': 'resp_123', 'status': 'completed'}},
        ]
        for ev in events:
            cap.observe(ev, 'openai_responses', stream=True)
        cap.finalize()
        self.assertEqual(cap.response_id, 'resp_123')
        self.assertEqual(len(cap.calls), 1)
        self.assertEqual(cap.calls[0]['id'], 'call_abc')
        self.assertEqual(cap.calls[0]['name'], 'exec_command')
        self.assertEqual(cap.calls[0]['arguments'], {'command': 'echo hi'})

        # Round-trip through apply_request / wire_history
        history = [
            {'role': 'user', 'content': '帮我执行 echo hi'},
            cap.message('好的，马上执行。'),
            {
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': 'hi'},
                    {'type': 'image', 'mime_type': 'image/png', 'data': 'AAAA'},
                ],
                'native_result': {'id': 'call_abc', 'run_id': 'run_resp_1', 'response_id': 'resp_123'},
            },
        ]

        def fake_convert(content):
            if isinstance(content, str):
                return [{'type': 'input_text', 'text': content}]
            out = []
            for p in content:
                if p['type'] == 'text':
                    out.append({'type': 'input_text', 'text': p['text']})
                elif p['type'] == 'image':
                    out.append({'type': 'input_image', 'image_url': f"data:{p['mime_type']};base64,{p['data']}"})
            return out

        body = {'model': 'gpt-5'}
        from xgent_app import tool_calls as tc
        with session_scope(session):
            token = tc._response.set(ResponseCapture(session))
            try:
                apply_request(body, history, {'openai_responses': fake_convert})
            finally:
                tc._response.reset(token)

        types = [item['type'] for item in body['input']]
        self.assertEqual(types, ['message', 'message', 'function_call', 'function_call_output', 'message'])
        self.assertEqual(body['input'][1]['content'][0]['type'], 'output_text')
        self.assertEqual(body['input'][2]['call_id'], 'call_abc')
        self.assertEqual(body['input'][3]['output'], 'hi')
        self.assertEqual(body['input'][4]['content'][0]['type'], 'input_image')

    def test_incomplete_response_rejects_truncated_tool_call(self):
        from xgent_app.attachments import AttachmentContextError
        session = ToolSession('openai_responses', 'OpenAI', 'o3', 'run_inc', mode='toolcall')
        cap = ResponseCapture(session)
        cap.observe({
            'type': 'response.output_item.added',
            'output_index': 0,
            'item': {'id': 'fc_1', 'type': 'function_call', 'call_id': 'call_1', 'name': 'exec_command', 'arguments': '{"command":"ls"}'},
        }, 'openai_responses', stream=True)
        cap.observe({
            'type': 'response.incomplete',
            'response': {'id': 'resp_inc', 'status': 'incomplete', 'incomplete_details': {'reason': 'max_output_tokens'}},
        }, 'openai_responses', stream=True)
        with self.assertRaises(AttachmentContextError):
            cap.finalize()


class ResponsesSectionIntegrationTests(SectionsProbeMixin, unittest.TestCase):
    def test_responses_streaming_nonstreaming_usage_thinking_and_fallback(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, json
import httpx
from xgent_app.thinking_display import ThinkingCapture
from xgent_app.tool_calls import ToolSession, session_scope, ResponseCapture
from xgent_app import tool_calls as tc

async def main():
    await ns['UserDataManager'].init()
    ns['UserDataManager'].set('thinking_level', 'high')
    MC = ns['ModelClient']
    assert 'openai_responses' in ns['VALID_PROVIDER_API_FORMATS']
    assert ns['classify_provider_mode']('openai_responses', 'https://api.openai.com/v1') == 'openai_responses'
    assert ns['get_provider_request_hint']('openai_responses', 'https://api.openai.com/v1') == '.../responses'

    # 1. Streaming SSE with reasoning summary + text deltas + cached/reasoning usage + tool call
    captured_requests = []
    sse_payload = "\n\n".join([
        'event: response.created\ndata: ' + json.dumps({'type': 'response.created', 'response': {'id': 'resp_stream_1', 'status': 'in_progress'}}),
        'event: response.reasoning_summary_text.delta\ndata: ' + json.dumps({'type': 'response.reasoning_summary_text.delta', 'delta': '先检查命令。'}),
        'event: response.reasoning_summary_part.done\ndata: ' + json.dumps({'type': 'response.reasoning_summary_part.done'}),
        'event: response.output_text.delta\ndata: ' + json.dumps({'type': 'response.output_text.delta', 'delta': '你好，'}),
        'event: response.output_text.delta\ndata: ' + json.dumps({'type': 'response.output_text.delta', 'delta': '世界！'}),
        'event: response.completed\ndata: ' + json.dumps({
            'type': 'response.completed',
            'response': {
                'id': 'resp_stream_1',
                'status': 'completed',
                'usage': {
                    'input_tokens': 1200,
                    'output_tokens': 350,
                    'total_tokens': 1550,
                    'input_tokens_details': {'cached_tokens': 800},
                    'output_tokens_details': {'reasoning_tokens': 210},
                },
            },
        }),
    ]) + "\n\n"

    def stream_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        captured_requests.append((str(request.url), body))
        # First call simulates summary rejection -> must strip reasoning.summary and retry!
        if len(captured_requests) == 1:
            return httpx.Response(400, json={'error': {'message': 'Organization must be verified to use reasoning.summary'}})
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse_payload.encode('utf-8'))

    transport = httpx.MockTransport(stream_handler)
    orig_ctx = MC._http_client_context

    import contextlib
    @contextlib.asynccontextmanager
    async def mock_ctx():
        async with httpx.AsyncClient(transport=transport) as client:
            yield client

    MC._http_client_context = staticmethod(mock_ctx)
    try:
        usage_sink = []
        thinking = ThinkingCapture()
        chunks = []
        async for ch in MC.think_and_reply_stream(
            'OpenAI-Resp', 'sk-test-key', 'https://api.openai.com/v1',
            'gpt-5', '你是资深工程师', [{'role': 'user', 'content': '打个招呼'}],
            max_tokens=1024, api_format='openai_responses',
            usage_sink=usage_sink, thinking_sink=thinking,
        ):
            chunks.append(ch)
        stream_text = ''.join(chunks)
        thinking_snap = thinking.snapshot()

        # 2. Non-streaming with temperature rejection fallback on gpt-4.1-mini + function_call
        ns['UserDataManager'].set('thinking_level', 'auto')
        ns_requests = []
        def complete_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode('utf-8'))
            ns_requests.append((str(request.url), body))
            if len(ns_requests) == 1 and 'temperature' in body:
                return httpx.Response(400, json={'error': {'message': "Unsupported parameter: 'temperature'"}})
            return httpx.Response(200, json={
                'id': 'resp_ns_1',
                'status': 'completed',
                'output': [
                    {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': '准备执行命令'}]},
                    {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'OK完成'}]},
                    {'type': 'function_call', 'id': 'fc_9', 'call_id': 'call_9', 'name': 'exec_command', 'arguments': '{"command":"uname -a"}'},
                ],
                'usage': {
                    'input_tokens': 500,
                    'output_tokens': 120,
                    'total_tokens': 620,
                    'input_tokens_details': {'cached_tokens': 300},
                    'output_tokens_details': {'reasoning_tokens': 80},
                },
            })

        transport2 = httpx.MockTransport(complete_handler)
        @contextlib.asynccontextmanager
        async def mock_ctx2():
            async with httpx.AsyncClient(transport=transport2) as client:
                yield client
        MC._http_client_context = staticmethod(mock_ctx2)

        usage_sink2 = []
        thinking2 = ThinkingCapture()
        sess = ToolSession('openai_responses', 'OpenAI-Resp', 'gpt-4.1-mini', 'run_ns', mode='toolcall')
        cap = ResponseCapture(sess)
        with session_scope(sess):
            tok = tc._response.set(cap)
            try:
                reply_text, err = await MC.think_and_reply(
                    'OpenAI-Resp', 'sk-test-key', 'https://api.openai.com/v1',
                    'gpt-4.1-mini', '系统指令', [{'role': 'user', 'content': '查系统'}],
                    max_tokens=256, api_format='openai_responses',
                    usage_sink=usage_sink2, thinking_sink=thinking2,
                )
            finally:
                tc._response.reset(tok)
        cap.finalize()
        thinking_snap2 = thinking2.snapshot()
    finally:
        MC._http_client_context = orig_ctx

    print(json.dumps({
        'stream_attempts': len(captured_requests),
        'stream_url': captured_requests[0][0],
        'first_has_summary': 'summary' in (captured_requests[0][1].get('reasoning') or {}),
        'second_no_summary': 'summary' not in (captured_requests[1][1].get('reasoning') or {}),
        'gpt5_no_temp': 'temperature' not in captured_requests[0][1],
        'max_output_tokens': captured_requests[0][1].get('max_output_tokens'),
        'instructions': captured_requests[0][1].get('instructions'),
        'stream_text': stream_text,
        'stream_usage': usage_sink[-1] if usage_sink else None,
        'stream_thinking': thinking_snap['text'] if thinking_snap else '',
        'ns_attempts': len(ns_requests),
        'ns_temp_stripped': 'temperature' not in ns_requests[-1][1],
        'ns_text': str(reply_text or ''),
        'ns_err': err,
        'ns_calls': [(c['id'], c['name'], c['arguments']) for c in cap.calls],
        'ns_usage': usage_sink2[-1] if usage_sink2 else None,
        'ns_thinking': thinking_snap2['text'] if thinking_snap2 else '',
        'ns_tools_flat': bool(ns_requests[0][1].get('tools')) and 'function' not in ns_requests[0][1]['tools'][0],
    }, ensure_ascii=False))
    db = await ns['BotMemoryDB'].get_instance()
    await db.close()

asyncio.run(main())
''')
        self.assertEqual(result['stream_attempts'], 2)
        self.assertEqual(result['stream_url'], 'https://api.openai.com/v1/responses')
        self.assertTrue(result['first_has_summary'])
        self.assertTrue(result['second_no_summary'])
        self.assertTrue(result['gpt5_no_temp'])
        self.assertEqual(result['max_output_tokens'], 1024)
        self.assertEqual(result['instructions'], '你是资深工程师')
        self.assertEqual(result['stream_text'], '你好，世界！')
        self.assertEqual(
            {k: result['stream_usage'][k] for k in ('input_tokens', 'output_tokens', 'reasoning_tokens', 'cached_tokens', 'total_tokens')},
            {
                'input_tokens': 1200,
                'output_tokens': 350,
                'reasoning_tokens': 210,
                'cached_tokens': 800,
                'total_tokens': 1550,
            },
        )
        self.assertIn('raw_usage', result['stream_usage'])
        self.assertIn('先检查命令。', result['stream_thinking'])
        self.assertEqual(result['ns_attempts'], 2)
        self.assertTrue(result['ns_temp_stripped'])
        self.assertEqual(result['ns_text'], 'OK完成')
        self.assertIsNone(result['ns_err'])
        self.assertEqual(result['ns_calls'], [['call_9', 'exec_command', {'command': 'uname -a'}]])
        self.assertEqual(result['ns_usage']['cached_tokens'], 300)
        self.assertEqual(result['ns_usage']['reasoning_tokens'], 80)
        self.assertIn('准备执行命令', result['ns_thinking'])
        self.assertTrue(result['ns_tools_flat'])

    def test_workbench_accepts_and_tests_openai_responses_provider(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, contextlib, json
import httpx
from xgent_app.workbench import Workbench

async def main():
    await ns['UserDataManager'].init()
    w = Workbench(ns)
    MC = ns['ModelClient']
    orig_ctx = MC._http_client_context

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            'id': 'resp_wb_test',
            'status': 'completed',
            'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'OK'}]}],
            'usage': {'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12},
        })

    @contextlib.asynccontextmanager
    async def mock_ctx():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    MC._http_client_context = staticmethod(mock_ctx)
    try:
        listed = await w.providers({})
        saved = await w.save_provider({
            'name': 'OpenAI-Resp',
            'base_url': 'https://api.openai.com/v1',
            'api_format': 'openai_responses',
            'api_key': 'sk-resp-secret-123',
            'models': ['gpt-5'],
        })
        tested = await w.test_provider_model({'name': 'OpenAI-Resp', 'model': 'gpt-5'})
    finally:
        MC._http_client_context = orig_ctx

    print(json.dumps({
        'in_formats': 'openai_responses' in listed['formats'],
        'saved_ok': bool(saved.get('ok')),
        'tested_ok': bool(tested.get('ok')),
        'tested_format': tested.get('api_format'),
        'tested_preview': tested.get('reply_preview'),
        'tested_usage': tested.get('usage'),
    }, ensure_ascii=False))
    db = await ns['BotMemoryDB'].get_instance()
    await db.close()

asyncio.run(main())
''')
        self.assertTrue(result['in_formats'])
        self.assertTrue(result['saved_ok'])
        self.assertTrue(result['tested_ok'])
        self.assertEqual(result['tested_format'], 'openai_responses')
        self.assertEqual(result['tested_preview'], 'OK')
        self.assertEqual(result['tested_usage']['total_tokens'], 12)

    def test_chat_completions_reasoning_model_params_and_responses_prompt_cache_key(self):
        result = self.run_probe(self.SECTIONS_PREAMBLE + r'''
import asyncio, contextlib, json
import httpx
from xgent_app.conversations import ConversationScope, bind_conversation

async def main():
    await ns['UserDataManager'].init()
    MC = ns['ModelClient']
    orig_ctx = MC._http_client_context

    # 1. openai_compatible with o3-mini automatically uses max_completion_tokens and omits temperature
    seen_o3 = []
    def o3_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode('utf-8'))
        seen_o3.append(body)
        return httpx.Response(200, json={'choices': [{'message': {'content': 'o3 ok'}, 'finish_reason': 'stop'}]})

    # 2. openai_compatible with custom reasoning model rejects max_tokens + temperature -> auto retries!
    seen_custom = []
    def custom_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode('utf-8'))
        seen_custom.append(body)
        if 'max_tokens' in body:
            return httpx.Response(400, json={'error': {'message': "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."}})
        if 'temperature' in body:
            return httpx.Response(400, json={'error': {'message': "Unsupported value: 'temperature' does not support 0.7"}})
        return httpx.Response(200, json={'choices': [{'message': {'content': 'custom ok'}, 'finish_reason': 'stop'}]})

    # 3. openai_responses inside ConversationScope sends deterministic prompt_cache_key and auto-strips if rejected
    seen_cache = []
    def cache_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode('utf-8'))
        seen_cache.append(body)
        if 'prompt_cache_key' in body:
            return httpx.Response(400, json={'error': {'message': "Unknown parameter: 'prompt_cache_key'"}})
        return httpx.Response(200, json={
            'id': 'resp_ck_1', 'status': 'completed',
            'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'ck ok'}]}],
        })

    @contextlib.asynccontextmanager
    async def ctx_for(handler):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield client

    try:
        MC._http_client_context = staticmethod(lambda: ctx_for(o3_handler))
        r1, e1 = await MC.think_and_reply('P1', 'sk-1', 'https://api.example.com/v1', 'o3-mini', '', [{'role': 'user', 'content': 'hi'}], max_tokens=64, api_format='openai_compatible')

        MC._http_client_context = staticmethod(lambda: ctx_for(custom_handler))
        r2, e2 = await MC.think_and_reply('P2', 'sk-2', 'https://api.example.com/v1', 'my-reasoner-v1', '', [{'role': 'user', 'content': 'hi'}], max_tokens=128, api_format='openai_compatible')

        MC._http_client_context = staticmethod(lambda: ctx_for(cache_handler))
        with bind_conversation(ConversationScope('conv-cache-demo', 1)):
            r3, e3 = await MC.think_and_reply('P3', 'sk-3', 'https://api.example.com/v1', 'gpt-5', '', [{'role': 'user', 'content': 'hi'}], max_tokens=128, api_format='openai_responses')
            # Second call should remember unsupported prompt_cache_key and succeed in 1 request!
            r4, e4 = await MC.think_and_reply('P3', 'sk-3', 'https://api.example.com/v1', 'gpt-5', '', [{'role': 'user', 'content': 'hi again'}], max_tokens=128, api_format='openai_responses')
    finally:
        MC._http_client_context = orig_ctx

    print(json.dumps({
        'o3_reply': str(r1 or ''), 'o3_err': e1,
        'o3_has_mct': seen_o3[0].get('max_completion_tokens') == 64 and 'max_tokens' not in seen_o3[0],
        'o3_no_temp': 'temperature' not in seen_o3[0],
        'custom_reply': str(r2 or ''), 'custom_err': e2, 'custom_attempts': len(seen_custom),
        'custom_final_mct': seen_custom[-1].get('max_completion_tokens') == 128 and 'temperature' not in seen_custom[-1],
        'cache_reply': str(r3 or ''), 'cache_err': e3,
        'cache_first_had_key': str(seen_cache[0].get('prompt_cache_key') or '').startswith('xgent-'),
        'cache_second_stripped': 'prompt_cache_key' not in seen_cache[1],
        'cache_third_remembered': len(seen_cache) == 3 and 'prompt_cache_key' not in seen_cache[2],
        'r4_ok': str(r4 or '') == 'ck ok' and e4 is None,
    }))
    db = await ns['BotMemoryDB'].get_instance()
    await db.close()

asyncio.run(main())
''')
        self.assertEqual(result['o3_reply'], 'o3 ok')
        self.assertIsNone(result['o3_err'])
        self.assertTrue(result['o3_has_mct'])
        self.assertTrue(result['o3_no_temp'])
        self.assertEqual(result['custom_reply'], 'custom ok')
        self.assertIsNone(result['custom_err'])
        self.assertEqual(result['custom_attempts'], 3)
        self.assertTrue(result['custom_final_mct'])
        self.assertEqual(result['cache_reply'], 'ck ok')
        self.assertIsNone(result['cache_err'])
        self.assertTrue(result['cache_first_had_key'])
        self.assertTrue(result['cache_second_stripped'])
        self.assertTrue(result['cache_third_remembered'])
        self.assertTrue(result['r4_ok'])


if __name__ == '__main__':
    unittest.main()
