"""Web Chat 的 ASGI HTTP / WebSocket 服务（Starlette + Uvicorn）。

线程与异步模型：
  - PTB 的 asyncio 事件循环跑对话核心与数据库逻辑
  - Uvicorn 独立事件循环线程运行 Starlette ASGI 应用：
      * /api/stream 与 /api/term/output 为原生异步 StreamingResponse SSE（零线程挂起）
      * /api/term/ws 为原生异步全双工 WebSocket 终端（双向按键/调整尺寸零轮询）
      * 其余 HTTP 接口保留原有同步业务契约并在线程池执行，大文件上传采用惰性流式读取
  - 两边通过 WebOutbox、TerminalManager 与 run_coroutine_threadsafe 安全通信

安全基线保持不变：
未设密码拒绝启动、默认只绑 127.0.0.1、认证前限制请求体大小、同源 CSRF / WS Origin
校验、限速不信任 X-Forwarded-For（proxy_headers=False）、不发 CORS 头。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import socket
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, Callable, Dict, List, Optional, Tuple

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from xgent_app import web_auth
from xgent_app import web_terminal
from xgent_app.output_archive import OutputArchiveError, read_output_page
from xgent_app.workbench import WorkbenchError
from xgent_app.web_two_factor import TwoFactorError
from xgent_app.web_bridge import MEDIA_TOKEN_REGISTRY, WebOutbox, build_web_conversation_objects
from xgent_app.file_transfers import FileTransfers, TransferError

logger = logging.getLogger(__name__)

# 认证前就要挡住的请求体上限。parse_json 在 /api/login 里跑在认证之前，
# 不限大小的话一个未授权请求就能让工作线程吃满内存。
MAX_REQUEST_BODY = 1 * 1024 * 1024

# Deprecated compatibility constants. Web reception has no Telegram byte cap.
MAX_UPLOAD_BODY_OFFICIAL = 50 * 1024 * 1024
MAX_UPLOAD_BODY_LOCAL_API = 2 * 1024 * 1024 * 1024

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui")
VENDOR_DIR = os.path.join(STATIC_DIR, "vendor")
_ASSET_REFERENCE_RE = re.compile(
    r"(?P<quote>['\"])(?P<path>(?:/assets/|\./)[A-Za-z0-9._-]+\.(?:js|css))(?P=quote)"
)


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
# 允许直接访问的静态资源白名单：路径 -> (磁盘文件名, Content-Type)。
# 只列出这几个固定文件，不做通用目录遍历——避免 /vendor/../xxx 这类路径
# 逃逸到 webui 之外读取任意文件。这几个文件本地自带，纯 Web 模式下不再需要
# 联网拉取 telegram.org / cdn.jsdelivr.net（这两个域名在部分网络环境下访问
# 缓慢甚至超时，之前把它们当阻塞 <script> 直接写在 <head> 里，会让整个页面
# 卡在资源加载上迟迟不能渲染——这就是"访问网页端慢死"的根因）。
VENDOR_ASSETS: Dict[str, Any] = {
    "/vendor/telegram-web-app.js": ("telegram-web-app.js", "application/javascript; charset=utf-8"),
    "/vendor/marked.umd.js": ("marked.umd.js", "application/javascript; charset=utf-8"),
    "/vendor/xterm.min.js": ("xterm.min.js", "application/javascript; charset=utf-8"),
    "/vendor/xterm.min.css": ("xterm.min.css", "text/css; charset=utf-8"),
    "/vendor/addon-fit.min.js": ("addon-fit.min.js", "application/javascript; charset=utf-8"),
}

# SSE 心跳间隔。低于常见反代的 60s 空闲超时。
SSE_HEARTBEAT_SECONDS = 10.0

# 2FA policy（auth_version）的进程内缓存 TTL。policy 只在两步验证
# 设置变更 / 改密时变化；这些路径都会立刻刷新或失效缓存，TTL 只是兜底。
# 没有这层缓存时，每个请求（乃至 SSE 的每一帧）都要 run_coroutine_threadsafe
# 往事件循环排队一次 + 读一次库——对话流式输出期间这会直接把设置请求挤到超时。
AUTH_POLICY_CACHE_SECONDS = 10.0

# SSE 循环里的鉴权复检间隔。建立连接时已完整鉴权过，之后按间隔复查即可；
# 逐帧鉴权等于每帧一次事件循环往返。
SSE_AUTH_RECHECK_SECONDS = 10.0

# 文本类响应 gzip 的最小体积与压缩级别。SSE / 媒体 / 已压缩二进制不参与。
GZIP_MIN_BYTES = 1024
GZIP_LEVEL = 6

# 静态/vendor 资源的内存缓存：文件未改动时不再读盘、不再重算哈希与压缩。
_ASSET_MEMCACHE: Dict[str, Dict[str, Any]] = {}
_ASSET_MEMCACHE_LOCK = threading.Lock()

COMPRESSIBLE_TYPE_PREFIXES = ("text/", "application/json", "application/javascript", "image/svg+xml")


def _stat_signature(path: str) -> Optional[tuple]:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


class WebOperationTimeout(TimeoutError):
    """HTTP 等待超时；已请求取消，但已提交的写入不保证回滚。"""


class WebChatConfig:
    """服务运行期需要的一切，由 sections 侧组装后传进来。

    用回调而不是直接 import sections 里的函数：sections 靠共享命名空间加载，
    本模块要保持可独立 import 和单测。
    """

    def __init__(
        self,
        host: str,
        port: int,
        password_hash: str,
        bot_token: str,
        authorized_user_id: int,
        loop: asyncio.AbstractEventLoop,
        submit_message: Callable[[str, WebOutbox], Any],
        read_history: Callable[[int], Any],
        read_settings: Callable[[], Any],
        write_setting: Callable[[str, Any], Any],
        request_stop: Callable[[], None],
        is_busy: Callable[[], bool],
        submit_callback: Optional[Callable[[str, int, WebOutbox], Any]] = None,
        submit_command: Optional[Callable[[str, WebOutbox], Any]] = None,
        submit_upload: Optional[Callable[[str, bytes, str, WebOutbox], Any]] = None,
        upload_body_limit: int | None = None,
        is_terminal_enabled: Optional[Callable[[], bool]] = None,
        is_web_enabled: Optional[Callable[[], bool]] = None,
        media_allowed_roots: Optional[List[str]] = None,
        read_health: Optional[Callable[[], Any]] = None,
        read_history_message: Optional[Callable[[int], Any]] = None,
        read_conversations: Optional[Callable[[], Any]] = None,
        submit_ui_callback: Optional[Callable[[str, int, str, WebOutbox], Any]] = None,
        workbench: Optional[Callable[..., Any]] = None,
        accept_text: Optional[Callable[..., Any]] = None,
        queue_api: Optional[Callable[..., Any]] = None,
        submit_file_batch: Optional[Callable[..., Any]] = None,
        upload_directory: Optional[str] = None,
        file_transfer_directory: Optional[str] = None,
        security_api: Optional[Callable[..., Any]] = None,
        read_branding: Optional[Callable[[], Any]] = None,
        read_settings_revision: Optional[Callable[[], Any]] = None,
        session_secret: Optional[bytes] = None,
        access_api: Optional[Callable[..., Any]] = None,
    ):
        self.accept_text = accept_text
        self.session_secret = session_secret
        self.access_api = access_api
        self.security_api = security_api
        self.read_branding = read_branding
        # 轻量回调：只读外观 revision（一次 DB 读）。/api/config?since= 用它做
        # 未变化短路，避免跨端同步轮询每次都重算完整 settings。
        self.read_settings_revision = read_settings_revision
        self.queue_api = queue_api
        self.workbench = workbench
        self.host = host
        self.port = port
        self.password_hash = password_hash
        self.bot_token = bot_token
        self.authorized_user_id = authorized_user_id
        self.loop = loop
        self.submit_message = submit_message
        # 网页按钮 / 命令路由。可选，保留向后兼容（旧测试构造 WebChatConfig 时不传）。
        self.submit_callback = submit_callback or (lambda *a: None)
        self.submit_ui_callback = submit_ui_callback
        self.submit_command = submit_command or (lambda *a: None)
        # 网页文件上传。可选：旧构造路径不传时回退为占位（没人会调到，因为
        # /api/upload 路由只在 idle 注入了真实回放时才注册语义）。
        self.submit_upload = submit_upload or (lambda *a: None)
        self.submit_file_batch = submit_file_batch
        self.upload_directory = upload_directory
        self.file_transfer_directory = file_transfer_directory
        # Kept for old embedders; disk-backed ingress does not apply Bot limits.
        self.upload_body_limit = int(upload_body_limit) if upload_body_limit is not None else None
        # 终端开关。默认关闭——终端是任意命令执行，必须显式开启。
        self.is_terminal_enabled = is_terminal_enabled or (lambda: False)
        self.is_web_enabled = is_web_enabled or (lambda: True)
        # /api/media/resolve 允许换 token 的根目录白名单（xgent_storage、
        # agent workspace 这类"本应用自己的数据目录"）。由 sections 侧组装
        # 传入：web_server 不 import sections，保持可独立单测的约定。
        self.media_allowed_roots = [str(r) for r in (media_allowed_roots or [])]
        # 分通道健康快照（GET /api/health，需鉴权）。同步回调、不碰事件循环：
        # 这个接口存在的意义就是"事件循环忙住时也能问出状态"，把它做成
        # run_coroutine_threadsafe 就白搭了。
        self.read_health = read_health or (lambda: {})
        self.read_conversations = read_conversations
        self.read_history = read_history
        self.read_history_message = read_history_message
        self.read_settings = read_settings
        self.write_setting = write_setting
        self.request_stop = request_stop
        self.is_busy = is_busy


class _ASGIStreamReader:
    """Lazy synchronous reader backed by an ASGI request.stream() async iterator.

    Reads zero bytes from the socket until a handler actually invokes .read(n),
    preserving pre-auth Content-Length rejection and bounded-memory streaming uploads.
    """

    def __init__(self, aiter: Any, loop: asyncio.AbstractEventLoop, timeout: float = 60.0):
        self._aiter = aiter
        self._loop = loop
        self._timeout = timeout
        self._buf = bytearray()
        self._eof = False

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        while not self._eof and (size < 0 or len(self._buf) < size):
            try:
                chunk = asyncio.run_coroutine_threadsafe(
                    self._aiter.__anext__(), self._loop
                ).result(timeout=self._timeout)
            except StopAsyncIteration:
                self._eof = True
                break
            except Exception:
                self._eof = True
                break
            if chunk:
                self._buf.extend(chunk)
        if size < 0 or len(self._buf) <= size:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out


class _ServerState:
    """ASGI 服务共享状态对象，同时作为 self._httpd 保持既有测试与运维属性契约。"""

    def __init__(
        self,
        *,
        server_address: Tuple[str, int],
        config: WebChatConfig,
        session_key: bytes,
        limiter: Any,
        outbox: WebOutbox,
        shutdown_event: threading.Event,
        file_transfers: FileTransfers,
        sock: Optional[socket.socket] = None,
    ):
        self.server_address = server_address
        self.config = config
        self.session_key = session_key
        self.limiter = limiter
        self.auth_policy_cache = {'lock': threading.Lock(), 'entry': None}
        self.outbox = outbox
        self.shutdown_event = shutdown_event
        self.file_transfers = file_transfers
        self._socket = sock

    def shutdown(self) -> None:
        self.shutdown_event.set()

    def server_close(self) -> None:
        if self._socket is not None:
            with contextlib.suppress(OSError):
                self._socket.close()
            self._socket = None


class _Handler:
    """ASGI 请求上下文处理器（保留原方法名与安全语义以兼容既有单测与回归测试）。"""

    server_version = "XGentWeb/2.0"

    def __init__(
        self,
        server: _ServerState,
        command: str,
        path: str,
        headers: Any,
        client_address: Tuple[str, int],
        rfile: Any = None,
    ):
        self.server = server
        self.command = command
        self.path = path
        self.headers = headers
        self.client_address = client_address
        self.rfile = rfile
        self.close_connection = False
        self._body_consumed = False
        self._response: Optional[Response] = None
        self._access_context = None
        self._pending_device_cookie = None
        self._pending_access_session = None
        self._stream_auth_only = False
        self._authenticated_session_id = None
        self._access_gate = None

    # --- 基础设施 ---

    @property
    def config(self) -> WebChatConfig:
        return self.server.config

    def _client_ip(self) -> str:
        # 只用 TCP 对端地址。X-Forwarded-For 由客户端提供，信它等于让攻击者
        # 每次换一个值就能绕开限速。
        return self.client_address[0] if self.client_address else "unknown"

    def _headers_dict(self) -> Dict[str, str]:
        return {key: value for key, value in self.headers.items()}

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _maybe_gzip(self, body: bytes, content_type: str) -> bytes:
        """对文本类响应按协商压缩。SSE/媒体/已压缩二进制不走这里。"""
        if (len(body) >= GZIP_MIN_BYTES and self._accepts_gzip()
                and content_type.startswith(COMPRESSIBLE_TYPE_PREFIXES)):
            return gzip.compress(body, GZIP_LEVEL)
        return body

    def _drain_access_cookies(self) -> List[Tuple[str, str]]:
        cookies: List[Tuple[str, str]] = []
        value = getattr(self, '_pending_device_cookie', None)
        if value:
            cookies.append((
                'Set-Cookie',
                'xgent_web_device=' + value + '; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax'
                + ('; Secure' if web_auth.is_https_request(self._headers_dict()) else ''),
            ))
            self._pending_device_cookie = None
        value = getattr(self, '_pending_access_session', None)
        if value:
            cookies.append(('Set-Cookie', value))
            self._pending_access_session = None
        return cookies

    def _finish_response(
        self,
        content: Optional[bytes] = b"",
        status: int = 200,
        *,
        content_type: Optional[str] = None,
        headers: Optional[List[Tuple[str, str]]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        if content is None:
            resp = Response(status_code=status)
        else:
            resp = Response(content=content, status_code=status)
            resp.headers["Content-Length"] = str(len(content))
        if content_type is not None:
            resp.headers["Content-Type"] = content_type
        for key, value in (headers or ()):
            if key.lower() == "set-cookie":
                resp.headers.append("Set-Cookie", value)
            else:
                resp.headers[key] = value
        for key, value in (extra_headers or {}).items():
            if key.lower() == "set-cookie":
                resp.headers.append("Set-Cookie", value)
            else:
                resp.headers[key] = value
        for key, value in self._drain_access_cookies():
            resp.headers.append(key, value)
        if status >= 400 and getattr(self, 'command', '') == 'POST':
            self.close_connection = True
            resp.headers["Connection"] = "close"
        self._response = resp

    def _send_json(self, data: Any, status: int = 200,
                   extra_headers: Optional[Dict[str, str]] = None) -> None:
        from .command_output import project_web_payload
        data = project_web_payload(data)
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        payload = self._maybe_gzip(raw, "application/json")
        hdrs: List[Tuple[str, str]] = [
            ("Vary", "Accept-Encoding"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        if payload is not raw:
            hdrs.append(("Content-Encoding", "gzip"))
        self._finish_response(
            payload,
            status=status,
            content_type="application/json; charset=utf-8",
            headers=hdrs,
            extra_headers=extra_headers,
        )

    def _send_html(self, body: bytes, status: int = 200) -> None:
        payload = self._maybe_gzip(body, "text/html")
        hdrs: List[Tuple[str, str]] = [
            ("Cache-Control", "no-cache"),
            ("Vary", "Accept-Encoding"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        if payload is not body:
            hdrs.append(("Content-Encoding", "gzip"))
        # WebApp 需要能被 Telegram 内嵌，所以不发 X-Frame-Options: DENY。
        self._finish_response(
            payload,
            status=status,
            content_type="text/html; charset=utf-8",
            headers=hdrs,
        )

    def _read_json(self, max_bytes: int = MAX_REQUEST_BODY) -> Optional[Dict[str, Any]]:
        """读请求体。超限或格式错误时直接回错误响应并返回 None。"""
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is not None:
            try:
                length = int(raw_cl or 0)
            except (TypeError, ValueError):
                self._send_json({"error": "bad content-length"}, status=400)
                return None
            if length < 0 or length > max_bytes:
                self._send_json({"error": "请求体过大"}, status=413)
                return None
            self._body_consumed = True
            raw = self.rfile.read(length) if (length and self.rfile is not None) else b""
        else:
            self._body_consumed = True
            raw = self.rfile.read(max_bytes + 1) if self.rfile is not None else b""
            if len(raw) > max_bytes:
                self._send_json({"error": "请求体过大"}, status=413)
                return None
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json({"error": "invalid json"}, status=400)
            return None
        return data if isinstance(data, dict) else {}


    def _read_multipart(self) -> Optional[Dict[str, Any]]:
        from .file_ingress import read_multipart
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if length <= 0:
                raise ValueError('缺少有效的 Content-Length')
            self._body_consumed = True
            return read_multipart(self.rfile, length, self.headers.get('Content-Type', ''),
                                  self.config.upload_directory)
        except (ValueError, OSError) as exc:
            self.close_connection = True
            self._send_json({'error': str(exc)}, status=400)
            return None


    # --- 认证 ---

    def _is_authenticated(self) -> bool:
        if self.server.shutdown_event.is_set():  # type: ignore[attr-defined]
            return False
        cookies = web_auth.parse_cookie_header(self.headers.get("Cookie", ""))
        value = cookies.get(web_auth.SESSION_COOKIE_NAME, "")
        if not value:
            return False
        try:
            key = self._session_signing_key() if getattr(getattr(self, 'config', None), 'security_api', None) is not None else self.server.session_key
            managed=getattr(getattr(self,'config',None),'access_api',None) is not None
            cookie_ttl=(web_auth.LEGACY_SESSION_TTL_SECONDS if value.count('.')==1
                        else web_auth.SESSION_MAX_TTL_SECONDS) if managed else web_auth.SESSION_TTL_SECONDS
            # Managed sessions expire in the database; their signed timestamp is
            # renewed on activity. Never bypass signature, device or revocation.
            if not web_auth.verify_session_cookie(key, value,
                    ttl_seconds=cookie_ttl):return False
            if getattr(getattr(self,'config',None),'access_api',None) is not None:
                if not getattr(self,'_access_context',None):return False
                parts=value.split('.')
                if len(parts)==2:
                    # Upgrade an existing valid cookie to a individually revocable session.
                    result=self._access('migrate_session',{'token_hash':hashlib.sha256(value.encode()).hexdigest(),'key_version':hashlib.sha256(key).hexdigest()})
                    if not result['id']:return False
                    self._access_context['session_id']=result['id']
                    self._authenticated_session_id=result['id']
                    self._pending_access_session=web_auth.build_set_cookie(web_auth.make_session_cookie_value(key,session_id=result['id']),
                        secure=web_auth.is_https_request(self._headers_dict()),ttl_seconds=result['ttl_seconds'])
                    return True
                activity=not getattr(self,'_stream_auth_only',False)
                result=self._access('session',{'id':parts[1],'key_version':hashlib.sha256(key).hexdigest(),
                                              'activity':activity,'renew':activity,'issued_at':int(parts[0])})
                if result['valid']:self._authenticated_session_id=parts[1]
                if result['valid'] and result.get('renew'):
                    self._pending_access_session=web_auth.build_set_cookie(web_auth.make_session_cookie_value(key,session_id=parts[1]),
                        secure=web_auth.is_https_request(self._headers_dict()),ttl_seconds=result['ttl_seconds'])
                return result['valid']
            if value.count('.')==2:
                self._authenticated_session_id=value.split('.')[1]
            if value.count('.')==2 and not getattr(self,'_stream_auth_only',False) and time.time()-int(value.split('.')[0])>=web_auth.SESSION_RENEW_INTERVAL_SECONDS:
                self._pending_access_session=web_auth.build_set_cookie(web_auth.make_session_cookie_value(key,session_id=value.split('.')[1]),
                    secure=web_auth.is_https_request(self._headers_dict()))
            return True
        except TwoFactorError:
            return False

    def _security(self, method, action, data, owner=''):
        if self.config.security_api is None:
            if method == 'GET':
                return {'enabled': False, 'auth_version': '', 'recovery_remaining': 0}
            raise TwoFactorError('当前服务未接入两步验证', 503)
        return self._run_coro(self.config.security_api(method, action, data, owner))

    def _auth_policy_cached(self, max_age: float = AUTH_POLICY_CACHE_SECONDS) -> Optional[Dict[str, Any]]:
        """短 TTL 读 2FA policy，省掉每请求一次事件循环往返 + DB 读。"""
        if self.config.security_api is None:
            return {'enabled': False, 'auth_version': '', 'recovery_remaining': 0}
        cache = getattr(self.server, 'auth_policy_cache', None)
        if cache is None:
            return None
        now = time.monotonic()
        with cache['lock']:
            entry = cache['entry']
            if entry is not None and now - entry[0] < max_age:
                return entry[1]
        return None

    def _store_auth_policy(self, policy: Dict[str, Any]) -> None:
        cache = getattr(self.server, 'auth_policy_cache', None)
        if cache is None:
            return
        with cache['lock']:
            cache['entry'] = (time.monotonic(), policy)

    def _invalidate_auth_policy(self) -> None:
        cache = getattr(self.server, 'auth_policy_cache', None)
        if cache is not None:
            with cache['lock']:
                cache['entry'] = None

    def _session_signing_key(self, expected=None):
        if expected is None:
            policy = self._auth_policy_cached()
            if policy is None:
                policy = self._security('GET', 'policy', {})
                self._store_auth_policy(policy)
        else:
            # 安全关键比对（改密/两步验证下发新 cookie 前的版本核对）必须读最新值。
            policy = self._security('GET', 'policy', {})
            self._store_auth_policy(policy)
        version = policy['auth_version']
        if expected is not None and version != expected:
            raise TwoFactorError('安全设置已更新，请重新登录', 409)
        key = self.server.session_key
        return hmac.new(key, ('web-2fa:' + version).encode(), hashlib.sha256).digest() if version else key

    def _login_cookie(self, expected=None):
        key=self._session_signing_key(expected);sid=os.urandom(16).hex();ttl=web_auth.SESSION_TTL_SECONDS
        self._pending_access_session=None
        if self.config.access_api is not None:
            result=self._access('create_session',{'key_version':hashlib.sha256(key).hexdigest()})
            sid=result['id'];ttl=result['ttl_seconds']
            self._access_context['session_id']=sid
        return web_auth.build_set_cookie(web_auth.make_session_cookie_value(key,session_id=sid),
                                         secure=web_auth.is_https_request(self._headers_dict()),ttl_seconds=ttl)

    def _handle_security(self, method, action='status'):
        if not self._require_auth():
            return
        if method == 'POST' and action not in {'setup', 'confirm', 'disable', 'recovery'}:
            self._send_json({'error': '未知安全操作'}, status=404)
            return
        data = self._read_json() if method == 'POST' else {}
        if data is None:
            return
        cookie = web_auth.parse_cookie_header(self.headers.get('Cookie', '')).get(web_auth.SESSION_COOKIE_NAME, '')
        # Renewal changes the signed timestamp, not the authenticated device.
        # Bind a 2FA setup to the stable session so background renewal cannot
        # invalidate the pending confirmation or recovery-code request.
        session_id=getattr(self,'_authenticated_session_id',None)
        owner = hashlib.sha256(('session:'+session_id if session_id else cookie).encode()).hexdigest()
        try:
            result = self._security(method, action, data, owner)
            headers = {'Cache-Control': 'private, no-store'}
            if method == 'POST' and action in {'confirm', 'disable', 'recovery'}:
                # auth_version 刚变化：先失效缓存；下方 _login_cookie 会以最新版本
                # 重新取一次 policy 并回填缓存。
                self._invalidate_auth_policy()
                headers['Set-Cookie'] = self._login_cookie(result.pop('_auth_version', None))
            self._send_json(result, extra_headers=headers)
        except TwoFactorError as exc:
            self._send_json({'error': str(exc)}, status=exc.status, extra_headers={'Cache-Control': 'private, no-store'})

    def _require_auth(self) -> bool:
        if not self._require_service_ready():
            return False
        if self._is_authenticated():
            return True
        self._send_json({"error": "未登录"}, status=401)
        return False

    def _require_service_ready(self) -> bool:
        if not self.server.shutdown_event.is_set():
            return True
        self._send_json({'error': '服务正在重启，请稍后重试'}, status=503,
                        extra_headers={'Retry-After': '1', 'Cache-Control': 'private, no-store'})
        return False

    def _access(self,action,data=None):
        return self._run_coro(self.config.access_api(action,{**(getattr(self,'_access_context',None) or {}),**(data or {})}))

    def _prepare_access(self,path):
        self._access_context=None;self._pending_device_cookie=None;self._pending_access_session=None;self._stream_auth_only=False;self._authenticated_session_id=None
        if self.config.access_api is None or not (path.startswith('/api/') or path in {'/','/terminal','/visual'}):return True
        from .web_access import device_cookie
        cookie=web_auth.parse_cookie_header(self.headers.get('Cookie',''))
        device,new=device_cookie(self.config.session_secret,cookie.get('xgent_web_device',''))
        self._pending_device_cookie=new
        result=self._access('gate',{'peer':self.client_address[0],'device':device,
            'headers':{name:self.headers.get(name,'') for name in ('CF-Connecting-IP','X-Real-IP')},'agent':self.headers.get('User-Agent','')})
        self._access_context={'ip':result['ip'],'device':device,'agent':self.headers.get('User-Agent','')[:512],
                              'session_id':cookie.get(web_auth.SESSION_COOKIE_NAME,'').split('.')[1] if cookie.get(web_auth.SESSION_COOKIE_NAME,'').count('.')==2 else ''}
        self._access_gate=result
        if result['blocked']:
            self._send_json({'error':'此 IP 或设备已封禁，请联系管理员解除'},status=403);return False
        return True

    def _require_same_origin(self) -> bool:
        """所有变更型请求都要过。理由见 web_auth.is_same_origin 的注释。"""
        if web_auth.is_same_origin(
            self.headers.get("Origin", ""),
            self.headers.get("Referer", ""),
            self.headers.get("Host", ""),
        ):
            return True
        self._send_json({"error": "跨站请求被拒绝"}, status=403)
        return False

    def _run_coro(self, coro: Any, timeout: float = 30.0) -> Any:
        """把协程丢回 PTB 的事件循环执行并等结果。"""
        future = asyncio.run_coroutine_threadsafe(coro, self.config.loop)
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError as exc:
            future.cancel()
            raise WebOperationTimeout(
                "请求等待超时，已请求取消；操作可能已完成，请刷新确认后再重试"
            ) from exc

    # --- 路由 ---

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path.startswith('/api/') and not self._require_service_ready():
                return
            if not self._prepare_access(path):return
            if path.startswith("/assets/"):
                self._serve_workbench_asset(path)
            elif path.startswith("/api/workbench/"):
                self._handle_workbench("GET", path[len("/api/workbench/"):])
            elif path == "/api/term/sessions":
                self._handle_term_sessions()
            elif path == "/":
                self._serve_index()
            elif path == "/terminal":
                self._serve_terminal()
            elif path == "/visual":
                self._serve_visual()
            elif path in VENDOR_ASSETS:
                self._serve_vendor_asset(path)
            elif path.startswith("/api/media/"):
                self._handle_media_download(path[len("/api/media/"):])
            elif path == "/api/session":
                self._send_json({"authenticated": self._is_authenticated()}, extra_headers={'Cache-Control': 'private, no-store'})
            elif path == '/api/branding':
                self._handle_read_branding()
            elif path == '/api/security/2fa':
                self._handle_security('GET')
            elif path == '/api/security/access':
                self._handle_access('GET','overview')
            elif path == '/api/queue':
                self._handle_queue('list')
            elif path == '/api/queue/status':
                self._handle_queue('status')
            elif path == "/healthz":
                self._handle_liveness()
            elif path == "/api/health":
                self._handle_health()
            elif path == "/api/history":
                self._handle_history()
            elif path.startswith('/api/file-transfers/status/'):
                self._handle_file_transfer('status', path.rsplit('/', 1)[-1])
            elif path.startswith("/api/history/media/"):
                self._handle_history_media(path[len("/api/history/media/"):])
            elif path == "/api/config":
                self._handle_read_config()
            elif path == "/api/stream":
                self._handle_stream()
            elif path == "/api/events":
                self._handle_events()
            elif path == "/api/term/output":
                self._handle_term_output()
            else:
                self._send_json({"error": "not found"}, status=404)
        except ConnectionError:
            pass
        except WebOperationTimeout as exc:
            self._send_json({"error": str(exc)}, status=504)
        except Exception:
            logger.exception("web GET %s 失败", path)
            with contextlib.suppress(Exception):
                self._send_json({"error": "internal error"}, status=500)

    def do_POST(self) -> None:  # noqa: N802
        self._body_consumed = False
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path.startswith('/api/') and not self._require_service_ready():
                return
            if not self._prepare_access(path):return
            if not self._require_same_origin():
                return
            if path.startswith("/api/workbench/"):
                if path == '/api/workbench/data/import':
                    self._handle_data_import()
                else:
                    self._handle_workbench("POST", path[len("/api/workbench/"):])
            elif path == "/api/login":
                self._handle_login()
            elif path.startswith('/api/security/2fa/'):
                self._handle_security('POST', path[len('/api/security/2fa/'):])
            elif path.startswith('/api/security/access/'):
                self._handle_access('POST',path[len('/api/security/access/'):])
            elif path == "/api/logout":
                self._handle_logout()
            elif path == "/api/chat":
                self._handle_chat()
            elif path in {'/api/queue/cancel', '/api/queue/edit', '/api/queue/resume'}:
                self._handle_queue(path.rsplit('/', 1)[-1])
            elif path in {"/api/upload", "/api/attachments", "/api/server-uploads"}:
                self._handle_upload('server_upload' if path == '/api/server-uploads' else 'attachment')
            elif path == '/api/file-transfers/init':
                self._handle_file_transfer('init')
            elif path.startswith('/api/file-transfers/chunk/'):
                self._handle_file_transfer('chunk', path.rsplit('/', 1)[-1])
            elif path.startswith('/api/file-transfers/complete/'):
                self._handle_file_transfer('complete', path.rsplit('/', 1)[-1])
            elif path == "/api/callback":
                self._handle_callback()
            elif path == "/api/command":
                self._handle_command()
            elif path == "/api/stop":
                self._handle_stop()
            elif path == "/api/output/page":
                self._handle_output_page()
            elif path == "/api/media/resolve":
                self._handle_media_resolve()
            elif path == "/api/config":
                self._handle_write_config()
            elif path == "/api/term/open":
                self._handle_term_open()
            elif path == "/api/term/input":
                self._handle_term_input()
            elif path == "/api/term/resize":
                self._handle_term_resize()
            elif path == "/api/term/close":
                self._handle_term_close()
            else:
                self._send_json({"error": "not found"}, status=404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except WebOperationTimeout as exc:
            self._send_json({"error": str(exc)}, status=504)
        except Exception:
            logger.exception("web POST %s 失败", path)
            with contextlib.suppress(Exception):
                self._send_json({"error": "internal error"}, status=500)

    # --- 处理器 ---

    def _serve_workbench_asset(self, path: str) -> None:
        allowed = {"access-security.js", "telegram-host.js", "mini.js", "mini.css", "ask-form.js", "command-series.js", "knowledge.js", "knowledge.css", "appearance.js", "branding.js", "branding-settings.js", "branding.css", "logo.svg", "composer-controls.js", "reading.css", "chat.js", "chat.css", "conversations.js", "conversations.css", "global-search.js", "global-search.css", "workbench.js", "workbench.css", "components.js", "page-cache.js", "settings.js", "two-factor.js", "data-backups.js", "usage.js", "terminal.js", "terminal.css"}
        allowed.update({"design-system.css", "themes.css", "theme-presets.js", "theme-settings.js", "ui.js", "input-policy.js", "visual-pages.js", "visual-pages.css", "navigation.js", "settings-archive.js", "settings-updates.js", "workspace-shell.js", "theme.js", "chat-view.js", "workbench-tasks.js", "workbench-files.js", "workbench-models.js"})
        name = path.removeprefix("/assets/")
        allowed.add('command-output.js')
        allowed.add('viewport.js')
        allowed.add('history-loader.js')
        allowed.update({'visual-viewer.js', 'visual-viewer.css', 'workbench-mcp.js', 'workbench-prompts.js', 'workbench-tools.js', 'chat-media.js', 'chat-search.js', 'chat-settings-legacy.js', 'chat-branching.js'})
        if name not in allowed:
            self._send_json({"error": "not found"}, status=404)
            return
        asset_path = os.path.join(STATIC_DIR, "assets", name)
        sig = _stat_signature(asset_path)
        if sig is None:
            self._send_json({"error": "asset missing"}, status=404)
            return
        # 处理后的字节 / ETag / gzip 副本按 (mtime_ns, size, transitive_version) 记忆化：
        # 自身或任意被静态 import 的子 JS 变更时自动失效，避免旧父模块引用旧子模块缓存。
        cache_key = "asset:" + name
        ver = _asset_version(name)
        with _ASSET_MEMCACHE_LOCK:
            entry = _ASSET_MEMCACHE.get(cache_key)
        if entry is None or entry["sig"] != sig or entry.get("version") != ver:
            try:
                with open(asset_path, "rb") as handle:
                    body = handle.read()
            except OSError:
                self._send_json({"error": "asset missing"}, status=404)
                return
            if name.endswith(".js"):
                body = _version_asset_references(body)
            entry = {"sig": sig, "version": ver, "body": body,
                     "etag": '"' + hashlib.sha256(body).hexdigest() + '"',
                     "gzip": None}
            with _ASSET_MEMCACHE_LOCK:
                _ASSET_MEMCACHE[cache_key] = entry
        content_type = ('text/javascript; charset=utf-8' if name.endswith('.js') else
                        'image/svg+xml' if name.endswith('.svg') else 'text/css; charset=utf-8')
        query_v = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("v")
        versioned = bool(query_v and query_v[0] == ver)
        cache_control = 'public, max-age=31536000, immutable' if versioned else 'no-cache'
        self._send_cached_bytes(entry, content_type, cache_control)

    def _send_cached_bytes(self, entry: Dict[str, Any], content_type: str, cache_control: str) -> None:
        """按 ETag 协商 + 可选 gzip 发送静态字节。"""
        etag = entry["etag"]
        if self.headers.get('If-None-Match') == etag:
            self._finish_response(
                None,
                status=304,
                headers=[
                    ('ETag', etag),
                    ('Cache-Control', cache_control),
                    ('Vary', 'Accept-Encoding'),
                ],
            )
            return
        payload = entry["body"]
        gzip_body = (len(payload) >= GZIP_MIN_BYTES and self._accepts_gzip()
                     and content_type.startswith(COMPRESSIBLE_TYPE_PREFIXES))
        compressed = None
        if gzip_body:
            with _ASSET_MEMCACHE_LOCK:
                compressed = entry["gzip"]
            if compressed is None:
                compressed = gzip.compress(payload, GZIP_LEVEL)
                with _ASSET_MEMCACHE_LOCK:
                    entry["gzip"] = compressed
        hdrs: List[Tuple[str, str]] = [
            ('ETag', etag),
            ('Cache-Control', cache_control),
            ('Vary', 'Accept-Encoding'),
            ('X-Content-Type-Options', 'nosniff'),
        ]
        if gzip_body and compressed is not None:
            payload = compressed
            hdrs.append(('Content-Encoding', 'gzip'))
        self._finish_response(payload, status=200, content_type=content_type, headers=hdrs)

    def _handle_workbench(self, method: str, resource: str) -> None:
        if not self._require_auth() or not self._require_web_enabled(): return
        from xgent_app.knowledge import MAX_DOCUMENT_BYTES
        # JSON can expand control characters sixfold; document bytes are checked again by the store.
        maximum = MAX_DOCUMENT_BYTES * 6 + 4096 if resource in {'skills/update','memories/update'} else MAX_REQUEST_BODY
        data = self._read_json(maximum) if method == 'POST' else {
            k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}
        if data is None: return
        if not isinstance(data, dict):
            self._send_json({'error': 'JSON object required'}, status=400); return
        try:
            # Capture the live cursor BEFORE querying persisted history. Every change
            # after this watermark is replayable even when DB/HTTP reads are slow.
            live = self.server.outbox.snapshot() if method == 'GET' and resource == 'history' else None
            if self.config.workbench is not None:
                result = self._run_coro(self.config.workbench(method, resource, data), timeout=120 if resource in {'conversations/export', 'usage/export', 'mcp/test', 'mcp/call', 'mcp/refresh'} else 45)
                from .visual_pages import VisualSourceDownload
                if isinstance(result,VisualSourceDownload):
                    self._serve_media_file(str(result.path),result.filename,result.mime_type)
                    return
                from .conversation_export import ConversationDownload
                if isinstance(result, ConversationDownload):
                    if result.content is not None:
                        self._send_bytes_download(result.content, result.filename, result.mime_type)
                    else:
                        self._serve_media_file(str(result.path), result.filename, result.mime_type)
                    return
                from .data_operations import BackupDownload
                if isinstance(result, BackupDownload):
                    self._serve_media_file(str(result.path), result.path.name, 'application/zip')
                    return
                from .attachment_version_api import VersionDownload
                if isinstance(result, VersionDownload):
                    self._send_version_download(result)
                    return
            elif method == 'GET' and resource == 'bootstrap':
                result = {'settings': self._run_coro(self.config.read_settings()), 'commands': [],
                          'capabilities': {}, 'timezone': 'Asia/Shanghai'}
            elif method == 'GET' and resource == 'history':
                # Older embeddings/test fixtures can still use the new shell without admin APIs.
                history = self._run_coro(self.config.read_history(50))
                result = {'messages': history, 'next_cursor': None,
                          'ui_generation': getattr(history, 'generation', None),
                          'ui_tombstones': getattr(history, 'tombstones', []),
                          'busy': self.config.is_busy()}
            else:
                raise WorkbenchError('此服务尚未提供该管理功能', 503)
            if live is not None and not data.get('before') and not data.get('after'):
                if self.server.outbox.snapshot()['epoch'] != live['epoch']:
                    raise WorkbenchError('对话已清空或切换，请重新同步', 409)
                if data.get('anchor'):
                    # Anchored history views still need the live watermark so SSE/polling
                    # can advance cleanly without entering a resync loop, while keeping
                    # out-of-window in-flight frames out of the past slice.
                    result['live'] = {'epoch': live['epoch'], 'cursor': live['cursor'], 'frames': []}
                else:
                    finalized = {mid for item in result.get('messages', [])
                                 if item.get('web_live', {}).get('epoch') == live['epoch']
                                 for mid in item['web_live']['message_ids']}
                    live['frames'] = [frame for frame in live['frames'] if frame.get('message_id') not in finalized
                                      and (not result.get('conversation_id') or frame.get('conversation_id') == result['conversation_id'])]
                    result['live'] = live
                    result['busy'] = bool(result.get('busy') or live['frames'])
            if method == 'GET' and resource == 'history':
                result['queue_enabled'] = self.config.accept_text is not None
            if resource == 'bootstrap':
                result['capabilities'].update(terminal=self.config.is_terminal_enabled(),
                                               terminal_supported=web_terminal.is_terminal_supported())
            if method == 'POST' and resource == 'password':
                # 改密会撤销全部会话（auth_version 更新）：立即失效 policy 缓存。
                self._invalidate_auth_policy()
            self._send_json(result, extra_headers={'Cache-Control': 'private, no-store'})
        except WorkbenchError as exc:
            self._send_json({'error': str(exc)}, status=exc.status)
        except WebOperationTimeout: raise
        except Exception:
            # Do not echo provider credentials or imported config through exceptions/logs.
            logger.warning('workbench operation failed: %s %s', method, resource)
            self._send_json({'error': '操作失败，请检查配置或稍后重试；写入结果可在对应列表确认'}, status=500)

    def _serve_index(self) -> None:
        if not self.config.is_web_enabled():
            term_on = self.config.is_terminal_enabled()
            if term_on:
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
            self._send_html(body.encode('utf-8'))
            return
        index_path = os.path.join(STATIC_DIR, "index.html")
        try:
            with open(index_path, "rb") as handle:
                body = handle.read()
        except OSError:
            self._send_html(b"<h1>webui/index.html missing</h1>", status=500)
            return
        self._send_html(_version_asset_references(body))

    def _handle_login(self) -> None:
        ip = self._client_ip()
        limiter = self.server.limiter  # type: ignore[attr-defined]
        if self.config.access_api is not None:
            ip=self._access_context['ip'];wait=self._access_gate['wait']
            if wait:
                self._send_json({'error':f'连续认证失败，请 {wait} 秒后再试','retry_after':wait},status=429,extra_headers={'Retry-After':str(wait)});return
        elif limiter.is_locked(ip):
            self._send_json(
                {"error": f"尝试次数过多，请 {limiter.retry_after(ip)} 秒后再试"},
                status=429,
                extra_headers={"Retry-After": str(limiter.retry_after(ip))},
            )
            return

        data = self._read_json()
        if data is None:
            return

        authenticated = False
        telegram_authenticated = False
        if data.get('challenge_id'):
            try:
                result = self._security('POST', 'login_finish', data, ip)
                cookie = self._login_cookie(result.pop('_auth_version', None))
            except TwoFactorError as exc:
                if self.config.access_api is not None and exc.status in {400,401}:
                    self._access_login_failure();return
                limiter.record_failure(ip)
                self._send_json({'error': str(exc)}, status=exc.status, extra_headers={'Cache-Control': 'private, no-store'})
                return
            limiter.record_success(ip)
            self._send_json({'ok': True}, extra_headers={'Set-Cookie': cookie, 'Cache-Control': 'private, no-store'})
            return

        # 路径一：Telegram WebApp 免密登录。initData 由 Telegram 用 bot token
        # 签名，校验通过再比对 user.id 等价于 check_authorized_user_middleware。
        init_data = str(data.get("init_data") or "")
        if init_data:
            parsed = web_auth.verify_telegram_init_data(init_data, self.config.bot_token)
            user_id = web_auth.init_data_user_id(parsed)
            if user_id is not None and user_id == self.config.authorized_user_id:
                authenticated = True
                telegram_authenticated = True
            else:
                logger.warning("web 登录：initData 校验失败或用户不匹配 (ip=%s)", ip)

        # 路径二：密码。
        if not authenticated:
            password = str(data.get("password") or "")
            if password and web_auth.verify_password(password, self.config.password_hash):
                authenticated = True

        if not authenticated:
            if self.config.access_api is not None:
                self._access_login_failure();return
            limiter.record_failure(ip)
            self._send_json({"error": "认证失败"}, status=401)
            return

        # Signed Telegram identity is the explicitly trusted exemption. A
        # password or a caller-supplied flag alone cannot use this path.
        try:
            expected = None
            if not telegram_authenticated and self.config.security_api is not None:
                result = self._security('POST', 'login_start', {'password_hash': self.config.password_hash}, ip)
                if result.get('requires_2fa'):
                    self._send_json(result, extra_headers={'Cache-Control': 'private, no-store'})
                    return
                expected = result.get('_auth_version')
            cookie = self._login_cookie(expected)
        except TwoFactorError as exc:
            self._send_json({'error': str(exc)}, status=exc.status)
            return

        limiter.record_success(ip)
        self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie})

    def _handle_logout(self) -> None:
        self._pending_access_session=None
        if self.config.access_api is not None:self._access('logout',{'id':self._access_context.get('session_id','')})
        self._send_json({"ok": True}, extra_headers={"Set-Cookie": web_auth.build_clear_cookie()})

    def _access_login_failure(self):
        result=self._access('failure')
        if result['blocked']:self._send_json({'error':'连续认证失败，IP 和设备已封禁'},status=403)
        elif result['wait']:self._send_json({'error':f'连续认证失败，请 {result["wait"]} 秒后再试','retry_after':result['wait']},status=429,extra_headers={'Retry-After':str(result['wait'])})
        else:self._send_json({'error':'认证失败'},status=401)

    def _handle_access(self,method,action):
        if not self._require_auth():return
        if self.config.access_api is None:
            self._send_json({'error':'访问安全管理未启用'},status=503);return
        data={} if method=='GET' else self._read_json()
        if data is None:return
        try:
            result=self._access(action,{**data,'key_version':hashlib.sha256(self._session_signing_key()).hexdigest(),'session_id':self._access_context['session_id']})
            self._send_json(result,extra_headers={'Cache-Control':'private, no-store'})
        except ValueError as exc:self._send_json({'error':str(exc)},status=400)

    def _handle_liveness(self) -> None:
        """GET /healthz —— 不鉴权，只回 {"ok": true}。

        给 nginx / PM2 / 外部探针用。**刻意什么都不暴露**：降级状态属于侦查
        情报，探活只需要区分"端口通不通"。这个接口本身就是那次 502 缺失的东西
        ——有它就能一眼分清"进程死了"和"进程活着但 TG 断了"。

        必须是同步的、不碰事件循环：探活在循环忙住时也得能回答。
        """
        self._send_json({"ok": True})

    def _handle_health(self) -> None:
        """GET /api/health —— 需鉴权的分通道健康详情。

        与 /healthz 分开是刻意的：队列深度、熔断状态、待发条数会告诉未登录的
        探测者"这台机器正在瘸腿"，属于侦查情报。错误串在 sections 侧已过
        redact_sensitive_text（provider 报错里带 key）。
        """
        if not self._require_auth():
            return
        try:
            payload = self.config.read_health() or {}
        except Exception:  # noqa: BLE001 —— 健康接口自己不能把 500 抛出去
            logger.exception("读取健康状态失败")
            payload = {"error": "health unavailable"}
        self._send_json(payload)

    def _handle_history(self) -> None:
        if not self._require_auth():
            return
        if not self._require_web_enabled():
            return
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            limit_val = int((query.get("limit") or ["0"])[0])
        except ValueError:
            limit_val = 0
        limit = limit_val if limit_val > 0 else 1000000
        cid = (query.get('conversation_id') or [None])[0]
        options = {'conversation_id': cid} if cid and self.config.read_conversations is not None else {}
        messages = self._run_coro(self.config.read_history(limit, **options))
        self._send_json(
            {"messages": messages, "busy": bool(self.config.is_busy()),
             "conversation_id": getattr(messages, "conversation_id", None),
             "ui_generation": getattr(messages, "generation", None),
             "ui_tombstones": getattr(messages, "tombstones", [])},
            extra_headers={"Cache-Control": "no-store"},
        )

    def _handle_history_media(self, reference: str) -> None:
        if not self._require_auth() or not self._require_web_enabled():
            return
        match = re.fullmatch(r"([1-9]\d{0,18})/(\d{1,19})", reference)
        if (not match or int(match[1]) > 2**63 - 1
                or self.config.read_history_message is None):
            self._send_json({"error": "附件关联不存在"}, status=404)
            return
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        cid = (query.get('conversation_id') or [None])[0]
        options = {'conversation_id': cid} if cid and self.config.read_conversations is not None else {}
        message = self._run_coro(self.config.read_history_message(int(match[1]), **options))
        media = message.get("media", []) if message else []
        index = int(match[2])
        if index >= len(media):
            self._send_json({"error": "附件关联不存在或记忆已清空"}, status=404)
            return
        item = media[index]
        if item.get("error") or not item.get("path"):
            self._send_json({"error": item.get("error") or "附件不可用"}, status=404)
            return
        self._serve_media_file(item["path"], item["filename"], item["mime_type"])

    def _handle_read_config(self) -> None:
        if not self._require_auth():
            return
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        since = (query.get('since') or [None])[0]
        if since is not None and self.config.read_settings_revision is not None:
            # 跨端同步轮询：revision 未变就只回几十字节，不重算完整 settings。
            try:
                revision = self._run_coro(self.config.read_settings_revision(), timeout=15)
            except WebOperationTimeout:
                raise
            if str(revision) == since:
                self._send_json({'revision': revision, 'unchanged': True},
                                extra_headers={'Cache-Control': 'no-store'})
                return
        self._send_json(self._run_coro(self.config.read_settings()))

    def _handle_read_branding(self) -> None:
        # Public login appearance is an explicit allowlist, not general config.
        from .web_branding import DEFAULT_BRANDING, saved_branding, public_branding
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if query.get('library') == ['1'] and not self._require_auth():
            return
        result = self._run_coro(self.config.read_branding()) if self.config.read_branding else {}
        revision = int(result.get('revision') or 0)
        if query.get('revision') == [str(revision)]:
            self._send_json({'revision': revision, 'unchanged': True}, extra_headers={'Cache-Control': 'no-store'})
            return
        branding = saved_branding(result.get('branding', DEFAULT_BRANDING))
        if not self._is_authenticated():
            branding = public_branding(branding)
        payload = {'revision': revision, 'branding': branding}
        # ETag 跟随 revision：给反代/协程方一个协商锚点。浏览器侧该接口刻意
        # no-store（跨端新鲜度靠 ?revision= 短路），所以这里不依赖 304 协商。
        extra = {'Cache-Control': 'no-store'}
        if revision:
            extra['ETag'] = f'"branding-{revision}"'
        self._send_json(payload, extra_headers=extra)

    def _handle_write_config(self) -> None:
        if not self._require_auth():
            return
        from .web_branding import MAX_BRANDING_REQUEST
        data = self._read_json(MAX_BRANDING_REQUEST)
        if data is None:
            return
        values = data.get("values")
        if isinstance(values, dict):
            # 批量字号保存：一次往返写完，只回最后一次全量 settings。
            result: Any = {}
            try:
                for key, value in values.items():
                    result = self._run_coro(self.config.write_setting(str(key), value))
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
            if not result:
                self._send_json({"error": "缺少 key"}, status=400)
                return
            # 平铺返回（values/revision 在顶层），前端 accept() 直接应用；
            # 保留 settings 键兼容旧读取方。
            self._send_json({"ok": True, **result, "settings": result})
            return
        key = str(data.get("key") or "")
        if not key:
            self._send_json({"error": "缺少 key"}, status=400)
            return
        try:
            result = self._run_coro(self.config.write_setting(key, data.get("value")))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        self._send_json({"ok": True, **result, "settings": result})

    def _conversation_arguments(self, data, *, background=False, allow_new=False):
        if self.config.read_conversations is None:
            return {}
        cid = str(data.get('conversation_id') or '')
        token = data.get('new_conversation')
        if token is not None:
            if (not allow_new or cid or data.get('generation') is not None
                    or not isinstance(token, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', token)):
                self._send_json({'error': '新对话草稿标识或目标无效；输入未发送。'}, status=400)
                return None
            return {'new_conversation': token, 'group_id': data.get('group_id') or 'ungrouped'}
        if not cid:
            state = self._run_coro(self.config.read_conversations())
            self._send_json({'error': '缺少目标会话；输入未发送。',
                             'current_chat_id': state['current_chat_id']}, status=409)
            return None
        # The scoped entry checks existence, archive state and generation. The
        # shared default selection is not a tab's admission requirement.
        return {'conversation_id': cid}

    def _handle_chat(self) -> None:
        if not self._require_auth():
            return
        if not self._require_web_enabled():
            return
        data = self._read_json()
        if data is None:
            return
        options = self._conversation_arguments(data, allow_new=self.config.accept_text is not None)
        if options is None:
            return
        text = str(data.get("text") or "").strip()
        if not text:
            self._send_json({"error": "消息不能为空"}, status=400)
            return

        if self.config.accept_text is not None:
            request_id = data.get('request_id')
            if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', request_id)):
                self._send_json({'error': '无效的请求标识'}, status=400)
                return
            try:
                generation = data.get('generation')
                if generation is not None and type(generation) is not int:
                    raise ValueError('无效的上下文版本')
                result = self._run_coro(self.config.accept_text(text, request_id=request_id, generation=generation, **options))
            except ValueError as exc:
                self._send_json({'error': str(exc)}, status=409)
                return
            self._send_json(result)
            return

        # 全局对话锁被占用时直接拒绝，语义与 Telegram 侧的"仍在处理"一致。
        if self.config.is_busy():
            self._send_json({"error": "系统仍在处理上一个请求，请稍后再发送"}, status=409)
            return

        outbox = self.server.outbox  # type: ignore[attr-defined]
        # submit_message 只负责把任务丢进事件循环，不等对话跑完——一轮 Agent
        # 对话可能跑好几分钟，HTTP 请求不能挂在那里。
        self.config.submit_message(text, outbox, **options)
        self._send_json({"ok": True})

    def _handle_queue(self, action):
        if not self._require_auth() or not self._require_web_enabled():
            return
        if self.config.queue_api is None:
            self._send_json({'error': '消息队列未启用'}, status=404)
            return
        if action in {'list', 'status'}:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            data = {key: values[0] for key, values in query.items()}
        else:
            data = self._read_json()
            if data is None:
                return
        cid = data.get('conversation_id')
        if not isinstance(cid, str) or not cid:
            self._send_json({'error': '缺少会话'}, status=400)
            return
        request_id = data.get('request_id')
        if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', request_id)):
            self._send_json({'error': '无效的请求标识'}, status=400)
            return
        try:
            result = self._run_coro(self.config.queue_api(action, cid, data))
        except ValueError as exc:
            self._send_json({'error': str(exc), 'code': getattr(exc, 'code', 'conflict')}, status=409)
            return
        self._send_json(result)

    def _send_bytes_download(self, content: bytes, filename: str, mime_type: str):
        self._finish_response(
            content,
            status=200,
            content_type=mime_type,
            headers=[
                ('Content-Disposition', "attachment; filename*=UTF-8''" + urllib.parse.quote(filename, safe='')),
                ('Cache-Control', 'private, no-store'),
                ('X-Content-Type-Options', 'nosniff'),
                ('Content-Security-Policy', "default-src 'none'; sandbox"),
            ],
        )

    def _send_version_download(self, result):
        # Serve the bytes already checksum-verified under the version lock, not
        # a path that may have changed after authorization. Active HTML/SVG is attachment-only.
        inline = result.inline and result.mime_type.startswith('image/') and result.mime_type != 'image/svg+xml'
        self._finish_response(
            result.content,
            status=200,
            content_type=result.mime_type,
            headers=[
                ('Content-Disposition', ('inline' if inline else 'attachment') + "; filename*=UTF-8''" + urllib.parse.quote(result.filename, safe='')),
                ('Cache-Control', 'private, no-store'),
                ('X-Content-Type-Options', 'nosniff'),
                ('Content-Security-Policy', "default-src 'none'; sandbox"),
            ],
        )

    def _handle_file_transfer(self, action, identifier=None):
        if not self._require_auth() or not self._require_web_enabled():
            return
        if self.config.submit_file_batch is None:
            self._send_json({'error': '文件分块上传未启用'}, status=404)
            return
        store = self.server.file_transfers
        try:
            if action == 'init':
                data = self._read_json()
                if data is None or self._conversation_arguments(data, allow_new=True) is None:
                    return
                result = store.begin(data)
            elif action == 'status':
                result = store.status(identifier)
            elif action == 'chunk':
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                length = int(self.headers.get('Content-Length') or 0)
                index = int(query.get('index', ['-1'])[0])
                offset = int(query.get('offset', ['-1'])[0])
                self._body_consumed = True
                result = store.append(identifier, index, offset, self.rfile, length)
            else:
                # Complete is short: hashing, original backups and conversation
                # admission happen off this request. Polling never waits for AI.
                data = self._read_json()
                if data is None:
                    return
                result = store.complete(identifier, lambda files, mode, cid:
                    self.config.submit_file_batch(files, mode, self.server.outbox,
                        **({'new_conversation': files['new_conversation'], 'group_id': files.get('group_id') or 'ungrouped'}
                           if files.get('new_conversation') else {'conversation_id': cid})))
            self._send_json(result, extra_headers={'Cache-Control': 'private, no-store'})
        except (TransferError, ValueError, OSError) as exc:
            if action == 'chunk':
                self.close_connection = True
            disk_full = isinstance(exc, OSError) and exc.errno == 28
            error = '服务器磁盘空间不足，已传分块保留，请释放空间后重试。' if disk_full else str(exc)
            self._send_json({'error': error}, status=507 if disk_full else getattr(exc, 'status', 400))

    def _handle_data_import(self):
        if not self._require_auth() or not self._require_web_enabled():
            return
        if self.config.workbench is None:
            self._send_json({'error':'数据恢复未启用'},status=404)
            return
        batch = self._read_multipart()
        if batch is None:
            return
        handed_off = False
        try:
            if len(batch['files']) != 1 or batch.get('text') not in {'confirm-instance-restore', 'scan-instance-backup'}:
                raise WorkbenchError('请选择一个实例压缩包进行扫描。')
            item = batch['files'][0]
            result = self._run_coro(self.config.workbench('POST','data/import',{
                '_bundle_path':item['path'],'confirm_secrets':True,
                '_source_name':item.get('name') or item.get('filename'),
                'request_id':batch.get('request_id') or batch.get('idempotency_key'),
                '_temporary':batch['_temporary'],
            }),timeout=45)
            handed_off = True
            self._send_json(result)
        except WorkbenchError as exc:
            self._send_json({'error':str(exc)},status=exc.status)
        finally:
            if not handed_off:
                batch['_temporary'].cleanup()

    def _handle_upload(self, mode='attachment') -> None:
        """Accept a disk-backed batch; HTTP confirms durable association, not AI completion."""
        if not self._require_auth():
            return
        if not self._require_web_enabled():
            return
        data = self._read_multipart()
        if data is None:
            return

        handed_off = False
        try:
            options = self._conversation_arguments(data, allow_new=self.config.submit_file_batch is not None)
            if options is None:
                return
            outbox = self.server.outbox
            if self.config.submit_file_batch is not None:
                receipt = self.config.submit_file_batch(data, mode, outbox, **options)
                handed_off = True
            else:
                # Compatibility for embedded callers using the original callback.
                if len(data['files']) != 1 or mode != 'attachment':
                    self._send_json({'error': '服务未提供批量文件处理'}, status=409)
                    return
                item = data['files'][0]
                with open(item['path'], 'rb') as handle:
                    receipt = self.config.submit_upload(item['filename'], handle.read(), data['text'], outbox, **options)
        finally:
            if not handed_off:
                data['_temporary'].cleanup()
        from concurrent.futures import Future
        if isinstance(receipt, Future):
            try:
                result = receipt.result(timeout=45)
            except FutureTimeoutError:
                self._send_json({'error': '附件接收仍未确认，请刷新核对后重试。'}, status=504)
                return
            self._send_json(result, status=200 if result.get('ok') else 409)
        else:
            self._send_json({"ok": True})

    def _handle_stop(self) -> None:
        if not self._require_auth():
            return
        if not self._require_web_enabled():
            return
        if self.config.read_conversations is None:
            self.config.request_stop()
            self._send_json({'ok': True})
            return
        data = self._read_json()
        if data is None:
            return
        if data.get('phase_ref'):
            from .stop_targets import active_target
            if not active_target(data.get('run_id'),data['phase_ref']):
                self._send_json({'error':'本阶段已结束，停止按钮已失效'},status=409);return
        try:
            accepted = self._run_coro(self.config.request_stop(data.get('run_id'), data.get('conversation_id')))
        except ValueError as exc:
            self._send_json({'error': str(exc)}, status=409)
            return
        self._send_json({'ok': bool(accepted)}, status=200 if accepted else 409)

    def _handle_callback(self) -> None:
        """网页内联按钮点击。复用 Telegram 的回调路由，结果经 SSE 推回。"""
        if not self._require_auth():
            return
        if not self._require_web_enabled():
            return
        data = self._read_json()
        if data is None:
            return
        options = self._conversation_arguments(data, background=str(data.get('callback_data') or '').startswith('act_stop_generation'))
        if options is None:
            return
        request_id = data.get('request_id')
        if request_id is not None:
            if not isinstance(request_id,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}',request_id):
                self._send_json({'error':'无效的操作标识'},status=400)
                return
            options['request_id'] = request_id
        outbox = self.server.outbox  # type: ignore[attr-defined]
        if any(key in data for key in ('ui_message_id', 'revision', 'button_id')):
            ui_message_id = data.get('ui_message_id')
            revision = data.get('revision')
            button_id = data.get('button_id')
            if (not isinstance(ui_message_id, str) or not re.fullmatch(r'[a-f0-9]{32}', ui_message_id)
                    or type(revision) is not int or not 0 < revision < 2**63
                    or not isinstance(button_id, str) or not re.fullmatch(r'\d{1,5}:\d{1,5}', button_id)):
                self._send_json({'error': '菜单关联无效，请重新打开菜单。'}, status=400)
                return
            if self.config.submit_ui_callback is None:
                self._send_json({'error': '菜单已失效，请重新打开菜单。'}, status=409)
                return
            self.config.submit_ui_callback(ui_message_id, revision, button_id, outbox, **options)
            self._send_json({'ok': True})
            return
        callback_data = str(data.get("callback_data") or "")
        if not callback_data:
            self._send_json({"error": "缺少 callback_data"}, status=400)
            return
        try:
            message_id = int(data.get("message_id") or 0)
        except (TypeError, ValueError):
            message_id = 0

        self.config.submit_callback(callback_data, message_id, outbox, **options)
        self._send_json({"ok": True})

    def _handle_command(self) -> None:
        """网页 /命令。复用 Telegram 的 cmd_* 处理函数，结果经 SSE 推回。"""
        if not self._require_auth():
            return
        if not self._require_web_enabled():
            return
        data = self._read_json()
        if data is None:
            return
        options = self._conversation_arguments(data)
        if options is None:
            return
        command = str(data.get("command") or "").strip()
        if not command:
            self._send_json({"error": "命令不能为空"}, status=400)
            return
        if not command.startswith("/"):
            command = "/" + command

        outbox = self.server.outbox  # type: ignore[attr-defined]
        self.config.submit_command(command, outbox, **options)
        self._send_json({"ok": True})

    def _handle_events(self) -> None:
        if not self._require_auth() or not self._require_web_enabled():
            return
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        raw_cursor = (query.get('after') or [None])[0]
        if raw_cursor is not None and not re.fullmatch(r'\d{1,16}', raw_cursor):
            self._send_json({'error': 'invalid event cursor'}, status=400)
            return
        epoch = (query.get('epoch') or [''])[0]
        try:
            wait = min(20, max(0, int((query.get('wait') or ['0'])[0])))
        except ValueError:
            self._send_json({'error': 'invalid wait'}, status=400); return
        payload = self.server.outbox.read_events(  # type: ignore[attr-defined]
            int(raw_cursor) if raw_cursor is not None else None, epoch, wait_seconds=wait,
        )
        if not self._require_auth() or not self._require_web_enabled(): return
        self._send_json(payload, extra_headers={'Cache-Control': 'private, no-store, no-transform'})

    def _handle_stream(self) -> None:
        """事件流 SSE（同步兼容占位，实际路由走 Starlette 原生异步 StreamingResponse）。"""
        self._send_json({"error": "use async route"}, status=500)

    # --- 终端 ---

    def _serve_terminal(self) -> None:
        # 页面本身不要求认证，与 / (index) 一致：前端 terminal.html 自己走登录
        # 流程（initData 免密或密码）。终端 API 层强制认证 + 开关校验。
        term_path = os.path.join(STATIC_DIR, "terminal.html")
        try:
            with open(term_path, "rb") as handle:
                body = handle.read()
        except OSError:
            self._send_html(b"<h1>terminal.html missing</h1>", status=500)
            return
        self._send_html(body)

    def _serve_visual(self) -> None:
        if not self.config.is_web_enabled():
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
            self._send_html(body.encode('utf-8'))
            return
        visual_path = os.path.join(STATIC_DIR, "visual.html")
        try:
            with open(visual_path, "rb") as handle:
                body = handle.read()
        except OSError:
            self._send_html(b"<h1>visual.html missing</h1>", status=500)
            return
        self._send_html(_version_asset_references(body))

    def _handle_output_page(self) -> None:
        if not self._require_auth() or not self._require_web_enabled():
            return
        data = self._read_json()
        if data is None:
            return
        # 不沿用 workspace 的宽白名单；只认配置中 xgent_storage 下的 command_outputs。
        roots = [os.path.join(root, child) for root in self.config.media_allowed_roots
                 if os.path.basename(os.path.normpath(root)) == "xgent_storage"
                 for child in ("command_outputs", "conversation_objects")]
        try:
            page = read_output_page(str(data.get("path") or ""), data.get("offset", 0), roots=roots)
        except OutputArchiveError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        self._send_json(page, extra_headers={"Cache-Control": "private, no-store"})

    def _handle_media_resolve(self) -> None:
        """按服务器路径换一个下载 token（POST /api/media/resolve）。

        保留旧客户端的路径换 token 接口。当前网页历史使用记录关联的
        /api/history/media/<record_id>/<index>，不再从聊天正文推断路径。

        信任边界：不是任意路径读取。只接受 media_allowed_roots（本应用自己
        的数据目录：xgent_storage、agent workspace）之内的**已存在文件**，
        且要求登录 + 同源，与 /api/media/<token> 的口子等宽。
        """
        if not self._require_auth():
            return
        if not self._require_web_enabled():
            return
        data = self._read_json()
        if data is None:
            return
        raw_path = str(data.get("path") or "").strip()
        if not raw_path:
            self._send_json({"error": "缺少 path"}, status=400)
            return

        try:
            real = os.path.realpath(os.path.abspath(raw_path))
        except (OSError, ValueError):
            self._send_json({"error": "invalid path"}, status=400)
            return

        allowed = False
        for root in self.config.media_allowed_roots:
            try:
                root_real = os.path.realpath(os.path.abspath(root))
                if os.path.commonpath([real, root_real]) == root_real:
                    allowed = True
                    break
            except (OSError, ValueError):
                continue
        if not allowed:
            self._send_json({"error": "路径不在允许的目录内"}, status=403)
            return
        if not os.path.isfile(real):
            self._send_json({"error": "文件不存在"}, status=404)
            return

        filename = os.path.basename(real)
        mime_type, _ = mimetypes.guess_type(filename)
        mime_type = mime_type or "application/octet-stream"
        token = MEDIA_TOKEN_REGISTRY.register(real, filename)
        try:
            size = os.path.getsize(real)
        except OSError:
            size = 0
        self._send_json({
            "url": f"/api/media/{token}",
            "filename": filename,
            "mime_type": mime_type,
            "size": size,
        })

    def _handle_media_download(self, token: str) -> None:
        """AI 生成/发送的图片与文件的下载出口。见 web_bridge.py 的
        MediaTokenRegistry：send_photo/send_document 拿到本地路径时会注册
        一个 token，SSE 帧里带上 /api/media/<token>，前端据此渲染 <img> 或
        下载链接。

        要求登录（和其它 /api/* 一致）——这不是公开静态资源，是用户自己的
        聊天内容。token 本身只在当前进程内存里有效，重启后全部失效。
        """
        if not self._require_auth() or not self._require_web_enabled():
            return
        entry = MEDIA_TOKEN_REGISTRY.resolve(token)
        if entry is None:
            self._send_json({"error": "not found"}, status=404)
            return
        abs_path, filename, mime_type = entry
        self._serve_media_file(abs_path, filename, mime_type)

    def _serve_media_file(self, abs_path: str, filename: str, mime_type: str) -> None:
        try:
            handle = open(abs_path, "rb")
        except OSError:
            self._send_json({"error": "file missing"}, status=404)
            return
        try:
            size = os.fstat(handle.fileno()).st_size
            start, end, partial = 0, size - 1, False
            range_header = self.headers.get("Range")
            if range_header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
                if match and (match[1] or match[2]):
                    start = int(match[1]) if match[1] else max(0, size - int(match[2]))
                    end = min(size - 1, int(match[2])) if match[1] and match[2] else size - 1
                    partial = 0 <= start <= end < size
                if not partial:
                    handle.close()
                    self._send_json(
                        {"error": "invalid range"}, status=416,
                        extra_headers={"Content-Range": f"bytes */{size}"},
                    )
                    return
            if not re.fullmatch(r"[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+", mime_type):
                mime_type = "application/octet-stream"
            # HTML 报表与 SVG 必须下载；不能让附件脚本获得本站登录权限。
            inline = (mime_type.startswith(("image/", "video/", "audio/"))
                      and mime_type != "image/svg+xml")
            disposition = "inline" if inline else "attachment"
            quoted_name = urllib.parse.quote(filename, safe="")
            content_length = max(0, end - start + 1) if size > 0 else 0
            handle.seek(start)
        except Exception:
            handle.close()
            raise

        async def _stream_file():
            remaining = content_length
            try:
                while remaining > 0:
                    chunk = await asyncio.to_thread(handle.read, min(65536, remaining))
                    if not chunk:
                        break
                    yield chunk
                    remaining -= len(chunk)
            finally:
                with contextlib.suppress(OSError):
                    handle.close()

        resp = StreamingResponse(
            _stream_file(),
            status_code=206 if partial else 200,
            media_type=mime_type,
        )
        resp.headers["Content-Length"] = str(content_length)
        resp.headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''{quoted_name}"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["Accept-Ranges"] = "bytes"
        if partial:
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        for key, value in self._drain_access_cookies():
            resp.headers.append(key, value)
        self._response = resp

    def _serve_vendor_asset(self, path: str) -> None:
        """本地自带的第三方静态资源（xterm.js 等），不要求认证——与 index.html
        / terminal.html 同级别的公开静态文件，浏览器渲染页面时就要加载它们，
        这时候还没走完登录流程。真正的敏感操作都在需要认证的 /api/* 路由上。
        """
        filename, content_type = VENDOR_ASSETS[path]
        asset_path = os.path.join(VENDOR_DIR, filename)
        sig = _stat_signature(asset_path)
        if sig is None:
            self._send_json({"error": "asset missing"}, status=404)
            return
        cache_key = "vendor:" + filename
        with _ASSET_MEMCACHE_LOCK:
            entry = _ASSET_MEMCACHE.get(cache_key)
        if entry is None or entry["sig"] != sig:
            try:
                with open(asset_path, "rb") as handle:
                    body = handle.read()
            except OSError:
                self._send_json({"error": "asset missing"}, status=404)
                return
            entry = {"sig": sig, "body": body,
                     "etag": '"' + hashlib.sha256(body).hexdigest() + '"',
                     "gzip": None}
            with _ASSET_MEMCACHE_LOCK:
                _ASSET_MEMCACHE[cache_key] = entry
        # 静态资源内容按文件名固定，可以放心长期缓存；改版本号（文件名或加
        # query）时浏览器会当新资源处理，不用担心缓存吃到旧内容。
        # no-cache + ETag：每次协商，命中则 304，不再整包重传。
        self._send_cached_bytes(entry, content_type, "no-cache")

    def _require_terminal_enabled(self) -> bool:
        if self.config.is_terminal_enabled():
            return True
        self._send_json({"error": "终端功能未开启"}, status=403)
        return False

    def _require_web_enabled(self) -> bool:
        if self.config.is_web_enabled():
            return True
        self._send_json({"error": "Web Chat 未开启"}, status=403)
        return False

    def _handle_term_sessions(self) -> None:
        if not self._require_auth() or not self._require_terminal_enabled(): return
        manager = web_terminal.get_terminal_manager()
        self._send_json({"sessions": manager.list_sessions(), "supported": web_terminal.is_terminal_supported(),
                         "max_sessions": manager.max_sessions, "idle_timeout": manager.idle_timeout})

    def _handle_term_open(self) -> None:
        """创建一个独立终端会话。"""
        if not self._require_auth():
            return
        if not self._require_terminal_enabled():
            return
        if not web_terminal.is_terminal_supported():
            self._send_json({"error": "服务器平台不支持终端"}, status=503)
            return
        data = self._read_json() or {}
        try:
            cols = int(data.get("cols", 80) or 80)
            rows = int(data.get("rows", 24) or 24)
        except (TypeError, ValueError):
            cols, rows = 80, 24
        try:
            session = web_terminal.get_terminal_manager().open(cols=cols, rows=rows)
        except RuntimeError as exc:
            self._send_json({"error": str(exc)}, status=409)
            return
        self._send_json({"session_id": session.id, "pid": session.pid})

    def _handle_term_input(self) -> None:
        """写入终端输入。data 是 base64 编码的字节。"""
        if not self._require_auth():
            return
        if not self._require_terminal_enabled():
            return
        data = self._read_json() or {}
        session_id = str(data.get("session_id") or "")
        if not session_id:
            self._send_json({"error": "缺少 session_id"}, status=400)
            return
        try:
            payload = base64.b64decode(str(data.get("data") or ""))
        except (ValueError, TypeError):
            self._send_json({"error": "bad data"}, status=400)
            return
        if not web_terminal.get_terminal_manager().write(session_id, payload):
            self._send_json({"error": "会话不存在或已关闭"}, status=404)
            return
        self._send_json({"ok": True})

    def _handle_term_resize(self) -> None:
        if not self._require_auth():
            return
        if not self._require_terminal_enabled():
            return
        data = self._read_json() or {}
        session_id = str(data.get("session_id") or "")
        try:
            cols = int(data.get("cols", 80) or 80)
            rows = int(data.get("rows", 24) or 24)
        except (TypeError, ValueError):
            cols, rows = 80, 24
        web_terminal.get_terminal_manager().resize(session_id, cols, rows)
        self._send_json({"ok": True})

    def _handle_term_close(self) -> None:
        if not self._require_auth():
            return
        if not self._require_terminal_enabled():
            return
        data = self._read_json() or {}
        session_id = str(data.get("session_id") or "")
        web_terminal.get_terminal_manager().close(session_id)
        self._send_json({"ok": True})

    def _handle_term_output(self) -> None:
        """终端输出 SSE（同步兼容占位，实际路由走 Starlette 原生异步 StreamingResponse）。"""
        self._send_json({"error": "use async route"}, status=500)


