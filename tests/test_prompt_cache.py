"""Tests for Anthropic Claude explicit prompt caching, fallback, and usage stats."""

from __future__ import annotations

import copy
import unittest

from xgent_app.presentation import usage_details
from xgent_app.prompt_cache import (
    CACHE_CONTROL_EPHEMERAL,
    MAX_CACHE_BREAKPOINTS,
    apply_claude_prompt_cache,
    is_prompt_cache_rejection,
    strip_claude_prompt_cache,
)
from tests.test_thinking_params import run_in_app


def _count_breakpoints(body: dict) -> int:
    total = 0
    if isinstance(body.get("system"), list):
        total += sum(1 for b in body["system"] if isinstance(b, dict) and "cache_control" in b)
    if isinstance(body.get("tools"), list):
        total += sum(1 for t in body["tools"] if isinstance(t, dict) and "cache_control" in t)
    for msg in body.get("messages") or []:
        if isinstance(msg.get("content"), list):
            total += sum(1 for b in msg["content"] if isinstance(b, dict) and "cache_control" in b)
    return total


class PromptCacheUnitTests(unittest.TestCase):
    def test_applies_breakpoints_respecting_limit_and_immutability(self):
        orig_tools = [
            {"name": "read_file", "description": "r", "input_schema": {"type": "object"}},
            {"name": "edit_file", "description": "e", "input_schema": {"type": "object"}},
        ]
        orig_messages = [
            {"role": "user", "content": "msg-1"},
            {"role": "assistant", "content": [{"type": "text", "text": "ans-1"}]},
            {"role": "user", "content": "msg-2"},
            {"role": "assistant", "content": [{"type": "text", "text": "ans-2"}]},
            {"role": "user", "content": [{"type": "text", "text": "msg-3"}]},
        ]
        tools_snapshot = copy.deepcopy(orig_tools)
        messages_snapshot = copy.deepcopy(orig_messages)
        body = {
            "model": "claude-sonnet-4-5",
            "system": "You are a helpful agent.",
            "tools": orig_tools,
            "messages": orig_messages,
            "max_tokens": 4096,
        }

        state = apply_claude_prompt_cache(body)
        self.assertTrue(state["applied"])
        self.assertTrue(state["converted_system"])
        self.assertEqual("You are a helpful agent.", state["original_system"])
        self.assertLessEqual(_count_breakpoints(body), MAX_CACHE_BREAKPOINTS)
        self.assertEqual(4, _count_breakpoints(body))

        # System, last tool, and trailing messages carry ephemeral cache_control.
        self.assertEqual(
            [{"type": "text", "text": "You are a helpful agent.", "cache_control": CACHE_CONTROL_EPHEMERAL}],
            body["system"],
        )
        self.assertNotIn("cache_control", body["tools"][0])
        self.assertEqual(CACHE_CONTROL_EPHEMERAL, body["tools"][-1]["cache_control"])
        self.assertEqual(CACHE_CONTROL_EPHEMERAL, body["messages"][-1]["content"][-1]["cache_control"])
        self.assertEqual(CACHE_CONTROL_EPHEMERAL, body["messages"][2]["content"][-1]["cache_control"])

        # Caller-owned lists and dicts are untouched.
        self.assertEqual(tools_snapshot, orig_tools)
        self.assertEqual(messages_snapshot, orig_messages)

        # Stripping restores original system string, converted message strings, and removes all breakpoints.
        self.assertTrue(strip_claude_prompt_cache(body, state))
        self.assertEqual(0, _count_breakpoints(body))
        self.assertEqual("You are a helpful agent.", body["system"])
        self.assertEqual("msg-2", body["messages"][2]["content"])
        self.assertFalse(strip_claude_prompt_cache(body, state))

    def test_skips_thinking_and_empty_text_blocks(self):
        body = {
            "model": "claude-sonnet-4-5",
            "system": "",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "secret", "signature": "sig"},
                        {"type": "redacted_thinking", "data": "abc"},
                        {"type": "text", "text": ""},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
                        {"type": "text", "text": ""},
                    ],
                },
            ],
        }
        state = apply_claude_prompt_cache(body)
        self.assertTrue(state["applied"])
        # Empty system is left untouched.
        self.assertEqual("", body["system"])
        # Thinking/empty blocks never get cache_control; tool_result does.
        for block in body["messages"][0]["content"]:
            self.assertNotIn("cache_control", block)
        self.assertEqual(CACHE_CONTROL_EPHEMERAL, body["messages"][1]["content"][0]["cache_control"])
        self.assertNotIn("cache_control", body["messages"][1]["content"][1])

    def test_rejection_detection_distinguishes_cache_from_thinking_errors(self):
        state = {"applied": True, "converted_system": True}
        self.assertTrue(is_prompt_cache_rejection("unknown field cache_control", state))
        self.assertTrue(is_prompt_cache_rejection("Prompt Caching is not enabled on this gateway", state))
        self.assertTrue(is_prompt_cache_rejection("system: Input should be a valid string", state))
        self.assertFalse(is_prompt_cache_rejection("thinking / reasoning_effort is not supported", state))
        self.assertFalse(is_prompt_cache_rejection("rate limit exceeded", state))
        self.assertFalse(is_prompt_cache_rejection("unknown field cache_control", {"applied": False}))

    def test_usage_details_displays_cache_creation_when_positive(self):
        reply_with_write = {
            "round": 1,
            "usage": {
                "input_tokens": 50,
                "cached_tokens": 2000,
                "cache_creation_tokens": 1500,
                "output_tokens": 120,
                "total_tokens": 3670,
            },
            "elapsed_seconds": 1.2,
        }
        text = usage_details(reply_with_write)
        self.assertIn("缓存写入 Token：1,500", text)

        reply_without_write = {
            "round": 1,
            "usage": {"input_tokens": 50, "cached_tokens": 0, "output_tokens": 120, "total_tokens": 170},
            "elapsed_seconds": 1.0,
        }
        self.assertNotIn("缓存写入 Token", usage_details(reply_without_write))


