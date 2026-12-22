"""Pages are reply formatting, not tool execution or extra model requests."""
import asyncio
import hashlib
import html
import json
from unittest.mock import AsyncMock

import pytest

from tests.test_thinking_params import run_in_app
from xgent_app.visual_pages import (
    VisualPageError,
    read_visual,
    scan_pages,
    telegram_page_block,
    telegram_page_summary,
    telegram_source,
    webapp_url,
)
from xgent_app.tool_calls import definitions
from xgent_app.protocols import ProtocolParser

SOURCE = '<html><button onclick="this.textContent=\'已点击\'">点击</button></html>\n'
RAW = '正文之前。\n```xgent-html 页面标题\n' + SOURCE + '```\n正文之后。'


def test_special_fence_is_data_and_original_tools_are_unchanged():
    parts = scan_pages(RAW)
    assert [part['kind'] for part in parts] == ['text', 'page', 'text']
    assert parts[1]['source'] == SOURCE and parts[1]['title'] == '页面标题'
    assert not ProtocolParser.extract_protocol_blocks(RAW)
    for provider in ('openai', 'claude', 'gemini'):
        assert 'render_visual' not in json.dumps(definitions(provider))
    nested = '```run-x\n<<BEGIN_example_1234\necho should-not-execute\n<<END_example_1234\n```\n'
    page = '````xgent-html\n' + nested + '````\n'
    assert not ProtocolParser.extract_protocol_blocks(page)
    assert not ProtocolParser.has_unclosed_block(page)
    assert not ProtocolParser.extract_protocol_blocks('`````text\n' + page + '`````\n')
    assert not ProtocolParser.extract_protocol_blocks('````xgent-html\n' + (' ' * 262145) + '\n' + nested + '````\n')


def test_examples_incomplete_and_multiple_pages_keep_structural_order():
    assert all(part['kind'] == 'text' for part in scan_pages('````text\n' + RAW + '````\n'))
    assert scan_pages('```xgent-html\npartial', generating=True)[0]['kind'] == 'pending'
    assert scan_pages('```xgent-html\npartial')[0]['kind'] == 'text'
    assert [part['index'] for part in scan_pages(RAW + RAW) if part['kind'] == 'page'] == [0, 1]


def test_streaming_pages_carry_independent_sources_without_waiting_for_reply_end():
    from xgent_app.web_display import build_web_display
    svg = '<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="20"/></svg>\n'
    raw = '```xgent-svg 第一幅\n' + svg + '```\n```xgent-html 第二幅\n<style>h1{color:red}</style><h1>正在写'
    pieces = [s for s in build_web_display(raw, hide_unclosed=True)['segments'] if 'visual_index' in s]
    assert [s['visual_pending'] for s in pieces] == [False, True]
    assert pieces[0]['visual_source'] == svg and pieces[0]['visual_format'] == 'svg'
    assert '<h1>正在写' in pieces[1]['visual_source']
    assert not ProtocolParser.extract_protocol_blocks(raw)


def test_telegram_complete_fold_and_explicit_long_excerpt():
    part = scan_pages(RAW)[1]
    short, truncated = telegram_source(part)
    assert not truncated and html.escape(SOURCE) in short and '<blockquote expandable>' in short
    long = '\n'.join('代码😀 & 原文' for _ in range(1000))
    body, truncated = telegram_source({'format': 'html', 'source': long})
    assert truncated and '源码节选 · 完整源码见附件' in body and '已折叠' not in body
    lines = '\n'.join('line' + str(i) for i in range(120))
    complete, truncated = telegram_source({'format': 'html', 'source': lines})
    assert not truncated and 'line119' in ProtocolParser.to_telegram_html(complete)


def test_telegram_compact_summary_vs_fallback_source():
    part = scan_pages(RAW)[1]
    expected_chars = f'{len(SOURCE.strip()):,} 字符'
    unified = telegram_page_block(part)
    assert '🧩' in unified and 'HTML 交互页面' in unified and '页面标题' in unified
    assert expected_chars in unified and '生成中' not in unified and '<button' not in unified
    fallback = telegram_page_block(part, compact=False)
    assert '<blockquote expandable>' in fallback and html.escape(SOURCE) in fallback
    svg_pending = telegram_page_summary({'format': 'svg', 'title': '矢量图<test>', 'source': '<svg><rect/></svg>'}, pending=True)
    assert '🎨' in svg_pending and 'SVG 矢量图' in svg_pending and '&lt;test&gt;' in svg_pending
    assert '18 字符 · 生成中…' in svg_pending
    svg_done = telegram_page_summary({'format': 'svg', 'title': '矢量图<test>', 'source': '<svg><rect/></svg>'}, pending=False)
    assert svg_pending.replace(' · 生成中…', '') == svg_done


