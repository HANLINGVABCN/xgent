from pathlib import Path
from unittest.mock import patch
from tests.compression_request_probe import CompressionHarness
from xgent_app.workbench import Workbench, WorkbenchError


async def documents(bot, root):
    async with CompressionHarness(bot, root) as h:
        base = Path(root)
        for key, folder in [('SKILL_PUBLIC_DIR', 'public'), ('SKILL_PRIVATE_DIR', 'private'), ('MEMORY_DIR', 'memory')]:
            (base / folder).mkdir(exist_ok=True)
            h.stack.enter_context(patch.object(bot, key, str(base / folder)))
        wb = Workbench(vars(bot))
        created = await wb.handle('POST', 'skills/create', {'slug': 'test-skill'})
        item = created['item']
        assert item['path'] == 'private/test-skill/SKILL.md' and item['state'] == 'disabled'
        assert (base / 'private' / 'test-skill' / 'scripts').is_dir()

        src1 = '---\nname: test-skill\ndescription: 简介专用唯一词\nversion: 1.0.0\n---\n\n# 详情\n'
        item = (await wb.handle('POST', 'skills/update', {'path': item['path'], 'revision': item['revision'], 'content': src1}))['item']
        assert item['summary'] == '简介专用唯一词'
        await wb.handle('POST', 'skills/state', {'path': item['path'], 'state': 'hidden'})
        old = item['path']
        item = (await wb.handle('POST', 'skills/rename', {'path': old, 'revision': item['revision'], 'name': 'renamed-skill'}))['item']
        assert item['path'] == 'private/renamed-skill/SKILL.md' and item['state'] == 'hidden'
        assert item['path'] in bot.get_hidden_skills() and old not in bot.get_hidden_skills()
        assert '简介专用唯一词' not in bot.build_skill_prompt_section()
        await wb.handle('POST', 'skills/state', {'path': item['path'], 'state': 'enabled'})
        assert '简介专用唯一词' in bot.build_skill_prompt_section()

        src2 = '---\nname: renamed-skill\ndescription: 新的简介\n---\n\n正文尾部\n'
        current = (await wb.handle('POST', 'skills/update', {'path': item['path'], 'revision': item['revision'], 'content': src2}))['item']
        assert current['content'] == src2
        try:
            await wb.handle('POST', 'skills/update', {'path': item['path'], 'revision': item['revision'], 'content': 'stale'})
            raise AssertionError('overwrote a newer revision')
        except WorkbenchError as exc:
            assert exc.status == 409

        # Pure FTS5 structured memories via Workbench
        mem = (await wb.handle('POST', 'memories/structured_upsert', {
            'key': 'shared_fact', 'content': '记忆只在此处共享', 'scope': 'global', 'pinned': True,
        }))['item']
        assert '记忆只在此处共享' in bot.build_memory_prompt_section()
        assert not await h.db.get_conversation_messages()
        listed = await wb.handle('GET', 'memories', {})
        assert any(it['id'] == mem['id'] for it in listed['items'])
        try:
            await wb.handle('POST', 'memories/structured_delete', {'id': mem['id']})
            raise AssertionError('deletion without confirmation')
        except WorkbenchError:
            pass
        await wb.handle('POST', 'memories/structured_delete', {'id': mem['id'], 'confirm': True})
        assert '记忆只在此处共享' not in bot.build_memory_prompt_section()

        await wb.handle('POST', 'skills/delete', {'path': current['path'], 'revision': current['revision'], 'confirm': True})
        assert not (base / 'private' / 'renamed-skill').exists()
        assert current['path'] not in bot.get_disabled_skills() | bot.get_hidden_skills()
        return {'blank_created': True, 'parts_and_source': True, 'rename_keeps_state': True, 'memory_shared_not_chat': True, 'safe_delete': True}


async def source_search(bot, root):
    async with CompressionHarness(bot, root) as h:
        manager = bot.get_conversations()
        a = (await manager.state())['current_chat_id']
        await bot.GlobalRecorder.record_user_message('这段历史里有雾蓝关键词')
        b = (await manager.manage('create', name='当前 B'))['conversation_id']
        await manager.manage('archive', a)
        wb = Workbench(vars(bot))
        found = await wb.handle('GET', 'conversations/search', {'q': '雾蓝'})
        assert len(found['items']) == 1 and found['items'][0]['id'] == a and found['items'][0]['archived']
        assert '雾蓝' in found['items'][0]['snippet']
        assert (await manager.state())['current_chat_id'] == b
        return {'history_searched': True, 'archived_included': True, 'selection_kept': True}
