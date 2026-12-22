"""Unit tests for Telegram Mermaid preview/fold and CLI visual anti-spam folding + /open registry."""
import ast
import asyncio
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from xgent_app import cli_bridge, cli_render, telegram_markdown, telegram_rich, visual_pages, visual_preview


def test_mermaid_scan_and_telegram_expandable_fold():
    sample = (
        "先看状态图：\n\n"
        "```mermaid\n"
        "stateDiagram-v2\n"
        "  [*] --> 待机\n"
        "  待机 --> 运行: 触发\n"
        "```\n"
    )
    diagrams = visual_pages.scan_mermaid_diagrams(sample)
    assert len(diagrams) == 1
    assert diagrams[0]["title"] == "状态图"
    assert "stateDiagram-v2" in diagrams[0]["code"]

    tg_html = telegram_markdown.markdown_to_telegram_html(sample)
    assert "<blockquote expandable>" in tg_html
    assert "📊 <b>状态图</b>" in tg_html

    rich_parts = telegram_rich.render_rich(sample)
    rich_html = "\n".join(getattr(p, "html", str(p)) for p in rich_parts)
    assert "<blockquote expandable>" in rich_html
    assert "📊 <b>状态图</b>" in rich_html


def test_mermaid_preview_respects_disable_env_and_viewer_html(monkeypatch):
    monkeypatch.setenv("XGENT_VISUAL_PREVIEW", "0")
    out = asyncio.run(visual_preview.render_mermaid_preview("graph LR\n  A --> B"))
    assert out is None

    viewer = visual_preview.build_mermaid_viewer_html(
        "graph LR\n  A[测试] --> B[结果]",
        title="流程图",
        mermaid_script_uri="file:///tmp/mermaid.min.js",
    )
    assert "流程图" in viewer
    assert "mermaid.min.js" in viewer
    assert "graph LR" in viewer


def test_tall_png_padding_preserves_full_height_within_telegram_aspect():
    # Very tall vertical diagram (180 x 1400): padding left/right keeps height visible without cropping
    img = Image.new("RGB", (180, 1400), (248, 250, 252))
    for y in range(20, 1380, 40):
        for x in range(40, 140):
            img.putpixel((x, y), (30, 41, 59))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    trimmed = visual_preview._trim_solid_margin(buf.getvalue())
    norm = visual_preview._normalize_preview_png(trimmed)
    with Image.open(io.BytesIO(norm)) as out:
        w, h = out.size
        assert max(w, h) <= visual_preview.MAX_PHOTO_SIDE
        assert w + h <= visual_preview.MAX_PHOTO_SUM
        assert h / w <= visual_preview.MAX_ASPECT_RATIO + 0.02


def test_cli_anti_spam_folding_and_osc8_width():
    link = cli_render.osc8_link("https://example.com/demo", "点击查看")
    assert "\x1b]8;;https://example.com/demo\x1b\\" in link
    assert cli_render.display_width(link) == cli_render.display_width("点击查看")

    renderer = cli_render.MessageRenderer(width=90)
    tg_html = telegram_markdown.markdown_to_telegram_html(
        "结果如下：\n\n"
        "```mermaid\n"
        "sequenceDiagram\n"
        "  A->>B: ping\n"
        "  B-->>A: pong\n"
        "```\n"
    )
    lines = renderer.render_text(tg_html, "HTML")
    joined = "\n".join(cli_render._ANSI_RE.sub("", line) for line in lines)
    assert "/open" in joined
    assert "sequenceDiagram" not in joined
    assert len(lines) <= 8

    # Raw <pre><code class="language-mermaid"> fallback also folds
    raw_lines = renderer.render_text(
        '<pre><code class="language-mermaid">graph TD\n  A-->B\n  B-->C\n  C-->D\n</code></pre>',
        "HTML",
    )
    raw_joined = "\n".join(cli_render._ANSI_RE.sub("", line) for line in raw_lines)
    assert "/open" in raw_joined
    assert "A-->B" not in raw_joined


def test_cli_visual_registry_deduplicates_photo_and_document(tmp_path):
    cli_bridge.clear_cli_visuals()
    png = tmp_path / "preview.png"
    html_file = tmp_path / "page.html"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    html_file.write_text("<h1>指标 &amp; 看板</h1>", encoding="utf-8")

    out_buf = []
    screen = cli_render.TerminalScreen(
        stream=SimpleNamespace(write=out_buf.append, flush=lambda: None, isatty=lambda: False),
        width=90,
    )
    bot = cli_bridge.CliBot(chat_id=123, screen=screen)

    async def exercise():
        with open(png, "rb") as pf:
            await bot.send_photo(
                chat_id=123,
                photo=pf,
                caption="<b>指标 &amp; 看板</b> · HTML 预览 · 1,234 字符",
                parse_mode="HTML",
            )
        with open(html_file, "rb") as hf:
            await bot.send_document(
                chat_id=123,
                document=hf,
                filename="page.html",
                caption="完整源码：指标 & 看板（1,234 字符）",
            )

    asyncio.run(exercise())
    visuals = cli_bridge.list_cli_visuals()
    assert len(visuals) == 1
    assert visuals[0]["title"] == "指标 & 看板"
    assert visuals[0]["kind"] == "html"
    assert visuals[0]["preview_path"] == str(png)
    assert visuals[0]["source_path"] == str(html_file)
    assert cli_bridge.get_cli_visual(1) is not None


def test_cli_open_helper_handles_empty_target_safely():
    cli_path = Path(__file__).resolve().parent.parent / "xgent_cli.py"
    src = cli_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(cli_path))
    fn_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_open_in_browser_or_viewer"
    )
    ns = {"os": os, "Path": Path}
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), str(cli_path), "exec"), ns)
    ok, msg = ns["_open_in_browser_or_viewer"]("   ")
    assert ok is False
    assert "空" in msg
    assert '"open": _cmd_open' in src or "'open': _cmd_open" in src
