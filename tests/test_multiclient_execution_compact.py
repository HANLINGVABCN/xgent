"""Tests for CLI / TUI compact multi-round execution presentation."""
from xgent_app import cli_render, cli_tui, native_rendering


def test_parallel_tool_calls_merge_into_single_compact_block_for_cli_and_tui():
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
