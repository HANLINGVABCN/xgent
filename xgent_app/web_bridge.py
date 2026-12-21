"""Web Chat 与对话核心之间的鸭子类型垫片。

process_conversation() 只需要 update.effective_chat.id、
update.message.reply_text()、update.callback_query 以及 context.bot 上的
几个发送方法——它并不检查这些对象是不是真的 telegram 类型。

shell_triggers.py 里的 _SelfTriggerUpdate / _SelfTriggerContext 已经用同样
的方式把后台触发任务接进了对话核心，这里照抄那个形状，因此 Agent 模式、
协议执行、记忆写入、停止语义全部自动继承，无需在对话核心里加任何分支。

本模块不 import telegram，也不依赖 sections 命名空间，可以直接单测。
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import copy
import functools
import io
import json
import logging
import mimetypes
import ntpath
import os
import queue
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from xgent_app.web_media import current_media_presentation
from xgent_app.web_display import present_web_frame
from xgent_app.ui_history import UiHistoryError, capture_ui_frame, resolve_callback

# deliver_op_to_bot 要把 Telegram 的异常分成两类交给 fanout：
#   永久性（BadRequest / Forbidden）-> OpNotDeliverable，直接丢；
#   暂时性（TimedOut / NetworkError / RetryAfter）-> OpTransientError，走熔断。
# 分类必须按**异常类型**而不是按报错文案：文案白名单漏掉哪一种，那一种就会
# 被当成"网络故障"无限重试、卡死整条待发队列（历史上已经复发过多次）。
# 保持可选导入：模块其余部分仍然不硬依赖 telegram 包。
try:
    from telegram.error import (
        BadRequest as _TgBadRequest,
        Forbidden as _TgForbidden,
        NetworkError as _TgNetworkError,
        RetryAfter as _TgRetryAfter,
        TimedOut as _TgTimedOut,
    )
except ImportError:  # pragma: no cover
    _TgBadRequest = type(None)  # 永远不会 isinstance 命中
    _TgForbidden = type(None)
    _TgNetworkError = type(None)
    _TgRetryAfter = type(None)
    _TgTimedOut = type(None)

logger = logging.getLogger(__name__)

# 单次 Telegram 调用的上限。PTB 那层是 read/write 30s + connect 15s，但断连时
# 一轮对话要打几百次，逐条等满 30s 累计是小时级——通道层收得更紧，靠熔断把
# 后续调用变成 O(1) 跳过。上传类操作不套这个超时（见 fanout.UPLOAD_KINDS）。
_MIRROR_TG_CALL_TIMEOUT = 15.0
# 允许透传给底层 bot 方法的数值型 kwargs。白名单而不是全量透传：payload 要能
# JSON 序列化落库，随手塞进来的对象会让整条操作变成不可持久化。
_PASSTHROUGH_KWARGS = ("read_timeout", "write_timeout", "connect_timeout", "pool_timeout")

# 网页侧假 message_id 全局计数器。起始放到 1,000,000 以上，刻意避开真实
# Telegram message_id（通常是小整数），让前端 byMessageId 不会把 TG->Web 镜像
# 帧和网页原生帧搞混。WebBot / MirrorBot 共用这一个计数器，保证命令、按钮、
# 对话各自新建实例时 id 仍然唯一。
_LOGICAL_ID_BASE = 1_000_000
_WEB_MESSAGE_ID_LOCK = threading.Lock()
_web_message_id_counter = _LOGICAL_ID_BASE


def _allocate_web_message_id() -> int:
    global _web_message_id_counter
    with _WEB_MESSAGE_ID_LOCK:
        mid = _web_message_id_counter
        _web_message_id_counter += 1
        return mid


# TG->Web 镜像补丁的重入保护。key = id(ExtBot 类)，value = [depth, restore_fn]。
# 补丁是类级全局的：一旦某次 install 后 restore 没按预期成对执行（重入交错、
# install 与 try 之间抛异常），残留的 wrapper 会在下次 install 时被 getattr(cls)
# 当作“原方法”再次包裹——新 wrapper 转发 saved(real_bot, chat_id=..., text=...)，
# 而旧 wrapper 形参是 (*args, **kwargs)，会把 real_bot 收进 args[0]，再转发时
# real_bot 就落进原方法签名的 chat_id 位置，与关键字 chat_id 冲突，报
# “got multiple values for argument 'chat_id'”。用引用计数保证：已打补丁时只
# 增计数不重裹，最后一个 release 才真正还原类，从根上杜绝双层包裹。
_ACTIVE_MIRRORS: Dict[int, List[Any]] = {}
_outbound_telegram = contextvars.ContextVar('outbound_telegram', default=False)


def _without_reverse_mirror(function):
    """A Web/CLI delivery is not a new Telegram-origin message for Web to echo."""
    @functools.wraps(function)
    async def wrapped(*args, **kwargs):
        token = _outbound_telegram.set(True)
        try:
            return await function(*args, **kwargs)
        finally:
            _outbound_telegram.reset(token)
    return wrapped


class MediaTokenRegistry:
    """把 AI 要发给用户的本地文件映射成一个随机 token，供网页端用
    GET /api/media/<token> 拉取显示或下载。

    只登记服务端 Agent/media 模块已经决定要发给用户的文件路径——不是
    前端传路径进来读取任意文件，所以信任边界和现状的 sendfile/read 协议
    一致，不需要比它们更严格的目录白名单。

    token 用 secrets.token_urlsafe 生成，猜测空间足够大；注册表本身只是
    进程内存里的一个有界字典（FIFO 淘汰最旧的），长时间运行也不会无限
    增长。这里只服务实时帧；历史消息通过数据库附件关联获得稳定下载地址，
    不依赖这些进程内 token。
    """

    def __init__(self, max_entries: int = 500):
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries = collections.OrderedDict()
        self._owners = {}

    def register(self, abs_path: str, filename: str) -> str:
        mime_type, _ = mimetypes.guess_type(filename or abs_path)
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._entries[token] = (abs_path, filename, mime_type or "application/octet-stream")
            from xgent_app.conversations import current_scope
            scope = current_scope(required=False)
            if scope is not None:
                self._owners[token] = scope.conversation_id
            self._entries.move_to_end(token)
            while len(self._entries) > self._max_entries:
                old, _ = self._entries.popitem(last=False)
                self._owners.pop(old, None)
        return token

    def purge_conversation(self, cid):
        with self._lock:
            for token, owner in list(self._owners.items()):
                if owner == cid:
                    self._owners.pop(token, None)
                    self._entries.pop(token, None)

    def resolve(self, token: str):
        with self._lock:
            return self._entries.get(token)


def _local_path_from_send_arg(obj):
    """尽力从 send_photo/send_document 的 photo/document 参数里挖出本地磁盘路径。

    覆盖两种情况：打开的文件对象（open(path, 'rb')，取其 .name）和直接传
    绝对路径字符串——这已经覆盖了 services.py 的媒体发送、
    agent_file_delivery.py、agent_sendfile.py 里小于等于 50MB 直发这几条
    最常用路径。特意排除 file:// 前缀（本地 Bot API 容器内路径，宿主机上
    不存在对应文件，注册了也读不到）。拿不到路径时返回 None，调用方据此
    跳过下载 token 注册，保持现状的纯文字提示，不引入死链接。
    """
    if isinstance(obj, str):
        if obj.startswith("file://") or "://" in obj:
            return None
        return os.path.abspath(obj) if os.path.isfile(obj) else None
    name = getattr(obj, "name", None)
    if isinstance(name, str) and os.path.isfile(name):
        return os.path.abspath(name)
    return None


def _media_filename(obj: Any, filename: Optional[str] = None, fallback: str = "file") -> str:
    name = filename or getattr(obj, "filename", None) or getattr(obj, "name", None)
    if not name and isinstance(obj, str) and _local_path_from_send_arg(obj):
        name = obj
    return ntpath.basename(str(name)) if name else fallback


def _snapshot_transient_media(obj: Any) -> Any:
    """在异步出队前将易失的文件流/InputFile 快照为 bytes。

    避免调用方退出 ``with open(...)`` / ``with BytesIO(...)`` 后后台 ChannelWorker
    才读取句柄触发 ``ValueError: read of closed file``，并保证网络重试每次都从偏移 0 重发。
    """
    if obj is None or isinstance(obj, (str, os.PathLike)):
        return obj
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return bytes(obj)
    if hasattr(obj, "input_file_content"):
        content = getattr(obj, "input_file_content", None)
        if isinstance(content, (bytes, bytearray, memoryview)):
            return bytes(content)
        if callable(getattr(content, "read", None)):
            obj = content
        else:
            return obj
    read_fn = getattr(obj, "read", None)
    if callable(read_fn):
        pos = None
        seekable = getattr(obj, "seekable", None)
        if callable(seekable):
            with contextlib.suppress(Exception):
                if seekable():
                    pos = obj.tell()
        data = read_fn()
        if pos is not None:
            with contextlib.suppress(Exception):
                obj.seek(pos)
        if isinstance(data, str):
            return data.encode("utf-8")
        if isinstance(data, (bytes, bytearray, memoryview)):
            return bytes(data)
    return obj


# 进程级单例：Web 服务器路由（web_server.py 的 GET /api/media/<token>）与
# 这里的 send_photo/send_document 共用同一份注册表，前者按 token 查文件，
# 后者往里面登记文件。放在模块级而不是塞进某个类实例，是因为 WebBot /
# MirrorBot 每次命令/回调/对话都会新建实例，token 必须能跨实例存活直到
# 前端点击下载那一刻。
MEDIA_TOKEN_REGISTRY = MediaTokenRegistry()


def _offer(q: "queue.Queue[Optional[Dict[str, Any]]]", item: Optional[Dict[str, Any]]) -> None:
    """向单条队列投递；满了就丢它自己最旧的一帧腾位置。绝不阻塞。"""
    try:
        q.put_nowait(item)
    except queue.Full:
        # 这个消费端跟不上（浏览器关了但连接还没断干净）。丢最旧的一帧，
        # 宁可让那个页面少显示一段，也不能把持有全局对话锁的协程卡住。
        try:
            q.get_nowait()
            q.put_nowait(item)
        except (queue.Empty, queue.Full):
            pass


def _offer_async(
    loop: asyncio.AbstractEventLoop,
    q: "asyncio.Queue[Optional[Dict[str, Any]]]",
    item: Optional[Dict[str, Any]],
) -> None:
    """跨线程非阻塞向 ASGI 订阅队列投递；满队淘汰最旧帧。"""
    def _deliver() -> None:
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(item)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass

    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(_deliver)


from xgent_app.conversations import stamp_frame, bind_callback_markup, defer_completion
from xgent_app.telegram_presentation import render_telegram_text, render_telegram_caption


class WebOutbox:
    """帧广播总线：asyncio 侧生产，N 个 SSE 线程各自消费一份**完整**的帧流。

    对话核心跑在 PTB 的事件循环里，SSE 响应写在 http.server 的工作线程里，
    两边跨线程，所以用线程安全的 queue.Queue 而不是 asyncio.Queue。

    早期实现是**单个** queue.Queue、所有 SSE 连接共用，这是个严重的错误：
    queue.get() 是「取走」而不是「广播」，于是每一帧只会落到其中一个连接上。
    后果是——
      - 开两个标签页（或 Telegram 内嵌 WebApp + 桌面浏览器）会互相抢消息，
        谁都收不全；
      - 前端断线重连后，旧连接的服务端线程还阻塞在 get(timeout=25) 里，最长
        25 秒内它会继续抢帧、再写进已经死掉的 socket，这些帧就此**永久丢失**。
    表现就是网页消息缺失、错乱、不即时，必须手动刷新（重新拉 history）才恢复。

    每个 SSE 订阅者持有一条独立队列，新订阅不回放旧帧。另保留有界事件日志，
    不支持 SSE 的隧道通过短请求按游标补取增量，避免反复加载数据库历史。

    只提供 subscribe() 而不提供 outbox 级的 get()：广播总线上「先 put 再 get」
    本来就收不到，留一个看起来能用的 get() 只会把这类 bug 引回来。
    """

    def __init__(self, maxsize: int = 1000, replay_bytes: int = 8 * 1024 * 1024):
        self._maxsize = max(1, int(maxsize))
        self._replay_limit = max(1, int(replay_bytes))
        self._events = collections.deque()
        self._event_bytes = 0
        self._sequence = 0
        self._epoch = secrets.token_hex(16)
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._inflight = collections.OrderedDict()
        self._deleted_conversations = collections.OrderedDict()
        self._max_deleted_conversations = 512
        self._inflight_bytes = 0
        self._queues: Dict["queue.Queue[Optional[Dict[str, Any]]]", bool] = {}
        self._async_subs: Dict[Tuple[asyncio.AbstractEventLoop, "asyncio.Queue[Optional[Dict[str, Any]]]"], bool] = {}
        self._async_waiters: set[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._closed = threading.Event()

    def subscribe(self, *, numbered: bool = False) -> "WebSubscription":
        """注册一个订阅者，返回它的私有帧视图。

        用 with 语句，或手动 close()，否则队列会留在广播列表里被一直投递。
        """
        q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=self._maxsize)
        with self._lock:
            self._queues[q] = numbered
            epoch, cursor = self._epoch, self._sequence
        if self._closed.is_set():
            # 在 close() 之后才订阅：立刻塞 None 唤醒，别让消费者干等一个 timeout。
            _offer(q, None)
        return WebSubscription(self, q, epoch, cursor)

    def subscribe_async(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        numbered: bool = False,
    ) -> "AsyncWebSubscription":
        """注册一个 asyncio 订阅者，供 ASGI SSE 协程无阻塞消费帧流。"""
        aq: "asyncio.Queue[Optional[Dict[str, Any]]]" = asyncio.Queue(maxsize=self._maxsize)
        key = (loop, aq)
        with self._lock:
            self._async_subs[key] = numbered
            epoch, cursor = self._epoch, self._sequence
        if self._closed.is_set():
            _offer_async(loop, aq, None)
        return AsyncWebSubscription(self, loop, aq, epoch, cursor)

    def _drop(self, q: "queue.Queue[Optional[Dict[str, Any]]]") -> None:
        with self._lock:
            self._queues.pop(q, None)

    def _drop_async(self, loop: asyncio.AbstractEventLoop, aq: "asyncio.Queue[Optional[Dict[str, Any]]]") -> None:
        with self._lock:
            self._async_subs.pop((loop, aq), None)

    def put(self, frame: Dict[str, Any]) -> None:
        """非阻塞广播给当前所有订阅者。"""
        if self._closed.is_set():
            return
        saved = copy.deepcopy(stamp_frame(frame))
        from .command_output import project_web_frame
        saved=project_web_frame(saved)
        if defer_completion(saved, lambda: self.put(saved)):
            return
        size = len(json.dumps(saved, ensure_ascii=False).encode('utf-8'))
        with self._lock:
            cid = saved.get('conversation_id')
            if saved.get('type') == 'conversation_deleted':
                if cid is not None:
                    self._deleted_conversations[cid] = True
                    self._deleted_conversations.move_to_end(cid)
                    while len(self._deleted_conversations) > self._max_deleted_conversations:
                        self._deleted_conversations.popitem(last=False)
                self._events = collections.deque((event, n) for event, n in self._events if event['frame'].get('conversation_id') != cid)
                self._event_bytes = sum(n for _, n in self._events)
            elif cid in self._deleted_conversations:
                return
            if saved.get('type') == 'history_reset' and not saved.get('conversation_id'):
                self._events.clear()
                self._inflight.clear()
                self._inflight_bytes = 0
                self._event_bytes = self._sequence = 0
                self._epoch = secrets.token_hex(16)
            self._sequence += 1
            self._track_inflight(saved)
            self._changed.notify_all()
            event = {'epoch': self._epoch, 'id': self._sequence, 'frame': saved}
            self._events.append((event, size))
            self._event_bytes += size
            while self._events and (len(self._events) > self._maxsize
                                    or self._event_bytes > self._replay_limit):
                self._event_bytes -= self._events.popleft()[1]
            # Publish under the same lock so concurrent producers cannot reorder IDs.
            for q, numbered in self._queues.items():
                _offer(q, event if numbered else saved)
            for (sub_loop, aq), numbered in self._async_subs.items():
                _offer_async(sub_loop, aq, event if numbered else saved)
            for wait_loop, wait_event in list(self._async_waiters):
                with contextlib.suppress(RuntimeError):
                    wait_loop.call_soon_threadsafe(wait_event.set)

    @staticmethod
    def _has_stop_button(frame):
        return any(str(button.get('callback_action') or button.get('callback_data') or '').split(':', 1)[0] == 'act_stop_generation'
                   for row in (frame.get('reply_markup') or []) for button in row)

    def _track_inflight(self, frame):
        """Materialize active messages, not their edit log; refresh never waits for another token.

        Called under the event lock. Completed/deleted frames leave this transient
        view; their durable counterpart is served by display history.
        """
        kind = frame.get('type')
        if kind in {'turn_end', 'turn_error', 'generation_end', 'history_reset', 'context_reset', 'conversation_deleted', 'conversation_withdrawn'}:
            cid, run_id = frame.get('conversation_id'), frame.get('run_id')
            for key, (saved, size) in list(self._inflight.items()):
                if (not cid or saved.get('conversation_id') == cid) and (
                    kind in {'history_reset', 'context_reset', 'conversation_deleted', 'conversation_withdrawn'} or saved.get('run_id') == run_id
                ):
                    self._inflight.pop(key, None)
                    self._inflight_bytes -= size
            return
        key = frame.get('message_id')
        if key is None or kind not in {'message', 'edit', 'edit_markup', 'delete', 'thinking_state'}:
            return
        key = (frame.get('conversation_id'), frame.get('run_id'), key)
        previous = self._inflight.pop(key, None)
        if previous:
            self._inflight_bytes -= previous[1]
        if kind == 'delete': return
        active = self._has_stop_button(frame)
        if not active and 'reply_markup' in frame: return
        if not active and previous is None: return
        merged = {**(previous[0] if previous else {}), **frame, 'type': 'message'}
        if 'text' not in merged: return
        size = len(json.dumps(merged, ensure_ascii=False).encode('utf-8'))
        self._inflight[key] = (merged, size)
        self._inflight_bytes += size
        # Active snapshots are independently bounded; replay eviction must not lose the spinner.
        while self._inflight and (len(self._inflight)>64 or self._inflight_bytes>8*1024*1024):
            self._inflight_bytes -= self._inflight.popitem(last=False)[1][1]

    def snapshot(self, conversation_id=None):
        with self._lock:
            return {'epoch': self._epoch, 'cursor': self._sequence,
                    'frames': [copy.deepcopy(frame) for frame, _ in self._inflight.values()
                               if conversation_id is None or frame.get('conversation_id') == conversation_id]}

    def _collect_events_locked(self, after: Optional[int], epoch: str, limit: int) -> Dict[str, Any]:
        oldest = self._events[0][0]['id'] if self._events else self._sequence + 1
        reset = after is not None and (
            epoch != self._epoch or after < oldest - 1 or after > self._sequence
        )
        events = []
        cursor = self._sequence if after is None or reset else after
        if after is not None and not reset:
            size = 0
            for event, length in self._events:
                if event['id'] <= after:
                    continue
                events.append(event)
                size += length
                if len(events) >= max(1, min(limit, 100)) or size >= 512 * 1024:
                    break
            if events:
                cursor = events[-1]['id']
        return {'epoch': self._epoch, 'cursor': cursor, 'events': events,
                'reset': reset, 'more': cursor < self._sequence}

    def read_events(self, after: Optional[int] = None, epoch: str = '',
                    limit: int = 100, wait_seconds: float = 0) -> Dict[str, Any]:
        """A finite, repeatable event batch; reading never consumes another tab's events."""
        with self._changed:
            if after is not None and epoch == self._epoch and after == self._sequence and wait_seconds > 0:
                self._changed.wait_for(lambda: self._closed.is_set() or self._sequence != after or self._epoch != epoch,
                                       timeout=min(20.0, max(0.0, wait_seconds)))
            return self._collect_events_locked(after, epoch, limit)

    async def read_events_async(self, after: Optional[int] = None, epoch: str = '',
                                limit: int = 100, wait_seconds: float = 0) -> Dict[str, Any]:
        """Asyncio-native long-poll batch reader that holds zero worker threads while waiting."""
        wait = min(20.0, max(0.0, float(wait_seconds)))
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        waiter = (loop, event)
        should_wait = False
        with self._lock:
            if after is not None and epoch == self._epoch and after == self._sequence and wait > 0 and not self._closed.is_set():
                self._async_waiters.add(waiter)
                should_wait = True
            else:
                return self._collect_events_locked(after, epoch, limit)
        try:
            if should_wait:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(event.wait(), timeout=wait)
        finally:
            with self._lock:
                self._async_waiters.discard(waiter)
                result = self._collect_events_locked(after, epoch, limit)
        return result

    def close(self) -> None:
        self._closed.set()
        # 给每个订阅者塞一个 None，唤醒可能正在阻塞的消费者
        with self._lock:
            self._changed.notify_all()
            self._inflight.clear()
            self._inflight_bytes = 0
            targets = list(self._queues)
            async_targets = list(self._async_subs)
            async_waiters = list(self._async_waiters)
            self._events.clear()
            self._event_bytes = 0
        for q in targets:
            _offer(q, None)
        for sub_loop, aq in async_targets:
            _offer_async(sub_loop, aq, None)
        for wait_loop, wait_event in async_waiters:
            with contextlib.suppress(RuntimeError):
                wait_loop.call_soon_threadsafe(wait_event.set)

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def subscriber_count(self) -> int:
        """当前在线的 SSE 连接数，供测试与排查用。"""
        with self._lock:
            return len(self._queues) + len(self._async_subs)


