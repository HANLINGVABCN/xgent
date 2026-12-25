"""System settings, security/blacklist, logs, prompt files, and tool catalog mixin for Workbench."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
from pathlib import Path
from urllib.parse import urlsplit

from xgent_app.conversations import stamp_frame

from .workbench_common import WorkbenchError


class WorkbenchSystemMixin:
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
        if key in {'global_depth','stream_timeout','agent_command_timeout','agent_max_iterations','auto_retry_max_attempts','idle_message_interval','smart_match_threshold','memory_hot_budget_chars','mcp_deferred_threshold'}:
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
        'browse_web': '联网与搜索',
        'sendfile': '交付与交互',
        'media': '交付与交互',
        'ask': '交付与交互',
        'over': '交付与交互',
        'memory_search': '记忆与知识',
        'memory_upsert': '记忆与知识',
        'memory_delete': '记忆与知识',
        'recall_history': '记忆与知识',
        'load_skill': '记忆与知识',
        'mcp_search': '外部扩展',
        'mcp_call': '外部扩展',
        'spawn_subagent': '子代理编排',
        'subagent_status': '子代理编排',
        'subagent_cancel': '子代理编排',
        'subagent_delete': '子代理编排',
        'subagent_report': '子代理编排',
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
                        'parameters': tool.get('inputSchema') or tool.get('input_schema') or {},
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
