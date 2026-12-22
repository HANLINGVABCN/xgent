"""Small modal conversation manager for the existing prompt_toolkit application."""
from __future__ import annotations

import time


class ConversationPanel:
    _DOUBLE_CLICK_SECONDS = 0.45

    def __init__(self, app, body, hooks, restore_focus, *, on_before_open=None):
        from prompt_toolkit.widgets import TextArea
        self.app, self.body, self.hooks, self.restore_focus = app, body, hooks, restore_focus
        self._on_before_open = on_before_open
        self.active = False
        self.archived = False
        self.index = 0
        self.busy = False
        self.error = ''
        self._float = None
        self._view = 'list'
        self._last_click = (None, 0.0)
        self.search = TextArea(height=1, multiline=False, prompt='搜索 ', name='conversation-search', focus_on_click=True)
        self.search.buffer.on_text_changed += self._filter_changed

    def _filter_changed(self, _):
        self.index = 0
        self._last_click = (None, 0.0)
        self.app().invalidate()

    def items(self):
        query = self.search.text.strip().casefold()
        return [row for row in self.hooks.conversation_items()
                if bool(row.get('archived')) == self.archived
                and query in str(row.get('name') or '新对话').casefold()]

    def selected(self):
        rows = self.items()
        self.index = max(0, min(self.index, len(rows) - 1))
        return rows[self.index] if rows else None

    def _mount(self, title, content, buttons, focus=None, *, subtitle=''):
        from prompt_toolkit.layout.containers import Float
        from prompt_toolkit.key_binding import KeyBindings
        from .tui_panels import build_rounded_modal
        if self._on_before_open is not None and not self.active:
            self._on_before_open()
        kb = KeyBindings()
        @kb.add('escape')
        @kb.add('f4')
        def back(_):
            if self.busy:
                return
            if self._view != 'list':
                self.open()
            else:
                self.close()
        width = max(28, min(76, self.app().output.get_size().columns - 4))
        modal = build_rounded_modal(
            title,
            content,
            buttons,
            width=width,
            key_bindings=kb,
            modal=True,
            subtitle=subtitle,
        )
        if self._float is not None and self._float in self.body().floats:
            self.body().floats.remove(self._float)
        self._float = Float(content=modal)
        self.body().floats.append(self._float)
        self.active = True
        self.app().layout.focus(focus or modal)
        self.app().invalidate()

    def close(self, *, restore_focus=True):
        if self.busy:
            return
        if self._float is not None and self._float in self.body().floats:
            self.body().floats.remove(self._float)
        self._float = None
        self.active = False
        self._last_click = (None, 0.0)
        if restore_focus:
            self.restore_focus()
        self.app().invalidate()

    def open(self):
        if self.busy or self.hooks.manage_conversation is None:
            return
        from prompt_toolkit.layout import HSplit, VSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import D
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from .tui_panels import modal_button, _status_line
        self._view = 'list'
        self.error = ''
        self._last_click = (None, 0.0)
        kb = KeyBindings()
        @kb.add('up')
        def up(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 1)
        @kb.add('down')
        def down(_):
            self._last_click = (None, 0.0)
            self.index = min(max(0, len(self.items()) - 1), self.index + 1)
        @kb.add('pageup')
        def previous(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 8)
        @kb.add('pagedown')
        def next_page(_):
            self._last_click = (None, 0.0)
            self.index = min(max(0, len(self.items()) - 1), self.index + 8)
        @kb.add('enter')
        def choose(_):
            self.choose()
        @kb.add('f2')
        def rename(_):
            self.manage_selected()
        @kb.add('c-n')
        def create(_):
            self.perform('create', close=True)
        def click(index):
            def handle(event):
                if event.event_type == MouseEventType.SCROLL_UP:
                    self.index = max(0, self.index - 3)
                    self.app().invalidate()
                    return None
                if event.event_type == MouseEventType.SCROLL_DOWN:
                    self.index = min(max(0, len(self.items()) - 1), self.index + 3)
                    self.app().invalidate()
                    return None
                if event.event_type != MouseEventType.MOUSE_UP:
                    return NotImplemented
                if getattr(event, 'button', MouseButton.LEFT) in (MouseButton.RIGHT, MouseButton.MIDDLE):
                    return NotImplemented
                self.index = index
                self.app().layout.focus(control)
                now = time.monotonic()
                last_index, last_at = self._last_click
                if last_index == index and (now - last_at) <= self._DOUBLE_CLICK_SECONDS and not self.busy:
                    self._last_click = (None, 0.0)
                    self.choose()
                else:
                    self._last_click = (index, now)
                return None
            return handle
        def text():
            rows = self.items()
            if not rows:
                return [('class:panel.hint', ' 暂无匹配的对话')]
            selected = self.hooks.conversation().get('conversation_id')
            running = self.hooks.running() or {}
            runs = self.hooks.runs() or ({running['conversation_id']: running} if running else {})
            done = self.hooks.completed()
            out = []
            from wcwidth import wcswidth
            from .cli_tui import fit_title
            width = max(16, min(68, self.app().output.get_size().columns - 12))
            for i, row in enumerate(rows):
                cid = row['id']
                suffix = ' · 运行中' if cid in runs else ' · 已结束' if cid in done else ''
                is_cur = cid == selected
                is_sel = i == self.index
                name = ('✓ ' if is_cur else ('▸ ' if is_sel else '  ')) + str(row.get('name') or '新对话') + suffix
                label = fit_title(name, width)
                pad = max(0, width - max(0, wcswidth(label)))
                st = 'class:panel.item.selected' if is_sel else ('class:panel.item.active' if is_cur else 'class:panel.item')
                out.append((st, label + (' ' * pad), click(i)))
                if i < len(rows) - 1:
                    out.append(('', '\n'))
            return out
        control = FormattedTextControl(text, focusable=True, key_bindings=kb,
            get_cursor_position=lambda: Point(x=0, y=max(0, min(self.index, max(0, len(self.items()) - 1)))))
        def search_accept(_):
            self.app().layout.focus(control)
            return True
        self.search.accept_handler = search_accept
        def toggle():
            self.archived = not self.archived
            self.index = 0
            self.open()
        contents = HSplit([
            self.search,
            Window(control, height=D(min=3, max=12), wrap_lines=False),
            _status_line(
                lambda: self.error,
                lambda: '',
                '↑↓选择 · Enter/双击打开 · F2管理 · Ctrl+N新建 · Esc返回',
            ),
            VSplit([modal_button('打开', self.choose), modal_button('新建', lambda: self.perform('create', close=True)),
                    modal_button('管理', self.manage_selected)], padding=1),
        ], padding=1)
        self._mount('已归档对话' if self.archived else '对话记录', contents,
                    [modal_button('最近对话' if self.archived else '已归档', toggle), modal_button('返回', self.close)],
                    control, subtitle='F4')

    def perform(self, action, cid=None, name=None, *, close=False):
        if self.busy:
            return
        self.busy = True
        self.error = '正在处理…'
        self.app().invalidate()
        async def work():
            try:
                await self.hooks.manage_conversation(action, cid, name)
                self.busy = False
                if close:
                    self.close()
                else:
                    self.open()
            except Exception as exc:
                self.error = str(exc)
            finally:
                self.busy = False
                self.app().invalidate()
        self.app().create_background_task(work())

    def choose(self):
        row = self.selected()
        if row is None or self.busy:
            return
        if row.get('archived'):
            self.perform('restore_open', row['id'], close=True)
        else:
            self.perform('switch', row['id'], close=True)

    def manage_selected(self):
        row = self.selected()
        if row is None or self.busy:
            return
        from prompt_toolkit.widgets import Label
        from prompt_toolkit.layout import HSplit, VSplit
        from .tui_panels import modal_button
        self._view = 'manage'
        contents = HSplit([
            Label(str(row.get('name') or '新对话') + ' · ' + row['id'][:6]),
            VSplit([modal_button('重命名', lambda: self.rename(row)),
                    modal_button('恢复' if row.get('archived') else '归档',
                                 lambda: self.perform('restore' if row.get('archived') else 'archive', row['id']))], padding=1),
            VSplit([modal_button('重置上下文', lambda: self.confirm(row, False)),
                    modal_button('永久删除', lambda: self.confirm(row, True))], padding=1),
            Label(lambda: self.error),
        ], padding=1)
        self._mount('管理对话', contents, [modal_button('返回', self.open)])

    def rename(self, row):
        from prompt_toolkit.widgets import Label, TextArea
        from prompt_toolkit.layout import HSplit
        from prompt_toolkit.filters import Condition
        from .tui_panels import modal_button
        self._view = 'rename'
        self.error = ''
        field = TextArea(text=str(row.get('name') or ''), height=1, multiline=False,
                         read_only=Condition(lambda: self.busy), name='conversation-name', focus_on_click=True)
        def save():
            self.perform('rename', row['id'], field.text)
        def rename_accept(_):
            save()
            return True
        field.accept_handler = rename_accept
        self._mount('重命名对话', HSplit([Label('名称（1–80 字）'), field, Label(lambda: self.error)], padding=1),
                    [modal_button('保存', save), modal_button('返回', self.open)], field)

    def confirm(self, row, deleting):
        if self.busy:
            return
        self.busy = True
        async def prepare():
            from prompt_toolkit.widgets import Label
            from prompt_toolkit.layout import HSplit
            from .tui_panels import modal_button
            try:
                info = await self.hooks.manage_conversation('delete_info', row['id'])
                self._view = 'confirm'
                self.error = ''
                description = (f"永久删除全部历史，并终止 {info['active_tasks']} 个未完成任务。不可恢复。" if deleting
                               else '只重置模型上下文；历史、附件和任务仍保留。')
                self._mount('确认永久删除' if deleting else '确认重置上下文',
                    HSplit([Label(str(info['name']) + ' · ' + row['id'][:6]), Label(description), Label(lambda: self.error)], padding=1),
                    [modal_button('确认删除' if deleting else '确认重置',
                                  lambda: self.perform('delete' if deleting else 'reset_context', row['id'])),
                     modal_button('取消', self.open)])
            except Exception as exc:
                self.error = str(exc)
            finally:
                self.busy = False
                self.app().invalidate()
        self.app().create_background_task(prepare())