def test_legacy_chunks_and_background_stream_stay_in_single_message_with_char_count():
    from unittest.mock import patch
    from tests.telegram_rich_probe import RichCapture
    from tests.test_telegram_native import operation
    from xgent_app.stop_targets import begin_phase, end_phase
    from xgent_app.telegram_native import OP_NATIVE_CONTROL, OP_NATIVE_DRAFT, OP_NATIVE_RENDER
    from xgent_app.telegram_rich import legacy_chunks, render_rich
    from xgent_app.web_bridge import deliver_op_to_bot

    long_svg = '<svg viewBox="0 0 200 200">' + ('<circle cx="50" cy="50" r="10"/>' * 160) + '</svg>'
    partial = '前文问候。\n```xgent-svg 白猫简笔画\n' + long_svg[:1200]
    complete = '前文问候。\n```xgent-svg 白猫简笔画\n' + long_svg + '\n```\n后文补充。'

    pending_chunks = legacy_chunks(partial, generating=True)
    final_chunks = legacy_chunks(complete, generating=False)
    assert len(pending_chunks) == 1, pending_chunks
    assert len(final_chunks) == 1, final_chunks
    assert '前文问候' in pending_chunks[0] and '🎨' in pending_chunks[0] and '1,200 字符 · 生成中…' in pending_chunks[0]
    assert '前文问候' in final_chunks[0] and '后文补充' in final_chunks[0]
    assert f'{len(long_svg):,} 字符' in final_chunks[0] and '生成中' not in final_chunks[0]

    async def exercise():
        native = RichCapture()
        ref = begin_phase('run', 'model')
        waiting = operation(OP_NATIVE_CONTROL, ref, durable=False)
        waiting.payload['telegram_native'].update(mode='background', raw='')
        await deliver_op_to_bot(native, waiting, None)
        assert len(native.messages) == 1
        only_id = next(iter(native.messages))

        clock = [100.0]

        async def sleep(delay):
            clock[0] += delay

        with patch('xgent_app.telegram_native.time.monotonic', side_effect=lambda: clock[0]), \
                patch('xgent_app.telegram_native.asyncio.sleep', new=AsyncMock(side_effect=sleep)):
            draft1 = operation(OP_NATIVE_DRAFT, ref, durable=False)
            draft1.payload['telegram_native'].update(
                mode='background', raw=partial,
                html=render_rich(partial, generating=True),
                fallback=legacy_chunks(partial, generating=True),
            )
            await deliver_op_to_bot(native, draft1, None)
            assert list(native.messages) == [only_id]
            assert '🎨' in native.messages[only_id]['text'] and '1,200 字符 · 生成中…' in native.messages[only_id]['text']
            assert '前文问候' in native.messages[only_id]['text']

            clock[0] += 5.0
            draft2 = operation(OP_NATIVE_DRAFT, ref, durable=False)
            draft2.payload['telegram_native'].update(
                mode='background', raw=complete,
                html=render_rich(complete, generating=True),
                fallback=legacy_chunks(complete, generating=True),
            )
            await deliver_op_to_bot(native, draft2, None)
            assert list(native.messages) == [only_id]
            assert f'{len(long_svg):,} 字符' in native.messages[only_id]['text']
            assert '后文补充' in native.messages[only_id]['text']

        end_phase('run', ref)
        final = operation(OP_NATIVE_RENDER, ref, html=render_rich(complete, generating=False))
        final.payload['telegram_native'].update(
            mode='background', raw=complete, fallback=legacy_chunks(complete, generating=False),
        )
        mid = await deliver_op_to_bot(native, final, None)
        assert mid == only_id and list(native.messages) == [only_id]
        assert not any(method == 'deleteMessage' for method, _ in native.api_calls)
        assert f'{len(long_svg):,} 字符' in native.messages[only_id]['text']
        assert '生成中' not in native.messages[only_id]['text']

    asyncio.run(exercise())