def _bind_listen_socket(host: str, port: int) -> socket.socket:
    """同步绑定监听 socket，确保端口冲突立即抛 OSError 且 port=0 立即解析真实端口。"""
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM, 0, socket.AI_PASSIVE)
    last_err: Optional[OSError] = None
    for af, socktype, proto, _, sockaddr in infos:
        sock = socket.socket(af, socktype, proto)
        try:
            # Linux: SO_REUSEADDR 避免 TIME_WAIT 重启失败；
            # Windows: 禁止 SO_REUSEADDR 并开启 SO_EXCLUSIVEADDRUSE，防止端口被静默劫持。
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            elif hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(sockaddr)
            sock.listen(128)
            sock.setblocking(False)
            return sock
        except OSError as exc:
            last_err = exc
            with contextlib.suppress(OSError):
                sock.close()
    raise last_err or OSError(f"无法监听 {host}:{port}")


def _request_full_path(request: Request) -> str:
    path = request.url.path
    query = request.url.query
    return f"{path}?{query}" if query else path


def _peer_address(client: Any) -> Tuple[str, int]:
    if client is None:
        return ("unknown", 0)
    return (str(client.host or "unknown"), int(client.port or 0))


def _build_asgi_app(
    state: _ServerState,
    started_event: Optional[threading.Event] = None,
) -> Starlette:
    """构建 Starlette ASGI 应用：原生异步 SSE + 原生 WebSocket 终端 + 全量 HTTP 路由。"""

    async def _asgi_stream(request: Request) -> Response:
        ctx = _Handler(state, "GET", _request_full_path(request), request.headers, _peer_address(request.client))

        def _precheck() -> bool:
            if not ctx._require_service_ready():
                return False
            if not ctx._prepare_access("/api/stream"):
                return False
            if not ctx._require_auth():
                return False
            if not ctx._require_web_enabled():
                return False
            return True

        try:
            ok = await asyncio.to_thread(_precheck)
        except WebOperationTimeout as exc:
            ctx._send_json({"error": str(exc)}, status=504)
            return ctx._response  # type: ignore[return-value]
        if not ok:
            return ctx._response or Response(status_code=401)

        loop = asyncio.get_running_loop()
        stream = state.outbox.subscribe_async(loop, numbered=True)
        stop_event = state.shutdown_event
        cookies = ctx._drain_access_cookies()
        ctx._stream_auth_only = True

        async def _event_gen():
            try:
                ready = json.dumps({'epoch': stream.epoch, 'cursor': stream.cursor})
                yield f"event: ready\ndata: {ready}\n\n".encode("utf-8")
                last_auth = time.monotonic()
                while not stop_event.is_set():
                    frame = await stream.get(timeout=SSE_HEARTBEAT_SECONDS)
                    if time.monotonic() - last_auth >= SSE_AUTH_RECHECK_SECONDS:
                        if not await asyncio.to_thread(ctx._is_authenticated):
                            break
                        last_auth = time.monotonic()
                    if frame is None:
                        if stop_event.is_set():
                            break
                        yield b"event: ping\ndata: {}\n\n"
                        continue
                    payload = json.dumps(frame['frame'], ensure_ascii=False)
                    event_id = f"{frame['epoch']}:{frame['id']}"
                    yield f"id: {event_id}\ndata: {payload}\n\n".encode("utf-8")
            except (asyncio.CancelledError, ConnectionError):
                pass
            finally:
                stream.close()

        resp = StreamingResponse(
            _event_gen(),
            status_code=200,
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "private, no-store, no-transform",
                "X-Accel-Buffering": "no",
            },
        )
        for key, value in cookies:
            resp.headers.append(key, value)
        return resp

    async def _asgi_events(request: Request) -> Response:
        """原生异步长轮询事件批次接口：等待新帧期间不占用任何线程池线程。"""
        ctx = _Handler(state, "GET", _request_full_path(request), request.headers, _peer_address(request.client))

        def _precheck():
            if not ctx._require_service_ready():
                return None
            if not ctx._prepare_access("/api/events"):
                return None
            if not ctx._require_auth() or not ctx._require_web_enabled():
                return None
            raw_cursor = request.query_params.get("after")
            if raw_cursor is not None and not re.fullmatch(r"\d{1,16}", raw_cursor):
                ctx._send_json({"error": "invalid event cursor"}, status=400)
                return None
            epoch = request.query_params.get("epoch") or ""
            try:
                wait = min(20, max(0, int(request.query_params.get("wait") or "0")))
            except ValueError:
                ctx._send_json({"error": "invalid wait"}, status=400)
                return None
            return (int(raw_cursor) if raw_cursor is not None else None, epoch, wait)

        try:
            parsed = await asyncio.to_thread(_precheck)
        except WebOperationTimeout as exc:
            ctx._send_json({"error": str(exc)}, status=504)
            return ctx._response  # type: ignore[return-value]
        if parsed is None:
            return ctx._response or Response(status_code=401)

        after_val, epoch, wait = parsed
        payload = await state.outbox.read_events_async(after_val, epoch, wait_seconds=wait)

        def _finalize():
            if not ctx._require_auth() or not ctx._require_web_enabled():
                return
            ctx._send_json(payload, extra_headers={"Cache-Control": "private, no-store, no-transform"})

        try:
            await asyncio.to_thread(_finalize)
        except WebOperationTimeout as exc:
            ctx._send_json({"error": str(exc)}, status=504)
        resp = ctx._response or Response(status_code=500)
        if request.method.upper() == "HEAD":
            head_resp = Response(content=b"", status_code=resp.status_code)
            head_resp.raw_headers = list(resp.raw_headers)
            return head_resp
        return resp

    async def _asgi_term_output(request: Request) -> Response:
        full_path = _request_full_path(request)
        ctx = _Handler(state, "GET", full_path, request.headers, _peer_address(request.client))

        def _precheck():
            if not ctx._require_service_ready():
                return None
            if not ctx._prepare_access("/api/term/output"):
                return None
            if not ctx._require_auth():
                return None
            if not ctx._require_terminal_enabled():
                return None
            sid = request.query_params.get("session_id", "")
            mgr = web_terminal.get_terminal_manager()
            if not sid or mgr.get(sid) is None:
                ctx._send_json({"error": "会话不存在"}, status=404)
                return None
            return sid

        try:
            session_id = await asyncio.to_thread(_precheck)
        except WebOperationTimeout as exc:
            ctx._send_json({"error": str(exc)}, status=504)
            return ctx._response  # type: ignore[return-value]
        if not session_id:
            return ctx._response or Response(status_code=404)

        cookies = ctx._drain_access_cookies()
        ctx._stream_auth_only = True
        manager = web_terminal.get_terminal_manager()
        stop_event = state.shutdown_event
        try:
            raw_cursor = request.headers.get("Last-Event-ID") or request.query_params.get("after") or "0"
            initial_after = max(0, int(raw_cursor))
        except ValueError:
            initial_after = 0

        async def _term_sse_gen():
            after = initial_after
            last_auth = time.monotonic()
            try:
                while not stop_event.is_set():
                    batch = await manager.read_frames_async(session_id, after, timeout=SSE_HEARTBEAT_SECONDS)
                    if time.monotonic() - last_auth >= SSE_AUTH_RECHECK_SECONDS:
                        if not await asyncio.to_thread(ctx._is_authenticated):
                            break
                        last_auth = time.monotonic()
                    if batch["gap"]:
                        yield b'event: gap\ndata: {"message":"terminal output gap"}\n\n'
                        if after > batch.get("sequence", after):
                            after = 0
                    for sequence, chunk in batch["frames"]:
                        payload = json.dumps({"data": base64.b64encode(chunk).decode("ascii")})
                        yield f"id: {sequence}\ndata: {payload}\n\n".encode("utf-8")
                        after = sequence
                    if batch["closed"] and not batch["frames"]:
                        yield b"event: close\ndata: {}\n\n"
                        break
                    if not batch["frames"]:
                        yield b": ping\n\n"
            except (asyncio.CancelledError, ConnectionError):
                pass

        resp = StreamingResponse(
            _term_sse_gen(),
            status_code=200,
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
        for key, value in cookies:
            resp.headers.append(key, value)
        return resp

    async def _asgi_term_ws(websocket: WebSocket) -> None:
        """原生全双工 WebSocket 终端通道（鉴权 + 同源 CSWSH 保护 + 二进制按键 + 尺寸调整）。"""
        query = websocket.url.query
        full_path = f"{websocket.url.path}?{query}" if query else websocket.url.path
        ctx = _Handler(state, "GET", full_path, websocket.headers, _peer_address(websocket.client))

        def _precheck_ws() -> bool:
            if state.shutdown_event.is_set():
                return False
            if not web_auth.is_same_origin(
                websocket.headers.get("Origin", ""),
                websocket.headers.get("Referer", ""),
                websocket.headers.get("Host", ""),
            ):
                return False
            if not ctx._prepare_access("/api/term/ws"):
                return False
            if not ctx._is_authenticated():
                return False
            if not state.config.is_terminal_enabled():
                return False
            return True

        try:
            allowed = await asyncio.to_thread(_precheck_ws)
        except Exception:
            allowed = False
        if not allowed:
            # 握手前拒绝（HTTP 403），未认证或跨站请求不建立 WebSocket 连接。
            await websocket.close(code=1008)
            return

        await websocket.accept()
        ctx._stream_auth_only = True
        session_id = websocket.query_params.get("session_id", "")
        try:
            after = max(0, int(websocket.query_params.get("after") or "0"))
        except ValueError:
            after = 0

        manager = web_terminal.get_terminal_manager()
        if not session_id or manager.get(session_id) is None:
            with contextlib.suppress(Exception):
                await websocket.send_json({"type": "close", "reason": "会话不存在或已结束"})
                await websocket.close(code=4404)
            return

        stop_event = state.shutdown_event
        await websocket.send_json({"type": "ready", "session_id": session_id, "sequence": after})

        async def _pty_to_ws() -> None:
            cursor = after
            last_auth = time.monotonic()
            while not stop_event.is_set():
                batch = await manager.read_frames_async(session_id, cursor, timeout=SSE_HEARTBEAT_SECONDS)
                if time.monotonic() - last_auth >= SSE_AUTH_RECHECK_SECONDS:
                    if not await asyncio.to_thread(ctx._is_authenticated):
                        with contextlib.suppress(Exception):
                            await websocket.close(code=4401)
                        return
                    last_auth = time.monotonic()
                if batch["gap"]:
                    await websocket.send_json({"type": "gap", "message": "terminal output gap"})
                    if cursor > batch.get("sequence", cursor):
                        cursor = 0
                for seq, chunk in batch["frames"]:
                    await websocket.send_json({
                        "type": "output",
                        "seq": seq,
                        "data": base64.b64encode(chunk).decode("ascii"),
                    })
                    cursor = seq
                if batch["closed"] and not batch["frames"]:
                    with contextlib.suppress(Exception):
                        await websocket.send_json({"type": "close"})
                        await websocket.close(code=1000)
                    return
                if not batch["frames"]:
                    await websocket.send_json({"type": "ping"})

        async def _ws_to_pty() -> None:
            while not stop_event.is_set():
                msg = await websocket.receive()
                msg_type = msg.get("type")
                if msg_type == "websocket.disconnect":
                    return
                raw_bytes = msg.get("bytes")
                if raw_bytes is not None:
                    if raw_bytes:
                        ok = await asyncio.to_thread(manager.write, session_id, raw_bytes)
                        if not ok:
                            return
                    continue
                raw_text = msg.get("text")
                if not raw_text:
                    continue
                try:
                    data = json.loads(raw_text)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                kind = data.get("type")
                if kind == "input":
                    payload = str(data.get("data") or "").encode("utf-8")
                    if payload:
                        ok = await asyncio.to_thread(manager.write, session_id, payload)
                        if not ok:
                            return
                elif kind == "input_b64":
                    try:
                        payload = base64.b64decode(str(data.get("data") or ""))
                    except (ValueError, TypeError):
                        continue
                    if payload:
                        ok = await asyncio.to_thread(manager.write, session_id, payload)
                        if not ok:
                            return
                elif kind == "resize":
                    try:
                        cols = int(data.get("cols", 80) or 80)
                        rows = int(data.get("rows", 24) or 24)
                    except (TypeError, ValueError):
                        cols, rows = 80, 24
                    await asyncio.to_thread(manager.resize, session_id, cols, rows)
                elif kind == "ping":
                    await websocket.send_json({"type": "pong"})

        out_task = asyncio.create_task(_pty_to_ws())
        in_task = asyncio.create_task(_ws_to_pty())
        try:
            done, pending = await asyncio.wait(
                (out_task, in_task), return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                with contextlib.suppress(WebSocketDisconnect, ConnectionError, RuntimeError, asyncio.CancelledError):
                    task.result()
        except (WebSocketDisconnect, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            for task in (out_task, in_task):
                if not task.done():
                    task.cancel()
            with contextlib.suppress(Exception):
                await websocket.close()

    async def _asgi_http(request: Request) -> Response:
        loop = asyncio.get_running_loop()
        method = request.method.upper()
        reader = _ASGIStreamReader(request.stream(), loop) if method == "POST" else None
        ctx = _Handler(
            state,
            method,
            _request_full_path(request),
            request.headers,
            _peer_address(request.client),
            rfile=reader,
        )
        if method in {"GET", "HEAD"}:
            await asyncio.to_thread(ctx.do_GET)
        elif method == "POST":
            await asyncio.to_thread(ctx.do_POST)
        else:
            return Response(
                content=json.dumps({"error": "method not allowed"}).encode("utf-8"),
                status_code=405,
                media_type="application/json; charset=utf-8",
            )
        resp = ctx._response or Response(
            content=json.dumps({"error": "internal error"}).encode("utf-8"),
            status_code=500,
            media_type="application/json; charset=utf-8",
        )
        if method == "HEAD":
            if isinstance(resp, StreamingResponse) and hasattr(resp.body_iterator, "aclose"):
                with contextlib.suppress(Exception):
                    await resp.body_iterator.aclose()
            head_resp = Response(content=b"", status_code=resp.status_code)
            head_resp.raw_headers = list(resp.raw_headers)
            return head_resp
        # Drain small unread POST bodies on 4xx/5xx so Windows/proxies do not emit TCP RST
        # before the client reads the JSON error response (while never draining >64 KiB bodies!).
        if method == "POST" and resp.status_code >= 400 and not ctx._body_consumed:
            with contextlib.suppress(Exception):
                unread = int(request.headers.get("Content-Length") or 0)
                if 0 < unread <= 65536:
                    drained = 0
                    async for chunk in request.stream():
                        drained += len(chunk)
                        if drained >= unread:
                            break
        return resp

    @contextlib.asynccontextmanager
    async def _lifespan(_app: Starlette):
        if started_event is not None:
            started_event.set()
        yield

    routes = [
        WebSocketRoute("/api/term/ws", _asgi_term_ws),
        Route("/api/stream", _asgi_stream, methods=["GET"]),
        Route("/api/events", _asgi_events, methods=["GET", "HEAD"]),
        Route("/api/term/output", _asgi_term_output, methods=["GET"]),
        Route("/", _asgi_http, methods=["GET", "HEAD", "POST"]),
        Route("/{path:path}", _asgi_http, methods=["GET", "HEAD", "POST"]),
    ]
    return Starlette(routes=routes, lifespan=_lifespan)


class WebChatServer:
    """生命周期封装（Starlette + Uvicorn ASGI）。start() 由 runtime 调，stop() 由 on_shutdown 调。"""

    def __init__(self, config: WebChatConfig):
        self.config = config
        self._httpd: Optional[_ServerState] = None
        self._uvicorn: Optional[uvicorn.Server] = None
        self._uvicorn_loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._socket: Optional[socket.socket] = None
        self.app: Optional[Starlette] = None
        self.outbox = WebOutbox()
        self.shutdown_event = threading.Event()
        self._transfer_temporary = None
        self.file_transfers = None

    def start(self) -> None:
        if self._httpd is not None:
            return
        # 未设密码拒绝启动。一个能执行 shell 命令的控制台，绝不能无密码监听。
        if not self.config.password_hash:
            raise RuntimeError("未设置访问密码，拒绝启动 Web 服务")
        if self.config.access_api is not None and self.config.session_secret is None:
            raise RuntimeError('访问安全管理需要实例登录签名密钥')

        transfer_directory = self.config.file_transfer_directory
        if transfer_directory is None:
            self._transfer_temporary = tempfile.TemporaryDirectory(prefix='xgent-file-transfers-')
            transfer_directory = self._transfer_temporary.name
        self.file_transfers = FileTransfers(transfer_directory)

        session_key = (web_auth.instance_session_key(self.config.session_secret, self.config.password_hash,
            self.config.bot_token, self.config.authorized_user_id) if self.config.session_secret is not None
            else web_auth.generate_session_secret())

        sock = _bind_listen_socket(self.config.host, self.config.port)
        actual_addr = sock.getsockname()
        server_address = (str(actual_addr[0]), int(actual_addr[1]))

        state = _ServerState(
            server_address=server_address,
            config=self.config,
            session_key=session_key,
            limiter=web_auth.LoginRateLimiter(),
            outbox=self.outbox,
            shutdown_event=self.shutdown_event,
            file_transfers=self.file_transfers,
            sock=sock,
        )
        started_event = threading.Event()
        startup_error: List[BaseException] = []
        app = _build_asgi_app(state, started_event=started_event)
        ws_proto = "websockets-sansio" if "websockets-sansio" in uvicorn.config.WS_PROTOCOLS else "auto"
        uvi_config = uvicorn.Config(
            app=app,
            host=server_address[0],
            port=server_address[1],
            log_level="warning",
            access_log=False,
            server_header=False,
            proxy_headers=False,
            ws=ws_proto,
            timeout_graceful_shutdown=2.0,
        )
        uvi_server = uvicorn.Server(uvi_config)
        # 后台线程禁止接管主进程信号处理器。
        uvi_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def _serve_thread() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._uvicorn_loop = loop
            try:
                loop.run_until_complete(uvi_server.serve(sockets=[sock]))
            except BaseException as exc:  # noqa: BLE001
                startup_error.append(exc)
                started_event.set()
            finally:
                with contextlib.suppress(Exception):
                    loop.run_until_complete(loop.shutdown_asyncgens())
                loop.close()

        thread = threading.Thread(target=_serve_thread, name="xgent-web", daemon=True)
        thread.start()
        if not started_event.wait(timeout=10.0):
            uvi_server.should_exit = True
            with contextlib.suppress(OSError):
                sock.close()
            raise RuntimeError("Web ASGI 服务启动超时")
        if startup_error:
            with contextlib.suppress(OSError):
                sock.close()
            raise startup_error[0]

        self._socket = sock
        self._httpd = state
        self._uvicorn = uvi_server
        self._thread = thread
        self.app = app
        logger.info("Web Chat 已启动 (ASGI): http://%s:%s", server_address[0], server_address[1])

    def stop(self) -> None:
        self.shutdown_event.set()
        self.outbox.close()
        if self.file_transfers is not None:
            self.file_transfers.close()
        # 停服时回收所有终端会话，避免 pty + 子进程残留。
        with contextlib.suppress(Exception):
            web_terminal.get_terminal_manager().close_all()
        if self._uvicorn is not None:
            self._uvicorn.should_exit = True
            loop = self._uvicorn_loop
            if loop is not None and not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(lambda: None)
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            if self._thread.is_alive() and self._uvicorn is not None:
                self._uvicorn.force_exit = True
                self._thread.join(timeout=2.0)
            self._thread = None
        self._uvicorn = None
        self._uvicorn_loop = None
        if self._httpd is not None:
            self._httpd.server_close()
            self._httpd = None
        if self._socket is not None:
            with contextlib.suppress(OSError):
                self._socket.close()
            self._socket = None
        self.app = None
        if self._transfer_temporary is not None:
            with contextlib.suppress(Exception):
                self._transfer_temporary.cleanup()
            self._transfer_temporary = None
        logger.info("Web Chat 已停止")

    @property
    def running(self) -> bool:
        return self._httpd is not None


__all__ = ["WebChatConfig", "WebChatServer", "MAX_REQUEST_BODY", "STATIC_DIR"]
