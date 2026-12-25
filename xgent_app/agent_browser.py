"""Native headless Playwright browser tool (``browse_web``) with SSRF protection.

Handles JS-rendered / SPA web pages that plain HTTP ``fetch_urls`` cannot inspect.
Always launches an isolated headless browser context (never touches user browser
profiles) and blocks private/loopback/metadata IP ranges by default.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import shutil
import socket
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

MAX_SNAPSHOT_CHARS = 16000
MAX_LINKS = 40
DEFAULT_NAV_TIMEOUT_MS = 25000
VALID_BROWSER_ACTIONS = frozenset({"goto", "snapshot", "click", "fill", "wait", "screenshot"})

_CHROMIUM_CANDIDATES = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/opt/google/chrome/google-chrome",
)


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_browser_url(url: str, *, allow_private: bool = False) -> str:
    """Validate URL scheme and guard against SSRF targeting internal/metadata IPs."""
    raw = str(url or "").strip()
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("仅支持合法的 http:// 或 https:// 网址。")
    host = parsed.hostname
    if not host:
        raise ValueError("网址缺少有效主机名。")
    if allow_private:
        return raw
    low = host.casefold()
    if low in {"localhost", "localhost.localdomain", "metadata.google.internal"} or low.endswith(".local"):
        raise ValueError(f"安全限制：禁止浏览内网或本机地址 ({host})。")
    try:
        # Direct IP literal check
        if _is_forbidden_ip(host):
            raise ValueError(f"安全限制：禁止浏览私有/回环/保留 IP ({host})。")
        return raw
    except ValueError as exc:
        if "安全限制" in str(exc):
            raise
    # Resolve hostname and verify every address
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"域名解析失败 ({host}): {exc}") from exc
    if not infos:
        raise ValueError(f"域名解析未返回地址 ({host})。")
    for info in infos:
        ip_str = info[4][0]
        if _is_forbidden_ip(ip_str):
            raise ValueError(f"安全限制：域名 {host} 解析到内网或保留地址 ({ip_str})。")
    return raw


def find_chromium_executable() -> Optional[str]:
    env_bin = os.environ.get("XGENT_CHROMIUM_PATH")
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    for path in _CHROMIUM_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    for name in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


async def run_browser_action(
    *,
    action: str = "goto",
    url: str = "",
    selector: str = "",
    value: str = "",
    wait_ms: int = 1000,
    screenshot_dir: Optional[str | Path] = None,
    allow_private: bool = False,
) -> Dict[str, Any]:
    """Execute a stateless/single-navigation headless browser action cleanly."""
    act = str(action or "goto").strip().lower()
    if act not in VALID_BROWSER_ACTIONS:
        return {
            "success": False,
            "output": f"[browse结果] 不支持的操作 '{act}'，可选: {', '.join(sorted(VALID_BROWSER_ACTIONS))}",
        }
    if not url:
        return {"success": False, "output": "[browse结果] 必须提供目标 url。"}
    try:
        safe_url = validate_browser_url(url, allow_private=allow_private)
    except ValueError as exc:
        return {"success": False, "output": f"[browse结果] {exc}"}

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {
            "success": False,
            "output": "[browse结果] 当前环境未安装 playwright，无法启动无头浏览器（可退回 fetch_urls）。",
        }

    exec_path = find_chromium_executable()
    launch_kwargs: Dict[str, Any] = {
        "headless": True,
        "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
    }
    if exec_path:
        launch_kwargs["executable_path"] = exec_path

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch_kwargs)
            try:
                context = await browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    ignore_https_errors=False,
                )
                page = await context.new_page()
                page.set_default_timeout(DEFAULT_NAV_TIMEOUT_MS)

                # Block SSRF redirects at request level when allow_private is False
                if not allow_private:
                    async def _route_guard(route):
                        req_url = route.request.url
                        if req_url.startswith(("http://", "https://")):
                            try:
                                validate_browser_url(req_url, allow_private=False)
                            except ValueError:
                                await route.abort("blockedbyclient")
                                return
                        await route.continue_()

                    await page.route("**/*", _route_guard)

                await page.goto(safe_url, wait_until="domcontentloaded", timeout=DEFAULT_NAV_TIMEOUT_MS)
                try:
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass

                if act == "click":
                    if not selector:
                        return {"success": False, "output": "[browse结果] click 操作需要提供 selector。"}
                    await page.locator(selector).first.click(timeout=10000)
                    await asyncio.sleep(min(3.0, max(0.2, wait_ms / 1000.0)))
                elif act == "fill":
                    if not selector:
                        return {"success": False, "output": "[browse结果] fill 操作需要提供 selector。"}
                    await page.locator(selector).first.fill(str(value or ""), timeout=10000)
                    await asyncio.sleep(min(2.0, max(0.1, wait_ms / 1000.0)))
                elif act == "wait":
                    if selector:
                        await page.wait_for_selector(selector, timeout=min(20000, max(1000, int(wait_ms))))
                    else:
                        await asyncio.sleep(min(10.0, max(0.1, wait_ms / 1000.0)))
                elif act == "screenshot":
                    out_dir = Path(screenshot_dir) if screenshot_dir else Path(tempfile.gettempdir())
                    out_dir.mkdir(parents=True, exist_ok=True)
                    shot_path = out_dir / f"xgent_browse_{uuid.uuid4().hex[:10]}.png"
                    await page.screenshot(path=str(shot_path), full_page=False)
                    title = await page.title()
                    return {
                        "success": True,
                        "url": page.url,
                        "title": title,
                        "screenshot_path": str(shot_path),
                        "output": f"[browse结果] 截图已保存\n标题: {title}\n网址: {page.url}\n截图路径: {shot_path}",
                    }

                title = await page.title()
                final_url = page.url
                extracted = await page.evaluate(
                    """() => {
                        const text = (document.body && document.body.innerText) ? document.body.innerText : '';
                        const links = Array.from(document.querySelectorAll('a[href]')).slice(0, 40).map(a => ({
                            text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 80),
                            href: a.href
                        })).filter(x => x.href);
                        return { text, links };
                    }"""
                )
                body_text = str(extracted.get("text") or "").strip()
                truncated = len(body_text) > MAX_SNAPSHOT_CHARS
                if truncated:
                    body_text = body_text[:MAX_SNAPSHOT_CHARS] + "\n...[页面正文已截断]"
                links: List[Dict[str, str]] = extracted.get("links") or []
                link_lines = "\n".join(
                    f"- {item['text'] or '(无文本)'}: {item['href']}"
                    for item in links[:MAX_LINKS]
                )
                summary = (
                    f"[browse结果] {act} 成功\n"
                    f"标题: {title}\n"
                    f"最终网址: {final_url}\n"
                    f"\n--- 页面可见文本 ---\n{body_text or '(空)'}"
                )
                if link_lines:
                    summary += f"\n\n--- 页面链接 (前 {min(len(links), MAX_LINKS)} 条) ---\n{link_lines}"
                return {
                    "success": True,
                    "url": final_url,
                    "title": title,
                    "output": summary,
                }
            finally:
                await browser.close()
    except Exception as exc:
        return {
            "success": False,
            "output": f"[browse结果] 浏览器执行失败: {exc}",
        }


__all__ = [
    "VALID_BROWSER_ACTIONS",
    "find_chromium_executable",
    "run_browser_action",
    "validate_browser_url",
]
