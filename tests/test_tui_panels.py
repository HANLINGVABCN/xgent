"""Tests for modern dark TUI modals, command palette, model picker, settings, search & usage."""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.data_structures import Point
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import DummyOutput

from xgent_app import cli_tui
from xgent_app.cli_render import Palette
from xgent_app.tui_panels import (
    CommandPalettePanel,
    GlobalSearchPanel,
    ModelPickerPanel,
    PanelHost,
    QuickSettingsPanel,
    UsageDashboardPanel,
    _bar,
    _fmt_cost,
    _fmt_tokens,
    build_rounded_modal,
)


class _FakeApp:
    def __init__(self, columns=120, rows=32):
        self.output = SimpleNamespace(get_size=lambda: SimpleNamespace(columns=columns, rows=rows))
        self.focused = []
        self.layout = SimpleNamespace(focus=lambda target: self.focused.append(target))
        self.tasks = []
        self.invalidated = 0

    def invalidate(self):
        self.invalidated += 1

    def create_background_task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task


def _collect_controls(container):
    from prompt_toolkit.layout.controls import FormattedTextControl
    found = []
    seen = set()

    def walk(node):
        if node is None or id(node) in seen:
            return
        seen.add(id(node))
        if hasattr(node, 'content') and isinstance(node.content, FormattedTextControl):
            found.append(node.content)
        if hasattr(node, '__pt_container__'):
            walk(node.__pt_container__())
        for attr in ('body', 'content', 'container'):
            child = getattr(node, attr, None)
            if child is not None and child is not node:
                walk(child)
        for attr in ('children', 'floats', 'get_children'):
            child = getattr(node, attr, None)
            if callable(child):
                for item in child():
                    walk(item)
            elif isinstance(child, (list, tuple)):
                for item in child:
                    walk(item)

    walk(container)
    return found


def _fragments_of(control):
    text = control.text
    return text() if callable(text) else text


class TuiDarkStyleAndHelpersTests(unittest.TestCase):
    def test_dark_modal_style_overrides_default_white_dialog(self):
        styles = cli_tui._TUI_STYLE_DICT
        for key in ('dialog', 'dialog.body', 'modal', 'modal.body', 'modal.border', 'button', 'button.focused', 'text-area', 'shadow'):
            self.assertIn(key, styles)
            self.assertIn('bg:#', styles[key], f'{key} must set an explicit dark background')

    def test_rounded_modal_renders_unicode_rounded_corners(self):
        from prompt_toolkit.layout import Window
        from prompt_toolkit.layout.controls import FormattedTextControl

        modal = build_rounded_modal('测试弹窗', Window(FormattedTextControl([('class:panel.item', '正文')])), width=50, subtitle='Ctrl+K')
        controls = _collect_controls(modal)
        joined = ''.join(''.join(str(part[1]) for part in _fragments_of(ctrl) if isinstance(part, tuple)) for ctrl in controls)
        self.assertIn('╭─', joined)
        self.assertIn('测试弹窗', joined)
        self.assertIn('Ctrl+K', joined)
        self.assertIn('╰', joined)
        self.assertIn('╯', joined)

    def test_usage_format_helpers(self):
        self.assertEqual('1.50M', _fmt_tokens(1_500_000))
        self.assertEqual('12.3k', _fmt_tokens(12_300))
        self.assertEqual('42', _fmt_tokens(42))
        self.assertEqual('未定价', _fmt_cost(None))
        self.assertEqual('$0.0025', _fmt_cost(0.0025))
        self.assertEqual('$1.25', _fmt_cost(1.25))
        self.assertEqual(10, len(_bar(0.5, 10)))
        self.assertTrue(_bar(1.0, 8).startswith('████████'))


class TuiPanelsBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_palette_filters_and_executes_action(self):
        app = _FakeApp()
        body = SimpleNamespace(floats=[])
        restored = []
        triggered = []
        commands = []
        host = PanelHost(lambda: app, lambda: body, lambda: restored.append(True))

        panel = CommandPalettePanel(
            host,
            lambda: [
                {'title': '切换对话模型', 'desc': '打开模型选择器', 'shortcut': 'F7', 'action': lambda: triggered.append('models')},
                {'title': '/status', 'desc': '查看运行状态', 'shortcut': '', 'command': '/status'},
            ],
            lambda cmd: commands.append(cmd),
        )
        host.open_panel(panel)
        self.assertTrue(panel.active)
        self.assertEqual(1, len(body.floats))

        panel._search.text = 'status'
        self.assertEqual(1, len(panel._filtered()))
        panel._execute_selected()
        self.assertFalse(panel.active)
        self.assertEqual(['/status'], commands)
        self.assertTrue(restored)

        # Open again and double-click first item
        host.open_panel(panel)
        ctrls = _collect_controls(body.floats[-1].content)
        list_frags = []
        for ctrl in ctrls:
            frags = _fragments_of(ctrl)
            if any(isinstance(f, tuple) and '切换对话模型' in str(f[1]) for f in frags):
                list_frags = frags
                break
        handler = next(f[2] for f in list_frags if len(f) == 3 and '切换对话模型' in str(f[1]))
        left_up = MouseEvent(Point(0, 0), MouseEventType.MOUSE_UP, MouseButton.LEFT, frozenset())
        with patch('xgent_app.tui_panels.time.monotonic', side_effect=[10.0, 10.2]):
            handler(left_up)
            self.assertEqual([], triggered)
            handler(left_up)
        self.assertEqual(['models'], triggered)
        self.assertFalse(panel.active)

    async def test_model_picker_loads_filters_and_switches_model(self):
        app = _FakeApp()
        body = SimpleNamespace(floats=[])
        flashes = []
        selected = []
        host = PanelHost(lambda: app, lambda: body, lambda: None, flashes.append)

        async def list_models():
            return {
                'items': [
                    {'provider': 'provA', 'model': 'gemini-3.8-flash'},
                    {'provider': 'provB', 'model': 'claude-sonnet'},
                ],
                'current': {
                    'chat': {'provider': 'provA', 'model': 'gemini-3.8-flash'},
                    'media': {'provider': 'provA', 'model': 'gemini-3.1-flash-image'},
                },
            }

        async def select_model(target, prov, model):
            selected.append((target, prov, model))

        hooks = SimpleNamespace(list_models=list_models, select_model=select_model)
        panel = ModelPickerPanel(host, hooks)
        host.open_panel(panel, 'chat')
        await asyncio.gather(*app.tasks)
        app.tasks.clear()

        self.assertEqual(2, len(panel._filtered()))
        panel._search.text = 'claude'
        self.assertEqual(1, len(panel._filtered()))
        panel._choose_selected()
        await asyncio.gather(*app.tasks)

        self.assertEqual([('chat', 'provB', 'claude-sonnet')], selected)
        self.assertFalse(panel.active)
        self.assertTrue(any('claude-sonnet' in msg for msg in flashes))

    async def test_quick_settings_toggles_remote_and_local_options(self):
        app = _FakeApp()
        body = SimpleNamespace(floats=[])
        writes = []
        local_state = {'mouse': True}
        host = PanelHost(lambda: app, lambda: body, lambda: None)

        state_values = {
            'agent_mode': False,
            'thinking_level': 'low',
            'stream_mode': True,
            'agent_call_mode': 'toolcall',
            'global_depth': 30,
            'agent_max_iterations': 25,
            'auto_retry_enabled': True,
        }

        async def read_settings():
            return {'values': dict(state_values), 'options': {}}

        async def write_setting(key, value):
            writes.append((key, value))
            state_values[key] = value
            return {'values': dict(state_values), 'options': {}}

        hooks = SimpleNamespace(read_settings=read_settings, write_setting=write_setting)
        panel = QuickSettingsPanel(
            host,
            hooks,
            {
                'get_mouse': lambda: local_state['mouse'],
                'toggle_mouse': lambda: local_state.__setitem__('mouse', not local_state['mouse']),
            },
        )
        host.open_panel(panel)
        await asyncio.gather(*app.tasks)
        app.tasks.clear()

        # Toggle agent_mode (row 0)
        panel.index = 0
        panel._activate(1)
        await asyncio.gather(*app.tasks)
        app.tasks.clear()
        self.assertEqual([('agent_mode', True)], writes)

        # Cycle thinking_level (row 1: low -> medium)
        panel.index = 1
        panel._activate(1)
        await asyncio.gather(*app.tasks)
        app.tasks.clear()
        self.assertEqual(('thinking_level', 'medium'), writes[-1])

        # Local mouse toggle
        mouse_idx = next(i for i, r in enumerate(panel._rows()) if r['id'] == '_mouse')
        panel.index = mouse_idx
        panel._activate(1)
        self.assertFalse(local_state['mouse'])

    async def test_global_search_opens_matching_conversation_and_restores_archived(self):
        app = _FakeApp()
        body = SimpleNamespace(floats=[])
        managed = []
        flashes = []
        host = PanelHost(lambda: app, lambda: body, lambda: None, flashes.append)

        async def search_history(params):
            return {
                'items': [
                    {
                        'conversation_id': 'cid-arch',
                        'conversation_name': '归档研究笔记',
                        'archived': 1,
                        'role': 'assistant',
                        'snippet': '这是关于量子计算的关键段落',
                        'timestamp': 1700000000,
                    }
                ]
            }

        async def manage_conversation(action, cid=None, name=None):
            managed.append((action, cid, name))

        hooks = SimpleNamespace(search_history=search_history, manage_conversation=manage_conversation)
        panel = GlobalSearchPanel(host, hooks)
        host.open_panel(panel)
        panel._search.text = '量子计算'
        panel._schedule_search(immediate=True)
        await asyncio.gather(*app.tasks, return_exceptions=True)
        app.tasks.clear()

        self.assertEqual(1, len(panel._items))
        panel._open_selected()
        await asyncio.gather(*app.tasks)

        self.assertEqual([('restore_open', 'cid-arch', None)], managed)
        self.assertFalse(panel.active)
        self.assertTrue(any('归档研究笔记' in msg for msg in flashes))

    async def test_usage_dashboard_renders_summary_and_bars(self):
        app = _FakeApp()
        body = SimpleNamespace(floats=[])
        copied = []
        host = PanelHost(lambda: app, lambda: body, lambda: None)

        async def read_usage(rng):
            return {
                'summary': {'count': 12, 'input': 80000, 'output': 20000, 'cached': 40000, 'total': 100000, 'cost': 0.35},
                'per_model': [
                    {'model': 'gemini-3.8-flash', 'count': 10, 'total': 80000, 'share': 0.8, 'cost': 0.2},
                    {'model': 'claude-sonnet', 'count': 2, 'total': 20000, 'share': 0.2, 'cost': 0.15},
                ],
                'days': [{'day': '2026-12-21', 'total': 40000}, {'day': '2026-12-22', 'total': 60000}],
            }

        hooks = SimpleNamespace(read_usage=read_usage)
        panel = UsageDashboardPanel(host, hooks, lambda txt, what: copied.append((what, txt)))
        host.open_panel(panel)
        await asyncio.gather(*app.tasks)

        report = panel._plain_report()
        self.assertIn('100.0k', report)
        self.assertIn('$0.35', report)
        self.assertIn('gemini-3.8-flash', report)

    async def test_run_tui_opens_and_closes_palette_via_shortcuts(self):
        screen = cli_tui.PtScreen(Palette(False))

        async def _dispatch(_text):
            return False

        async def _manage(_action, _cid=None, _name=None):
            return {'ok': True}

        hooks = cli_tui.TuiHooks(
            dispatch=_dispatch,
            manage_conversation=_manage,
            conversation=lambda: {'conversation_id': 'c1', 'name': '主对话'},
            conversation_items=lambda: [{'id': 'c1', 'name': '主对话', 'archived': 0}],
            command_names=lambda: ['start', 'status'],
            describe_command=lambda name: f'说明 {name}',
        )

        with create_pipe_input() as pipe:
            from prompt_toolkit.application import Application
            orig_init = Application.__init__

            def patched_init(self_app, *args, **kwargs):
                kwargs['input'] = pipe
                kwargs['output'] = DummyOutput()
                return orig_init(self_app, *args, **kwargs)

            with patch.object(Application, '__init__', patched_init):
                task = asyncio.create_task(cli_tui.run_tui(screen, hooks))
                await asyncio.sleep(0.15)
                # Ctrl+K opens Command Palette, Esc closes it, Ctrl+D exits cleanly
                pipe.send_text('\x0b')
                await asyncio.sleep(0.1)
                pipe.send_text('\x1b')
                await asyncio.sleep(0.1)
                pipe.send_text('\x04')
                await asyncio.wait_for(task, timeout=5)

    async def test_ctrl_k_and_ctrl_f_preserve_emacs_editing_in_modals_and_mid_line(self):
        screen = cli_tui.PtScreen(Palette(False))
        captured_app = []

        async def _dispatch(_text):
            return False

        async def _manage(_action, _cid=None, _name=None):
            return {'ok': True}

        async def _search(_params):
            return {'items': []}

        hooks = cli_tui.TuiHooks(
            dispatch=_dispatch,
            manage_conversation=_manage,
            search_history=_search,
            conversation=lambda: {'conversation_id': 'c1', 'name': '主对话'},
            conversation_items=lambda: [{'id': 'c1', 'name': '主对话', 'archived': 0}],
            command_names=lambda: ['start', 'status'],
            describe_command=lambda name: f'说明 {name}',
        )

        with create_pipe_input() as pipe:
            from prompt_toolkit.application import Application
            orig_init = Application.__init__

            def patched_init(self_app, *args, **kwargs):
                kwargs['input'] = pipe
                kwargs['output'] = DummyOutput()
                captured_app.append(self_app)
                return orig_init(self_app, *args, **kwargs)

            with patch.object(Application, '__init__', patched_init):
                task = asyncio.create_task(cli_tui.run_tui(screen, hooks))
                await asyncio.sleep(0.15)
                app = captured_app[0]
                main_buf = app.current_buffer

                async def _wait(pred, timeout=4.0):
                    for _ in range(int(timeout / 0.05)):
                        if pred():
                            return
                        await asyncio.sleep(0.05)
                    self.fail('Timed out waiting for expected TUI focus/buffer state')

                # Main input: Ctrl+A then Ctrl+F moves cursor forward; Ctrl+K kills to EOL (does not open palette)
                pipe.send_text('abcd\x01\x06\x0b')
                await _wait(lambda: main_buf.text == 'a')
                self.assertIs(app.current_buffer, main_buf)

                # Cursor at EOL: Ctrl+K opens Command Palette, Esc closes it back to main_buf
                pipe.send_text('\x0b')
                await _wait(lambda: app.current_buffer is not main_buf)
                self.assertEqual('palette-search', app.current_buffer.name)
                pipe.send_text('\x1b')
                await _wait(lambda: app.current_buffer is main_buf)

                # Cursor at EOL: Ctrl+F opens Global Search, Esc closes it back to main_buf
                pipe.send_text('\x06')
                await _wait(lambda: app.current_buffer is not main_buf)
                pipe.send_text('\x1b')
                await _wait(lambda: app.current_buffer is main_buf)

                # Inside F4 ConversationPanel search input: Ctrl+A Ctrl+F Ctrl+K preserves Emacs editing
                await asyncio.sleep(0.1)
                pipe.send_text('\x1bOS')  # F4
                await _wait(lambda: app.current_buffer is not main_buf)
                await asyncio.sleep(0.1)
                pipe.send_text('\x1b[Z')  # Shift+Tab -> conversation-search
                await _wait(lambda: app.current_buffer.name == 'conversation-search')
                pipe.send_text('abc\x01\x06\x0b')
                await _wait(lambda: app.current_buffer.text == 'a')
                self.assertEqual('conversation-search', app.current_buffer.name)

                # Close modal and exit cleanly
                pipe.send_text('\x1b')
                await _wait(lambda: app.current_buffer is main_buf)
                main_buf.reset()
                pipe.send_text('\x04')
                await asyncio.wait_for(task, timeout=5)

    async def test_mermaid_streaming_never_leaks_raw_source_in_tui(self):
        from xgent_app.telegram_markdown import markdown_to_telegram_html
        from xgent_app.visual_pages import collapse_mermaid_plain

        renderer = cli_tui.TuiMessageRenderer(Palette(False), 100)
        samples = [
            "前面说明\n\n```mer",
            "前面说明\n\n```mermaid\n",
            "前面说明\n\n```mermaid\ngraph TD\n    A[开始节点] --> B[中间节点]",
            "前面说明\n\n~~~mermaid\nsequenceDiagram\n    Alice->>Bob: 你好",
            "前面说明\n\n````mermaid\ngraph LR\n    X --> Y",
        ]
        for raw in samples:
            html_live = markdown_to_telegram_html(raw, generating=True)
            self.assertNotIn("A[开始节点]", html_live)
            self.assertNotIn("Alice-&gt;&gt;Bob", html_live)
            self.assertNotIn("X --&gt; Y", html_live)
            self.assertIn("生成中…", html_live)
            lines = renderer.render_text(html_live, "HTML")
            joined = "\n".join(lines)
            self.assertIn("[Mermaid]", joined)
            self.assertIn("生成中…", joined)
            self.assertNotIn("开始节点", joined)
            self.assertNotIn("Alice->>Bob", joined)
            self.assertNotIn("X --> Y", joined)

        # Completed block + trailing streaming block: first stays folded, second shows pending
        mixed = (
            "双图：\n\n```mermaid\ngraph TD\nA --> B\n```\n\n"
            "```mermaid\nsequenceDiagram\nUser->>Bot: 正在画"
        )
        html_mixed = markdown_to_telegram_html(mixed, generating=True)
        self.assertIn("A --&gt; B", html_mixed)
        self.assertNotIn("正在画", html_mixed)
        tui_mixed = "\n".join(renderer.render_text(html_mixed, "HTML"))
        self.assertIn("/open 打开", tui_mixed)
        self.assertIn("生成中…", tui_mixed)
        self.assertNotIn("正在画", tui_mixed)

        # Plain display summary also collapses streaming mermaid for length checks
        plain = collapse_mermaid_plain(samples[2], generating=True)
        self.assertIn("生成中…", plain)
        self.assertNotIn("开始节点", plain)

    async def test_tui_input_click_focus_blinking_beam_and_right_click_paste(self):
        from prompt_toolkit.cursor_shapes import CursorShape
        from prompt_toolkit.application import Application

        screen = cli_tui.PtScreen(Palette(False))
        screen.print_block(["  第一行正文", "  第二行正文"], message_id=1)
        captured_app = []
        submitted_texts = []

        async def _dispatch(text):
            submitted_texts.append(text)
            return False

        hooks = cli_tui.TuiHooks(dispatch=_dispatch)

        with create_pipe_input() as pipe:
            orig_init = Application.__init__

            def patched_init(self_app, *args, **kwargs):
                kwargs['input'] = pipe
                kwargs['output'] = DummyOutput()
                captured_app.append((self_app, kwargs.get('cursor')))
                return orig_init(self_app, *args, **kwargs)

            with (
                patch.object(Application, '__init__', patched_init),
                patch.object(cli_tui, 'read_from_clipboard', return_value='粘贴自剪贴板的中文内容'),
            ):
                task = asyncio.create_task(cli_tui.run_tui(screen, hooks))
                await asyncio.sleep(0.15)
                app, cursor_shape = captured_app[0]
                self.assertEqual(CursorShape.BLINKING_BEAM, cursor_shape)

                # Find output and input controls; click output area to move focus away from input
                input_ctrl = next(
                    c for c in app.layout.find_all_controls()
                    if type(c).__name__ == '_InputBufferControl'
                )
                output_ctrl = next(
                    c for c in app.layout.find_all_controls()
                    if type(c).__name__ == '_OutputControl'
                )
                left_down = MouseEvent(Point(0, 0), MouseEventType.MOUSE_DOWN, MouseButton.LEFT, frozenset())
                left_up = MouseEvent(Point(0, 0), MouseEventType.MOUSE_UP, MouseButton.LEFT, frozenset())
                output_ctrl.mouse_handler(left_down)
                output_ctrl.mouse_handler(left_up)
                self.assertIs(app.layout.current_control, output_ctrl)

                # Click left button on input_window control -> focuses input_window immediately
                input_ctrl.mouse_handler(left_down)
                input_ctrl.mouse_handler(left_up)
                self.assertIs(app.layout.current_control, input_ctrl)

                # Right-click paste inside input_window (simulate X10/SGR where MOUSE_UP button may be UNKNOWN)
                right_down = MouseEvent(Point(0, 0), MouseEventType.MOUSE_DOWN, MouseButton.RIGHT, frozenset())
                unknown_up = MouseEvent(Point(0, 0), MouseEventType.MOUSE_UP, MouseButton.UNKNOWN, frozenset())
                input_ctrl.mouse_handler(right_down)
                input_ctrl.mouse_handler(unknown_up)
                await asyncio.sleep(0.15)
                self.assertEqual('粘贴自剪贴板的中文内容', input_ctrl.buffer.text)

                # Right-click inside output_window also focuses input and pastes
                output_ctrl.mouse_handler(left_down)
                output_ctrl.mouse_handler(left_up)
                self.assertIs(app.layout.current_control, output_ctrl)
                output_ctrl.mouse_handler(right_down)
                output_ctrl.mouse_handler(unknown_up)
                await asyncio.sleep(0.15)
                self.assertIs(app.layout.current_control, input_ctrl)
                self.assertEqual('粘贴自剪贴板的中文内容粘贴自剪贴板的中文内容', input_ctrl.buffer.text)

                # Clear and exit cleanly
                input_ctrl.buffer.reset()
                pipe.send_text('\x04')
                await asyncio.wait_for(task, timeout=5)
