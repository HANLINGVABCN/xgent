"""Tests for controlled parallel execution of contiguous read-only tool calls."""

from __future__ import annotations

import asyncio
import time
import unittest

from xgent_app.parallel_tools import (
    PARALLEL_READ_ONLY_TYPES,
    execute_read_only_wave,
    is_parallel_read_only,
    plan_parallel_read_waves,
    select_runnable_wave_items,
)


class ParallelToolsTests(unittest.TestCase):
    def test_wave_planning_enforces_mutating_barriers(self):
        blocks = [
            {"type": "read", "body": "a.py"},
            {"type": "grep", "body": "foo"},
            {"type": "intel", "body": "summary"},
            {"type": "edit", "path": "a.py", "body": "..."},
            {"type": "read", "body": "a.py"},
            {"type": "run", "body": "pytest"},
            {"type": "search", "body": "q"},
            {"type": "fetch", "body": "https://example.com"},
            {"type": "mcp", "path": "srv/tool", "body": "{}"},
            {"type": "read", "body": "b.py"},
            {"type": "read", "body": "c.py"},
        ]
        waves = plan_parallel_read_waves(blocks)
        self.assertEqual({0, 6, 9}, set(waves.keys()))
        self.assertEqual([0, 1, 2], [idx for idx, _ in waves[0]])
        self.assertEqual([6, 7], [idx for idx, _ in waves[6]])
        self.assertEqual([9, 10], [idx for idx, _ in waves[9]])

        # Verify mutating/stateful types are never classified as parallel read-only.
        for kind in ("edit", "file", "file_base64", "run", "shell", "stdin", "shellkill", "sendfile", "media", "ask", "over", "mcp"):
            self.assertFalse(is_parallel_read_only({"type": kind}), kind)
        for kind in PARALLEL_READ_ONLY_TYPES:
            self.assertTrue(is_parallel_read_only({"type": kind}), kind)

    def test_select_runnable_wave_items_deduplicates_native_calls(self):
        wave = [
            (0, {"type": "read", "native_response_id": "r1", "native_call_id": "c1"}),
            (1, {"type": "read", "native_response_id": "r1", "native_call_id": "c1"}),
            (2, {"type": "grep", "native_response_id": "r1", "native_call_id": "c2"}),
            (3, {"type": "grep", "native_response_id": "r1", "native_call_id": "c3"}),
        ]
        runnable = select_runnable_wave_items(wave, executed_keys={("r1", "c2")})
        self.assertEqual([0, 3], [idx for idx, _ in runnable])

        # Fewer than 2 unique items falls back to sequential execution (empty wave).
        self.assertEqual(
            [],
            select_runnable_wave_items(wave, executed_keys={("r1", "c2"), ("r1", "c3")}),
        )

    def test_execute_wave_runs_concurrently_with_bounded_semaphore(self):
        async def _run():
            active = 0
            peak = 0
            items = [(i, {"type": "read", "body": f"f{i}.py"}) for i in range(4)]

            async def runner(block):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.08)
                active -= 1
                return {"success": True, "body": block["body"]}

            t0 = time.monotonic()
            results = await execute_read_only_wave(items, runner, max_concurrency=2)
            elapsed = time.monotonic() - t0
            return results, peak, elapsed

        results, peak, elapsed = asyncio.run(_run())
        self.assertEqual({0, 1, 2, 3}, set(results.keys()))
        self.assertEqual(["f0.py", "f1.py", "f2.py", "f3.py"], [results[i]["body"] for i in range(4)])
        self.assertEqual(2, peak)
        # 4 * 0.08s = 0.32s sequentially; with concurrency=2 should take ~0.16s.
        self.assertLess(elapsed, 0.28)

    def test_execute_wave_cancels_promptly_on_stop_event(self):
        async def _run():
            stop_event = asyncio.Event()
            cancelled_count = 0
            started = asyncio.Event()
            items = [(0, {"type": "fetch", "body": "u1"}), (1, {"type": "fetch", "body": "u2"})]

            async def slow_runner(_block):
                nonlocal cancelled_count
                started.set()
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    cancelled_count += 1
                    raise
                return {"success": True}

            async def trigger_stop():
                await started.wait()
                await asyncio.sleep(0.03)
                stop_event.set()

            stopper = asyncio.create_task(trigger_stop())
            t0 = time.monotonic()
            results = await execute_read_only_wave(
                items, slow_runner, max_concurrency=2, stop_event=stop_event
            )
            elapsed = time.monotonic() - t0
            await stopper
            return results, cancelled_count, elapsed

        results, cancelled_count, elapsed = asyncio.run(_run())
        self.assertEqual({}, results)
        self.assertEqual(2, cancelled_count)
        self.assertLess(elapsed, 1.0)

    def test_execute_wave_isolates_unexpected_exceptions(self):
        async def _run():
            items = [
                (0, {"type": "read", "body": "ok"}),
                (1, {"type": "read", "body": "boom"}),
                (2, {"type": "read", "body": "ok2"}),
            ]

            async def runner(block):
                if block["body"] == "boom":
                    raise RuntimeError("boom")
                return {"success": True, "body": block["body"]}

            return await execute_read_only_wave(items, runner)

        results = asyncio.run(_run())
        self.assertEqual({0, 2}, set(results.keys()))
        self.assertEqual("ok", results[0]["body"])
        self.assertEqual("ok2", results[2]["body"])

    def test_end_to_end_parallel_read_wave_and_write_barrier_with_claude_cache(self):
        from tests.test_thinking_params import run_in_app

        result = run_in_app(r'''
import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
import xgent_server as bot
from tests.native_tool_probe import NativeHarness


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        async with NativeHarness(bot, root, "claude", "nonstream") as h:
            file_a = root / "a.txt"
            file_b = root / "b.txt"
            file_a.write_text("OLD_A\n", encoding="utf-8")
            file_b.write_text("CONTENT_B\n", encoding="utf-8")

            active_reads = 0
            peak_reads = 0
            orig_read = bot.AgentExecutor.read_path_for_model

            async def timed_read(path, api_format="openai"):
                nonlocal active_reads, peak_reads
                active_reads += 1
                peak_reads = max(peak_reads, active_reads)
                try:
                    await asyncio.sleep(0.08)
                    return await orig_read(path, api_format)
                finally:
                    active_reads -= 1

            h.responses = [
                ([
                    {"id": "call_1", "name": "read_file", "arguments": {"path": str(file_a)}},
                    {"id": "call_2", "name": "read_file", "arguments": {"path": str(file_b)}},
                    {"id": "call_3", "name": "edit_file", "arguments": {"path": str(file_a), "old": "OLD_A", "new": "NEW_A"}},
                    {"id": "call_4", "name": "read_file", "arguments": {"path": str(file_a)}},
                ], ""),
                ([], "ALL_DONE"),
            ]

            with patch.object(bot.AgentExecutor, "read_path_for_model", side_effect=timed_read):
                await bot.process_conversation(h.update, h.context, "inspect and edit")

            # Inspect second Claude request: tool_results order + contents + prompt cache breakpoints.
            second_req = h.requests[1]
            tool_results = [
                block
                for msg in second_req["messages"]
                if isinstance(msg.get("content"), list)
                for block in msg["content"]
                if block.get("type") == "tool_result"
            ]
            result_texts = [
                "\n".join(p.get("text", "") for p in tr.get("content", []) if isinstance(p, dict))
                for tr in tool_results
            ]
            bp_count = (
                sum(1 for b in second_req.get("system", []) if isinstance(b, dict) and "cache_control" in b)
                + sum(1 for t in second_req.get("tools", []) if isinstance(t, dict) and "cache_control" in t)
                + sum(
                    1
                    for m in second_req.get("messages", [])
                    if isinstance(m.get("content"), list)
                    for b in m["content"]
                    if isinstance(b, dict) and "cache_control" in b
                )
            )
            print(json.dumps({
                "request_count": len(h.requests),
                "peak_reads": peak_reads,
                "result_ids": [tr.get("tool_use_id") for tr in tool_results],
                "first_read_has_old": "OLD_A" in result_texts[0],
                "second_read_has_b": "CONTENT_B" in result_texts[1],
                "fourth_read_has_new": "NEW_A" in result_texts[3] and "OLD_A" not in result_texts[3],
                "file_a_final": file_a.read_text(encoding="utf-8").strip(),
                "tool_last_cached": "cache_control" in second_req["tools"][-1],
                "system_cached": isinstance(second_req["system"], list) and "cache_control" in second_req["system"][-1],
                "bp_count": bp_count,
            }, ensure_ascii=False))


asyncio.run(main())
''')
        self.assertEqual(2, result["request_count"])
        self.assertEqual(2, result["peak_reads"])
        self.assertEqual(["call_1", "call_2", "call_3", "call_4"], result["result_ids"])
        self.assertTrue(result["first_read_has_old"])
        self.assertTrue(result["second_read_has_b"])
        self.assertTrue(result["fourth_read_has_new"])
        self.assertEqual("NEW_A", result["file_a_final"])
        self.assertTrue(result["tool_last_cached"])
        self.assertTrue(result["system_cached"])
        self.assertLessEqual(result["bp_count"], 4)


if __name__ == "__main__":
    unittest.main()
