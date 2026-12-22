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


def test_native_rich_calls_folds_html_svg_and_mermaid_without_raw_source_dump():
    from xgent_app import native_rendering

    raw = (
        "第 1 轮先画一个页面和图标，顺便跑个命令：\n\n"
        "```xgent-html 看板\n"
        "<html><body><button onclick=\"secret_html_payload()\">点我</button></body></html>\n"
        "```\n\n"
        "```xgent-svg 图标\n"
        "<svg viewBox=\"0 0 100 100\"><circle cx=\"50\" cy=\"50\" r=\"42\" data-secret=\"svg_body\"/></svg>\n"
        "```\n\n"
        "```mermaid\n"
        "flowchart LR\n"
        "  A[开始] --> B[完成]\n"
        "```\n"
    )
    calls = [{"id": "c1", "name": "exec_command", "arguments": {"command": "echo hi"}}]
    rich_chunks, fallback_chunks = native_rendering.rich_calls(raw, calls)
    rich_joined = "\n".join(rich_chunks)
    fallback_joined = "\n".join(fallback_chunks)

    for output in (rich_joined, fallback_joined):
        assert "HTML 交互页面" in output and "看板" in output, output
        assert "SVG 矢量图" in output and "图标" in output, output
        assert "secret_html_payload" not in output, output
        assert "svg_body" not in output, output
        assert "run-x" in output, output
    assert "📊 <b>流程图</b>" in rich_joined