class WebSubscription:
    """单个 SSE 连接的私有帧视图。每个订阅者都能看到全量帧流。"""

    def __init__(self, outbox: "WebOutbox", q: "queue.Queue[Optional[Dict[str, Any]]]",
                 epoch: str = '', cursor: int = 0):
        self._outbox = outbox
        self._queue = q
        self.epoch = epoch
        self.cursor = cursor

    def get(self, timeout: float = 25.0) -> Optional[Dict[str, Any]]:
        """取一帧；超时返回 None，供调用方发 SSE 心跳保活。"""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self._outbox._drop(self._queue)

    def __enter__(self) -> "WebSubscription":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False


class AsyncWebSubscription:
    """单个 ASGI SSE 连接的异步私有帧视图。"""

    def __init__(
        self,
        outbox: "WebOutbox",
        loop: asyncio.AbstractEventLoop,
        q: "asyncio.Queue[Optional[Dict[str, Any]]]",
        epoch: str = '',
        cursor: int = 0,
    ):
        self._outbox = outbox
        self._loop = loop
        self._queue = q
        self.epoch = epoch
        self.cursor = cursor

    async def get(self, timeout: float = 25.0) -> Optional[Dict[str, Any]]:
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    def close(self) -> None:
        self._outbox._drop_async(self._loop, self._queue)

    def __enter__(self) -> "AsyncWebSubscription":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False


