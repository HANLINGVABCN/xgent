"""Modern dark rounded modal panels for XGent full-screen TUI.

Provides a unified dark modal chrome (replacing prompt_toolkit's jarring white
default dialog) and interactive TUI panels:
- CommandPalettePanel (Ctrl+K): searchable quick actions + /slash commands
- ModelPickerPanel (F7 / click model): switch chat or media provider/model
- QuickSettingsPanel (F6 / click settings): live toggle/cycle core settings
- GlobalSearchPanel (Ctrl+F / click search): FTS5 cross-conversation search
- UsageDashboardPanel (F8): token & cost summary with Unicode bar charts
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional, Sequence


_DOUBLE_CLICK_SECONDS = 0.45


def _pad_line(text: str, width: int) -> str:
    """Fit text to terminal cell width and pad right with spaces for full-row click/highlight."""
    from wcwidth import wcswidth
    from .cli_tui import fit_title

    label = fit_title(text, width)
    used = max(0, wcswidth(label))
    return label + (' ' * max(0, width - used))


def _bar(ratio: float, width: int = 16) -> str:
    """Render a smooth Unicode horizontal bar using 1/8-block glyphs."""
    blocks = ' ▏▎▍▌▋▊▉█'
    clamped = max(0.0, min(1.0, float(ratio or 0.0)))
    eighths = int(round(clamped * width * 8))
    full, rem = divmod(eighths, 8)
    out = '█' * full
    if rem and full < width:
        out += blocks[rem]
        full += 1
    return out + ('░' * max(0, width - full))


def _fmt_tokens(value: int) -> str:
    n = int(value or 0)
    if n >= 1_000_000:
        return f'{n / 1_000_000:.2f}M'
    if n >= 1_000:
        return f'{n / 1_000:.1f}k'
    return str(n)


def _fmt_cost(value: Optional[float]) -> str:
    if value is None:
        return '未定价'
    v = float(value)
    if v == 0:
        return '$0.00'
    if v < 0.01:
        return f'${v:.4f}'
    return f'${v:.2f}'


def _fmt_time(ts: Any) -> str:
    if not ts:
        return ''
    try:
        from datetime import datetime
        dt = datetime.fromtimestamp(float(ts))
        now = datetime.now()
        if dt.date() == now.date():
            return dt.strftime('%H:%M')
        if dt.year == now.year:
            return dt.strftime('%m-%d %H:%M')
        return dt.strftime('%Y-%m-%d')
    except Exception:
        return ''


def modal_button(text: str, handler: Optional[Callable[[], None]] = None, width: Optional[int] = None) -> Any:
    """Create a sleek dark pill-style button for TUI modals."""
    from prompt_toolkit.widgets import Button
    from wcwidth import wcswidth

    calc_w = width if width is not None else max(8, max(0, wcswidth(text)) + 4)
    return Button(text, handler=handler, width=calc_w, left_symbol=' ', right_symbol=' ')


def _status_line(get_error: Callable[[], str], get_status: Callable[[], str], default_hint: str) -> Any:
    """Single-line status/error bar for modal footers without callable Label style issues."""
    from prompt_toolkit.layout import Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    def _frags():
        err = get_error()
        if err:
            return [('class:panel.error', ' ' + err)]
        st = get_status()
        if st:
            return [('class:panel.hint', ' ' + st)]
        return [('class:panel.hint', ' ' + default_hint)]

    return Window(FormattedTextControl(_frags), height=1, wrap_lines=False)


def build_rounded_modal(
    title: str,
    body: Any,
    buttons: Sequence[Any] = (),
    *,
    width: int = 68,
    key_bindings: Any = None,
    modal: bool = True,
    subtitle: str = '',
) -> Any:
    """Build a dark rounded-corner modal container with Shadow and keyboard nav."""
    from prompt_toolkit.filters import has_completions, has_focus
    from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
    from prompt_toolkit.key_binding.bindings.focus import focus_next, focus_previous
    from prompt_toolkit.layout.containers import HSplit, VSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import D
    from prompt_toolkit.widgets import Box, Shadow
    from wcwidth import wcswidth
    from .cli_tui import fit_title

    inner_width = max(20, int(width) - 2)
    buttons = list(buttons or ())

    def _top_border():
        head = f' {title} ' if title else ''
        sub = f' {subtitle} ' if subtitle else ''
        head_fit = fit_title(head, max(4, inner_width - 4))
        head_w = max(0, wcswidth(head_fit))
        sub_fit = ''
        sub_w = 0
        if sub and inner_width - head_w - 6 > 6:
            sub_fit = fit_title(sub, inner_width - head_w - 6)
            sub_w = max(0, wcswidth(sub_fit))
        mid = max(1, inner_width - 2 - head_w - sub_w - (1 if sub_fit else 0))
        frags = [
            ('class:modal.border', '╭─'),
            ('class:modal.title', head_fit),
            ('class:modal.border', '─' * mid),
        ]
        if sub_fit:
            frags.append(('class:modal.subtitle', sub_fit))
            frags.append(('class:modal.border', '─'))
        frags.append(('class:modal.border', '╮'))
        return frags

    bottom_bar = Window(
        FormattedTextControl([('class:modal.border', '╰' + ('─' * inner_width) + '╯')]),
        height=1,
    )
    top_bar = Window(FormattedTextControl(_top_border), height=1)

    content_parts = [
        Box(
            body=body,
            padding_left=2,
            padding_right=2,
            padding_top=1,
            padding_bottom=0 if buttons else 1,
            style='class:modal.body',
        )
    ]
    if buttons:
        btn_kb = KeyBindings()
        if len(buttons) > 1:
            first_focused = has_focus(buttons[0])
            last_focused = has_focus(buttons[-1])
            btn_kb.add('left', filter=~first_focused)(focus_previous)
            btn_kb.add('right', filter=~last_focused)(focus_next)
        content_parts.append(
            Window(FormattedTextControl([('class:modal.divider', '─' * inner_width)]), height=1)
        )
        content_parts.append(
            Box(
                body=VSplit(buttons, padding=1, key_bindings=btn_kb),
                padding_left=2,
                padding_right=2,
                padding_top=0,
                padding_bottom=0,
                height=D(min=1, max=1),
                style='class:modal.footer',
            )
        )

    inner = HSplit(content_parts, style='class:modal.body', width=D(preferred=inner_width, max=inner_width))
    middle = VSplit([
        Window(width=1, char='│', style='class:modal.border'),
        inner,
        Window(width=1, char='│', style='class:modal.border'),
    ])

    nav_kb = KeyBindings()
    nav_kb.add('tab', filter=~has_completions)(focus_next)
    nav_kb.add('s-tab', filter=~has_completions)(focus_previous)
    merged_kb = merge_key_bindings([key_bindings, nav_kb]) if key_bindings is not None else nav_kb

    frame = HSplit(
        [top_bar, middle, bottom_bar],
        width=D(preferred=inner_width + 2, max=inner_width + 2),
        style='class:modal',
        key_bindings=merged_kb,
        modal=modal,
    )
    return Shadow(body=frame)


class PanelHost:
    """Ensures at most one floating modal panel is open at any moment."""

    def __init__(self, app, body, restore_focus, flash: Optional[Callable[[str], None]] = None):
        self.app = app
        self.body = body
        self.restore_focus = restore_focus
        self.flash = flash or (lambda _msg: None)
        self._active: Optional[Any] = None
        self._external_closers: list[Callable[[], None]] = []

    def register_external(self, is_active: Callable[[], bool], close_fn: Callable[[], None]) -> None:
        self._external_closers.append((is_active, close_fn))

    @property
    def any_active(self) -> bool:
        if self._active is not None and getattr(self._active, 'active', False):
            return True
        return any(check() for check, _ in self._external_closers)

    def close_all(self, *, restore_focus: bool = False) -> None:
        if self._active is not None and getattr(self._active, 'active', False):
            self._active.close(restore_focus=restore_focus)
        self._active = None
        for check, closer in self._external_closers:
            if check():
                closer()
        if restore_focus:
            self.restore_focus()

    def open_panel(self, panel: Any, *args, **kwargs) -> None:
        same = self._active is panel and getattr(panel, 'active', False)
        if same:
            panel.close(restore_focus=True)
            self._active = None
            return
        self.close_all(restore_focus=False)
        self._active = panel
        panel.open(*args, **kwargs)


class _BaseModalPanel:
    """Shared mount/unmount lifecycle and double-click tracking for TUI modals."""

    def __init__(self, host: PanelHost):
        self.host = host
        self.active = False
        self.busy = False
        self.error = ''
        self.status = ''
        self._float = None
        self._last_click = (None, 0.0)

    def _columns(self) -> int:
        try:
            return self.host.app().output.get_size().columns
        except Exception:
            return 80

    def _modal_width(self, preferred: int = 72) -> int:
        return max(30, min(preferred, self._columns() - 4))

    def _mount(self, title: str, content: Any, buttons: Sequence[Any], *,
               focus: Any = None, extra_kb: Any = None, preferred_width: int = 72,
               subtitle: str = '', close_keys: Sequence[str] = ()) -> None:
        from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
        from prompt_toolkit.layout.containers import Float

        kb = KeyBindings()

        @kb.add('escape')
        def _esc(_):
            if not self.busy:
                self.close(restore_focus=True)

        for key in close_keys:
            @kb.add(key)
            def _toggle(_):
                if not self.busy:
                    self.close(restore_focus=True)

        merged = merge_key_bindings([extra_kb, kb]) if extra_kb is not None else kb
        modal = build_rounded_modal(
            title,
            content,
            buttons,
            width=self._modal_width(preferred_width),
            key_bindings=merged,
            modal=True,
            subtitle=subtitle,
        )
        if self._float is not None and self._float in self.host.body().floats:
            self.host.body().floats.remove(self._float)
        self._float = Float(content=modal)
        self.host.body().floats.append(self._float)
        self.active = True
        self.host.app().layout.focus(focus or modal)
        self.host.app().invalidate()

    def close(self, *, restore_focus: bool = True) -> None:
        if self._float is not None and self._float in self.host.body().floats:
            self.host.body().floats.remove(self._float)
        self._float = None
        self.active = False
        self._last_click = (None, 0.0)
        if self.host._active is self:
            self.host._active = None
        if restore_focus:
            self.host.restore_focus()
        self.host.app().invalidate()

    def _check_double_click(self, index: int) -> bool:
        now = time.monotonic()
        last_idx, last_at = self._last_click
        if last_idx == index and (now - last_at) <= _DOUBLE_CLICK_SECONDS:
            self._last_click = (None, 0.0)
            return True
        self._last_click = (index, now)
        return False


class CommandPalettePanel(_BaseModalPanel):
    """Ctrl+K unified command palette: quick actions + all /slash commands."""

    def __init__(self, host: PanelHost, actions_provider: Callable[[], list[dict]],
                 run_command: Callable[[str], None]):
        super().__init__(host)
        self._actions_provider = actions_provider
        self._run_command = run_command
        self.index = 0
        self._entries: list[dict] = []
        self._search = None

    def _filtered(self) -> list[dict]:
        query = (self._search.text if self._search is not None else '').strip().casefold()
        if not query:
            return self._entries
        return [
            item for item in self._entries
            if query in item['search_blob']
        ]

    def _execute_selected(self) -> None:
        rows = self._filtered()
        if not rows:
            return
        idx = max(0, min(self.index, len(rows) - 1))
        item = rows[idx]
        self.close(restore_focus=True)
        handler = item.get('action')
        if callable(handler):
            handler()
        elif item.get('command'):
            self._run_command(item['command'])

    def open(self) -> None:
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import D
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from prompt_toolkit.widgets import TextArea
        from wcwidth import wcswidth
        from .cli_tui import fit_title

        self.error = ''
        self.index = 0
        self._last_click = (None, 0.0)
        self._entries = []
        for entry in self._actions_provider():
            blob = ' '.join(str(entry.get(k) or '') for k in ('title', 'desc', 'shortcut', 'command', 'group')).casefold()
            self._entries.append({**entry, 'search_blob': blob})

        self._search = TextArea(
            height=1,
            multiline=False,
            prompt='⌘ ',
            name='palette-search',
            focus_on_click=True,
        )

        def _on_search(_):
            self.index = 0
            self._last_click = (None, 0.0)
            self.host.app().invalidate()

        self._search.buffer.on_text_changed += _on_search

        kb = KeyBindings()

        @kb.add('up')
        def _up(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 1)
            self.host.app().invalidate()

        @kb.add('down')
        def _down(_):
            self._last_click = (None, 0.0)
            rows = self._filtered()
            self.index = min(max(0, len(rows) - 1), self.index + 1)
            self.host.app().invalidate()

        @kb.add('pageup')
        def _pgup(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 8)
            self.host.app().invalidate()

        @kb.add('pagedown')
        def _pgdn(_):
            self._last_click = (None, 0.0)
            rows = self._filtered()
            self.index = min(max(0, len(rows) - 1), self.index + 8)
            self.host.app().invalidate()

        def _accept(_):
            self._execute_selected()
            return True

        self._search.accept_handler = _accept

        def _click(i):
            def _handle(event):
                if event.event_type == MouseEventType.SCROLL_UP:
                    self.index = max(0, self.index - 3)
                    self.host.app().invalidate()
                    return None
                if event.event_type == MouseEventType.SCROLL_DOWN:
                    self.index = min(max(0, len(self._filtered()) - 1), self.index + 3)
                    self.host.app().invalidate()
                    return None
                if event.event_type != MouseEventType.MOUSE_UP:
                    return NotImplemented
                if getattr(event, 'button', MouseButton.LEFT) in (MouseButton.RIGHT, MouseButton.MIDDLE):
                    return NotImplemented
                self.index = i
                if self._check_double_click(i):
                    self._execute_selected()
                else:
                    self.host.app().invalidate()
                return None
            return _handle

        def _render_rows():
            rows = self._filtered()
            if not rows:
                return [('class:panel.hint', ' 没有匹配的命令或操作')]
            self.index = max(0, min(self.index, len(rows) - 1))
            width = max(24, self._modal_width(72) - 8)
            out = []
            for i, item in enumerate(rows):
                selected = i == self.index
                title = str(item.get('title') or '')
                desc = str(item.get('desc') or '')
                shortcut = str(item.get('shortcut') or '')
                marker = '▸ ' if selected else '  '
                right = f' {shortcut}' if shortcut else ''
                right_w = max(0, wcswidth(right))
                left_budget = max(10, width - right_w - 1)
                left_text = f'{marker}{title}' + (f'  {desc}' if desc else '')
                left_fit = fit_title(left_text, left_budget)
                gap = max(1, width - max(0, wcswidth(left_fit)) - right_w)
                st_main = 'class:panel.item.selected' if selected else 'class:panel.item'
                st_dim = 'class:panel.item.selected.dim' if selected else 'class:panel.item.dim'
                handler = _click(i)
                out.append((st_main, left_fit, handler))
                out.append((st_dim, (' ' * gap) + right, handler))
                if i < len(rows) - 1:
                    out.append(('', '\n'))
            return out

        list_ctrl = FormattedTextControl(
            _render_rows,
            focusable=False,
            get_cursor_position=lambda: Point(x=0, y=max(0, min(self.index, max(0, len(self._filtered()) - 1)))),
        )
        content = HSplit([
            self._search,
            Window(list_ctrl, height=D(min=4, max=14), wrap_lines=False),
            _status_line(lambda: self.error, lambda: self.status, '↑↓选择 · Enter/双击执行 · Esc关闭'),
        ], padding=1)
        self._mount(
            '命令面板',
            content,
            [modal_button('执行', self._execute_selected), modal_button('关闭', lambda: self.close(restore_focus=True))],
            focus=self._search,
            extra_kb=kb,
            preferred_width=72,
            subtitle='Ctrl+K',
            close_keys=('c-k',),
        )


class ModelPickerPanel(_BaseModalPanel):
    """F7 / click model pill: interactive provider + model picker for chat & media."""

    def __init__(self, host: PanelHost, hooks: Any):
        super().__init__(host)
        self.hooks = hooks
        self.target = 'chat'
        self.index = 0
        self._models: list[dict] = []
        self._current: dict = {}
        self._search = None

    def _filtered(self) -> list[dict]:
        query = (self._search.text if self._search is not None else '').strip().casefold()
        if not query:
            return self._models
        return [
            item for item in self._models
            if query in item['provider'].casefold() or query in item['model'].casefold()
        ]

    def _is_active_item(self, item: dict) -> bool:
        cur = self._current.get(self.target) or {}
        return cur.get('provider') == item['provider'] and cur.get('model') == item['model']

    def _choose_selected(self) -> None:
        rows = self._filtered()
        if not rows or self.busy or self.hooks.select_model is None:
            return
        idx = max(0, min(self.index, len(rows) - 1))
        item = rows[idx]
        self.busy = True
        self.status = f"正在切换至 {item['provider']} / {item['model']}…"
        self.error = ''
        self.host.app().invalidate()

        async def _apply():
            try:
                await self.hooks.select_model(self.target, item['provider'], item['model'])
                label = '对话模型' if self.target == 'chat' else '媒体模型'
                self.busy = False
                self.close(restore_focus=True)
                self.host.flash(f"已切换{label}：{item['provider']} / {item['model']}")
            except Exception as exc:
                self.busy = False
                self.status = ''
                self.error = str(exc)
                self.host.app().invalidate()

        self.host.app().create_background_task(_apply())

    def open(self, target: str = 'chat') -> None:
        if self.hooks.list_models is None or self.hooks.select_model is None:
            self.host.flash('当前模式不支持图形切换模型，可使用 /chat_model')
            return
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import D
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from prompt_toolkit.widgets import TextArea
        from wcwidth import wcswidth
        from .cli_tui import fit_title

        self.target = 'media' if target == 'media' else 'chat'
        self.index = 0
        self.error = ''
        self.status = '正在加载模型列表…'
        self._models = []
        self._current = {}
        self._last_click = (None, 0.0)

        self._search = TextArea(
            height=1,
            multiline=False,
            prompt='筛选 ',
            name='model-search',
            focus_on_click=True,
        )

        def _on_search(_):
            self.index = 0
            self._last_click = (None, 0.0)
            self.host.app().invalidate()

        self._search.buffer.on_text_changed += _on_search

        def _toggle_target():
            if self.busy:
                return
            self.target = 'media' if self.target == 'chat' else 'chat'
            self._sync_initial_index()
            self.host.app().invalidate()

        kb = KeyBindings()

        @kb.add('up')
        def _up(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 1)
            self.host.app().invalidate()

        @kb.add('down')
        def _down(_):
            self._last_click = (None, 0.0)
            rows = self._filtered()
            self.index = min(max(0, len(rows) - 1), self.index + 1)
            self.host.app().invalidate()

        @kb.add('pageup')
        def _pgup(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 8)
            self.host.app().invalidate()

        @kb.add('pagedown')
        def _pgdn(_):
            self._last_click = (None, 0.0)
            rows = self._filtered()
            self.index = min(max(0, len(rows) - 1), self.index + 8)
            self.host.app().invalidate()

        def _accept(_):
            self._choose_selected()
            return True

        self._search.accept_handler = _accept

        def _click(i):
            def _handle(event):
                if event.event_type == MouseEventType.SCROLL_UP:
                    self.index = max(0, self.index - 3)
                    self.host.app().invalidate()
                    return None
                if event.event_type == MouseEventType.SCROLL_DOWN:
                    self.index = min(max(0, len(self._filtered()) - 1), self.index + 3)
                    self.host.app().invalidate()
                    return None
                if event.event_type != MouseEventType.MOUSE_UP:
                    return NotImplemented
                if getattr(event, 'button', MouseButton.LEFT) in (MouseButton.RIGHT, MouseButton.MIDDLE):
                    return NotImplemented
                self.index = i
                if self._check_double_click(i):
                    self._choose_selected()
                else:
                    self.host.app().invalidate()
                return None
            return _handle

        def _header_tabs():
            def _pick(kind):
                def _h(ev):
                    if ev.event_type == MouseEventType.MOUSE_UP and not self.busy:
                        self.target = kind
                        self._sync_initial_index()
                        self.host.app().invalidate()
                        return None
                    return NotImplemented
                return _h

            chat_cur = self._current.get('chat') or {}
            media_cur = self._current.get('media') or {}
            cur_label = (chat_cur if self.target == 'chat' else media_cur).get('model') or '未设置'
            return [
                ('class:panel.item.selected' if self.target == 'chat' else 'class:panel.item.dim', ' 对话模型 ', _pick('chat')),
                ('class:panel.hint', '  '),
                ('class:panel.item.selected' if self.target == 'media' else 'class:panel.item.dim', ' 媒体模型 ', _pick('media')),
                ('class:panel.hint', f'   当前：{fit_title(cur_label, 28)}'),
            ]

        def _render_rows():
            rows = self._filtered()
            if not rows:
                if self.status:
                    return [('class:panel.hint', f' {self.status}')]
                return [('class:panel.hint', ' 暂无可用模型（可在网页端或 /providers 添加提供商）')]
            self.index = max(0, min(self.index, len(rows) - 1))
            width = max(24, self._modal_width(74) - 8)
            out = []
            for i, item in enumerate(rows):
                selected = i == self.index
                active = self._is_active_item(item)
                prefix = '✓ ' if active else ('▸ ' if selected else '  ')
                prov = f" {item['provider']}"
                prov_w = max(0, wcswidth(prov))
                left_budget = max(12, width - prov_w - 1)
                left_fit = fit_title(prefix + item['model'], left_budget)
                gap = max(1, width - max(0, wcswidth(left_fit)) - prov_w)
                if selected:
                    st_left, st_right = 'class:panel.item.selected', 'class:panel.item.selected.dim'
                elif active:
                    st_left, st_right = 'class:panel.item.active', 'class:panel.item.dim'
                else:
                    st_left, st_right = 'class:panel.item', 'class:panel.item.dim'
                handler = _click(i)
                out.append((st_left, left_fit, handler))
                out.append((st_right, (' ' * gap) + prov, handler))
                if i < len(rows) - 1:
                    out.append(('', '\n'))
            return out

        list_ctrl = FormattedTextControl(
            _render_rows,
            focusable=False,
            get_cursor_position=lambda: Point(x=0, y=max(0, min(self.index, max(0, len(self._filtered()) - 1)))),
        )
        content = HSplit([
            Window(FormattedTextControl(_header_tabs), height=1),
            self._search,
            Window(list_ctrl, height=D(min=4, max=14), wrap_lines=False),
            _status_line(lambda: self.error, lambda: self.status, '↑↓选择 · Enter/双击切换 · 点击上方标签切对话/媒体 · Esc关闭'),
        ], padding=1)
        self._mount(
            '切换模型',
            content,
            [
                modal_button('切换', self._choose_selected),
                modal_button('切用途', _toggle_target),
                modal_button('关闭', lambda: self.close(restore_focus=True)),
            ],
            focus=self._search,
            extra_kb=kb,
            preferred_width=74,
            subtitle='F7',
            close_keys=('f7',),
        )

        async def _load():
            try:
                data = await self.hooks.list_models()
                self._models = list(data.get('items') or [])
                self._current = dict(data.get('current') or {})
                self.status = ''
                self._sync_initial_index()
            except Exception as exc:
                self.status = ''
                self.error = str(exc)
            self.host.app().invalidate()

        self.host.app().create_background_task(_load())

    def _sync_initial_index(self) -> None:
        rows = self._filtered()
        for i, item in enumerate(rows):
            if self._is_active_item(item):
                self.index = i
                return
        self.index = 0


class QuickSettingsPanel(_BaseModalPanel):
    """F6 / click gear icon: live toggle/cycle core XGent & TUI settings."""

    _DEPTH_STEPS = (10, 20, 30, 50, 80, 100)
    _ITER_STEPS = (10, 15, 25, 40, 60, 100)

    def __init__(self, host: PanelHost, hooks: Any, local_toggles: dict):
        super().__init__(host)
        self.hooks = hooks
        self._local = local_toggles
        self.index = 0
        self._values: dict = {}
        self._options: dict = {}
        self._loaded = False

    def _rows(self) -> list[dict]:
        vals = self._values
        opts = self._options
        thinking_opts = opts.get('thinking_level') or [
            {'value': 'off', 'label': '关闭'},
            {'value': 'minimal', 'label': '极低'},
            {'value': 'low', 'label': '低'},
            {'value': 'medium', 'label': '中'},
            {'value': 'high', 'label': '高'},
            {'value': 'xhigh', 'label': '极高'},
        ]
        thinking_val = str(vals.get('thinking_level') or 'off')
        thinking_label = next((o['label'] for o in thinking_opts if o['value'] == thinking_val), thinking_val)
        call_val = str(vals.get('agent_call_mode') or 'fence')
        call_label = 'Tool call' if call_val == 'toolcall' else '正则围栏'
        stream_on = bool(vals.get('stream_mode', True))
        rows = []
        if self.hooks.read_settings is not None and self.hooks.write_setting is not None:
            rows.extend([
                {
                    'id': 'agent_mode',
                    'label': 'Agent 模式',
                    'value': '● 已开启' if vals.get('agent_mode') else '○ 已关闭',
                    'on': bool(vals.get('agent_mode')),
                    'kind': 'bool',
                },
                {
                    'id': 'thinking_level',
                    'label': '思考强度',
                    'value': f'◀ {thinking_label} ▶',
                    'on': thinking_val != 'off',
                    'kind': 'cycle',
                    'choices': thinking_opts,
                },
                {
                    'id': 'stream_mode',
                    'label': '流式输出',
                    'value': '● 流式' if stream_on else '○ 非流式',
                    'on': stream_on,
                    'kind': 'bool',
                },
                {
                    'id': 'agent_call_mode',
                    'label': 'Agent 工具调用方式',
                    'value': f'◀ {call_label} ▶',
                    'on': call_val == 'toolcall',
                    'kind': 'cycle',
                    'choices': [{'value': 'toolcall', 'label': 'Tool call'}, {'value': 'fence', 'label': '正则围栏'}],
                },
                {
                    'id': 'global_depth',
                    'label': '上下文记忆深度',
                    'value': f"◀ {int(vals.get('global_depth') or 30)} 轮 ▶",
                    'on': True,
                    'kind': 'step',
                    'steps': self._DEPTH_STEPS,
                    'delta': 5,
                    'min': 1,
                    'max': 500,
                },
                {
                    'id': 'agent_max_iterations',
                    'label': 'Agent 最大轮次',
                    'value': f"◀ {int(vals.get('agent_max_iterations') or 25)} 轮 ▶",
                    'on': True,
                    'kind': 'step',
                    'steps': self._ITER_STEPS,
                    'delta': 5,
                    'min': 1,
                    'max': 200,
                },
                {
                    'id': 'auto_retry_enabled',
                    'label': '请求失败自动重试',
                    'value': '● 已开启' if vals.get('auto_retry_enabled') else '○ 已关闭',
                    'on': bool(vals.get('auto_retry_enabled')),
                    'kind': 'bool',
                },
            ])
        mouse_on = bool(self._local['get_mouse']())
        rows.append({
            'id': '_mouse',
            'label': 'TUI 鼠标接管（F2）',
            'value': '● 开启' if mouse_on else '○ 终端原生选择',
            'on': mouse_on,
            'kind': 'local',
        })
        if self._local.get('open_models'):
            rows.append({'id': '_open_models', 'label': '切换对话 / 媒体模型 (F7)', 'value': '打开 →', 'on': True, 'kind': 'nav'})
        if self._local.get('open_usage'):
            rows.append({'id': '_open_usage', 'label': '查看用量与费用统计 (F8)', 'value': '打开 →', 'on': True, 'kind': 'nav'})
        return rows

    def _activate(self, direction: int = 1) -> None:
        rows = self._rows()
        if not rows or self.busy:
            return
        row = rows[max(0, min(self.index, len(rows) - 1))]
        key = row['id']
        if key == '_mouse':
            self._local['toggle_mouse']()
            self.status = '已切换鼠标模式'
            self.host.app().invalidate()
            return
        if key == '_open_models':
            self._local['open_models']()
            return
        if key == '_open_usage':
            self._local['open_usage']()
            return
        if not self._loaded or self.hooks.write_setting is None:
            return

        if row['kind'] == 'bool':
            new_value = not bool(self._values.get(key))
        elif row['kind'] == 'cycle':
            choices = [c['value'] for c in row['choices']]
            cur = str(self._values.get(key) or choices[0])
            idx = choices.index(cur) if cur in choices else 0
            new_value = choices[(idx + direction) % len(choices)]
        elif row['kind'] == 'step':
            cur = int(self._values.get(key) or row['steps'][0])
            if direction == 0:
                steps = row['steps']
                nxt = next((s for s in steps if s > cur), steps[0])
                new_value = nxt
            else:
                new_value = max(row['min'], min(row['max'], cur + direction * row['delta']))
        else:
            return

        self.busy = True
        self.error = ''
        self.status = f"正在保存 {row['label']}…"
        self.host.app().invalidate()

        async def _save():
            try:
                updated = await self.hooks.write_setting(key, new_value)
                if isinstance(updated, dict) and 'values' in updated:
                    self._values = dict(updated['values'])
                    self._options = dict(updated.get('options') or self._options)
                else:
                    self._values[key] = new_value
                self.status = f"✓ 已保存：{row['label']}"
            except Exception as exc:
                self.error = str(exc)
                self.status = ''
            finally:
                self.busy = False
                self.host.app().invalidate()

        self.host.app().create_background_task(_save())

    def open(self) -> None:
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import D
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from wcwidth import wcswidth
        from .cli_tui import fit_title

        self.index = 0
        self.error = ''
        self.status = '正在读取配置…' if self.hooks.read_settings is not None else ''
        self._loaded = self.hooks.read_settings is None
        self._last_click = (None, 0.0)

        kb = KeyBindings()

        @kb.add('up')
        def _up(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 1)
            self.host.app().invalidate()

        @kb.add('down')
        def _down(_):
            self._last_click = (None, 0.0)
            rows = self._rows()
            self.index = min(max(0, len(rows) - 1), self.index + 1)
            self.host.app().invalidate()

        @kb.add('enter')
        @kb.add('space')
        def _toggle(_):
            rows = self._rows()
            if not rows:
                return
            row = rows[max(0, min(self.index, len(rows) - 1))]
            self._activate(0 if row['kind'] == 'step' else 1)

        @kb.add('left')
        def _left(_):
            self._activate(-1)

        @kb.add('right')
        def _right(_):
            self._activate(1)

        def _click(i):
            def _handle(event):
                if event.event_type != MouseEventType.MOUSE_UP:
                    return NotImplemented
                if getattr(event, 'button', MouseButton.LEFT) in (MouseButton.RIGHT, MouseButton.MIDDLE):
                    return NotImplemented
                self.index = i
                self.host.app().layout.focus(ctrl)
                if self._check_double_click(i):
                    rows = self._rows()
                    row = rows[max(0, min(i, len(rows) - 1))]
                    self._activate(0 if row['kind'] == 'step' else 1)
                else:
                    self.host.app().invalidate()
                return None
            return _handle

        def _render():
            rows = self._rows()
            self.index = max(0, min(self.index, max(0, len(rows) - 1)))
            width = max(28, self._modal_width(68) - 8)
            out = []
            for i, row in enumerate(rows):
                selected = i == self.index
                marker = '▸ ' if selected else '  '
                val_text = ' ' + str(row['value'])
                val_w = max(0, wcswidth(val_text))
                left_fit = fit_title(marker + row['label'], max(12, width - val_w - 1))
                gap = max(1, width - max(0, wcswidth(left_fit)) - val_w)
                st_left = 'class:panel.item.selected' if selected else 'class:panel.item'
                if selected:
                    st_val = 'class:panel.item.selected'
                elif row['kind'] == 'nav':
                    st_val = 'class:panel.section'
                else:
                    st_val = 'class:panel.badge.on' if row['on'] else 'class:panel.badge.off'
                handler = _click(i)
                out.append((st_left, left_fit + (' ' * gap), handler))
                out.append((st_val, val_text, handler))
                if i < len(rows) - 1:
                    out.append(('', '\n'))
            return out

        ctrl = FormattedTextControl(
            _render,
            focusable=True,
            key_bindings=kb,
            get_cursor_position=lambda: Point(x=0, y=max(0, min(self.index, max(0, len(self._rows()) - 1)))),
        )
        content = HSplit([
            Window(ctrl, height=D(min=5, max=13), wrap_lines=False),
            _status_line(lambda: self.error, lambda: self.status, '↑↓选择 · Enter/空格/←→/双击 修改并即时同步 · Esc关闭'),
        ], padding=1)
        self._mount(
            '快捷设置',
            content,
            [modal_button('修改当前项', lambda: self._activate(1)), modal_button('关闭', lambda: self.close(restore_focus=True))],
            focus=ctrl,
            preferred_width=68,
            subtitle='F6',
            close_keys=('f6',),
        )

        if self.hooks.read_settings is not None:
            async def _load():
                try:
                    data = await self.hooks.read_settings()
                    self._values = dict(data.get('values') or {})
                    self._options = dict(data.get('options') or {})
                    self._loaded = True
                    self.status = '修改后立即生效并同步至 Web / Telegram'
                except Exception as exc:
                    self.error = str(exc)
                    self.status = ''
                self.host.app().invalidate()

            self.host.app().create_background_task(_load())


class GlobalSearchPanel(_BaseModalPanel):
    """Ctrl+F / click search icon: FTS5 cross-conversation global search."""

    _ARCHIVE_OPTS = (('all', '全部范围'), ('active', '仅活跃'), ('archived', '仅已归档'))
    _KIND_OPTS = (('all', '全部类型'), ('title', '标题'), ('user', '提问'), ('assistant', '回复'), ('tool', '工具'))
    _ROLE_LABELS = {'title': '标题', 'user': '提问', 'assistant': '回复', 'tool': '工具'}

    def __init__(self, host: PanelHost, hooks: Any):
        super().__init__(host)
        self.hooks = hooks
        self.index = 0
        self.archive_idx = 0
        self.kind_idx = 0
        self._items: list[dict] = []
        self._search = None
        self._seq = 0
        self._debounce_task: Optional[asyncio.Task] = None

    def close(self, *, restore_focus: bool = True) -> None:
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()
        self._debounce_task = None
        super().close(restore_focus=restore_focus)

    def _schedule_search(self, immediate: bool = False) -> None:
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()
        self._seq += 1
        seq = self._seq
        query = (self._search.text if self._search is not None else '').strip()
        if not query:
            self._items = []
            self.index = 0
            self.error = ''
            self.status = '输入关键词搜索全部历史对话与消息'
            self.host.app().invalidate()
            return

        async def _run():
            if not immediate:
                await asyncio.sleep(0.22)
            if seq != self._seq or not self.active:
                return
            self.status = '正在搜索…'
            self.error = ''
            self.host.app().invalidate()
            try:
                res = await self.hooks.search_history({
                    'q': query,
                    'archive': self._ARCHIVE_OPTS[self.archive_idx][0],
                    'kind': self._KIND_OPTS[self.kind_idx][0],
                    'limit': 30,
                })
                if seq != self._seq or not self.active:
                    return
                self._items = list(res.get('items') or [])
                self.index = 0
                self.status = f'找到 {len(self._items)} 条匹配结果' if self._items else '没有找到匹配的记录'
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if seq == self._seq:
                    self.error = str(exc)
                    self.status = ''
            self.host.app().invalidate()

        self._debounce_task = self.host.app().create_background_task(_run())

    def _open_selected(self) -> None:
        if not self._items or self.busy or self.hooks.manage_conversation is None:
            return
        item = self._items[max(0, min(self.index, len(self._items) - 1))]
        cid = item.get('conversation_id')
        if not cid:
            return
        archived = bool(item.get('archived'))
        name = str(item.get('conversation_name') or cid[:6])
        self.busy = True
        self.status = f'正在打开「{name}」…'
        self.host.app().invalidate()

        async def _go():
            try:
                action = 'restore_open' if archived else 'switch'
                await self.hooks.manage_conversation(action, cid)
                self.busy = False
                self.close(restore_focus=True)
                self.host.flash(f'已切换到「{name}」' + ('（已从归档恢复）' if archived else ''))
            except Exception as exc:
                self.busy = False
                self.error = str(exc)
                self.status = ''
                self.host.app().invalidate()

        self.host.app().create_background_task(_go())

    def open(self) -> None:
        if self.hooks.search_history is None:
            self.host.flash('当前模式不支持全局搜索')
            return
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import D
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from prompt_toolkit.widgets import TextArea
        from wcwidth import wcswidth
        from .cli_tui import fit_title

        self.index = 0
        self._items = []
        self.error = ''
        self.status = '输入关键词搜索全部历史对话与消息'
        self._last_click = (None, 0.0)

        self._search = TextArea(
            height=1,
            multiline=False,
            prompt='搜索 ',
            name='global-search-input',
            focus_on_click=True,
        )
        self._search.buffer.on_text_changed += lambda _: self._schedule_search(False)

        def _cycle_archive():
            self.archive_idx = (self.archive_idx + 1) % len(self._ARCHIVE_OPTS)
            self._schedule_search(True)

        def _cycle_kind():
            self.kind_idx = (self.kind_idx + 1) % len(self._KIND_OPTS)
            self._schedule_search(True)

        kb = KeyBindings()

        @kb.add('up')
        def _up(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 1)
            self.host.app().invalidate()

        @kb.add('down')
        def _down(_):
            self._last_click = (None, 0.0)
            self.index = min(max(0, len(self._items) - 1), self.index + 1)
            self.host.app().invalidate()

        @kb.add('pageup')
        def _pgup(_):
            self._last_click = (None, 0.0)
            self.index = max(0, self.index - 5)
            self.host.app().invalidate()

        @kb.add('pagedown')
        def _pgdn(_):
            self._last_click = (None, 0.0)
            self.index = min(max(0, len(self._items) - 1), self.index + 5)
            self.host.app().invalidate()

        def _accept(_):
            if self._items:
                self._open_selected()
            else:
                self._schedule_search(True)
            return True

        self._search.accept_handler = _accept

        def _click(i):
            def _handle(event):
                if event.event_type == MouseEventType.SCROLL_UP:
                    self.index = max(0, self.index - 2)
                    self.host.app().invalidate()
                    return None
                if event.event_type == MouseEventType.SCROLL_DOWN:
                    self.index = min(max(0, len(self._items) - 1), self.index + 2)
                    self.host.app().invalidate()
                    return None
                if event.event_type != MouseEventType.MOUSE_UP:
                    return NotImplemented
                if getattr(event, 'button', MouseButton.LEFT) in (MouseButton.RIGHT, MouseButton.MIDDLE):
                    return NotImplemented
                self.index = i
                if self._check_double_click(i):
                    self._open_selected()
                else:
                    self.host.app().invalidate()
                return None
            return _handle

        def _filter_bar():
            def _on_click(fn):
                def _h(ev):
                    if ev.event_type == MouseEventType.MOUSE_UP:
                        fn()
                        return None
                    return NotImplemented
                return _h

            return [
                ('class:panel.item.selected', f' {self._ARCHIVE_OPTS[self.archive_idx][1]} ▾ ', _on_click(_cycle_archive)),
                ('class:panel.hint', '  '),
                ('class:panel.item.selected', f' {self._KIND_OPTS[self.kind_idx][1]} ▾ ', _on_click(_cycle_kind)),
                ('class:panel.hint', '   点击可切换筛选条件'),
            ]

        def _render():
            if not self._items:
                return [('class:panel.hint', f' {self.status or "输入关键词开始搜索"}')]
            self.index = max(0, min(self.index, len(self._items) - 1))
            width = max(28, self._modal_width(76) - 8)
            out = []
            for i, item in enumerate(self._items):
                selected = i == self.index
                role = self._ROLE_LABELS.get(str(item.get('role') or ''), str(item.get('role') or ''))
                arch = '[归档] ' if item.get('archived') else ''
                ts = _fmt_time(item.get('timestamp'))
                right = f' [{role}]' + (f' {ts}' if ts else '')
                right_w = max(0, wcswidth(right))
                title = ('▸ ' if selected else '  ') + arch + str(item.get('conversation_name') or '新对话')
                title_fit = fit_title(title, max(12, width - right_w - 1))
                gap = max(1, width - max(0, wcswidth(title_fit)) - right_w)
                snippet = ' '.join(str(item.get('snippet') or '').split())
                snip_fit = _pad_line('    ' + (snippet or '（匹配标题）'), width)
                st_title = 'class:panel.item.selected' if selected else 'class:panel.section'
                st_meta = 'class:panel.item.selected.dim' if selected else 'class:panel.item.dim'
                st_snip = 'class:panel.item.selected.dim' if selected else 'class:panel.item'
                handler = _click(i)
                out.append((st_title, title_fit, handler))
                out.append((st_meta, (' ' * gap) + right + '\n', handler))
                out.append((st_snip, snip_fit, handler))
                if i < len(self._items) - 1:
                    out.append(('', '\n'))
            return out

        ctrl = FormattedTextControl(
            _render,
            focusable=False,
            get_cursor_position=lambda: Point(x=0, y=max(0, min(self.index, max(0, len(self._items) - 1))) * 2),
        )
        content = HSplit([
            self._search,
            Window(FormattedTextControl(_filter_bar), height=1),
            Window(ctrl, height=D(min=4, max=12), wrap_lines=False),
            _status_line(lambda: self.error, lambda: self.status, '↑↓选择 · Enter/双击跳转对话 · Esc关闭'),
        ], padding=1)
        self._mount(
            '全局历史搜索',
            content,
            [
                modal_button('打开对话', self._open_selected),
                modal_button('范围', _cycle_archive),
                modal_button('类型', _cycle_kind),
                modal_button('关闭', lambda: self.close(restore_focus=True)),
            ],
            focus=self._search,
            extra_kb=kb,
            preferred_width=76,
            subtitle='Ctrl+F',
            close_keys=('c-f',),
        )


class UsageDashboardPanel(_BaseModalPanel):
    """F8: Token usage and cost dashboard with Unicode horizontal bar charts."""

    _RANGES = (('today', '今日'), ('7d', '近 7 天'), ('30d', '近 30 天'), ('all', '全部'))

    def __init__(self, host: PanelHost, hooks: Any, copy_fn: Optional[Callable[[str, str], None]] = None):
        super().__init__(host)
        self.hooks = hooks
        self._copy = copy_fn
        self.range_idx = 1
        self._data: Optional[dict] = None
        self._seq = 0

    def _load(self) -> None:
        self._seq += 1
        seq = self._seq
        key = self._RANGES[self.range_idx][0]
        self.status = '正在统计用量…'
        self.error = ''
        self.host.app().invalidate()

        async def _go():
            try:
                data = await self.hooks.read_usage(key)
                if seq != self._seq or not self.active:
                    return
                self._data = dict(data or {})
                self.status = ''
            except Exception as exc:
                if seq == self._seq:
                    self.error = str(exc)
                    self.status = ''
            self.host.app().invalidate()

        self.host.app().create_background_task(_go())

    def _plain_report(self) -> str:
        if not self._data:
            return ''
        s = self._data.get('summary') or {}
        lines = [
            f"XGent 用量统计（{self._RANGES[self.range_idx][1]}）",
            f"请求：{s.get('count', 0)} 次 | 总 Token：{_fmt_tokens(s.get('total', 0))} "
            f"(↑{_fmt_tokens(s.get('input', 0))} ↓{_fmt_tokens(s.get('output', 0))} 缓存 {_fmt_tokens(s.get('cached', 0))}) "
            f"| 费用：{_fmt_cost(s.get('cost'))}",
        ]
        for row in (self._data.get('per_model') or [])[:8]:
            lines.append(
                f"  - {row['model']}: {_fmt_tokens(row['total'])} ({row.get('share', 0) * 100:.1f}%) · {row['count']} 次 · {_fmt_cost(row.get('cost'))}"
            )
        return '\n'.join(lines)

    def open(self) -> None:
        if self.hooks.read_usage is None:
            self.host.flash('当前模式不支持用量看板，可使用 /stats')
            return
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import D
        from prompt_toolkit.mouse_events import MouseEventType
        from wcwidth import wcswidth
        from .cli_tui import fit_title

        self.error = ''
        self._data = None

        def _select_range(idx: int) -> None:
            self.range_idx = idx % len(self._RANGES)
            self._load()

        kb = KeyBindings()

        @kb.add('left')
        def _prev(_):
            _select_range(self.range_idx - 1)

        @kb.add('right')
        def _next(_):
            _select_range(self.range_idx + 1)

        for idx in range(len(self._RANGES)):
            @kb.add(str(idx + 1))
            def _num(_, i=idx):
                _select_range(i)

        @kb.add('y')
        def _copy_report(_):
            text = self._plain_report()
            if text and self._copy is not None:
                self._copy(text, '用量摘要')
                self.status = '已复制用量摘要到剪贴板'
                self.host.app().invalidate()

        def _tabs():
            out = []
            for idx, (_key, label) in enumerate(self._RANGES):
                def _on_click(ev, i=idx):
                    if ev.event_type == MouseEventType.MOUSE_UP:
                        _select_range(i)
                        return None
                    return NotImplemented
                st = 'class:panel.item.selected' if idx == self.range_idx else 'class:panel.item.dim'
                out.append((st, f' {label} ', _on_click))
                if idx < len(self._RANGES) - 1:
                    out.append(('class:panel.hint', ' '))
            return out

        def _body_rows():
            if not self._data:
                return [('class:panel.hint', f' {self.status or "暂无数据"}')]
            width = max(32, self._modal_width(74) - 8)
            s = self._data.get('summary') or {}
            total = int(s.get('total') or 0)
            inp = int(s.get('input') or 0)
            out_tok = int(s.get('output') or 0)
            cached = int(s.get('cached') or 0)
            hit = (cached / inp * 100.0) if inp > 0 else 0.0
            cost = _fmt_cost(s.get('cost'))
            frags = [
                ('class:panel.section', ' 总览\n'),
                ('class:panel.item', f"  请求：{s.get('count', 0)} 次   总 Token：{_fmt_tokens(total)}   估算费用：{cost}\n"),
                ('class:panel.item.dim', f"  输入：{_fmt_tokens(inp)}   输出：{_fmt_tokens(out_tok)}   缓存：{_fmt_tokens(cached)} ({hit:.1f}%)\n\n"),
            ]
            models = list(self._data.get('per_model') or [])[:6]
            if not models:
                frags.append(('class:panel.hint', '  当前时间范围内没有 Token 使用记录'))
                return frags
            frags.append(('class:panel.section', ' 模型分布\n'))
            bar_w = max(10, min(18, width - 38))
            name_w = max(12, width - bar_w - 20)
            for row in models:
                share = float(row.get('share') or 0.0)
                name_fit = _pad_line(str(row.get('model') or ''), name_w)
                bar_txt = _bar(share, bar_w)
                stat = f" {_fmt_tokens(row.get('total', 0)):>6} ({share * 100:4.1f}%)"
                frags.append(('class:panel.item', '  ' + name_fit + ' '))
                frags.append(('class:panel.badge.on', bar_txt))
                frags.append(('class:panel.item.dim', stat + '\n'))
            days = list(self._data.get('days') or [])[-5:]
            if days:
                frags.append(('', '\n'))
                frags.append(('class:panel.section', ' 近期趋势\n'))
                peak = max((int(d.get('total') or 0) for d in days), default=1) or 1
                day_bar_w = max(10, min(26, width - 24))
                for d in days:
                    d_total = int(d.get('total') or 0)
                    label = fit_title(str(d.get('day') or ''), 10)
                    pad = ' ' * max(0, 10 - max(0, wcswidth(label)))
                    frags.append(('class:panel.item.dim', f'  {label}{pad} '))
                    frags.append(('class:panel.section', _bar(d_total / peak, day_bar_w)))
                    frags.append(('class:panel.item', f' {_fmt_tokens(d_total)}\n'))
            return frags

        ctrl = FormattedTextControl(_body_rows, focusable=True, key_bindings=kb)
        content = HSplit([
            Window(FormattedTextControl(_tabs), height=1),
            Window(ctrl, height=D(min=8, max=16), wrap_lines=False),
            _status_line(lambda: self.error, lambda: self.status, '←→ 或 1-4 切时间范围 · y 复制摘要 · Esc关闭'),
        ], padding=1)
        self._mount(
            '用量与费用统计',
            content,
            [
                modal_button('切换范围', lambda: _select_range(self.range_idx + 1)),
                modal_button('关闭', lambda: self.close(restore_focus=True)),
            ],
            focus=ctrl,
            preferred_width=74,
            subtitle='F8',
            close_keys=('f8',),
        )
        self._load()