class PromptCacheIntegrationTests(unittest.TestCase):
    def test_claude_stream_and_complete_prompt_cache_fallback_and_usage(self):
        result = run_in_app(r'''
import asyncio
import json
from contextlib import asynccontextmanager
import xgent_server as bot


class FakeResponse:
    def __init__(self, status_code, payload=None, text="", sse_lines=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")
        self._sse_lines = sse_lines or []

    def json(self):
        return self._payload

    async def aread(self):
        return self.text.encode("utf-8")

    async def aiter_lines(self):
        for line in self._sse_lines:
            yield line
            yield ""


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.requests.append(copy_json(json))
        return self.script.pop(0)

    @asynccontextmanager
    async def stream(self, method, url, json=None, headers=None, timeout=None):
        self.requests.append(copy_json(json))
        yield self.script.pop(0)


def copy_json(obj):
    return json.loads(json.dumps(obj))


async def main():
    bot.ModelClient._thinking_unsupported.clear()
    bot.ModelClient._prompt_cache_unsupported.clear()
    bot.UserDataManager.set("thinking_level", "auto")
    bot.UserDataManager.set("claude_prompt_caching", True)

    # 1) Non-stream: cache_control injected by default, and usage records cache_creation + cache_read.
    ok_payload = {
        "content": [{"type": "text", "text": "hello"}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 40,
            "cache_creation_input_tokens": 1200,
            "cache_read_input_tokens": 8000,
            "output_tokens": 60,
        },
    }
    client1 = FakeClient([FakeResponse(200, payload=ok_payload)])

    @asynccontextmanager
    async def fake_ctx1():
        yield client1

    orig_ctx = bot.ModelClient._http_client_context
    bot.ModelClient._http_client_context = staticmethod(fake_ctx1)
    usage1 = []
    text1, err1 = await bot.ModelClient._complete_claude(
        "k", "https://api.anthropic.com/v1", "claude-sonnet-4-5",
        "sys prompt", [{"role": "user", "content": "hi"}],
        usage_sink=usage1, prov_name="p_ok",
    )

    # 2) Non-stream proxy rejection: both thinking AND cache_control rejected across 3 attempts.
    bot.UserDataManager.set("thinking_level", "low")
    client2 = FakeClient([
        FakeResponse(400, text='{"error":{"message":"thinking budget_tokens not supported"}}'),
        FakeResponse(400, text='{"error":{"message":"unknown field cache_control"}}'),
        FakeResponse(200, payload={"content": [{"type": "text", "text": "recovered"}], "stop_reason": "end_turn"}),
    ])

    @asynccontextmanager
    async def fake_ctx2():
        yield client2

    bot.ModelClient._http_client_context = staticmethod(fake_ctx2)
    text2, err2 = await bot.ModelClient._complete_claude(
        "k", "https://proxy.example/v1", "claude-proxy",
        "sys prompt", [{"role": "user", "content": "hi"}],
        prov_name="p_proxy",
    )

    # 3) Subsequent call to remembered unsupported provider skips cache_control immediately.
    client3 = FakeClient([
        FakeResponse(200, payload={"content": [{"type": "text", "text": "direct"}], "stop_reason": "end_turn"}),
    ])

    @asynccontextmanager
    async def fake_ctx3():
        yield client3

    bot.ModelClient._http_client_context = staticmethod(fake_ctx3)
    text3, err3 = await bot.ModelClient._complete_claude(
        "k", "https://proxy.example/v1", "claude-proxy",
        "sys prompt", [{"role": "user", "content": "hi again"}],
        prov_name="p_proxy",
    )

    # 4) Stream: cache_control fallback + Anthropic SSE usage merge (message_start + message_delta).
    bot.UserDataManager.set("thinking_level", "auto")
    sse_lines = [
        'data: ' + json.dumps({
            "type": "message_start",
            "message": {
                "usage": {
                    "input_tokens": 30,
                    "cache_creation_input_tokens": 500,
                    "cache_read_input_tokens": 4000,
                    "output_tokens": 1,
                }
            },
        }),
        'data: ' + json.dumps({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "streamed"},
        }),
        'data: ' + json.dumps({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 170},
        }),
        'data: ' + json.dumps({"type": "message_stop"}),
    ]
    client4 = FakeClient([
        FakeResponse(400, text='{"error":{"message":"system: Input should be a valid string"}}'),
        FakeResponse(200, sse_lines=sse_lines),
    ])

    @asynccontextmanager
    async def fake_ctx4():
        yield client4

    bot.ModelClient._http_client_context = staticmethod(fake_ctx4)
    usage4 = []
    chunks = []
    async for ch in bot.ModelClient._stream_claude(
        "k", "https://proxy2.example/v1", "claude-stream-proxy",
        "sys prompt", [{"role": "user", "content": "hi"}],
        usage_sink=usage4, prov_name="p_stream_proxy",
    ):
        chunks.append(ch)

    bot.ModelClient._http_client_context = orig_ctx
    print(json.dumps({
        "text1": text1,
        "err1": err1,
        "req1_system": client1.requests[0]["system"],
        "usage1": {k: v for k, v in usage1[0].items() if k != "raw_usage"},
        "text2": text2,
        "err2": err2,
        "req2_attempts": len(client2.requests),
        "req2_final_has_thinking": "thinking" in client2.requests[-1],
        "req2_final_system_is_str": isinstance(client2.requests[-1]["system"], str),
        "remembered_proxy": bot.ModelClient._thinking_reject_key("p_proxy", "claude-proxy") in bot.ModelClient._prompt_cache_unsupported,
        "text3": text3,
        "req3_attempts": len(client3.requests),
        "req3_system_is_str": isinstance(client3.requests[0]["system"], str),
        "stream_text": "".join(chunks),
        "req4_attempts": len(client4.requests),
        "req4_final_system_is_str": isinstance(client4.requests[-1]["system"], str),
        "usage4": {k: v for k, v in usage4[0].items() if k != "raw_usage"},
    }, ensure_ascii=False))


asyncio.run(main())
''')
        self.assertEqual("hello", result["text1"])
        self.assertIsNone(result["err1"])
        self.assertIsInstance(result["req1_system"], list)
        self.assertEqual(CACHE_CONTROL_EPHEMERAL, result["req1_system"][0]["cache_control"])
        self.assertEqual(40, result["usage1"]["input_tokens"])
        self.assertEqual(8000, result["usage1"]["cached_tokens"])
        self.assertEqual(1200, result["usage1"]["cache_creation_tokens"])
        self.assertEqual(9300, result["usage1"]["total_tokens"])

        self.assertEqual("recovered", result["text2"])
        self.assertIsNone(result["err2"])
        self.assertEqual(3, result["req2_attempts"])
        self.assertFalse(result["req2_final_has_thinking"])
        self.assertTrue(result["req2_final_system_is_str"])
        self.assertTrue(result["remembered_proxy"])

        self.assertEqual("direct", result["text3"])
        self.assertEqual(1, result["req3_attempts"])
        self.assertTrue(result["req3_system_is_str"])

        self.assertEqual("streamed", result["stream_text"])
        self.assertEqual(2, result["req4_attempts"])
        self.assertTrue(result["req4_final_system_is_str"])
        # Anthropic SSE message_delta updated output_tokens from 1 -> 170 and refreshed total_tokens.
        self.assertEqual(30, result["usage4"]["input_tokens"])
        self.assertEqual(4000, result["usage4"]["cached_tokens"])
        self.assertEqual(500, result["usage4"]["cache_creation_tokens"])
        self.assertEqual(170, result["usage4"]["output_tokens"])
        self.assertEqual(4700, result["usage4"]["total_tokens"])


if __name__ == "__main__":
    unittest.main()
