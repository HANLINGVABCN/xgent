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
    assert any("▸ [• 执行命令 / 读取文件 · 3 个操作] · 3 行" in row for row in collapsed_rows), collapsed_rows
    assert not any("uname -a" in row for row in collapsed_rows)
    assert model.toggle(1, 1)
    expanded_rows = [row for row, _ in model.render_rows()]
    assert any("uname -a" in row for row in expanded_rows)
    assert any("README.md" in row for row in expanded_rows)

    # Colored TUI strips decorative icons & redundant line count and never emits VS16 (\ufe0f)
    color_renderer = cli_tui.TuiMessageRenderer(cli_render.Palette(True), width=90)
    color_model = cli_tui.MessageModel(cli_render.Palette(True), preview_lines=0)
    color_model.upsert(1, color_renderer.render_text(cli_out, "HTML"))
    color_rows = [cli_tui._strip_ansi(r) for r, _ in color_model.render_rows()]
    assert any("▸ 执行命令 / 读取文件 · 3 个操作" in r and "· 3 行" not in r for r in color_rows), color_rows
    assert all("\ufe0f" not in r for r in color_rows)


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


def test_cli_tui_multi_round_execution_collapses_to_single_trace_with_media_and_inner_toggle():
    from xgent_app.presentation import operation_html

    screen = cli_tui.PtScreen(palette=cli_render.Palette(True), width=90)
    r = screen.renderer()

    calls_r1 = [
        {"id": "c1", "name": "write_file", "arguments": {"path": "workspace/a.txt", "content": "hi"}},
        {"id": "c2", "name": "exec_command", "arguments": {"command": "ls -la"}},
    ]
    ops_r1 = [{"native_call_id": "c1", "state": "success"}, {"native_call_id": "c2", "state": "success"}]
    html_r1 = (
        native_rendering.cli_html("", calls_r1, lambda s: s, ops_r1)
        + "\n2026-12-22 18:07 ↑3,874 (未提供) ↓1,526 50s 30.5tok/s demo/model"
    )
    screen.print_block(r.render_message(html_r1, parse_mode="HTML", style="ai"), message_id=1)
    screen.print_block(r.render_message("✅ 已写入 · /tmp/a.txt", parse_mode=None, title="命令", style="cmd"), message_id=2)
    out1 = operation_html({"kind": "run", "success": True, "output": "line1\nline2\nline3", "output_path": "/tmp/out1.txt"})
    screen.print_block(r.render_message(out1, parse_mode="HTML", title="命令", style="cmd"), message_id=3)
    screen.print_block(r.render_message("Agent 第 1 轮 · 2 个操作", parse_mode=None, title="系统", style="system"), message_id=4)

    calls_r2 = [
        {"id": "c3", "name": "exec_command", "arguments": {"command": "echo done"}},
    ]
    ops_r2 = [{"native_call_id": "c3", "state": "success"}]
    html_r2 = (
        native_rendering.cli_html("", calls_r2, lambda s: s, ops_r2)
        + "\n2026-12-22 18:07 ↑6,253 (未提供) ↓408 10.3s 39.8tok/s cf-cpa.hanling.me/369gemini-3.8-flash"
    )
    screen.print_block(r.render_message(html_r2, parse_mode="HTML", style="ai"), message_id=5)
    screen.print_block(
        r.render_message("已生成媒体", parse_mode=None, style="ai") + r.render_text("📎 demo_image.png", None),
        message_id=6,
    )
    out2 = operation_html({"kind": "run", "success": True, "output": "done"})
    screen.print_block(r.render_message(out2, parse_mode="HTML", title="命令", style="cmd"), message_id=7)
    screen.print_block(r.render_message("Agent 第 2 轮 · 1 个操作", parse_mode=None, title="系统", style="system"), message_id=8)
    screen.print_block(r.render_message("全部完成了！", parse_mode=None, style="ai"), message_id=9)

    # Collapsed by default: ONE XGent header, ONE summary line, surfaced media, final reply without duplicate XGent
    collapsed = [cli_tui._strip_ansi(line) for line, _ in screen.model.render_rows()]
    joined = "\n".join(collapsed)
    assert "▸ 共执行 2 轮，3 个操作 · 约 60s" in joined, joined
    assert "📎 demo_image.png" in joined, joined
    assert "全部完成了！" in joined, joined
    assert collapsed.count("XGent") == 1, collapsed
    assert "命令输出" not in joined
    assert "已写入" not in joined
    assert "Agent 第 1 轮" not in joined
    assert "↑3,874" not in joined
    assert all("\ufe0f" not in line for line in collapsed)

    # Tab targets only expose the single collapsed series header, and F3 resolves latest output_path
    targets = screen.model.foldable_targets()
    assert targets == [(1, -1)], targets
    assert screen.model.message_of((1, -1)).output_path == "/tmp/out1.txt"

    # Toggle series open -> shows paired input+output rows per operation (WebUI style)
    assert screen.model.toggle(1, -1)
    assert screen.model.is_expanded((1, -1))
    expanded = [cli_tui._strip_ansi(line) for line, _ in screen.model.render_rows()]
    exp_joined = "\n".join(expanded)
    assert "▾ 共执行 2 轮，3 个操作 · 约 60s" in exp_joined, exp_joined
    assert "第 1 轮 · 2 个操作 · 约 50s" in exp_joined, exp_joined
    assert "第 2 轮 · 1 个操作 · 约 10s" in exp_joined, exp_joined
    assert "▸ 写入文件  workspace/a.txt · 已写入" in exp_joined, exp_joined
    assert "▸ 执行命令  ls -la · 3 行" in exp_joined, exp_joined
    assert "▸ 执行命令  echo done · 1 行" in exp_joined, exp_joined
    assert "命令输出 · 3 行" not in exp_joined  # paired into ls -la row, no longer detached
    assert "line1" not in exp_joined           # output stays collapsed until the paired op is toggled

    # Toggle individual paired operations -> reveals Input + Output together, F3 & copy bind to that op
    inner_targets = screen.model.foldable_targets()
    assert (1, -1) in inner_targets and (1, -2) in inner_targets and (1, -3) in inner_targets, inner_targets
    assert screen.model.message_of((1, -3)).output_path == "/tmp/out1.txt"
    assert screen.model.toggle(1, -2)
    assert screen.model.toggle(1, -3)
    deep_joined = "\n".join(cli_tui._strip_ansi(line) for line, _ in screen.model.render_rows())
    assert "▾ 写入文件  workspace/a.txt · 已写入" in deep_joined, deep_joined
    assert "✓ 已写入 · /tmp/a.txt" in deep_joined, deep_joined
    assert "▾ 执行命令  ls -la · 3 行" in deep_joined, deep_joined
    assert "输入" in deep_joined and "输出 · 3 行" in deep_joined, deep_joined
    assert "line1" in deep_joined and "line3" in deep_joined, deep_joined
    copied = screen.model.copy_text_for((1, -3)) or ""
    assert "ls -la" in copied and "line1" in copied and "line3" in copied, copied


