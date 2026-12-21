"""Telegram stale-button acknowledgements and named command/menu cards."""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.attachment_request_probe import Harness
from tests.test_compression_token_usage import TelegramProbe
from tests.test_thinking_params import run_in_app
from xgent_app.conversations import (
    ConversationChanged, ConversationScope, bind_conversation, conversation_labelled_text,
)
from xgent_app.web_bridge import build_web_command_objects


STALE_TEXT = '这个按钮属于另一会话或旧上下文，请切回原会话并重新打开菜单。'


async def stale_callback_probe(bot, directory, mode):
    async with Harness(bot, directory) as h:
        manager = bot.get_conversations()
        original = await manager.resolve()
        if mode == 'clear':
            await h.db.clear_all_conversation_memory()
        elif mode != 'valid':
            await manager.manage('create', name='B')
        selected = await manager.resolve()
        query = SimpleNamespace(data=f'cv:{original.generation}:act_main_menu',
                                answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock()))
        update = SimpleNamespace(callback_query=query, message=None,
                                 effective_chat=SimpleNamespace(id=1), effective_user=SimpleNamespace(id=1))
        telegram = TelegramProbe(h.db)
        context = SimpleNamespace(bot=telegram)
        with bind_conversation(selected):
            before = await h.db.get_display_history(1000)
            before_state = await manager.state()
            if mode == 'global_handler':
                context.error = ConversationChanged(STALE_TEXT)
                await bot.global_error_handler(update, context)
            else:
                with patch.object(bot, 'get_web_outbox', return_value=h.outbox), \
                     patch.object(bot, 'get_web_real_bot', return_value=telegram):
                    await bot.mirror_to_web(bot.handle_button_click)(update, context)
            after = await h.db.get_display_history(1000)
            return {'answers': [{'args': list(call.args), 'kwargs': call.kwargs}
                                for call in query.answer.await_args_list],
                    'edits': query.message.edit_text.await_count,
                    'chat_sends': telegram.sent,
                    'history_unchanged': list(before) == list(after),
                    'state_unchanged': before_state == await manager.state(),
                    'frames': h.drain_frames()}


async def unauthorized_menu_probe(bot, directory, unused=None):
    async with Harness(bot, directory) as h:
        telegram = TelegramProbe(h.db)
        update = SimpleNamespace(message=telegram.message('/start'), callback_query=None,
                                 effective_chat=SimpleNamespace(id=2), effective_user=SimpleNamespace(id=2))
        context = SimpleNamespace(bot=telegram)
        action = AsyncMock()
        async def deny(*_):
            await context.bot.send_message(chat_id=2, text='没有访问权限')
            return False
        with patch.object(bot, 'check_authorized_user_middleware', deny), \
             patch.object(bot, 'get_web_outbox', return_value=h.outbox), \
             patch.object(bot, 'get_web_real_bot', return_value=telegram):
            await bot.mirror_to_web(action)(update, context)
        return {'sent': telegram.sent, 'called': action.await_count, 'frames': h.drain_frames()}


async def named_menu_probe(bot, directory, surface):
    async with Harness(bot, directory) as h:
        manager = bot.get_conversations()
        original = (await manager.manage('create', name='洛溪，在不在 <&>'))['conversation_id']
        telegram = TelegramProbe(h.db)
        bridge = None
        if surface == 'web':
            update, context, bridge = build_web_command_objects(1, h.outbox, '/start', telegram)
        else:
            message = telegram.message('/start')
            update = SimpleNamespace(message=message, callback_query=None,
                                     effective_chat=SimpleNamespace(id=1), effective_user=SimpleNamespace(id=1))
            context = SimpleNamespace(bot=telegram)
        try:
            with bind_conversation(await manager.resolve(original)):
                with patch.object(bot, 'get_web_outbox', return_value=h.outbox), \
                     patch.object(bot, 'get_web_real_bot', return_value=telegram):
                    if surface == 'web':
                        async with bot.ui_operation(capture_text=True):
                            await bot.cmd_start(update, context)
                    else:
                        await bot.mirror_to_web(bot.cmd_start)(update, context)
                if bridge is not None:
                    assert await bridge.flush_telegram(timeout=5)
                history = await h.db.get_display_history(1000)
            return {'sent': telegram.sent, 'frames': h.drain_frames(), 'history': list(history),
                    'id': original, 'model_called': bool(h.requests)}
        finally:
            if bridge is not None and bridge._local_channel is not None:
                await bridge._local_channel.aclose()


