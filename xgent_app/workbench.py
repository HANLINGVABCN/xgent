"""Application-facing workbench service; HTTP delegates here, not a second agent engine."""
from __future__ import annotations
import contextlib
from xgent_app.knowledge import KnowledgeDocuments, DocumentError, document_operation, bump_knowledge_revision, update_skill_references, read_knowledge_state
import asyncio
import base64
from collections import OrderedDict, defaultdict
from datetime import datetime, timedelta
import hashlib
import json
import logging
import math
import os
import re
from pathlib import Path
import time
from zoneinfo import ZoneInfo
from .web_history import build_history_message
from .ui_history import ui_record, hide_audit_record, is_hidden_telegram_shell_ui
from .workbench_sources import owners as resource_owners, source_info, output_sources
from .data_bundles import BundleError
from .data_contents import CATEGORY_MAP, WEB_IMPORT_DISABLED_CATEGORIES
from .data_operations import DataOperations
from .workbench_common import (
    WorkbenchError,
    _WORKBENCH_REQUEST_TTL_SECONDS,
    task_timing,
)
from .workbench_mcp import WorkbenchMcpMixin
from .workbench_providers import WorkbenchProvidersMixin
from .workbench_system import WorkbenchSystemMixin
from .workbench_tasks import WorkbenchTasksMixin
from .workbench_usage import WorkbenchUsageMixin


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

from xgent_app.conversations import conversation_operation, current_scope, get_conversations, ConversationError


