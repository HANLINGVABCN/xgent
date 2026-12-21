"""Model provider CRUD, fetch, live test, and import/export mixin for Workbench."""
from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qsl, urlsplit

from .workbench_common import WorkbenchError


class WorkbenchProvidersMixin:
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
