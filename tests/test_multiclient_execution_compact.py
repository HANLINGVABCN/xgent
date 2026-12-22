"""Tests for Telegram & CLI/TUI compact multi-round execution presentation."""
import asyncio
from types import SimpleNamespace

from xgent_app import cli_render, cli_tui, native_rendering, telegram_chat, telegram_rich
from xgent_app.presentation import PresentationTurn, message_presentation
from xgent_app.presentation_delivery import PresentationBot
from xgent_app.telegram_presentation import chat_payload, current_chat_display


def test_telegram_output_headers_include_live_progress_duration_and_command_snippet():
    running_op = {
        "kind": "run",
        "running": True,
        "command": "uname -a\necho second",
        "output": "等待命令返回…",
        "_live_round": 2,
        "_live_ops": 3,
    }
    chunk = telegram_chat.output_chunks(running_op)[0]
    assert chunk.startswith("<blockquote expandable><b>⚪ run-x · 执行中</b> · 1 行")
    assert "第 2 轮 · 3 个操作" in chunk
    assert "<code>uname -a</code>" in chunk

    rich = "".join(telegram_rich.output_rich(running_op))
    assert "第 2 轮 · 3 个操作" in rich
    assert "<code>uname -a</code>" in rich

    done_op = {
        "kind": "run",
        "success": True,
        "command": "python3 -c 'print(123)'",
        "elapsed_seconds": 0.42,
        "output": "123",
    }
    done_chunk = telegram_chat.output_chunks(done_op)[0]
    assert done_chunk.startswith("<blockquote expandable><b>🟢 run-x · 输出</b> · 1 行")
    assert "0.4s" in done_chunk
    assert "<code>python3 -c" in done_chunk


def test_telegram_skips_redundant_completed_round_status_only_on_telegram():
    captured_displays = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            captured_displays.append((text, current_chat_display(), chat_payload({"text": text})))
            return SimpleNamespace(chat_id=chat_id, message_id=len(captured_displays))

    async def exercise():
        turn = PresentationTurn("folded")
        bot = PresentationBot(FakeBot(), turn)
        with message_presentation({"kind": "agent_status"}):
            await bot.send_message(chat_id=1, text="✅ Agent 第 1 轮 · 2 个操作已完成")
        with message_presentation({"kind": "agent_status"}):
            await bot.send_message(chat_id=1, text="⚠️ Agent 第 2 轮 · 处理失败，结果已保留")

    asyncio.run(exercise())
    assert len(captured_displays) == 2
    # Normal completed round counter is skipped ONLY for Telegram (chat_payload -> None)
    assert captured_displays[0][0] == "Agent 第 1 轮 · 2 个操作"
    assert captured_displays[0][1].get("skip") is True
    assert captured_displays[0][2] is None
    # Failure/stop status is NEVER skipped
    assert "处理失败" in captured_displays[1][0]
    assert captured_displays[1][1].get("skip") is not True
    assert captured_displays[1][2] is not None


def test_parallel_tool_calls_merge_into_single_compact_block_for_telegram_and_cli():
    calls = [
        {"id": "c1", "name": "exec_command", "arguments": {"command": "uname -a"}},
        {"id": "c2", "name": "read_file", "arguments": {"path": "README.md"}},
        {"id": "c3", "name": "exec_command", "arguments": {"command": "date"}},
    ]
    ops = [
        {"native_call_id": "c1", "state": "success"},
        {"native_call_id": "c2", "state": "success"},
        {"native_call_id": "c3", "state": "running"},
    ]

    # Telegram rich_calls: prose stays visible outside, 3 parallel calls merge into 1 expandable quote
    rich, fallback = native_rendering.rich_calls("先查一下环境：", calls)
    rich_joined = "".join(rich)
    fb_joined = "".join(fallback)
    assert "先查一下环境：" in rich_joined
    assert rich_joined.count("<blockquote expandable>") == 1
    assert "已调用 3 个操作" in rich_joined
    assert "run-x / read-x" in rich_joined
    assert fb_joined.count("<blockquote expandable>") == 1

    # CLI cli_html: prose stays visible, 3 calls merge into 1 data-compact="1" foldable block
    cli_out = native_rendering.cli_html("先查一下环境：", calls, lambda s: s, ops)
    assert "先查一下环境：" in cli_out
    assert cli_out.count("<blockquote expandable") == 1
    assert 'data-compact="1"' in cli_out
    assert "执行命令 / 读取文件 · 3 个操作" in cli_out

    # Legacy CLI collapses data-compact="1" to a single concise line
    legacy_renderer = cli_render.MessageRenderer(width=90)
    legacy_lines = legacy_renderer.render_text(cli_out, "HTML")
    legacy_plain = "\n".join(cli_render._ANSI_RE.sub("", ln) for ln in legacy_lines)
    assert "先查一下环境：" in legacy_plain
    assert "执行命令 / 读取文件 · 3 个操作" in legacy_plain
    assert "uname -a" not in legacy_plain

    # TUI collapses it to 1 clickable block header and expands to all 3 items on toggle
    tui_renderer = cli_tui.TuiMessageRenderer(cli_render.Palette(False), width=90)
    tui_lines = tui_renderer.render_text(cli_out, "HTML")
    model = cli_tui.MessageModel(cli_render.Palette(False), preview_lines=0)
    model.upsert(1, tui_lines)
    collapsed_rows = [row for row, _ in model.render_rows()]
    assert any("▸ [⚙️ 执行命令 / 读取文件 · 3 个操作] · 3 行" in row for row in collapsed_rows), collapsed_rows
    assert not any("uname -a" in row for row in collapsed_rows)
    assert model.toggle(1, 1)
    expanded_rows = [row for row, _ in model.render_rows()]
    assert any("uname -a" in row for row in expanded_rows)
    assert any("README.md" in row for row in expanded_rows)


def test_cli_tui_osc8_ansi_strip_and_compact_round_continuations():
    linked = cli_render.osc8_link("file:///tmp/demo.html", "demo.html")
    assert cli_tui._strip_ansi(linked) == "demo.html"

    screen = cli_tui.PtScreen(palette=cli_render.Palette(False), width=90)
    renderer = screen.renderer()
    ai_lines = renderer.render_message("执行中…", parse_mode=None, style="ai")
    round_lines = renderer.render_message("Agent 第 1 轮 · 2 个操作", parse_mode=None, style="system")
    assert round_lines == ["  └ Agent 第 1 轮 · 2 个操作"]

    screen.print_block(ai_lines, message_id=1)
    screen.print_block(round_lines, message_id=2)
    assert screen.model.messages[1].leading_blank is False
