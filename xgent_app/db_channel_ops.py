"""CLI 跨进程中继（cli_relay_ops）与出站通道待发/死信队列存储 Mixin。

从 `xgent_app/sections/database.py` 拆出，由 `BotMemoryDB` 继承。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional


class ChannelOpsStoreMixin:
    """`cli_relay_ops`、`channel_outbox` 与 `channel_deadletter` 表访问方法。"""

    async def get_max_relay_op_id(self) -> int:
        """cli_relay_ops 的最大 id。"""
        conn = await self._get_conn()
        cursor = await conn.execute('SELECT MAX(id) AS max_id FROM cli_relay_ops')
        row = await cursor.fetchone()
        return int(row['max_id'] or 0) if row else 0

    async def seed_relay_cursor(self, fresh_window_seconds: float = 15.0) -> int:
        """回放游标的起点：**按时间**而不是按位置划界。

        直觉做法是拿当前最大 id 当起点（"从现在开始，不重播历史"），但那会
        丢消息：CLI 是独立进程，它完全可能在服务端回放器起来之前就已经写入了
        本轮对话的头几个操作（服务端刚重启、bot 重连、或者用户就是先开的 CLI）。
        按位置划界会把这些直接跳过——用户看到的是"这轮对话在 Telegram 那边
        缺了开头"。

        按时间划界则两头都对：还很新的操作说明有个活着的 CLI 会话正在说话，
        照常回放；足够旧的操作是死会话留下的垃圾（进程被 kill、服务端停了很久），
        回放它们只会把一堆过期的占位消息糊到 Telegram 上，跳过。
        """
        conn = await self._get_conn()
        cutoff = time.time() - max(0.0, float(fresh_window_seconds))
        cursor = await conn.execute(
            'SELECT MAX(id) AS max_id FROM cli_relay_ops WHERE created_at < ?',
            (cutoff,),
        )
        row = await cursor.fetchone()
        return int(row['max_id'] or 0) if row else 0

    async def fetch_relay_ops(self, after_id: int, limit: int = 500) -> List[Dict]:
        """按 id 增量取 CLI 中继操作，payload 已解析成 dict。

        **必须按 id 升序**：这是一串有序的界面操作（先 send_message 拿到
        message_id，后续 edit/delete 都指向它），乱序回放会让编辑落到不存在的
        消息上。CLI 侧也是单线程顺序写入，两端一起保证顺序。
        """
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT id, session_id, chat_id, op, payload, created_at
            FROM cli_relay_ops
            WHERE id > ?
            ORDER BY id ASC LIMIT ?
        ''', (int(after_id), int(limit)))
        rows = await cursor.fetchall()

        result = []
        for row in rows:
            item = dict(row)
            try:
                item['payload'] = json.loads(item.get('payload') or '{}')
            except (json.JSONDecodeError, TypeError):
                # 单行坏掉不能卡住整条流：给个空 payload 让回放侧自己跳过。
                item['payload'] = {}
            result.append(item)
        return result

    async def purge_relay_ops(self, upto_id: int) -> None:
        """删掉已回放的中继操作。界面操作流是一次性的，回放完就没有价值了。"""
        if upto_id <= 0:
            return
        async with self._write() as conn:
            await conn.execute('DELETE FROM cli_relay_ops WHERE id <= ?', (int(upto_id),))

    # --- ☆ 出站通道待发库（channel_outbox）☆ ---
    # 通道打不通时投递不出去的操作落这里，恢复后按 id 升序补投。**必须按 id
    # 升序取**：先 send_message 拿到 message_id，后续 edit/delete 才有目标，
    # 乱序补投会让编辑落到不存在的消息上。

    async def append_channel_op(self, channel: str, row: Dict[str, Any]) -> int:
        async with self._write() as conn:
            cursor = await conn.execute('''
                INSERT INTO channel_outbox
                    (channel, kind, logical_id, chat_id, payload, seq, created_at, attempts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                str(channel), str(row.get('kind') or ''),
                row.get('logical_id'), row.get('chat_id'),
                str(row.get('payload') or '{}'),
                int(row.get('seq') or 0), float(row.get('created_at') or time.time()),
                int(row.get('attempts') or 0),
            ))
            return int(cursor.lastrowid or 0)

    async def fetch_channel_ops(self, channel: str, limit: int = 1000) -> List[Dict]:
        conn = await self._get_conn()
        cursor = await conn.execute('''
            SELECT id, kind, logical_id, chat_id, payload, seq, created_at, attempts, last_error
            FROM channel_outbox WHERE channel = ?
            ORDER BY id ASC LIMIT ?
        ''', (str(channel), int(limit)))
        return [dict(row) for row in await cursor.fetchall()]

    async def record_channel_op_attempt(self, row_id: int, attempts: int, error: str) -> None:
        async with self._write() as conn:
            await conn.execute(
                'UPDATE channel_outbox SET attempts = ?, last_error = ? WHERE id = ?',
                (int(attempts), str(error or '')[:500], int(row_id)),
            )

    async def deadletter_channel_op(self, channel: str, row: Dict[str, Any], error: str) -> None:
        """把一条待发操作搬进死信表。调用方随后删待发行；这里只负责留档。"""
        async with self._write() as conn:
            await conn.execute('''
                INSERT INTO channel_deadletter
                    (channel, kind, logical_id, chat_id, payload, seq, created_at,
                     attempts, last_error, dead_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                str(channel), str(row.get('kind') or ''),
                row.get('logical_id'), row.get('chat_id'),
                str(row.get('payload') or '{}'),
                int(row.get('seq') or 0), float(row.get('created_at') or time.time()),
                int(row.get('attempts') or 0), str(error or '')[:500], time.time(),
            ))
            # 死信只为事后排查，封顶 2000 行，别让它自己变成第二个无限增长的表。
            await conn.execute('''
                DELETE FROM channel_deadletter WHERE id NOT IN (
                    SELECT id FROM channel_deadletter ORDER BY id DESC LIMIT 2000
                )
            ''')

    async def fetch_channel_deadletters(
        self,
        channel: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict]:
        conn = await self._get_conn()
        if channel:
            cursor = await conn.execute('''
                SELECT * FROM channel_deadletter WHERE channel = ?
                ORDER BY id DESC LIMIT ?
            ''', (str(channel), int(limit)))
        else:
            cursor = await conn.execute(
                'SELECT * FROM channel_deadletter ORDER BY id DESC LIMIT ?',
                (int(limit),),
            )
        return [dict(row) for row in await cursor.fetchall()]

    async def clear_channel_deadletters(self, channel: Optional[str] = None) -> int:
        async with self._write() as conn:
            if channel:
                cursor = await conn.execute(
                    'DELETE FROM channel_deadletter WHERE channel = ?',
                    (str(channel),),
                )
            else:
                cursor = await conn.execute('DELETE FROM channel_deadletter')
            return int(cursor.rowcount or 0)

    async def delete_channel_ops(self, row_ids: List[int]) -> None:
        ids = [int(value) for value in (row_ids or []) if value]
        if not ids:
            return
        async with self._write() as conn:
            await conn.executemany(
                'DELETE FROM channel_outbox WHERE id = ?',
                [(value,) for value in ids],
            )

    async def count_channel_ops(self, channel: str) -> int:
        conn = await self._get_conn()
        cursor = await conn.execute(
            'SELECT COUNT(*) AS total FROM channel_outbox WHERE channel = ?',
            (str(channel),),
        )
        row = await cursor.fetchone()
        return int(row['total'] or 0) if row else 0

    async def purge_stale_channel_ops(
        self,
        channel: str,
        *,
        max_age_seconds: float,
        max_rows: int,
    ) -> int:
        """给待发库封顶：太旧的、超量的一律丢掉，并返回丢了多少条。

        没有上限的话，一台长期连不上 Telegram 的机器会把这张表涨到几十万行，
        而三天前某轮对话的流式编辑补发过去只是噪音。
        """
        removed = 0
        async with self._write() as conn:
            cutoff = time.time() - max(60.0, float(max_age_seconds))
            cursor = await conn.execute(
                'DELETE FROM channel_outbox WHERE channel = ? AND created_at < ?',
                (str(channel), cutoff),
            )
            removed += int(cursor.rowcount or 0)
            cursor = await conn.execute('''
                DELETE FROM channel_outbox WHERE channel = ? AND id NOT IN (
                    SELECT id FROM channel_outbox WHERE channel = ?
                    ORDER BY id DESC LIMIT ?
                )
            ''', (str(channel), str(channel), max(1, int(max_rows))))
            removed += int(cursor.rowcount or 0)
        return removed
