"""Stateless Markdown-to-Telegram-HTML rendering, sanitization, and UTF-16 balanced splitting."""
from __future__ import annotations

import html
import re
from typing import List, Optional, Tuple

from xgent_app.protocols import ProtocolParser


def _parse_markdown_table_row(line: str) -> Optional[List[str]]:
    """把一行 `| a | b |` 或无前导竖线的 `a | b` 解析成单元格列表；不是表格行返回 None。

    不再强求以 `|` 开头：GFM 允许省略首尾竖线。误判风险由 _extract_markdown_tables
    的「下一行必须是分隔行」强约束兜住——分隔行本身也得含 `|` 且全是 `:?-+:?`，
    普通散文里的 `a | b` 后面几乎不可能恰好跟一行 `---|---`。
    """
    stripped = line.strip()
    if '|' not in stripped:
        return None
    inner = stripped
    if inner.startswith('|'):
        inner = inner[1:]
    if inner.endswith('|'):
        inner = inner[:-1]
    cells = [c.strip() for c in inner.split('|')]
    # 至少两列才算表格行（单列 |x| 视作普通文本，避免误伤）
    if len(cells) < 2:
        return None
    return cells


def _is_table_separator_row(cells: Optional[List[str]]) -> bool:
    """判断是否是表格分隔行：单元格全是 --- / :--: / --: 之类。"""
    if not cells:
        return False
    sep_re = re.compile(r'^:?-{1,}:?$')
    return all(sep_re.match(c) and '-' in c for c in cells)


