"""Starlette ASGI transport layer for WebChatServer (SSE, async long-poll, WebSocket terminal)."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import socket
import threading
import time
from typing import Any, Callable, Optional, Tuple

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from xgent_app import web_auth
from xgent_app.file_transfers import FileTransfers
from xgent_app.web_bridge import WebOutbox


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
        config: Any,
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
        self.auth_policy_cache = {"lock": threading.Lock(), "entry": None}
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


def build_asgi_app(
    state: _ServerState,
    handler_cls: Any,
    timeout_exc_cls: Any,
    *,
    started_event: Optional[threading.Event] = None,
    get_heartbeat: Callable[[], float],
    get_auth_recheck: Callable[[], float],
    get_terminal_manager: Callable[[], Any],
) -> Starlette:
    """构建 Starlette ASGI 应用：原生异步 SSE + 异步长轮询 + 原生 WebSocket 终端 + 全量 HTTP 路由。"""

    async def _asgi_stream(request: Request) -> Response:
        ctx = handler_cls(state, "GET", _request_full_path(request), request.headers, _peer_address(request.client))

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
        except timeout_exc_cls as exc:
            ctx._send_json({"error": str(exc)}, status=504)
            return ctx._response
        if not ok:
            return ctx._response or Response(status_code=401)

        loop = asyncio.get_running_loop()
        stream = state.outbox.subscribe_async(loop, numbered=True)
        stop_event = state.shutdown_event
        cookies = ctx._drain_access_cookies()
        ctx._stream_auth_only = True

        async def _event_gen():
            try:
                ready = json.dumps({"epoch": stream.epoch, "cursor": stream.cursor})
                yield f"event: ready\ndata: {ready}\n\n".encode("utf-8")
                last_auth = time.monotonic()
                while not stop_event.is_set():
                    frame = await stream.get(timeout=get_heartbeat())
                    if time.monotonic() - last_auth >= get_auth_recheck():
                        if not await asyncio.to_thread(ctx._is_authenticated):
                            break
                        last_auth = time.monotonic()
                    if frame is None:
                        if stop_event.is_set():
                            break
                        yield b"event: ping\ndata: {}\n\n"
                        continue
                    payload = json.dumps(frame["frame"], ensure_ascii=False)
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
        ctx = handler_cls(state, "GET", _request_full_path(request), request.headers, _peer_address(request.client))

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
        except timeout_exc_cls as exc:
            ctx._send_json({"error": str(exc)}, status=504)
            return ctx._response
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
        except timeout_exc_cls as exc:
            ctx._send_json({"error": str(exc)}, status=504)
        resp = ctx._response or Response(status_code=500)
        if request.method.upper() == "HEAD":
            head_resp = Response(content=b"", status_code=resp.status_code)
            head_resp.raw_headers = list(resp.raw_headers)
            return head_resp
        return resp

    async def _asgi_term_output(request: Request) -> Response:
        full_path = _request_full_path(request)
        ctx = handler_cls(state, "GET", full_path, request.headers, _peer_address(request.client))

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
            mgr = get_terminal_manager()
            if not sid or mgr.get(sid) is None:
                ctx._send_json({"error": "会话不存在"}, status=404)
                return None
            return sid

        try:
            session_id = await asyncio.to_thread(_precheck)
        except timeout_exc_cls as exc:
            ctx._send_json({"error": str(exc)}, status=504)
            return ctx._response
        if not session_id:
            return ctx._response or Response(status_code=404)

        cookies = ctx._drain_access_cookies()
        ctx._stream_auth_only = True
        manager = get_terminal_manager()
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
                    batch = await manager.read_frames_async(session_id, after, timeout=get_heartbeat())
                    if time.monotonic() - last_auth >= get_auth_recheck():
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
        ctx = handler_cls(state, "GET", full_path, websocket.headers, _peer_address(websocket.client))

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
            await websocket.close(code=1008)
            return

        await websocket.accept()
        ctx._stream_auth_only = True
        session_id = websocket.query_params.get("session_id", "")
        try:
            after = max(0, int(websocket.query_params.get("after") or "0"))
        except ValueError:
            after = 0

        manager = get_terminal_manager()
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
                batch = await manager.read_frames_async(session_id, cursor, timeout=get_heartbeat())
                if time.monotonic() - last_auth >= get_auth_recheck():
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
        ctx = handler_cls(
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
