"""Application-facing workbench service; HTTP delegates here, not a second agent engine."""
from __future__ import annotations
import contextlib
from xgent_app.knowledge import KnowledgeDocuments, DocumentError, document_operation, compose_skill_text, bump_knowledge_revision, update_skill_references, read_knowledge_state
import asyncio
import base64
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta
import hashlib
import json
import logging
import math
import re
from pathlib import Path
import time
from urllib.parse import urlsplit, parse_qsl
from zoneinfo import ZoneInfo
from .web_history import build_history_message
from .ui_history import ui_record, hide_audit_record, is_hidden_telegram_shell_ui
from .workbench_sources import owners as resource_owners, source_info, reference_anchor, output_sources
from .data_bundles import BundleError
from .data_operations import DataOperations


def _web_asset_version():
    root = Path(__file__).resolve().parent / "webui" / "assets"
    digest = hashlib.sha256()
    for path in sorted(root.glob("*")):
        if path.is_file() and path.suffix in {".js", ".css"}:
            digest.update(path.name.encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


WEB_ASSET_VERSION = _web_asset_version()
_logger = logging.getLogger(__name__)
_WORKBENCH_REQUEST_TTL_SECONDS = 7 * 86400

class WorkbenchError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status

def _integer(value, default=50, maximum=100):
    try:
        if isinstance(value, bool): raise ValueError()
        return max(1, min(int(value), maximum))
    except (ValueError, TypeError): return default

def _pack(value):
    return base64.urlsafe_b64encode(json.dumps(value, separators=(',', ':')).encode()).decode()

def _unpack(value):
    try:
        data = json.loads(base64.urlsafe_b64decode(value))
        if not isinstance(data, list) or len(data) != 4 or not isinstance(data[0], (int, float)): raise ValueError()
        if not math.isfinite(data[0]) or data[1] not in (0, 1) or not isinstance(data[2], str): raise ValueError()
        return data
    except Exception: raise WorkbenchError('历史游标无效，请重新加载') from None


def task_timing(item, *, task=False):
    start = item.get('last_started_at' if task else 'started_at')
    finish = item.get('last_finished_at' if task else 'finished_at')
    if item.get('status') == 'running':
        finish = None  # A repeated task may still carry the previous finish.
    if not start:
        start = finish = None
    item.update(started_at=start, finished_at=finish,
                elapsed_seconds=max(0, time.time() - start) if start and not finish else None,
                duration_seconds=max(0, finish - start) if start and finish else None)
    return item

from xgent_app.conversations import conversation_operation, current_scope, get_conversations, stamp_frame, ConversationError


class Workbench:
    def __init__(self, namespace):
        self.ns = namespace
        self._ready = False
        self._init_lock = asyncio.Lock()
        self._mutation_lock = asyncio.Lock()
        self._background = set()
        self._settings_lock = asyncio.Lock()
        self._data_operations = None
        self._project_updates = None
        # data/estimate 的短 TTL 结果缓存（最多 8 组不同勾选签名）：
        # 备份估算要递归扫描数据目录并抽样压缩，重复打开或切换勾选不该反复重算。
        self._estimate_cache = OrderedDict()

    async def db(self):
        db = await self.ns['BotMemoryDB'].get_instance()
        if not self._ready:
            async with self._init_lock:
                if not self._ready:
                    async with db._write() as conn:
                        await conn.execute('CREATE INDEX IF NOT EXISTS wb_history_order ON global_messages(timestamp, id)')
                        await conn.execute('CREATE INDEX IF NOT EXISTS wb_history_session_active ON global_messages(session_id, withdrawn, timestamp, id)')
                        await conn.execute('CREATE INDEX IF NOT EXISTS wb_ui_order ON ui_messages(generation, timestamp, ui_message_id)')
                        await conn.execute('CREATE INDEX IF NOT EXISTS wb_runs_order ON trigger_runs(task_id, created_at)')
                        await conn.execute('CREATE TABLE IF NOT EXISTS workbench_requests (request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT, created_at REAL NOT NULL)')
                        await conn.execute('DELETE FROM workbench_requests WHERE created_at < ? AND result IS NOT NULL', (time.time() - _WORKBENCH_REQUEST_TTL_SECONDS,))
                    self._ready = True
        return db

    def background(self, coro):
        task = asyncio.create_task(coro)
        self._background.add(task)
        def done(t):
            self._background.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    redact = self.ns.get('redact_sensitive_text', str)
                    _logger.error('Workbench 后台任务失败: %s', redact(str(exc)), exc_info=exc)
        task.add_done_callback(done)
        return task

    async def handle(self, method, resource, data):
        if resource.startswith('system/update'):
            from .project_updates import ProjectUpdates
            if self._project_updates is None:self._project_updates=ProjectUpdates(self.ns,self.background)
            try:
                if resource=='system/update' and method=='GET':return self._project_updates.status(data.get('id'))
                if resource=='system/update/check' and method=='POST':return await self._project_updates.check(data)
                if resource=='system/update/start' and method=='POST':return await self._project_updates.start(data)
                raise WorkbenchError('更新接口不存在',404)
            except ValueError as exc:raise WorkbenchError(str(exc),409) from exc
        version_operation = resource in {'artifacts/versions', 'artifacts/version_preview', 'artifacts/version_download', 'artifacts/restore_version'}
        navigation = resource in {'conversations', 'global-search', 'system/logs'} or resource.startswith(('conversations/', 'conversation-groups','data/')) or resource in {'tasks','tasks/cancel','skills','memories','mcp','prompts','tools'} or resource.startswith(('skills/','memories/','mcp/','prompts/','tools/'))
        cid = None if navigation else data.get('conversation_id')
        conversation_export = resource == 'conversations/export'
        if conversation_export:
            if method != 'POST':
                raise WorkbenchError('请使用 POST 导出对话', 405)
            cid = data.get('id')
            if not isinstance(cid, str) or not cid:
                raise WorkbenchError('缺少导出目标对话', 400)
        if version_operation and not cid:
            raise WorkbenchError('缺少附件所属会话', 409)
        if method != 'GET' and resource in {'memory/clear','tasks/create'} and not cid:
            raise WorkbenchError('缺少目标会话，请刷新后重试。', 409)
        from xgent_app.interaction import interaction
        try:
            with interaction('web', 'management'):
                # A tab's explicit target is independent of the shared default.
                # Scope generation, callback ownership and mutation guards remain.
                async with conversation_operation(cid, allow_archived=conversation_export or method=='GET' and (version_operation or resource in {'history','search','artifacts/preview','artifacts/cover','visual','visual/source','command-output','conversation-usage'}), fresh=True, selector='shared'):
                    return await self._handle_scoped(method, resource, data)
        except ConversationError as exc:
            raise WorkbenchError(str(exc), exc.status) from exc

    async def _handle_scoped(self, method, resource, data):
        if resource=='command-output' and method=='GET':
            from .command_output import load_command_output
            from .output_archive import OutputArchiveError
            try:
                return await load_command_output(await self.db(),current_scope().conversation_id,data.get('record_id'),int(data.get('offset',0)),self.ns['ArtifactManager'].ROOT_DIR,view=data.get('view','output'))
            except (ValueError,OutputArchiveError) as exc:raise WorkbenchError(str(exc),400) from exc
        await self.db()
        if resource in {'visual','visual/source'}:
            from .visual_pages import read_visual,VisualPageError
            if method!='GET':raise WorkbenchError('页面读取仅支持 GET。',405)
            try:return await read_visual(await self.db(),str(data.get('conversation_id') or ''),data.get('record_id'),
                                         self.ns['ArtifactManager'].ROOT_DIR,download=resource.endswith('/source'),index=data.get('index',0))
            except (VisualPageError,OSError) as exc:raise WorkbenchError(str(exc),404) from exc
        if resource == 'conversations/export':
            from .conversation_export import export_conversation, export_conversation_markdown
            from .compression import CompressionError
            fmt = str(data.get('format') or 'zip').strip().lower()
            if fmt not in {'zip', 'markdown'}:
                raise WorkbenchError('不支持的导出格式（仅支持 zip / markdown）', 400)
            try:
                if fmt == 'markdown':
                    return await export_conversation_markdown(self.ns, await self.db(), current_scope().conversation_id)
                return await export_conversation(self.ns)
            except (CompressionError, ValueError, OSError) as exc:
                raise WorkbenchError(str(exc), 409) from exc
        if resource == 'ask':
            from .web_ask import handle_ask
            return await handle_ask(self.ns,method,data,self.background,idempotent=True)
        if resource.startswith('data/'):
            if self._data_operations is None:
                self._data_operations = DataOperations(self.ns)
            operations = self._data_operations
            try:
                if resource == 'data/estimate' and method == 'GET':
                    signature = repr(sorted((data or {}).items()))
                    now = time.monotonic()
                    cached = self._estimate_cache.get(signature)
                    if cached and now - cached[0] < 60:
                        self._estimate_cache.move_to_end(signature)
                        return cached[1]
                    result = await asyncio.to_thread(operations.estimate, data)
                    self._estimate_cache[signature] = (now, result)
                    self._estimate_cache.move_to_end(signature)
                    while len(self._estimate_cache) > 8:
                        self._estimate_cache.popitem(last=False)
                    return result
                if resource == 'data/export' and method == 'POST':
                    return await operations.export(data)
                if resource == 'data/backup-settings' and method == 'GET':
                    return operations.backup_settings()
                if resource == 'data/backup-settings' and method == 'POST':
                    return await asyncio.to_thread(operations.save_backup_settings, data)
                if resource == 'data/backups' and method == 'GET':
                    return await asyncio.to_thread(operations.list_backups)
                if resource == 'data/backups/delete' and method == 'POST':
                    return await asyncio.to_thread(operations.delete_backups, data)
                if resource == 'data/import-stored' and method == 'POST':
                    return await operations.import_stored(data)
                if resource == 'data/import' and method == 'POST' and data.get('_bundle_path'):
                    return await operations.upload_import(data)
                if resource == 'data/import/cancel' and method == 'POST':
                    return await operations.cancel_import(data)
                if resource == 'data/activate' and method == 'POST':
                    self._estimate_cache.clear()
                    return await asyncio.to_thread(operations.activate, data)
                if resource == 'data/status' and method == 'GET':
                    return operations.status(data.get('id'))
                if resource == 'data/download' and method == 'GET':
                    return operations.download(data.get('id'))
                if resource == 'data/backup-download' and method == 'GET':
                    return operations.download_backup(data.get('name'))
                raise WorkbenchError('数据维护接口不存在',404)
            except (BundleError, TypeError, ValueError) as exc:
                raise WorkbenchError(str(exc),409) from exc
        if resource == 'conversation-groups' and method == 'GET':
            return await self.conversations({})
        organization = {'conversation-groups/create': 'create_group',
                        'conversation-groups/rename': 'rename_group',
                        'conversation-groups/delete': 'delete_group',
                        'conversations/move': 'move', 'conversations/pin': 'pin',
                        'conversations/unpin': 'unpin'}
        if resource in organization:
            if method != 'POST':
                raise WorkbenchError('请使用 POST 修改分组', 405)
            db = await self.db()
            gid = await db.organize_conversations(organization[resource], data)
            await get_conversations().poll_once()
            return {'ok': True, 'group_id': gid, **await self.conversations({})}
        if resource == 'conversations/set_bot':
            if method != 'POST':
                raise WorkbenchError('请使用设置操作', 405)
            if not self.ns['BotConfig'].TOKEN:
                raise WorkbenchError('此部署未配置 Telegram Bot', 409)
            draft = data.get('new_conversation')
            if ('expected_bot' not in data or data['expected_bot'] is not None and not isinstance(data['expected_bot'], str)
                    or data.get('expected_draft') is not None and not isinstance(data['expected_draft'], str)
                    or draft is None and (not isinstance(data.get('id'), str) or not data['id'] or type(data.get('generation')) is not int)):
                raise WorkbenchError('缺少有效的目标会话或 Bot 选择版本', 400)
            db = await self.db()
            if draft is not None:
                changed = '新对话' if await db.set_bot_new_conversation(draft, data.get('group_id'), data['expected_bot'], data.get('expected_draft')) else None
            else:
                changed = await db.set_bot_conversation(data['id'], data['generation'], data['expected_bot'], data.get('expected_draft'))
            await get_conversations().poll_once()
            notify = self.ns.get('_notify_owner_soon')
            if changed and callable(notify):
                # System notice only: sent straight to Telegram, never recorded
                # into conversation history or model context.
                name = changed if len(changed) <= 60 else changed[:59] + '…'
                notify(f'🔀 系统提示：Bot 当前对话已切换到「{name}」（来自网页）')
            return {'ok': True, **await self.conversations({})}
        if resource in {'artifacts/versions', 'artifacts/version_preview', 'artifacts/version_download', 'artifacts/restore_version'}:
            from .attachment_version_api import AttachmentVersionAPI
            from .attachment_versions import VersionError
            from .attachments import AttachmentContextError
            api = AttachmentVersionAPI(self)
            action = resource.split('/')[1]
            if (action == 'restore_version') != (method == 'POST'):
                raise WorkbenchError('此版本操作不支持该请求方式', 405)
            try:
                return await api.restore(data) if action == 'restore_version' else await api.read(action, data)
            except (VersionError, AttachmentContextError, OSError) as exc:
                # Expected version conflicts are UI feedback, not new chat/error rows.
                raise WorkbenchError(str(exc), getattr(exc, 'status', 409)) from exc
        branch_resources = {
            'conversations/branch/preview', 'conversations/branch', 'conversations/lineage',
            'conversations/branch/apply-preview', 'conversations/branch/apply',
            'conversations/withdraw/preview', 'conversations/withdraw',
            'conversations/retry',
            'conversations/draft',
        }
        if resource in branch_resources:
            from .conversation_branching import ConversationBranchService, BranchingError
            service = ConversationBranchService(
                await self.db(), code_root=self.ns['AgentExecutor'].WORK_DIR,
                storage_root=self.ns['ArtifactManager'].ROOT_DIR,
            )
            cid = str(data.get('conversation_id') or data.get('id') or '')
            if not cid:
                raise WorkbenchError('缺少目标对话', 400)
            try:
                if resource == 'conversations/lineage' and method == 'GET':
                    return await service.lineage(cid)
                if method != 'POST':
                    raise WorkbenchError('此操作需要 POST', 405)
                if resource == 'conversations/draft':
                    return await service.update_draft(cid, data)
                record_id = data.get('record_id')
                if resource in {'conversations/branch/preview', 'conversations/branch',
                                'conversations/withdraw/preview', 'conversations/withdraw',
                                'conversations/retry'}:
                    if type(record_id) is not int or record_id <= 0:
                        raise WorkbenchError('缺少有效消息', 400)
                if resource == 'conversations/branch/preview':
                    return await service.branch_preview(cid, record_id, str(data.get('mode') or ''))
                if resource == 'conversations/branch':
                    async with self._mutation_lock:
                        result = await service.create_branch(cid, record_id, str(data.get('mode') or ''),
                                                             request_id=data.get('request_id'))
                    await get_conversations().poll_once()
                    return result
                if resource == 'conversations/branch/apply-preview':
                    return await service.apply_preview(cid)
                if resource == 'conversations/branch/apply':
                    async with self._mutation_lock:
                        async with get_conversations().file_maintenance_slot():
                            return await service.apply(cid, data)
                if resource == 'conversations/withdraw/preview':
                    return await service.withdraw_preview(cid, record_id)
                if resource == 'conversations/withdraw':
                    async with self._mutation_lock:
                        async with get_conversations().file_maintenance_slot(cid):
                            result = await service.withdraw(cid, record_id, data)
                    outbox = self.ns.get('get_web_outbox', lambda: None)()
                    if outbox is not None:
                        outbox.put({'type': 'conversation_withdrawn', 'conversation_id': cid,
                                    'record_id': record_id, 'request_id': data.get('request_id')})
                    deleter = self.ns.get('_delete_withdrawn_telegram')
                    if callable(deleter):
                        self.background(deleter(result.get('telegram_native_message_ids', []),
                                                result.get('telegram_logical_message_ids', []), data.get('request_id')))
                    await get_conversations().poll_once()
                    return result
                if resource == 'conversations/retry':
                    async with self._mutation_lock:
                        async with get_conversations().file_maintenance_slot(cid):
                            result = await service.prepare_retry_last_reply(cid, record_id)
                    outbox = self.ns.get('get_web_outbox', lambda: None)()
                    if outbox is not None:
                        outbox.put({'type': 'conversation_withdrawn', 'conversation_id': cid,
                                    'record_id': result['record_id'], 'request_id': data.get('request_id')})
                    deleter = self.ns.get('_delete_withdrawn_telegram')
                    if callable(deleter):
                        self.background(deleter(result.get('telegram_native_message_ids', []),
                                                result.get('telegram_logical_message_ids', []), data.get('request_id')))
                    await get_conversations().poll_once()
                    submit_retry = self.ns.get('_web_submit_retry')
                    if callable(submit_retry) and outbox is not None:
                        submit_retry(cid, outbox, resume_turn_id=result.get('resume_turn_id'))
                    return {'ok': True, 'conversation_id': cid, 'record_id': result['record_id']}
                raise WorkbenchError('对话分支接口不存在', 404)
            except BranchingError as exc:
                raise WorkbenchError(str(exc), getattr(exc, 'status', 409)) from exc
        if method == 'GET':
            if resource == 'global-search':
                from .conversation_search import SearchError, global_search
                try:
                    return await global_search(await (await self.db())._get_conn(), data)
                except SearchError as exc:
                    raise WorkbenchError(str(exc)) from exc
            operations = {'conversations': self.conversations, 'conversations/delete_info': self.conversation_delete_info, 'conversations/search': self.search_conversations, 'conversation-usage': self.conversation_usage, 'bootstrap': self.bootstrap, 'history': self.history, 'search': self.search,
                          'tasks': self.tasks, 'artifacts': self.artifacts, 'providers': self.providers,
                          'mcp': self.mcp_servers, 'prompts': self.prompts, 'tools': self.tools_catalog,
                          'skills': self.skills, 'memories': self.memories, 'usage': self.usage, 'usage/records': self.usage_records, 'usage/export': self.export_usage_csv,
                          'artifacts/preview': self.artifact_preview, 'artifacts/cover': self.artifact_cover, 'settings/blacklist': self.blacklist, 'settings': self.read_settings, 'system/logs': self.system_logs}
        else:
            operations = {**{f'{kind}/{action}': self.document_action for kind in ('skills','memories') for action in ('create','update','rename','delete')}, **{f'conversations/{action}': self.conversation_action for action in ('create','create_child','switch','rename','archive','restore','reset_context','delete')},
                          'tasks/create': self.create_task, 'tasks/cancel': self.cancel_tasks,
                          'tasks/pause': self.pause_task, 'tasks/resume': self.resume_task,
                          'tasks/run-now': self.run_task_now,
                          'providers/save': self.save_provider, 'providers/delete': self.delete_provider,
                          'providers/fetch': self.fetch_models, 'providers/test': self.test_provider_model,
                          'providers/select': self.select_model,
                          'providers/import': self.import_providers, 'providers/export': self.export_providers,
                          'mcp/save': self.save_mcp_server, 'mcp/delete': self.delete_mcp_server,
                          'mcp/toggle': self.toggle_mcp, 'mcp/test': self.test_mcp_server,
                          'mcp/call': self.call_mcp_tool,
                          'mcp/refresh': self.refresh_mcp, 'mcp/import': self.import_mcp_servers,
                          'mcp/export': self.export_mcp_servers,
                          'prompts/save': self.save_prompt, 'prompts/reset': self.reset_prompt,
                          'prompts/reload': self.reload_prompts,
                          'tools/search-key': self.save_search_key, 'tools/search-test': self.test_search_key,
                          'skills/state': self.skill_state, 'settings': self.settings,
                          'settings/blacklist': self.save_blacklist, 'password': self.password, 'memory/clear': self.clear_memory, 'settings/web': self.web_settings}
        operation = operations.get(resource)
        if operation is None: raise WorkbenchError('工作台接口不存在', 404)
        try:
            if resource.startswith('conversations/'):
                data = {**data, 'action': resource.split('/', 1)[1]}
            if resource.startswith(('skills/','memories/')) and resource != 'skills/state':
                kind, action = resource.split('/',1)
                data = {**data, 'kind':kind, 'action':action}
            return await operation(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Credentials supplied in invalid forms must be redacted before persistence.
            for key in ('password', 'repeat', 'api_key'):
                if isinstance(data.get(key), str) and (key != 'repeat' or resource == 'password'):
                    self.ns['register_runtime_secret'](str(data.get(key) or ''))
            for container in (data, data.get('connection') if isinstance(data.get('connection'), dict) else {}):
                for map_key in ('env', 'headers'):
                    if isinstance(container.get(map_key), dict):
                        for val in container[map_key].values():
                            if isinstance(val, str) and len(val.strip()) >= 6:
                                self.ns['register_runtime_secret'](val.strip())
            failure = await self.ns['GlobalRecorder'].record_error(exc, source='workbench')
            if isinstance(exc, (WorkbenchError, DocumentError)):
                redactor = self.ns.get('redact_sensitive_text')
                clean = redactor(str(exc)) if callable(redactor) else str(exc)
                raise WorkbenchError(clean, exc.status) from None
            status = 400 if isinstance(exc, (ValueError, TypeError)) else 500
            raise WorkbenchError(failure, status) from None

    async def bootstrap(self, data):
        await self.ns['UserDataManager'].init()
        await self.refresh_providers([])
        self.ns['_ensure_web_command_map']()
        db = await self.db()
        from .web_branding import BRANDING_KEY
        keys = [key for key in self.ns.get('WEB_EDITABLE_SETTINGS', set())
                if key not in {'hide_protocol_blocks', BRANDING_KEY}]
        conn = await db._get_conn()
        cursor = await conn.execute('SELECT key,value FROM config WHERE key IN (' + ','.join('?' for _ in keys) + ')', keys)
        stored = {row['key']: row['value'] for row in await cursor.fetchall()}
        await cursor.close()
        for key in keys:
            # The retired boolean is a write-through API alias, not another
            # stored source of truth. Replaying both rows from an unordered set
            # made the selected mode depend on PYTHONHASHSEED.
            if key not in stored:
                db._config_cache.pop(key, None)
                continue
            try:
                value = json.loads(stored[key])
            except (ValueError, TypeError):
                value = stored[key]
            db._config_cache[key] = value
            # Missing rows (including virtual settings such as chat_model/skill_state)
            # must not create None entries that suppress runtime getter defaults.
            # Explicit 0/False/empty collections are real settings, not missing values.
            if value is not None:
                self.ns['UserDataManager'].set(key, value)
        settings = await self.ns['_web_read_settings']()
        visible_names = self.ns.get('visible_command_names', lambda names: names)(self.ns['_WEB_COMMAND_MAP'])
        commands = [{'cmd': '/' + name, 'desc': self.ns['command_description'](name)}
                    for name in sorted(visible_names, key=lambda n: (n != 'start', n))]
        return {'settings': settings, 'commands': commands,
                'conversations': await self.conversations({}),
                'capabilities': {'tasks': True, 'providers': True, 'skills': True, 'mcp': True, 'usage': True, 'artifacts': True, 'shared_memory': True},
                'timezone': self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE,
                'version': self.ns.get('RUNTIME_CODE_VERSION', self.ns.get('CODE_VERSION', '')),
                'asset_version': WEB_ASSET_VERSION,
                'web': await self.read_settings({}),
                'media_model': {'provider': self.ns['get_model_target_provider_name']('media'),
                                'model': self.ns['UserDataManager'].get('default_media_model', '')}}

    async def _attach_conversation_actions(self, conn, messages):
        turn_ids = sorted({message.get('turn_id') for message in messages if message.get('turn_id')})
        turn_info = {}
        effective_final = {}
        if turn_ids:
            placeholders = ','.join('?' for _ in turn_ids)
            cur = await conn.execute(f'SELECT * FROM conversation_turns WHERE id IN ({placeholders})', turn_ids)
            turn_info = {row['id']: dict(row) for row in await cur.fetchall()}
            await cur.close()
            cur = await conn.execute(
                f"SELECT turn_id, MAX(id) AS last_id FROM global_messages WHERE turn_id IN ({placeholders}) "
                "AND withdrawn=0 AND msg_type IN ('ai_reply','runtime_error') GROUP BY turn_id",
                turn_ids,
            )
            latest_by_turn = {row['turn_id']: int(row['last_id']) for row in await cur.fetchall() if row['last_id'] is not None}
            await cur.close()
            for tid, turn in turn_info.items():
                effective_final[tid] = latest_by_turn.get(tid)
        running_run = (await get_conversations().state()).get('runs', {}).get(current_scope().conversation_id)
        last_retryable_id = None
        if not running_run:
            cur = await conn.execute(
                "SELECT id, msg_type, metadata FROM global_messages WHERE session_id=? AND withdrawn=0 "
                "AND msg_type IN ('ai_reply','runtime_error','user_text','user_file','user_photo','command') "
                "ORDER BY id DESC LIMIT 20",
                (current_scope().conversation_id,),
            )
            tail_rows = await cur.fetchall()
            await cur.close()
            for candidate in tail_rows:
                try:
                    meta = json.loads(candidate['metadata']) if isinstance(candidate['metadata'], str) else (candidate['metadata'] or {})
                except (TypeError, ValueError):
                    meta = {}
                if isinstance(meta, dict) and (meta.get('ui_only') or meta.get('ui_audit')):
                    continue
                if candidate['msg_type'] in {'ai_reply', 'runtime_error'}:
                    last_retryable_id = int(candidate['id'])
                break
        for message in messages:
            message.pop('conversation_actions', None)
            turn = turn_info.get(message.get('turn_id'))
            if not turn:
                if message.get('role') == 'user' and message.get('msg_type') in {'user_text','user_file','user_photo','command'}:
                    message['conversation_actions'] = {'branch_mode': 'user', 'withdraw': True}
                elif message.get('msg_type') in {'ai_reply', 'runtime_error'}:
                    actions = {'branch_mode': 'assistant'}
                    if last_retryable_id is not None and message.get('id') == last_retryable_id:
                        actions['retry'] = True
                    message['conversation_actions'] = actions
                continue
            if turn.get('status') in {'running', 'withdrawn'}:
                continue
            if (message.get('role') == 'user' and message.get('msg_type') in {'user_text','user_file','user_photo','command'}
                    and turn.get('user_record_id') == message.get('id')):
                message['conversation_actions'] = {'branch_mode': 'user', 'withdraw': True}
            elif (message.get('msg_type') in {'ai_reply', 'runtime_error'}
                  and effective_final.get(turn['id']) == message.get('id')):
                actions = {'branch_mode': 'assistant'}
                if last_retryable_id is not None and message.get('id') == last_retryable_id:
                    actions['retry'] = True
                message['conversation_actions'] = actions
        return running_run

    async def history(self, data):
        if data.get('presentation_ids') is not None:
            # Reproject only already-loaded records; cursors and unrelated DOM stay intact.
            values = str(data['presentation_ids']).split(',')
            if len(values) > 100 or any(not value.isdigit() for value in values):
                raise ValueError('无效的历史记录列表')
            db = await self.db()
            conn = await db._get_conn()
            ids = [int(value) for value in values]
            placeholders = ','.join('?' for _ in ids)
            cursor = await conn.execute('SELECT * FROM global_messages WHERE session_id=? AND withdrawn=0 AND ('
                f'id IN ({placeholders}) OR '
                f"(CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.presentation.reply_record_id') END) IN ({placeholders}) OR "
                f"(CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.presentation.anchor_record_id') END) IN ({placeholders}) OR "
                "(msg_type IN ('token_usage','agent_status') AND id BETWEEN ? AND ? "
                "AND (CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.presentation.version') END) IS NULL)) ORDER BY timestamp,id",
                [current_scope().conversation_id, *ids, *ids, *ids, min(ids), max(ids)])
            rows = [dict(row) for row in await cursor.fetchall()]
            await cursor.close()
            from .presentation import link_usage_records
            link_usage_records(rows)
            messages = [build_history_message(row, self.ns['ArtifactManager'].ROOT_DIR,
                         str(Path(self.ns['AgentExecutor'].WORK_DIR) / 'workspace')) for row in rows]
            running_run = await self._attach_conversation_actions(conn, messages)
            return {'messages': messages, 'ui_generation': await db.get_attachment_generation(),
                    'conversation_id': current_scope().conversation_id,
                    'presentation_mode': self.ns['UserDataManager'].get('presentation_mode', 'folded'),
                    'running': running_run}
        if data.get('anchor') and not data.get('_anchor_side'):
            # A location is a window, not a cut-off point. Return both sides
            # with independent cursors while keeping the old fields compatible.
            half = max(1, _integer(data.get('limit')) // 2)
            left = await self.history({**data, 'limit': half, '_anchor_side': True})
            anchor_cursor = (left.get('messages') or [{}])[-1].get('history_cursor')
            right = await self.history({**data, 'anchor': '', 'before': '',
                'after': anchor_cursor, 'limit': half, '_anchor_side': True}) if anchor_cursor else {**left, 'messages': []}
            if left.get('ui_generation') != right.get('ui_generation'):
                return {**left, 'reset': True, 'messages': []}
            return {**left, 'anchor': data['anchor'],
                    'messages': left['messages'] + right['messages'],
                    'last_cursor': right['last_cursor'] or left['last_cursor'],
                    'before': {'cursor': left['first_cursor'], 'has_more': bool(left['next_cursor'])},
                    'after': {'cursor': right['last_cursor'] or left['last_cursor'], 'has_more': bool(right['next_cursor'])}}
        db = await self.db()
        conn = await db._get_conn()
        generation = await db.get_attachment_generation()
        limit = _integer(data.get('limit'))
        forward = bool(data.get('after'))
        token = data.get('after') or data.get('before')
        boundary = _unpack(token) if token else None
        reset = {'messages': [], 'ui_generation': generation, 'ui_tombstones': [],
                 'conversation_id': current_scope().conversation_id, 'reset': True, 'next_cursor': None, 'first_cursor': None, 'last_cursor': None}
        if boundary and boundary[3] != generation:
            return reset
        query = str(data.get('q') or '').strip()[:200]
        anchor = str(data.get('anchor') or '')
        if anchor:
            kind, _, key = anchor.partition(':')
            sql = ('SELECT timestamp FROM ui_messages WHERE ui_message_id=? AND conversation_id=? AND withdrawn=0'
                   if kind == 'ui' else 'SELECT timestamp FROM global_messages WHERE id=? AND session_id=? AND withdrawn=0')
            cur = await conn.execute(sql, (key, current_scope().conversation_id))
            row = await cur.fetchone()
            await cur.close()
            if row is None: raise WorkbenchError('消息已不存在', 404)
            boundary = [row['timestamp'], 1 if kind == 'ui' else 0,
                        (key if kind == 'ui' else f'{int(key):020d}') + '\uffff', generation]
            forward = False
        found, tombstones = [], []
        scanned = 0
        direction = 'ASC' if forward else 'DESC'
        op = '>' if forward else '<'
        # Limit each indexed source before merging. No printf/UNION sort across the full history.
        while len(found) <= limit and scanned < 10000:
            batch = []
            for source in (0, 1):
                table = 'ui_messages' if source else 'global_messages'
                key_column = 'ui_message_id' if source else 'id'
                text_column = 'payload' if source else 'content'
                where, params = ((['conversation_id=?', 'withdrawn=0'], [current_scope().conversation_id])
                                 if source else (["session_id=?", "withdrawn=0", "msg_type<>?"],
                                                 [current_scope().conversation_id, str(self.ns['MessageType'].AGENT_CMD)]))
                if boundary:
                    ts, boundary_source, key, _ = boundary
                    if source == boundary_source:
                        if not source:
                            suffix = key.endswith('\uffff')
                            key = int(key.rstrip('\uffff'))
                            if suffix and not forward: key += 1
                        where.append(f'(timestamp,{key_column}) {op} (?,?)')
                        params.extend((ts, key))
                    else:
                        inclusive = (source > boundary_source) if forward else (source < boundary_source)
                        where.append(f'timestamp {op}{"=" if inclusive else ""} ?')
                        params.append(ts)
                if query:
                    where.append(f'instr(lower({text_column}),lower(?))>0')
                    params.append(query)
                cur = await conn.execute(f'SELECT * FROM {table} WHERE {" AND ".join(where)} '
                                         f'ORDER BY timestamp {direction}, {key_column} {direction} LIMIT 128', params)
                for item in await cur.fetchall():
                    row = dict(item)
                    row['_source'] = source
                    row['_key'] = row['ui_message_id'] if source else f"{row['id']:020d}"
                    batch.append(row)
                await cur.close()
            batch.sort(key=lambda r: (r['timestamp'], r['_source'], r['_key']), reverse=not forward)
            batch = batch[:128]  # Do not advance past unread rows from either individually bounded source.
            from .presentation import link_usage_records
            link_usage_records(sorted((row for row in batch if not row['_source']), key=lambda row: (row['timestamp'], row['id'])))
            if not batch: break
            for row in batch:
                scanned += 1
                boundary = [row['timestamp'], row['_source'], row['_key'], generation]
                if row['_source']:
                    if is_hidden_telegram_shell_ui(row):
                        continue
                    message = ui_record(row, active_generation=generation)
                    if message.pop('deleted', False):
                        tombstones.append({k: message[k] for k in ('ui_message_id','revision','ui_generation')})
                        continue
                else:
                    if hide_audit_record(row) or self.ns['is_redundant_agent_command_record'](row['msg_type'], row['content']): continue
                    message = await asyncio.to_thread(build_history_message, row, self.ns['ArtifactManager'].ROOT_DIR,
                                                      str(Path(self.ns['AgentExecutor'].WORK_DIR) / 'workspace'))
                message['history_key'] = 'ui:' + row['_key'] if row['_source'] else 'history:' + str(row['id'])
                message['history_cursor'] = _pack(boundary)
                found.append(message)
                if len(found) > limit: break
            if len(batch) < 128: break
        more = len(found) > limit or scanned >= 10000
        found = found[:limit]
        cursor = found[-1]['history_cursor'] if found and more else (_pack(boundary) if more else None)
        if not forward: found.reverse()
        running_run = await self._attach_conversation_actions(conn, found)
        if await db.get_attachment_generation() != generation: return reset
        return {'messages': found, 'next_cursor': cursor,
                'first_cursor': found[0]['history_cursor'] if found else None,
                'last_cursor': found[-1]['history_cursor'] if found else None,
                'conversation_id': current_scope().conversation_id,
                'ui_generation': generation, 'ui_tombstones': tombstones, 'busy': self.ns['_web_is_busy'](),
                'running': running_run}

    async def search(self, data):
        if not str(data.get('q') or '').strip(): return {'messages': [], 'next_cursor': None}
        return await self.history({**data, 'limit': min(_integer(data.get('limit')), 50)})

    async def tasks(self, data):
        db = await self.db(); conn = await db._get_conn(); task_id = str(data.get('id') or '')
        if task_id:
            task = await db.get_trigger_task(task_id)
            if task is None: raise WorkbenchError('任务不存在', 404)
            owner = await db.get_session(task['conversation_id'])
            if owner is None or owner.get('deleting'): raise WorkbenchError('任务不存在', 404)
            task['conversation_name'] = owner['name']
            task['conversation_archived'] = bool(owner['archived'])
            task['source'] = source_info(owner, await reference_anchor(conn, task['conversation_id'], task_id))
            task_timing(task, task=True)
            before = data.get('before')
            boundary = json.loads(before) if before else [time.time()+1, '\uffff']
            if not isinstance(boundary,list) or len(boundary)!=2: raise WorkbenchError('运行记录游标无效')
            cur = await conn.execute('SELECT * FROM trigger_runs WHERE task_id=? AND (created_at,run_id)<(?,?) ORDER BY created_at DESC,run_id DESC LIMIT 51', (task_id, *boundary))
            runs = [dict(row) for row in await cur.fetchall()]; await cur.close()
            for run in runs:
                run['source'] = source_info(owner, await reference_anchor(conn, task['conversation_id'], run['run_id']))
                task_timing(run)
            return {'task': task, 'runs': runs[:50], 'next_cursor': json.dumps([runs[49]['created_at'],runs[49]['run_id']]) if len(runs)>50 else None}
        status = str(data.get('status') or '')
        kind = str(data.get('kind') or '')
        search = str(data.get('q') or '').strip()[:200]
        try:
            offset = max(0, int(data.get('offset') or 0))
        except (ValueError, TypeError, OverflowError):
            raise WorkbenchError('任务分页位置无效') from None
        source = str(data.get('source_conversation_id') or '')
        clauses, params = ["conversation_id IN (SELECT id FROM chat_sessions WHERE deleting=0)"], []
        if source and source != 'all':
            clauses.append('conversation_id=?'); params.append(source)
        if kind == 'condition':
            clauses.append("COALESCE(condition_expr, '') != ''")
        elif kind in ('cron', 'once', 'immediate'):
            clauses.append('schedule_type=?'); params.append(kind)
        elif kind:
            raise WorkbenchError('触发方式无效')
        if search:
            # Treat SQL wildcard characters as literal search text.
            pattern = '%' + search.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
            clauses.append("(summary LIKE ? ESCAPE '!' OR command LIKE ? ESCAPE '!' OR id LIKE ? ESCAPE '!')")
            params.extend([pattern] * 3)
        count_clauses, count_params = list(clauses), list(params)
        if status:
            clauses.append('status=?'); params.append(status)
        condition = 'WHERE ' + ' AND '.join(clauses) if clauses else ''
        cur = await conn.execute(f'SELECT COUNT(*) FROM trigger_tasks {condition}', params)
        total = (await cur.fetchone())[0]; await cur.close()
        # A saved page can become empty after cross-channel cancellation/filter changes.
        offset = min(offset, max(0, (total - 1) // 50 * 50))
        cur = await conn.execute(f'SELECT * FROM trigger_tasks {condition} ORDER BY created_at DESC, id DESC LIMIT 51 OFFSET ?', (*params, offset))
        rows = [dict(r) for r in await cur.fetchall()]; await cur.close()
        cur = await conn.execute('SELECT status, COUNT(*) AS count FROM trigger_tasks WHERE ' + ' AND '.join(count_clauses) + ' GROUP BY status', count_params)
        counts = {r['status']: r['count'] for r in await cur.fetchall()}; await cur.close()
        sources = await db.get_all_sessions()
        owners = {item['id']: item for item in sources}
        for task in rows:
            task_timing(task, task=True)
            owner = owners.get(task['conversation_id'], {})
            task['conversation_name'] = owner.get('name', task['conversation_id'])
            task['conversation_archived'] = bool(owner.get('archived'))
            task['source'] = source_info(owner, await reference_anchor(conn, task['conversation_id'], task['id']))
        return {'sources': sources, 'source_conversation_id': source, 'items': rows[:50], 'offset': offset, 'total': total, 'counts': counts,
                'next_offset': offset+50 if len(rows)>50 else None,
                'timezone': self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE}

    async def create_task(self, data):
        request_id = str(data.get('request_id') or '')
        if not re.fullmatch(r'[a-zA-Z0-9_-]{16,80}', request_id): raise WorkbenchError('缺少有效的请求标识')
        fields = {key: data[key] for key in ('command','task','after','at','cron','when','repeat','timezone') if key in data}
        if not isinstance(fields.get('command'), str) or not fields['command'].strip(): raise WorkbenchError('命令不能为空')
        if 'repeat' in fields and not isinstance(fields['repeat'],bool): raise WorkbenchError('重复监控必须是布尔值')
        if any(not isinstance(v,str) for k,v in fields.items() if k!='repeat'): raise WorkbenchError('任务参数必须是文本')
        fingerprint = hashlib.sha256(json.dumps({'conversation_id': current_scope().conversation_id, **fields}, sort_keys=True).encode()).hexdigest(); db = await self.db()
        async with self._mutation_lock:
            async with db._transaction() as conn:
                await conn.execute('DELETE FROM workbench_requests WHERE created_at < ? AND result IS NOT NULL', (time.time() - _WORKBENCH_REQUEST_TTL_SECONDS,))
                cur = await conn.execute('SELECT * FROM workbench_requests WHERE request_id=?', (request_id,))
                previous = await cur.fetchone(); await cur.close()
                if previous:
                    if previous['fingerprint'] != fingerprint: raise WorkbenchError('请求标识已用于其他任务', 409)
                    if previous['result']: return json.loads(previous['result'])
                    raise WorkbenchError('此请求可能已执行，请先检查任务列表，不要重复创建', 409)
                await conn.execute('INSERT INTO workbench_requests VALUES (?,?,NULL,?)', (request_id,fingerprint,time.time()))
            async def perform():
                try:
                    result = await self.ns['SelfTriggerManager'].register_from_fields(**fields,
                        chat_id=self.ns['BotConfig'].AUTHORIZED_USER_ID, conversation_id=current_scope().conversation_id)
                    response = {'ok': True, 'message': result}
                except Exception as exc:
                    failure = await self.ns['GlobalRecorder'].record_error(exc, source='task_create')
                    response = {'ok': False, 'error': failure}
                async with db._write() as conn:
                    await conn.execute('UPDATE workbench_requests SET result=? WHERE request_id=?', (json.dumps(response),request_id))
                return response
            return await asyncio.shield(self.background(perform()))

    async def cancel_tasks(self, data):
        if data.get('confirm') is not True: raise WorkbenchError('取消任务需要确认')
        ids = data.get('ids')
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100: raise WorkbenchError('请选择 1–100 个任务')
        db = await self.db()
        for task_id in ids:
            task = await db.get_trigger_task(str(task_id))
            if task is None:
                raise WorkbenchError('任务不存在', 404)
            owner = await db.get_session(task['conversation_id'])
            if owner is None or owner.get('deleting'):
                raise WorkbenchError('任务来源已不存在', 404)
        results = [await self.ns['SelfTriggerManager'].cancel(str(task_id)) for task_id in ids]
        return {'ok': True, 'messages': results}

    async def _require_owned_task(self, task_id: str):
        db = await self.db()
        task = await db.get_trigger_task(task_id)
        if task is None:
            raise WorkbenchError('任务不存在', 404)
        owner = await db.get_session(task['conversation_id'])
        if owner is None or owner.get('deleting'):
            raise WorkbenchError('任务来源已不存在', 404)
        return task

    async def pause_task(self, data):
        task_id = str(data.get('id') or '').strip()
        if not task_id:
            raise WorkbenchError('缺少任务 ID')
        await self._require_owned_task(task_id)
        try:
            msg = await self.ns['SelfTriggerManager'].pause(task_id)
        except ValueError as exc:
            raise WorkbenchError(str(exc), 409) from None
        return {'ok': True, 'message': msg, 'task': await (await self.db()).get_trigger_task(task_id)}

    async def resume_task(self, data):
        task_id = str(data.get('id') or '').strip()
        if not task_id:
            raise WorkbenchError('缺少任务 ID')
        await self._require_owned_task(task_id)
        try:
            msg = await self.ns['SelfTriggerManager'].resume(task_id)
        except ValueError as exc:
            raise WorkbenchError(str(exc), 409) from None
        return {'ok': True, 'message': msg, 'task': await (await self.db()).get_trigger_task(task_id)}

    async def run_task_now(self, data):
        if data.get('confirm') is not True:
            raise WorkbenchError('立即试跑任务需要确认')
        task_id = str(data.get('id') or '').strip()
        if not task_id:
            raise WorkbenchError('缺少任务 ID')
        await self._require_owned_task(task_id)
        try:
            msg = await self.ns['SelfTriggerManager'].run_now(task_id)
        except ValueError as exc:
            raise WorkbenchError(str(exc), 409) from None
        return {'ok': True, 'message': msg}

    async def providers(self, data):
        db = await self.db(); db._providers_cache = None
        providers = await db.get_providers()
        return {'items': [{'name':name, **{k:v for k,v in value.items() if k!='api_key'}, 'has_key': bool(value.get('api_key'))} for name,value in providers.items()],
                'formats': sorted(self.ns['VALID_PROVIDER_API_FORMATS'])}

    async def refresh_providers(self, names):
        for name in names: self.ns['PortalManager'].remove_portal(name)
        db = await self.db()
        db._providers_cache = None
        await self.ns['UserDataManager'].reload_providers()
        for target in ('chat', 'media'):
            meta = self.ns['get_model_target_meta'](target)
            for field in ('provider', 'model'):
                value = await db.get_config_fresh(meta[field + '_config_key'])
                self.ns['UserDataManager'].set(meta[field + '_state_key'], value)
        status_raw = await db.get_config_fresh('model_fetch_status', {})
        self.ns['UserDataManager'].set(
            'model_fetch_status',
            status_raw if isinstance(status_raw, dict) else {},
        )

    async def _update_model_fetch_status(self, db, updater):
        raw = await db.get_config_fresh('model_fetch_status', {})
        status_map = dict(raw) if isinstance(raw, dict) else {}
        if updater(status_map):
            await self.ns['UserDataManager'].save_config('model_fetch_status', status_map)

    def validate_provider(self, data, old=None):
        name = str(data.get('name') or '').strip()
        if not name or len(name)>100 or any(c in name for c in '|\r\n'): raise WorkbenchError('提供商名称不能为空或含分隔符')
        base, error = self.ns['validate_provider_base_url'](str(data.get('base_url') or ''))
        parsed = urlsplit(base)
        if parsed.username or parsed.password or any(k.lower() in {'key','api_key','apikey','token','access_token'} for k,v in parse_qsl(parsed.query)):
            raise WorkbenchError('不要在接口地址中嵌入凭据，请使用独立的 API Key 字段')
        fmt = str(data.get('api_format') or 'openai')
        if fmt not in self.ns['VALID_PROVIDER_API_FORMATS']: raise WorkbenchError('不支持的接口格式')
        models = data.get('models', (old or {}).get('models', []))
        if not isinstance(models,list) or not all(isinstance(m,str) and 0<len(m)<512 for m in models): raise WorkbenchError('模型列表格式错误')
        key = (old or {}).get('api_key','')
        if data.get('clear_key') is True: key = ''
        elif 'api_key' in data:
            if not isinstance(data['api_key'],str): raise WorkbenchError('密钥必须是文本')
            key = data['api_key'].strip()
        return name, base, key, list(dict.fromkeys(models)), fmt

    async def save_provider(self, data):
        async with self._mutation_lock:
            db = await self.db(); db._providers_cache = None; providers = await db.get_providers()
            old_name = str(data.get('original_name') or data.get('name') or '')
            old_provider = providers.get(old_name)
            name, base, key, models, fmt = self.validate_provider(data, old_provider)
            self.ns['register_runtime_secret'](key)
            if data.get('create') and name in providers: raise WorkbenchError('提供商已存在，请编辑现有配置')
            if old_name != name and name in providers: raise WorkbenchError('提供商名称已存在')
            fetched_models = None
            if isinstance(data.get('fetched_models'), list):
                cleaned = [m.strip() for m in data['fetched_models'] if isinstance(m, str) and 0 < len(m.strip()) < 512]
                if cleaned:
                    fetched_models = list(dict.fromkeys(cleaned))
            async with db._transaction() as conn:
                if old_name != name and old_name in providers:
                    await conn.execute('DELETE FROM providers WHERE name=?',(old_name,))
                    for target in ('active_provider','default_media_provider'):
                        await conn.execute('UPDATE config SET value=? WHERE key=? AND value IN (?,?)',
                                           (json.dumps(name),target,json.dumps(old_name),old_name))
                await conn.execute('INSERT OR REPLACE INTO providers(name,base_url,api_key,models,api_format) VALUES(?,?,?,?,?)',
                                   (name,base,key,json.dumps(models),fmt))
            db._providers_cache = None
            endpoint_changed = bool(
                old_provider is not None and (
                    old_provider.get('base_url') != base or old_provider.get('api_format') != fmt
                )
            )
            def _sync_fetch_status(status_map):
                changed = False
                if old_name and old_name != name and old_name in status_map:
                    moved = status_map.pop(old_name)
                    status_map[name] = moved
                    changed = True
                if fetched_models:
                    status_map[name] = {'models': fetched_models, 'ts': int(time.time())}
                    changed = True
                elif endpoint_changed and name in status_map:
                    status_map.pop(name, None)
                    changed = True
                return changed
            await self._update_model_fetch_status(db, _sync_fetch_status)
            await self.refresh_providers([old_name,name])
            for target in ('chat', 'media'):
                if self.ns['get_model_target_provider_name'](target) == name and self.ns['get_model_target_name'](target) not in models:
                    await self.ns['save_model_target_selection'](target, None, None)
                    if target == 'chat': await self.ns['sync_chat_session_model'](None)
        return {'ok':True, **await self.providers({})}

    async def delete_provider(self, data):
        if data.get('confirm') is not True: raise WorkbenchError('删除提供商需要确认')
        async with self._mutation_lock:
            await self.refresh_providers([])
            db = await self.db()
            name = str(data.get('name') or '')
            if name not in await db.get_providers(): raise WorkbenchError('提供商不存在', 404)
            targets = [t for t in ('chat','media') if self.ns['get_model_target_provider_name'](t) == name]
            await db.delete_provider(name)
            await self._update_model_fetch_status(db, lambda m: m.pop(name, None) is not None)
            for target in targets:
                await self.ns['save_model_target_selection'](target, None, None)
                if target == 'chat': await self.ns['sync_chat_session_model'](None)
            await self.refresh_providers([name])
        return {'ok': True}

    async def fetch_models(self,data):
        db=await self.db(); providers=await db.get_providers(); saved_name=str(data.get('name') or ''); saved_provider=providers.get(saved_name)
        name, provider = saved_name, saved_provider
        has_override = isinstance(data.get('connection'), dict)
        if has_override:
            name,base,key,_,fmt=self.validate_provider(data['connection'],saved_provider)
            self.ns['register_runtime_secret'](key)
            provider={'api_key':key,'base_url':base,'api_format':fmt}
        if provider is None: raise WorkbenchError('提供商不存在',404)
        models,error=await self.ns['ModelClient'].fetch_knowledge_detailed(name,provider['api_key'],provider['base_url'],provider.get('api_format','openai'))
        if error: raise WorkbenchError(self.ns['redact_sensitive_text'](error),502)
        if models and saved_provider is not None:
            same_endpoint = (
                not has_override
                or (
                    saved_provider.get('base_url') == provider.get('base_url')
                    and saved_provider.get('api_format', 'openai') == provider.get('api_format', 'openai')
                )
            )
            if same_endpoint:
                cleaned = list(dict.fromkeys(models))
                await self._update_model_fetch_status(
                    db,
                    lambda m: (m.__setitem__(saved_name, {'models': cleaned, 'ts': int(time.time())}) or True),
                )
        return {'models':models}

    async def test_provider_model(self, data):
        db = await self.db()
        providers = await db.get_providers()
        saved_name = str(data.get('name') or '')
        saved_provider = providers.get(saved_name)
        is_transient_conn = isinstance(data.get('connection'), dict)
        if is_transient_conn:
            name, base, key, conn_models, fmt = self.validate_provider(data['connection'], saved_provider)
            self.ns['register_runtime_secret'](key)
            provider = {'api_key': key, 'base_url': base, 'api_format': fmt, 'models': conn_models}
        else:
            name = saved_name
            provider = saved_provider
        if provider is None:
            raise WorkbenchError('提供商不存在', 404)
        model = str(data.get('model') or '').strip()
        if not model:
            candidates = provider.get('models') or []
            model = str(candidates[0]).strip() if candidates else ''
        if not model or len(model) >= 512:
            raise WorkbenchError('请先填写或选择一个要测试的模型名称')
        fmt = str(provider.get('api_format') or 'openai')
        selected_key = self.ns['get_next_api_key'](name, provider.get('api_key', ''))
        usage_sink = []
        started = time.monotonic()
        try:
            reply, error = await asyncio.wait_for(
                self.ns['ModelClient'].think_and_reply(
                    prov_name=name,
                    api_key=selected_key,
                    base_url=provider['base_url'],
                    model=model,
                    system_prompt='',
                    history=[{'role': 'user', 'content': 'Reply with OK.'}],
                    max_tokens=32,
                    api_format=fmt,
                    usage_sink=usage_sink,
                    conversation_context=False,
                ),
                timeout=30.0,
            )
        except asyncio.TimeoutError:
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            raise WorkbenchError(f'模型测试超时（{elapsed_ms} ms），请检查网络或接口地址。', 504) from None
        except Exception as exc:
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            detail = self.ns['redact_sensitive_text'](str(exc))[:600]
            raise WorkbenchError(f'模型测试失败（{elapsed_ms} ms）：{detail}', 502) from None
        finally:
            if is_transient_conn and name not in providers:
                portal_mgr = self.ns.get('PortalManager')
                if portal_mgr is not None:
                    portal_mgr.remove_portal(name)
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        if error:
            detail = self.ns['redact_sensitive_text'](str(error))[:600]
            raise WorkbenchError(f'模型测试失败（{elapsed_ms} ms）：{detail}', 502)
        usage = {}
        if usage_sink:
            raw_usage = usage_sink[-1]
            for field in ('input_tokens', 'output_tokens', 'cached_tokens', 'reasoning_tokens', 'total_tokens'):
                if raw_usage.get(field) is not None:
                    usage[field] = int(raw_usage[field])
        preview = ' '.join(str(reply or '').split())[:120]
        if saved_provider is not None:
            same_endpoint = (
                not is_transient_conn
                or (
                    saved_provider.get('base_url') == provider.get('base_url')
                    and saved_provider.get('api_format', 'openai') == provider.get('api_format', 'openai')
                )
            )
            if same_endpoint:
                def _mark_verified(status_map):
                    rec = status_map.get(saved_name)
                    if not isinstance(rec, dict):
                        return False
                    known = list(rec.get('models') or [])
                    if model in known:
                        return False
                    known.append(model)
                    status_map[saved_name] = {'models': known, 'ts': int(time.time())}
                    return True
                await self._update_model_fetch_status(db, _mark_verified)
        return {
            'ok': True,
            'provider': name,
            'model': model,
            'api_format': fmt,
            'elapsed_ms': elapsed_ms,
            'reply_preview': preview,
            'usage': usage,
            'has_usage': bool(usage),
        }

    async def select_model(self,data):
        target=data.get('target','chat'); name=str(data.get('provider') or ''); model=str(data.get('model') or '')
        if target not in ('chat','media'): raise WorkbenchError('无效模型用途')
        db=await self.db(); provider=(await db.get_providers()).get(name)
        if not provider or model not in provider['models']: raise WorkbenchError('模型或提供商不存在')
        await self.ns['UserDataManager'].reload_providers()
        await self.ns['save_model_target_selection'](target,name,model)
        if target=='chat': await self.ns['sync_chat_session_model'](model)
        return {'ok':True}

    async def export_providers(self,data):
        secret=data.get('include_secrets') is True
        if secret and data.get('confirm') is not True: raise WorkbenchError('导出密钥需要明确确认')
        db=await self.db(); providers=await db.get_providers()
        if not secret:
            for value in providers.values(): value.pop('api_key',None)
        return {'format':'xgent-workbench-providers','providers':providers,'contains_secrets':secret}

    async def import_providers(self,data):
        if data.get('confirm') is not True: raise WorkbenchError('导入配置需要确认')
        payload=data.get('config',{}); incoming=payload.get('providers') if isinstance(payload,dict) else None
        if not isinstance(incoming,dict) or not 1<=len(incoming)<=200: raise WorkbenchError('无效的提供商配置')
        db=await self.db(); old=await db.get_providers(); result={}
        for name,value in incoming.items():
            if not isinstance(value,dict): raise WorkbenchError('无效的提供商记录')
            n,base,key,models,fmt=self.validate_provider({**value,'name':name},old.get(name))
            self.ns['register_runtime_secret'](key)
            result[n]={'base_url':base,'api_key':key,'models':models,'api_format':fmt}
        await db.import_providers(result,replace=False); await self.refresh_providers(list(result))
        return {'ok':True,'count':len(result)}

    def _documents(self):
        return KnowledgeDocuments(self.ns)

    async def _refresh_skill_state(self):
        db = await self.db()
        snapshot = await read_knowledge_state(db)
        for key in ('disabled_skills','hidden_skills'):
            self.ns['UserDataManager'].set(key, snapshot[key])

    def _skill_record(self, record):
        return {**record, 'state': self.ns['get_skill_state'](record['path'])}

    async def skills(self, data):
        await self._refresh_skill_state()
        selected = str(data.get('path') or '')
        store = self._documents()
        if selected:
            return self._skill_record(await asyncio.to_thread(store.read, 'skills', selected))
        return {'items':[self._skill_record(item) for item in await asyncio.to_thread(store.list, 'skills')]}

    async def memories(self, data):
        store = self._documents()
        selected = str(data.get('path') or '')
        if selected:
            return await asyncio.to_thread(store.read, 'memories', selected)
        return {'items':await asyncio.to_thread(store.list, 'memories'), 'shared':True}

    async def document_action(self, data):
        db = await self.db()
        kind, action = data['kind'], data['action']
        store = self._documents()
        logical, revision = data.get('path'), data.get('revision')
        warning = None
        async with document_operation(db.db_path):
            if action == 'create':
                item = await asyncio.to_thread(store.create, kind)
                try:
                    if kind == 'skills':
                        await self.ns['save_skill_state'](item['path'], 'disabled')
                except Exception:
                    ticket = await asyncio.to_thread(store.stage_delete, kind, item['path'], item['revision'])
                    await asyncio.to_thread(store.finish_delete, ticket)
                    raise
            elif action == 'update':
                content = (compose_skill_text(data.get('summary'), data.get('body'))
                           if kind == 'skills' and data.get('mode') == 'sections' else data.get('content'))
                item = await asyncio.to_thread(store.write, kind, logical, revision, content)
            elif action == 'rename':
                _, old_file, _, new_logical = await asyncio.to_thread(store.rename_target, kind, logical, revision, data.get('name'))
                if new_logical == logical:
                    item = await asyncio.to_thread(store.read, kind, logical)
                else:
                    if kind == 'skills':
                        # Prime the destination state before exposing its filename.
                        await update_skill_references(db, logical, new_logical, keep_old=True)
                        await self._refresh_skill_state()
                    renamed = None
                    try:
                        renamed = await asyncio.to_thread(store.rename, kind, logical, revision, data.get('name'))
                        if kind == 'skills':
                            await update_skill_references(db, logical)
                        item = renamed
                    except Exception:
                        rolled_back = renamed is None
                        if renamed is not None:
                            try:
                                await asyncio.to_thread(store.rename, kind, renamed['path'], renamed['revision'], old_file.name)
                                rolled_back = True
                            except Exception:
                                pass  # Never overwrite an externally-created file to roll back.
                        if kind == 'skills' and rolled_back:
                            with contextlib.suppress(Exception):
                                await update_skill_references(db, new_logical)
                        raise
            elif action == 'delete':
                if data.get('confirm') is not True:
                    raise WorkbenchError('请确认删除这份文档。')
                ticket = await asyncio.to_thread(store.stage_delete, kind, logical, revision)
                try:
                    if kind == 'skills':
                        await update_skill_references(db, logical)
                except Exception:
                    await asyncio.to_thread(store.finish_delete, ticket, rollback=True)
                    raise
                try:
                    await asyncio.to_thread(store.finish_delete, ticket)
                except OSError:
                    warning = '文档已从列表移除，但临时文件清理失败；请检查文件权限。'
                item = None
            else:
                raise WorkbenchError('未知文档操作。')
            async with db._transaction() as conn:
                version = await bump_knowledge_revision(conn)
            await self._refresh_skill_state()
        notify = self.ns.get('_sync_knowledge_state')
        if notify is not None:
            await notify(db, force=True)
        return {'ok':True, 'item':self._skill_record(item) if item is not None and kind=='skills' else item,
                'knowledge_revision':version, 'warning':warning}

    async def skill_state(self,data):
        logical=str(data.get('path') or ''); state=data.get('state')
        if logical not in self.ns['list_skill_files']() or state not in ('enabled','disabled','hidden'):
            raise WorkbenchError('技能或状态无效')
        await self.ns['save_skill_state'](logical,state)
        return {'ok':True}

    async def usage(self, data):
        start, end = await self.usage_range(data)
        db = await self.db(); conn = await db._get_conn()
        pricing = await self.usage_pricing(start, end)
        models, prices, merge, clusters, auto = pricing
        selected = str(data.get('model') or '')
        conditions, params = ['ts>=?', 'ts<=?'], [start,end]
        if selected: conditions.append('model=?'); params.append(selected)
        zone = ZoneInfo(self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE)
        monthly = end-start > 366*86400
        await conn.create_function('wb_day', 1, lambda ts: datetime.fromtimestamp(ts,zone).strftime('%Y-%m' if monthly else '%Y-%m-%d'))
        sql = ('SELECT model,wb_day(ts) day,count(*) count,sum(input_tokens) input, '
               'sum(output_tokens) output,sum(cached_tokens) cached,sum(reasoning_tokens) reasoning, '
               'sum(total_tokens) total FROM token_usage_stats WHERE ' + ' AND '.join(conditions) + ' GROUP BY model,wb_day(ts)')
        cur = await conn.execute(sql, params)
        grouped = [dict(r) for r in await cur.fetchall()]; await cur.close()
        keys = ('count','input','output','cached','reasoning','total')
        grand = {k:0 for k in keys}
        per_model, days = {}, {}
        missing = set()
        for row in grouped:
            model = self.ns['_resolve_name'](row['model'],merge,clusters,auto)
            price = self.ns['_model_price'](model,prices) if model in prices or 'default' in prices else None
            pm = per_model.setdefault(model, {'model':model, **{k:0 for k in keys}, 'cost':0.0,'cache_saved':0.0,'price':price,'members':[]})
            if row['model'] not in pm['members']: pm['members'].append(row['model'])
            day = days.setdefault(row['day'], {'day':row['day'], **{k:0 for k in keys},'cost':0.0})
            for key in keys:
                value = int(row[key] or 0);pm[key]+=value;grand[key]+=value;day[key]+=value
            if price is None:
                missing.add(model);pm['cost']=pm['cache_saved']=day['cost']=None
            else:
                cost = self.ns['_compute_cost'](row,price)
                pm['cost'] += cost
                pm['cache_saved'] += int(row['cached'] or 0)/1e6*max(0,price['input']-price['cached'])
                if day['cost'] is not None: day['cost'] += cost
        grand['cost'] = None if missing else sum(m['cost'] for m in per_model.values())
        grand['known_cost'] = sum(m['cost'] or 0 for m in per_model.values())
        grand['cache_saved'] = None if missing else sum(m['cache_saved'] for m in per_model.values())
        grand['average_cost'] = None if grand['cost'] is None else grand['cost']/grand['count'] if grand['count'] else 0
        for model in per_model.values():
            model['share'] = model['total']/grand['total'] if grand['total'] else 0
            model['average_cost'] = None if model['cost'] is None else model['cost']/model['count'] if model['count'] else 0
        details = await self.usage_records({'start':start,'end':end,'model':selected}, pricing=pricing)
        records = [{**r,'input':r['input_tokens'],'output':r['output_tokens'],'cached':r['cached_tokens'],
                    'reasoning':r['reasoning_tokens'],'total':r['total_tokens']} for r in details['items']]
        return {'summary':grand,'models':models,'per_model':sorted(per_model.values(),key=lambda m:m['total'],reverse=True),
                'days':sorted(days.values(),key=lambda r:r['day']), 'bucket':'month' if monthly else 'day',
                'missing_prices':sorted(missing),'records':records,'records_limit':50,
                'next_records_cursor':details['next_cursor'],'start':start,'end':end,
                'auto_merge':auto, 'timezone':self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE}

    async def usage_pricing(self, start, end):
        db = await self.db(); conn = await db._get_conn()
        cur = await conn.execute('SELECT DISTINCT model FROM token_usage_stats WHERE ts>=? AND ts<=?', (start,end))
        models = sorted(row['model'] for row in await cur.fetchall()); await cur.close()
        for key in ('model_price_table','model_merge_map','stats_auto_merge'):
            self.ns['UserDataManager'].set(key, await db.get_config_fresh(key,self.ns['UserDataManager'].get(key)))
        prices = self.ns['_get_price_table'](); merge = self.ns['_get_merge_map']()
        auto = self.ns['UserDataManager'].get('stats_auto_merge',True)
        return models, prices, merge, self.ns['_build_clusters'](models) if auto else {}, auto

    async def settings(self, data):
        items = data.get('items')
        if items is not None:
            # 批量保存：一次 HTTP 往返写完全部字段，返回一次全量 settings。
            # 旧前端仍走单 key 路径，两种形态长期并存。
            if not isinstance(items, list) or not items or len(items) > 64 or any(not isinstance(item, dict) for item in items):
                raise WorkbenchError('批量设置格式不正确')
            result = None
            for item in items:
                result = await self.settings({'key': item.get('key'), 'value': item.get('value')})
            return result
        key, value = str(data.get('key') or ''), data.get('value')
        if key == 'model_price_table':
            if not isinstance(value, dict): raise WorkbenchError('价格表必须是对象')
            for price in value.values():
                if not isinstance(price, dict): raise WorkbenchError('无效价格记录')
                for field in ('input', 'output', 'cached'):
                    number = float(price.get(field, 0))
                    if not math.isfinite(number) or number < 0: raise WorkbenchError('价格必须是非负有限数值')
        if key == 'model_merge_map' and (not isinstance(value, dict) or any(not isinstance(v, list) or not all(isinstance(x,str) for x in v) for v in value.values())):
            raise WorkbenchError('模型合并规则格式不正确')
        if key in {'global_depth','stream_timeout','agent_command_timeout','agent_max_iterations','auto_retry_max_attempts','idle_message_interval','smart_match_threshold'}:
            number = float(value)
            if not math.isfinite(number) or number < 0 or int(number) != number:
                raise WorkbenchError('请输入非负整数')
        return await self.ns['_web_write_setting'](key, value)

    async def blacklist(self, data):
        manager=self.ns['AgentCommandBlacklist']
        patterns=manager.get_patterns()
        revision=hashlib.sha256(json.dumps(patterns,ensure_ascii=False).encode()).hexdigest()
        return {'patterns':patterns,'recommended':list(manager.RECOMMENDED_PATTERNS),'revision':revision}

    async def save_blacklist(self, data):
        patterns=data.get('patterns')
        if not isinstance(patterns,list) or len(patterns)>1000 or any(not isinstance(p,str) or len(p)>1000 or '\n' in p or '\r' in p for p in patterns):
            raise WorkbenchError('每行填写一条规则，最多 1000 条，每条不超过 1000 字符')
        async with self._settings_lock:
            current=await self.blacklist({})
            if data.get('revision')!=current['revision']:raise WorkbenchError('黑名单已在其他位置修改，请重新读取后保存',409)
            cleaned=self.ns['AgentCommandBlacklist'].parse('\n'.join(patterns))
            if not cleaned and current['patterns'] and data.get('confirm_clear') is not True:raise WorkbenchError('清空黑名单需要确认')
            await asyncio.to_thread(self.ns['AgentCommandBlacklist'].save,cleaned)
            return {'ok':True,**await self.blacklist({})}

    async def read_settings(self, data):
        db = await self.db()
        return {key: await db.get_config_fresh(key, default) for key, default in
                [('web_enabled', False), ('terminal_enabled', False), ('web_port', self.ns['DEFAULT_WEB_PORT']), ('web_public_url', '')]}

    async def web_settings(self, data):
        if data.get('confirm') is not True: raise WorkbenchError('修改 Web 服务设置需要确认')
        current = await self.read_settings({})
        values = {key: data.get(key, value) for key, value in current.items()}
        for key in ('web_enabled', 'terminal_enabled'):
            if not isinstance(values[key], bool): raise WorkbenchError('开关必须是布尔值')
        values['web_port'] = self.ns['parse_web_port'](str(values['web_port']))
        values['web_public_url'] = self.ns['normalize_web_public_url'](values['web_public_url'])
        if values['web_public_url']:
            url = urlsplit(values['web_public_url'])
            if not url.hostname or url.username or url.password: raise WorkbenchError('请输入有效的 HTTPS 公开地址')
        db = await self.db()
        async with db._transaction() as conn:
            for key, value in values.items():
                await conn.execute('INSERT INTO config(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key,json.dumps(value)))
        for key,value in values.items(): self.ns['UserDataManager'].set(key,value)
        async def apply():
            await asyncio.sleep(.5)
            await self.ns['apply_web_config_change']()
        self.background(apply())
        return {'ok': True, 'settings': values, 'reconnect': current['web_port'] != values['web_port'] or not values['web_enabled']}

    async def artifact_cover(self, data):
        from .artifact_covers import cover
        if data.get('kind') == 'outputs':
            root = Path(self.ns['COMMAND_OUTPUT_DIR']).resolve()
            relative = Path(str(data.get('id') or ''))
            if relative.is_absolute() or '..' in relative.parts or not relative.parts:
                raise WorkbenchError('无效输出标识', 404)
            original = root / relative
            path = original.resolve()
            if (path == root or not path.is_relative_to(root) or path.suffix != '.txt'
                    or any(part.is_symlink() for part in (original, *original.parents) if part != root and part.is_relative_to(root))):
                raise WorkbenchError('无效输出标识', 404)
            return await asyncio.to_thread(cover, path, 'output', 'text/plain')
        item = await self._artifact_item(data)
        return await asyncio.to_thread(cover, item['path'], item['kind'], item.get('mime_type', ''))

    async def _artifact_item(self, data):
        match = re.fullmatch(r'(\d+):(\d+)', str(data.get('id') or ''))
        if not match: raise WorkbenchError('无效附件标识')
        db = await self.db()
        record = await db.get_display_message(int(match[1]))
        if not record: raise WorkbenchError('附件记录已不存在', 404)
        message = await asyncio.to_thread(build_history_message, record, self.ns['ArtifactManager'].ROOT_DIR,
                                          str(Path(self.ns['AgentExecutor'].WORK_DIR) / 'workspace'))
        items = message.get('media', [])
        index = int(match[2])
        if index >= len(items) or items[index].get('error'): raise WorkbenchError('附件不存在或不可读取',404)
        return items[index]

    async def artifact_preview(self, data):
        item = await self._artifact_item(data)
        path = Path(item['path'])
        mime = item.get('mime_type','')
        text_types = {'.txt','.md','.json','.csv','.tsv','.log','.py','.js','.ts','.css','.html','.xml','.yaml','.yml','.toml','.ini','.sh','.sql','.svg'}
        if not mime.startswith('text/') and path.suffix.lower() not in text_types:
            raise WorkbenchError('此文件类型请下载或使用媒体预览', 415)
        offset = int(data.get('offset') or 0)
        if offset < 0: raise WorkbenchError('无效分页位置')
        def read():
            import codecs
            import os
            import stat
            fd = os.open(path, os.O_RDONLY | getattr(os,'O_NONBLOCK',0) | getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_BINARY',0))
            with os.fdopen(fd,'rb') as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or offset > info.st_size: raise WorkbenchError('文件已变化，请重新打开')
                handle.seek(offset)
                raw = handle.read(65536)
                eof = offset + len(raw) >= info.st_size
                if b'\x00' in raw: raise WorkbenchError('检测到二进制内容，请下载查看',415)
                decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
                text = decoder.decode(raw, final=eof)
                return {'text':text, 'offset':offset,'next_offset':offset+len(raw)-len(decoder.getstate()[0]),
                        'eof':eof,'size':info.st_size,'filename':item['filename'],'encoding':'UTF-8'}
        try: return await asyncio.to_thread(read)
        except OSError: raise WorkbenchError('附件不存在或不可读取',404) from None

    async def usage_records(self, data, *, pricing=None):
        start, end = await self.usage_range(data)
        db = await self.db(); conn = await db._get_conn()
        conditions = ['ts>=?', 'ts<=?']; params = [start,end]
        if data.get('model'): conditions.append('model=?'); params.append(str(data['model']))
        if data.get('before'):
            try:
                cursor = json.loads(data['before'])
                if (not isinstance(cursor,list) or len(cursor)!=2 or type(cursor[1]) is not int
                        or not math.isfinite(float(cursor[0]))): raise ValueError()
            except (ValueError,TypeError,OverflowError): raise WorkbenchError('无效用量游标') from None
            conditions.append('(ts,id)<(?,?)'); params.extend(cursor)
        cur = await conn.execute('SELECT * FROM token_usage_stats WHERE '+ ' AND '.join(conditions) + ' ORDER BY ts DESC,id DESC LIMIT 51', params)
        rows = [dict(r) for r in await cur.fetchall()]; await cur.close()
        _, prices, merge, clusters, auto = pricing or await self.usage_pricing(start,end)
        for row in rows:
            model = self.ns['_resolve_name'](row['model'],merge,clusters,auto)
            row['display_model'] = model
            rec = {'input':row['input_tokens'],'output':row['output_tokens'],'cached':row['cached_tokens']}
            row['cost'] = self.ns['_compute_cost'](rec,self.ns['_model_price'](model,prices)) if model in prices or 'default' in prices else None
        return {'items':rows[:50], 'next_cursor':json.dumps([rows[49]['ts'],rows[49]['id']]) if len(rows)>50 else None}

    async def export_usage_csv(self, data):
        import csv
        import io
        from .conversation_export import ConversationDownload

        start, end = await self.usage_range(data)
        zone = ZoneInfo(self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE)
        db = await self.db()
        conn = await db._get_conn()
        conditions = ['ts>=?', 'ts<=?']
        params = [start, end]
        if data.get('model'):
            conditions.append('model=?')
            params.append(str(data['model']))
        cur = await conn.execute(
            'SELECT * FROM token_usage_stats WHERE ' + ' AND '.join(conditions) + ' ORDER BY ts DESC, id DESC LIMIT 100000',
            params,
        )
        rows = [dict(r) for r in await cur.fetchall()]
        await cur.close()
        _, prices, merge, clusters, auto = await self.usage_pricing(start, end)

        buf = io.StringIO(newline='')
        writer = csv.writer(buf)
        writer.writerow(['时间', '原始模型', '合并模型', '输入Token', '输出Token', '缓存Token', '思考Token', '总计Token', '预估费用(USD)'])
        totals = {'input': 0, 'output': 0, 'cached': 0, 'reasoning': 0, 'total': 0}
        total_cost = 0.0
        any_missing_price = False
        for row in rows:
            ts_text = datetime.fromtimestamp(float(row['ts']), tz=zone).strftime('%Y-%m-%d %H:%M:%S')
            raw_model = str(row.get('model') or '')
            display_model = self.ns['_resolve_name'](raw_model, merge, clusters, auto)
            inp = int(row.get('input_tokens') or 0)
            out = int(row.get('output_tokens') or 0)
            cached = int(row.get('cached_tokens') or 0)
            reasoning = int(row.get('reasoning_tokens') or 0)
            tot = int(row.get('total_tokens') or 0)
            totals['input'] += inp
            totals['output'] += out
            totals['cached'] += cached
            totals['reasoning'] += reasoning
            totals['total'] += tot
            rec = {'input': inp, 'output': out, 'cached': cached}
            if display_model in prices or 'default' in prices:
                cost = float(self.ns['_compute_cost'](rec, self.ns['_model_price'](display_model, prices)))
                total_cost += cost
                cost_str = f'{cost:.6f}'
            else:
                any_missing_price = True
                cost_str = ''
            writer.writerow([ts_text, raw_model, display_model, inp, out, cached, reasoning, tot, cost_str])
        writer.writerow([
            f'合计（{len(rows)} 次调用）', '', '',
            totals['input'], totals['output'], totals['cached'], totals['reasoning'], totals['total'],
            '' if any_missing_price else f'{total_cost:.6f}',
        ])
        start_tag = datetime.fromtimestamp(start, tz=zone).strftime('%Y%m%d')
        end_tag = datetime.fromtimestamp(end, tz=zone).strftime('%Y%m%d')
        filename = f'xgent-usage-{start_tag}_{end_tag}.csv'
        return ConversationDownload(
            filename=filename,
            mime_type='text/csv; charset=utf-8',
            content=b'\xef\xbb\xbf' + buf.getvalue().encode('utf-8'),
        )

    async def usage_range(self, data):
        zone = ZoneInfo(self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE)
        now = time.time(); period = str(data.get('range') or '')
        try:
            if period == 'all':
                db = await self.db(); conn = await db._get_conn()
                cur = await conn.execute('SELECT MIN(ts),MAX(ts) FROM token_usage_stats')
                first,last = await cur.fetchone(); await cur.close()
                return float(first if first is not None else now), max(now,float(last or now))
            if period == 'today':
                now_dt = datetime.fromtimestamp(now, tz=zone)
                start_day = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
                return start_day.timestamp(), now
            if period in ('7','30','90'):
                return now-int(period)*86400,now
            if period == 'custom':
                start_day = datetime.strptime(str(data.get('start_date') or ''),'%Y-%m-%d').replace(tzinfo=zone)
                end_day = datetime.strptime(str(data.get('end_date') or ''),'%Y-%m-%d').replace(tzinfo=zone)
                start,end = start_day.timestamp(),(end_day+timedelta(days=1)).timestamp()-0.000001
            elif period:
                raise ValueError()
            else:
                end = float(data['end']) if data.get('end') not in (None,'') else now
                start = float(data['start']) if data.get('start') not in (None,'') else end-7*86400
            if not all(math.isfinite(x) for x in (start,end)) or start<0 or start>end:
                raise ValueError()
        except (ValueError,TypeError,OverflowError):
            raise WorkbenchError('请选择有效的起止日期，开始日期不能晚于结束日期') from None
        return start,end

    async def password(self,data):
        if data.get('confirm') is not True: raise WorkbenchError('修改密码会撤销已有登录，需要确认')
        await self.ns['persist_web_password'](data.get('password',''))
        async def apply():
            await asyncio.sleep(.5); await self.ns['apply_web_config_change']()
        self.background(apply()); return {'ok':True,'requires_login':True}

    async def clear_memory(self, data):
        if data.get('confirm') not in {'清空当前会话', '重置上下文'}:
            raise WorkbenchError('请输入“重置上下文”确认；历史保留，其他会话不受影响。')
        result = await self.ns['clear_current_conversation']()
        outbox = self.ns['get_web_outbox']()
        if outbox is not None:
            outbox.put(stamp_frame({'type': 'context_reset'}))
        return {'ok': True, 'result': result}

    async def artifacts(self, data):
        kind = str(data.get('kind') or 'files')
        if kind not in {'files','outputs'}: raise WorkbenchError('文件来源无效')
        query = str(data.get('q') or '').strip().lower()[:200]
        source = str(data.get('source_conversation_id') or current_scope().conversation_id)
        sort = str(data.get('sort') or 'newest')
        if sort not in {'newest','oldest','name','size'}: raise WorkbenchError('排序方式无效')
        try: offset = max(0,int(data.get('offset') or 0))
        except (TypeError,ValueError,OverflowError): raise WorkbenchError('分页位置无效') from None
        zone = ZoneInfo(self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE)
        try:
            start = datetime.fromisoformat(str(data['start_date'])).replace(tzinfo=zone).timestamp() if data.get('start_date') else None
            end = (datetime.fromisoformat(str(data['end_date'])).replace(tzinfo=zone)+timedelta(days=1)).timestamp() if data.get('end_date') else None
            if start is not None and end is not None and start>=end: raise ValueError()
        except (ValueError,TypeError): raise WorkbenchError('时间范围无效') from None
        db=await self.db();conn=await db._get_conn();owner_map=await resource_owners(conn)
        if source=='current':source=current_scope().conversation_id
        if source!='all' and source not in owner_map:raise WorkbenchError('来源对话不存在',404)
        items=[]
        if kind=='outputs':
            root=Path(self.ns['COMMAND_OUTPUT_DIR']).resolve()
            references=await output_sources(conn,root,owner_map)
            after=str(data.get('after') or '')
            def scan():
                found=[]
                if not root.exists():return found
                for directory in root.iterdir():
                    if directory.is_symlink() or not directory.is_dir():continue
                    for file in directory.iterdir():
                        key=file.relative_to(root).as_posix()
                        if file.suffix!='.txt' or file.is_symlink() or not file.is_file() or after and key>=after:continue
                        try:
                            stat=file.stat()
                            found.append({'id':key,'filename':file.name,'path':str(file),'kind':'output','size':stat.st_size,'timestamp':stat.st_mtime,**references.get(key,{})})
                        except OSError:continue
                return found
            items=await asyncio.to_thread(scan)
            # Legacy output listing without an explicit source was global; keep that API contract.
            if not data.get('source_conversation_id'):source='all'
        else:
            try:before=int(data.get('before') or 2**63-1)
            except (TypeError,ValueError,OverflowError):raise WorkbenchError('文件分页位置无效') from None
            clauses=["m.id<?","m.withdrawn=0","s.deleting=0","(m.metadata LIKE '%attachments%' OR m.metadata LIKE '%server_uploads%' OR m.metadata LIKE '%display_media%' OR m.msg_type IN ('user_file','user_photo','media_reply'))"]
            params=[before]
            if source!='all':clauses.append('m.session_id=?');params.append(source)
            if start is not None:clauses.append('m.timestamp>=?');params.append(start)
            if end is not None:clauses.append('m.timestamp<?');params.append(end)
            cursor=await conn.execute('SELECT m.* FROM global_messages m JOIN chat_sessions s ON s.id=m.session_id WHERE '+' AND '.join(clauses)+' ORDER BY m.id DESC',params)
            try:
                async for record in cursor:
                    row=dict(record)
                    message=await asyncio.to_thread(build_history_message,row,self.ns['ArtifactManager'].ROOT_DIR,str(Path(self.ns['AgentExecutor'].WORK_DIR)/'workspace'))
                    provenance=source_info(owner_map[row['session_id']],'history:'+str(row['id']))
                    for index,item in enumerate(message.get('media',[])):
                        items.append({**item,'id':f"{row['id']}:{index}",'source_id':row['id'],'timestamp':row['timestamp'],'source':provenance})
                    if message.get('media_error') and not message.get('media'):
                        items.append({'id':str(row['id']),'filename':'附件记录','kind':'file','error':message['media_error'],'source_id':row['id'],'timestamp':row['timestamp'],'source':provenance})
            finally:await cursor.close()
        filtered=[]
        for item in items:
            if source!='all' and (item.get('source') or {}).get('conversation_id')!=source:continue
            if query and query not in ' '.join(str(item.get(key) or '') for key in ('filename','command','task_name')).lower():continue
            if data.get('media_type') and item.get('kind')!=data['media_type']:continue
            available='missing' if item.get('error') else 'available'
            if data.get('availability') and data['availability']!=available:continue
            if data.get('execution_status') and item.get('status')!=data['execution_status']:continue
            at=item.get('timestamp') or 0
            if start is not None and at<start or end is not None and at>=end:continue
            item['availability']=available
            filtered.append(item)
        keys={'newest':lambda x:(-(x.get('timestamp') or 0),str(x['id'])),'oldest':lambda x:(x.get('timestamp') or 0,str(x['id'])),'name':lambda x:(str(x.get('filename') or '').casefold(),str(x['id'])),'size':lambda x:(-(x.get('size') or 0),str(x['id']))}
        filtered.sort(key=keys[sort]);total=len(filtered);offset=min(offset,max(0,(total-1)//50*50))
        selected=filtered[offset:offset+50]
        legacy_cursor=(selected[-1]['id'] if kind=='outputs' else selected[-1].get('source_id')) if selected and offset+50<total else None
        return {'items':selected,'sources':list(owner_map.values()),'source_conversation_id':source,'total':total,'offset':offset,
                'next_offset':offset+50 if offset+50<total else None,'next_cursor':legacy_cursor}


    async def conversations(self, data):
        db = await self.db()
        return {**await get_conversations().state(), 'items': await db.get_all_sessions(),
                'groups': await db.get_conversation_groups(),
                'telegram_configured': bool(self.ns['BotConfig'].TOKEN)}

    async def conversation_action(self, data):
        if data['action'] != 'create' and not data.get('id'):
            raise WorkbenchError('缺少目标会话。', 409)
        action = data['action']
        result = {}
        if action == 'create_child':
            db = await self.db()
            result = await db.create_child_conversation(str(data['id']), data.get('name'),
                generation=data.get('generation'), request_id=data.get('request_id'))
            child=await db.get_session(result['conversation_id'])
            if not child['archived']:
                await get_conversations().manage('switch', result['conversation_id'])
        elif action in {'reset_context','delete'}:
            if data.get('confirm') is not True:
                raise WorkbenchError('请确认目标会话后再操作。')
            if action == 'delete':
                result = await self.ns['delete_conversation'](str(data['id']))
            else:
                await self.ns['reset_conversation_context'](str(data['id']))
        else:
            changed = await get_conversations().manage(action, data.get('id'), data.get('name'))
            result.update({key:changed[key] for key in ('conversation_id','archived_conversation_ids','restored_conversation_ids') if key in changed})
        await get_conversations().poll_once()
        return {**await self.conversations({}), **result}

    async def conversation_delete_info(self, data):
        db = await self.db()
        return await db.conversation_delete_info(str(data.get('id') or ''))

    async def search_conversations(self, data):
        query = str(data.get('q') or '').strip()[:200]
        db = await self.db(); conn = await db._get_conn()
        # Search is a management read, never a cross-conversation model context.
        sql = """SELECT s.id,s.name,s.archived,s.last_active,
            (SELECT substr(m.content, max(1,instr(lower(m.content),lower(?))-40),180)
             FROM global_messages m WHERE m.session_id=s.id AND m.withdrawn=0 AND ?<>''
             AND m.msg_type IN ('user_text','ai_reply','user_file','user_photo','media_reply')
             AND instr(lower(m.content),lower(?))>0 ORDER BY m.timestamp DESC,m.id DESC LIMIT 1) snippet
            FROM chat_sessions s WHERE s.deleting=0 AND (?='' OR instr(lower(s.name),lower(?))>0 OR EXISTS
              (SELECT 1 FROM global_messages m WHERE m.session_id=s.id AND m.withdrawn=0
               AND m.msg_type IN ('user_text','ai_reply','user_file','user_photo','media_reply')
               AND instr(lower(m.content),lower(?))>0))
            ORDER BY s.last_active DESC,s.id LIMIT 30"""
        cursor = await conn.execute(sql, (query,)*6)
        items = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        for item in items:
            item['snippet'] = ' '.join((item['snippet'] or '').split())
        return {'items':items}

    def _mcp_manager(self):
        from .mcp_manager import get_mcp_manager
        mgr = get_mcp_manager()
        mgr.configure_hooks(
            db_provider=self.ns['BotMemoryDB'].get_instance,
            secret_registrar=self.ns.get('register_runtime_secret'),
            error_redactor=self.ns.get('redact_sensitive_text'),
        )
        return mgr

    async def mcp_servers(self, data):
        from .mcp_config import TRANSPORTS, TRANSPORT_LABELS
        mgr = self._mcp_manager()
        result = await mgr.list_status(db=await self.db())
        return {**result, 'transports': list(TRANSPORTS), 'transport_labels': dict(TRANSPORT_LABELS)}

    async def save_mcp_server(self, data):
        from .mcp_config import McpConfigError
        mgr = self._mcp_manager()
        try:
            res = await mgr.save_server(data, db=await self.db())
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 400) from None
        await self.ns['GlobalRecorder'].record_system_op(
            '保存 MCP 服务器配置',
            {'name': res['server']['name'], 'transport': res['server']['transport'], 'enabled': res['server']['enabled']},
        )
        return res

    async def delete_mcp_server(self, data):
        from .mcp_config import McpConfigError
        if data.get('confirm') is not True:
            raise WorkbenchError('请先确认删除操作。', 400)
        name = str(data.get('name') or '').strip()
        mgr = self._mcp_manager()
        try:
            res = await mgr.delete_server(name, db=await self.db())
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 404) from None
        await self.ns['GlobalRecorder'].record_system_op('删除 MCP 服务器', {'name': name})
        return res

    async def toggle_mcp(self, data):
        from .mcp_config import McpConfigError
        name = str(data.get('name') or '').strip()
        if not name:
            raise WorkbenchError('缺少 MCP 服务器名称。', 400)
        enabled = data.get('enabled')
        if type(enabled) is not bool:
            raise WorkbenchError('enabled 必须是布尔值。', 400)
        tool = str(data.get('tool') or '').strip()
        all_tools = bool(data.get('all_tools', False))
        mgr = self._mcp_manager()
        try:
            if all_tools:
                res = await mgr.set_all_tools_enabled(name, enabled, db=await self.db())
                await self.ns['GlobalRecorder'].record_system_op(
                    '批量切换 MCP 工具开关', {'name': name, 'enabled': enabled}
                )
            elif tool:
                res = await mgr.set_tool_enabled(name, tool, enabled, db=await self.db())
                await self.ns['GlobalRecorder'].record_system_op(
                    '切换 MCP 工具开关', {'name': name, 'tool': tool, 'enabled': enabled}
                )
            else:
                res = await mgr.set_server_enabled(name, enabled, db=await self.db())
                await self.ns['GlobalRecorder'].record_system_op(
                    '切换 MCP 服务器开关', {'name': name, 'enabled': enabled}
                )
            return res
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 400) from None

    async def test_mcp_server(self, data):
        from .mcp_client import McpError
        from .mcp_config import McpConfigError
        mgr = self._mcp_manager()
        try:
            return await mgr.test_connection(data, db=await self.db())
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 400) from None
        except McpError as exc:
            raise WorkbenchError(str(exc), 400) from None

    async def call_mcp_tool(self, data):
        from .mcp_client import McpError
        from .mcp_config import McpConfigError
        server_name = str(data.get('name') or '').strip()
        tool_name = str(data.get('tool') or '').strip()
        arguments = data.get('arguments')
        if not server_name or not tool_name:
            raise WorkbenchError('缺少 MCP 服务器名称或工具名称。', 400)
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise WorkbenchError('工具参数必须是 JSON 对象。', 400)
        mgr = self._mcp_manager()
        try:
            res = await mgr.call_tool(server_name, tool_name, arguments, db=await self.db())
        except (McpConfigError, McpError) as exc:
            raise WorkbenchError(self.ns['redact_sensitive_text'](str(exc)), 400) from None
        raw_result = res.get('result')
        is_error = bool(raw_result.get('isError')) if isinstance(raw_result, dict) else False
        redacted_text = self.ns['redact_sensitive_text'](
            json.dumps(raw_result, ensure_ascii=False, indent=2)
            if not isinstance(raw_result, str) else raw_result
        )
        # Also extract human-readable text blocks if standard MCP content array
        text_parts = []
        if isinstance(raw_result, dict) and isinstance(raw_result.get('content'), list):
            for part in raw_result['content']:
                if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str):
                    text_parts.append(self.ns['redact_sensitive_text'](part['text']))
        return {
            'ok': True,
            'server': res.get('server', server_name),
            'tool': res.get('tool', tool_name),
            'elapsed_seconds': res.get('elapsed_seconds', 0),
            'is_error': is_error,
            'text': '\n\n'.join(text_parts) if text_parts else '',
            'raw_json': redacted_text[:100000],
        }

    async def system_logs(self, data):
        source = str(data.get('source') or 'server').strip().lower()
        if source not in {'server', 'trace_errors'}:
            raise WorkbenchError('不支持的日志来源（仅支持 server / trace_errors）', 400)
        level = str(data.get('level') or 'all').strip().lower()
        if level not in {'all', 'warning', 'error'}:
            raise WorkbenchError('不支持的日志级别筛选', 400)
        keyword = str(data.get('q') or '').strip()[:200].lower()
        try:
            limit = max(20, min(1000, int(data.get('lines') or 200)))
        except (TypeError, ValueError):
            limit = 200

        if source == 'server':
            log_path = Path(self.ns['DATA_PATHS'].logs) / 'xgent_server.log'
        else:
            log_path = Path(self.ns.get('FULL_TRACE_LOG_FILE') or (Path(self.ns['DATA_PATHS'].logs) / 'xgent_full_trace.log'))

        display_path = self.ns['to_display_path'](str(log_path)) if 'to_display_path' in self.ns else str(log_path)
        if not log_path.is_file():
            return {
                'ok': True, 'source': source, 'path': display_path, 'file_size': 0,
                'total_scanned': 0, 'matched': 0, 'lines': [], 'truncated': False,
            }

        max_tail_bytes = 512 * 1024
        redact = self.ns['redact_sensitive_text']

        def _read_tail():
            size = log_path.stat().st_size
            truncated = size > max_tail_bytes
            with log_path.open('rb') as fh:
                if truncated:
                    fh.seek(size - max_tail_bytes)
                raw = fh.read()
            text = raw.decode('utf-8', errors='replace')
            all_lines = text.splitlines()
            if truncated and all_lines:
                all_lines = all_lines[1:]
            return size, truncated, all_lines

        file_size, truncated, raw_lines = await asyncio.to_thread(_read_tail)
        matched_lines = []
        if source == 'server':
            for line in raw_lines:
                if level == 'error' and ' - ERROR - ' not in line and ' - CRITICAL - ' not in line:
                    continue
                if level == 'warning' and ' - WARNING - ' not in line and ' - ERROR - ' not in line and ' - CRITICAL - ' not in line:
                    continue
                safe = redact(line)
                if keyword and keyword not in safe.lower():
                    continue
                matched_lines.append(safe)
        else:
            for line in raw_lines:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                ev = str(entry.get('event') or '')
                has_err = 'error' in ev.lower() or bool(entry.get('error'))
                if not has_err:
                    continue
                ts = str(entry.get('ts') or entry.get('timestamp') or '')
                prov = str(entry.get('provider') or entry.get('provider_format') or '')
                model = str(entry.get('model') or '')
                code = entry.get('status_code')
                err_text = str(entry.get('error') or '')[:800]
                prefix = ' · '.join(bit for bit in (ts, ev, f'{prov}/{model}'.strip('/'), f'HTTP {code}' if code else '') if bit)
                formatted = redact(f'{prefix} | {err_text}' if prefix else err_text)
                if keyword and keyword not in formatted.lower():
                    continue
                matched_lines.append(formatted)

        sliced = matched_lines[-limit:]
        return {
            'ok': True,
            'source': source,
            'path': display_path,
            'file_size': file_size,
            'total_scanned': len(raw_lines),
            'matched': len(matched_lines),
            'lines': sliced,
            'truncated': truncated or len(matched_lines) > limit,
        }

    async def refresh_mcp(self, data):
        from .mcp_config import McpConfigError
        mgr = self._mcp_manager()
        name = str(data.get('name') or '').strip()
        try:
            if name:
                return await mgr.refresh_server(name, db=await self.db())
            return await mgr.refresh_all(db=await self.db())
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 400) from None

    async def import_mcp_servers(self, data):
        from .mcp_config import McpConfigError
        if data.get('confirm') is not True:
            raise WorkbenchError('请先确认导入操作。', 400)
        mode = str(data.get('mode') or 'merge').strip()
        mgr = self._mcp_manager()
        try:
            res = await mgr.import_servers(data.get('config'), mode=mode, db=await self.db())
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 400) from None
        await self.ns['GlobalRecorder'].record_system_op(
            '导入 MCP 服务器配置',
            {'mode': mode, 'count': res['count'], 'added': res['added'], 'overwritten': res['overwritten'], 'removed': res['removed']},
        )
        return res

    async def export_mcp_servers(self, data):
        include_secrets = bool(data.get('include_secrets', False))
        if include_secrets and data.get('confirm') is not True:
            raise WorkbenchError('导出含密钥的 MCP 配置前请先确认。', 400)
        mgr = self._mcp_manager()
        exported = await mgr.export_servers(include_secrets=include_secrets, db=await self.db())
        await self.ns['GlobalRecorder'].record_system_op(
            '导出 MCP 服务器配置',
            {'count': len(exported['mcpServers']), 'include_secrets': include_secrets},
        )
        return exported

    # --- 提示词文件管理 ---
    _PROMPT_ORDER = (
        'assistant_prompt',
        'global_prompt_addon',
        'agent_toolcall_addon',
        'agent_prompt_addon',
        'agent_disabled_addon',
        'compression_prompt',
        'idle_message_prompt',
        'unauthorized_reply_messages',
    )
    _PROMPT_META = {
        'assistant_prompt': ('core', '对话基础身份与核心规则，每次请求最先注入。'),
        'global_prompt_addon': ('core', '紧接在助手提示词之后，约束多端呈现、页面代码块与上下文事实原则。'),
        'agent_toolcall_addon': ('core', 'Agent 开启且工具调用方式为 Tool call 时注入的执行与授权规范。'),
        'agent_prompt_addon': ('core', 'Agent 开启且工具调用方式为正则围栏时注入的旧协议规则。'),
        'agent_disabled_addon': ('core', 'Agent 关闭时注入的能力边界说明。'),
        'compression_prompt': ('core', '执行 /compress 上下文压缩时发给模型的归档摘要指令。'),
        'idle_message_prompt': ('extras', '长时间无交互时生成空闲提醒所用的模板。'),
        'unauthorized_reply_messages': ('extras', '拦截未授权 Telegram 访问时随机返回的语录（使用独立一行 --- 分隔）。'),
    }
    _REQUIRED_PROMPTS = {'agent_toolcall_addon', 'compression_prompt'}
    _RUNTIME_SYNCED_PROMPTS = {'assistant_prompt', 'global_prompt_addon'}

    def _prompt_default(self, key: str):
        if key == 'global_prompt_addon':
            from .prompt_defaults import DEFAULT_GLOBAL_PROMPT
            return DEFAULT_GLOBAL_PROMPT
        if key == 'agent_toolcall_addon':
            from .prompt_defaults import DEFAULT_TOOLCALL_PROMPT
            return DEFAULT_TOOLCALL_PROMPT
        if key == 'compression_prompt':
            from .compression import DEFAULT_COMPRESSION_PROMPT
            return DEFAULT_COMPRESSION_PROMPT + '\n'
        return None

    def _prompt_item(self, key: str) -> dict:
        manager = self.ns['PromptFileManager']
        if key in self._RUNTIME_SYNCED_PROMPTS:
            content = str(self.ns['get_runtime_prompt'](key) or '')
        else:
            content = str(manager.get(key) or '')
        group, desc = self._PROMPT_META.get(key, ('extras', ''))
        default_content = self._prompt_default(key)
        has_default = default_content is not None
        is_default = (
            content.replace('\r\n', '\n') == default_content.replace('\r\n', '\n')
            if has_default else None
        )
        filename = str(manager.FILES.get(key, '')).replace('\\', '/')
        return {
            'key': key,
            'label': manager.get_label(key),
            'filename': filename,
            'path': manager.get_path(key),
            'group': group,
            'description': desc,
            'content': content,
            'chars': len(content),
            'lines': content.count('\n') + (1 if content else 0),
            'required': key in self._REQUIRED_PROMPTS,
            'has_default': has_default,
            'is_default': is_default,
            'revision': hashlib.sha256(content.encode('utf-8')).hexdigest(),
        }

    def _prompts_preview(self) -> dict:
        builder = self.ns.get('build_conversation_system_prompt')
        udm = self.ns['UserDataManager']
        agent_on = ''
        agent_on_error = ''
        agent_off = ''
        agent_off_error = ''
        if callable(builder):
            try:
                agent_on = str(builder(True) or '')
            except Exception as exc:
                agent_on_error = str(exc)
            try:
                agent_off = str(builder(False) or '')
            except Exception as exc:
                agent_off_error = str(exc)
        return {
            'agent_on': agent_on,
            'agent_on_error': agent_on_error,
            'agent_off': agent_off,
            'agent_off_error': agent_off_error,
            'current_agent_mode': bool(udm.get('agent_mode', False)),
            'current_call_mode': str(udm.get('agent_call_mode', 'fence') or 'fence'),
        }

    async def prompts(self, data):
        manager = self.ns['PromptFileManager']
        ordered = [k for k in self._PROMPT_ORDER if k in manager.FILES]
        for key in manager.FILES:
            if key not in ordered:
                ordered.append(key)
        items = [self._prompt_item(key) for key in ordered]
        return {'items': items, 'preview': self._prompts_preview()}

    async def _write_prompt_content(self, key: str, content: str):
        if key in self._RUNTIME_SYNCED_PROMPTS:
            await self.ns['save_runtime_prompt'](key, content)
        else:
            await asyncio.to_thread(self.ns['PromptFileManager'].set, key, content)

    async def save_prompt(self, data):
        manager = self.ns['PromptFileManager']
        key = str(data.get('key') or '').strip()
        if key not in manager.FILES:
            raise WorkbenchError('未知提示词项', 404)
        content = data.get('content')
        if not isinstance(content, str):
            raise WorkbenchError('提示词内容必须是文本', 400)
        if len(content) > 200_000:
            raise WorkbenchError('提示词内容过长（最多 200,000 字符）', 400)
        if key in self._REQUIRED_PROMPTS and not content.strip():
            raise WorkbenchError(f'{manager.get_label(key)}不能为空；如需还原请使用“恢复原版默认”。', 400)
        async with self._settings_lock:
            current = self._prompt_item(key)
            if data.get('revision') and data.get('revision') != current['revision']:
                raise WorkbenchError('该提示词文件已在其他位置修改，请重新加载后再保存', 409)
            await self._write_prompt_content(key, content)
            updated = self._prompt_item(key)
        await self.ns['GlobalRecorder'].record_system_op(
            f'修改提示词: {manager.get_label(key)}',
            {'key': key, 'chars': updated['chars']},
        )
        return {'ok': True, 'item': updated, 'preview': self._prompts_preview()}

    async def reset_prompt(self, data):
        manager = self.ns['PromptFileManager']
        key = str(data.get('key') or '').strip()
        if key not in manager.FILES:
            raise WorkbenchError('未知提示词项', 404)
        if data.get('confirm') is not True:
            raise WorkbenchError('恢复默认提示词需要确认', 400)
        default_content = self._prompt_default(key)
        if default_content is None:
            raise WorkbenchError('该提示词没有内置原版模板，请直接编辑内容。', 400)
        async with self._settings_lock:
            await self._write_prompt_content(key, default_content)
            updated = self._prompt_item(key)
        await self.ns['GlobalRecorder'].record_system_op(
            f'恢复默认提示词: {manager.get_label(key)}',
            {'key': key, 'chars': updated['chars']},
        )
        return {'ok': True, 'item': updated, 'preview': self._prompts_preview()}

    async def reload_prompts(self, data):
        manager = self.ns['PromptFileManager']
        async with self._settings_lock:
            await asyncio.to_thread(manager.reload_all)
            for key in self._RUNTIME_SYNCED_PROMPTS:
                if key in manager.FILES:
                    await self.ns['reload_runtime_prompt'](key)
        await self.ns['GlobalRecorder'].record_system_op('从磁盘重载全部提示词')
        return {'ok': True, **await self.prompts({})}

    # --- 工具清单与联网搜索密钥 ---
    _TOOL_CATEGORIES = {
        'run': '终端与命令',
        'shell': '终端与命令',
        'stdin': '终端与命令',
        'shellkill': '终端与命令',
        'read': '文件与代码',
        'grep': '文件与代码',
        'intel': '文件与代码',
        'file': '文件与代码',
        'file_base64': '文件与代码',
        'edit': '文件与代码',
        'search': '联网与搜索',
        'fetch': '联网与搜索',
        'sendfile': '交付与交互',
        'media': '交付与交互',
        'ask': '交付与交互',
        'over': '交付与交互',
    }

    def _search_status(self) -> dict:
        key = str(getattr(self.ns['BotConfig'], 'TAVILY_API_KEY', '') or '').strip()
        return {
            'provider': 'Tavily',
            'configured': bool(key),
            'masked_key': self.ns['mask_search_api_key'](key),
        }

    async def tools_catalog(self, data):
        from .tool_calls import TOOLS
        from .presentation import LABELS
        from .web_display import PROTOCOL_NAMES

        builtin = []
        for name, spec in TOOLS.items():
            kind = spec['kind']
            icon, label = LABELS.get(kind, ('✅', '任务收尾') if kind == 'over' else ('🔧', name))
            params = spec.get('parameters') or {}
            builtin.append({
                'name': name,
                'kind': kind,
                'protocol': PROTOCOL_NAMES.get(kind, f'{kind}-x'),
                'icon': icon,
                'label': label,
                'category': self._TOOL_CATEGORIES.get(kind, '其他'),
                'description': spec.get('description', ''),
                'parameters': params,
                'required': list(params.get('required') or []),
            })

        mcp_tools = []
        mcp_summary = {'servers': 0, 'enabled_servers': 0, 'total_tools': 0, 'enabled_tools': 0}
        try:
            mcp_status = await self._mcp_manager().list_status(db=await self.db())
            servers = mcp_status.get('items') or []
            mcp_summary['servers'] = len(servers)
            for srv in servers:
                srv_enabled = bool(srv.get('enabled'))
                if srv_enabled:
                    mcp_summary['enabled_servers'] += 1
                for tool in srv.get('tools') or []:
                    mcp_summary['total_tools'] += 1
                    tool_active = srv_enabled and bool(tool.get('enabled', True))
                    if tool_active:
                        mcp_summary['enabled_tools'] += 1
                    mcp_tools.append({
                        'server': srv.get('name', ''),
                        'server_enabled': srv_enabled,
                        'server_status': srv.get('status', 'idle'),
                        'name': tool.get('name', ''),
                        'wire_name': tool.get('wire_name') or tool.get('name', ''),
                        'description': tool.get('description', ''),
                        'parameters': tool.get('input_schema') or {},
                        'enabled': bool(tool.get('enabled', True)),
                        'active': tool_active,
                    })
        except Exception:
            pass

        udm = self.ns['UserDataManager']
        media_provider = self.ns['get_model_target_provider_name']('media')
        media_model_name = self.ns['get_model_target_name']('media')
        return {
            'builtin': builtin,
            'mcp_tools': mcp_tools,
            'mcp_summary': mcp_summary,
            'search': self._search_status(),
            'agent_mode': bool(udm.get('agent_mode', False)),
            'agent_call_mode': str(udm.get('agent_call_mode', 'fence') or 'fence'),
            'media_model': {
                'provider': media_provider or '',
                'model': media_model_name or '',
                'configured': bool(media_provider and media_model_name),
            },
        }

    async def save_search_key(self, data):
        action = str(data.get('action') or 'set').strip().lower()
        async with self._settings_lock:
            if action == 'clear':
                if data.get('confirm') is not True:
                    raise WorkbenchError('清除搜索 API Key 需要确认', 400)
                await asyncio.to_thread(self.ns['clear_search_api_key'])
                await self.ns['GlobalRecorder'].record_system_op('清除搜索 API Key')
            else:
                api_key = str(data.get('api_key') or '').replace('\r', '').replace('\n', '').strip()
                if not api_key:
                    raise WorkbenchError('请输入有效的 Tavily API Key', 400)
                if len(api_key) > 512:
                    raise WorkbenchError('API Key 长度超出限制', 400)
                self.ns['register_runtime_secret'](api_key)
                await asyncio.to_thread(self.ns['persist_search_api_key'], api_key)
                await self.ns['GlobalRecorder'].record_system_op('设置搜索 API Key')
        return {'ok': True, 'search': self._search_status()}

    async def test_search_key(self, data):
        key = str(getattr(self.ns['BotConfig'], 'TAVILY_API_KEY', '') or '').strip()
        if not key:
            raise WorkbenchError('请先配置并保存 Tavily API Key', 400)
        redact = self.ns.get('redact_sensitive_text', lambda s: s)
        try:
            result = await self.ns['run_search']('hello world\nmax: 2', key)
        except Exception as exc:
            raise WorkbenchError(f'搜索测试失败：{redact(str(exc))[:300]}', 502) from None
        if result.get('success'):
            hits = len(result.get('results') or [])
            return {
                'ok': True,
                'hits': hits,
                'message': f'搜索连通正常，返回 {hits} 条测试结果。Agent 现可使用 search_web / fetch_urls。',
            }
        detail = redact(str(result.get('output') or '搜索不可用'))[:400]
        raise WorkbenchError(f'搜索不可用：{detail}', 502)

    # --- 单会话累计 Token 遥测 ---
    async def conversation_usage(self, data):
        cid = current_scope().conversation_id
        db = await self.db()
        conn = await db._get_conn()
        cur = await conn.execute(
            '''
            SELECT t.model, COUNT(*) AS calls,
                   COALESCE(SUM(t.input_tokens), 0) AS input,
                   COALESCE(SUM(t.output_tokens), 0) AS output,
                   COALESCE(SUM(t.cached_tokens), 0) AS cached,
                   COALESCE(SUM(t.reasoning_tokens), 0) AS reasoning,
                   COALESCE(SUM(t.total_tokens), 0) AS total
            FROM token_usage_stats t
            JOIN global_messages m ON m.id = t.source_rowid
            WHERE m.session_id = ? AND m.withdrawn = 0
            GROUP BY t.model
            ''',
            (cid,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        await cur.close()

        for key in ('model_price_table', 'model_merge_map', 'stats_auto_merge'):
            self.ns['UserDataManager'].set(key, await db.get_config_fresh(key, self.ns['UserDataManager'].get(key)))
        prices = self.ns['_get_price_table']()
        merge = self.ns['_get_merge_map']()
        auto = self.ns['UserDataManager'].get('stats_auto_merge', True)
        raw_models = sorted({row['model'] for row in rows if row.get('model')})
        clusters = self.ns['_build_clusters'](raw_models) if auto else {}

        totals = {'calls': 0, 'input': 0, 'output': 0, 'cached': 0, 'reasoning': 0, 'total': 0}
        per_model = {}
        missing = set()
        for row in rows:
            model = self.ns['_resolve_name'](row['model'], merge, clusters, auto)
            price = self.ns['_model_price'](model, prices) if model in prices or 'default' in prices else None
            pm = per_model.setdefault(model, {
                'model': model, 'calls': 0, 'input': 0, 'output': 0,
                'cached': 0, 'reasoning': 0, 'total': 0, 'cost': 0.0, 'cache_saved': 0.0,
            })
            for k in totals:
                val = int(row[k] or 0)
                pm[k] += val
                totals[k] += val
            if price is None:
                missing.add(model)
                pm['cost'] = pm['cache_saved'] = None
            else:
                cost = self.ns['_compute_cost'](row, price)
                pm['cost'] += cost
                pm['cache_saved'] += int(row['cached'] or 0) / 1e6 * max(0, price['input'] - price['cached'])

        grand_cost = None if missing else sum(m['cost'] for m in per_model.values())
        known_cost = sum(m['cost'] or 0 for m in per_model.values())
        cache_saved = None if missing else sum(m['cache_saved'] for m in per_model.values())
        cache_hit_rate = round(totals['cached'] / totals['input'] * 100, 1) if totals['input'] > 0 else None
        return {
            'conversation_id': cid,
            'calls': totals['calls'],
            'input_tokens': totals['input'],
            'output_tokens': totals['output'],
            'cached_tokens': totals['cached'],
            'reasoning_tokens': totals['reasoning'],
            'total_tokens': totals['total'],
            'cache_hit_rate': cache_hit_rate,
            'cost': grand_cost,
            'known_cost': known_cost,
            'cache_saved': cache_saved,
            'missing_prices': sorted(missing),
            'models': sorted(per_model.values(), key=lambda m: m['total'], reverse=True),
        }