def test_cli_tui_execution_series_never_hides_failures():
    from xgent_app.presentation import operation_html

    screen = cli_tui.PtScreen(palette=cli_render.Palette(True), width=90)
    r = screen.renderer()
    calls = [{"id": "c1", "name": "exec_command", "arguments": {"command": "false"}}]
    ops = [{"native_call_id": "c1", "state": "failed"}]
    screen.print_block(r.render_message(native_rendering.cli_html("", calls, lambda s: s, ops), parse_mode="HTML", style="ai"), message_id=1)
    fail_html = operation_html({"kind": "run", "success": False, "return_code": 1, "output": "boom"})
    screen.print_block(r.render_message(fail_html, parse_mode="HTML", title="命令", style="cmd"), message_id=2)

    visible = "\n".join(cli_tui._strip_ansi(line) for line, _ in screen.model.render_rows())
    assert "操作失败" in visible and "boom" in visible, visible


def test_cli_tui_live_execution_stays_collapsed_with_stop_buttons_status_and_spinner():
    from xgent_app.agent_status import build_agent_round_status
    from xgent_app.presentation import operation_html

    screen = cli_tui.PtScreen(palette=cli_render.Palette(True), width=92)
    r = screen.renderer()
    stop_buttons = [("⏹ 停止回答", "act_stop_generation:run1:ref1")]

    # Step 1: initial live streaming placeholder with stop button
    screen.print_block(r.render_message("流式输出中…", stop_buttons, parse_mode=None, style="ai"), message_id=1)
    step1 = "\n".join(cli_tui._strip_ansi(ln) for ln, _ in screen.model.render_rows())
    assert "XGent" in step1 and "⠋ 流式输出中…" in step1, step1
    assert "⌃C" not in step1 and "中断回答" not in step1

    # Step 2: Round 1 edits into running tool calls + live round-running status (both with stop button!)
    calls_r1 = [
        {"id": "c1", "name": "exec_command", "arguments": {"command": "ls -la workspace"}},
        {"id": "c2", "name": "read_file", "arguments": {"path": "README.md"}},
    ]
    ops_r1_running = [
        {"native_call_id": "c1", "state": "running"},
        {"native_call_id": "c2", "state": "pending"},
    ]
    screen.update_block(
        r.render_message(native_rendering.cli_html("", calls_r1, lambda s: s, ops_r1_running), stop_buttons, parse_mode="HTML", style="ai"),
        message_id=1,
    )
    screen.print_block(
        r.render_message(build_agent_round_status(1, "running", operation_count=2), stop_buttons, parse_mode=None, title="系统", style="system"),
        message_id=2,
    )
    step2_lines = [cli_tui._strip_ansi(ln) for ln, _ in screen.model.render_rows()]
    step2 = "\n".join(step2_lines)
    assert "⠋ 正在执行 · 第 1 轮，2 个操作 · 执行命令 / 读取文件" in step2, step2
    assert "└ 执行命令 · ls -la workspace" in step2, step2
    assert step2_lines.count("XGent") == 1
    assert "系统" not in step2 and "⌃C" not in step2

    # Step 3: Round 1 outputs return + waiting_ai status + Round 2 live thinking placeholder
    ops_r1_done = [{"native_call_id": "c1", "state": "success"}, {"native_call_id": "c2", "state": "success"}]
    screen.update_block(
        r.render_message(
            native_rendering.cli_html("", calls_r1, lambda s: s, ops_r1_done)
            + "\n2026-12-22 20:00 ↑3,000 ↓200 4.2s 45tok/s demo/model",
            parse_mode="HTML",
            style="ai",
        ),
        message_id=1,
    )
    screen.print_block(
        r.render_message(operation_html({"kind": "run", "success": True, "output": "a\nb\nc"}), parse_mode="HTML", title="命令", style="cmd"),
        message_id=3,
    )
    screen.update_block(
        r.render_message(build_agent_round_status(1, "waiting_ai", operation_count=2), stop_buttons, parse_mode=None, title="系统", style="system"),
        message_id=2,
    )
    screen.print_block(r.render_message("流式输出中…", stop_buttons, parse_mode=None, style="ai"), message_id=4)
    step3_lines = [cli_tui._strip_ansi(ln) for ln, _ in screen.model.render_rows()]
    step3 = "\n".join(step3_lines)
    assert "⠋ 正在执行 · 第 1 轮，2 个操作 · 思考中…" in step3, step3
    assert step3_lines.count("XGent") == 1, step3_lines
    assert "命令输出" not in step3 and "系统" not in step3

    # Step 4: Round 2 finishes as final prose -> calm completed summary + final answer, single XGent
    screen.update_block(
        r.render_message(build_agent_round_status(1, "completed", operation_count=2), parse_mode=None, title="系统", style="system"),
        message_id=2,
    )
    screen.update_block(r.render_message("检查完毕，一切正常。", parse_mode=None, style="ai"), message_id=4)
    final_lines = [cli_tui._strip_ansi(ln) for ln, _ in screen.model.render_rows()]
    final = "\n".join(final_lines)
    assert "▸ 共执行 1 轮，2 个操作 · 执行命令 / 读取文件 · 4.2s" in final, final
    assert "检查完毕，一切正常。" in final
    assert final_lines.count("XGent") == 1, final_lines
    assert "⠋" not in final

    # Title spinner animates across frames
    f0 = "".join(t for _, t in cli_tui.title_fragments("对话", "model", 60, busy=True, spinner_idx=0))
    f1 = "".join(t for _, t in cli_tui.title_fragments("对话", "model", 60, busy=True, spinner_idx=1))
    assert f0 != f1 and "⠋" in f0 and "⠙" in f1


