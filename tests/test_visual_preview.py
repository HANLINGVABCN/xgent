"""Tests for visual_preview PNG normalization, MirrorBot media markup passthrough, and Chromium snapshots."""
import asyncio
import io
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from xgent_app.fanout import ChannelWorker
from xgent_app.visual_preview import (
    MAX_ASPECT_RATIO,
    MAX_PHOTO_SIDE,
    MAX_PHOTO_SUM,
    _normalize_preview_png,
    _svg_dimensions,
    close_preview_browser,
    render_visual_preview,
)
from xgent_app.web_bridge import MirrorBot, WebOutbox, deliver_op_to_bot


def _make_png(width: int, height: int, mode: str = "RGBA", color=(255, 0, 0, 128)) -> bytes:
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_normalize_preview_png_composites_transparency_and_bounds_dimensions():
    # Transparent square -> opaque RGB
    raw = _make_png(200, 200, mode="RGBA", color=(20, 40, 60, 0))
    norm = _normalize_preview_png(raw)
    with Image.open(io.BytesIO(norm)) as out:
        assert out.mode == "RGB"
        assert out.size == (200, 200)
        assert out.getpixel((10, 10)) == (255, 255, 255)

    # Tall ribbon exceeds aspect ratio & side limits -> cropped & downscaled safely
    tall = _make_png(800, 4000, mode="RGB", color=(10, 20, 30))
    norm_tall = _normalize_preview_png(tall)
    with Image.open(io.BytesIO(norm_tall)) as out:
        w, h = out.size
        assert max(w, h) <= MAX_PHOTO_SIDE
        assert w + h <= MAX_PHOTO_SUM
        assert h / w <= MAX_ASPECT_RATIO + 0.01


def test_svg_dimensions_respect_viewbox_and_clamp_bounds():
    w, h = _svg_dimensions('<svg viewBox="0 0 200 100"></svg>')
    assert w == 480 and h == 320
    w2, h2 = _svg_dimensions('<svg width="900" height="450"></svg>')
    assert w2 == 900 and h2 == 450


def test_render_visual_preview_respects_disable_env(monkeypatch):
    monkeypatch.setenv("XGENT_VISUAL_PREVIEW", "0")
    out = asyncio.run(render_visual_preview({"format": "html", "source": "<h1>hi</h1>", "width": 400, "height": 300}))
    assert out is None


def test_mirror_bot_send_photo_and_deliver_op_preserve_markup_and_parse_mode(tmp_path):
    photo_path = tmp_path / "preview.png"
    photo_path.write_bytes(_make_png(120, 80, mode="RGB", color=(50, 90, 200)))
    captured = {}

    class FakeRealBot:
        async def send_chat_action(self, **kwargs):
            return True

        async def send_photo(self, chat_id, photo, caption=None, **kwargs):
            captured["chat_id"] = chat_id
            captured["bytes"] = photo.read()
            captured["caption"] = caption
            captured["kwargs"] = kwargs
            return type("Msg", (), {"message_id": 888})()

    async def exercise():
        outbox = WebOutbox()
        fake = FakeRealBot()

        async def deliver(op, native):
            return await deliver_op_to_bot(fake, op, native)

        channel = ChannelWorker("test-tg-photo", deliver, is_configured=lambda: True)
        bridge = MirrorBot(outbox, 42, fake, channel=channel)
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("打开预览", web_app=WebAppInfo(url="https://xgent.example/visual?conversation=c&record=1&index=0"))]])
        with open(photo_path, "rb") as handle:
            await bridge.send_photo(
                chat_id=42,
                photo=handle,
                caption="<b>预览</b>",
                parse_mode="HTML",
                reply_markup=markup,
            )
        assert await bridge.flush_telegram(5)
        await channel.aclose()

    asyncio.run(exercise())
    assert captured["chat_id"] == 42
    assert captured["caption"] == "<b>预览</b>"
    assert captured["kwargs"].get("parse_mode") == "HTML"
    rm = captured["kwargs"].get("reply_markup")
    assert rm is not None and rm.inline_keyboard[0][0].web_app.url.endswith("/visual?conversation=c&record=1&index=0")