def _list_indent_level(line: str, max_level: int = 3) -> int:
    """按前导空格数换算列表缩进层级（每 2 空格一级，Tab 记 4 空格）。"""
    n = 0
    for ch in line:
        if ch == ' ':
            n += 1
        elif ch == '\t':
            n += 4
        else:
            break
    return min(n // 2, max_level)


def _cell_to_plain_text(cell: str) -> str:
    """表格单元格进 <pre> 等宽块前剥成纯文字：去行内代码反引号、把 [t](u) 简化为 t、
    剥掉成对的 ***/**/__/~~ 强调标记。单个 */_ 从严不动，免得误伤 a_b_c、3*4。"""
    cell = re.sub(r'`([^`]*)`', r'\1', cell)                                    # 行内代码
    cell = re.sub(r'\[([^\]]+)\]\([^()]*(?:\([^()]*\)[^()]*)*\)', r'\1', cell)  # 链接→纯文字
    cell = re.sub(r'\*\*\*(.+?)\*\*\*', r'\1', cell)                            # 粗斜体
    cell = re.sub(r'\*\*(.+?)\*\*', r'\1', cell)                                # 粗体
    cell = re.sub(r'___(.+?)___', r'\1', cell)                                  # 粗斜体（下划线）
    cell = re.sub(r'__(.+?)__', r'\1', cell)                                    # 粗体（下划线）
    cell = re.sub(r'~~(.+?)~~', r'\1', cell)                                    # 删除线
    return cell


def _table_column_aligns(rows_cells: List[List[str]]) -> List[str]:
    """从分隔行的 `:` 位置提取每列对齐：':--'→left,'--:'→right,':-:'→center。"""
    for r in rows_cells:
        if _is_table_separator_row(r):
            aligns: List[str] = []
            for c in r:
                c = c.strip()
                left, right = c.startswith(':'), c.endswith(':')
                if left and right:
                    aligns.append('center')
                elif right:
                    aligns.append('right')
                else:
                    aligns.append('left')
            return aligns
    return []


def _build_table_pre_block(rows_cells: List[List[str]]) -> str:
    """把多行单元格渲染成等宽对齐的 <pre> 块。rows_cells 含表头+分隔占位+数据行。"""
    aligns = _table_column_aligns(rows_cells)
    # 跳过分隔行本身（它是表格语法的分隔，不展示）
    display_rows = [r for r in rows_cells if not _is_table_separator_row(r)]
    if not display_rows:
        return ''
    # 表格进 <pre> 等宽块后，单元格里的行内代码反引号、成对强调标记、链接语法都是
    # 多余噪音，剥成纯文字只留内容（单 */_ 从严不动，见 _cell_to_plain_text）。
    display_rows = [[_cell_to_plain_text(c) for c in row] for row in display_rows]
    num_cols = max(len(r) for r in display_rows)
    # 补齐每行列数
    for r in display_rows:
        while len(r) < num_cols:
            r.append('')

    # 计算每列最大显示宽度（按字符数，中文按 2 计宽以便对齐）
    def _cell_width(s: str) -> int:
        width = 0
        for ch in s:
            width += 2 if ord(ch) > 0x2E80 else 1  # CJK 及全角符号按 2
        return width

    col_widths = [0] * num_cols
    for r in display_rows:
        for i, cell in enumerate(r):
            col_widths[i] = max(col_widths[i], _cell_width(cell))

    # 按分隔行声明的对齐补空格（缺省左对齐）
    def _pad_cell(cell: str, i: int) -> str:
        pad = max(0, col_widths[i] - _cell_width(cell))
        align = aligns[i] if i < len(aligns) else 'left'
        if align == 'right':
            return ' ' * pad + cell
        if align == 'center':
            lp = pad // 2
            return ' ' * lp + cell + ' ' * (pad - lp)
        return cell + ' ' * pad

    # 拼接对齐后的文本，列间用 "  " 分隔
    lines: List[str] = []
    for row_idx, r in enumerate(display_rows):
        parts = [_pad_cell(cell, i) for i, cell in enumerate(r)]
        lines.append('  '.join(parts).rstrip())
        # 在表头下方插入分隔线（ASCII 表格观感）
        if row_idx == 0:
            sep_parts = ['-' * col_widths[i] for i in range(num_cols)]
            lines.append('  '.join(sep_parts))

    return f"<pre>{html.escape(chr(10).join(lines))}</pre>"


def _extract_markdown_tables(text: str) -> Tuple[str, List[str]]:
    """提取文本中的完整 Markdown 表格，替换为占位符。

    只提取「完整」表格（含表头+分隔行+至少一数据行）。
    流式输出中尚未出现分隔行的半成品不会被识别，避免乱码。
    返回 (替换后的文本, 表格HTML列表)。
    """
    tables: List[str] = []
    if '|' not in text:
        return text, tables

    lines = text.split('\n')
    out_lines: List[str] = []
    i = 0
    n = len(lines)
    while i < n:
        row_cells = _parse_markdown_table_row(lines[i])
        # 判断是否是一个表格的起点：本行是表格行，且下一行是分隔行
        if row_cells and i + 1 < n and _is_table_separator_row(_parse_markdown_table_row(lines[i + 1])):
            # 收集连续的表格行（含表头、分隔、数据）
            block: List[List[str]] = [row_cells]
            j = i + 1
            while j < n:
                next_cells = _parse_markdown_table_row(lines[j])
                if next_cells is None:
                    break
                block.append(next_cells)
                j += 1
            pre_html = _build_table_pre_block(block)
            idx = len(tables)
            tables.append(pre_html)
            out_lines.append(f'\x02TBL{idx}\x02')
            i = j
            continue
        out_lines.append(lines[i])
        i += 1

    return '\n'.join(out_lines), tables


def _inline_markdown_to_html(text: str) -> str:
    """将行内 Markdown 转换为 Telegram HTML（非代码文本部分）。"""
    if not text:
        return ""

    # 先提取 Markdown 表格为 <pre> 占位符（表格内容整体等宽对齐，不再参与行内转换）
    text, table_blocks = _extract_markdown_tables(text)

    # 再提取行内代码（保护其内容不被后续处理影响）；支持多反引号定界
    # `` `a`b` ``，先试 2+ 个反引号成对，再退回单反引号，末尾统一还原。
    inline_codes: List[str] = []

    def _save_inline(m: re.Match) -> str:
        idx = len(inline_codes)
        inline_codes.append(f'<code>{html.escape(m.group(2))}</code>')
        return f'\x01IC{idx}\x01'

    # (`+)(.+?)\1：开、闭定界的反引号串必须等长，故 ``a`b`` 内部单反引号不误切。
    text = re.sub(r'(`+)(.+?)\1', _save_inline, text, flags=re.DOTALL)

    # 反斜杠转义：\* \_ \` \# \[ 等 → 占位保护，最后还原成"去掉反斜杠的字面字符"，
    # 使其不参与 **/_/# 等行内规则。必须放在行内代码提取之后（代码跨度内不转义）；
    # 还原 < > & 时输出实体，杜绝注入。
    escapes: List[str] = []

    def _save_escape(m: re.Match) -> str:
        ch = m.group(1)
        out = {'<': '&lt;', '>': '&gt;', '&': '&amp;'}.get(ch, ch)
        idx = len(escapes)
        escapes.append(out)
        return f'\x01ES{idx}\x01'

    # ASCII 标点区间 0x21-0x2f / 0x3a-0x40 / 0x5b-0x60 / 0x7b-0x7e（含 * _ ` # [ ] 等）
    text = re.sub(r'\\([\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e])', _save_escape, text)

    # 提取链接 [text](url)，在 html.escape 之前保护 URL 不被双重转义
    # 正则支持 URL 中的一层嵌套括号（如 Wikipedia 链接）
    link_blocks: List[str] = []

    def _save_link(m: re.Match) -> str:
        idx = len(link_blocks)
        link_text = html.escape(m.group(1), quote=False)
        raw_url = m.group(2).strip()
        # 事后剥掉 URL 尾部可选 title：`url "title"` / `url 'title'` / `url (title)`
        # 必须有空白分隔才剥，避免误伤含括号的 URL（如 Wikipedia ..._(bar)）。
        title_m = re.match(r'^(\S+)\s+(?:"[^"]*"|\'[^\']*\'|\([^()]*\))$', raw_url)
        clean_url = title_m.group(1) if title_m else raw_url
        # URL 必须转义：href 属性里的 & 要写成 &amp;，否则 Telegram 报
        # "can't parse entities"；URL 里的引号会直接闭合属性。
        link_url = html.escape(clean_url, quote=True)
        link_blocks.append(f'<a href="{link_url}">{link_text}</a>')
        return f'\x01LK{idx}\x01'

    # 图片 ![alt](url)：Telegram 文本消息不能内嵌图片，去掉前导 ! 降级为指向图片的
    # 链接（由下面的链接规则转成 <a>alt</a>），免得残留裸 ! 在链接前。
    text = re.sub(r'!(?=\[[^\]]*\]\()', '', text)
    text = re.sub(r'\[([^\]]+)\]\(([^()]*(?:\([^()]*\)[^()]*)*)\)', _save_link, text)

    # 自动链接 <https://...>：在 html.escape 之前提取为 <a>，否则尖括号被转义成字面。
    def _save_autolink(m: re.Match) -> str:
        idx = len(link_blocks)
        url = m.group(1)
        link_blocks.append(
            f'<a href="{html.escape(url, quote=True)}">{html.escape(url, quote=False)}</a>'
        )
        return f'\x01LK{idx}\x01'

    text = re.sub(r'<(https?://[^\s<>]+)>', _save_autolink, text)

    # HTML 转义剩余文本（行内代码、表格、链接、转义符已被提取为占位符，不受影响）
    text = html.escape(text, quote=False)

    # 逐行处理块级元素：标题、引用、列表
    lines = text.split('\n')
    processed: List[str] = []
    blockquote_buffer: List[str] = []

    for line in lines:
        stripped = line.strip()
        indent_level = _list_indent_level(line)
        pad = '\u00a0' * (2 * indent_level)  # nbsp 缩进：Web 浏览器不折叠，三端一致

        # 引用块（> 在 HTML 转义后变为 &gt;）：允许 >、>（无空格）、多级 >>；多级折成
        # 单层（Telegram 嵌套 blockquote 渲染未证实，不依赖），空引用行也纳入。
        bq_m = re.match(r'^(&gt;\s?)+', stripped)
        if bq_m:
            blockquote_buffer.append(stripped[bq_m.end():])
            continue
        else:
            if blockquote_buffer:
                processed.append(f'<blockquote>{chr(10).join(blockquote_buffer)}</blockquote>')
                blockquote_buffer = []

        # 标题：#~###### → 按级给出可区分的强调（限 b/i/u 允许集内），三端都能分档，
        # 而不是六级全塌成一个 <b>。CLI(标签→ANSI)、Web(Telegram-HTML) 直接按标签渲染。
        m = re.match(r'^(#{1,6})\s+(.+)$', stripped)
        if m:
            level, title_text = len(m.group(1)), m.group(2)
            if level == 1:
                processed.append(f'<b><u>{title_text}</u></b>')
            elif level == 2:
                processed.append(f'<b>{title_text}</b>')
            elif level == 3:
                processed.append(f'<b><i>{title_text}</i></b>')
            else:
                processed.append(f'<i>{title_text}</i>')
            continue

        # 水平分割线：--- / *** / ___（整行）→ 可见分隔线，否则原样字面外泄。
        if re.match(r'^(-{3,}|\*{3,}|_{3,})$', stripped):
            processed.append('─' * 20)
            continue

        # 任务列表：- [ ] / - [x]（含 + 标记、按缩进分级）→ ☐/☑（纯 Unicode，无标签风险）
        task_m = re.match(r'^[\-\*\+]\s+\[([ xX])\]\s+(.*)$', stripped)
        if task_m:
            box = '☑' if task_m.group(1) in ('x', 'X') else '☐'
            processed.append(f'{pad}{box} {task_m.group(2)}')
            continue

        # 无序列表：-/*/+ → 按缩进层级换 •/◦/▪ 并保留缩进
        um = re.match(r'^[\-\*\+]\s+(.*)$', stripped)
        if um:
            bullet = ('\u2022', '\u25e6', '\u25aa')[min(indent_level, 2)]
            processed.append(f'{pad}{bullet} {um.group(1)}')
            continue

        # 有序列表：保留原样（含缩进）
        if re.match(r'^\d+\.\s+', stripped):
            processed.append(f'{pad}{stripped}')
            continue

        processed.append(line)

    if blockquote_buffer:
        processed.append(f'<blockquote>{chr(10).join(blockquote_buffer)}</blockquote>')

    text = '\n'.join(processed)

    # 粗斜体：***text***（必须在粗体和斜体之前处理）
    text = re.sub(r'\*\*\*(.+?)\*\*\*', r'<b><i>\1</i></b>', text, flags=re.DOTALL)

    # 粗体：**text** 或 __text__（支持跨行，但不跨空行）
    text = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', text, flags=re.DOTALL)
    text = re.sub(r'__(.+?)__', r'<b>\1</b>', text, flags=re.DOTALL)

    # 删除线：~~text~~
    text = re.sub(r'~~(.+?)~~', r'<s>\1</s>', text)

    # 斜体：*text*（在粗体之后处理，避免 ** 冲突）
    # 用 [^\W_] 代替 \w（排除下划线），防止颜文字 (*_*) 中的 * 被误匹配
    text = re.sub(r'(?<!\*)\*(?=[^\W_])(.+?)(?<=[^\W_])\*(?!\*)', r'<i>\1</i>', text)

    # 斜体（下划线）：_text_（避免匹配 snake_case 和颜文字 (>_<) 中的 _）
    # 用 [^\W_] 代替 \w（排除下划线），防止颜文字中的 _ 被误匹配
    text = re.sub(r'(?<![^\W_])_(?=[^\W_])(.+?)(?<=[^\W_])_(?![^\W_])', r'<i>\1</i>', text)

    # 还原行内代码占位符
    for i, code_html in enumerate(inline_codes):
        text = text.replace(f'\x01IC{i}\x01', code_html)

    # 还原链接占位符
    for i, link_html in enumerate(link_blocks):
        text = text.replace(f'\x01LK{i}\x01', link_html)

    # 还原反斜杠转义占位符（放在链接之后：转义符可能藏在已还原的链接文字里）
    for i, esc_char in enumerate(escapes):
        text = text.replace(f'\x01ES{i}\x01', esc_char)

    # 还原表格 <pre> 占位符（表格 HTML 已构建好，直接放回；不在表格内做行内转换）
    for i, pre_html in enumerate(table_blocks):
        # 转义后的文本里占位符字符 \x02 不受 html.escape 影响，仍可匹配
        text = text.replace(f'\x02TBL{i}\x02', pre_html)

    return text


def _try_parse_text_table_in_codeblock(code: str) -> Optional[str]:
    """尝试将代码块中的空格对齐纯文本表格转换为 <pre> 对齐表格。

    AI 有时会把表格数据包在 ``` 代码块中，用空格对齐列、用 ---- 做分隔行，
    而非使用标准 Markdown | 语法。此函数检测这种模式并转换为等宽 <pre> 块。
    返回转换后的 HTML，或 None 表示不是文本表格。
    """
    lines = code.strip().split('\n')
    if len(lines) < 3:  # 至少需要：表头、分隔行、一行数据
        return None

    # 检测分隔行（第二行应该主要由 - 和空格组成）
    sep_line = lines[1].strip()
    # 分隔行的模式：连续的 --- 段用空格隔开，或者 |---|---| 格式
    dashes = sep_line.replace(' ', '')
    if not dashes or len(dashes) < 3:
        return None
    dash_ratio = sum(1 for c in dashes if c == '-') / len(dashes)
    if dash_ratio < 0.8:  # 至少 80% 的非空白字符是 -
        return None

    # 用分隔行的 ---- 段来确定列的位置
    # 找出每个 ---- 段的起止位置
    col_spans: List[Tuple[int, int]] = []
    in_dash = False
    start = 0
    for ci, ch in enumerate(lines[1]):
        if ch == '-':
            if not in_dash:
                start = ci
                in_dash = True
        else:
            if in_dash:
                col_spans.append((start, ci))
                in_dash = False
    if in_dash:
        col_spans.append((start, len(lines[1])))

    if len(col_spans) < 2:  # 至少需要 2 列才算表格
        return None

    # 用列位置来分割每行
    def split_by_spans(line: str) -> List[str]:
        cells = []
        for si, (cs, ce) in enumerate(col_spans):
            # 最后一列延伸到行尾
            end = ce if si < len(col_spans) - 1 else max(ce, len(line))
            cell = line[cs:end].strip() if cs < len(line) else ''
            cells.append(cell)
        return cells

    # 提取所有行（跳过分隔行）
    table_rows: List[List[str]] = []
    header = split_by_spans(lines[0])
    table_rows.append(header)
    for li in range(2, len(lines)):  # 跳过分隔行(index 1)
        line = lines[li]
        if not line.strip():
            continue
        # 跳过额外的分隔行
        stripped_nospace = line.strip().replace(' ', '')
        if stripped_nospace and all(c == '-' for c in stripped_nospace):
            continue
        table_rows.append(split_by_spans(line))

    if len(table_rows) < 2:  # 至少需要表头 + 1行数据
        return None

    # 用 _build_table_pre_block 的逻辑来构建对齐的 <pre> 表格
    return _build_table_pre_block(table_rows)


def markdown_to_telegram_html(text: str, *, generating: bool = False) -> str:
    """将 Markdown 转换为 Telegram 兼容的 HTML。

    支持：代码块、行内代码、粗体、斜体、删除线、链接、标题、引用、列表。
    自动处理不完整的 Markdown（用于流式输出中尚未闭合的标记）。
    """
    from xgent_app.visual_pages import (
        scan_mermaid_parts,
        scan_pages,
        telegram_mermaid_block,
        telegram_page_block,
        telegram_page_summary,
    )

    parts = scan_pages(text, generating=generating)
    if any(part['kind'] != 'text' for part in parts):
        rendered = []
        for part in parts:
            if part['kind'] == 'page':
                rendered.append(telegram_page_block(part))
            elif part['kind'] == 'pending':
                rendered.append(telegram_page_summary(part, pending=True))
            else:
                piece = markdown_to_telegram_html(part['text'], generating=generating)
                if piece.strip():
                    rendered.append(piece.strip('\n'))
        return '\n'.join(rendered)
    mermaid_parts = scan_mermaid_parts(text, generating=generating)
    if any(part['kind'] != 'text' for part in mermaid_parts):
        rendered = []
        for part in mermaid_parts:
            if part['kind'] == 'mermaid_pending':
                rendered.append(telegram_mermaid_block(part['code'], pending=True))
            elif part['kind'] == 'mermaid':
                rendered.append(telegram_mermaid_block(part['code'], pending=False))
            else:
                piece = markdown_to_telegram_html(part['text'], generating=generating)
                if piece.strip():
                    rendered.append(piece.strip('\n'))
        return '\n'.join(rendered)
    if not text:
        return ""

    # 流式输出中可能有未闭合的代码块，临时补全
    fence_count = len(re.findall(r'```', text))
    if fence_count % 2 == 1:
        text = text + '\n```'

    # 用正则分割代码块和非代码文本（info 串放宽到「非换行非反引号」，容纳 c++/c#/f#）
    segments = re.split(r'(```[^\n`]*\n?.*?```)', text, flags=re.DOTALL)

    result: List[str] = []
    for seg in segments:
        if not seg:
            continue
        if seg.startswith('```'):
            # 代码块
            m = re.match(r'```([^\n`]*)\n?(.*?)```', seg, re.DOTALL)
            if m:
                # info 串可能是 c++ / c# / "py title=x"：语言取首个空白前 token，其余
                # （title=、行号指令等）丢弃，避免符号漏进代码首行或污染 class。
                info = m.group(1).strip()
                lang = info.split()[0] if info else ''
                code = m.group(2)
                if lang and lang.lower() == 'mermaid' and code.strip():
                    from xgent_app.visual_pages import telegram_mermaid_block
                    result.append(telegram_mermaid_block(code, pending=generating))
                    continue
                # 无语言标注（或 text/plain）的代码块：检查是否是伪装的文本表格
                if not lang or lang.lower() in ('text', 'plain'):
                    table_html = _try_parse_text_table_in_codeblock(code)
                    if table_html:
                        result.append(table_html)
                        continue
                escaped = html.escape(code)
                if lang and lang.lower() not in ('text', 'plain'):
                    safe_lang = html.escape(lang, quote=True)
                    result.append(f'<pre><code class="language-{safe_lang}">{escaped}</code></pre>')
                else:
                    result.append(f'<pre>{escaped}</pre>')
            else:
                result.append(html.escape(seg))
        else:
            result.append(_inline_markdown_to_html(seg))

    return ''.join(result)


def _utf16_len(text: str) -> int:
    return len(text.encode('utf-16-le', errors='surrogatepass')) // 2


def _utf16_prefix_index(text: str, max_units: int) -> int:
    """返回使 text[:idx] 的 UTF-16 长度 <= max_units 的最大字符下标（绝不拆坏代理对）。"""
    if max_units <= 0 or not text:
        return 0
    if _utf16_len(text) <= max_units:
        return len(text)
    lo, hi = 0, min(len(text), max_units)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _utf16_len(text[:mid]) <= max_units:
            lo = mid
        else:
            hi = mid - 1
    return lo


def split_text_for_telegram(text: str, limit: int = 4000) -> List[str]:
    """Split long plain-text replies into Telegram-safe chunks (measured in UTF-16 code units)."""
    if _utf16_len(text) <= limit:
        return [text]

    chunks: List[str] = []
    remaining = text
    soft_limit = max(1, limit // 2)

    while _utf16_len(remaining) > limit:
        max_idx = max(1, _utf16_prefix_index(remaining, limit))
        soft_idx = _utf16_prefix_index(remaining, soft_limit)
        split_at = remaining.rfind('\n', 0, max_idx)
        if split_at < soft_idx:
            split_at = remaining.rfind(' ', 0, max_idx)
        if split_at < soft_idx:
            split_at = max_idx

        chunk = remaining[:split_at].rstrip()
        if not chunk:
            chunk = remaining[:max_idx]
            split_at = max_idx

        chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)

    return chunks


def plain_text_from_html(text: str) -> str:
    cleaned = re.sub(r'</(p|div|br|pre|blockquote|li|h[1-6])\s*>', '\n', str(text), flags=re.I)
    cleaned = re.sub(r'<[^>]+>', '', cleaned)
    # 兜底：被硬切在标签中间的半截标签（行尾一个 '<' 后面没有闭合 '>'）整段删掉。
    # 否则接下来的 html.unescape 会把 data-raw 里转义过的原始代码全部还原，连同
    # '<blockquote expandable data-raw=' 前缀一起当纯文本刷屏（2026-09-28 事故的可见
    # 症状）。此步必须在 unescape 之前——此时正文里的 '<' 都还是 '&lt;'，裸 '<' 只可能
    # 是标签分隔符。正常情况下 split 已在标签边界切、根本不会产生半截标签，这里只是最
    # 后一道防线。
    cleaned = re.sub(r'<[^>\n]*$', '', cleaned, flags=re.M)
    return html.unescape(cleaned)


def _sanitize_telegram_html(text: str) -> str:
    """尝试修复无效的 Telegram HTML，而非直接降级到纯文本。

    Telegram 只支持有限的 HTML 标签（b, i, u, s, a, code, pre, blockquote）。
    此函数移除所有不支持的标签，修复常见的解析错误，尽可能保留有效格式。
    """
    ALLOWED_TAGS = {'b', 'i', 'u', 's', 'a', 'code', 'pre', 'blockquote', 'tg-spoiler', 'tg-emoji'}

    def _replace_tag(m: re.Match) -> str:
        full = m.group(0)
        tag_match = re.match(r'</?([a-zA-Z][a-zA-Z0-9-]*)(?:\s|>|/)', full)
        if not tag_match:
            return html.escape(full)
        tag_name = tag_match.group(1).lower()
        if tag_name in ALLOWED_TAGS:
            return full  # 保留合法标签
        return html.escape(full)  # 转义非法标签

    # Telegram 不支持 <br> 标签，换行必须用普通 \n。在标签清洗之前先统一替换，
    # 防止第三方内容或残留的 <br> 漏网打到 API 触发 "Can't parse entities"。
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)

    # <[^>]*> 匹配完整标签；末尾的 |< 兜住被硬切在标签中间、没有闭合 '>' 的半截标签
    # ——后者会走进 _replace_tag 的 not tag_match 分支被 html.escape 成 '&lt;'，从而
    # 不再有残缺 <blockquote/<pre 打到 Telegram 触发 400（否则整条消息退回纯文本 →
    # 裸标签刷屏，2026-09-28 事故的放大环节）。
    result = re.sub(r'<[^>]*>|<', _replace_tag, text)

    # 修复未闭合的标签：统计开闭标签，补全缺失的闭合标签
    open_tags: List[str] = []
    for m in re.finditer(r'<(/?)([a-zA-Z][a-zA-Z0-9-]*)(?:\s[^>]*)?>', result):
        is_close = m.group(1) == '/'
        tag = m.group(2).lower()
        if tag not in ALLOWED_TAGS:
            continue
        if is_close:
            if open_tags and open_tags[-1] == tag:
                open_tags.pop()
        else:
            open_tags.append(tag)
    # 按 LIFO 顺序补全未闭合标签
    for tag in reversed(open_tags):
        result += f'</{tag}>'

    return result