class Workbench(
    WorkbenchTasksMixin,
    WorkbenchProvidersMixin,
    WorkbenchMcpMixin,
    WorkbenchUsageMixin,
    WorkbenchSystemMixin,
):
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
        navigation = resource in {'conversations', 'global-search', 'system/logs'} or resource.startswith(('conversations/', 'conversation-groups','data/','fs/')) or resource in {'tasks','tasks/cancel','skills','memories','mcp','prompts','tools'} or resource.startswith(('skills/','memories/','mcp/','prompts/','tools/'))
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
                                         self.ns['ArtifactManager'].ROOT_DIR,download=resource.endswith('/source'),
                                         index=data.get('index',0),kind=data.get('kind'))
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
                    selected = operations.request_categories(data, for_restore=True)
                    if not selected:
                        raise WorkbenchError(
                            '网页导入请明确选择可导入分类（本机部署凭据与运行队列仅限终端导入）',
                            409,
                        )
                    blocked_ids = set(WEB_IMPORT_DISABLED_CATEGORIES) | {'env', 'database'}
                    blocked = [item for item in selected if item in blocked_ids]
                    if blocked:
                        labels = '、'.join(CATEGORY_MAP[k]['label'] for k in blocked if k in CATEGORY_MAP)
                        raise WorkbenchError(
                            f'{labels} 属于本机部署接入或运行会话数据，网页端不可导入；请登录服务器终端执行 ./install.sh（菜单 12 数据迁移）恢复。',
                            409,
                        )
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
                        'conversation-groups/update': 'update_group',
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
                          'fs/dirs': self.list_server_dirs,
                          'tasks': self.tasks, 'artifacts': self.artifacts, 'providers': self.providers,
                          'mcp': self.mcp_servers, 'mcp/oauth/callback': self.oauth_mcp_callback,
                          'prompts': self.prompts, 'tools': self.tools_catalog,
                          'skills': self.skills, 'memories': self.memories, 'memories/structured': self.structured_memories,
                          'usage': self.usage, 'usage/records': self.usage_records, 'usage/export': self.export_usage_csv,
                          'artifacts/preview': self.artifact_preview, 'artifacts/cover': self.artifact_cover, 'settings/blacklist': self.blacklist, 'settings': self.read_settings, 'system/logs': self.system_logs}
        else:
            operations = {**{f'skills/{action}': self.document_action for action in ('create', 'update', 'rename', 'delete')},
                          'skills/create_standard': self.create_standard_skill,
                          'fs/mkdir': self.create_server_dir,
                          'memories/structured_upsert': self.structured_memory_upsert,
                          'memories/structured_update': self.structured_memory_update,
                          'memories/structured_delete': self.structured_memory_delete,
                          **{f'conversations/{action}': self.conversation_action for action in ('create','create_child','switch','rename','archive','restore','reset_context','delete')},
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
                          'mcp/catalog/install': self.install_mcp_catalog,
                          'mcp/oauth/start': self.start_mcp_oauth,
                          'mcp/oauth/logout': self.logout_mcp_oauth,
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
                if isinstance(container.get('oauth'), dict):
                    cs = container['oauth'].get('client_secret')
                    if isinstance(cs, str) and len(cs.strip()) >= 6:
                        self.ns['register_runtime_secret'](cs.strip())
            if isinstance(exc, (WorkbenchError, DocumentError)):
                redactor = self.ns.get('redact_sensitive_text')
                clean = redactor(str(exc)) if callable(redactor) else str(exc)
                raise WorkbenchError(clean, exc.status) from None
            failure = self.ns['GlobalRecorder'].format_error(exc)
            status = 400 if isinstance(exc, (ValueError, TypeError)) else 500
            if status >= 500:
                _logger.error('Workbench 请求 %s %s 失败: %s', method, resource, failure, exc_info=exc)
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
            from .message_policy import is_non_conversation_error
            cur = await conn.execute(
                "SELECT id, msg_type, metadata FROM global_messages WHERE session_id=? AND withdrawn=0 "
                "AND msg_type IN ('ai_reply','runtime_error','user_text','user_file','user_photo','command') "
                "ORDER BY id DESC LIMIT 100",
                (current_scope().conversation_id,),
            )
            tail_rows = await cur.fetchall()
            await cur.close()
            for candidate in tail_rows:
                try:
                    meta = json.loads(candidate['metadata']) if isinstance(candidate['metadata'], str) else (candidate['metadata'] or {})
                except (TypeError, ValueError):
                    meta = {}
                if isinstance(meta, dict) and (
                    meta.get('ui_only')
                    or meta.get('ui_audit')
                    or is_non_conversation_error(candidate['msg_type'], meta)
                ):
                    continue
                if candidate['msg_type'] in {'ai_reply', 'runtime_error'}:
                    last_retryable_id = int(candidate['id'])
                break
        for message in messages:
            had_actions = bool(message.pop('conversation_actions', None))
            if not had_actions or message.get('hidden'):
                continue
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
        result = await self.structured_memories(data)
        return {**result, 'shared': True}

    def _memory_store(self):
        from .memory_store import MemoryStore
        mem_dir = self.ns['_conversation_state_dir']('memory', self.ns['MEMORY_DIR']) if '_conversation_state_dir' in self.ns else self.ns['MEMORY_DIR']
        return MemoryStore(mem_dir)

    async def structured_memories(self, data):
        store = self._memory_store()
        q = str(data.get('q') or '').strip()
        scope = str(data.get('scope') or '').strip() or None
        items = await asyncio.to_thread(
            (lambda: store.search_memories(q, scope=scope, limit=100, touch=False))
            if q else
            (lambda: store.list_memories(scope=scope, limit=200))
        )
        return {'items': [it.to_dict() for it in items]}

    async def structured_memory_upsert(self, data):
        store = self._memory_store()
        try:
            action, item = await asyncio.to_thread(
                store.upsert_memory,
                str(data.get('content') or ''),
                key=data.get('key'),
                scope=str(data.get('scope') or 'global'),
                tags=data.get('tags') if isinstance(data.get('tags'), list) else None,
                pinned=bool(data.get('pinned', False)),
                importance=int(data.get('importance') or 3),
                ttl_seconds=data.get('ttl_seconds'),
            )
        except ValueError as exc:
            raise WorkbenchError(str(exc), 400) from exc
        return {'ok': True, 'action': action, 'item': item.to_dict()}

    async def structured_memory_update(self, data):
        store = self._memory_store()
        ident = str(data.get('id') or data.get('identifier') or '').strip()
        if not ident:
            raise WorkbenchError('缺少记忆 ID', 400)
        try:
            item = await asyncio.to_thread(
                store.update_memory_meta,
                ident,
                pinned=data.get('pinned') if 'pinned' in data else None,
                importance=int(data['importance']) if data.get('importance') is not None else None,
                scope=data.get('scope') if 'scope' in data else None,
                content=data.get('content') if 'content' in data else None,
                tags=data.get('tags') if isinstance(data.get('tags'), list) else None,
            )
        except ValueError as exc:
            raise WorkbenchError(str(exc), 400) from exc
        if item is None:
            raise WorkbenchError('记忆不存在', 404)
        return {'ok': True, 'item': item.to_dict()}

    async def structured_memory_delete(self, data):
        if data.get('confirm') is not True:
            raise WorkbenchError('删除记忆需要确认', 400)
        store = self._memory_store()
        ident = str(data.get('id') or data.get('identifier') or '').strip()
        removed = await asyncio.to_thread(store.delete_memory, ident)
        if removed is None:
            raise WorkbenchError('记忆不存在', 404)
        return {'ok': True, 'deleted': removed.to_dict()}

    async def create_standard_skill(self, data):
        db = await self.db()
        store = self._documents()
        slug = str(data.get('slug') or '').strip()
        async with document_operation(db.db_path):
            item = await asyncio.to_thread(store.create_standard_skill, slug)
            try:
                await self.ns['save_skill_state'](item['path'], 'disabled')
            except Exception:
                pass
            return {'ok': True, 'item': self._skill_record(item)}

    async def document_action(self, data):
        db = await self.db()
        kind, action = data['kind'], data['action']
        store = self._documents()
        logical, revision = data.get('path'), data.get('revision')
        warning = None
        async with document_operation(db.db_path):
            if action == 'create':
                item = await asyncio.to_thread(store.create, kind, slug=str(data.get('slug') or '').strip())
                try:
                    await self.ns['save_skill_state'](item['path'], 'disabled')
                except Exception:
                    ticket = await asyncio.to_thread(store.stage_delete, kind, item['path'], item['revision'])
                    await asyncio.to_thread(store.finish_delete, ticket)
                    raise
            elif action == 'update':
                item = await asyncio.to_thread(store.write, kind, logical, revision, data.get('content'))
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

    def _dir_shortcuts(self):
        data_root = Path(self.ns['AgentExecutor'].WORK_DIR).resolve()
        default_ws = (data_root / 'workspace').resolve()
        parent_dir = data_root.parent
        home_dir = Path.home().resolve()
        candidates = []
        if parent_dir != data_root and parent_dir.is_dir():
            candidates.append((parent_dir.name or str(parent_dir), parent_dir))
        if default_ws.is_dir():
            candidates.append(('默认工作区', default_ws))
        candidates.append(('数据目录', data_root))
        if home_dir.is_dir():
            candidates.append(('主目录', home_dir))
        root_anchor = Path(data_root.anchor or '/').resolve()
        candidates.append((f'根目录 {root_anchor}', root_anchor))
        seen, out = set(), []
        for label, p in candidates:
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            out.append({'label': label, 'path': key})
        return out

    async def list_server_dirs(self, data):
        raw_path = str(data.get('path') or '').strip()
        show_hidden = str(data.get('show_hidden') or '').strip().lower() in {'1', 'true', 'yes'}
        shortcuts = self._dir_shortcuts()
        default_start = shortcuts[0]['path'] if shortcuts else str(Path.home().resolve())

        def _scan():
            requested_missing = False
            requested_path = None
            if raw_path:
                if len(raw_path) > 1024 or any(c in raw_path for c in ('\x00', '\r', '\n')):
                    raise WorkbenchError('目录路径格式无效。', 400)
                expanded = Path(os.path.expanduser(raw_path))
                if not expanded.is_absolute():
                    raise WorkbenchError('请提供服务器绝对路径。', 400)
                requested_path = os.path.normpath(str(expanded))
                target = Path(requested_path)
                if not target.is_dir():
                    requested_missing = True
                    probe = target
                    while probe != probe.parent and not probe.is_dir():
                        probe = probe.parent
                    target = probe if probe.is_dir() else Path(default_start)
                target = target.resolve()
            else:
                target = Path(default_start).resolve()
                if not target.is_dir():
                    target = Path(target.anchor or '/').resolve()

            parent = str(target.parent) if target.parent != target else None
            breadcrumbs = []
            parts = target.parts
            if parts:
                acc = Path(parts[0])
                breadcrumbs.append({'name': parts[0], 'path': str(acc)})
                for part in parts[1:]:
                    acc = acc / part
                    breadcrumbs.append({'name': part, 'path': str(acc)})

            dirs, truncated, error_msg = [], False, None
            try:
                with os.scandir(target) as it:
                    entries = []
                    for entry in it:
                        name = entry.name
                        is_hidden = name.startswith('.')
                        if is_hidden and not show_hidden:
                            continue
                        try:
                            if not entry.is_dir(follow_symlinks=True):
                                continue
                        except OSError:
                            continue
                        is_git = False
                        try:
                            is_git = os.path.exists(os.path.join(entry.path, '.git'))
                        except OSError:
                            pass
                        entries.append({
                            'name': name,
                            'path': str(Path(entry.path)),
                            'is_git': is_git,
                            'hidden': is_hidden,
                        })
                entries.sort(key=lambda item: (item['hidden'], item['name'].casefold()))
                if len(entries) > 500:
                    truncated = True
                    entries = entries[:500]
                dirs = entries
            except PermissionError:
                error_msg = '当前账户无权限读取该目录内容。'
            except OSError as exc:
                error_msg = f'无法读取该目录：{exc}'

            return {
                'path': str(target),
                'name': target.name or str(target),
                'parent': parent,
                'exists': target.is_dir(),
                'writable': os.access(target, os.W_OK),
                'error': error_msg,
                'requested_missing': requested_missing,
                'requested_path': requested_path,
                'breadcrumbs': breadcrumbs,
                'shortcuts': shortcuts,
                'dirs': dirs,
                'truncated': truncated,
                'show_hidden': show_hidden,
            }

        return await asyncio.to_thread(_scan)

    async def create_server_dir(self, data):
        parent_raw = str(data.get('parent') or '').strip()
        folder_name = str(data.get('name') or '').strip()
        if not parent_raw or not os.path.isabs(os.path.expanduser(parent_raw)):
            raise WorkbenchError('缺少有效的上级目录路径。', 400)
        if (not folder_name or len(folder_name) > 120 or folder_name in {'.', '..'}
                or '/' in folder_name or '\\' in folder_name
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in folder_name)):
            raise WorkbenchError('文件夹名称无效（不能包含斜杠或控制字符）。', 400)

        def _mkdir():
            parent_path = Path(os.path.expanduser(parent_raw)).resolve()
            if not parent_path.is_dir():
                raise WorkbenchError('上级目录不存在。', 409)
            target = parent_path / folder_name
            if target.parent != parent_path:
                raise WorkbenchError('文件夹路径无效。', 400)
            if target.exists() and not target.is_dir():
                raise WorkbenchError('同名文件已存在，无法创建文件夹。', 409)
            try:
                target.mkdir(parents=False, exist_ok=True)
            except OSError as exc:
                raise WorkbenchError(f'创建文件夹失败：{exc}', 409) from None
            return str(target.resolve()), target.name

        created_path, created_name = await asyncio.to_thread(_mkdir)
        listing = await self.list_server_dirs({'path': created_path, 'show_hidden': data.get('show_hidden')})
        return {'ok': True, 'path': created_path, 'name': created_name, 'listing': listing}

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