def test_sources_require_record_owner_and_unchanged_checksum(tmp_path):
    storage = tmp_path / 'storage'
    (storage / 'generated_media').mkdir(parents=True)
    path = storage / 'generated_media/page.html'
    path.write_bytes(SOURCE.encode())
    page = {
        'version': 2,
        'index': 0,
        'format': 'html',
        'title': '页面',
        'source_path': str(path),
        'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    record = {'id': 7, 'session_id': 'A', 'withdrawn': 0, 'metadata': {'rendered_pages': [page]}}
    db = AsyncMock()
    db.get_display_message.return_value = record

    async def exercise():
        assert (await read_visual(db, 'A', 7, storage))['source'] == SOURCE
        assert (await read_visual(db, 'A', 7, storage, download=True)).path == path
        with pytest.raises(VisualPageError):
            await read_visual(db, 'B', 7, storage)
        record['withdrawn'] = 1
        with pytest.raises(VisualPageError):
            await read_visual(db, 'A', 7, storage)
        record['withdrawn'] = 0
        path.write_text('changed')
        with pytest.raises(VisualPageError):
            await read_visual(db, 'A', 7, storage)

    asyncio.run(exercise())


def test_https_webapp_targets_standalone_visual_viewer():
    assert webapp_url('http://localhost', 'A', 23) is None
    assert webapp_url('https://user:pass@xgent.example', 'A', 23) is None
    assert webapp_url('https://xgent.example/', 'A', 23) == 'https://xgent.example/visual?conversation=A&record=23&index=0'
    assert (
        webapp_url('https://xgent.example/app/', 'A', 23, index=2)
        == 'https://xgent.example/app/visual?conversation=A&record=23&index=2'
    )
    assert (
        webapp_url('https://xgent.example/', 'A', 23, index=1, kind='mermaid')
        == 'https://xgent.example/visual?conversation=A&record=23&index=1&kind=mermaid'
    )


def test_read_visual_mermaid_spec_download_and_access_checks(tmp_path):
    content = (
        '先看两张图：\n'
        '```mermaid\n'
        'flowchart LR\n'
        '  A[开始] --> B[完成]\n'
        '```\n'
        '```mermaid\n'
        'sequenceDiagram\n'
        '  U->>S: 请求\n'
        '  S-->>U: 响应\n'
        '```\n'
    )
    record = {'id': 19, 'session_id': 'A', 'withdrawn': 0, 'content': content, 'metadata': {}}
    db = AsyncMock()
    db.get_display_message.return_value = record

    async def exercise():
        spec0 = await read_visual(db, 'A', 19, tmp_path, index=0, kind='mermaid')
        assert spec0['version'] == 2 and spec0['format'] == 'mermaid'
        assert spec0['title'] == '流程图' and 'A[开始] --> B[完成]' in spec0['source']

        spec1 = await read_visual(db, 'A', 19, tmp_path, index=1, kind='mermaid')
        assert spec1['title'] == '时序图' and 'U->>S: 请求' in spec1['source']

        dl = await read_visual(db, 'A', 19, tmp_path, download=True, index=0, kind='mermaid')
        assert dl.path is None and dl.filename == 'diagram.mmd'
        assert dl.mime_type == 'text/plain; charset=utf-8'
        assert b'flowchart LR' in (dl.content or b'')

        with pytest.raises(VisualPageError):
            await read_visual(db, 'A', 19, tmp_path, index=2, kind='mermaid')
        with pytest.raises(VisualPageError):
            await read_visual(db, 'B', 19, tmp_path, index=0, kind='mermaid')
        record['withdrawn'] = 1
        with pytest.raises(VisualPageError):
            await read_visual(db, 'A', 19, tmp_path, index=0, kind='mermaid')

    asyncio.run(exercise())


@pytest.mark.parametrize('provider', ['openai', 'vertex', 'claude'])
@pytest.mark.parametrize('style', ['foreground', 'background', 'nonstream'])
def test_one_real_reply_zero_tools_zero_agent_operations(provider, style, tmp_path):
    result = run_in_app(
        'import asyncio\nfrom tests.visual_pages_probe import exercise\n'
        + f'print(json.dumps(asyncio.run(exercise(bot,{str(tmp_path)!r},{provider!r},{style!r}))))'
    )
    assert all(result.values()), result


@pytest.mark.parametrize('agent_mode', [False, True])
def test_long_fence_reply_keeps_complete_source_and_has_no_extra_model_turn(agent_mode, tmp_path):
    result = run_in_app(
        'import asyncio\nfrom tests.visual_pages_probe import exercise\n'
        + f'print(json.dumps(asyncio.run(exercise(bot,{str(tmp_path)!r},"openai","nonstream",long_source=True,agent_mode={agent_mode!r},mode="fence"))))'
    )
    assert all(result.values()), result


def test_delivery_fallback_without_preview_and_without_public_url(tmp_path):
    no_preview = run_in_app(
        'import asyncio\nfrom tests.visual_pages_probe import exercise\n'
        + f'print(json.dumps(asyncio.run(exercise(bot,{str(tmp_path / "noprev")!r},"openai","foreground",long_source=True,preview_bytes=b""))))'
    )
    assert all(no_preview.values()), no_preview
    no_public_short = run_in_app(
        'import asyncio\nfrom tests.visual_pages_probe import exercise\n'
        + f'print(json.dumps(asyncio.run(exercise(bot,{str(tmp_path / "nopub_short")!r},"openai","foreground",long_source=False,public_url=""))))'
    )
    assert all(no_public_short.values()), no_public_short
    no_public_long = run_in_app(
        'import asyncio\nfrom tests.visual_pages_probe import exercise\n'
        + f'print(json.dumps(asyncio.run(exercise(bot,{str(tmp_path / "nopub_long")!r},"openai","foreground",long_source=True,public_url=""))))'
    )
    assert all(no_public_long.values()), no_public_long


def test_global_prompt_teaches_special_fence_as_output_format():
    from pathlib import Path
    from xgent_app.prompt_defaults import DEFAULT_GLOBAL_PROMPT
    text = (Path(__file__).resolve().parents[1] / 'prompts/global_addon.txt').read_text(encoding='utf-8')
    assert text == DEFAULT_GLOBAL_PROMPT and '不是工具调用' in text and 'xgent-html' in text and 'xgent-svg' in text


def test_real_stream_renderer_does_not_deduplicate_growing_page_sources(tmp_path):
    result = run_in_app(
        'import asyncio\nfrom tests.visual_pages_probe import progressive\n'
        + f'print(json.dumps(asyncio.run(progressive(bot,{str(tmp_path)!r}))))'
    )
    assert all(result.values()), result
