"""Web UI static asset registry, transitive cache-busting versioning, and HTML fallbacks."""
from __future__ import annotations

import gzip
import hashlib
import os
import re
import threading
from typing import Any, Dict, Optional, Tuple

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui")
VENDOR_DIR = os.path.join(STATIC_DIR, "vendor")

_ASSET_REFERENCE_RE = re.compile(
    r"(?P<quote>['\"])(?P<path>(?:/assets/|\./)[A-Za-z0-9._-]+\.(?:js|css))(?P=quote)"
)

# 文本类响应 gzip 的最小体积与压缩级别。SSE / 媒体 / 已压缩二进制不参与。
GZIP_MIN_BYTES = 1024
GZIP_LEVEL = 6
COMPRESSIBLE_TYPE_PREFIXES = ("text/", "application/json", "application/javascript", "image/svg+xml")

_KATEX_WOFF2_FONTS = (
    "KaTeX_AMS-Regular.woff2",
    "KaTeX_Caligraphic-Bold.woff2",
    "KaTeX_Caligraphic-Regular.woff2",
    "KaTeX_Fraktur-Bold.woff2",
    "KaTeX_Fraktur-Regular.woff2",
    "KaTeX_Main-Bold.woff2",
    "KaTeX_Main-BoldItalic.woff2",
    "KaTeX_Main-Italic.woff2",
    "KaTeX_Main-Regular.woff2",
    "KaTeX_Math-BoldItalic.woff2",
    "KaTeX_Math-Italic.woff2",
    "KaTeX_SansSerif-Bold.woff2",
    "KaTeX_SansSerif-Italic.woff2",
    "KaTeX_SansSerif-Regular.woff2",
    "KaTeX_Script-Regular.woff2",
    "KaTeX_Size1-Regular.woff2",
    "KaTeX_Size2-Regular.woff2",
    "KaTeX_Size3-Regular.woff2",
    "KaTeX_Size4-Regular.woff2",
    "KaTeX_Typewriter-Regular.woff2",
)

# 允许直接访问的第三方静态资源白名单：路径 -> (磁盘文件名, Content-Type)。
VENDOR_ASSETS: Dict[str, Tuple[str, str]] = {
    "/vendor/telegram-web-app.js": ("telegram-web-app.js", "application/javascript; charset=utf-8"),
    "/vendor/marked.umd.js": ("marked.umd.js", "application/javascript; charset=utf-8"),
    "/vendor/katex.min.js": ("katex.min.js", "application/javascript; charset=utf-8"),
    "/vendor/katex.min.css": ("katex.min.css", "text/css; charset=utf-8"),
    "/vendor/mermaid.min.js": ("mermaid.min.js", "application/javascript; charset=utf-8"),
    "/vendor/xterm.min.js": ("xterm.min.js", "application/javascript; charset=utf-8"),
    "/vendor/xterm.min.css": ("xterm.min.css", "text/css; charset=utf-8"),
    "/vendor/addon-fit.min.js": ("addon-fit.min.js", "application/javascript; charset=utf-8"),
    **{f"/vendor/fonts/{name}": (f"fonts/{name}", "font/woff2") for name in _KATEX_WOFF2_FONTS},
}

# 允许直接访问的 WebUI 前端资源白名单（禁止目录遍历）。
ALLOWED_WORKBENCH_ASSETS = {
    "access-security.js", "telegram-host.js", "mini.js", "mini.css", "ask-form.js",
    "command-series.js", "knowledge.js", "knowledge.css", "appearance.js",
    "branding.js", "branding-settings.js", "branding.css", "logo.svg",
    "composer-controls.js", "reading.css", "chat.js", "chat.css",
    "conversations.js", "conversations.css", "global-search.js", "global-search.css",
    "workbench.js", "workbench.css", "components.js", "page-cache.js",
    "settings.js", "two-factor.js", "data-backups.js", "usage.js",
    "terminal.js", "terminal.css", "design-system.css", "themes.css",
    "theme-presets.js", "theme-settings.js", "ui.js", "input-policy.js",
    "visual-pages.js", "visual-pages.css", "navigation.js", "settings-archive.js",
    "settings-updates.js", "workspace-shell.js", "theme.js", "chat-view.js",
    "workbench-tasks.js", "workbench-files.js", "workbench-models.js",
    "command-output.js", "viewport.js", "history-loader.js",
    "visual-viewer.js", "visual-viewer.css", "workbench-mcp.js",
    "workbench-prompts.js", "workbench-tools.js",
    "chat-media.js", "chat-search.js", "chat-settings-legacy.js", "chat-branching.js",
    "chat-render.js", "chat-rich.js", "chat-voice.js", "chat-uploads.js", "chat-queue.js",
    "chat-stream.js", "chat-history.js", "chat-actions.js",
}