def test_intermediate_round_visuals_deliver_in_round_before_tools_and_never_duplicate(tmp_path):
    from tests.test_thinking_params import run_in_app

    probe = f"""
import asyncio, base64, json
from unittest.mock import patch
from tests.native_tool_probe import NativeHarness
from tests.telegram_rich_probe import RichCapture
from xgent_app.conversations import bind_conversation
from xgent_app.interaction import interaction
from xgent_app.presentation import metadata_dict
from xgent_app.web_bridge import MirrorBot

SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)

async def main():
    async with NativeHarness(bot, {str(tmp_path)!r}, 'openai', 'foreground') as h:
        native = RichCapture()
        bridge = MirrorBot(h.outbox, 1, native)
        h.context.bot = bridge
        events = []

        orig_send = native.send_message
        orig_edit = native.edit_message_text
        orig_post = native._post

        async def wrapped_send(chat_id, text, **kwargs):
            events.append(('msg', str(text)))
            return await orig_send(chat_id, text, **kwargs)

        async def wrapped_edit(text, chat_id=None, message_id=None, **kwargs):
            events.append(('edit', str(text)))
            return await orig_edit(text, chat_id=chat_id, message_id=message_id, **kwargs)

        async def wrapped_post(method, data=None, **kwargs):
            payload = data or {{}}
            rm = payload.get('reply_markup')
            btns = [
                btn
                for row in (rm if isinstance(rm, dict) else (rm.to_dict() if rm else {{}})).get('inline_keyboard', [])
                for btn in row
            ]
            body = str((payload.get('rich_message') or {{}}).get('html') or payload.get('text') or '')
            if body:
                kind = 'collage' if '<tg-collage>' in body else str(method)
                events.append((kind, body, btns))
            return await orig_post(method, data=data, **kwargs)

        async def wrapped_photo(chat_id, photo, caption=None, **kwargs):
            rm = kwargs.get('reply_markup')
            btns = [
                btn
                for row in (rm.to_dict() if rm else {{}}).get('inline_keyboard', [])
                for btn in row
            ]
            events.append(('photo', str(caption or ''), btns))
            message = native.message(caption or '', chat_id)
            native.save(message.message_id, caption or '', reply_markup=rm)
            return message

        docs = []

        async def wrapped_doc(chat_id, document, filename=None, caption=None, **kwargs):
            docs.append({{'filename': filename, 'caption': str(caption or '')}})
            events.append(('doc', str(filename or '')))
            message = native.message(caption or '', chat_id)
            native.save(message.message_id, caption or '', reply_markup=kwargs.get('reply_markup'))
            return message

        native.send_message = wrapped_send
        native.edit_message_text = wrapped_edit
        native._post = wrapped_post
        native.send_photo = wrapped_photo
        native.send_document = wrapped_doc

        round1_text = (
            "第 1 轮先画 HTML 和 Mermaid，再执行命令。\\n"
            "```xgent-html 第1轮页面\\n"
            "<html><body><h1 data-raw-secret='html1'>Hello</h1></body></html>\\n"
            "```\\n"
            "```mermaid\\n"
            "flowchart LR\\n  A --> B\\n"
            "```\\n"
        )
        round2_text = (
            "第 2 轮总结并画 SVG。\\n"
            "```xgent-svg 第2轮矢量\\n"
            "<svg viewBox='0 0 80 80'><rect width='80' height='80' data-raw-secret='svg2'/></svg>\\n"
            "```\\n"
        )
        h.responses = [
            ([{{'id': 'call_1', 'name': 'exec_command', 'arguments': {{'command': 'echo round1_cmd_done'}}}}], round1_text),
            ([], round2_text),
        ]
        bot.UserDataManager.set('agent_mode', True)
        bot.UserDataManager.set('agent_call_mode', 'toolcall')
        bot.UserDataManager.set('web_enabled', True)
        bot.UserDataManager.set('_web_has_password', True)
        bot.UserDataManager.set('web_public_url', 'https://xgent.example/')

        async def fake_visual_preview(spec, **kwargs):
            return SAMPLE_PNG

        async def fake_mermaid_preview(code, **kwargs):
            return SAMPLE_PNG

        with (
            interaction('web'),
            patch.object(bot, '_web_real_bot', native),
            patch.object(bot, 'get_web_outbox', return_value=h.outbox),
            patch('xgent_app.visual_preview.render_visual_preview', fake_visual_preview),
            patch('xgent_app.visual_preview.render_mermaid_preview', fake_mermaid_preview),
        ):
            with bind_conversation(await bot.get_conversations().resolve()):
                await h.turn('测试多轮视觉即时投递')
                assert await bridge.flush_telegram(5)

        rows = await h.db.get_display_history(100)
        ai_rows = [r for r in rows if r['msg_type'] == 'ai_reply']
        meta1 = metadata_dict(ai_rows[0]['metadata'])
        meta2 = metadata_dict(ai_rows[1]['metadata'])
        all_texts = [m['text'] for m in native.messages.values()]
        photos = [(item[1], item[2]) for item in events if item[0] == 'photo']
        collages = [(item[1], item[2]) for item in events if item[0] == 'collage']

        idx_round1_collage = next(i for i, ev in enumerate(events) if ev[0] == 'collage' and '第1轮页面' in ev[1] and 'Mermaid' in ev[1])
        idx_tool_out = next(i for i, ev in enumerate(events) if ev[0] not in ('photo', 'collage', 'doc') and 'run-x · 输出' in ev[1])
        idx_round2 = next(i for i, ev in enumerate(events) if ev[0] not in ('photo', 'collage', 'doc') and '第 2 轮总结' in ev[1])
        idx_svg2 = next(i for i, ev in enumerate(events) if ev[0] == 'photo' and '第2轮矢量' in ev[1])

        collage_btns = collages[0][1]
        svg2_btns = next(btns for cap, btns in photos if '第2轮矢量' in cap)

        await bridge._tg_channel().aclose()
        print(json.dumps({{
            'collage_count': len(collages),
            'collage_figure_count': collages[0][0].count('<figure>'),
            'single_photo_count': len(photos),
            'doc_filenames': [d['filename'] for d in docs],
            'round1_collage_before_tool': idx_round1_collage < idx_tool_out,
            'tool_before_round2': idx_tool_out < idx_round2,
            'round2_before_svg2': idx_round2 < idx_svg2,
            'collage_has_html_btn': any('打开交互预览' in b.get('text', '') and '/visual?' in (b.get('web_app') or {{}}).get('url', '') for b in collage_btns),
            'collage_has_mmd_btn': any('打开交互图表' in b.get('text', '') and 'kind=mermaid' in (b.get('web_app') or {{}}).get('url', '') for b in collage_btns),
            'svg2_has_webapp_btn': any('打开高清预览' in b.get('text', '') and '/visual?' in (b.get('web_app') or {{}}).get('url', '') for b in svg2_btns),
            'no_raw_html_source': not any('data-raw-secret' in t for t in all_texts),
            'has_html_summary': any('第1轮页面' in t and 'HTML 交互页面' in t for t in all_texts),
            'has_svg_summary': any('第2轮矢量' in t and 'SVG 矢量图' in t for t in all_texts),
            'meta1_has_pages_and_calls': bool(meta1.get('rendered_pages')) and bool(meta1.get('native_calls')),
            'meta2_has_pages': bool(meta2.get('rendered_pages')),
        }}))

asyncio.run(main())
"""
    result = run_in_app(probe)
    assert result == {
        "collage_count": 1,
        "collage_figure_count": 2,
        "single_photo_count": 1,
        "doc_filenames": ["page.html", "page.svg"],
        "round1_collage_before_tool": True,
        "tool_before_round2": True,
        "round2_before_svg2": True,
        "collage_has_html_btn": True,
        "collage_has_mmd_btn": True,
        "svg2_has_webapp_btn": True,
        "no_raw_html_source": True,
        "has_html_summary": True,
        "has_svg_summary": True,
        "meta1_has_pages_and_calls": True,
        "meta2_has_pages": True,
    }, result