class WebMessage:
    """假的 telegram Message：记录 message_id，支持后续编辑。"""

    def __init__(self, bot: "WebBot", message_id: int, chat_id: int, text: str = "", reply_markup: Any = None):
        self.bot = bot
        self.message_id = message_id
        self.chat_id = chat_id
        self.text = text
        self.reply_markup = reply_markup
        # 对话核心里有 `update.message or update.callback_query.message` 的写法
        self.chat = type("WebChat", (), {"id": chat_id})()

    async def reply_text(self, text: str, **kwargs: Any) -> "WebMessage":
        return await self.bot.send_message(chat_id=self.chat_id, text=text, **kwargs)

    async def edit_text(self, text: str, **kwargs: Any) -> "WebMessage":
        result = await self.bot.edit_message_text(
            chat_id=self.chat_id, message_id=self.message_id, text=text, **kwargs
        )
        self.text, self.reply_markup = result.text, result.reply_markup
        return result

    async def edit_reply_markup(self, reply_markup: Any = None, **kwargs: Any) -> bool:
        result = await self.bot.edit_message_reply_markup(
            chat_id=self.chat_id, message_id=self.message_id, reply_markup=reply_markup, **kwargs
        )
        self.reply_markup = reply_markup
        return result

    async def delete(self) -> bool:
        return await self.bot.delete_message(chat_id=self.chat_id, message_id=self.message_id)


