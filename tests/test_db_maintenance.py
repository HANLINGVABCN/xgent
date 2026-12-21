"""Tests for safe ephemeral DB table pruning and trigger_tasks index."""
import time
import unittest

from tests import test_conversations as base_tests
from xgent_app.web_access import WebAccess


class EphemeralPruningTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base_tests.ConversationTests.asyncSetUp
    asyncTearDown = base_tests.ConversationTests.asyncTearDown

    async def test_prune_ephemeral_tables_keeps_active_and_blocked_rows(self):
        access = WebAccess(lambda: self._db_coro())
        await access.initialize()
        now = time.time()
        old_8d = now - 8 * 86400
        old_40d = now - 40 * 86400
        recent = now - 60

        async with self.db._transaction() as conn:
            # 1 active session + 1 revoked session + 1 expired >7d session + 1 recently expired (2d)
            await conn.executemany(
                'INSERT INTO web_login_sessions VALUES(?,?,?,?,?,?,?,?,?)',
                [
                    ('s-active', 'd1', '1.1.1.1', 'ua', recent, recent, now + 3600, 0, 'k1'),
                    ('s-revoked', 'd2', '1.1.1.2', 'ua', recent, recent, now + 3600, 1, 'k1'),
                    ('s-old-exp', 'd3', '1.1.1.3', 'ua', old_40d, old_40d, old_8d, 0, 'k1'),
                    ('s-recent-exp', 'd4', '1.1.1.4', 'ua', old_8d, old_8d, now - 2 * 86400, 0, 'k1'),
                ],
            )
            await conn.executemany(
                'INSERT INTO web_session_migrations VALUES(?,?)',
                [('tok-keep', 's-active'), ('tok-drop', 's-revoked')],
            )
            # 1 clean stale client (prune), 1 blocked stale client (keep), 1 failure-history stale client (keep), 1 recent clean client (keep)
            await conn.executemany(
                'INSERT INTO web_access_clients VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                [
                    ('ip', '10.0.0.1', 1, 0, 0, 0, 0, '', old_40d, old_40d, '10.0.0.1', 'ua'),
                    ('ip', '10.0.0.2', 5, 5, 5, 0, 1, 'banned', old_40d, old_40d, '10.0.0.2', 'ua'),
                    ('ip', '10.0.0.3', 2, 1, 0, 0, 0, '', old_40d, old_40d, '10.0.0.3', 'ua'),
                    ('ip', '10.0.0.4', 1, 0, 0, 0, 0, '', recent, recent, '10.0.0.4', 'ua'),
                ],
            )
            # 1 old completed queue row (prune), 1 old pending queue row (keep), 1 recent completed queue row (keep)
            await conn.executemany(
                'INSERT INTO message_queue(id,request_key,conversation_id,generation,text,origin,source_instance,'
                'dispatch_instance,chat_id,status,reason,revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                [
                    ('q-old-done', 'rk1', 'global_memory', 0, 'done', 'web', 'i1', 'i1', 1, 'completed', '', 1, old_40d, old_40d),
                    ('q-old-pend', 'rk2', 'global_memory', 0, 'pend', 'web', 'i1', 'i1', 1, 'pending', '', 1, old_40d, old_40d),
                    ('q-new-done', 'rk3', 'global_memory', 0, 'done2', 'web', 'i1', 'i1', 1, 'completed', '', 1, recent, recent),
                ],
            )
            # 1 old mutation request (prune) + 1 recent mutation request (keep)
            await conn.executemany(
                'INSERT INTO conversation_mutation_requests(request_id,operation,conversation_id,response,created_at) VALUES(?,?,?,?,?)',
                [
                    ('m-old', 'create_web', 'global_memory', '{}', old_8d),
                    ('m-new', 'create_web', 'global_memory', '{}', recent),
                ],
            )

        counts = await self.db.prune_ephemeral_tables(now=now)
        self.assertEqual(
            {'sessions': 2, 'session_migrations': 1, 'clients': 1, 'queue': 1, 'mutations': 1},
            counts,
        )

        conn = await self.db._get_conn()
        sessions = {r[0] for r in await (await conn.execute('SELECT id FROM web_login_sessions')).fetchall()}
        self.assertEqual({'s-active', 's-recent-exp'}, sessions)
        migs = {r[0] for r in await (await conn.execute('SELECT token_hash FROM web_session_migrations')).fetchall()}
        self.assertEqual({'tok-keep'}, migs)
        clients = {r[0] for r in await (await conn.execute('SELECT id FROM web_access_clients')).fetchall()}
        self.assertEqual({'10.0.0.2', '10.0.0.3', '10.0.0.4'}, clients)
        queue_ids = {r[0] for r in await (await conn.execute('SELECT id FROM message_queue')).fetchall()}
        self.assertEqual({'q-old-pend', 'q-new-done'}, queue_ids)
        mut_ids = {r[0] for r in await (await conn.execute('SELECT request_id FROM conversation_mutation_requests')).fetchall()}
        self.assertEqual({'m-new'}, mut_ids)
        # Verify trigger_tasks created_at index and active message activity index exist.
        indexes = {r[0] for r in await (await conn.execute("SELECT name FROM sqlite_master WHERE type='index'")).fetchall()}
        self.assertIn('idx_trigger_tasks_created', indexes)
        self.assertIn('idx_global_active_activity', indexes)

    async def _db_coro(self):
        return self.db
