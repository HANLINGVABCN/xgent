"""Pure-Python MCP JSON-RPC 2.0 client supporting stdio, Streamable HTTP, and legacy SSE.

Built exclusively on stdlib + ``httpx`` (already required by XGent), adding zero new
external dependencies. Implements MCP protocol handshake, paginated ``tools/list``,
``tools/call`` with cooperative stop cancellation, server ``ping`` replies, and
``notifications/tools/list_changed`` tracking.
"""
from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .mcp_config import MCP_DEFAULT_TIMEOUT, sanitize_json_schema

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_CLIENT_INFO = {"name": "xgent", "version": "1.0.0"}

_MAX_STDIO_LINE_BYTES = 32 * 1024 * 1024
_MAX_STDERR_LINES = 30
_MAX_TOOL_LIST_PAGES = 20
_MAX_TOOLS_PER_SERVER = 500
_MAX_POST_REDIRECTS = 5
_POST_REDIRECT_CODES = frozenset({301, 302, 307, 308})


def _same_host(url_a: str, url_b: str) -> bool:
    a, b = urlsplit(url_a), urlsplit(url_b)
    return (a.hostname or "").lower() == (b.hostname or "").lower()


def _headers_for_redirect(headers: Mapping[str, str], old_url: str, new_url: str) -> Dict[str, str]:
    """Keep auth headers on same-host redirects (including http->https); strip cross-host."""
    if _same_host(old_url, new_url):
        return dict(headers)
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in {"authorization", "cookie", "proxy-authorization"}
    }


