"""Telegram <-> Web bidirectional mirroring, ChannelWorker delivery, and error classification."""
from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from xgent_app.conversations import bind_callback_markup
from xgent_app.fanout import (
    ChannelWorker,
    Op,
    OP_CHAT_ACTION,
    OP_DELETE,
    OP_DOCUMENT,
    OP_EDIT,
    OP_EDIT_MARKUP,
    OP_PHOTO,
    OP_SEND,
    OpNotDeliverable,
    OpTransientError,
    get_channel_registry,
)
from xgent_app.telegram_presentation import render_telegram_caption, render_telegram_text

from . import web_bridge as _wb
from .telegram_records import track_delivery

logger = logging.getLogger(__name__)


@_wb._without_reverse_mirror
@track_delivery
async def deliver_op_to_bot(bot: Any, op: Op, native_id: Optional[int], *,
                            markup_builder: Optional[Any] = None) -> Any:
    """把一个 Op 真的打到某个 PTB bot 上；创建类操作返回原生 message_id。

    这是 Telegram 通道唯一的投递实现——实时投递和从待发库补投走的是同一段代码，
    所以"补发过去的和当时发的长得不一样"这类偏差不会存在。

    本函数仍然不 import telegram：reply_markup 首选 op.transient 里那个真的
    InlineKeyboardMarkup；从待发库补投时 transient 已经没了，靠调用方注入的
    markup_builder 从扁平结构还原（idle._relay_markup_to_telegram 正是
    _markup_to_frame 的逆运算）——"带停止按钮的占位消息"补发过去还带不带按钮，
    全看这一步。
    """
    from .message_policy import read_policy
    if '_message_policy' in op.payload and not read_policy(op.payload['_message_policy']).allows('telegram'):
        return None
    if bot is None:
        raise OpNotDeliverable("通道没有可用的 bot")
    payload = op.payload or {}
    extra = dict(payload.get("kwargs") or {})
    kind = op.kind
    route = op.conversation_context or {}
    thread_id = route.get('telegram_thread_id')
    from .telegram_native import NATIVE_KINDS, OP_NATIVE_DELETE, deliver_native
    if (kind not in {OP_DELETE, OP_NATIVE_DELETE} and route.get('telegram_bot_id')
            and not thread_id and route.get('origin') in {'web', 'cli'}
            and route.get('telegram_chat_id') == op.chat_id):
        from .conversations import ConversationError, get_conversations
        try:
            topics = get_conversations().topics
            refreshed = await topics.route(route['conversation_id']) if topics and topics.bot_id == route['telegram_bot_id'] else {}
        except (RuntimeError, ConversationError):
            refreshed = {}
        if not refreshed.get('telegram_thread_id'):
            raise OpNotDeliverable('目标电报页面尚未绑定；消息仍保存在原会话，不改投其他页面')
        route = {**route, **refreshed}
        op.conversation_context = route
        thread_id = route['telegram_thread_id']
    if (thread_id and route.get('telegram_chat_id') == op.chat_id
            and kind in {OP_SEND, OP_DOCUMENT, OP_PHOTO, OP_CHAT_ACTION}):
        extra['message_thread_id'] = thread_id
    if thread_id and route.get('telegram_chat_id') == op.chat_id and kind in NATIVE_KINDS:
        payload['kwargs'] = {**(payload.get('kwargs') or {}), 'message_thread_id': thread_id}

    def markup() -> Any:
        if "reply_markup" in op.transient:
            return op.transient.get("reply_markup")
        flat = payload.get("reply_markup")
        if flat and markup_builder is not None:
            return markup_builder(flat)
        return None

    def method(name: str) -> Any:
        fn = getattr(bot, name, None)
        if fn is None:
            # 垫片 bot 少一个方法不是网络故障，不该把整条通道判成断线。
            raise OpNotDeliverable(f"bot 没有方法 {name}")
        if name not in {'send_message', 'edit_message_text', 'send_document', 'send_photo'} or getattr(fn, '_xgent_native_labelled', False):
            return fn
        async def native_call(*args, **kwargs):
            if 'text' in kwargs:
                kwargs['text'] = await render_telegram_text(kwargs['text'], kwargs.get('parse_mode'))
            if 'caption' in kwargs or name in {'send_document', 'send_photo'}:
                kwargs['caption'], overflow = await render_telegram_caption(kwargs.get('caption'), kwargs.get('parse_mode'))
                if overflow is not None:
                    await method('send_message')(chat_id=kwargs.get('chat_id'), text=overflow, parse_mode=kwargs.get('parse_mode'))
            return await fn(*args, **kwargs)
        return native_call

    try:
        if kind in NATIVE_KINDS:
            return await deliver_native(bot, op, native_id, markup(), extra)
        if payload.get('queue_receipt'):
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup

            from .conversations import get_conversations
            from .message_queue import queue_card_text
            db = await get_conversations().factory()
            item = await db.queue_item(payload['queue_receipt'])
            if item is None:
                raise OpNotDeliverable('排队回执已随会话删除')
            if item['receipt_id'] and item['receipt_revision'] == item['revision']:
                return item['receipt_id']
            rows = []
            if item['status'] in {'pending', 'paused', 'invalid'}:
                rows.append([InlineKeyboardButton('❌ 取消', callback_data=f"q:c:{item['id']}:{item['revision']}")])
            if item['status'] == 'paused' and item.get('reason') != 'ask':
                state = await db.queue_snapshot(item['conversation_id'])
                if state['paused'] and state['generation'] == item['generation']:
                    rows.insert(0, [InlineKeyboardButton('▶ 继续发送待发消息', callback_data=
                        f"q:r:{state['conversation_id']}:{state['generation']}:{state['revision']}")])
            buttons = InlineKeyboardMarkup(rows) if rows else None
            mid = item['receipt_id']
            if mid:
                try:
                    await method('edit_message_text')(chat_id=item['chat_id'], message_id=mid,
                        text=queue_card_text(item), reply_markup=buttons)
                except _wb._TgBadRequest as exc:
                    if 'message is not modified' not in str(exc).lower():
                        raise
            else:
                sent = await method('send_message')(chat_id=item['chat_id'], text=queue_card_text(item), reply_markup=buttons)
                mid = sent.message_id
            await db.queue_bind_receipt(item['id'], mid, item['revision'])
            return mid
        if kind == OP_SEND:
            result = await method("send_message")(
                chat_id=op.chat_id, text=str(payload.get("text") or ""),
                reply_markup=markup(), parse_mode=payload.get("parse_mode"), **extra)
            return getattr(result, "message_id", None)

        if kind == OP_EDIT:
            await method("edit_message_text")(
                chat_id=op.chat_id, message_id=native_id,
                text=str(payload.get("text") or ""), reply_markup=markup(),
                parse_mode=payload.get("parse_mode"), **extra)
            return None

        if kind == OP_EDIT_MARKUP:
            await method("edit_message_reply_markup")(
                chat_id=op.chat_id, message_id=native_id, reply_markup=markup(), **extra)
            return None

        if kind == OP_DELETE:
            await method("delete_message")(
                chat_id=op.chat_id, message_id=native_id, **extra)
            return None

        if kind == OP_CHAT_ACTION:
            await method("send_chat_action")(
                chat_id=op.chat_id, action=payload.get("action") or "typing", **extra)
            return None

        if kind in (OP_DOCUMENT, OP_PHOTO):
            media_kind = extra.pop('native_media', None)
            arg_name = "document" if kind == OP_DOCUMENT else "photo"
            handle = op.transient.get(arg_name)
            opened = None
            _action_map = {"photo": "upload_photo", "video": "upload_video",
                           "voice": "upload_voice", "audio": "upload_voice"}
            upload_action = ("upload_photo" if kind == OP_PHOTO
                             else _action_map.get(media_kind, "upload_document"))
            _keep_upload_action = True

            async def _upload_action_heartbeat():
                while _keep_upload_action:
                    with contextlib.suppress(Exception):
                        await method("send_chat_action")(
                            chat_id=op.chat_id, action=upload_action)
                    await asyncio.sleep(4)

            _hb_task = asyncio.create_task(_upload_action_heartbeat())
            try:
                media_extra = dict(extra)
                rm = markup()
                if rm is not None:
                    media_extra["reply_markup"] = rm
                pm = payload.get("parse_mode")
                if pm:
                    media_extra["parse_mode"] = pm
                if isinstance(handle, (bytes, bytearray, memoryview)):
                    opened = io.BytesIO(bytes(handle))
                    opened.name = payload.get("filename") or ("photo.jpg" if kind == OP_PHOTO else "file")
                    handle = opened
                if handle is None:
                    path = payload.get("path")
                    if path:
                        from xgent_app.data_paths import resolve_stored_path
                        path = resolve_stored_path(path)
                    if not path or not os.path.isfile(str(path)):
                        # 补投时文件已经没了。跳过——为一个临时文件卡住整条待发队列不值得，
                        # 与 _replay_relay_op 对同一情况的处理一致。
                        raise OpNotDeliverable(f"待发文件已不存在: {path}")
                    if kind == OP_DOCUMENT and payload.get('local_api'):
                        from xgent_app.agent_sendfile import send_local_api_document
                        result = await send_local_api_document(
                            str(path), **payload['local_api'],
                            filename=payload.get('filename') or os.path.basename(str(path)),
                            send_document=method('send_document'), logger=logger,
                            chat_id=op.chat_id, caption=payload.get('caption'), **media_extra,
                        )
                        return getattr(result, 'message_id', None)
                    opened = open(str(path), "rb")
                    handle = opened
                try:
                    if kind == OP_DOCUMENT:
                        if media_kind and callable(getattr(bot, 'send_' + media_kind, None)):
                            result = await method('send_' + media_kind)(chat_id=op.chat_id,
                                **{media_kind: handle}, caption=payload.get('caption'), **media_extra)
                        else:
                            result = await method("send_document")(
                                chat_id=op.chat_id, document=handle,
                                filename=payload.get("filename"),
                                caption=payload.get("caption"), **media_extra)
                    else:
                        result = await method("send_photo")(
                            chat_id=op.chat_id, photo=handle,
                            caption=payload.get("caption"), **media_extra)
                finally:
                    if opened is not None:
                        with contextlib.suppress(Exception):
                            opened.close()
                return getattr(result, "message_id", None)
            finally:
                _keep_upload_action = False
                _hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await _hb_task

        raise OpNotDeliverable(f"未知的通道操作: {kind}")

    except OpNotDeliverable:
        raise  # OpNotDeliverable 已经是正确分类，直接上抛
    except OpTransientError:
        raise
    except Exception as exc:
        if (kind in {OP_EDIT, OP_EDIT_MARKUP} and isinstance(exc, _wb._TgBadRequest)
                and 'message is not modified' in str(exc).lower()):
            return None  # Replaying an already applied edit is successful.
        if kind == OP_DELETE and isinstance(exc, _wb._TgBadRequest) and 'message to delete not found' in str(exc).lower():
            return None  # Retried withdrawal of an already removed exact message.
        raise classify_telegram_error(exc) from exc