async def telegram_shell_isolation_probe(bot, directory, unused=None):
    async with Harness(bot, directory) as h:
        manager = bot.get_conversations()
        original = (await manager.resolve()).conversation_id
        class Native(TelegramProbe):
            def __init__(self, database):
                super().__init__(database)
                self.edits = []
            async def edit_message_text(self, text, **kwargs):
                self.edits.append({'text': text, **kwargs})
                return self.message(text)
        native = Native(h.db)
        context = SimpleNamespace(bot=native, args=[], application=None)
        def make_update(text='', data=None, msg=None):
            message = msg or native.message(text)
            query = SimpleNamespace(data=data, answer=AsyncMock(), message=message) if data is not None else None
            return SimpleNamespace(
                message=message if query is None else None,
                callback_query=query,
                effective_chat=SimpleNamespace(id=1),
                effective_user=SimpleNamespace(id=1),
            )
        def first_callback(card, suffix):
            markup = card['reply_markup']
            markup = markup.to_dict() if hasattr(markup, 'to_dict') else markup
            return next(
                button['callback_data']
                for row in markup['inline_keyboard']
                for button in row
                if bot.CallbackDataStore._store.get(button['callback_data'], button['callback_data']).endswith(suffix)
            )
        with patch.object(bot, 'get_web_outbox', return_value=h.outbox), \
             patch.object(bot, 'get_web_real_bot', return_value=native), \
             patch.object(bot, '_web_real_bot', native):
            h.drain_frames()
            # 1. /chats on Telegram stays on Telegram (not persisted to ui_messages / Web).
            await bot.telegram_entry(bot.mirror_to_web(bot.cmd_chats, telegram_only=True))(
                make_update('/chats'), context
            )
            assert native.sent and '对话列表' in native.sent[-1]['text']
            card_msg = native.message('menu')
            # 2. Clicking ➕ 新建会话 creates a new conversation, syncs sidebar state,
            #    edits the card on Telegram, and NEVER pollutes the new conversation's Web history.
            create_cb = first_callback(native.sent[-1], 'conv_create')
            await bot.telegram_entry(bot.mirror_to_web(bot.handle_button_click))(
                make_update(data=create_cb, msg=card_msg), context
            )
            state = await manager.state()
            created = state['telegram_conversation_id']
            assert created and created != original
            assert native.edits and '对话列表' in native.edits[-1]['text']
            # 3. Clicking 🔙 返回 (act_main_menu) and ⚙️ 更多设置 from Telegram also stay on Telegram.
            back_cb = first_callback(native.edits[-1], 'act_main_menu')
            await bot.telegram_entry(bot.mirror_to_web(bot.handle_button_click))(
                make_update(data=back_cb, msg=card_msg), context
            )
            assert 'XGent 已就绪' in native.edits[-1]['text']
            # 4. /start on Telegram stays on Telegram and hides its /start command bubble from Web.
            await bot.telegram_entry(bot.mirror_to_web(bot.cmd_start, telegram_only=True))(
                make_update('/start'), context
            )
            assert 'XGent 已就绪' in native.sent[-1]['text']
            # 5. /new on Telegram creates another clean conversation without polluting Web history.
            await bot.telegram_entry(bot.mirror_to_web(bot.cmd_new_chat, telegram_only=True))(
                make_update('/new 干净电报会话'), context
            )
            second = (await manager.state())['telegram_conversation_id']
            assert second and second not in {original, created}
            frames = h.drain_frames()
            conv_events = [f for f in frames if f.get('type') == 'conversation_state']
            leaked_ui_frames = [
                f for f in frames
                if f.get('type') in {'message', 'edit', 'edit_markup'}
                and any(tok in str(f.get('text', '')) for tok in ('对话列表', 'XGent 已就绪'))
            ]
            # Check history & DB ui_messages for created and second conversations.
            from xgent_app.workbench import Workbench
            wb = Workbench(vars(bot))
            histories = {}
            wb_histories = {}
            ui_counts = {}
            model_contexts = {}
            for cid in (original, created, second):
                with bind_conversation(await manager.resolve(cid)):
                    histories[cid] = list(await h.db.get_display_history(100))
                    wb_histories[cid] = (await wb.history({'limit': 50}))['messages']
                    model_contexts[cid] = await h.db.get_conversation_messages(100)
                cur = await (await h.db._get_conn()).execute(
                    'SELECT COUNT(*) AS n FROM ui_messages WHERE conversation_id=?', (cid,)
                )
                ui_counts[cid] = (await cur.fetchone())['n']
                await cur.close()
            # 6. Legacy already-persisted Telegram shell ui_messages are filtered on read,
            #    while Web /chats and substantive Telegram notices remain visible.
            with bind_conversation(await manager.resolve(second)):
                scope = await manager.resolve(second)
                await h.db.apply_ui_frame(
                    'telegram', 1,
                    {'type': 'message', 'message_id': 9001, 'text': f'🗂 干净电报会话 · {second[:6]}\n对话列表 · 第 1/2 页'},
                    [[{'text': '➕ 新建会话', 'callback_data': 'conv_create', 'button_id': '0:0'}]],
                    generation=scope.generation, create=True, guard='',
                )
                await h.db.apply_ui_frame(
                    'telegram', 1,
                    {'type': 'message', 'message_id': 9002, 'text': '<b>XGent 已就绪</b>\n用户，服务正在运行'},
                    [[{'text': '🔌 提供商', 'callback_data': 'menu_providers', 'button_id': '0:0'}]],
                    generation=scope.generation, create=True, guard='',
                )
                await h.db.apply_ui_frame(
                    'telegram', 1,
                    {'type': 'message', 'message_id': 9003, 'text': '🧹 上下文已重置，历史和附件仍保留。'},
                    [[{'text': '🔌 提供商', 'callback_data': 'menu_providers', 'button_id': '0:0'}]],
                    generation=scope.generation, create=True, guard='',
                )
                await h.db.apply_ui_frame(
                    'web:testproc', 1,
                    {'type': 'message', 'message_id': 9004, 'text': f'🗂 干净电报会话 · {second[:6]}\n对话列表 · 第 1/2 页'},
                    [[{'text': '➕ 新建会话', 'callback_data': 'conv_create', 'button_id': '0:0'}]],
                    generation=scope.generation, create=True, guard='',
                )
                legacy_display = [item.get('content', '') for item in await h.db.get_display_history(100)]
                legacy_wb = [item.get('content', '') for item in (await wb.history({'limit': 50}))['messages']]
            return {
                'conv_events': len(conv_events),
                'leaked_ui_frames': leaked_ui_frames,
                'ui_counts': list(ui_counts.values()),
                'histories_empty': all(len(v) == 0 for v in histories.values()),
                'wb_histories_empty': all(len(v) == 0 for v in wb_histories.values()),
                'model_contexts_empty': all(len(v) == 0 for v in model_contexts.values()),
                'legacy_display': legacy_display,
                'legacy_wb': legacy_wb,
            }


