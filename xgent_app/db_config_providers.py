"""配置键值、响应模式、技能状态、Provider 列表与未授权访问日志存储 Mixin。

从 `xgent_app/sections/database.py` 拆出，由 `BotMemoryDB` 继承并通过 `self._ns`
访问共享 section 命名空间符号（`VALID_PROVIDER_API_FORMATS`、`register_provider_secrets`、`register_runtime_secret`）。
"""

from __future__ import annotations

import copy
import json
import time
from typing import Any, Dict, List, Optional


class ConfigProvidersStoreMixin:
    """`config`、`providers` 与 `unauthorized_access_logs` 表读写及缓存维护方法。"""

    # --- 配置管理（带缓存）---
    async def get_config(self, key: str, default: Any = None) -> Any:
        """获取配置"""
        if key in self._config_cache:
            return self._config_cache[key]

        conn = await self._get_conn()
        cursor = await conn.execute('SELECT value FROM config WHERE key = ?', (key,))
        row = await cursor.fetchone()
        if row:
            try:
                value = json.loads(row['value'])
            except (json.JSONDecodeError, TypeError):
                value = row['value']
            self._config_cache[key] = value
            return value
        return default

    async def get_config_fresh(self, key: str, default: Any = None) -> Any:
        """绕过内存缓存直接读库，并把读到的值回填缓存。

        _config_cache 是**进程内**的。CLI（xgent）和 install.sh 是另外的进程，
        它们改完配置之后本进程的缓存还是启动时那一份——"在 CLI 里改了 Web 密码，
        网页登录仍然报认证失败"就是这么来的。需要看到别的进程写进去的值时走这个
        方法，不要走 get_config。

        键不存在时同时把缓存里的旧值清掉：否则下一次 get_config 又会把它当真
        （比如另一个进程刚把密码清空）。
        """
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT value FROM config WHERE key = ?', (key,))
        row = await cursor.fetchone()
        if not row:
            self._config_cache.pop(key, None)
            return default
        try:
            value = json.loads(row['value'])
        except (json.JSONDecodeError, TypeError):
            value = row['value']
        self._config_cache[key] = value
        return value

    async def set_config(self, key: str, value: Any):
        """设置配置"""
        from xgent_app.response_modes import RESPONSE_KEYS

        if key in RESPONSE_KEYS:
            if key == 'stream_mode':
                from xgent_app.response_modes import stream_enabled
                mode = 'foreground' if stream_enabled({'stream_mode': value}) else 'nonstream'
            elif key == 'stream_style':
                await self.ensure_response_modes()
                return  # A retired style field cannot overwrite a concurrent switch change.
            else:
                mode = value
            await self.set_response_mode(mode)
            return
        # 先落库再更新缓存：反过来的话写库失败会让缓存与 DB 一直不一致，
        # 直到进程重启为止。
        json_value = json.dumps(value)
        async with (self._transaction() if key in {'disabled_skills', 'hidden_skills'} else self._write()) as conn:
            await conn.execute('''
                INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)
            ''', (key, json_value))
            if key in {'disabled_skills', 'hidden_skills'}:
                from xgent_app.knowledge import bump_knowledge_revision
                await bump_knowledge_revision(conn)
        self._config_cache[key] = value

    async def ensure_presentation_mode(self):
        """Retire saved detailed mode without modifying any conversation records."""
        async with self._write() as conn:
            await conn.execute(
                'INSERT INTO config(key,value) VALUES (?,?) '
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value '
                'WHERE config.value<>excluded.value',
                ('presentation_mode', json.dumps('folded')),
            )
        return await self.get_config_fresh('presentation_mode', 'folded')

    async def set_response_mode(self, mode):
        """All entrypoints commit the same stream switch and compatibility fields."""
        from xgent_app.response_modes import normalize_web_mode, shared_values

        selected = normalize_web_mode(mode)
        values = shared_values({'stream_mode': selected != 'nonstream'})
        async with self._transaction() as conn:
            await conn.executemany(
                'INSERT OR REPLACE INTO config(key,value) VALUES (?,?)',
                [(key, json.dumps(value)) for key, value in values.items()],
            )
            await self._bump_response_revision(conn)
        self._config_cache.update(values)
        return values

    @staticmethod
    async def _bump_response_revision(conn):
        from xgent_app.conversation_store import _config, _set_config

        await _set_config(conn, 'web_settings_revision', int(await _config(conn, 'web_settings_revision', 0)) + 1)

    async def read_response_modes(self):
        from xgent_app.response_modes import shared_values

        conn = await self._get_conn()
        cursor = await conn.execute(
            "SELECT key,value FROM config WHERE key IN ('stream_mode','stream_style','web_response_mode')"
        )
        try:
            config = {row['key']: json.loads(row['value']) for row in await cursor.fetchall()}
        finally:
            await cursor.close()
        values = shared_values(config)
        self._config_cache.update(values)
        return values

    async def ensure_response_modes(self):
        from xgent_app.response_modes import shared_values

        async with self._transaction() as conn:
            cursor = await conn.execute(
                "SELECT key,value FROM config WHERE key IN ('stream_mode','stream_style','web_response_mode')"
            )
            config = {row['key']: json.loads(row['value']) for row in await cursor.fetchall()}
            await cursor.close()
            values = shared_values(config)
            if any(config.get(key) != value for key, value in values.items()):
                await conn.executemany(
                    'INSERT OR REPLACE INTO config(key,value) VALUES (?,?)',
                    [(key, json.dumps(value)) for key, value in values.items()],
                )
                await self._bump_response_revision(conn)
        self._config_cache.update(values)
        return values

    async def ensure_web_response_mode(self):
        return (await self.ensure_response_modes())['web_response_mode']

    async def set_web_response_mode(self, mode):
        return (await self.set_response_mode(mode))['web_response_mode']

    async def set_skill_state(self, path: str, state: str) -> Dict[str, List[str]]:
        if state not in {'enabled', 'disabled', 'hidden'}:
            raise ValueError('无效的技能状态')
        values = {}
        async with self._transaction() as conn:
            for key in ('disabled_skills', 'hidden_skills'):
                cursor = await conn.execute('SELECT value FROM config WHERE key = ?', (key,))
                row = await cursor.fetchone()
                raw = json.loads(row['value']) if row else []
                values[key] = {item for item in raw if isinstance(item, str)} if isinstance(raw, list) else set()
            if state == 'hidden':
                values['hidden_skills'].add(path)
            else:
                values['hidden_skills'].discard(path)
                if state == 'disabled':
                    values['disabled_skills'].add(path)
                else:
                    values['disabled_skills'].discard(path)
            from xgent_app.knowledge import bump_knowledge_revision
            await bump_knowledge_revision(conn)
            values = {key: sorted(items) for key, items in values.items()}
            await conn.executemany(
                'INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)',
                [(key, json.dumps(items)) for key, items in values.items()],
            )
        self._config_cache.update(values)
        return values

    # --- Provider管理（带缓存）---
    async def get_providers(self) -> Dict[str, Dict]:
        """获取所有Provider。

        返回副本而不是缓存本身：调用方普遍会先就地改动（del/新增）再调用
        save_provider/delete_provider 落库，直接交出内部字典会让写库失败后
        缓存永久保持错误状态。
        """
        if self._providers_cache is not None:
            return copy.deepcopy(self._providers_cache)

        register_provider_secrets = self._ns['register_provider_secrets']
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT * FROM providers')
        result = {}
        async for row in cursor:
            result[row['name']] = {
                'base_url': row['base_url'],
                'api_key': row['api_key'],
                'models': json.loads(row['models']),
                'api_format': row['api_format'] if 'api_format' in row.keys() else 'openai',
            }
        self._providers_cache = result
        # 登记 api_key 供日志/错误脱敏使用
        register_provider_secrets(result)
        return copy.deepcopy(result)

    async def save_provider(
        self,
        name: str,
        base_url: str,
        api_key: str,
        models: Optional[List[str]] = None,
        api_format: str = 'openai',
    ):
        """保存Provider"""
        valid_formats = self._ns['VALID_PROVIDER_API_FORMATS']
        register_runtime_secret = self._ns['register_runtime_secret']
        if api_format not in valid_formats:
            raise ValueError(f"无效的 api_format: {api_format}，支持的格式: {', '.join(sorted(valid_formats))}")
        async with self._write() as conn:
            await conn.execute('''
                INSERT OR REPLACE INTO providers (name, base_url, api_key, models, api_format)
                VALUES (?, ?, ?, ?, ?)
            ''', (name, base_url, api_key, json.dumps(models or []), api_format))
            # 清除缓存
            self._providers_cache = None
        register_runtime_secret(api_key)

    async def import_providers(self, providers: Dict[str, Dict[str, Any]], replace: bool = False):
        """在单个事务中批量导入 Provider；可合并或先清空后覆盖。"""
        register_provider_secrets = self._ns['register_provider_secrets']
        async with self._transaction() as conn:
            if replace:
                await conn.execute('DELETE FROM providers')
            for name, provider in providers.items():
                await conn.execute('''
                    INSERT OR REPLACE INTO providers (name, base_url, api_key, models, api_format)
                    VALUES (?, ?, ?, ?, ?)
                ''', (
                    name,
                    provider['base_url'],
                    provider['api_key'],
                    json.dumps(provider.get('models', []), ensure_ascii=False),
                    provider.get('api_format', 'openai'),
                ))
        self._providers_cache = None
        register_provider_secrets(providers)

    async def rename_provider(self, old_name: str, new_name: str):
        """原子重命名 Provider，并同步关联的默认模型提供商配置。"""
        if old_name == new_name:
            return
        async with self._transaction() as conn:
            cursor = await conn.execute('SELECT 1 FROM providers WHERE name = ?', (old_name,))
            if not await cursor.fetchone():
                raise ValueError(f'提供商不存在：{old_name}')
            cursor = await conn.execute('SELECT 1 FROM providers WHERE name = ?', (new_name,))
            if await cursor.fetchone():
                raise ValueError(f'提供商名称已存在：{new_name}')

            await conn.execute('UPDATE providers SET name = ? WHERE name = ?', (new_name, old_name))
            old_json = json.dumps(old_name)
            new_json = json.dumps(new_name)
            await conn.execute(
                "UPDATE config SET value = ? WHERE key = 'active_provider' AND value IN (?, ?)",
                (new_json, old_json, old_name),
            )
            await conn.execute(
                "UPDATE config SET value = ? WHERE key = 'default_media_provider' AND value IN (?, ?)",
                (new_json, old_json, old_name),
            )

        self._providers_cache = None
        if self._config_cache.get('active_provider') == old_name:
            self._config_cache['active_provider'] = new_name
        if self._config_cache.get('default_media_provider') == old_name:
            self._config_cache['default_media_provider'] = new_name

    async def delete_provider(self, name: str):
        """删除Provider"""
        async with self._write() as conn:
            await conn.execute('DELETE FROM providers WHERE name = ?', (name,))
            self._providers_cache = None

    async def update_provider_models(self, name: str, models: List[str]):
        """更新Provider的模型列表"""
        async with self._write() as conn:
            await conn.execute(
                'UPDATE providers SET models = ? WHERE name = ?',
                (json.dumps(models), name),
            )
            self._providers_cache = None

    # --- 未授权用户记录 ---
    async def record_unauthorized_access(
        self,
        user_id: int,
        username: Optional[str],
        full_name: Optional[str],
        action_type: str,
        content: str,
        bot_reply: str,
    ):
        """记录未授权用户入侵"""
        async with self._write() as conn:
            await conn.execute('''
                INSERT INTO unauthorized_access_logs (user_id, username, full_name, action_type, content, bot_reply, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (user_id, username, full_name, action_type, content, bot_reply, time.time()))

    async def get_unauthorized_access_logs(self, limit: int = 500) -> List[Dict]:
        """获取未授权用户记录"""
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT user_id, username, full_name, action_type, content, bot_reply, timestamp
            FROM unauthorized_access_logs ORDER BY timestamp DESC LIMIT ?
        ''', (limit,))
        rows = await cursor.fetchall()
        return [dict(row) for row in reversed(rows)]