def classify_telegram_error(exc: BaseException) -> BaseException:
    """把 Telegram 异常归成 fanout 认识的两类；认不出的原样返回。

    PTB 的继承关系是 NetworkError -> (BadRequest, TimedOut)，所以先判具体的
    BadRequest / TimedOut，再判笼统的 NetworkError。RetryAfter 与 Forbidden 是
    TelegramError 的直接子类。
    """
    if isinstance(exc, _wb._TgRetryAfter):
        from .fanout import OpRateLimited
        retry = exc.retry_after
        return OpRateLimited(f"Telegram 限流: {exc}", retry.total_seconds() if hasattr(retry, 'total_seconds') else retry)
    if isinstance(exc, _wb._TgTimedOut):
        return OpTransientError(f"Telegram 超时: {exc}")
    if isinstance(exc, _wb._TgBadRequest):
        msg = str(exc).lower()
        if any(p in msg for p in ("too many requests", "retry after", "flood")):
            return OpTransientError(f"Telegram 限流: {exc}")
        return OpNotDeliverable(f"Telegram 永久拒绝: {exc}")
    if isinstance(exc, _wb._TgForbidden):
        return OpNotDeliverable(f"Telegram 拒绝访问: {exc}")
    if isinstance(exc, _wb._TgNetworkError):
        return OpTransientError(f"Telegram 网络故障: {exc}")
    return exc