def _markup_to_frame(reply_markup: Any) -> Optional[List[List[Dict[str, Any]]]]:
    """把 InlineKeyboardMarkup 拍平成可 JSON 化的结构。

    保留 text + callback_data + url。Telegram 要求每个内联按钮必须带一个目标
    （callback_data / url / ...），只拍平 text 与 callback_data 的话，url 按钮
    还原回去就成了"纯文本按钮"，Telegram 报 "text buttons are not allowed"，
    这条消息在待发库里永远投不出去。
    """
    if reply_markup is None:
        return None
    reply_markup = bind_callback_markup(reply_markup)
    keyboard = getattr(reply_markup, "inline_keyboard", None)
    if not keyboard:
        return None
    rows: List[List[Dict[str, Any]]] = []
    for row in keyboard:
        buttons: List[Dict[str, Any]] = []
        for button in row:
            item = {
                "text": str(getattr(button, "text", "")),
                "callback_data": str(getattr(button, "callback_data", "") or ""),
            }
            native = button.to_dict() if hasattr(button,'to_dict') else {}
            for key in ('copy_text','style','disabled','icon_custom_emoji_id','login_url','switch_inline_query',
                        'switch_inline_query_current_chat','switch_inline_query_chosen_chat','pay','callback_game'):
                if key in native:
                    item[key] = native[key]
            url = getattr(button, "url", None)
            if url:
                item["url"] = str(url)
            web_app = getattr(button, 'web_app', None)
            if web_app is not None and getattr(web_app, 'url', None):
                item['url'] = str(web_app.url)
                item['web_app'] = True
            action = resolve_callback(item['callback_data']) if item['callback_data'] else ''
            if action != item['callback_data']:
                item['callback_action'] = action
            buttons.append(item)
        if buttons:
            rows.append(buttons)
    return rows or None


