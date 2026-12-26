"""Global message, error, token usage, and audit recorder mixin."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional


class GlobalRecorderMixin:
    """始终记录所有操作（无论什么模式）；通过 _ns 绑定共享应用命名空间。"""

    _ns: Dict[str, Any] = {}

    @classmethod
    async def record(
        cls,
        msg_type: str,
        role: str,
        content: str,
        chat_id: Optional[int] = None,
        user_id: Optional[int] = None,
        session_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        stop_event: Optional[asyncio.Event] = None,
    ):
        """记录消息到全局表 - 始终记录。

        普通记录失败只记日志；附件关联是完整上下文的必要条件，必须写入成功。
        """
        ns = cls._ns
        message_type = ns['MessageType']
        bot_config = ns['BotConfig']
        current_scope = ns['current_scope']
        logger = ns['logger']

        from xgent_app.message_policy import stamp_record_metadata
        stamped_metadata = stamp_record_metadata(msg_type, role, metadata)
        from xgent_app.presentation import current_turn, record_presentation
        presentation = record_presentation(msg_type, content)
        if presentation is not None:
            stamped_metadata.setdefault('presentation', presentation)
        turn = current_turn()
        if msg_type == message_type.AGENT_RESULT and turn and turn.active_operation:
            progress = turn.operation_messages.get(turn.active_operation.get('sequence'))
            if progress is not None and not progress.finalized:
                outbox = getattr(progress.bot, 'outbox', None) or ns['get_web_outbox']()
                if outbox is not None:
                    stamped_metadata.setdefault(
                        'web_live',
                        {
                            'epoch': outbox.snapshot()['epoch'],
                            'message_ids': [progress.message_id],
                        },
                    )
        stamped_metadata.setdefault('src', ns['_RECORDER_SOURCE_ID'])
        if current_scope().run_id:
            stamped_metadata.setdefault('run_id', current_scope().run_id)
        if turn is not None:
            stamped_metadata.setdefault('reply_group_id', turn.reply_group_id)
        if current_scope().telegram_delivery is False:
            stamped_metadata['telegram_route_enabled'] = False
        if current_scope().origin == 'telegram':
            from xgent_app.telegram_records import source_bot_id
            stamped_metadata.setdefault('telegram_source_bot_id', source_bot_id())
        ui_generation = ns['active_ui_generation']()
        if ui_generation is not None:
            stamped_metadata.setdefault('ui_generation', ui_generation)
        rowid = None
        try:
            db = await ns['BotMemoryDB'].get_instance()
            rowid = await db.record_global_message(
                chat_id=chat_id or bot_config.AUTHORIZED_USER_ID,
                user_id=user_id or 0,
                msg_type=msg_type,
                role=role,
                content=content,
                session_id=session_id or current_scope().conversation_id,
                metadata=stamped_metadata,
                **({'stop_event': stop_event} if stop_event is not None else {}),
            )
        except Exception as e:
            if isinstance(e, (ns['UiHistoryError'], ns['ConversationError'])):
                raise
            if 'compression_job_id' in stamped_metadata:
                raise ns['CompressionError'](f"恢复回复写入失败：{e}") from e
            if 'attachments' in stamped_metadata or 'model_context' in stamped_metadata:
                raise ns['AttachmentContextError'](f"附件关联写入失败，未调用模型：{e}") from e
            logger.error(f"全局消息记录失败（已忽略，不中断主流程）: {e}")

        from xgent_app.tool_context import active_tool_result
        tool_scope = active_tool_result.get()
        if tool_scope is not None and msg_type in {
            message_type.AGENT_RESULT,
            message_type.MEDIA_REPLY,
            message_type.USER_FILE,
            message_type.USER_PHOTO,
        }:
            if rowid is None:
                raise ns['AttachmentContextError']('工具结果留存失败，未调用下一轮模型。')
            tool_scope.row_ids.append(rowid)
        turn = current_turn()
        if turn is not None and rowid is not None:
            if (
                msg_type == message_type.AGENT_RESULT
                and turn.active_operation
                and stamped_metadata.get('presentation', {}).get('operation')
            ):
                turn.active_operation['result_record_id'] = rowid
            if not hasattr(turn, 'record_ids'):
                turn.record_ids = {}
            if not hasattr(turn, 'record_contents'):
                turn.record_contents = {}
            turn.record_ids[msg_type] = rowid
            turn.record_contents[msg_type] = str(content)
        if turn is not None and msg_type in {
            message_type.AI_REPLY,
            message_type.MEDIA_REPLY,
            message_type.AGENT_RESULT,
            'presentation_note',
            message_type.RUNTIME_ERROR,
        }:
            turn.last_record_id = rowid
        if msg_type == message_type.AI_REPLY:
            if turn is not None:
                turn.saved_reply(rowid)
            return rowid
        try:
            ns['write_model_trace']("operation", {
                "msg_type": msg_type,
                "role": role,
                "chat_id": chat_id or bot_config.AUTHORIZED_USER_ID,
                "user_id": user_id or 0,
                "session_id": session_id or current_scope().conversation_id,
                "content": content,
                "metadata": metadata,
            })
        except Exception as e:
            logger.error(f"trace 记录失败（已忽略，不中断主流程）: {e}")
        return rowid

    @classmethod
    def format_error(
        cls,
        error: Any,
        *,
        detail: Any = None,
    ) -> str:
        """Format and redact an error message without writing to conversation history."""
        ns = cls._ns
        from xgent_app.error_reporting import error_text
        raw = (
            detail
            if detail is not None
            else (ns['format_provider_exception'](error) if isinstance(error, BaseException) else str(error))
        )
        text = error_text(ns['redact_sensitive_text'](str(raw)))
        if not text.startswith('⚠️ '):
            text = '⚠️ ' + text
        return text

    @classmethod
    async def record_error(
        cls,
        error: Any,
        chat_id: Optional[int] = None,
        *,
        source: str = 'runtime',
        detail: Any = None,
        display_metadata: Optional[Dict[str, Any]] = None,
    ):
        """Persist user-visible failures before delivery; don't record them as AI replies."""
        ns = cls._ns
        from xgent_app.error_reporting import error_context
        from xgent_app.message_policy import NON_CONVERSATION_ERROR_SOURCES
        if source in NON_CONVERSATION_ERROR_SOURCES:
            return cls.format_error(error, detail=detail)
        context = error_context()
        chat_id = chat_id or (context[0] if context else ns['BotConfig'].AUTHORIZED_USER_ID)
        saved = getattr(error, '_xgent_error_record', None)
        if isinstance(saved, tuple) and saved[0] == chat_id:
            return saved[1]
        text = cls.format_error(error, detail=detail)
        metadata: Dict[str, Any] = {
            **(display_metadata or {}),
            'error_source': source,
            'error_type': type(error).__name__ if isinstance(error, BaseException) else 'reported_error',
            'display': {'content': text, 'parse_mode': None},
        }
        if source in {'model_stream', 'model_background', 'model_nonstream', 'model_empty', 'model_timeout'}:
            from xgent_app.conversations import reply_generation_snapshot
            metadata['model_error'] = True
            generation = reply_generation_snapshot()
            if generation:
                metadata.setdefault('ai_generation', generation)
        if context and context[0] == chat_id:
            metadata['ui_generation'] = context[1]
        try:
            row_id = await cls.record(
                ns['MessageType'].RUNTIME_ERROR, 'user', text, chat_id=chat_id, metadata=metadata,
            )
            if row_id is not None and isinstance(error, BaseException):
                try:
                    error._xgent_error_record = (chat_id, text, row_id)
                except Exception:
                    pass
        except ns['UiHistoryError']:
            if isinstance(error, BaseException):
                try:
                    error._xgent_error_record = (chat_id, text, None)
                except Exception:
                    pass
        except Exception as record_exc:
            ns['logger'].error('错误记录写入失败: %s', ns['redact_sensitive_text'](str(record_exc)))
        return text

    @classmethod
    async def record_user_message(
        cls,
        content: str,
        msg_type: Optional[str] = None,
        chat_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """记录用户消息。"""
        ns = cls._ns
        if msg_type is None:
            msg_type = ns['MessageType'].USER_TEXT
        return await cls.record(
            msg_type=msg_type,
            role='user',
            content=content,
            chat_id=chat_id,
            user_id=ns['BotConfig'].AUTHORIZED_USER_ID,
            metadata=metadata,
        )

    @classmethod
    async def record_attachment_message(
        cls,
        content: str,
        msg_type: str,
        chat_id: int,
        attachments: List[Dict[str, Any]],
        generation: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        ns = cls._ns
        attachment_err = ns['AttachmentContextError']
        if not attachments:
            raise attachment_err("附件列表为空，未调用模型。")
        metadata = dict(metadata or {})
        metadata.setdefault('attachment_received_at_ns', time.time_ns())
        if generation is None:
            db = await ns['BotMemoryDB'].get_instance()
            generation = await db.get_attachment_generation()
        row_id = await cls.record_user_message(
            content,
            msg_type,
            chat_id,
            metadata={
                **metadata,
                'attachments': attachments,
                'attachment_generation': generation,
            },
        )
        if row_id is None:
            raise attachment_err("附件关联未成功保存，未调用模型。")
        from xgent_app.attachment_versions import confirm_upload_received
        confirm_upload_received()
        if ns['current_scope']().origin == 'telegram':
            try:
                outbox = ns['get_web_outbox']() or ns.get('_web_external_outbox')
                if outbox is not None:
                    db = await ns['BotMemoryDB'].get_instance()
                    row = await db.get_display_message(row_id)
                    if row is not None:
                        message = await asyncio.to_thread(
                            ns['build_history_message'],
                            row,
                            ns['ArtifactManager'].ROOT_DIR,
                            ns['AgentExecutor'].WORK_DIR,
                        )
                        if generation == await db.get_attachment_generation():
                            frame = {
                                **message,
                                'type': 'record_snapshot',
                                'record_id': row_id,
                                'text': message['content'],
                                'ui_generation': generation,
                            }
                            frame.pop('content', None)
                            outbox.put(frame)
            except Exception:
                ns['logger'].warning('Telegram 用户附件网页同步失败，历史记录仍可读取', exc_info=True)
        return row_id

    @classmethod
    async def record_ai_reply(
        cls,
        content: str,
        chat_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        stop_event: Optional[asyncio.Event] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
    ):
        """Keep a display snapshot separate from the original model-visible text."""
        ns = cls._ns
        metadata = {'generated_media_processed': True, **(metadata or {})}
        from xgent_app.tool_calls import current_session
        session = current_session()
        if session is not None:
            metadata.setdefault('agent_call_mode', session.mode)
        markdown_to_telegram_html = ns['markdown_to_telegram_html']
        if metadata.get('native_calls'):
            from xgent_app.native_rendering import segments
            pieces = segments(content, metadata['native_calls'])
            metadata.setdefault(
                'display',
                {
                    'content': '\n'.join(
                        markdown_to_telegram_html(s['text']) if s['kind'] == 'markdown' else s['text']
                        for s in pieces
                    ),
                    'parse_mode': 'HTML',
                },
            )
            metadata.setdefault('web_display', {'version': 1, 'segments': pieces, 'presentation_mode': 'folded'})
        if provider or model:
            metadata.setdefault('ai_generation', {
                'provider': str(provider or ''),
                'model': str(model or ''),
                'generated_at': time.time(),
            })
        if 'display' not in metadata:
            display = (
                ns['_folded_display_html'](content)
                if ns['_should_hide_protocol_blocks']()
                else markdown_to_telegram_html(content)
            )
            metadata['display'] = {'content': display, 'parse_mode': 'HTML'}
        if 'web_display' not in metadata:
            from xgent_app.web_display import build_web_display
            metadata['web_display'] = build_web_display(
                content,
                fold=True,
                mode=ns['_presentation_mode'](),
                presentation={'agent_call_mode': metadata.get('agent_call_mode')},
            )
        return await cls.record(
            msg_type=ns['MessageType'].AI_REPLY,
            role='assistant',
            content=content,
            chat_id=chat_id,
            metadata=metadata,
            **({'stop_event': stop_event} if stop_event is not None else {}),
        )

    @classmethod
    async def record_token_usage(
        cls,
        content: str,
        chat_id: Optional[int] = None,
        usage: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        *,
        parent_record_id: Optional[int] = None,
        associate_reply: bool = True,
        elapsed_seconds: Optional[float] = None,
    ):
        """记录 token 用量提示，并双写独立统计表。"""
        ns = cls._ns
        metadata: Optional[Dict[str, Any]] = None
        if usage or model:
            metadata = {}
            if model:
                metadata['model'] = model
            if usage:
                meta_usage = {}
                for _k in (
                    'input_tokens', 'output_tokens', 'cached_tokens',
                    'reasoning_tokens', 'visible_output_tokens', 'total_tokens',
                ):
                    _v = usage.get(_k)
                    if _v is not None:
                        meta_usage[_k] = _v
                if meta_usage:
                    metadata['usage'] = meta_usage
        from xgent_app.presentation import current_turn
        parent = None
        db = None
        if associate_reply and (current_turn() is None or current_turn().active_reply is None):
            db = await ns['BotMemoryDB'].get_instance()
            cid = ns['current_scope']().conversation_id
            cursor = await (await db._get_conn()).execute(
                "SELECT * FROM global_messages WHERE session_id=? AND msg_type='ai_reply' AND withdrawn=0 "
                + ('AND id=?' if parent_record_id is not None else 'ORDER BY id DESC LIMIT 1'),
                (cid, parent_record_id) if parent_record_id is not None else (cid,),
            )
            parent = await cursor.fetchone()
            await cursor.close()
            if parent:
                metadata = dict(metadata or {})
                metadata['presentation'] = {'version': 1, 'kind': 'token_usage', 'reply_record_id': parent['id']}
        rowid = await cls.record(
            msg_type=ns['MessageType'].TOKEN_USAGE,
            role='assistant',
            content=content,
            chat_id=chat_id,
            metadata=metadata,
        )
        if rowid is not None and parent is not None and metadata and metadata.get('usage'):
            from xgent_app.presentation import metadata_dict
            saved = dict(parent)
            parent_meta = metadata_dict(saved.get('metadata'))
            facts = parent_meta.setdefault('presentation', {'version': 1, 'kind': 'ai_reply', 'mode': 'folded'})
            facts.update(usage=metadata['usage'], model=metadata.get('model') or '')
            if elapsed_seconds is not None:
                facts['elapsed_seconds'] = elapsed_seconds
            await db.backfill_attachment_metadata(saved['id'], saved.get('metadata'), parent_meta)
        if metadata and (metadata.get('model') or metadata.get('usage')):
            try:
                db = await ns['BotMemoryDB'].get_instance()
                await db.add_token_stat(
                    model=metadata.get('model') or '',
                    usage=metadata.get('usage') or {},
                    ts=time.time(),
                    source_rowid=rowid,
                )
            except Exception as e:
                ns['logger'].error(f"token 用量统计写入失败（已忽略，不中断主流程）: {e}")
        return rowid

    @classmethod
    async def record_media_reply(
        cls,
        content: str,
        chat_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """记录外部媒体模块回复，避免和聊天AI混成同一个说话人。"""
        ns = cls._ns
        return await cls.record(
            msg_type=ns['MessageType'].MEDIA_REPLY,
            role='media_module',
            content=content,
            chat_id=chat_id,
            metadata={'generated_media_processed': True, **(metadata or {})},
        )

    @classmethod
    async def record_system_op(
        cls,
        operation: str,
        details: Optional[Dict[str, Any]] = None,
        chat_id: Optional[int] = None,
    ):
        """记录系统操作"""
        ns = cls._ns
        await cls.record(
            msg_type=ns['MessageType'].SYSTEM_OP,
            role='system',
            content=operation,
            chat_id=chat_id,
            metadata={'ui_audit': True, **(details or {})},
        )

    @classmethod
    async def record_system_message(
        cls,
        content: str,
        chat_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """记录系统消息到 AI 可见的上下文（操作结果/确认信息）。"""
        ns = cls._ns
        return await cls.record(
            msg_type=ns['MessageType'].SYSTEM_OP,
            role='system',
            content=content,
            chat_id=chat_id,
            metadata=metadata,
        )

    @classmethod
    async def record_button_click(cls, button_data: str, chat_id: Optional[int] = None):
        """记录按钮点击"""
        ns = cls._ns
        await cls.record(
            msg_type=ns['MessageType'].BUTTON_CLICK,
            role='user',
            content=f"点击按钮: {button_data}",
            chat_id=chat_id,
            user_id=ns['BotConfig'].AUTHORIZED_USER_ID,
        )