class MirrorBot:
    """双通道输出 Bot：帧立刻推给网页（SSE），Telegram 那一路交给通道异步投递。

    网页版和 Telegram 共用同一套对话核心，但默认各走各的输出通道。MirrorBot 把
    两条并起来，关键在**顺序**：

      1. 先分配逻辑 message_id、先推网页帧；
      2. 再把这次调用作为一个 Op 交给 Telegram 通道（fanout.ChannelWorker），
         立即返回，不等网络。

    此前是反过来的——`await 真实TG调用` 成功之后才推网页帧。于是"网页延迟"直接
    等于"Telegram 延迟"：流式渲染每 0.35s 编辑一次，TG 断连时每次编辑都要等满
    read_timeout（30s，上传路径上到 1800s），网页看起来就是卡死。这是"一个端出
    问题就影响别的端"在输出路径上的具体形态。

    逻辑 id 由本类分配（1,000,000 起，避开真实 Telegram 的小整数），真实
    message_id 由通道在投递成功时自己记住（fanout.ChannelWorker._native，即原来
    的 _id_map 搬了个家）。这样"消息身份"归对话核心所有，不再依赖 Telegram 先
    回一个 id——TG 不通时网页照样有完整、可编辑的消息流。

    real_bot 为 None 时退化为纯网页输出，行为等价于 WebBot。
    """

    # Legacy name: means output is already isolated/mirrored, not input origin.
    # Native Telegram conversations also use this adapter; origin stays in scope.
    _is_xgent_web_bot = True
    _queues_telegram_output = True

    def __init__(self, outbox: _wb.WebOutbox, chat_id: int, real_bot: Any = None,
                 channel: Any = None, ui_source: Optional[str] = None):
        self.outbox = outbox
        self.chat_id = chat_id
        self.real_bot = real_bot
        self._ui_source = ui_source
        self._next_message_id = 1
        self._id_lock = threading.Lock()
        self._channel = channel
        self._local_channel: Optional[ChannelWorker] = None
        self._logical_ids = set()

    def _allocate_message_id(self) -> int:
        return _wb._allocate_web_message_id()

    def _resolve_send_id(self, override: Any = None) -> int:
        """本条消息在"帧侧"用的逻辑 id。

        override 给 CLI 中继回放用：CLI 进程里对话核心早就拿着自己分配的
        message_id 在后续 edit/delete 里引用它了，服务端回放时必须沿用同一个
        id 当映射键，否则 edit 找不到对应的真实 Telegram 消息——流式回复会变成
        每次编辑都新发一条，就是历史上"上一条消息无限刷屏"的那类故障。
        网页自己的路径不传 override，行为完全不变。
        """
        if override is None:
            mid = self._allocate_message_id()
            self._logical_ids.add(mid)
            return mid
        try:
            mid = int(override)
        except (TypeError, ValueError):
            mid = self._allocate_message_id()
        self._logical_ids.add(mid)
        return mid

    def _emit(self, frame_type: str, **fields: Any) -> None:
        from xgent_app.message_policy import current_policy
        policy = current_policy()
        if policy is not None and not policy.allows('web'):
            return
        frame: Dict[str, Any] = {"type": frame_type, "ts": time.time()}
        frame.update(fields)
        self.outbox.put(_wb._present_media_frame(frame))

    # --- Telegram 通道 ---

    def _tg_channel(self) -> ChannelWorker:
        """本实例用的 Telegram 通道。优先用注册表里那个进程级共享的。

        共享是重点：熔断状态描述的是"这台机器现在连不连得上 Telegram"，属于
        进程级事实。每个 MirrorBot 各带一个熔断器的话，每轮对话都要重新花
        3×15s 去发现一次 TG 断了，熔断等于没有。

        拿不到共享通道时就地建一个只包 self.real_bot、没有持久层的 worker——
        web_bridge 的契约是"能脱离 sections 命名空间单测"，而代码路径与生产
        完全一致，区别只在是否共享、是否落库。
        """
        if self._channel is not None:
            return self._channel
        shared = get_channel_registry().get("telegram")
        if shared is not None:
            return shared
        if self._local_channel is None:
            self._local_channel = ChannelWorker(
                "telegram-local", self._deliver_local,
                is_configured=lambda: self.real_bot is not None,
                timeout=_wb._MIRROR_TG_CALL_TIMEOUT,
            )
        return self._local_channel

    def _offer(self, kind: str, *, logical_id: Optional[int] = None,
               chat_id: Optional[int] = None,
               payload: Optional[Dict[str, Any]] = None,
               transient: Optional[Dict[str, Any]] = None,
               durable: bool = True) -> None:
        """把一次 Telegram 调用交给通道。同步、非阻塞、永不抛。"""
        from xgent_app.interaction import telegram_delivery_allowed
        from xgent_app.reply_delivery import current_run_delivery
        if self.real_bot is None:
            return
        delivery = current_run_delivery()
        if delivery is None and not telegram_delivery_allowed():
            return
        from .telegram_presentation import chat_payload
        native_payload = chat_payload(payload)
        if native_payload is None:
            return
        from .telegram_native import OP_NATIVE_CONTROL, OP_NATIVE_DRAFT, native_offer_kind
        kind = native_offer_kind(kind, native_payload, self.real_bot)
        if kind is None:
            return
        if kind in {OP_NATIVE_CONTROL, OP_NATIVE_DRAFT}:
            durable = False
        if native_payload.get('reply_markup') != (payload or {}).get('reply_markup'):
            transient = {**(transient or {}), 'reply_markup': _wb.markup_from_frame(native_payload.get('reply_markup'))}
        op = Op(kind, logical_id=logical_id,
                chat_id=int(chat_id) if chat_id is not None else self.chat_id,
                payload=native_payload, transient=transient, durable=durable)
        from .stop_targets import admit_remote_phase
        admit_remote_phase(op.conversation_context, native_payload.get('telegram_native') or {})
        if delivery is not None:
            delivery.offer(self, op)
        else:
            self._enqueue_telegram(op)

    def _enqueue_telegram(self, op):
        """Admission shared by live sends and a single current-reply subscription."""
        from .message_policy import read_policy
        if '_message_policy' in op.payload and not read_policy(op.payload['_message_policy']).allows('telegram'):
            return
        # A CLI/Web mirroring preference must not disable replies to native
        # Telegram inputs. The shared worker only checks transport readiness.
        if os.environ.get('XGENT_CLI_NO_TG_MIRROR') and not getattr(self, '_is_xgent_telegram_bot', False):
            return
        try:
            channel = self._tg_channel()
            channel.ensure_started()
            channel.offer(op)
        except Exception:  # noqa: BLE001 —— 出站失败绝不能带走这一轮对话
            logger.warning("MirrorBot 交付 Telegram 通道失败: %s", op.kind, exc_info=True)

    async def _deliver_local(self, op: Op, native: Optional[int]) -> Any:
        """无共享通道时的投递实现（单测路径）。生产走 sections 里注册的那个。"""
        return await deliver_op_to_bot(self.real_bot, op, native)

    async def flush_telegram(self, timeout: float = 5.0) -> bool:
        """等 Telegram 通道把已交付的操作投完。

        对话核心不需要它（出站本来就该是异步的），但有序停机和测试需要一个
        确定的"都投完了"时刻。
        """
        if self.real_bot is None:
            return True
        try:
            return await self._tg_channel().wait_idle(timeout=timeout)
        except Exception:  # noqa: BLE001
            return False

    def _target_ids(self, message_id: Optional[int]) -> Tuple[Optional[int], Optional[int]]:
        """把核心传进来的 message_id 拆成 (通道用的逻辑 id, 显式原生 id)。

        三种来源：
          1. 本类分配的逻辑 id（≥1,000,000）——最常见，直接用；
          2. 真实 Telegram id，但这条消息是我们发的 —— 反查回逻辑 id；
          3. 真实 Telegram id，且这条消息不是我们发的（转发-读取-删除那套取内容的
             trick，被转发的是用户自己的消息）—— 通道里查不到，只能把它当原生 id
             显式传下去。漏了这一路，那条临时转发消息就永远删不掉，聊天里留垃圾。
        """
        if message_id is None:
            return None, None
        logical = self._frame_id(message_id)
        if logical != message_id:
            return logical, None          # 情况 2：反查成功
        try:
            raw = int(message_id)
        except (TypeError, ValueError):
            return message_id, None
        # Telegram 消息 ID 从 1 起，0 和负数是无效占位值（典型来源：网页端的
        # 虚拟 message_id）。绝不能当作原生 ID 传下去——否则会生成永远不可能
        # 成功的 edit/delete 请求，卡死整条待发队列。
        if raw <= 0:
            return raw, None
        if raw in self._logical_ids:
            return raw, None  # Allocated here even if Bot had not subscribed yet.
        if self.real_bot is not None:
            try:
                if not self._tg_channel().knows_logical(raw):
                    return raw, raw       # 情况 3：本通道没发过它，只能当原生 id
            except Exception:  # noqa: BLE001
                pass
        return raw, None                  # 情况 1

    def _frame_id(self, message_id: Optional[int]) -> Optional[int]:
        """网页帧该用的 message_id。

        绝大多数情况下对话核心手上就是本类分配的逻辑 id，原样用即可——**消息身份
        由对话核心拥有，不再依赖 Telegram 先回一个 id**，这是新旧设计最本质的差别。
        少数调用点会拿着真实 Telegram id 回来（转发-读取-删除那套取内容的 trick、
        MirrorMessage 包装真实消息），这时反查回逻辑 id，否则前端 byMessageId 落空、
        每次编辑新建一个气泡（"上一条消息无限刷屏"）。
        """
        if message_id is None:
            return None
        if self.real_bot is None:
            return message_id
        try:
            logical = self._tg_channel().logical_for_native(message_id)
        except Exception:  # noqa: BLE001
            return message_id
        return logical if logical is not None else message_id

    @staticmethod
    def _passthrough(kwargs: Dict[str, Any]) -> Dict[str, Any]:
        result = {
            name: kwargs[name] for name in _wb._PASSTHROUGH_KWARGS
            if isinstance(kwargs.get(name), (int, float))
        }
        if isinstance(kwargs.get('disable_notification'), bool):
            result['disable_notification'] = kwargs['disable_notification']
        if kwargs.get('native_media') in {'video', 'audio', 'voice', 'animation'}:
            result['native_media'] = kwargs['native_media']
        return result

    async def send_message(self, chat_id: Optional[int] = None, text: str = "",
                           reply_markup: Any = None, parse_mode: Any = None,
                           relay_message_id: Any = None,
                           **kwargs: Any) -> _wb.WebMessage:
        target = int(chat_id) if chat_id is not None else self.chat_id
        message_id = self._resolve_send_id(relay_message_id)
        # 先推网页帧，再交给 Telegram 通道：网页不等 Telegram。
        await _wb.emit_ui_frame(self.outbox, self.chat_id,
            "message", source=self._ui_source, message_id=message_id, text=str(text),
            parse_mode=str(parse_mode) if parse_mode else None,
            reply_markup=_wb._markup_to_frame(reply_markup),
        )
        self._offer(OP_SEND, logical_id=message_id, chat_id=target, payload={
            "text": str(text),
            "parse_mode": str(parse_mode) if parse_mode else None,
            "reply_markup": _wb._markup_to_frame(reply_markup),
            "kwargs": self._passthrough(kwargs),
        }, transient={"reply_markup": reply_markup})
        return _wb.WebMessage(self, message_id, target, str(text), reply_markup)

    async def edit_message_text(self, text: str, chat_id: Optional[int] = None,
                                message_id: Optional[int] = None, reply_markup: Any = None,
                                parse_mode: Any = None, **kwargs: Any) -> _wb.WebMessage:
        target = int(chat_id) if chat_id is not None else self.chat_id
        logical, native = self._target_ids(message_id)
        await _wb.emit_ui_frame(self.outbox, self.chat_id,
            "edit", source=self._ui_source, message_id=logical, text=str(text),
            parse_mode=str(parse_mode) if parse_mode else None,
            reply_markup=_wb._markup_to_frame(reply_markup),
        )
        self._offer(OP_EDIT, logical_id=logical, chat_id=target, payload={
            "text": str(text),
            "parse_mode": str(parse_mode) if parse_mode else None,
            "reply_markup": _wb._markup_to_frame(reply_markup),
            "native_id": native,
            "kwargs": self._passthrough(kwargs),
        }, transient={"reply_markup": reply_markup})
        return _wb.WebMessage(self, int(message_id or 0), target, str(text), reply_markup)

    async def edit_message_reply_markup(self, chat_id: Optional[int] = None,
                                        message_id: Optional[int] = None,
                                        reply_markup: Any = None, **kwargs: Any) -> bool:
        target = int(chat_id) if chat_id is not None else self.chat_id
        logical, native = self._target_ids(message_id)
        await _wb.emit_ui_frame(self.outbox, self.chat_id, "edit_markup", source=self._ui_source,
                            message_id=logical, reply_markup=_wb._markup_to_frame(reply_markup))
        self._offer(OP_EDIT_MARKUP, logical_id=logical, chat_id=target, payload={
            "reply_markup": _wb._markup_to_frame(reply_markup),
            "native_id": native,
            "kwargs": self._passthrough(kwargs),
        }, transient={"reply_markup": reply_markup})
        return True

    async def delete_message(self, chat_id: Optional[int] = None,
                             message_id: Optional[int] = None, **kwargs: Any) -> bool:
        target = int(chat_id) if chat_id is not None else self.chat_id
        logical, native = self._target_ids(message_id)
        await _wb.emit_ui_frame(self.outbox, self.chat_id, "delete", source=self._ui_source, message_id=logical)
        self._offer(OP_DELETE, logical_id=logical, chat_id=target,
                    payload={"native_id": native,
                             "kwargs": self._passthrough(kwargs)})
        return True

    async def send_chat_action(self, chat_id: Optional[int] = None,
                               action: Any = None, **kwargs: Any) -> bool:
        target = int(chat_id) if chat_id is not None else self.chat_id
        self._emit("chat_action", action=str(action) if action else "typing")
        # "正在输入"是纯瞬时状态：补发一个三小时前的输入提示毫无意义，durable=False
        # 让它在通道不通时直接丢掉而不占待发库。
        self._offer(OP_CHAT_ACTION, chat_id=target, durable=False,
                    payload={"action": str(action) if action else "typing"})
        return True

    async def send_document(self, chat_id: Optional[int] = None, document: Any = None,
                            caption: Optional[str] = None, filename: Optional[str] = None,
                            relay_message_id: Any = None,
                            _local_api: Optional[Dict[str, str]] = None,
                            reply_markup: Any = None,
                            parse_mode: Any = None,
                            **kwargs: Any) -> _wb.WebMessage:
        target = int(chat_id) if chat_id is not None else self.chat_id
        display_name = _wb._media_filename(document, filename)
        # 提前取本地路径：一是文件对象读完可能被关闭，二是补发时 transient 已经
        # 没了，只能靠路径重新打开——拿不到路径的（BytesIO、file:// 容器路径）
        # 就是不可持久化的，durable=False。
        local_path = _wb._local_path_from_send_arg(document)
        message_id = self._resolve_send_id(relay_message_id)
        download_url = None
        if local_path is not None:
            token = _wb.MEDIA_TOKEN_REGISTRY.register(local_path, display_name)
            download_url = f"/api/media/{token}"
        flat_markup = _wb._markup_to_frame(reply_markup)
        self._emit("document", message_id=message_id,
                   filename=display_name,
                   caption=str(caption) if caption else None,
                   download_url=download_url,
                   reply_markup=flat_markup)
        effective_filename = filename or getattr(document, "filename", None)
        transient = {} if local_path is not None else {"document": _wb._snapshot_transient_media(document)}
        if reply_markup is not None:
            transient["reply_markup"] = reply_markup
        self._offer(OP_DOCUMENT, logical_id=message_id, chat_id=target,
                    durable=local_path is not None, payload={
                        "path": local_path,
                        "filename": effective_filename,
                        "caption": caption,
                        "parse_mode": str(parse_mode) if parse_mode else None,
                        "reply_markup": flat_markup,
                        "local_api": dict(_local_api) if _local_api else None,
                        "kwargs": self._passthrough(kwargs),
                    }, transient=transient)
        return _wb.WebMessage(self, message_id, target, str(caption or ""), reply_markup)

    async def send_photo(self, chat_id: Optional[int] = None, photo: Any = None,
                         caption: Optional[str] = None,
                         relay_message_id: Any = None,
                         reply_markup: Any = None,
                         parse_mode: Any = None,
                         **kwargs: Any) -> _wb.WebMessage:
        target = int(chat_id) if chat_id is not None else self.chat_id
        local_path = _wb._local_path_from_send_arg(photo)
        display_name = _wb._media_filename(photo, fallback="image")
        message_id = self._resolve_send_id(relay_message_id)
        download_url = None
        if local_path is not None:
            token = _wb.MEDIA_TOKEN_REGISTRY.register(local_path, display_name)
            download_url = f"/api/media/{token}"
        flat_markup = _wb._markup_to_frame(reply_markup)
        self._emit("photo", message_id=message_id,
                   filename=display_name,
                   caption=str(caption) if caption else None,
                   download_url=download_url,
                   reply_markup=flat_markup)
        transient = {} if local_path is not None else {"photo": _wb._snapshot_transient_media(photo)}
        if reply_markup is not None:
            transient["reply_markup"] = reply_markup
        self._offer(OP_PHOTO, logical_id=message_id, chat_id=target,
                    durable=local_path is not None, payload={
                        "path": local_path,
                        "filename": getattr(photo, "filename", None),
                        "caption": caption,
                        "parse_mode": str(parse_mode) if parse_mode else None,
                        "reply_markup": flat_markup,
                        "kwargs": self._passthrough(kwargs),
                    }, transient=transient)
        return _wb.WebMessage(self, message_id, target, str(caption or ""), reply_markup)

    async def send_visual_preview_group(self, chat_id: Optional[int], items: list,
                                        reply_markup: Any = None,
                                        fallback_record_id: Optional[int] = None) -> _wb.WebMessage:
        from .telegram_native import OP_NATIVE_MEDIA
        target = int(chat_id) if chat_id is not None else self.chat_id
        mid = _wb._allocate_web_message_id()
        flat_markup = _wb._markup_to_frame(reply_markup)
        transient = {"reply_markup": reply_markup} if reply_markup is not None else {}
        self._offer(
            OP_NATIVE_MEDIA,
            logical_id=mid,
            chat_id=target,
            payload={
                "artifacts": [dict(item) for item in items],
                "text": "",
                "reply_markup": flat_markup,
                "fallback_markup_record_id": fallback_record_id,
                "kwargs": {},
                "telegram_native": {"phase": "visual_preview", "owner_id": mid},
            },
            transient=transient,
        )
        return _wb.WebMessage(self, mid, target, "", reply_markup)

    async def finalize_generated_group(self, chat_id, message_id, artifacts, text, details, target_record_id):
        from .telegram_native import OP_NATIVE_MEDIA
        self._offer(OP_NATIVE_MEDIA, logical_id=message_id, chat_id=chat_id,
            payload={'artifacts': list(artifacts), 'text': text, 'details_html': details, '_edit': True,
                     'kwargs': {}, 'telegram_native': {'phase': 'media', 'owner_id': message_id, 'record_id': target_record_id}})

    async def send_generated_group(self, chat_id, artifacts, text=''):
        from .presentation import current_turn
        from .reply_presentation import remember_reply_messages
        from .telegram_native import OP_NATIVE_MEDIA
        from .web_media import build_media_presentation
        mid = _wb._allocate_web_message_id()
        view = build_media_presentation(text, artifacts)
        descriptors = []
        for item in view['media']:
            token = _wb.MEDIA_TOKEN_REGISTRY.register(item['path'], item['filename'])
            descriptors.append({**item, 'download_url': '/api/media/' + token})
        record_id = current_turn().last_record_id if current_turn() else None
        if record_id is not None:
            from .web_history import _section_ns
            namespace = _section_ns()
            if namespace:
                from .telegram_records import bind_record
                db = await namespace['BotMemoryDB'].get_instance()
                row = await db.get_display_message(record_id)
                if row:
                    await db.patch_display_metadata(record_id, {'web_live': {
                        'epoch': self.outbox.snapshot()['epoch'], 'message_ids': [mid]}})
                    await bind_record(db, row, [mid])
        await _wb.emit_ui_frame(self.outbox, self.chat_id, 'message', source=self._ui_source, message_id=mid,
            text=view['text'], media=descriptors, media_group_id=view['media_group_id'])
        self._offer(OP_NATIVE_MEDIA, logical_id=mid, chat_id=chat_id,
            payload={'artifacts': list(artifacts), 'text': view['text'], 'kwargs': {},
                     'telegram_native': {'phase': 'media', 'owner_id': mid, 'record_id': record_id}})
        message = _wb.WebMessage(self, mid, chat_id, view['text'])
        remember_reply_messages([message])
        return message

    async def get_file(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("Web 端不支持下载 Telegram 文件")

    async def forward_message(self, chat_id: Optional[int] = None,
                              from_chat_id: Optional[int] = None,
                              message_id: Optional[int] = None,
                              **kwargs: Any) -> _wb.WebMessage:
        # 与其他方法不同，这个**必须**同步等 Telegram：它不是"发出去"，而是
        # "读回来"——messages.py 用它做转发-读取-删除那套拉取完整内容的 trick，
        # 调用方要用返回值里的 text/caption。所以只能直接 await，但套一个超时，
        # 不让它无限期占住这一轮对话。拿不到就返回空占位，调用方的 try/except
        # 会自然走向下一个 fallback 分支。
        # 也**不** _emit 网页帧：转发-读取-删除是取内容的手段，不是用户可见的
        # 消息事件，镜像到网页只会凭空多出一条幽灵气泡。
        target = int(chat_id) if chat_id is not None else self.chat_id
        if self.real_bot is not None:
            try:
                real = await asyncio.wait_for(self.real_bot.forward_message(
                    chat_id=target,
                    from_chat_id=int(from_chat_id) if from_chat_id is not None else target,
                    message_id=message_id, **kwargs,
                ), timeout=_wb._MIRROR_TG_CALL_TIMEOUT)
            except Exception as exc:  # noqa: BLE001
                logger.warning("MirrorBot forward_message 失败: %s", exc)
                real = None
            if real is not None:
                text = getattr(real, "text", None) or getattr(real, "caption", None) or ""
                wrapped = _wb.WebMessage(self, self._allocate_message_id(), target, str(text))
                wrapped.text = text
                wrapped.caption = getattr(real, "caption", None)
                wrapped.message_id = getattr(real, "message_id", wrapped.message_id)
                return wrapped
        return _wb.WebMessage(self, self._allocate_message_id(), target, "")


class MirrorMessage:
    """代理真实 PTB Message：数据属性透传，发送/编辑方法走 MirrorBot 以镜像到网页。

    Telegram 侧对话核心大量使用 ``update.message.reply_text`` / ``status_msg.edit_text``
    这类方法。直接把这些调用喂给真实 Message 只会进 Telegram，网页看不到。本类把
    这几个写方法改路由到 MirrorBot，其余属性（text / from_user / chat / message_id /
    photo / document 等）原样透传给真实对象，保证读取语义不变。
    """

    def __init__(self, real_message: Any, bot: MirrorBot):
        object.__setattr__(self, "_real", real_message)
        object.__setattr__(self, "_bot", bot)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    @property
    def chat_id(self) -> Any:
        return getattr(self._real, "chat_id", None)

    def get_bot(self) -> MirrorBot:
        return self._bot

    async def reply_text(self, text: str, **kwargs: Any) -> _wb.WebMessage:
        return await self._bot.send_message(chat_id=self.chat_id, text=text, **kwargs)

    async def reply_markdown(self, text: str, **kwargs: Any) -> _wb.WebMessage:
        return await self._bot.send_message(chat_id=self.chat_id, text=text, **kwargs)

    async def reply_document(self, document: Any = None, **kwargs: Any) -> _wb.WebMessage:
        return await self._bot.send_document(chat_id=self.chat_id, document=document, **kwargs)

    async def reply_photo(self, photo: Any = None, **kwargs: Any) -> _wb.WebMessage:
        return await self._bot.send_photo(chat_id=self.chat_id, photo=photo, **kwargs)

    async def edit_text(self, text: str, **kwargs: Any) -> _wb.WebMessage:
        return await self._bot.edit_message_text(
            chat_id=self.chat_id, message_id=self._real.message_id, text=text, **kwargs,
        )

    async def edit_reply_markup(self, reply_markup: Any = None, **kwargs: Any) -> bool:
        return await self._bot.edit_message_reply_markup(
            chat_id=self.chat_id, message_id=self._real.message_id, reply_markup=reply_markup, **kwargs,
        )

    async def delete(self) -> bool:
        return await self._bot.delete_message(
            chat_id=self.chat_id, message_id=self._real.message_id,
        )


class _ConversationOutputProxy:
    """Keep native input/context data; replace only conversation output handles."""

    def __init__(self, real: Any, delivery_bot: MirrorBot, **overrides: Any):
        self._real = real
        self._bot = delivery_bot
        self.__dict__.update(overrides)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def get_bot(self) -> MirrorBot:
        return self._bot


def build_telegram_conversation_objects(update: Any, context: Any, outbox: Any,
                                        channel: Any = None):
    """Native Telegram input, with the same isolated outbox as Web/CLI output.

    Do not replace the input with a WebUpdate: origin, forwarding metadata,
    captions, callback identity and context data must remain native. In
    particular, never monkey-patch the real Bot into waiting on Telegram while
    an Agent owns the execution slot. Only the delivery worker touches it.
    """
    bot = MirrorBot(outbox, update.effective_chat.id, context.bot, channel=channel)
    bot._is_xgent_telegram_bot = True
    message = getattr(update, 'message', None)
    message = MirrorMessage(message, bot) if message is not None else None
    query = getattr(update, 'callback_query', None)
    if query is not None:
        original = query.message
        query = _ConversationOutputProxy(query, bot, message=MirrorMessage(original, bot))
    wrapped = _ConversationOutputProxy(
        update, bot, message=message, callback_query=query,
        effective_message=message if message is not None else query.message if query else None,
    )
    return wrapped, _ConversationOutputProxy(context, bot, bot=bot), bot


def build_web_mirror_objects(chat_id: int, outbox: _wb.WebOutbox, real_bot: Any,
                             channel: Any = None):
    """带 Telegram 镜像的对话三件套：网页消息同时进 Telegram。

    用于网页发起的普通对话（非 /命令、非按钮）。/命令和按钮走
    build_web_command_objects / build_web_callback_objects（纯网页，不回灌 TG），
    避免在网页点菜单时往 Telegram 刷一堆菜单消息。
    """
    bot = MirrorBot(outbox, chat_id, real_bot, channel=channel)
    update = _wb.WebUpdate(bot, chat_id)
    return update, _wb.WebContext(bot), bot


def build_web_command_objects(chat_id: int, outbox: _wb.WebOutbox, command_text: str,
                              real_bot: Any = None, channel: Any = None):
    """网页 /命令三件套：复用 Telegram 的 cmd_* 命令处理函数。

    用 MirrorBot（传 real_bot 时）让命令输出既推网页帧又发 Telegram，实现
    web→TG 同步。命令以 reply_text 新发消息为主，通道侧的逻辑 id → 真实 id
    映射保证后续 edit_text 也能正确更新 TG 端消息。real_bot 为 None 时退化为
    纯网页输出（等价 WebBot）。
    """
    bot = MirrorBot(outbox, chat_id, real_bot, channel=channel)
    update = _wb.WebUpdate(bot, chat_id)
    text = str(command_text or "")
    update.message.text = text
    context = _wb.WebContext(bot)
    # 与 PTB CommandHandler 对齐：命令名之后的空白分隔片段就是 context.args。
    context.args = text.split()[1:]
    return update, context, bot


def install_tg_to_web_mirror(real_bot: Any, outbox: _wb.WebOutbox):
    """TG -> Web 镜像：临时把真实 bot 的发送方法包成「发 TG + 推网页帧」。

    PTB 的 ExtBot 用 __slots__ 且实例无 __dict__，无法在实例上覆盖方法；
    TelegramObject 的 __setattr__ 也禁止实例属性赋值（连 object.__setattr__
    都被拒——send_message 是 read-only descriptor）。因此改为在**类**上用
    staticmethod 临时覆盖方法：staticmethod 不绑 self，wrapper 收到的 args
    不含 self，转发时显式把 real_bot 作为第一个参数传给原 function。

    类级覆盖是全局的，但全局对话锁保证同一时刻只有一轮对话在跑；并发按钮
    点击即使顺带被镜像，也只是让网页多看到一些菜单更新，可接受。返回的
    restore() 必须在 finally 里调用，否则真实 bot 会一直带着包装。

    与 MirrorBot（Web->TG）的区别：这里用的是真实 message_id，因为 Telegram 侧
    全程直接用真实 id；网页前端按帧里的 message_id 跟踪气泡，两套 id 互不冲突。
    """
    if real_bot is None:
        return lambda: None

    cls = type(real_bot)
    key = id(cls)

    # 重入保护：已有活跃补丁时复用，仅增计数、不再包裹，防止双层 wrapper 把
    # real_bot 注入成 chat_id（见模块顶部 _ACTIVE_MIRRORS 注释）。
    state = _wb._ACTIVE_MIRRORS.get(key)
    if state is not None:
        state[0] += 1
        return _make_mirror_release(key)

    saved: Dict[str, Any] = {}

    def _patch(name: str, wrapper: Any) -> None:
        # 存类上的原 function（未绑定），用 staticmethod 覆盖类属性。
        # staticmethod 不绑 self，wrapper 的 args 不含 self，与原实例覆盖
        # 方案一致；转发时显式传 real_bot 给原 function。
        if not hasattr(cls, name):
            return
        saved[name] = getattr(cls, name)
        setattr(cls, name, staticmethod(wrapper))

    def emit(frame_type: str, **fields: Any) -> None:
        if _wb._outbound_telegram.get():
            return
        from xgent_app.message_policy import current_policy
        policy = current_policy()
        if policy is not None and not policy.allows('web') and frame_type in {'photo', 'document'}:
            return
        frame: Dict[str, Any] = {"type": frame_type, "ts": time.time()}
        frame.update(fields)
        if outbox is not None:
            outbox.put(_wb._present_media_frame(frame))

    def _kw_text(kwargs: Dict[str, Any], args: tuple, send: bool = False) -> str:
        text = kwargs.get("text")
        if text is not None:
            return str(text)
        if send and len(args) >= 2:  # send_message(chat_id, text, ...)
            return str(args[1])
        if args:  # edit_message_text(text, ...)
            return str(args[0])
        return ""

    async def native_arguments(args, kwargs, *, send=False):
        native = dict(kwargs)
        positional = list(args)
        from .telegram_presentation import chat_payload
        prepared = chat_payload({'text': _kw_text(kwargs, args, send=send),
            'parse_mode': kwargs.get('parse_mode'), 'reply_markup': _wb._markup_to_frame(kwargs.get('reply_markup'))})
        if prepared is None:
            return positional, None
        if prepared['reply_markup'] != _wb._markup_to_frame(kwargs.get('reply_markup')):
            native['reply_markup'] = _wb.markup_from_frame(prepared['reply_markup'])
        if prepared['parse_mode'] != kwargs.get('parse_mode'):
            native['parse_mode'] = prepared['parse_mode']
        if 'text' in native:
            native['text'] = await render_telegram_text(prepared['text'], native.get('parse_mode'))
        else:
            index = 1 if send else 0
            if len(positional) > index:
                positional[index] = await render_telegram_text(prepared['text'], native.get('parse_mode'))
        return positional, native

    # send_message
    async def send_message(*args: Any, **kwargs: Any) -> Any:
        if 'reply_markup' in kwargs:
            kwargs['reply_markup'] = bind_callback_markup(kwargs['reply_markup'])
        native_args, native_kwargs = await native_arguments(args, kwargs, send=True)
        result = (await saved["send_message"](real_bot, *native_args, **native_kwargs) if native_kwargs is not None else
                  _wb.WebMessage(real_bot, _wb._allocate_web_message_id(), int(kwargs.get('chat_id') or args[0]), _kw_text(kwargs, args, send=True)))
        try:
            await _wb.emit_ui_frame(outbox, int(getattr(result, 'chat_id', None) or kwargs.get('chat_id')
                                           or (args[0] if args else 0)),
                 "message", source='telegram', message_id=getattr(result, "message_id", 0),
                 text=_kw_text(kwargs, args, send=True),
                 parse_mode=str(kwargs.get("parse_mode")) if kwargs.get("parse_mode") else None,
                 reply_markup=_wb._markup_to_frame(kwargs.get("reply_markup")))
        except Exception:  # noqa: BLE001
            pass
        return result
    send_message._xgent_native_labelled = True
    _patch("send_message", send_message)

    # edit_message_text(text, chat_id=None, message_id=None, ...)
    async def edit_message_text(*args: Any, **kwargs: Any) -> Any:
        if 'reply_markup' in kwargs:
            kwargs['reply_markup'] = bind_callback_markup(kwargs['reply_markup'])
        native_args, native_kwargs = await native_arguments(args, kwargs)
        result = (await saved["edit_message_text"](real_bot, *native_args, **native_kwargs) if native_kwargs is not None else
                  _wb.WebMessage(real_bot, int(kwargs.get('message_id') or args[2]), int(kwargs.get('chat_id') or args[1]), _kw_text(kwargs, args)))
        try:
            mid = kwargs.get("message_id")
            if mid is None and len(args) >= 3:
                mid = args[2]
            await _wb.emit_ui_frame(outbox, int(kwargs.get('chat_id') or getattr(result, 'chat_id', None)
                                           or (args[1] if len(args) >= 2 else 0)),
                 "edit", source='telegram', message_id=mid, text=_kw_text(kwargs, args),
                 parse_mode=str(kwargs.get("parse_mode")) if kwargs.get("parse_mode") else None,
                 reply_markup=_wb._markup_to_frame(kwargs.get("reply_markup")))
        except Exception:  # noqa: BLE001
            pass
        return result
    edit_message_text._xgent_native_labelled = True
    _patch("edit_message_text", edit_message_text)

    # edit_message_reply_markup
    async def edit_message_reply_markup(*args: Any, **kwargs: Any) -> Any:
        if 'reply_markup' in kwargs:
            kwargs['reply_markup'] = bind_callback_markup(kwargs['reply_markup'])
        from .telegram_presentation import chat_payload
        prepared = chat_payload({'reply_markup': _wb._markup_to_frame(kwargs.get('reply_markup'))})
        native = dict(kwargs)
        if prepared is not None and prepared.get('reply_markup') != _wb._markup_to_frame(kwargs.get('reply_markup')):
            native['reply_markup'] = _wb.markup_from_frame(prepared['reply_markup'])
        result = await saved["edit_message_reply_markup"](real_bot, *args, **native) if prepared is not None else True
        try:
            mid = kwargs.get("message_id")
            if mid is None and len(args) >= 2:
                mid = args[1]
            await _wb.emit_ui_frame(outbox, int(kwargs.get('chat_id') or (args[0] if args else 0)),
                 "edit_markup", source='telegram', message_id=mid,
                 reply_markup=_wb._markup_to_frame(kwargs.get("reply_markup")))
        except Exception:  # noqa: BLE001
            pass
        return result
    _patch("edit_message_reply_markup", edit_message_reply_markup)

    # delete_message
    async def delete_message(*args: Any, **kwargs: Any) -> Any:
        result = await saved["delete_message"](real_bot, *args, **kwargs)
        try:
            mid = kwargs.get("message_id")
            if mid is None and len(args) >= 2:
                mid = args[1]
            await _wb.emit_ui_frame(outbox, int(kwargs.get('chat_id') or (args[0] if args else 0)),
                                "delete", source='telegram', message_id=mid)
        except Exception:  # noqa: BLE001
            pass
        return result
    _patch("delete_message", delete_message)

    # send_chat_action
    async def send_chat_action(*args: Any, **kwargs: Any) -> Any:
        result = await saved["send_chat_action"](real_bot, *args, **kwargs)
        try:
            emit("chat_action", action=str(kwargs.get("action") or "typing"))
        except Exception:  # noqa: BLE001
            pass
        return result
    _patch("send_chat_action", send_chat_action)

    async def media_arguments(args, kwargs):
        positional, native = list(args), dict(kwargs)
        caption = kwargs.get('caption', args[2] if len(args) > 2 else None)
        rendered, overflow = await render_telegram_caption(caption, kwargs.get('parse_mode'))
        if 'caption' not in kwargs and len(positional) > 2:
            positional[2] = rendered
        else:
            native['caption'] = rendered
        if overflow is not None:
            await saved["send_message"](real_bot, chat_id=kwargs.get('chat_id', args[0] if args else None),
                                       text=await render_telegram_text(overflow, kwargs.get('parse_mode')),
                                       parse_mode=kwargs.get('parse_mode'))
        return positional, native, caption

    # send_document
    async def send_document(*args: Any, **kwargs: Any) -> Any:
        native_args, native, caption = await media_arguments(args, kwargs)
        result = await saved["send_document"](real_bot, *native_args, **native)
        try:
            doc = kwargs.get("document", args[1] if len(args) > 1 else None)
            name = _wb._media_filename(doc, kwargs.get("filename"))
            local_path = _wb._local_path_from_send_arg(doc)
            download_url = None
            if local_path is not None:
                token = _wb.MEDIA_TOKEN_REGISTRY.register(local_path, str(name))
                download_url = f"/api/media/{token}"
            emit("document", message_id=getattr(result, "message_id", 0),
                 filename=str(name),
                 caption=str(caption) if caption else None,
                 download_url=download_url)
        except Exception:  # noqa: BLE001
            pass
        return result
    send_document._xgent_native_labelled = True
    _patch("send_document", send_document)

    # send_photo
    async def send_photo(*args: Any, **kwargs: Any) -> Any:
        native_args, native, caption = await media_arguments(args, kwargs)
        result = await saved["send_photo"](real_bot, *native_args, **native)
        try:
            photo = kwargs.get("photo", args[1] if len(args) > 1 else None)
            local_path = _wb._local_path_from_send_arg(photo)
            name = _wb._media_filename(photo, fallback="image")
            download_url = None
            if local_path is not None:
                token = _wb.MEDIA_TOKEN_REGISTRY.register(local_path, name)
                download_url = f"/api/media/{token}"
            emit("photo", message_id=getattr(result, "message_id", 0),
                 filename=name,
                 caption=str(caption) if caption else None,
                 download_url=download_url)
        except Exception:  # noqa: BLE001
            pass
        return result
    send_photo._xgent_native_labelled = True
    _patch("send_photo", send_photo)

    def restore() -> None:
        # 类属性设回原 function（non-data descriptor，访问实例时自动绑 self）。
        for name, fn in saved.items():
            try:
                setattr(cls, name, fn)
            except Exception:  # noqa: BLE001
                pass

    _wb._ACTIVE_MIRRORS[key] = [1, restore]
    return _make_mirror_release(key)


def _make_mirror_release(key: int) -> Any:
    """引用计数 release：只有最后一个释放者才真正还原类属性。

    这样即使两个 process_conversation 交错（A 先 release、B 后 release），
    也不会在 A release 时就把类还原、再被 B 当作“原方法”重新包裹——只要还有
    任何一轮对话在用，补丁就保持原样；全都没了才一次性还原到真正的原始方法。
    """
    def release() -> None:
        state = _wb._ACTIVE_MIRRORS.get(key)
        if state is None:
            return
        state[0] -= 1
        if state[0] <= 0:
            _wb._ACTIVE_MIRRORS.pop(key, None)
            try:
                state[1]()
            except Exception:  # noqa: BLE001
                pass
    return release