# 静态/vendor 资源的内存缓存：文件未改动时不再读盘、不再重算哈希与压缩。
_ASSET_MEMCACHE: Dict[str, Dict[str, Any]] = {}
_ASSET_MEMCACHE_LOCK = threading.Lock()


def _stat_signature(path: str) -> Optional[tuple]:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _asset_raw_info(name: str):
    path = os.path.join(STATIC_DIR, "assets", os.path.basename(name))
    sig = _stat_signature(path)
    if sig is None:
        return None
    cache_key = "raw:" + name
    with _ASSET_MEMCACHE_LOCK:
        cached = _ASSET_MEMCACHE.get(cache_key)
    if cached and cached["sig"] == sig:
        return cached
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    raw_hash = hashlib.sha256(data).hexdigest()[:16]
    deps: list[str] = []
    if name.endswith(".js"):
        seen_deps: set[str] = set()
        for match in _ASSET_REFERENCE_RE.finditer(data.decode("utf-8", errors="ignore")):
            dep = match.group("path").rsplit("/", 1)[-1]
            if dep != name and dep not in seen_deps:
                seen_deps.add(dep)
                deps.append(dep)
    info = {"sig": sig, "hash": raw_hash, "deps": tuple(deps)}
    with _ASSET_MEMCACHE_LOCK:
        _ASSET_MEMCACHE[cache_key] = info
    return info


def _asset_version(name: str, _seen: set[str] | None = None) -> str:
    info = _asset_raw_info(name)
    if info is None:
        return "missing"
    deps = info["deps"]
    if not deps:
        return info["hash"]
    seen = set(_seen) if _seen else set()
    if name in seen:
        return info["hash"]
    seen.add(name)
    hasher = hashlib.sha256(info["hash"].encode("ascii"))
    for dep in deps:
        hasher.update(b":")
        hasher.update(dep.encode("utf-8"))
        hasher.update(b"=")
        hasher.update(_asset_version(dep, seen).encode("ascii"))
    return hasher.hexdigest()[:16]


def _version_asset_references(body: bytes) -> bytes:
    text = body.decode("utf-8")

    def replace(match: re.Match) -> str:
        path = match.group("path")
        name = path.rsplit("/", 1)[-1]
        return match.group("quote") + path + "?v=" + _asset_version(name) + match.group("quote")

    return _ASSET_REFERENCE_RE.sub(replace, text).encode("utf-8")


def get_workbench_asset_entry(name: str) -> Optional[Tuple[Dict[str, Any], str, str]]:
    """Return (cache_entry, content_type, version) for an allowed workbench asset."""
    asset_path = os.path.join(STATIC_DIR, "assets", name)
    sig = _stat_signature(asset_path)
    if sig is None:
        return None
    cache_key = "asset:" + name
    ver = _asset_version(name)
    with _ASSET_MEMCACHE_LOCK:
        entry = _ASSET_MEMCACHE.get(cache_key)
    if entry is None or entry["sig"] != sig or entry.get("version") != ver:
        try:
            with open(asset_path, "rb") as handle:
                body = handle.read()
        except OSError:
            return None
        if name.endswith(".js"):
            body = _version_asset_references(body)
        entry = {
            "sig": sig,
            "version": ver,
            "body": body,
            "etag": '"' + hashlib.sha256(body).hexdigest() + '"',
            "gzip": None,
        }
        with _ASSET_MEMCACHE_LOCK:
            _ASSET_MEMCACHE[cache_key] = entry
    content_type = (
        "text/javascript; charset=utf-8" if name.endswith(".js")
        else "image/svg+xml" if name.endswith(".svg")
        else "text/css; charset=utf-8"
    )
    return entry, content_type, ver


def get_vendor_asset_entry(path: str) -> Optional[Tuple[Dict[str, Any], str]]:
    """Return (cache_entry, content_type) for a whitelisted vendor asset."""
    filename, content_type = VENDOR_ASSETS[path]
    asset_path = os.path.join(VENDOR_DIR, filename)
    sig = _stat_signature(asset_path)
    if sig is None:
        return None
    cache_key = "vendor:" + filename
    with _ASSET_MEMCACHE_LOCK:
        entry = _ASSET_MEMCACHE.get(cache_key)
    if entry is None or entry["sig"] != sig:
        try:
            with open(asset_path, "rb") as handle:
                body = handle.read()
        except OSError:
            return None
        entry = {
            "sig": sig,
            "body": body,
            "etag": '"' + hashlib.sha256(body).hexdigest() + '"',
            "gzip": None,
        }
        with _ASSET_MEMCACHE_LOCK:
            _ASSET_MEMCACHE[cache_key] = entry
    return entry, content_type