_HTML_TOKEN_RE = re.compile(
    r'(</?[a-zA-Z][a-zA-Z0-9-]*(?:\s[^>]*)?>|&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);)'
)
_HTML_TAG_NAME_RE = re.compile(r'^<(/?)([a-zA-Z][a-zA-Z0-9-]*)')
_HTML_VOID_TAGS = frozenset({'br', 'hr', 'img', 'input', 'meta', 'link'})


def _split_html_balanced(html_text: str, limit: int) -> List[str]:
    """按标签与 HTML 实体边界切分单个超长 HTML 单元，每段自动闭合当前打开的标签并在下一段续开。

    专治超长 <pre><code>...</code></pre>、<blockquote expandable>...</blockquote> 或跨多行
    富文本单元在超过 limit 时被纯文本硬切导致 Telegram 400（Unclosed start tag / Unexpected end tag）。
    """
    normalized = ProtocolParser.to_telegram_html(html_text)
    if _utf16_len(normalized) <= limit:
        return [normalized]

    tokens = _HTML_TOKEN_RE.split(normalized)
    open_stack: List[Tuple[str, str]] = []
    chunks: List[str] = []
    buf: List[str] = []
    buf_len = 0
    has_payload = False

    def closing_str() -> str:
        return "".join(f"</{name}>" for name, _ in reversed(open_stack))

    def reopen_str() -> str:
        return "".join(raw for _, raw in open_stack)

    def flush() -> None:
        nonlocal buf, buf_len, has_payload
        if not has_payload:
            return
        chunk = "".join(buf) + closing_str()
        if chunk.strip():
            chunks.append(chunk)
        reopen = reopen_str()
        buf = [reopen] if reopen else []
        buf_len = _utf16_len(reopen)
        has_payload = False

    for token in tokens:
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            m = _HTML_TAG_NAME_RE.match(token)
            if m:
                is_close = bool(m.group(1))
                tag_name = m.group(2).lower()
                is_void = tag_name in _HTML_VOID_TAGS or token.endswith("/>")
                t_len = _utf16_len(token)
                if is_close:
                    close_cost = _utf16_len(closing_str())
                    if has_payload and buf_len + close_cost > limit:
                        flush()
                    for idx in range(len(open_stack) - 1, -1, -1):
                        if open_stack[idx][0] == tag_name:
                            open_stack.pop(idx)
                            break
                    buf.append(token)
                    buf_len += t_len
                    continue
                if is_void:
                    close_cost = _utf16_len(closing_str())
                    if has_payload and buf_len + t_len + close_cost > limit:
                        flush()
                    buf.append(token)
                    buf_len += t_len
                    has_payload = True
                    continue
                extra_close_len = _utf16_len(f"</{tag_name}>")
                close_cost = _utf16_len(closing_str())
                if has_payload and buf_len + t_len + extra_close_len + close_cost > limit:
                    flush()
                open_stack.append((tag_name, token))
                buf.append(token)
                buf_len += t_len
                continue

        if token.startswith("&") and token.endswith(";") and _HTML_TOKEN_RE.fullmatch(token):
            t_len = _utf16_len(token)
            close_cost = _utf16_len(closing_str())
            if has_payload and buf_len + t_len + close_cost > limit:
                flush()
            buf.append(token)
            buf_len += t_len
            has_payload = True
            continue

        remaining = token
        while remaining:
            close_cost = _utf16_len(closing_str())
            avail = limit - buf_len - close_cost
            if avail <= 0:
                if has_payload:
                    flush()
                    avail = limit - buf_len - _utf16_len(closing_str())
                if avail <= 0:
                    # 极端嵌套标签本身占满配额时退化为单字符推进，防止死循环
                    avail = max(1, limit // 2)
            if _utf16_len(remaining) <= avail:
                buf.append(remaining)
                buf_len += _utf16_len(remaining)
                if remaining:
                    has_payload = True
                break
            max_idx = _utf16_prefix_index(remaining, avail)
            if max_idx <= 0:
                if has_payload:
                    flush()
                    continue
                max_idx = 1
            soft_idx = _utf16_prefix_index(remaining, max(1, avail // 2))
            split_at = remaining.rfind("\n", 0, max_idx)
            if split_at >= soft_idx:
                split_at += 1  # 换行留在上一段末尾，避免下一段代码首行多出空行
            else:
                space_at = remaining.rfind(" ", 0, max_idx)
                split_at = (space_at + 1) if space_at >= soft_idx else max_idx
            piece = remaining[:split_at]
            buf.append(piece)
            buf_len += _utf16_len(piece)
            has_payload = True
            remaining = remaining[split_at:]
            if remaining:
                flush()

    flush()
    return chunks or [normalized]


def split_html_for_telegram(html_text: str, limit: int = 4000) -> List[str]:
    """把已渲染好的 Telegram-HTML 按【顶层单元】切成 ≤limit 的段，绝不在
    <pre>/<blockquote>/富文本标签内部切坏（否则触发 Telegram 'Unclosed start tag' → 400）。

    先按标签嵌套深度把 HTML 拆成一串顶层单元——每个 <blockquote> / <pre> / 多行富文本整体是一个
    单元，深度回到 0 的散文行各自是一个单元——再把整块单元贪心装箱进 ≤limit 的段。
    当【单个单元自身就超限】（如超长代码块或散文段落）时，走标签平衡切分器 `_split_html_balanced`，
    在每段末尾闭合未闭合标签、下一段开头重新打开，确保每段均为合法 Telegram HTML。

    全程按 Telegram 实际收到的形态计长（_tg_len：标准形态的 data-raw / 块内 <pre> 在
    Bot API 出口才剥掉，不占 4096 配额）。
    """
    if _tg_len(html_text) <= limit:
        return [html_text]

    # ① 按标签栈切成顶层单元：任意未闭合标签跨行时保持在同一单元，深度归零再收口。
    units: List[str] = []
    buf: List[str] = []
    tag_stack: List[str] = []
    for line in html_text.split("\n"):
        buf.append(line)
        for token in _HTML_TOKEN_RE.findall(line):
            if not token.startswith("<"):
                continue
            m = _HTML_TAG_NAME_RE.match(token)
            if not m:
                continue
            is_close = bool(m.group(1))
            tag_name = m.group(2).lower()
            if tag_name in _HTML_VOID_TAGS or token.endswith("/>"):
                continue
            if is_close:
                for idx in range(len(tag_stack) - 1, -1, -1):
                    if tag_stack[idx] == tag_name:
                        tag_stack.pop(idx)
                        break
            else:
                tag_stack.append(tag_name)
        if not tag_stack:
            units.append("\n".join(buf))
            buf = []
    if buf:  # 结尾标签未闭合（异常输入兜底）：剩余整段作为一个单元
        units.append("\n".join(buf))

    # ② 贪心装箱：整块单元累加到 ≤limit；放不下就先封当前段，单元另起一段。
    chunks: List[str] = []
    cur: List[str] = []
    cur_len = 0
    for unit in units:
        u_len = _tg_len(unit)
        add = u_len + (1 if cur else 0)
        if cur and cur_len + add > limit:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
            add = u_len
        cur.append(unit)
        cur_len += add
    if cur:
        chunks.append("\n".join(cur))

    # ③ 仅当单个单元自身仍超限（超长代码块/折叠块/散文段）才走标签平衡切分器，
    #    绝不退回纯文本硬切导致标签截断。
    final: List[str] = []
    for chunk in chunks:
        if _tg_len(chunk) <= limit:
            final.append(chunk)
        else:
            final.extend(_split_html_balanced(chunk, limit))
    return final


def _tg_len(html_text: str) -> int:
    """这段 HTML 打到 Telegram 时的实际长度（经出口适配后）。"""
    telegram = ProtocolParser.to_telegram_html(html_text)
    return len(telegram.encode('utf-16-le', errors='surrogatepass')) // 2