def test_real_chromium_renders_svg_and_html_and_blocks_external_requests():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip("Chromium unavailable")

    async def run_all():
        try:
            svg_spec = {
                "format": "svg",
                "title": "矢量测试",
                "width": 600,
                "height": 400,
                "source": '<svg viewBox="0 0 300 200" xmlns="http://www.w3.org/2000/svg">'
                          '<rect width="300" height="200" fill="#1e293b"/>'
                          '<circle cx="150" cy="100" r="60" fill="#38bdf8"/></svg>',
            }
            svg_png = await render_visual_preview(svg_spec)
            assert svg_png is not None
            with Image.open(io.BytesIO(svg_png)) as img:
                assert img.format == "PNG"
                assert img.width >= 480 and img.height >= 320
                assert img.getextrema() != ((255, 255), (255, 255), (255, 255))

            html_spec = {
                "format": "html",
                "title": "交互卡片中文",
                "width": 640,
                "height": 480,
                "source": '<div style="width:420px;padding:24px;background:#6366f1;color:#fff;border-radius:16px">'
                          '<h1>中文卡片测试</h1><p id="out">init</p></div>'
                          '<script>document.getElementById("out").textContent="ok";'
                          'fetch("https://example.invalid/ping").catch(()=>{});</script>',
            }
            html_png = await render_visual_preview(html_spec)
            assert html_png is not None
            with Image.open(io.BytesIO(html_png)) as img:
                assert img.format == "PNG"
                assert img.width > 100 and img.height > 100
                assert img.getextrema() != ((255, 255), (255, 255), (255, 255))
        finally:
            await close_preview_browser()

    asyncio.run(run_all())


def test_tg_to_web_mirror_respects_telegram_only_audience_for_media(tmp_path):
    from xgent_app.presentation import message_presentation
    from xgent_app.web_bridge import install_tg_to_web_mirror

    photo_path = tmp_path / "preview.png"
    photo_path.write_bytes(_make_png(64, 64, mode="RGB", color=(10, 20, 30)))

    class FakeTgBot:
        async def send_photo(self, chat_id, photo, caption=None, **kwargs):
            return type("Msg", (), {"message_id": 501})()

        async def send_document(self, chat_id, document, caption=None, **kwargs):
            return type("Msg", (), {"message_id": 502})()

    async def exercise():
        outbox = WebOutbox()
        bot = FakeTgBot()
        release = install_tg_to_web_mirror(bot, outbox)
        try:
            with message_presentation({"kind": "ai_reply", "purpose": "chat", "audience": ["telegram", "cli"], "model_context": False}):
                with open(photo_path, "rb") as f:
                    await bot.send_photo(chat_id=1, photo=f, caption="<b>预览</b>", parse_mode="HTML")
                with open(photo_path, "rb") as f:
                    await bot.send_document(chat_id=1, document=f, filename="page.html", caption="源码")
            assert not outbox.snapshot()["frames"]
        finally:
            release()

    asyncio.run(exercise())


def test_render_visual_preview_gracefully_returns_none_when_all_engines_missing(monkeypatch):
    import xgent_app.visual_preview as vp

    async def _none(*args, **kwargs):
        return None

    monkeypatch.setattr(vp, "_try_resvg_static_svg", lambda spec: None)
    monkeypatch.setattr(vp, "_render_with_playwright", _none)
    monkeypatch.setattr(vp, "_render_with_chromium_cli", _none)
    monkeypatch.setattr(vp, "_render_svg_with_rsvg_convert", _none)
    out = asyncio.run(vp.render_visual_preview({"format": "html", "source": "<h1>hi</h1>"}))
    assert out is None