def _safe_url_for_error(url: str) -> str:
    """Drop query parameters and userinfo so diagnostics never leak tokens."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path or "/", "", ""))


def _resolve_sse_endpoint_candidates(base_url: str, raw_target: str) -> List[str]:
    """Resolve SSE ``event: endpoint`` into ordered POST URL candidates.

    Handles:
    1. Post-redirect HTTPS base URLs and same-host http->https upgrades.
    2. Reverse-proxy subpath mounts (e.g. ``/S0UMN/sse`` emitting ``/messages?sid=...``):
       tries standard RFC 3986 ``urljoin`` first, and falls back to preserving the
       base path prefix if the root path returns 404/405.
    """
    target = str(raw_target or "").strip()
    if len(target) >= 2 and target[0] == '"' and target[-1] == '"':
        with contextlib.suppress(ValueError):
            unquoted = json.loads(target)
            if isinstance(unquoted, str):
                target = unquoted.strip()
    if not target:
        return []

    base_parts = urlsplit(base_url)
    primary = urljoin(base_url, target)
    primary_parts = urlsplit(primary)
    if (
        base_parts.scheme == "https"
        and primary_parts.scheme == "http"
        and (base_parts.hostname or "").lower() == (primary_parts.hostname or "").lower()
        and primary_parts.port in (None, 80)
    ):
        netloc = primary_parts.hostname or ""
        primary = urlunsplit(("https", netloc, primary_parts.path, primary_parts.query, ""))

    candidates: List[str] = [primary]

    # If the endpoint shares the same host and lacks the reverse-proxy mount prefix
    # present on the SSE URL, build prefix-preserved fallback candidates.
    if (
        (base_parts.hostname or "").lower() == (primary_parts.hostname or "").lower()
        and primary_parts.path.startswith("/")
    ):
        base_path = base_parts.path or ""
        base_dir = base_path.rsplit("/", 1)[0] if "/" in base_path else ""
        if base_dir and not primary_parts.path.startswith(base_dir + "/") and primary_parts.path != base_dir:
            segments = [seg for seg in base_dir.split("/") if seg]
            # Prefer a prefix whose stripped tail overlaps the start of primary_parts.path
            # (e.g. base_dir=/S0UMN/mcp + path=/mcp/messages -> /S0UMN/mcp/messages).
            ordered_prefixes: List[str] = []
            for cut in range(len(segments) - 1, 0, -1):
                tail = "/" + "/".join(segments[cut:])
                if primary_parts.path == tail or primary_parts.path.startswith(tail + "/"):
                    ordered_prefixes.append("/" + "/".join(segments[:cut]))
            for cut in range(len(segments), 0, -1):
                prefix = "/" + "/".join(segments[:cut])
                if prefix not in ordered_prefixes:
                    ordered_prefixes.append(prefix)
            for prefix in ordered_prefixes:
                if primary_parts.path.startswith(prefix + "/") or primary_parts.path == prefix:
                    continue
                prefixed = urlunsplit((
                    primary_parts.scheme,
                    primary_parts.netloc,
                    prefix + primary_parts.path,
                    primary_parts.query,
                    "",
                ))
                if prefixed not in candidates:
                    candidates.append(prefixed)

    return candidates


async def _post_json_preserving_method(
    client: httpx.AsyncClient,
    url: str,
    headers: Mapping[str, str],
    body: Mapping[str, Any],
    timeout: httpx.Timeout,
) -> Tuple[httpx.Response, str]:
    """Execute POST while preserving method/body across 301/302/307/308 redirects."""
    current_url = url
    current_headers = dict(headers)
    for _ in range(_MAX_POST_REDIRECTS + 1):
        resp = await client.post(
            current_url,
            headers=current_headers,
            json=body,
            timeout=timeout,
            follow_redirects=False,
        )
        if resp.status_code in _POST_REDIRECT_CODES and resp.headers.get("location"):
            next_url = urljoin(current_url, resp.headers["location"].strip())
            current_headers = _headers_for_redirect(current_headers, current_url, next_url)
            current_url = next_url
            continue
        return resp, current_url
    raise McpError(f"MCP POST 重定向次数过多（>{_MAX_POST_REDIRECTS} 次）。")


class McpError(Exception):
    """Base error for MCP transport or protocol failures."""


class McpUnauthorizedError(McpError):
    """Raised when a remote MCP server responds with HTTP 401 Unauthorized."""


class McpTransportClosedError(McpError):
    """Raised when an underlying transport disconnects before delivering a reply."""


class McpTimeoutError(McpError):
    """Raised when an MCP request exceeds its configured timeout."""


class McpCancelledError(McpError):
    """Raised when an in-flight MCP call is cancelled by a user stop signal."""


class McpRpcError(McpError):
    """Raised when the MCP server returns a JSON-RPC error object."""

    def __init__(self, code: Any, message: str, data: Any = None):
        self.code = code
        self.rpc_message = str(message or "MCP RPC error")
        self.data = data
        detail = f"MCP 错误 ({code}): {self.rpc_message}" if code is not None else f"MCP 错误: {self.rpc_message}"
        super().__init__(detail)


async def _await_with_stop(
    coro: Any,
    *,
    timeout: float,
    stop_event: Optional[asyncio.Event] = None,
) -> Any:
    """Await ``coro`` with both timeout and optional cooperative ``stop_event``."""
    task = asyncio.ensure_future(coro)
    stop_task: Optional[asyncio.Task[Any]] = None
    try:
        if stop_event is not None:
            if stop_event.is_set():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                raise McpCancelledError("操作已停止。")
            stop_task = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {task, stop_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                task.cancel()
                stop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await stop_task
                raise McpTimeoutError(f"MCP 请求超时（>{int(timeout)} 秒）。")
            if stop_task in done and task not in done:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                raise McpCancelledError("操作已停止。")
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stop_task
            return task.result()
        try:
            return await asyncio.wait_for(task, timeout=timeout)
        except asyncio.TimeoutError as exc:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            raise McpTimeoutError(f"MCP 请求超时（>{int(timeout)} 秒）。") from exc
    except BaseException:
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
        if not task.done():
            task.cancel()
        raise


def _iter_sse_lines(raw_lines: List[str]) -> List[Tuple[str, str]]:
    """Parse SSE text lines into ``(event_name, data_payload)`` tuples."""
    events: List[Tuple[str, str]] = []
    event_name = ""
    data_lines: List[str] = []
    for line in raw_lines:
        if line == "":
            if data_lines:
                events.append((event_name or "message", "\n".join(data_lines)))
                event_name = ""
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "event":
            event_name = value
        elif field == "data":
            data_lines.append(value)
    if data_lines:
        events.append((event_name or "message", "\n".join(data_lines)))
    return events


class _SseStreamDecoder:
    """Incremental WHATWG SSE event decoder."""

    def __init__(self) -> None:
        self._event_name = ""
        self._data_lines: List[str] = []

    def feed_line(self, raw_line: str) -> Optional[Tuple[str, str]]:
        line = raw_line.rstrip("\r\n")
        if line == "":
            if not self._data_lines:
                self._event_name = ""
                return None
            event = (self._event_name or "message", "\n".join(self._data_lines))
            self._event_name = ""
            self._data_lines = []
            return event
        if line.startswith(":"):
            return None
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "event":
            self._event_name = value
        elif field == "data":
            self._data_lines.append(value)
        return None

    def flush(self) -> Optional[Tuple[str, str]]:
        if not self._data_lines:
            self._event_name = ""
            return None
        event = (self._event_name or "message", "\n".join(self._data_lines))
        self._event_name = ""
        self._data_lines = []
        return event


def _extract_rpc_result(message: Mapping[str, Any]) -> Any:
    if "error" in message and message["error"] is not None:
        err = message["error"]
        if isinstance(err, Mapping):
            raise McpRpcError(err.get("code"), str(err.get("message") or "MCP RPC error"), err.get("data"))
        raise McpRpcError(None, str(err))
    return message.get("result")


class BaseMcpTransport:
    """Abstract JSON-RPC 2.0 transport."""

    def __init__(self, *, on_tools_changed: Optional[Callable[[], None]] = None):
        self._on_tools_changed = on_tools_changed
        self._next_id = 0
        self._protocol_version: str = MCP_PROTOCOL_VERSION
        self._closed = False

    def next_request_id(self) -> int:
        self._next_id += 1
        return self._next_id

    @property
    def is_connected(self) -> bool:
        return not self._closed

    def set_protocol_version(self, version: str) -> None:
        if version:
            self._protocol_version = version

    def _note_notification(self, message: Mapping[str, Any]) -> None:
        method = str(message.get("method") or "")
        if method == "notifications/tools/list_changed" and callable(self._on_tools_changed):
            try:
                self._on_tools_changed()
            except Exception:
                pass

    async def start(self, *, timeout: float) -> None:
        raise NotImplementedError

    async def send_request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = MCP_DEFAULT_TIMEOUT,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Any:
        raise NotImplementedError

    async def send_notification(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        self._closed = True


class StdioMcpTransport(BaseMcpTransport):
    """MCP JSON-RPC 2.0 over newline-delimited stdin/stdout subprocess pipes."""

    def __init__(
        self,
        command: str,
        args: List[str],
        *,
        env: Optional[Mapping[str, str]] = None,
        cwd: str = "",
        on_tools_changed: Optional[Callable[[], None]] = None,
    ):
        super().__init__(on_tools_changed=on_tools_changed)
        self.command = command
        self.args = list(args)
        self.env = dict(env or {})
        self.cwd = cwd
        self._process: Optional[asyncio.subprocess.Process] = None
        self._stdout_task: Optional[asyncio.Task[Any]] = None
        self._stderr_task: Optional[asyncio.Task[Any]] = None
        self._write_lock = asyncio.Lock()
        self._pending: Dict[Any, asyncio.Future[Any]] = {}
        self._stderr_tail: deque[str] = deque(maxlen=_MAX_STDERR_LINES)
        self._closed_reason: Optional[str] = None

    @property
    def is_connected(self) -> bool:
        return (
            not self._closed
            and self._process is not None
            and self._process.returncode is None
        )

    def _stderr_hint(self) -> str:
        lines = [line for line in self._stderr_tail if line.strip()]
        if not lines:
            return ""
        tail = " | ".join(lines[-5:])
        return f"（stderr: {tail[:400]}）"

    async def start(self, *, timeout: float) -> None:
        resolved = shutil.which(self.command) or self.command
        merged_env = dict(os.environ)
        merged_env.update(self.env)
        cwd = self.cwd or None
        if cwd and not os.path.isdir(cwd):
            raise McpError(f"stdio 工作目录不存在：{cwd}")
        spawn_kwargs: Dict[str, Any] = {}
        if os.name != "nt":
            spawn_kwargs["start_new_session"] = True
        else:
            spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            self._process = await asyncio.create_subprocess_exec(
                resolved,
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=merged_env,
                cwd=cwd,
                **spawn_kwargs,
            )
        except FileNotFoundError as exc:
            raise McpError(f"找不到 MCP 可执行文件：{self.command}") from exc
        except OSError as exc:
            raise McpError(f"启动 MCP 进程失败：{exc}") from exc

        self._closed = False
        self._closed_reason = None
        self._stdout_task = asyncio.create_task(self._read_stdout_loop())
        self._stderr_task = asyncio.create_task(self._read_stderr_loop())

    async def _write_json(self, payload: Mapping[str, Any]) -> None:
        if not self.is_connected or self._process is None or self._process.stdin is None:
            raise McpTransportClosedError(f"MCP 进程未运行或已退出{self._stderr_hint()}")
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self._process.stdin.write(raw)
                await self._process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise McpTransportClosedError(f"写入 MCP 进程失败：{exc}{self._stderr_hint()}") from exc

    async def _read_stderr_loop(self) -> None:
        proc = self._process
        if proc is None or proc.stderr is None:
            return
        buf = bytearray()
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    line = bytes(buf[:idx]).decode("utf-8", errors="replace").rstrip("\r")
                    del buf[: idx + 1]
                    if line.strip():
                        self._stderr_tail.append(line[:500])
                if len(buf) > 8192:
                    self._stderr_tail.append(bytes(buf[:500]).decode("utf-8", errors="replace"))
                    buf.clear()
        except asyncio.CancelledError:
            return
        except Exception:
            return
        if buf:
            text = bytes(buf).decode("utf-8", errors="replace").strip()
            if text:
                self._stderr_tail.append(text[:500])

    async def _read_stdout_loop(self) -> None:
        proc = self._process
        if proc is None or proc.stdout is None:
            return
        buf = bytearray()
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > _MAX_STDIO_LINE_BYTES and b"\n" not in buf:
                    self._closed_reason = "MCP stdout 单行响应超过 32 MiB 上限。"
                    self._fail_pending(McpError(self._closed_reason))
                    buf.clear()
                    break
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    raw_line = bytes(buf[:idx])
                    del buf[: idx + 1]
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    await self._handle_incoming_line(line)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self._closed_reason = f"读取 MCP stdout 异常：{exc}"
        finally:
            if proc.returncode is None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=0.2)
            code = proc.returncode
            reason = self._closed_reason or f"MCP 进程已退出（返回码 {code}）{self._stderr_hint()}"
            self._fail_pending(McpTransportClosedError(reason))

    async def _handle_incoming_line(self, line: str) -> None:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            logger.debug("Ignoring non-JSON MCP stdout line: %s", line[:160])
            return
        messages = payload if isinstance(payload, list) else [payload]
        for msg in messages:
            if not isinstance(msg, Mapping):
                continue
            await self._dispatch_message(msg)

    async def _dispatch_message(self, msg: Mapping[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = isinstance(msg.get("method"), str)
        if has_id and not has_method:
            fut = self._pending.pop(msg["id"], None)
            if fut is not None and not fut.done():
                fut.set_result(msg)
            return
        if has_id and has_method:
            # Server-initiated JSON-RPC request (e.g. ping)
            method = str(msg["method"])
            if method == "ping":
                with contextlib.suppress(Exception):
                    await self._write_json({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
            else:
                with contextlib.suppress(Exception):
                    await self._write_json({
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32601, "message": f"Method not supported by client: {method}"},
                    })
            return
        if has_method:
            self._note_notification(msg)

    def _fail_pending(self, exc: Exception) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    async def send_request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = MCP_DEFAULT_TIMEOUT,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Any:
        req_id = self.next_request_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        body: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        try:
            await self._write_json(body)
            response = await _await_with_stop(fut, timeout=timeout, stop_event=stop_event)
        except McpCancelledError:
            self._pending.pop(req_id, None)
            with contextlib.suppress(Exception):
                await self.send_notification("notifications/cancelled", {"requestId": req_id, "reason": "User requested stop"})
            raise
        except BaseException:
            self._pending.pop(req_id, None)
            raise
        return _extract_rpc_result(response)

    async def send_notification(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        body: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        await asyncio.wait_for(self._write_json(body), timeout=timeout)

    async def close(self) -> None:
        self._closed = True
        self._fail_pending(McpTransportClosedError("MCP 连接已关闭。"))
        proc = self._process
        self._process = None
        if proc is not None:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
            if proc.returncode is None:
                await self._terminate_process_group(proc, force=False)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
            if proc.returncode is None:
                await self._terminate_process_group(proc, force=True)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._stdout_task = None
        self._stderr_task = None

    @staticmethod
    async def _terminate_process_group(proc: asyncio.subprocess.Process, *, force: bool) -> None:
        """按进程组终止 stdio MCP 子进程树，避免 npx/uvx 等留下孤儿孙进程。"""
        if proc.returncode is not None:
            return
        if os.name != "nt":
            sig = signal.SIGKILL if force else signal.SIGTERM
            try:
                os.killpg(os.getpgid(proc.pid), sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        elif force and proc.pid:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/F", "/T", "/PID", str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=2.0)
                return
            except Exception:
                pass
        with contextlib.suppress(ProcessLookupError, OSError):
            if force:
                proc.kill()
            else:
                proc.terminate()


class StreamableHttpMcpTransport(BaseMcpTransport):
    """MCP Streamable HTTP transport (spec 2025-03-26+)."""

    def __init__(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        on_tools_changed: Optional[Callable[[], None]] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        super().__init__(on_tools_changed=on_tools_changed)
        self.url = url
        self._effective_url = url
        self.custom_headers = dict(headers or {})
        self._external_client = http_client is not None
        self._client: Optional[httpx.AsyncClient] = http_client
        self._session_id: Optional[str] = None

    @property
    def is_connected(self) -> bool:
        return not self._closed and self._client is not None

    async def start(self, *, timeout: float) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=True, trust_env=True)
        self._closed = False
        self._session_id = None
        self._effective_url = self.url

    def _build_headers(self, *, include_protocol: bool = True) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.custom_headers)
        if include_protocol and self._protocol_version:
            headers.setdefault("MCP-Protocol-Version", self._protocol_version)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _post_rpc(
        self,
        body: Mapping[str, Any],
        *,
        expect_id: Optional[int],
        timeout: float,
    ) -> Any:
        if self._client is None or self._closed:
            raise McpTransportClosedError("MCP HTTP 客户端未启动或已关闭。")
        req_headers = self._build_headers(include_protocol=body.get("method") != "initialize")
        req_timeout = httpx.Timeout(timeout, connect=min(timeout, 15.0))
        current_url = self._effective_url
        current_headers = dict(req_headers)
        try:
            for _ in range(_MAX_POST_REDIRECTS + 1):
                async with self._client.stream(
                    "POST",
                    current_url,
                    headers=current_headers,
                    json=body,
                    timeout=req_timeout,
                    follow_redirects=False,
                ) as resp:
                    if resp.status_code in _POST_REDIRECT_CODES and resp.headers.get("location"):
                        next_url = urljoin(current_url, resp.headers["location"].strip())
                        current_headers = _headers_for_redirect(current_headers, current_url, next_url)
                        if resp.status_code in {301, 308}:
                            self._effective_url = next_url
                        current_url = next_url
                        continue
                    sid = resp.headers.get("mcp-session-id")
                    if sid:
                        self._session_id = sid.strip()
                    if resp.status_code == 404 and self._session_id and body.get("method") != "initialize":
                        self._session_id = None
                        raise McpTransportClosedError("MCP HTTP 会话已失效（404），需重新连接。")
                    if resp.status_code == 405:
                        raise McpError(
                            "远程地址拒绝 POST（HTTP 405）。如该服务是旧版 MCP SSE 接口，请将传输方式改为 sse。"
                        )
                    if resp.status_code == 202:
                        if expect_id is None:
                            return None
                        raise McpError("MCP 服务器返回 HTTP 202 但未返回 JSON-RPC 响应体。")
                    if resp.status_code >= 400:
                        raw_err = (await resp.aread()).decode("utf-8", errors="replace").strip()
                        snippet = f"：{raw_err[:300]}" if raw_err else ""
                        if resp.status_code == 401:
                            raise McpUnauthorizedError(f"MCP HTTP 请求失败（HTTP 401）{snippet}")
                        raise McpError(f"MCP HTTP 请求失败（HTTP {resp.status_code}）{snippet}")

                    content_type = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" in content_type:
                        decoder = _SseStreamDecoder()
                        async for raw_line in resp.aiter_lines():
                            event = decoder.feed_line(raw_line)
                            if event is None:
                                continue
                            matched = self._inspect_sse_event(event, expect_id)
                            if matched is not None:
                                return _extract_rpc_result(matched)
                        tail = decoder.flush()
                        if tail is not None:
                            matched = self._inspect_sse_event(tail, expect_id)
                            if matched is not None:
                                return _extract_rpc_result(matched)
                        if expect_id is None:
                            return None
                        raise McpTransportClosedError("MCP SSE 响应流在返回结果前结束。")

                    raw_bytes = await resp.aread()
                    if not raw_bytes.strip():
                        if expect_id is None:
                            return None
                        raise McpError("MCP 服务器返回了空响应。")
                    try:
                        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError as exc:
                        raise McpError(f"MCP 服务器返回了无效 JSON：{exc}") from exc
                    if expect_id is None:
                        return None
                    matched = self._find_response_in_payload(data, expect_id)
                    if matched is None:
                        raise McpError("MCP 响应中缺少匹配的 JSON-RPC id。")
                    return _extract_rpc_result(matched)
            raise McpError(f"MCP HTTP 重定向次数过多（>{_MAX_POST_REDIRECTS} 次）。")
        except httpx.TimeoutException as exc:
            raise McpTimeoutError(f"MCP HTTP 请求超时（>{int(timeout)} 秒）。") from exc
        except httpx.HTTPError as exc:
            raise McpTransportClosedError(f"MCP HTTP 网络错误：{exc}") from exc

    def _inspect_sse_event(
        self,
        event: Tuple[str, str],
        expect_id: Optional[int],
    ) -> Optional[Mapping[str, Any]]:
        _event_name, data_str = event
        if not data_str.strip():
            return None
        try:
            payload = json.loads(data_str)
        except json.JSONDecodeError:
            return None
        return self._find_response_in_payload(payload, expect_id)

    def _find_response_in_payload(
        self,
        payload: Any,
        expect_id: Optional[int],
    ) -> Optional[Mapping[str, Any]]:
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if "method" in item and ("id" not in item or item["id"] is None):
                self._note_notification(item)
                continue
            if expect_id is not None and item.get("id") == expect_id and ("result" in item or "error" in item):
                return item
        return None

    async def send_request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = MCP_DEFAULT_TIMEOUT,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Any:
        req_id = self.next_request_id()
        body: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        return await _await_with_stop(
            self._post_rpc(body, expect_id=req_id, timeout=timeout),
            timeout=timeout,
            stop_event=stop_event,
        )

    async def send_notification(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        body: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        await self._post_rpc(body, expect_id=None, timeout=timeout)

    async def close(self) -> None:
        self._closed = True
        client = self._client
        sid = self._session_id
        self._session_id = None
        if client is not None and sid:
            with contextlib.suppress(Exception):
                await client.delete(
                    self._effective_url,
                    headers={**self.custom_headers, "Mcp-Session-Id": sid},
                    timeout=3.0,
                )
        if client is not None and not self._external_client:
            with contextlib.suppress(Exception):
                await client.aclose()
        if not self._external_client:
            self._client = None


class LegacySseMcpTransport(BaseMcpTransport):
    """Legacy MCP HTTP+SSE transport (spec 2024-11-05): GET /sse + POST endpoint."""

    def __init__(
        self,
        url: str,
        *,
        headers: Optional[Mapping[str, str]] = None,
        on_tools_changed: Optional[Callable[[], None]] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        super().__init__(on_tools_changed=on_tools_changed)
        self.url = url
        self._connected_url = url
        self.custom_headers = dict(headers or {})
        self._external_client = http_client is not None
        self._client: Optional[httpx.AsyncClient] = http_client
        self._endpoint_url: Optional[str] = None
        self._endpoint_candidates: List[str] = []
        self._endpoint_ready: Optional[asyncio.Future[str]] = None
        self._sse_task: Optional[asyncio.Task[Any]] = None
        self._pending: Dict[Any, asyncio.Future[Any]] = {}

    @property
    def is_connected(self) -> bool:
        return (
            not self._closed
            and self._client is not None
            and self._endpoint_url is not None
            and self._sse_task is not None
            and not self._sse_task.done()
        )

    async def start(self, *, timeout: float) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=True, trust_env=True)
        self._closed = False
        self._connected_url = self.url
        self._endpoint_url = None
        self._endpoint_candidates = []
        loop = asyncio.get_running_loop()
        self._endpoint_ready = loop.create_future()
        self._sse_task = asyncio.create_task(self._sse_loop())
        try:
            self._endpoint_url = await asyncio.wait_for(self._endpoint_ready, timeout=min(timeout, 20.0))
        except asyncio.TimeoutError as exc:
            await self.close()
            raise McpTimeoutError("等待旧版 MCP SSE endpoint 事件超时。") from exc
        except BaseException:
            await self.close()
            raise

    async def _sse_loop(self) -> None:
        assert self._client is not None
        headers = {"Accept": "text/event-stream", **self.custom_headers}
        try:
            async with self._client.stream(
                "GET",
                self.url,
                headers=headers,
                timeout=httpx.Timeout(None, connect=15.0),
                follow_redirects=True,
            ) as resp:
                if resp.status_code >= 400:
                    raw = (await resp.aread()).decode("utf-8", errors="replace").strip()
                    snippet = f"：{raw[:300]}" if raw else ""
                    if resp.status_code == 401:
                        raise McpUnauthorizedError(f"MCP SSE 连接失败（HTTP 401）{snippet}")
                    raise McpError(f"MCP SSE 连接失败（HTTP {resp.status_code}）{snippet}")
                self._connected_url = str(resp.url)
                decoder = _SseStreamDecoder()
                async for raw_line in resp.aiter_lines():
                    event = decoder.feed_line(raw_line)
                    if event is not None:
                        await self._handle_sse_event(*event)
                tail = decoder.flush()
                if tail is not None:
                    await self._handle_sse_event(*tail)
            err = McpTransportClosedError("MCP SSE 长连接已断开。")
        except asyncio.CancelledError:
            return
        except McpError as exc:
            err = exc
        except httpx.HTTPError as exc:
            err = McpTransportClosedError(f"MCP SSE 网络错误：{exc}")
        except Exception as exc:
            err = McpTransportClosedError(f"MCP SSE 异常：{exc}")

        if self._endpoint_ready is not None and not self._endpoint_ready.done():
            self._endpoint_ready.set_exception(err)
        self._fail_pending(err)

    async def _handle_sse_event(self, event_name: str, data_str: str) -> None:
        if event_name == "endpoint":
            candidates = _resolve_sse_endpoint_candidates(self._connected_url or self.url, data_str)
            if candidates:
                self._endpoint_candidates = candidates
                self._endpoint_url = candidates[0]
                if self._endpoint_ready is not None and not self._endpoint_ready.done():
                    self._endpoint_ready.set_result(candidates[0])
            return
        if not data_str.strip():
            return
        try:
            payload = json.loads(data_str)
        except json.JSONDecodeError:
            return
        items = payload if isinstance(payload, list) else [payload]
        for msg in items:
            if not isinstance(msg, Mapping):
                continue
            has_id = "id" in msg and msg["id"] is not None
            has_method = isinstance(msg.get("method"), str)
            if has_id and not has_method:
                fut = self._pending.pop(msg["id"], None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
            elif has_id and has_method and msg.get("method") == "ping" and self._endpoint_url:
                with contextlib.suppress(Exception):
                    await self._post_message({"jsonrpc": "2.0", "id": msg["id"], "result": {}}, timeout=5.0)
            elif has_method:
                self._note_notification(msg)

    async def _post_message(self, body: Mapping[str, Any], *, timeout: float) -> Optional[Mapping[str, Any]]:
        if self._client is None or not self._endpoint_url or self._closed:
            raise McpTransportClosedError("MCP SSE 会话未就绪或已关闭。")
        headers = {"Content-Type": "application/json", **self.custom_headers}
        req_timeout = httpx.Timeout(timeout, connect=min(timeout, 15.0))

        targets = [self._endpoint_url] + [c for c in self._endpoint_candidates if c != self._endpoint_url]
        resp: Optional[httpx.Response] = None
        final_url = self._endpoint_url

        try:
            for index, target_url in enumerate(targets):
                resp, final_url = await _post_json_preserving_method(
                    self._client, target_url, headers, body, req_timeout
                )
                if resp.status_code in {404, 405} and index + 1 < len(targets):
                    continue
                if resp.status_code < 400 and final_url != self._endpoint_url:
                    self._endpoint_url = final_url
                break
        except httpx.TimeoutException as exc:
            raise McpTimeoutError(f"MCP SSE POST 请求超时（>{int(timeout)} 秒）。") from exc
        except httpx.HTTPError as exc:
            raise McpTransportClosedError(f"MCP SSE POST 网络错误：{exc}") from exc

        assert resp is not None
        if resp.status_code >= 400:
            snippet = f"：{resp.text.strip()[:300]}" if resp.text.strip() else ""
            allow = resp.headers.get("allow")
            allow_note = f"，Allow: {allow}" if allow else ""
            msg = f"MCP SSE POST 失败（HTTP {resp.status_code}，目标 {_safe_url_for_error(final_url)}{allow_note}）{snippet}"
            if resp.status_code == 401:
                raise McpUnauthorizedError(msg)
            raise McpError(msg)
        # Some servers return inline JSON-RPC directly on 200 OK instead of SSE push.
        if resp.status_code == 200 and "application/json" in (resp.headers.get("content-type") or "").lower():
            with contextlib.suppress(ValueError):
                parsed = resp.json()
                if isinstance(parsed, Mapping) and ("result" in parsed or "error" in parsed):
                    return parsed
        return None

    def _fail_pending(self, exc: Exception) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    async def send_request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = MCP_DEFAULT_TIMEOUT,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Any:
        if not self.is_connected:
            raise McpTransportClosedError("MCP SSE 未连接。")
        req_id = self.next_request_id()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = fut
        body: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        deadline = time.monotonic() + float(timeout)
        try:
            inline = await _await_with_stop(
                self._post_message(body, timeout=timeout),
                timeout=timeout,
                stop_event=stop_event,
            )
            if inline is not None and inline.get("id") == req_id:
                self._pending.pop(req_id, None)
                return _extract_rpc_result(inline)
            remaining = max(0.05, deadline - time.monotonic())
            response = await _await_with_stop(fut, timeout=remaining, stop_event=stop_event)
        except McpCancelledError:
            self._pending.pop(req_id, None)
            with contextlib.suppress(Exception):
                await self.send_notification("notifications/cancelled", {"requestId": req_id, "reason": "User requested stop"})
            raise
        except BaseException:
            self._pending.pop(req_id, None)
            raise
        return _extract_rpc_result(response)

    async def send_notification(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        body: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        await self._post_message(body, timeout=timeout)

    async def close(self) -> None:
        self._closed = True
        self._fail_pending(McpTransportClosedError("MCP SSE 连接已关闭。"))
        if self._endpoint_ready is not None and not self._endpoint_ready.done():
            self._endpoint_ready.cancel()
        task = self._sse_task
        self._sse_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        client = self._client
        if client is not None and not self._external_client:
            with contextlib.suppress(Exception):
                await client.aclose()
        if not self._external_client:
            self._client = None


def create_transport(
    server: Mapping[str, Any],
    *,
    on_tools_changed: Optional[Callable[[], None]] = None,
    http_client: Optional[httpx.AsyncClient] = None,
) -> BaseMcpTransport:
    transport = str(server.get("transport") or "stdio")
    if transport == "stdio":
        return StdioMcpTransport(
            command=str(server.get("command") or ""),
            args=list(server.get("args") or []),
            env=server.get("env") if isinstance(server.get("env"), Mapping) else {},
            cwd=str(server.get("cwd") or ""),
            on_tools_changed=on_tools_changed,
        )
    if transport == "streamable_http":
        return StreamableHttpMcpTransport(
            url=str(server.get("url") or ""),
            headers=server.get("headers") if isinstance(server.get("headers"), Mapping) else {},
            on_tools_changed=on_tools_changed,
            http_client=http_client,
        )
    if transport == "sse":
        return LegacySseMcpTransport(
            url=str(server.get("url") or ""),
            headers=server.get("headers") if isinstance(server.get("headers"), Mapping) else {},
            on_tools_changed=on_tools_changed,
            http_client=http_client,
        )
    raise McpError(f"不支持的传输方式：{transport}")


class McpClientSession:
    """High-level MCP client session managing handshake, tool discovery, and calls."""

    def __init__(self, transport: BaseMcpTransport, *, timeout: float = MCP_DEFAULT_TIMEOUT):
        self.transport = transport
        self.timeout = float(timeout)
        self.server_info: Dict[str, Any] = {}
        self.capabilities: Dict[str, Any] = {}
        self.protocol_version: str = MCP_PROTOCOL_VERSION
        self.connected_at: Optional[float] = None

    @property
    def is_connected(self) -> bool:
        return self.transport.is_connected and self.connected_at is not None

    async def connect(self, *, timeout: Optional[float] = None) -> Dict[str, Any]:
        eff_timeout = float(timeout if timeout is not None else self.timeout)
        await self.transport.start(timeout=eff_timeout)
        try:
            init_result = await self.transport.send_request(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": dict(MCP_CLIENT_INFO),
                },
                timeout=eff_timeout,
            )
            if not isinstance(init_result, Mapping):
                raise McpError("MCP initialize 返回格式无效。")
            negotiated = str(init_result.get("protocolVersion") or MCP_PROTOCOL_VERSION)
            self.protocol_version = negotiated
            self.transport.set_protocol_version(negotiated)
            self.server_info = dict(init_result.get("serverInfo") or {}) if isinstance(init_result.get("serverInfo"), Mapping) else {}
            self.capabilities = dict(init_result.get("capabilities") or {}) if isinstance(init_result.get("capabilities"), Mapping) else {}
            with contextlib.suppress(McpError):
                await self.transport.send_notification("notifications/initialized", timeout=min(eff_timeout, 10.0))
            self.connected_at = time.time()
            return dict(init_result)
        except BaseException:
            await self.close()
            raise

    async def list_tools(self, *, timeout: Optional[float] = None) -> List[Dict[str, Any]]:
        eff_timeout = float(timeout if timeout is not None else self.timeout)
        tools: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_TOOL_LIST_PAGES):
            params: Optional[Dict[str, Any]] = {"cursor": cursor} if cursor else None
            result = await self.transport.send_request("tools/list", params, timeout=eff_timeout)
            if not isinstance(result, Mapping):
                raise McpError("MCP tools/list 返回格式无效。")
            raw_tools = result.get("tools") or []
            if not isinstance(raw_tools, list):
                raise McpError("MCP tools/list 的 tools 字段必须是列表。")
            for item in raw_tools:
                if not isinstance(item, Mapping):
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                schema = sanitize_json_schema(item.get("inputSchema") or item.get("parameters"))
                tools.append({
                    "name": name,
                    "description": str(item.get("description") or "").strip(),
                    "inputSchema": schema,
                })
                if len(tools) >= _MAX_TOOLS_PER_SERVER:
                    return tools
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return tools

    async def call_tool(
        self,
        tool_name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Dict[str, Any]:
        eff_timeout = float(timeout if timeout is not None else self.timeout)
        result = await self.transport.send_request(
            "tools/call",
            {"name": tool_name, "arguments": dict(arguments or {})},
            timeout=eff_timeout,
            stop_event=stop_event,
        )
        if not isinstance(result, Mapping):
            return {"isError": False, "content": [{"type": "text", "text": str(result)}]}
        return dict(result)

    async def close(self) -> None:
        self.connected_at = None
        await self.transport.close()