def markup_from_frame(rows: Any) -> Optional[Any]:
    """_markup_to_frame 的逆运算：扁平按钮结构 -> InlineKeyboardMarkup。

    Telegram 拒绝没有目标的内联按钮（"text buttons are not allowed"），而且是
    400——这样的按钮进了待发库就永远投不出去。所以 url / callback_data 都没有
    的按钮直接剔除，宁可少一个按钮。没装 telegram 包时返回 None。
    """
    if not rows:
        return None
    try:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
    except ImportError:  # pragma: no cover
        return None
    keyboard = []
    for row in rows:
        buttons = []
        for btn in row or []:
            if not isinstance(btn, dict):
                continue
            text = str(btn.get("text") or "")
            callback_data = str(btn.get("callback_data") or "")
            url = str(btn.get("url") or "")
            fields={'text':text}
            for key in ('copy_text','style','disabled','icon_custom_emoji_id','login_url','switch_inline_query',
                        'switch_inline_query_current_chat','switch_inline_query_chosen_chat','pay','callback_game'):
                if key in btn:fields[key]=btn[key]
            if url:fields['web_app' if btn.get('web_app') else 'url']={'url':url} if btn.get('web_app') else url
            elif callback_data:fields['callback_data']=callback_data
            if any(key in fields for key in ('url','web_app','callback_data','copy_text','disabled','login_url',
                    'switch_inline_query','switch_inline_query_current_chat','switch_inline_query_chosen_chat','pay','callback_game')):
                buttons.append(InlineKeyboardButton.de_json(fields,None))
        if buttons:
            keyboard.append(buttons)
    return InlineKeyboardMarkup(keyboard) if keyboard else None