class TelegramConversationControlTests(unittest.TestCase):
    def probe(self, function, argument):
        with tempfile.TemporaryDirectory() as directory:
            return run_in_app(
                'import asyncio\nfrom tests.test_telegram_conversation_controls import ' + function + '\n'
                f'print(json.dumps(asyncio.run({function}(bot, {directory!r}, {argument!r}))))'
            )

    def test_stale_buttons_answer_with_alert_without_side_effects(self):
        for mode in ('switch', 'clear', 'global_handler'):
            with self.subTest(mode=mode):
                result = self.probe('stale_callback_probe', mode)
                self.assertEqual([{'args': [STALE_TEXT], 'kwargs': {'show_alert': True, 'cache_time': 0}}], result['answers'])
                self.assertEqual(0, result['edits'])
                self.assertEqual([], result['chat_sends'])
                self.assertTrue(result['history_unchanged'] and result['state_unchanged'])
                self.assertFalse(any(frame['type'] in {'message', 'edit', 'turn_error'} for frame in result['frames']))

    def test_valid_button_keeps_its_normal_acknowledgement_and_action(self):
        result = self.probe('stale_callback_probe', 'valid')
        self.assertEqual([{'args': [], 'kwargs': {}}], result['answers'])
        self.assertEqual(1, result['edits'])

    def test_telegram_and_web_start_menu_have_single_native_conversation_label(self):
        for surface in ('telegram', 'web'):
            with self.subTest(surface=surface):
                result = self.probe('named_menu_probe', surface)
                menus = [item for item in result['sent'] if 'XGent 已就绪' in item['text']]
                self.assertEqual(1, len(menus))
                prefix = '\n🗂 洛溪，在不在 &lt;&amp;&gt; · ' + result['id'][:6]
                self.assertTrue(menus[0]['text'].endswith(prefix), menus[0]['text'])
                self.assertNotIn('🌐 全局模式', menus[0]['text'])
                self.assertNotIn('💾 记忆系统', menus[0]['text'])
                self.assertEqual(1, menus[0]['text'].count(prefix))
                self.assertEqual('HTML', menus[0]['parse_mode'])
                web = [frame for frame in result['frames'] if 'XGent 已就绪' in str(frame.get('text', ''))]
                self.assertEqual(1, len(web))
                self.assertEqual(result['id'], web[0]['conversation_id'])
                self.assertNotIn(prefix, web[0]['text'])
                self.assertFalse(result['model_called'])

    def test_label_does_not_require_a_model_run_and_keeps_legacy_short_id(self):
        scope = ConversationScope('8e5bca' + '0' * 26, 2, name='洛溪，在不在')
        with bind_conversation(scope):
            expected = '🗂 洛溪，在不在 · 8e5bca\n菜单正文'
            self.assertEqual(expected, conversation_labelled_text('菜单正文', 'HTML'))
            self.assertEqual(expected, conversation_labelled_text(expected, 'HTML'))
            self.assertEqual('x' * 4096, conversation_labelled_text('x' * 4096, 'HTML'))
        with bind_conversation(ConversationScope('global_memory', 0, name='全局记忆')):
            self.assertEqual('🗂 全局记忆 · global\n菜单正文', conversation_labelled_text('菜单正文'))
        self.assertEqual('菜单正文', conversation_labelled_text('菜单正文'))


    def test_unauthorized_menu_does_not_reveal_current_conversation_label(self):
        result = self.probe('unauthorized_menu_probe', None)
        self.assertEqual(0, result['called'])
        self.assertEqual([{'text': '没有访问权限', 'chat_id': 2}], result['sent'])
        self.assertFalse(any(frame.get('text') == '没有访问权限' for frame in result['frames']))

    def test_telegram_shell_menus_stay_on_telegram_and_legacy_cards_are_hidden(self):
        result = self.probe('telegram_shell_isolation_probe', None)
        self.assertGreaterEqual(result['conv_events'], 2)
        self.assertEqual([], result['leaked_ui_frames'])
        self.assertEqual([0, 0, 0], result['ui_counts'])
        self.assertTrue(result['histories_empty'])
        self.assertTrue(result['wb_histories_empty'])
        self.assertTrue(result['model_contexts_empty'])
        for items in (result['legacy_display'], result['legacy_wb']):
            self.assertEqual(2, len(items), items)
            self.assertTrue(any('上下文已重置' in text for text in items), items)
            self.assertTrue(any('对话列表' in text for text in items), items)
            self.assertFalse(any('XGent 已就绪' in text for text in items), items)
