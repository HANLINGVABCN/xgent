"""Progressive Web App (PWA) manifest, dynamic PNG icons, and safe Service Worker.

All PWA endpoints only expose public branding (name and active icon) and never
leak private avatar library entries, credentials, or session state.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import html
import io
import json
import re
import threading
from typing import Any, Dict, Tuple
from urllib.parse import unquote_to_bytes

from .web_branding import DEFAULT_BRANDING, public_branding, saved_branding

PWA_ICON_SPECS: Dict[str, Tuple[int, bool]] = {
    "/pwa-icon-180.png": (180, False),
    "/pwa-icon-192.png": (192, False),
    "/pwa-icon-512.png": (512, False),
    "/pwa-icon-maskable-512.png": (512, True),
}

# Match the exact color palettes defined in xgent_app/webui/assets/branding.js.
_PRESET_PALETTES: Dict[str, Dict[str, Any]] = {
    "4-B": {"bg": ("#0c1524", "#161226"), "inks": ("#38bdf8", "#818cf8", "#c084fc"), "dots": False},
    "4-C": {"bg": ("#131922", "#131922"), "inks": ("#e2e8f0", "#94a3b8", "#38bdf8"), "dots": True},
    "4-D": {"bg": ("#141517", "#141517"), "inks": ("#f59e0b", "#fbbf24", "#fef08a"), "dots": False},
    "4-E": {"bg": ("#000000", "#000000"), "inks": ("#ffffff", "#ffffff", "#ffffff"), "dots": False},
    "4-F": {"bg": ("#0f141c", "#0f141c"), "inks": ("#38bdf8", "#38bdf8", "#fb923c"), "dots": False},
    "4-A": {"bg": ("#09110d", "#09110d"), "inks": ("#10b981", "#34d399", "#34d399"), "dots": False},
}

_ICON_CACHE: Dict[Tuple[Any, ...], bytes] = {}
_ICON_CACHE_LOCK = threading.Lock()
_MAX_ICON_CACHE = 32


def _hex_to_rgba(value: str) -> Tuple[int, int, int, int]:
    cleaned = value.lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16), 255)


def _decode_raster_data_url(source: str) -> bytes | None:
    if not isinstance(source, str) or not source.lower().startswith("data:image/"):
        return None
    header, sep, body = source.partition(",")
    if not sep:
        return None
    mime = header[5:].split(";", 1)[0].strip().lower()
    if mime == "image/svg+xml":
        return None
    try:
        return (
            base64.b64decode(body, validate=True)
            if ";base64" in header.lower()
            else unquote_to_bytes(body)
        )
    except (ValueError, binascii.Error):
        return None


def _draw_gradient_canvas(size: int, c0: Tuple[int, int, int, int], c1: Tuple[int, int, int, int]):
    from PIL import Image

    if c0 == c1:
        return Image.new("RGBA", (size, size), c0)
    # Build diagonal gradient at compact resolution and upscale smoothly.
    grid = min(64, size)
    grad = Image.new("RGBA", (grid, grid))
    pixels = grad.load()
    denom = max(1, (grid - 1) * 2)
    for y in range(grid):
        for x in range(grid):
            t = (x + y) / denom
            pixels[x, y] = (
                round(c0[0] + (c1[0] - c0[0]) * t),
                round(c0[1] + (c1[1] - c0[1]) * t),
                round(c0[2] + (c1[2] - c0[2]) * t),
                255,
            )
    return grad.resize((size, size), Image.Resampling.BILINEAR)


def _draw_thick_round_segment(draw, p0: Tuple[float, float], p1: Tuple[float, float], width: float, color):
    draw.line([p0, p1], fill=color, width=max(1, round(width)))
    radius = width / 2.0
    for px, py in (p0, p1):
        draw.ellipse([px - radius, py - radius, px + radius, py + radius], fill=color)


def _render_preset_icon(preset: str, size: int, *, maskable: bool) -> bytes:
    from PIL import Image, ImageDraw

    palette = _PRESET_PALETTES.get(preset) or _PRESET_PALETTES["4-B"]
    c0, c1 = _hex_to_rgba(palette["bg"][0]), _hex_to_rgba(palette["bg"][1])
    inks = tuple(_hex_to_rgba(color) for color in palette["inks"])

    # 2x supersampling for clean anti-aliased strokes and circles.
    hi = size * 2
    canvas = _draw_gradient_canvas(hi, c0, c1)
    draw = ImageDraw.Draw(canvas, "RGBA")

    # Maskable icons keep artwork inside the inner ~74% safe zone per W3C spec.
    scale_ratio = 0.74 if maskable else 0.94
    art = hi * scale_ratio
    offset = (hi - art) / 2.0

    def pt(vx: float, vy: float) -> Tuple[float, float]:
        return (offset + (vx / 32.0) * art, offset + (vy / 32.0) * art)

    if palette.get("dots"):
        dot_r = (1.15 / 32.0) * art
        for dx, color in ((5.5, "#ef4444"), (9.5, "#f59e0b"), (13.5, "#10b981")):
            cx, cy = pt(dx, 4.2)
            draw.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=_hex_to_rgba(color))

    stroke_w = (2.85 / 32.0) * art
    # M7.5 7.5 L16 16 L7.5 24.5
    p_tl, p_mid, p_bl = pt(7.5, 7.5), pt(16.0, 16.0), pt(7.5, 24.5)
    _draw_thick_round_segment(draw, p_tl, p_mid, stroke_w, inks[0])
    _draw_thick_round_segment(draw, p_mid, p_bl, stroke_w, inks[0])
    # M16 16 L24.5 7.5
    _draw_thick_round_segment(draw, p_mid, pt(24.5, 7.5), stroke_w, inks[1])
    # M17.5 24.5 H24.5
    _draw_thick_round_segment(draw, pt(17.5, 24.5), pt(24.5, 24.5), stroke_w, inks[2])

    out = canvas.resize((size, size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _render_raster_icon(raw_bytes: bytes, preset: str, size: int, *, maskable: bool) -> bytes | None:
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            img = ImageOps.exif_transpose(opened).convert("RGBA")
    except Exception:
        return None

    palette = _PRESET_PALETTES.get(preset) or _PRESET_PALETTES["4-B"]
    c0, c1 = _hex_to_rgba(palette["bg"][0]), _hex_to_rgba(palette["bg"][1])
    canvas = _draw_gradient_canvas(size, c0, c1)

    if maskable:
        # Place square-cropped artwork inside the 80% W3C maskable safe zone.
        inner = max(1, round(size * 0.80))
        fitted = ImageOps.fit(img, (inner, inner), method=Image.Resampling.LANCZOS)
        pad = (size - inner) // 2
        canvas.alpha_composite(fitted, (pad, pad))
    else:
        fitted = ImageOps.fit(img, (size, size), method=Image.Resampling.LANCZOS)
        canvas.alpha_composite(fitted, (0, 0))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def resolve_public_branding(raw: Any) -> Dict[str, Any]:
    return public_branding(saved_branding(raw if raw is not None else DEFAULT_BRANDING))


def render_pwa_icon(raw_branding: Any, size: int, *, maskable: bool = False, revision: int = 0) -> bytes:
    branding = resolve_public_branding(raw_branding)
    source = str(branding.get("source") or "")
    preset = str(branding.get("preset") or "4-B")
    mode = str(branding.get("mode") or "preset")
    src_hash = hashlib.sha256(source.encode("utf-8", errors="ignore")).hexdigest()[:16] if source else ""
    cache_key = (int(revision), mode, preset, src_hash, int(size), bool(maskable))
    with _ICON_CACHE_LOCK:
        cached = _ICON_CACHE.get(cache_key)
    if cached is not None:
        return cached

    rendered: bytes | None = None
    if mode != "preset" and source:
        raster = _decode_raster_data_url(source)
        if raster:
            rendered = _render_raster_icon(raster, preset, size, maskable=maskable)
    if rendered is None:
        rendered = _render_preset_icon(preset, size, maskable=maskable)

    with _ICON_CACHE_LOCK:
        if len(_ICON_CACHE) >= _MAX_ICON_CACHE:
            _ICON_CACHE.pop(next(iter(_ICON_CACHE)))
        _ICON_CACHE[cache_key] = rendered
    return rendered


def build_manifest(raw_branding: Any, *, revision: int = 0) -> bytes:
    branding = resolve_public_branding(raw_branding)
    name = str(branding.get("name") or "XGent").strip() or "XGent"
    short_name = name if len(name) <= 16 else name[:15].rstrip() + "…"
    rev_q = f"?v={int(revision)}" if revision else ""
    manifest = {
        "id": "/",
        "name": name,
        "short_name": short_name,
        "description": f"{name} Web Chat — 私人 AI Agent 工作台",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["window-controls-overlay", "standalone", "minimal-ui"],
        "orientation": "any",
        "background_color": "#09090b",
        "theme_color": "#09090b",
        "lang": "zh-CN",
        "icons": [
            {
                "src": f"/pwa-icon-192.png{rev_q}",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": f"/pwa-icon-512.png{rev_q}",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": f"/pwa-icon-maskable-512.png{rev_q}",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")


# Minimal, network-first Service Worker for standalone PWA installability.
# Explicitly NEVER intercepts or caches /api/*, SSE streams, auth, or uploads.
SW_SCRIPT: bytes = (
    """/* XGent PWA Service Worker — strictly pass-through for all API and live traffic. */