def test_cli_tui_intermediate_prose_visuals_math_and_compact_media_dedup(tmp_path):
    import asyncio
    from xgent_app import cli_bridge, telegram_markdown
    from xgent_app.presentation import operation_html

    cli_bridge.clear_cli_visuals()
    screen = cli_tui.PtScreen(palette=cli_render.Palette(True), width=96)
    r = screen.renderer()
    bot = cli_bridge.CliBot(chat_id=1, screen=screen)

    # Round 1: intermediate prose + inline/block math + matrix + xgent-html + 2 tool calls
    round1_md = (
        "第 1 轮先测试公式与页面：设 $V_{\\text{dog}}$ 满足 $\\eta_{\\text{poop}} = \\frac{m_{\\text{大便}}}{m_{\\text{狗粮}}} \\times 100\\%$。\n\n"
        "$$\n\\begin{bmatrix}\nx_{\\text{狗}} \\\\\ny_{\\text{大便}}\n\\end{bmatrix}\n=\n\\begin{pmatrix}\n\\cos\\theta & -\\sin\\theta \\\\\n\\sin\\theta & \\cos\\theta\n\\end{pmatrix}\n$$\n\n"
        "```xgent-html 仪表盘\n<div>ok</div>\n```\n"
    )
    calls_r1 = [
        {"id": "c1", "name": "exec_command", "arguments": {"command": "echo r1"}},
        {"id": "c2", "name": "read_file", "arguments": {"path": "a.txt"}},
    ]
    ops_r1 = [{"native_call_id": "c1", "state": "success"}, {"native_call_id": "c2", "state": "success"}]
    html_r1 = (
        native_rendering.cli_html(round1_md, calls_r1, telegram_markdown.markdown_to_telegram_html, ops_r1)
        + "\n2026-12-22 20:05 ↑3,920 ↓400 5.4s 74tok/s demo/model"
    )
    screen.print_block(r.render_message(html_r1, parse_mode="HTML", style="ai"), message_id=101)

    # Visual preview photo + companion page.html doc on TUI deduplicate to ONE compact 📎 line
    png = tmp_path / "preview.png"
    html_doc = tmp_path / "page.html"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    html_doc.write_text("<div>ok</div>", encoding="utf-8")

    async def send_visuals():
        with open(png, "rb") as pf:
            await bot.send_photo(chat_id=1, photo=pf, caption="<b>仪表盘</b> · HTML 预览 · 13 字符", parse_mode="HTML")
        with open(html_doc, "rb") as hf:
            await bot.send_document(chat_id=1, document=hf, filename="page.html", caption="完整源码：仪表盘（13 字符）")

    asyncio.run(send_visuals())
    screen.print_block(
        r.render_message(operation_html({"kind": "run", "success": True, "output": "r1_out"}), parse_mode="HTML", title="命令", style="cmd"),
        message_id=110,
    )
    screen.print_block(r.render_message("Agent 第 1 轮 · 2 个操作", parse_mode=None, title="系统", style="system"), message_id=111)

    # Final reply with nested list (verifying no __。 / NBSP bug) and currency preservation
    final_html = telegram_markdown.markdown_to_telegram_html(
        "最终总结（价格 $5 到 $10 不变，行内代码 `$x^2$` 不变）：\n\n"
        "- 第一项\n"
        "  - 子项一\n"
        "  - 子项二\n"
    ) + "\n2026-12-22 20:06 ↑4,100 ↓120 2.1s 55tok/s demo/model"
    screen.print_block(r.render_message(final_html, parse_mode="HTML", style="ai"), message_id=112)

    rows = [cli_tui._strip_ansi(ln) for ln, _ in screen.model.render_rows()]
    joined = "\n".join(rows)
    assert rows.count("XGent") == 1, rows
    # Intermediate prose + visual badge + math stayed visible; tools collapsed cleanly right below prose
    assert "第 1 轮先测试公式与页面" in joined, joined
    assert "[HTML] 仪表盘" in joined, joined
    assert "V_dog" in joined and "η_poop" in joined and "× 100%" in joined, joined
    assert "⎡" in joined and "cosθ" in joined and "\\begin{bmatrix}" not in joined, joined
    assert "▸ 已执行 2 个操作 · 执行命令 / 读取文件 · 5.4s" in joined, joined
    assert joined.count("📎 [HTML] 仪表盘") == 1, joined
    assert "图片已生成" not in joined and "文件：page.html" not in joined
    assert "↑3,920" not in joined  # intermediate usage hidden
    assert "↑4,100" in joined      # final usage preserved
    assert "r1_out" not in joined  # tool output collapsed inside turn_step
    # Currency, inline code, NBSP and nested bullets clean
    assert "$5 到 $10" in joined and "$x^2$" in joined, joined
    assert "\u00a0" not in joined and "\ufe0f" not in joined and "◦" not in joined, joined
    assert "· 子项一" in joined, joined

    # Toggle the turn_step open -> shows paired rows; toggle op 0 reveals input + output together
    assert screen.model.toggle(101, -1)
    expanded = "\n".join(cli_tui._strip_ansi(ln) for ln, _ in screen.model.render_rows())
    assert "▾ 已执行 2 个操作 · 执行命令 / 读取文件 · 5.4s" in expanded, expanded
    assert "▸ 执行命令  echo r1 · 1 行" in expanded, expanded
    assert "▸ 读取文件  a.txt" in expanded, expanded
    assert screen.model.toggle(101, -2)
    deep = "\n".join(cli_tui._strip_ansi(ln) for ln, _ in screen.model.render_rows())
    assert "▾ 执行命令  echo r1 · 1 行" in deep and "r1_out" in deep, deep