def _present_media_frame(frame: Dict[str, Any]) -> Dict[str, Any]:
    presentation = current_media_presentation()
    if not presentation or frame['type'] not in {'message', 'edit', 'photo', 'document'}:
        return present_web_frame(frame)
    media = []
    for source in presentation['media']:
        item = dict(source)
        if os.path.isfile(item['path']):
            token = MEDIA_TOKEN_REGISTRY.register(item['path'], item['filename'])
            item['download_url'] = f'/api/media/{token}'
        else:
            item['error'] = '原件不存在或无法读取'
        media.append(item)
    from xgent_app.web_history import _history_display_html, history_web_display
    display = _history_display_html(presentation['text'])
    return {**frame, 'type': 'message', 'text': display if display is not None else presentation['text'],
            'parse_mode': 'HTML' if display is not None else None, 'msg_type': 'ai_reply',
            'web_display': history_web_display(presentation['text']),
            'media_group_id': presentation['media_group_id'], 'media': media,
            'replace_message_ids': presentation.get('replace_message_ids', [])}


async def emit_ui_frame(outbox: WebOutbox, chat_id: int, frame_type: str,
                        *, source: Optional[str] = None, **fields: Any) -> None:
    from xgent_app.message_policy import current_policy
    policy = current_policy()
    if policy is not None and not policy.allows('web') and frame_type in {'message', 'edit', 'edit_markup', 'delete','photo','document'}:
        return
    from xgent_app.interaction import identity
    from xgent_app.conversations import current_scope
    if source == 'telegram' and _outbound_telegram.get():
        return
    if source == 'telegram' and identity()[0] == 'telegram' and current_scope(required=False) is None:
        return
    frame = {'type': frame_type, 'ts': time.time(), **fields}
    try:
        frame = await capture_ui_frame(frame, chat_id, source=source)
    except UiHistoryError as exc:
        logging.getLogger(__name__).warning('UI state was not saved: %s', exc)
        if outbox is not None:
            outbox.put({'type': 'callback_answer', 'text': str(exc), 'show_alert': True})
        raise
    if outbox is not None:
        outbox.put(_present_media_frame(frame))