def get_or_compress_asset(entry: Dict[str, Any]) -> bytes:
    with _ASSET_MEMCACHE_LOCK:
        compressed = entry["gzip"]
    if compressed is None:
        compressed = gzip.compress(entry["body"], GZIP_LEVEL)
        with _ASSET_MEMCACHE_LOCK:
            entry["gzip"] = compressed
    return compressed


def render_web_disabled_page(terminal_enabled: bool) -> bytes:
    if terminal_enabled:
        body = (
            '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            '<title>XGent</title><style>'
            ':root{color-scheme:dark}'
            '*{box-sizing:border-box;margin:0;padding:0}'
            'body{height:100%;display:flex;align-items:center;justify-content:center;'
            'background:#17212b;color:#e9edf0;font-family:-apple-system,"Segoe UI",'
            '"PingFang SC","Microsoft YaHei",sans-serif;padding:20px}'
            '.card{background:#1c2733;border:1px solid #2b3a47;border-radius:16px;'
            'padding:40px 32px;width:min(380px,92vw);text-align:center}'
            '.icon{font-size:48px;margin-bottom:16px}'
            '.card h1{font-size:20px;font-weight:600;margin-bottom:8px}'
            '.card .sub{color:#7d8e9e;font-size:13px;line-height:1.6;margin-bottom:24px}'
            '.btn{display:block;width:100%;padding:14px;border:none;border-radius:10px;'
            'background:#5288c1;color:#fff;font-size:15px;font-weight:600;'
            'cursor:pointer;text-decoration:none;transition:background .15s}'
            '.btn:hover{background:#3a6a9e}'
            '</style></head><body><div class="card">'
            '<div class="icon">\U0001f5a5\ufe0f</div>'
            '<h1>XGent 终端</h1>'
            '<p class="sub">Web Chat 未开启。<br>终端已就绪。</p>'
            '<a class="btn" href="/terminal">打开终端</a>'
            '</div></body></html>'
        )
    else:
        body = (
            '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            '<title>XGent</title><style>'
            ':root{color-scheme:dark}'
            '*{box-sizing:border-box;margin:0;padding:0}'
            'body{height:100%;display:flex;align-items:center;justify-content:center;'
            'background:#17212b;color:#e9edf0;font-family:-apple-system,"Segoe UI",'
            '"PingFang SC","Microsoft YaHei",sans-serif;padding:20px}'
            '.card{background:#1c2733;border:1px solid #2b3a47;border-radius:16px;'
            'padding:40px 32px;width:min(380px,92vw);text-align:center}'
            '.icon{font-size:48px;margin-bottom:16px}'
            '.card h1{font-size:20px;font-weight:600;margin-bottom:8px}'
            '.card .sub{color:#7d8e9e;font-size:13px;line-height:1.6;margin-bottom:24px}'
            '</style></head><body><div class="card">'
            '<div class="icon">\U0001f510</div>'
            '<h1>Web 服务未开启</h1>'
            '<p class="sub">请在 Telegram /start \u2192 \U0001f310 Web 里开启 Web Chat 或终端。</p>'
            '</div></body></html>'
        )
    return body.encode("utf-8")


def render_visual_disabled_page() -> bytes:
    body = (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        '<title>XGent · 页面预览</title><style>'
        ':root{color-scheme:dark}*{box-sizing:border-box;margin:0;padding:0}'
        'body{height:100dvh;display:flex;align-items:center;justify-content:center;'
        'background:#111725;color:#e6ebf5;font-family:system-ui,-apple-system,sans-serif;padding:20px}'
        '.card{background:#192133;border:1px solid #2b364a;border-radius:16px;'
        'padding:36px 28px;width:min(380px,92vw);text-align:center}'
        '.card h1{font-size:18px;font-weight:600;margin-bottom:8px}'
        '.card p{color:#a5b3cc;font-size:13px;line-height:1.6}'
        '</style></head><body><div class="card">'
        '<h1>Web 服务未开启</h1>'
        '<p>请在 Telegram /start \u2192 Web 里开启 Web Chat 后再打开页面预览。</p>'
        '</div></body></html>'
    )
    return body.encode("utf-8")
