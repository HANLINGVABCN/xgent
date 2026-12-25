"""Native headless Playwright browser tool (``browse_web``) with SSRF protection
and optional stateful persistent sessions.

Supports:
- One-shot stateless browsing (default when ``session_id`` is omitted and ``keep_session`` is False)
- Multi-step stateful browsing across turns when ``keep_session=True`` or ``session_id`` is provided
  (preserves cookies, DOM state, forms, and navigation history; idle sessions auto-close after TTL)
- Strict SSRF guard blocking private/loopback/link-local/metadata IP ranges (including redirects)
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import shutil
import socket
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

MAX_SNAPSHOT_CHARS = 16000
MAX_LINKS = 40
DEFAULT_NAV_TIMEOUT_MS = 25000
DEFAULT_SESSION_IDLE_TTL = 300.0
MAX_BROWSER_SESSIONS = 4
VALID_BROWSER_ACTIONS = frozenset({"goto", "snapshot", "click", "fill", "wait", "screenshot", "close"})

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
        if _is_forbidden_ip(host):
            raise ValueError(f"安全限制：禁止浏览私有/回环/保留 IP ({host})。")
        return raw
    except ValueError as exc:
        if "安全限制" in str(exc):
            raise
    try:
        infos = socket.getaddrinfo(
            host,
            parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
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


@dataclass
class _BrowserSession:
    session_id: str
    pw_ctx: Any
    browser: Any
    context: Any
    page: Any
    allow_private: bool
    last_used: float

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.context.close()
        with contextlib.suppress(Exception):
            await self.browser.close()
        with contextlib.suppress(Exception):
            await self.pw_ctx.__aexit__(None, None, None)


class BrowserSessionManager:
    """Manages reusable headless browser sessions with idle TTL and capacity caps."""

    def __init__(
        self,
        *,
        idle_ttl: float = DEFAULT_SESSION_IDLE_TTL,
        max_sessions: int = MAX_BROWSER_SESSIONS,
    ):
        self.idle_ttl = max(10.0, float(idle_ttl))
        self.max_sessions = max(1, int(max_sessions))
        self._sessions: Dict[str, _BrowserSession] = {}
        self._lock = asyncio.Lock()

    async def cleanup_idle(self) -> int:
        now = time.monotonic()
        expired: List[_BrowserSession] = []
        async with self._lock:
            for sid, sess in list(self._sessions.items()):
                if now - sess.last_used >= self.idle_ttl:
                    expired.append(self._sessions.pop(sid))
        for sess in expired:
            await sess.close()
        return len(expired)

    async def close_session(self, session_id: str) -> bool:
        async with self._lock:
            sess = self._sessions.pop(session_id, None)
        if sess is None:
            return False
        await sess.close()
        return True

    async def close_all(self) -> int:
        async with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            await sess.close()
        return len(sessions)

    async def get_or_create(
        self,
        session_id: Optional[str],
        *,
        allow_private: bool = False,
    ) -> _BrowserSession:
        await self.cleanup_idle()
        async with self._lock:
            if session_id and session_id in self._sessions:
                sess = self._sessions[session_id]
                sess.last_used = time.monotonic()
                return sess

        from playwright.async_api import async_playwright

        exec_path = find_chromium_executable()
        launch_kwargs: Dict[str, Any] = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        }
        if exec_path:
            launch_kwargs["executable_path"] = exec_path

        pw_ctx = async_playwright()
        pw = await pw_ctx.__aenter__()
        try:
            browser = await pw.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                viewport={"width": 1280, "height": 800},
                ignore_https_errors=False,
            )
            page = await context.new_page()
            page.set_default_timeout(DEFAULT_NAV_TIMEOUT_MS)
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
        except Exception:
            with contextlib.suppress(Exception):
                await pw_ctx.__aexit__(None, None, None)
            raise

        sid = session_id or f"br_{uuid.uuid4().hex[:10]}"
        sess = _BrowserSession(
            session_id=sid,
            pw_ctx=pw_ctx,
            browser=browser,
            context=context,
            page=page,
            allow_private=allow_private,
            last_used=time.monotonic(),
        )
        evicted: Optional[_BrowserSession] = None
        async with self._lock:
            if len(self._sessions) >= self.max_sessions:
                oldest_id = min(self._sessions, key=lambda k: self._sessions[k].last_used)
                evicted = self._sessions.pop(oldest_id)
            self._sessions[sid] = sess
        if evicted is not None:
            await evicted.close()
        return sess

    def active_session_ids(self) -> List[str]:
        return list(self._sessions.keys())


_SESSION_MANAGER = BrowserSessionManager()


def get_browser_session_manager() -> BrowserSessionManager:
    return _SESSION_MANAGER


async def _run_on_page(
    page: Any,
    *,
    act: str,
    safe_url: str,
    selector: str,
    value: str,
    wait_ms: int,
    screenshot_dir: Optional[str | Path],
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    if safe_url:
        await page.goto(safe_url, wait_until="domcontentloaded", timeout=DEFAULT_NAV_TIMEOUT_MS)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=5000)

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
        sid_line = f"\nsession_id: {session_id}" if session_id else ""
        return {
            "success": True,
            "url": page.url,
            "title": title,
            "session_id": session_id,
            "screenshot_path": str(shot_path),
            "output": f"[browse结果] 截图已保存{sid_line}\n标题: {title}\n网址: {page.url}\n截图路径: {shot_path}",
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
    if len(body_text) > MAX_SNAPSHOT_CHARS:
        body_text = body_text[:MAX_SNAPSHOT_CHARS] + "\n...[页面正文已截断]"
    links: List[Dict[str, str]] = extracted.get("links") or []
    link_lines = "\n".join(
        f"- {item['text'] or '(无文本)'}: {item['href']}"
        for item in links[:MAX_LINKS]
    )
    sid_line = f"\nsession_id: {session_id}（后续可传相同 session_id 复用本页状态，用完可 action=close 关闭）" if session_id else ""
    summary = (
        f"[browse结果] {act} 成功{sid_line}\n"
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
        "session_id": session_id,
        "output": summary,
    }


async def run_browser_action(
    *,
    action: str = "goto",
    url: str = "",
    selector: str = "",
    value: str = "",
    wait_ms: int = 1000,
    screenshot_dir: Optional[str | Path] = None,
    allow_private: bool = False,
    session_id: Optional[str] = None,
    keep_session: bool = False,
) -> Dict[str, Any]:
    """Execute a stateless or persistent-session headless browser action cleanly."""
    act = str(action or "goto").strip().lower()
    if act not in VALID_BROWSER_ACTIONS:
        return {
            "success": False,
            "output": f"[browse结果] 不支持的操作 '{act}'，可选: {', '.join(sorted(VALID_BROWSER_ACTIONS))}",
        }

    sid = str(session_id or "").strip() or None
    if act == "close":
        if not sid:
            closed = await _SESSION_MANAGER.close_all()
            return {"success": True, "output": f"[browse结果] 已关闭全部 {closed} 个持久化浏览器会话。"}
        ok = await _SESSION_MANAGER.close_session(sid)
        return {
            "success": ok,
            "output": f"[browse结果] {'已关闭' if ok else '未找到'}浏览器会话 {sid}。",
        }

    safe_url = ""
    if url:
        try:
            safe_url = validate_browser_url(url, allow_private=allow_private)
        except ValueError as exc:
            return {"success": False, "output": f"[browse结果] {exc}"}
    elif not sid:
        return {"success": False, "output": "[browse结果] 首次浏览必须提供目标 url，或传入已存在的 session_id。"}

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {
            "success": False,
            "output": "[browse结果] 当前环境未安装 playwright，无法启动无头浏览器（可退回 fetch_urls）。",
        }

    # Persistent reusable session mode
    if sid or keep_session:
        try:
            sess = await _SESSION_MANAGER.get_or_create(sid, allow_private=allow_private)
            sess.last_used = time.monotonic()
            return await _run_on_page(
                sess.page,
                act=act,
                safe_url=safe_url,
                selector=selector,
                value=value,
                wait_ms=wait_ms,
                screenshot_dir=screenshot_dir,
                session_id=sess.session_id,
            )
        except Exception as exc:
            return {"success": False, "output": f"[browse结果] 浏览器会话执行失败: {exc}"}

    # Stateless one-shot mode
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
                return await _run_on_page(
                    page,
                    act=act,
                    safe_url=safe_url,
                    selector=selector,
                    value=value,
                    wait_ms=wait_ms,
                    screenshot_dir=screenshot_dir,
                )
            finally:
                await browser.close()
    except Exception as exc:
        return {"success": False, "output": f"[browse结果] 浏览器执行失败: {exc}"}


__all__ = [
    "BrowserSessionManager",
    "DEFAULT_SESSION_IDLE_TTL",
    "MAX_BROWSER_SESSIONS",
    "VALID_BROWSER_ACTIONS",
    "find_chromium_executable",
    "get_browser_session_manager",
    "run_browser_action",
    "validate_browser_url",
]