class InteractionOutbox:
    """Correlate one browser action with its UI effects without a second event stream."""
    def __init__(self, outbox, request_id):
        self.outbox, self.request_id = outbox, request_id
        self.appended = False
        self.edited_message_id = None

    def __getattr__(self, key):
        return getattr(self.outbox, key)

    def put(self, frame):
        kind = frame.get('type')
        if kind in {'message','photo','document','user_message'}:
            self.appended = True
        if kind in {'edit','edit_markup'}:
            self.edited_message_id = ('ui:' + frame['ui_message_id']) if frame.get('ui_message_id') else frame.get('message_id')
        if kind == 'callback_done':
            frame = {**frame, 'appended': self.appended, 'edited_message_id': self.edited_message_id}
        self.outbox.put({**frame, 'interaction_id': self.request_id})


class WebBot:
    """把 PTB Bot 的调用序列化成 JSON 帧推进 WebOutbox。

    只实现对话核心与 Agent 循环实际会用到的方法。缺方法会在运行时抛
    AttributeError 而不是静默失败，这是刻意的：宁可炸出来，也不要让用户
    以为消息发出去了。
    """

    # Legacy name: describes the output API, not the interaction's input origin.
    _is_xgent_web_bot = True

    def __init__(self, outbox: WebOutbox, chat_id: int):
        self.outbox = outbox
        self.chat_id = chat_id
        self._next_message_id = 1
        self._id_lock = threading.Lock()

    def _allocate_message_id(self) -> int:
        # 用全局计数器，避免不同 WebBot 实例（每次命令/回调都新建一个）id 重复。
        return _allocate_web_message_id()

    def _emit(self, frame_type: str, **fields: Any) -> None:
        from xgent_app.message_policy import current_policy
        policy=current_policy()
        if policy is not None and not policy.allows('web'):return
        from xgent_app.interaction import identity
        from xgent_app.conversations import current_scope
        if identity()[0] == 'telegram' and current_scope(required=False) is None:
            return
        frame: Dict[str, Any] = {"type": frame_type, "ts": time.time()}
        frame.update(fields)
        self.outbox.put(_present_media_frame(frame))

    async def send_message(self, chat_id: int, text: str, reply_markup: Any = None,
                           parse_mode: Any = None, **kwargs: Any) -> WebMessage:
        message_id = self._allocate_message_id()
        await emit_ui_frame(self.outbox, self.chat_id,
            "message",
            message_id=message_id,
            text=str(text),
            parse_mode=str(parse_mode) if parse_mode else None,
            reply_markup=_markup_to_frame(reply_markup),
        )
        return WebMessage(self, message_id, chat_id, str(text), reply_markup)

    async def edit_message_text(self, text: str, chat_id: Optional[int] = None,
                                message_id: Optional[int] = None, reply_markup: Any = None,
                                parse_mode: Any = None, **kwargs: Any) -> WebMessage:
        await emit_ui_frame(self.outbox, self.chat_id,
            "edit",
            message_id=message_id,
            text=str(text),
            parse_mode=str(parse_mode) if parse_mode else None,
            reply_markup=_markup_to_frame(reply_markup),
        )
        return WebMessage(self, int(message_id or 0), int(chat_id or self.chat_id), str(text), reply_markup)

    async def edit_message_reply_markup(self, chat_id: Optional[int] = None,
                                        message_id: Optional[int] = None,
                                        reply_markup: Any = None, **kwargs: Any) -> bool:
        await emit_ui_frame(self.outbox, self.chat_id, "edit_markup", message_id=message_id,
                            reply_markup=_markup_to_frame(reply_markup))
        return True

    async def delete_message(self, chat_id: Optional[int] = None,
                             message_id: Optional[int] = None, **kwargs: Any) -> bool:
        await emit_ui_frame(self.outbox, self.chat_id, "delete", message_id=message_id)
        return True

    async def send_chat_action(self, chat_id: Optional[int] = None,
                               action: Any = None, **kwargs: Any) -> bool:
        self._emit("chat_action", action=str(action) if action else "typing")
        return True

    async def send_document(self, chat_id: Optional[int] = None, document: Any = None,
                            caption: Optional[str] = None, filename: Optional[str] = None,
                            **kwargs: Any) -> WebMessage:
        # 文件本体不走 SSE：二进制塞进 JSON 帧会把内存和带宽打爆。改为注册一个
        # 下载 token，前端拿 /api/media/<token> 去拉——能拿到本地路径时才注册
        # （_local_path_from_send_arg 拿不到就是 None，前端据此不渲染下载入口）。
        display_name = _media_filename(document, filename)
        local_path = _local_path_from_send_arg(document)
        download_url = None
        if local_path is not None:
            token = MEDIA_TOKEN_REGISTRY.register(local_path, display_name)
            download_url = f"/api/media/{token}"
        message_id = self._allocate_message_id()
        self._emit("document", message_id=message_id,
                   filename=display_name,
                   caption=str(caption) if caption else None,
                   download_url=download_url)
        return WebMessage(self, message_id, int(chat_id or self.chat_id), str(caption or ""))

    async def send_photo(self, chat_id: Optional[int] = None, photo: Any = None,
                         caption: Optional[str] = None, **kwargs: Any) -> WebMessage:
        local_path = _local_path_from_send_arg(photo)
        display_name = _media_filename(photo, fallback="image")
        download_url = None
        if local_path is not None:
            token = MEDIA_TOKEN_REGISTRY.register(local_path, display_name)
            download_url = f"/api/media/{token}"
        message_id = self._allocate_message_id()
        self._emit("photo", message_id=message_id,
                   filename=display_name,
                   caption=str(caption) if caption else None,
                   download_url=download_url)
        return WebMessage(self, message_id, int(chat_id or self.chat_id), str(caption or ""))

    async def get_file(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("Web 端不支持下载 Telegram 文件")

    async def forward_message(self, chat_id: Optional[int] = None,
                              from_chat_id: Optional[int] = None,
                              message_id: Optional[int] = None,
                              **kwargs: Any) -> WebMessage:
        # 真实用途是"转发自己刚发的消息、再读回 text/caption、再删掉"这套
        # 拉取完整内容的 trick（messages.py/other_messages.py 里处理转发消息
        # 富文本回退时用）。纯网页/CLI 会话根本没有"转发"语义，也没有需要
        # 拉取的隐藏内容——直接返回一个空文本的占位 WebMessage，调用方的
        # try/except 会因为拿不到 text/caption 而自然走向下一个 fallback
        # 分支，不需要在调用点加平台判断。之前这里完全没实现，是 Web 端一个
        # 真实的接口缺口（CLI 接入会撞到同一处，这次一并补上）。
        message_id_val = self._allocate_message_id()
        target = int(chat_id) if chat_id is not None else self.chat_id
        return WebMessage(self, message_id_val, target, "")


class WebUpdate:
    """对照 shell_triggers.py 的 _SelfTriggerUpdate。"""

    # 点击来源标记。会切断入口的按钮（关 Web / 关终端 / 清密码）靠它判断"关掉之后
    # 点的人自己还进不进得来"——从网页点且没有 Telegram 兜底时才拦，见
    # callbacks._would_lock_out_caller。
    xgent_origin = "web"

    def __init__(self, bot: WebBot, chat_id: int):
        self.effective_chat = type("WebChat", (), {"id": chat_id})()
        self.effective_user = type("WebUser", (), {
            "id": chat_id, "full_name": "Web", "username": None,
        })()
        self.message = WebMessage(bot, 0, chat_id)
        self.callback_query = None


class WebContext:
    """对照 shell_triggers.py 的 _SelfTriggerContext。"""

    def __init__(self, bot: WebBot):
        self.bot = bot
        # PTB 的 CommandHandler 会把命令后面的空白分隔片段放进 context.args，
        # cmd_token_stats（/stats 7）直接读它——而 _WEB_COMMAND_MAP 里就注册了
        # stats，所以网页端点 /stats 之前会直接 AttributeError。空列表等价于
        # "不带参数的命令"，是安全默认值；带参数的场景由
        # build_web_command_objects 覆盖。
        self.args: List[str] = []


class WebCallbackQuery:
    """对照 PTB CallbackQuery：只实现对话核心/回调路由用到的部分。

    answer() 把提示文本作为 callback_answer 帧推给网页，由前端弹 toast/弹窗。
    message 用 WebMessage（绑定 WebBot），edit_text/reply_text 走网页帧。
    """

    xgent_origin = "web"  # 见 WebUpdate.xgent_origin

    def __init__(self, bot: WebBot, message: WebMessage, data: str, user_id: int):
        self.bot = bot
        self.message = message
        self.data = data
        self.from_user = type("WebUser", (), {
            "id": user_id, "full_name": "Web", "username": None,
        })()
        self.id = "web-callback"

    async def answer(self, text: Optional[str] = None, show_alert: bool = False,
                     **kwargs: Any) -> bool:
        if text:
            self.bot._emit("callback_answer", text=str(text), show_alert=bool(show_alert))
        return True


def build_web_conversation_objects(chat_id: int, outbox: WebOutbox):
    """一次造好三件套，调用方直接喂给 process_conversation。"""
    bot = WebBot(outbox, chat_id)
    return WebUpdate(bot, chat_id), WebContext(bot), bot


def build_web_callback_objects(chat_id: int, outbox: WebOutbox,
                               callback_data: str, message_id: int):
    """网页按钮点击三件套：复用 Telegram 的 handle_button_click 回调路由。"""
    bot = WebBot(outbox, chat_id)
    msg = WebMessage(bot, int(message_id or 0), chat_id)
    query = WebCallbackQuery(bot, msg, str(callback_data or ""), chat_id)
    update = WebUpdate(bot, chat_id)
    update.callback_query = query
    update.message = None
    return update, WebContext(bot), bot


from .web_mirror import (  # noqa: E402
    MirrorBot,
    MirrorMessage,
    _ConversationOutputProxy,
    _make_mirror_release,
    build_telegram_conversation_objects,
    build_web_command_objects,
    build_web_mirror_objects,
    classify_telegram_error,
    deliver_op_to_bot,
    install_tg_to_web_mirror,
)


__all__ = [
    "WebOutbox",
    "WebSubscription",
    "WebMessage",
    "WebBot",
    "WebUpdate",
    "WebContext",
    "WebCallbackQuery",
    "MirrorBot",
    "MirrorMessage",
    "deliver_op_to_bot",
    "install_tg_to_web_mirror",
    "build_web_conversation_objects",
    "build_web_mirror_objects",
    "build_telegram_conversation_objects",
    "build_web_callback_objects",
    "build_web_command_objects",
]