def test_telegram_bound_vs_unbound_delivery_parity_and_mermaid_fallback(tmp_path):
    from tests.test_thinking_params import run_in_app

    probe = f"""
import asyncio, base64, json
from unittest.mock import patch
from telegram.error import BadRequest
from tests.native_tool_probe import NativeHarness
from tests.telegram_rich_probe import RichCapture
from xgent_app.conversations import bind_conversation
from xgent_app.interaction import interaction
from xgent_app.web_bridge import MirrorBot

SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)

async def run_case(root, public_url, preview_ok, rich_supported=True):
    async with NativeHarness(bot, root, 'openai', 'foreground') as h:
        native = RichCapture()
        bridge = MirrorBot(h.outbox, 1, native)
        h.context.bot = bridge
        photos = []
        media_groups = []
        docs = []

        orig_post = native._post

        async def wrapped_post(method, data=None, **kwargs):
            if not rich_supported and method in ('sendRichMessage', 'sendRichMessageDraft'):
                raise BadRequest('unsupported rich message')
            return await orig_post(method, data=data, **kwargs)

        async def wrapped_photo(chat_id, photo, caption=None, **kwargs):
            rm = kwargs.get('reply_markup')
            btns = [b for r in (rm.to_dict() if rm else {{}}).get('inline_keyboard', []) for b in r]
            photos.append({{'caption': str(caption or ''), 'btns': btns}})
            m = native.message(caption or '', chat_id)
            native.save(m.message_id, caption or '', reply_markup=rm)
            return m

        async def wrapped_media_group(chat_id, media, **kwargs):
            media_groups.append(len(media))
            out = []
            for item in media:
                m = native.message(getattr(item, 'caption', '') or '', chat_id)
                native.save(m.message_id, getattr(item, 'caption', '') or '')
                out.append(m)
            return out

        async def wrapped_doc(chat_id, document, filename=None, caption=None, **kwargs):
            raw = document.read() if hasattr(document, 'read') else b''
            docs.append({{'filename': filename, 'size': len(raw)}})
            m = native.message(caption or '', chat_id)
            native.save(m.message_id, caption or '', reply_markup=kwargs.get('reply_markup'))
            return m

        native._post = wrapped_post
        native.send_photo = wrapped_photo
        native.send_media_group = wrapped_media_group
        native.send_document = wrapped_doc

        raw = (
            "同时输出 HTML、SVG 和 Mermaid。\\n"
            "```xgent-html 测试页\\n<div>hello</div>\\n```\\n"
            "```xgent-svg 测试图\\n<svg viewBox='0 0 20 20'><circle cx='10' cy='10' r='8'/></svg>\\n```\\n"
            "```mermaid\\nflowchart LR\\n  A[输入] --> B[输出]\\n```\\n"
        )
        h.responses = [([], raw)]
        bot.UserDataManager.set('agent_mode', False)
        bot.UserDataManager.set('web_enabled', True)
        bot.UserDataManager.set('_web_has_password', True)
        bot.UserDataManager.set('web_public_url', public_url)

        async def fake_visual_preview(spec, **kwargs):
            return SAMPLE_PNG if preview_ok else None

        async def fake_mermaid_preview(code, **kwargs):
            return SAMPLE_PNG if preview_ok else None

        with (
            interaction('web'),
            patch.object(bot, '_web_real_bot', native),
            patch.object(bot, 'get_web_outbox', return_value=h.outbox),
            patch('xgent_app.visual_preview.render_visual_preview', fake_visual_preview),
            patch('xgent_app.visual_preview.render_mermaid_preview', fake_mermaid_preview),
        ):
            with bind_conversation(await bot.get_conversations().resolve()):
                await h.turn('测一致投递')
                assert await bridge.flush_telegram(5)

        collages = [m['text'] for m in native.messages.values() if '<tg-collage>' in m['text']]
        all_buttons = [
            b
            for m in native.messages.values()
            for r in (m['reply_markup'].to_dict() if m.get('reply_markup') else {{}}).get('inline_keyboard', [])
            for b in r
        ]
        await bridge._tg_channel().aclose()
        return {{
            'single_photo_count': len(photos),
            'collage_count': len(collages),
            'collage_figures': collages[0].count('<figure>') if collages else 0,
            'media_groups': media_groups,
            'doc_names': [d['filename'] for d in docs],
            'webapp_urls': [b['web_app']['url'] for b in all_buttons if b.get('web_app')],
            'button_texts': [b['text'] for b in all_buttons if b.get('web_app')],
        }}

async def main():
    unbound = await run_case({str(tmp_path / 'unbound')!r}, '', True, True)
    bound = await run_case({str(tmp_path / 'bound')!r}, 'https://xgent.example/', True, True)
    bound_album = await run_case({str(tmp_path / 'bound_album')!r}, 'https://xgent.example/', True, False)
    bound_fallback = await run_case({str(tmp_path / 'fallback')!r}, 'https://xgent.example/', False, True)
    print(json.dumps({{
        'unbound': unbound,
        'bound': bound,
        'bound_album': bound_album,
        'bound_fallback': bound_fallback,
    }}))

asyncio.run(main())
"""
    data = run_in_app(probe)
    # 3 visuals in one round merge into 1 collage (3 figures), identical bound vs unbound; bound adds 3 WebApp buttons.
    assert data["unbound"]["single_photo_count"] == 0
    assert data["unbound"]["collage_count"] == 1 and data["unbound"]["collage_figures"] == 3
    assert data["bound"]["single_photo_count"] == 0
    assert data["bound"]["collage_count"] == 1 and data["bound"]["collage_figures"] == 3
    assert data["unbound"]["doc_names"] == ["page.html", "page.svg"]
    assert data["bound"]["doc_names"] == ["page.html", "page.svg"]
    assert data["unbound"]["webapp_urls"] == []
    assert len(data["bound"]["webapp_urls"]) == 3
    assert any("kind=mermaid" in u for u in data["bound"]["webapp_urls"])
    assert any("打开交互预览" in t for t in data["bound"]["button_texts"])
    assert any("打开高清预览" in t for t in data["bound"]["button_texts"])
    assert any("打开交互图表" in t for t in data["bound"]["button_texts"])
    # Standard Telegram fallback (no sendRichMessage): merges into 1 send_media_group of 3 photos + attaches 3 WebApp buttons.
    assert data["bound_album"]["collage_count"] == 0
    assert data["bound_album"]["media_groups"] == [3]
    assert data["bound_album"]["doc_names"] == ["page.html", "page.svg"]
    assert len(data["bound_album"]["webapp_urls"]) == 3
    assert any("kind=mermaid" in u for u in data["bound_album"]["webapp_urls"])
    # Preview failure fallback: still sends HTML/SVG docs and falls back all 3 WebApp buttons onto the reply message.
    assert data["bound_fallback"]["single_photo_count"] == 0
    assert data["bound_fallback"]["collage_count"] == 0
    assert data["bound_fallback"]["doc_names"] == ["page.html", "page.svg"]
    assert len(data["bound_fallback"]["webapp_urls"]) == 3
    assert any("kind=mermaid" in u for u in data["bound_fallback"]["webapp_urls"])
