"""Offline sandboxed PNG preview renderer for Telegram HTML/SVG visual pages."""
from __future__ import annotations

import asyncio
import html
import io
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import weakref
from typing import Any, Dict, Optional, Tuple

from PIL import Image

logger = logging.getLogger(__name__)

VISUAL_PREVIEW_ENV = "XGENT_VISUAL_PREVIEW"
DEFAULT_TIMEOUT_SECONDS = 10.0
IDLE_CLOSE_SECONDS = 120.0
MAX_PHOTO_SIDE = 2400
MAX_PHOTO_SUM = 9600
MAX_ASPECT_RATIO = 2.5
MAX_PHOTO_BYTES = 8 * 1024 * 1024

PREVIEW_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; media-src data: blob:; "
    "connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"
)

_DYNAMIC_SVG_RE = re.compile(r"<script\b|<foreignObject\b|<animate\w*\b|\bon[a-z]+\s*=", re.IGNORECASE)
_SVG_HEADER_RE = re.compile(r"<svg\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_SVG_ATTR_RE = re.compile(r'([a-zA-Z_:][\w:.-]*)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')

# Isolate Playwright browser instances per running event loop so tests using
# fresh asyncio.run() calls never hit "Event loop is closed".
_LOOP_STATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, Any]] = weakref.WeakKeyDictionary()
_NO_BROWSER_WARNED = False


def is_preview_enabled() -> bool:
    value = str(os.environ.get(VISUAL_PREVIEW_ENV, "1") or "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _parse_px(value: str) -> Optional[float]:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?|\.\d+)\s*(?:px)?\s*", str(value or ""), re.IGNORECASE)
    if not m:
        return None
    num = float(m.group(1))
    return num if num > 0 else None


def _svg_dimensions(source: str, fallback_w: int = 800, fallback_h: int = 600) -> Tuple[int, int]:
    """Compute bounded viewport dimensions matching the SVG's natural aspect ratio."""
    header = _SVG_HEADER_RE.search(str(source or ""))
    width: Optional[float] = None
    height: Optional[float] = None
    ratio: Optional[float] = None
    if header:
        attrs = {
            k.lower(): (v1 if v1 != "" else v2)
            for k, v1, v2 in _SVG_ATTR_RE.findall(header.group(1))
        }
        vbox = attrs.get("viewbox", "").strip()
        if vbox:
            parts = re.split(r"[\s,]+", vbox)
            if len(parts) == 4:
                try:
                    vw, vh = float(parts[2]), float(parts[3])
                    if vw > 0 and vh > 0:
                        ratio = vw / vh
                        width = vw
                        height = vh
                except ValueError:
                    pass
        attr_w = _parse_px(attrs.get("width", ""))
        attr_h = _parse_px(attrs.get("height", ""))
        if attr_w and attr_h:
            width, height = attr_w, attr_h
        elif attr_w and ratio:
            width, height = attr_w, attr_w / ratio
        elif attr_h and ratio:
            width, height = attr_h * ratio, attr_h

    w = float(width or fallback_w or 800)
    h = float(height or fallback_h or 600)
    if w <= 0 or h <= 0:
        return 800, 600
    aspect = w / h
    vw = int(max(480, min(1000, round(w))))
    vh = int(max(320, min(1200, round(vw / aspect))))
    return vw, vh


def _build_preview_document(spec: Dict[str, Any]) -> Tuple[str, int, int, bool]:
    fmt = spec.get("format", "html")
    source = str(spec.get("source") or "")
    meta_csp = f'<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="{html.escape(PREVIEW_CSP, quote=True)}">'
    if fmt == "svg":
        vw, vh = _svg_dimensions(source, int(spec.get("width") or 800), int(spec.get("height") or 600))
        doc = (
            "<!doctype html><html><head>"
            + meta_csp
            + "<style>"
            "html,body{margin:0;padding:0;width:100%;height:100%;background:#ffffff;"
            "display:flex;align-items:center;justify-content:center;overflow:hidden;box-sizing:border-box}"
            "body{padding:16px}"
            "body>svg{display:block;max-width:100%;max-height:100%;width:100%;height:100%}"
            "</style></head><body>"
            + source
            + "</body></html>"
        )
        return doc, vw, vh, True

    vw = max(360, min(int(spec.get("width") or 800), 1000))
    vh = max(320, min(int(spec.get("height") or 600), 1200))
    doc = (
        "<!doctype html><html><head>"
        + meta_csp
        + "<style>"
        "html,body{margin:0;min-height:0;box-sizing:border-box}"
        "body{font-family:system-ui,-apple-system,'Noto Sans SC','PingFang SC','Microsoft YaHei',sans-serif;background:#ffffff}"
        "</style></head><body>"
        + source
        + "</body></html>"
    )
    return doc, vw, vh, False