self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  let url;
  try {
    url = new URL(req.url);
  } catch {
    return;
  }
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/') || url.pathname === '/healthz') return;
  if (req.mode !== 'navigate') return;

  event.respondWith(
    fetch(req).catch(() => new Response(
      '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">' +
      '<meta name="viewport" content="width=device-width,initial-scale=1">' +
      '<title>网络暂时不可用</title>' +
      '<style>body{margin:0;min-height:100dvh;display:grid;place-items:center;background:#09090b;color:#f4f4f5;font-family:system-ui,-apple-system,sans-serif;padding:24px;text-align:center}' +
      '.box{max-width:340px;padding:28px 24px;border:1px solid #27272a;border-radius:16px;background:#18181b}' +
      'h1{margin:0 0 8px;font-size:18px}p{margin:0 0 18px;font-size:14px;color:#a1a1aa;line-height:1.6}' +
      'button{padding:10px 18px;border:0;border-radius:10px;background:#f4f4f5;color:#09090b;font-weight:600;cursor:pointer}</style>' +
      '</head><body><div class="box"><h1>暂时无法连接服务器</h1>' +
      '<p>请检查网络连接后重试。</p>' +
      '<button onclick="location.reload()">重新加载</button></div></body></html>',
      { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' } }
    ))
  );
});
"""
).encode("utf-8")


_TITLE_RE = re.compile(r"<title>.*?</title>", re.S)
_APPLE_TITLE_RE = re.compile(r'(<meta\s+name="apple-mobile-web-app-title"\s+content=")[^"]*(")')
_MANIFEST_LINK_RE = re.compile(r'(<link\s+rel="manifest"\s+href="/manifest\.webmanifest)(?:\?[^"]*)?(")')
_APPLE_ICON_RE = re.compile(r'(<link\s+rel="apple-touch-icon"[^>]*href="/pwa-icon-180\.png)(?:\?[^"]*)?(")')


def inject_index_pwa_metadata(html_bytes: bytes, raw_branding: Any, *, revision: int = 0) -> bytes:
    """Stamp active public brand name & icon revision into index.html SSR head."""
    branding = resolve_public_branding(raw_branding)
    name = html.escape(str(branding.get("name") or "XGent").strip() or "XGent", quote=True)
    rev_q = f"?v={int(revision)}" if revision else ""
    text = html_bytes.decode("utf-8")
    text = _TITLE_RE.sub(lambda _m: f"<title>{name}</title>", text, count=1)
    text = _APPLE_TITLE_RE.sub(lambda m: f"{m.group(1)}{name}{m.group(2)}", text, count=1)
    if rev_q:
        text = _MANIFEST_LINK_RE.sub(lambda m: f"{m.group(1)}{rev_q}{m.group(2)}", text, count=1)
        text = _APPLE_ICON_RE.sub(lambda m: f"{m.group(1)}{rev_q}{m.group(2)}", text, count=1)
    return text.encode("utf-8")
