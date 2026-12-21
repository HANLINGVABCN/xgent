"""数据库表结构初始化、历史迁移与 FTS5 索引同步 Mixin。

从 `xgent_app/sections/database.py` 拆出，由 `BotMemoryDB` 继承并通过 `self._ns`
访问共享 section 命名空间符号（`MessageType`、`logger`）。
"""

from __future__ import annotations

import json
import os
from typing import Dict, Optional

from xgent_app.conversations import ConversationScope, bind_conversation


class SchemaBootstrapMixin:
    """`BotMemoryDB` 建表、增量列迁移、用量迁移与 FTS5 索引维护逻辑。"""

    async def _init_db(self):
        """初始化数据库表结构"""
        if self._initialized:
            return

        logger = self._ns['logger']
        conn = await self._get_conn()

        await self.backup_legacy_conversations()

        # 全局消息记录表（用于全知模式）- 记录所有操作
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS global_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                msg_type TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                timestamp REAL NOT NULL,
                session_id TEXT,
                metadata TEXT,
                turn_id TEXT,
                withdrawn INTEGER NOT NULL DEFAULT 0,
                source_record_id INTEGER
            )
        ''')

        await conn.execute(
            "CREATE TABLE IF NOT EXISTS context_compression_jobs "
            "(job_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
        )
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS context_compressions (
                sequence INTEGER PRIMARY KEY,
                payload TEXT NOT NULL
            )
        ''')

        await conn.execute('''
            CREATE TABLE IF NOT EXISTS ui_messages (
                ui_message_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                generation INTEGER NOT NULL,
                revision INTEGER NOT NULL,
                timestamp REAL NOT NULL,
                payload TEXT NOT NULL,
                turn_id TEXT,
                withdrawn INTEGER NOT NULL DEFAULT 0,
                UNIQUE(source, chat_id, message_id, generation)
            )
        ''')

        # CLI 跨进程中继表：CLI 进程里对话核心对 bot 的每一次调用
        # （send_message / edit_message_text / delete_message ...）按顺序落一行，
        # 服务端观察者读出后原样回放到 MirrorBot 上，从而在 Telegram/网页得到
        # 与原生会话**逐条一致**的呈现。
        #
        # 为什么不用 global_messages：那张表是"对话真相"，喂模型、拉历史都读它；
        # 这里是**界面操作流**（同一条消息流式编辑几十次、占位消息发完又删掉），
        # 混进去会污染上下文。也不能像以前那样在服务端按 global_messages 的行
        # 重新编文本——那必须按类型白名单过滤，中间轮次、命令返回、Agent 状态行、
        # 带停止按钮的占位消息全都会丢，正是本表要解决的问题。
        #
        # 为什么不走 HTTP：跨端观察者刻意挂在 bot 生命周期而非 Web 服务生命周期
        # （见 idle.start_external_sync_watcher），Web 关掉时 CLI→Telegram 仍要工作；
        # 走 Web 服务会让关掉 Web 的用户直接失去同步，且 CLI 没有登录凭证。
        # 消费后即删，这张表稳态下几乎是空的。
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS cli_relay_ops (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                op TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        ''')

        # 出站通道的待发库：某个通道（目前只有 telegram）打不通时，投递不出去的
        # 操作按序落在这里，通道恢复后由 fanout.ChannelWorker 补投。
        #
        # 为什么需要它：TG 断连期间网页上照常在对话，如果这些操作只是被丢掉，
        # Telegram 那一侧就永久缺失这段对话——"三端同步"直接失效。落库之后
        # 断连多久都能补齐，进程重启也不丢（这是与"内存队列"的关键差别：
        # PM2 重启一次内存里攒的全没了，而故障期恰恰最容易重启）。
        #
        # 与 cli_relay_ops 的分工：那张表跨的是**进程**边界（CLI 进程 → 服务端），
        # 这张表跨的是**时间**边界（现在发不出去 → 以后补发）。刻意共用同一套
        # op 名与 payload 形状，避免两处对同一件事有两种序列化格式。
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS channel_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                kind TEXT NOT NULL,
                logical_id INTEGER,
                chat_id INTEGER,
                payload TEXT NOT NULL,
                seq INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
        ''')
        await conn.execute('''
            CREATE INDEX IF NOT EXISTS idx_channel_outbox_channel
            ON channel_outbox(channel, id)
        ''')
        # 每条待发操作的累计失败次数要持久：进程重启就归零的话，一条毒药
        # 永远攒不到上限，每次重启都重新在队头堵一遍。
        for migration in (
            'ALTER TABLE channel_outbox ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE channel_outbox ADD COLUMN last_error TEXT',
        ):
            try:
                await conn.execute(migration)
            except Exception:
                pass
        # 死信：重试到上限仍失败的操作搬到这里留档，不再占待发队列。
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS channel_deadletter (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                kind TEXT NOT NULL,
                logical_id INTEGER,
                chat_id INTEGER,
                payload TEXT NOT NULL,
                seq INTEGER NOT NULL,
                created_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                dead_at REAL NOT NULL
            )
        ''')

        # 内部兼容索引表（当前单一全局记忆模式下仅保留一条固定记录）
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS chat_sessions (
                id TEXT PRIMARY KEY,
                name TEXT,
                model TEXT,
                last_active REAL,
                created_at REAL
            )
        ''')

        # 内部兼容镜像表（只镜像纯 user/assistant 对话）
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                timestamp REAL NOT NULL,
                FOREIGN KEY (session_id) REFERENCES chat_sessions(id)
            )
        ''')

        # 配置表
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        ''')

        # Provider表
        await conn.execute(
            'INSERT OR IGNORE INTO config(key,value) VALUES(?,?)',
            ('agent_call_mode', json.dumps('toolcall' if self._fresh_database else 'fence')),
        )
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS providers (
                name TEXT PRIMARY KEY,
                base_url TEXT NOT NULL,
                api_key TEXT NOT NULL,
                models TEXT DEFAULT '[]',
                api_format TEXT DEFAULT 'openai'
            )
        ''')

        # 自动迁移：给旧表加 api_format 列
        try:
            await conn.execute('ALTER TABLE providers ADD COLUMN api_format TEXT DEFAULT "openai"')
        except Exception:
            pass  # 列已存在

        # 未授权用户记录表
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS unauthorized_access_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                action_type TEXT NOT NULL,
                content TEXT NOT NULL,
                bot_reply TEXT NOT NULL,
                timestamp REAL NOT NULL
            )
        ''')

        await conn.execute('''
            CREATE TABLE IF NOT EXISTS trigger_tasks (
                id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                conversation_id TEXT NOT NULL,
                command TEXT NOT NULL,
                summary TEXT,
                schedule_type TEXT NOT NULL,
                schedule_expr TEXT,
                timezone TEXT NOT NULL,
                next_run_at REAL,
                condition_expr TEXT,
                repeat INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                origin_user_text TEXT,
                origin_assistant_text TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_started_at REAL,
                last_finished_at REAL,
                fire_count INTEGER NOT NULL DEFAULT 0,
                failure_count INTEGER NOT NULL DEFAULT 0,
                recovery_count INTEGER NOT NULL DEFAULT 0,
                last_result_hash TEXT,
                duplicate_count INTEGER NOT NULL DEFAULT 0,
                backoff_seconds REAL NOT NULL DEFAULT 0,
                backoff_until REAL,
                last_error TEXT
            )
        ''')

        await conn.execute('''
            CREATE TABLE IF NOT EXISTS trigger_runs (
                run_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                scheduled_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL,
                status TEXT NOT NULL,
                trigger_reason TEXT,
                matched_conditions TEXT,
                exit_code INTEGER,
                output TEXT,
                output_path TEXT,
                error TEXT,
                notice_started_at REAL,
                notice_sent_at REAL,
                delivery_started_at REAL,
                delivery_state TEXT,
                delivery_record_id INTEGER,
                delivery_conversation_run_id TEXT,
                delivery_error TEXT,
                delivery_retry_at REAL,
                delivery_attempts INTEGER NOT NULL DEFAULT 0,
                delivered_at REAL,
                created_at REAL NOT NULL,
                UNIQUE(task_id, scheduled_at),
                FOREIGN KEY (task_id) REFERENCES trigger_tasks(id)
            )
        ''')

        try:
            await conn.execute('ALTER TABLE trigger_tasks ADD COLUMN summary TEXT')
        except Exception:
            pass
        for migration in (
            'ALTER TABLE trigger_tasks ADD COLUMN last_result_hash TEXT',
            'ALTER TABLE trigger_tasks ADD COLUMN duplicate_count INTEGER NOT NULL DEFAULT 0',
            'ALTER TABLE trigger_tasks ADD COLUMN backoff_seconds REAL NOT NULL DEFAULT 0',
            'ALTER TABLE trigger_tasks ADD COLUMN backoff_until REAL',
        ):
            try:
                await conn.execute(migration)
            except Exception:
                pass
        for migration in (
            'ALTER TABLE trigger_runs ADD COLUMN notice_started_at REAL',
            'ALTER TABLE trigger_runs ADD COLUMN notice_sent_at REAL',
            'ALTER TABLE trigger_runs ADD COLUMN delivery_started_at REAL',
            'ALTER TABLE trigger_runs ADD COLUMN delivery_state TEXT',
            'ALTER TABLE trigger_runs ADD COLUMN delivery_record_id INTEGER',
            'ALTER TABLE trigger_runs ADD COLUMN delivery_conversation_run_id TEXT',
            'ALTER TABLE trigger_runs ADD COLUMN delivery_error TEXT',
            'ALTER TABLE trigger_runs ADD COLUMN delivery_retry_at REAL',
            'ALTER TABLE trigger_runs ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0',
        ):
            try:
                await conn.execute(migration)
            except Exception:
                pass

        # token 用量统计独立表：记账与对话分家——清空对话记忆（clear_all_conversation_memory
        # 全表删 global_messages）不再波及 /stats 统计。global_messages 里的 token_usage
        # 行只作聊天历史显示（每轮「↑ N tokens」），统计以本表为准。
        # source_rowid = 对应 global_messages 行 id，UNIQUE + INSERT OR IGNORE 让
        # 启动迁移和双写失败重试天然去重。
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS token_usage_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                model TEXT DEFAULT '',
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                cached_tokens INTEGER DEFAULT 0,
                reasoning_tokens INTEGER DEFAULT 0,
                visible_output_tokens INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,
                source_rowid INTEGER,
                UNIQUE(source_rowid)
            )
        ''')

        # 索引优化
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_global_timestamp ON global_messages(timestamp)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_global_session ON global_messages(session_id)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_global_type ON global_messages(msg_type)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_chat_messages_time ON chat_messages(timestamp)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_unauthorized_access_timestamp ON unauthorized_access_logs(timestamp)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_trigger_tasks_status ON trigger_tasks(status)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_trigger_tasks_next_run ON trigger_tasks(next_run_at)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_trigger_tasks_created ON trigger_tasks(created_at DESC, id DESC)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_trigger_runs_delivery ON trigger_runs(status, delivered_at)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_trigger_runs_task ON trigger_runs(task_id, created_at)')
        await conn.execute('CREATE INDEX IF NOT EXISTS idx_token_stats_ts ON token_usage_stats(ts)')

        # 幂等迁移：历史用量行（存于 global_messages）搬入独立表。每次启动都跑，
        # UNIQUE(source_rowid) 保证重启/恢复备份后重跑不产生重复行。
        try:
            MessageType = self._ns['MessageType']
            cursor = await conn.execute(
                'SELECT id, timestamp, metadata FROM global_messages WHERE msg_type = ?',
                (MessageType.TOKEN_USAGE,),
            )
            rows = await cursor.fetchall()
            pending = []
            for row in rows:
                meta = {}
                if row['metadata']:
                    try:
                        meta = json.loads(row['metadata']) if isinstance(row['metadata'], str) else row['metadata']
                    except Exception:
                        meta = {}
                model = meta.get('model') or ''
                usage = meta.get('usage') or {}
                if not model and not usage:
                    continue  # 升级前旧记录无结构化数据，跳过（与 /stats 读路径语义一致）
                pending.append((
                    row['timestamp'], model,
                    int(usage.get('input_tokens') or 0),
                    int(usage.get('output_tokens') or 0),
                    int(usage.get('cached_tokens') or 0),
                    int(usage.get('reasoning_tokens') or 0),
                    int(usage.get('visible_output_tokens') or 0),
                    int(usage.get('total_tokens') or 0),
                    row['id'],
                ))
            if pending:
                await conn.executemany('''
                    INSERT OR IGNORE INTO token_usage_stats
                    (ts, model, input_tokens, output_tokens, cached_tokens,
                     reasoning_tokens, visible_output_tokens, total_tokens, source_rowid)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', pending)
        except Exception as e:
            logger.warning(f"token 用量统计历史迁移失败（下次启动重试）: {e}")

        await self.migrate_conversations()
        await conn.execute(
            'CREATE INDEX IF NOT EXISTS idx_global_active_activity '
            'ON global_messages(session_id, timestamp DESC, id DESC) WHERE withdrawn=0'
        )
        await self.repair_compression_archive_presentations()
        from xgent_app.text_stitch import ensure as ensure_text_stitch
        await ensure_text_stitch(conn)
        from xgent_app.conversation_branching import repair_restored_workspaces
        await repair_restored_workspaces(self, os.path.dirname(os.path.abspath(self.db_path)))
        default_session = await self.get_session('global_memory')
        if default_session and not default_session.get('deleting'):
            with bind_conversation(ConversationScope('global_memory', default_session['generation'])):
                await self._migrate_compression_seed()
        await self._init_fts_index()
        self._initialized = True
        logger.info("📚 系统记忆数据库初始化完成")

    async def _init_fts_index(self) -> None:
        """初始化并回填全局搜索 FTS5 trigram 全文索引（按批提交，失败自动降级不影响启动）。"""
        from xgent_app.conversation_search import ensure_fts_index

        logger = self._ns['logger']
        try:
            async with self._transaction() as conn:
                ready = await ensure_fts_index(conn)
            if not ready:
                logger.info("ℹ️ 当前 SQLite 不支持 FTS5 trigram，全局搜索将使用兼容扫描模式")
                return
            await self.sync_search_index()
        except Exception as e:
            logger.warning(f"全局搜索 FTS5 索引初始化失败（已降级为兼容模式）: {e}")

    async def sync_search_index(self, *, max_batches: Optional[int] = None) -> Dict[str, int]:
        """按批把脏队列和未回填历史消息同步到 global_messages_fts。"""
        from xgent_app.conversation_search import sync_fts_backfill_batch, sync_fts_dirty_batch

        dirty_done = 0
        backfill_done = 0
        batches = 0
        while max_batches is None or batches < max_batches:
            async with self._transaction() as conn:
                n = await sync_fts_dirty_batch(conn, batch_size=500)
            if not n:
                break
            dirty_done += n
            batches += 1
        while max_batches is None or batches < max_batches:
            async with self._transaction() as conn:
                n = await sync_fts_backfill_batch(conn, batch_size=2000)
            if not n:
                break
            backfill_done += n
            batches += 1
        return {'dirty': dirty_done, 'backfilled': backfill_done}