def _normalize_preview_png(raw_png: bytes, *, background: Tuple[int, int, int] = (255, 255, 255)) -> bytes:
    """Ensure opaque RGB PNG within Telegram photo dimension and byte limits."""
    with Image.open(io.BytesIO(raw_png)) as img:
        img.load()
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, background)
            canvas.paste(rgba, mask=rgba.split()[-1])
            out = canvas
        elif img.mode != "RGB":
            out = img.convert("RGB")
        else:
            out = img.copy()

    w, h = out.size
    if w <= 0 or h <= 0:
        raise ValueError("rendered preview image has empty dimensions")

    # Clamp extreme aspect ratios from the top so Telegram won't reject or blur.
    if h > w * MAX_ASPECT_RATIO:
        crop_h = max(1, int(w * MAX_ASPECT_RATIO))
        out = out.crop((0, 0, w, crop_h))
        w, h = out.size
    elif w > h * MAX_ASPECT_RATIO:
        crop_w = max(1, int(h * MAX_ASPECT_RATIO))
        out = out.crop((0, 0, crop_w, h))
        w, h = out.size

    scale = min(1.0, MAX_PHOTO_SIDE / max(w, h), MAX_PHOTO_SUM / (w + h))
    if scale < 1.0:
        new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
        out = out.resize(new_size, Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    while len(data) > MAX_PHOTO_BYTES and min(out.size) > 320:
        new_size = (max(1, int(out.size[0] * 0.8)), max(1, int(out.size[1] * 0.8)))
        out = out.resize(new_size, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        out.save(buf, format="PNG", optimize=True)
        data = buf.getvalue()
    return data


def _try_resvg_static_svg(spec: Dict[str, Any]) -> Optional[bytes]:
    """Fast path for static SVG when optional resvg_py is installed."""
    if spec.get("format") != "svg":
        return None
    source = str(spec.get("source") or "")
    if _DYNAMIC_SVG_RE.search(source):
        return None
    try:
        import resvg_py  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        vw, _ = _svg_dimensions(source, int(spec.get("width") or 800), int(spec.get("height") or 600))
        png_bytes = resvg_py.svg_to_bytes(svg_string=source, width=vw * 2)
        if not isinstance(png_bytes, (bytes, bytearray)) or not png_bytes:
            return None
        return _normalize_preview_png(bytes(png_bytes))
    except Exception as exc:
        logger.debug("resvg_py 渲染 SVG 失败，回退到浏览器引擎: %s", exc)
        return None


def _loop_state() -> Dict[str, Any]:
    loop = asyncio.get_running_loop()
    state = _LOOP_STATES.get(loop)
    if state is None:
        state = {
            "lock": asyncio.Lock(),
            "playwright": None,
            "browser": None,
            "idle_handle": None,
        }
        _LOOP_STATES[loop] = state
    return state


def _schedule_idle_close(state: Dict[str, Any]) -> None:
    handle = state.get("idle_handle")
    if handle is not None:
        handle.cancel()
    loop = asyncio.get_running_loop()

    def _trigger() -> None:
        if state.get("browser") is not None or state.get("playwright") is not None:
            loop.create_task(_close_state(state))

    state["idle_handle"] = loop.call_later(IDLE_CLOSE_SECONDS, _trigger)


async def _close_state(state: Dict[str, Any]) -> None:
    handle = state.get("idle_handle")
    if handle is not None:
        handle.cancel()
        state["idle_handle"] = None
    browser = state.pop("browser", None)
    pw = state.pop("playwright", None)
    if browser is not None:
        try:
            await browser.close()
        except Exception:
            pass
    if pw is not None:
        try:
            await pw.stop()
        except Exception:
            pass


async def close_preview_browser() -> None:
    """Close any cached preview Chromium instance on the current event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    state = _LOOP_STATES.get(loop)
    if not state:
        return
    async with state["lock"]:
        await _close_state(state)


def _find_system_chromium() -> Optional[str]:
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/snap/bin/chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


async def _ensure_browser(state: Dict[str, Any]) -> Any:
    browser = state.get("browser")
    if browser is not None and browser.is_connected():
        return browser

    async with state["lock"]:
        browser = state.get("browser")
        if browser is not None and browser.is_connected():
            return browser
        await _close_state(state)
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return None

        pw = await async_playwright().start()
        launch_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-background-networking",
        ]
        try:
            try:
                browser = await pw.chromium.launch(headless=True, args=launch_args)
            except Exception as primary_exc:
                exe = _find_system_chromium()
                if not exe:
                    raise primary_exc
                browser = await pw.chromium.launch(headless=True, executable_path=exe, args=launch_args)
        except Exception as exc:
            await pw.stop()
            logger.debug("Playwright Chromium 启动失败，尝试系统命令降级: %s", exc)
            return None

        state["playwright"] = pw
        state["browser"] = browser
        return browser


_MEASURE_JS = """() => {
  const body = document.body;
  if (!body) return null;
  const kids = Array.from(body.children).filter(el => {
    if (['SCRIPT','STYLE','LINK','META','TITLE'].includes(el.tagName)) return false;
    return el.getClientRects().length > 0;
  });
  if (kids.length === 1) {
    const el = kids[0];
    const r = el.getBoundingClientRect();
    const bs = getComputedStyle(body);
    const px = (parseFloat(bs.paddingLeft) || 0) + (parseFloat(bs.paddingRight) || 0);
    const py = (parseFloat(bs.paddingTop) || 0) + (parseFloat(bs.paddingBottom) || 0);
    const w = Math.ceil(r.width + px);
    const h = Math.ceil(r.height + py);
    if (w >= 64 && h >= 64 && w < window.innerWidth - 4 && h < window.innerHeight - 4) {
      return { x: Math.max(0, Math.floor(r.left - (parseFloat(bs.paddingLeft) || 0))),
               y: Math.max(0, Math.floor(r.top - (parseFloat(bs.paddingTop) || 0))),
               width: w, height: h };
    }
  }
  const scrollH = Math.max(body.scrollHeight || 0, document.documentElement.scrollHeight || 0);
  const fullH = Math.min(scrollH || window.innerHeight, Math.round(window.innerWidth * 2.2));
  return { x: 0, y: 0, width: window.innerWidth, height: Math.max(window.innerHeight, fullH), fullPage: fullH > window.innerHeight };
}"""


async def _render_with_playwright(spec: Dict[str, Any], timeout: float) -> Optional[bytes]:
    state = _loop_state()
    browser = await _ensure_browser(state)
    if browser is None:
        return None
    _schedule_idle_close(state)

    doc, vw, vh, is_svg = _build_preview_document(spec)

    async def _run() -> bytes:
        context = await browser.new_context(
            viewport={"width": vw, "height": vh},
            device_scale_factor=2,
            java_script_enabled=True,
            offline=True,
            service_workers="block",
        )
        try:
            page = await context.new_page()

            async def _abort_route(route: Any) -> None:
                url = route.request.url
                if url.startswith(("about:", "data:")):
                    await route.continue_()
                else:
                    await route.abort()

            await page.route("**/*", _abort_route)
            await page.set_content(doc, wait_until="load")
            await page.evaluate(
                "() => Promise.race(["
                "Promise.all([document.fonts ? document.fonts.ready : Promise.resolve(),"
                "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))]),"
                "new Promise(r => setTimeout(r, 200))])"
            )
            if is_svg:
                raw_png = await page.screenshot(type="png")
            else:
                box = await page.evaluate(_MEASURE_JS)
                if box and box.get("fullPage"):
                    await page.set_viewport_size({"width": vw, "height": int(box["height"])})
                    raw_png = await page.screenshot(type="png")
                elif box and box.get("width", 0) >= 64 and box.get("height", 0) >= 64 and (
                    box["width"] < vw - 4 or box["height"] < vh - 4
                ):
                    raw_png = await page.screenshot(
                        type="png",
                        clip={
                            "x": float(box["x"]),
                            "y": float(box["y"]),
                            "width": float(min(vw - box["x"], box["width"])),
                            "height": float(min(vh - box["y"], box["height"])),
                        },
                    )
                else:
                    raw_png = await page.screenshot(type="png")
            return _normalize_preview_png(raw_png)
        finally:
            await context.close()

    return await asyncio.wait_for(_run(), timeout=timeout)


async def _render_with_chromium_cli(spec: Dict[str, Any], timeout: float) -> Optional[bytes]:
    """Zero-Playwright fallback using system Chromium/Chrome/Edge headless screenshot."""
    exe = _find_system_chromium()
    if not exe:
        return None
    doc, vw, vh, _ = _build_preview_document(spec)
    with tempfile.TemporaryDirectory(prefix="xgent-visual-cli-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        html_path = tmp_path / "preview.html"
        png_path = tmp_path / "preview.png"
        profile_dir = tmp_path / "profile"
        profile_dir.mkdir(exist_ok=True)
        html_path.write_text(doc, encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND",
            "--hide-scrollbars",
            f"--user-data-dir={profile_dir}",
            f"--window-size={vw},{vh}",
            "--force-device-scale-factor=2",
            f"--screenshot={png_path}",
            html_path.as_uri(),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return None
        if proc.returncode != 0 or not png_path.is_file():
            return None
        raw_png = png_path.read_bytes()
        if not raw_png:
            return None
        return _normalize_preview_png(raw_png)


async def _render_svg_with_rsvg_convert(spec: Dict[str, Any], timeout: float) -> Optional[bytes]:
    """Lightweight static SVG fallback when librsvg2-bin (rsvg-convert) is installed."""
    if spec.get("format") != "svg":
        return None
    source = str(spec.get("source") or "")
    if _DYNAMIC_SVG_RE.search(source):
        return None
    exe = shutil.which("rsvg-convert")
    if not exe:
        return None
    vw, _ = _svg_dimensions(source, int(spec.get("width") or 800), int(spec.get("height") or 600))
    proc = await asyncio.create_subprocess_exec(
        exe,
        "--format=png",
        f"--width={vw * 2}",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(source.encode("utf-8")), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode != 0 or not stdout:
        return None
    return _normalize_preview_png(stdout)


async def render_visual_preview(spec: Dict[str, Any], *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Optional[bytes]:
    """Render an HTML/SVG visual page spec to a Telegram-ready PNG, or None."""
    global _NO_BROWSER_WARNED
    if not is_preview_enabled():
        return None
    if not isinstance(spec, dict) or not str(spec.get("source") or "").strip():
        return None
    fast = _try_resvg_static_svg(spec)
    if fast is not None:
        return fast
    try:
        rendered = await _render_with_playwright(spec, timeout)
        if rendered is not None:
            return rendered
    except Exception as exc:
        logger.warning("Playwright 生成 HTML/SVG 预览图失败，尝试降级引擎: %s", exc)
    try:
        rendered = await _render_with_chromium_cli(spec, timeout)
        if rendered is not None:
            return rendered
    except Exception as exc:
        logger.debug("系统 Chromium 命令行生成预览图失败: %s", exc)
    try:
        rendered = await _render_svg_with_rsvg_convert(spec, timeout)
        if rendered is not None:
            return rendered
    except Exception as exc:
        logger.debug("rsvg-convert 生成 SVG 预览图失败: %s", exc)
    if not _NO_BROWSER_WARNED:
        logger.warning(
            "未检测到可用的 Playwright 或系统 Chromium，已跳过 HTML/SVG 预览截图；"
            "请执行 pip install playwright && playwright install chromium（或安装系统 chromium）启用截图预览"
        )
        _NO_BROWSER_WARNED = True
    return None
