"""MCP server management mixin for Workbench."""
from __future__ import annotations

import json

from .workbench_common import WorkbenchError


class WorkbenchMcpMixin:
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
        from .mcp_oauth import OAUTH_CALLBACK_PATH, list_connector_catalog
        mgr = self._mcp_manager()
        result = await mgr.list_status(db=await self.db())
        return {
            **result,
            'transports': list(TRANSPORTS),
            'transport_labels': dict(TRANSPORT_LABELS),
            'catalog': list_connector_catalog(mgr._last_servers),
            'oauth_callback_path': OAUTH_CALLBACK_PATH,
        }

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

    async def install_mcp_catalog(self, data):
        from .mcp_config import McpConfigError
        connector_id = str(data.get('id') or data.get('connector_id') or '').strip()
        if not connector_id:
            raise WorkbenchError('缺少快捷连接器 ID。', 400)
        custom_name = str(data.get('name') or '').strip() or None
        mgr = self._mcp_manager()
        try:
            res = await mgr.install_catalog_connector(connector_id, name=custom_name, db=await self.db())
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 400) from None
        if not res.get('already_installed'):
            await self.ns['GlobalRecorder'].record_system_op(
                '安装 MCP 快捷连接器',
                {'connector': connector_id, 'name': res['server']['name']},
            )
        return res

    async def start_mcp_oauth(self, data):
        from urllib.parse import urlsplit
        from .mcp_config import McpConfigError
        from .mcp_oauth import McpOAuthError, compute_oauth_redirect_uri
        name = str(data.get('name') or '').strip()
        connector_id = str(data.get('connector_id') or '').strip()
        if not name and not connector_id:
            raise WorkbenchError('缺少 MCP 服务器名称或快捷连接器 ID。', 400)
        origin = str(data.get('origin') or '').strip()
        request_origin = str(data.get('_request_origin') or '').strip()
        if origin and request_origin:
            p_orig, p_req = urlsplit(origin), urlsplit(request_origin)
            if (p_orig.hostname or '').lower() != (p_req.hostname or '').lower():
                origin = request_origin
        try:
            redirect_uri = compute_oauth_redirect_uri(origin, request_origin)
            mgr = self._mcp_manager()
            if connector_id:
                res = await mgr.start_catalog_oauth(
                    connector_id,
                    redirect_uri,
                    name=name or None,
                    db=await self.db(),
                )
            else:
                res = await mgr.start_oauth(name, redirect_uri, db=await self.db())
        except (McpConfigError, McpOAuthError) as exc:
            raise WorkbenchError(self.ns['redact_sensitive_text'](str(exc)), 400) from None
        await self.ns['GlobalRecorder'].record_system_op(
            '发起 MCP 浏览器登录',
            {'name': res.get('server') or name, 'connector': connector_id or None},
        )
        return res

    async def oauth_mcp_callback(self, data):
        from .mcp_oauth import McpOAuthCallbackHtml, McpOAuthError, render_oauth_callback_html
        mgr = self._mcp_manager()
        try:
            res = await mgr.complete_oauth_callback(data, db=await self.db())
        except McpOAuthError as exc:
            msg = self.ns['redact_sensitive_text'](str(exc))
            return McpOAuthCallbackHtml(
                html=render_oauth_callback_html(ok=False, server_name='MCP', message=msg),
                status=400,
            )
        except Exception as exc:
            msg = self.ns['redact_sensitive_text'](str(exc))
            return McpOAuthCallbackHtml(
                html=render_oauth_callback_html(ok=False, server_name='MCP', message=f'完成授权时出错：{msg}'),
                status=500,
            )
        server_name = res.get('server') or 'MCP'
        await self.ns['GlobalRecorder'].record_system_op(
            '完成 MCP OAuth 登录授权',
            {'name': server_name, 'connected': bool(res.get('connected')), 'tools': res.get('tool_count')},
        )
        if res.get('connected'):
            msg = '已完成 OAuth 登录并自动连接成功。'
        else:
            err = res.get('connect_error') or '请返回点击「刷新工具」重试。'
            msg = f'已完成 OAuth 授权并保存凭据，但首次拉取工具未完成：{err}'
        return McpOAuthCallbackHtml(
            html=render_oauth_callback_html(
                ok=True,
                server_name=server_name,
                message=msg,
                tool_count=res.get('tool_count'),
            ),
            status=200,
        )

    async def logout_mcp_oauth(self, data):
        from .mcp_config import McpConfigError
        name = str(data.get('name') or '').strip()
        if not name:
            raise WorkbenchError('缺少 MCP 服务器名称。', 400)
        mgr = self._mcp_manager()
        try:
            res = await mgr.logout_oauth(name, db=await self.db())
        except McpConfigError as exc:
            raise WorkbenchError(str(exc), 400) from None
        await self.ns['GlobalRecorder'].record_system_op('退出 MCP OAuth 登录', {'name': name})
        return res
