"""CLI 全屏终端前端（prompt_toolkit）。

交互：单击代码块任意行原地展开/收起；按住拖选高亮，拖到上下边缘自动翻页，
松开自动复制到剪贴板（OSC 52 + 本机剪贴板命令）；滚轮滚动输出；点输出区退出
输入框，直接打字自动回到输入框。F2 切换终端原生选择；原生模式下 ↑↓/PgUp/PgDn 翻页，
支持 DECSET 1007 的终端也可用滚轮。选区只重画可见行，剪贴板命令不阻塞输入。

折叠与完整输出
--------------
Web/TUI 收到完整标准 HTML，默认收起大块，展开显示完整正文；Telegram 独立限长。
复制代码使用原始正文，不使用按终端宽度换行后的文字。
旧预览若携带 data-raw，可无执行地恢复；缺少原文的旧数据不伪造内容。
F3 打开当前/最近的命令输出存档，F5/F6 每次读取一页；不把超大日志读进内存。

架构：只换绘制/输入半边
------------------------
`PtScreen` 与 `cli_render.TerminalScreen` 同接口，CliBot 照旧调
``self.screen.*``；relay / 落库在 CliBot 方法边界、拿原始文本，本模块不碰。

opt-in + 兜底：`tui_enabled()` 为假或 pt 起不来 → xgent_cli 走 legacy 行式渲染器。
"""

from __future__ import annotations

import os
import copy
import html
import json
import re
import sys
import time
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import groupby
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .cli_render import (
    MessageRenderer,
    Palette,
    content_width,
    terminal_size,
    wrap_line,
    split_control_buttons,
    _ANSI_RE,
    _FOLD_HEADER_RE as _HEADER_RE,
)

# 折叠块头正则单一真源在 cli_render._FOLD_HEADER_RE，这里直接复用（原先两处
# 各自 re.compile 同一份字面，改一处漏一处就会失步）。
# 「已折叠 K 行」纯文字标签
_FOLDED_LABEL_RE = re.compile(r"^已折叠\s*\d+\s*行$")
_COMPACT_ROUND_RE = re.compile(r"^Agent 第 \d+ 轮(?: · \d+ 个操作)?$")
_LIVE_ROUND_STATUS_RE = re.compile(r"^(?:✅|✓|🧠|🔔|⚙|⏳)?\s*Agent\s*第\s*\d+\s*轮(?:\s*·.*)?$")
_USAGE_LINE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+)?(?:↑[\d,]+|输入\s*[\d,]+|.*(?:tok/s|耗时))"
)
_COMPACT_WRITE_RE = re.compile(r"^(?:✅|✓)\s*(已写入\s*·\s*.+)$")
_MEDIA_LINE_RE = re.compile(r"^📎\s+.+$")
_OP_COUNT_RE = re.compile(r"(?:·\s*|执行\s*)(\d+)\s*个操作\b")
_DURATION_S_RE = re.compile(r"(?:^|\s)(\d+(?:\.\d+)?)s(?:\s|$)")
_MENU_LINE_RE = re.compile(r"^\d+\s+\S")
_LIVE_HINT_LINE_RE = re.compile(r"^⌃C\s+")
_THINKING_LINE_RE = re.compile(
    r"^(?:(?:前台|后台|非)?流式输出中|思考中|等待回复|生成中)(?:…|\.{3})?(?:\s*已生成\s*\d+\s*字)?$"
)
_NESTED_BULLET_RE = re.compile(r"^(\s+)◦(\s+)")
_RESULT_HEADER_KEYWORDS = ("命令输出", "结果", "用量详情")
_TUI_LEADING_ICON_RE = re.compile(
    r"^(?:⚙️|⚙|📤|📥|📖|🔧|📄|📝|✏️|✏|🖥️|🖥|⌨️|⌨|⏹️|⏹|🔎|🌐|🎬|🖼️|🖼|❓|📊|🧩|🎨|•|·)\s+"
)

# 折叠块目标：(message_key, block_index)。
# block_index >= 0 为消息内普通折叠块；-1 为多轮/回合总折叠头；<= -2 为已配对的单步操作（op_idx = -block_index - 2）。
ToggleTarget = Optional[Tuple[Any, int]]

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# 收起态预览行数（与网页一致）；正文 ≤ 这么多行且无「已折叠」标签的块不折叠。
_PREVIEW_LINES = 3


def _strip_ansi(line: str) -> str:
    return _ANSI_RE.sub("", line)


def _strip_vs16(text: str) -> str:
    """移除会导致 prompt_toolkit get_cwidth 与终端渲染宽度不一致的变体选择符。"""
    return text.replace("\ufe0f", "") if "\ufe0f" in text else text


def _clean_tui_title(title: str) -> str:
    cleaned = _strip_vs16(title).strip()
    return _TUI_LEADING_ICON_RE.sub("", cleaned).strip()


def _format_exec_duration(seconds: float) -> str:
    if seconds <= 0.05:
        return ""
    if seconds < 10.0:
        return f"{seconds:.1f}s"
    return f"约 {round(seconds)}s"


def _extract_usage_seconds(lines: Sequence[str]) -> float:
    total = 0.0
    for ln in lines:
        if not _USAGE_LINE_RE.match(ln):
            continue
        match = _DURATION_S_RE.search(ln)
        if match:
            try:
                total += float(match.group(1))
            except ValueError:
                pass
    return total


def _is_result_header(header_plain: str) -> bool:
    return any(key in header_plain for key in _RESULT_HEADER_KEYWORDS)


def _call_verb_label(header_plain: str) -> str:
    clean = _clean_tui_title(header_plain)
    clean = re.sub(r"\s*·\s*\d+\s*行$", "", clean)
    clean = re.sub(r"\s*·\s*\d+\s*个操作$", "", clean)
    parts = [p.strip() for p in clean.split(" · ") if p.strip()]
    if not parts:
        return ""
    verb = parts[0]
    return verb if len(verb) <= 32 else verb[:31] + "…"


def _prose_and_usage(blocks: Sequence["Block"]) -> Tuple[List[str], List[str]]:
    """把散文块拆成 (正文行, 尾部用量行)，兼容窄终端把长用量行软折成多行。"""
    prose: List[str] = []
    usage: List[str] = []
    for blk in blocks:
        if blk.collapsible:
            continue
        in_usage = False
        for raw_ln in blk.lines:
            ln = _strip_ansi(raw_ln).strip()
            if not ln:
                continue
            if not in_usage and _USAGE_LINE_RE.match(ln):
                in_usage = True
            if in_usage:
                usage.append(ln)
            else:
                prose.append(ln)
    return prose, usage


def _extract_live_step_preview(folds: Sequence["Block"]) -> str:
    """从工具调用折叠块里提取正在执行/最新一条操作的单行摘要，供实时过程展示。"""
    candidate = ""
    for blk in folds:
        if _is_result_header(_strip_ansi(blk.header)):
            continue
        for raw in blk.code_lines:
            plain = _strip_ansi(raw).strip().lstrip("│").strip()
            if not plain:
                continue
            m = re.match(r"^\d+\.\s*[✓✗…·■]\s*(.+)$", plain)
            item = m.group(1).strip() if m else plain
            if "(执行中)" in item or "(准备执行)" in item:
                clean = re.sub(r"\s*\((?:执行中|准备执行)\)\s*", " · ", item).strip(" ·")
                return clean if len(clean) <= 64 else clean[:63] + "…"
            candidate = re.sub(r"\s*\((?:已完成|失败|已停止)\)\s*", " · ", item).strip(" ·")
    if candidate:
        return candidate if len(candidate) <= 64 else candidate[:63] + "…"
    return ""


def _classify_exec_message(msg: "TuiMessage") -> Tuple[Optional[str], int, float, str, List[str], bool, str]:
    """把消息归类为执行轨成员，供 TUI 合并为可展开的实时/历史执行总览。"""
    if msg.attention:
        return (None, 0, 0.0, "", [], False, "")
    folds = [b for b in msg.blocks if b.collapsible]
    prose_raw, usage = _prose_and_usage(msg.blocks)
    prose = [ln for ln in prose_raw if not _LIVE_HINT_LINE_RE.match(ln)]
    if any(_MENU_LINE_RE.match(ln) for ln in prose):
        return (None, 0, 0.0, "", [], False, "")
    if not folds:
        if not usage and prose:
            rem_sys = prose[1:] if (len(prose) == 2 and prose[0] == "系统") else prose
            if len(rem_sys) == 1:
                bare = rem_sys[0].lstrip("└ ").strip()
                if _COMPACT_ROUND_RE.match(bare):
                    m = _OP_COUNT_RE.search(bare)
                    return ("round", int(m.group(1)) if m else 0, 0.0, "", [], False, "")
                if _LIVE_ROUND_STATUS_RE.match(bare) and not any(w in bare for w in ("停止", "失败", "超过", "超限")):
                    m = _OP_COUNT_RE.search(bare)
                    ops_n = int(m.group(1)) if m else 0
                    if "正在继续处理" in bare or "进入第" in bare:
                        return ("thinking", ops_n, 0.0, "思考中…", [], True, "")
                    return ("round", ops_n, 0.0, "", [], ("进行中" in bare or "正在执行" in bare), "")
        if not prose and usage:
            return ("token", 0, _extract_usage_seconds(usage), "", [], False, "")
        if not usage and prose:
            rem = list(prose)
            if rem and rem[0] == "XGent":
                rem = rem[1:]
            if len(rem) == 1 and _THINKING_LINE_RE.match(rem[0]):
                return ("thinking", 0, 0.0, rem[0], [], True, "")
            if rem and rem[0] == "已生成媒体":
                rem = rem[1:]
            if rem and all(_MEDIA_LINE_RE.match(ln) for ln in rem):
                return ("media", 0, 0.0, "", rem, False, "")
            rem_cmd = list(prose)
            if rem_cmd and rem_cmd[0] == "命令":
                rem_cmd = rem_cmd[1:]
            if len(rem_cmd) == 1 and _COMPACT_WRITE_RE.match(rem_cmd[0]):
                return ("result", 0, 0.0, "", [], False, "")
        return (None, 0, 0.0, "", [], False, "")

    # 含折叠块的消息：先看是否全为工具结果块
    rem_cmd = [ln for ln in prose if ln != "命令"]
    if not rem_cmd and all(_is_result_header(_strip_ansi(b.header)) for b in folds):
        return ("result", 0, _extract_usage_seconds(usage), "", [], False, "")

    # 工具调用轮：区分为纯工具调用 ("call") 与 带散文说明的中间轮 ("prose_call")
    rem_ai = [ln for ln in prose if ln != "XGent"]
    call_folds = [b for b in folds if not _is_result_header(_strip_ansi(b.header))]
    if call_folds:
        ops = 0
        running = False
        for b in call_folds:
            hdr = _strip_ansi(b.header)
            m = _OP_COUNT_RE.search(hdr)
            ops += int(m.group(1)) if m else 1
            if "执行中" in hdr or "准备执行" in hdr:
                running = True
            elif any(
                ("(执行中)" in plain or "(准备执行)" in plain)
                for plain in (_strip_ansi(ln) for ln in b.code_lines)
            ):
                running = True
        label = _call_verb_label(_strip_ansi(call_folds[0].header))
        preview = _extract_live_step_preview(call_folds)
        secs = _extract_usage_seconds(usage)
        if not rem_ai:
            return ("call", ops, secs, label, [], running, preview)
        return ("prose_call", ops, secs, label, [], running, preview)

    return (None, 0, 0.0, "", [], False, "")


@lru_cache(maxsize=4096)
def _line_fragments(text: str) -> tuple:
    """Parse only requested lines, coalescing ANSI's per-character fragments.

    A bounded LRU avoids the old 50k-entry wholesale cache eviction. Keeping
    prompt_toolkit imports lazy preserves the legacy CLI fallback.
    """
    if not text:
        return ()
    if "\x1b" not in text:
        return (("", text),)
    from prompt_toolkit.formatted_text import ANSI, to_formatted_text
    return tuple((style, "".join(item[1] for item in items))
                 for style, items in groupby(to_formatted_text(ANSI(text)), key=lambda item: item[0]))


def _is_code_bar(line: str) -> bool:
    """`MessageRenderer._render_pre` 画的代码条行（`│ …`）。"""
    return _strip_ansi(line).lstrip().startswith("│")


def _is_fold_header(line: str) -> bool:
    plain = _strip_ansi(line).strip()
    return bool(plain) and not plain.startswith("│") and bool(_HEADER_RE.search(plain))


def _is_folded_label(line: str) -> bool:
    return bool(_FOLDED_LABEL_RE.match(_strip_ansi(line).strip()))


def _match_header(lines: Sequence[str], i: int) -> Optional[Tuple[str, int]]:
    """第 i 行是折叠块头就返回 (块头, 下一行下标)。块头由 MessageRenderer 保证不折行。"""
    return (lines[i], i + 1) if _is_fold_header(lines[i]) else None


@dataclass
class Block:
    """一条消息里的一段。

    collapsible=False：散文，``lines`` 原样显示。
    collapsible=True：折叠块，``header`` 是块头行，``lines`` 是正文（代码条 +
    可选的「已折叠 K 行」标签）。收起只显示块头；展开显示块头 + lines。
    """

    lines: List[str]
    collapsible: bool
    expanded: bool = False
    header: str = ""
    force_folded: bool = False

    _code_lines: List[str] = field(init=False, repr=False)
    _foldable: bool = field(init=False, repr=False)
    total_lines: int = field(init=False)

    def __post_init__(self) -> None:
        # Block 的正文在 upsert 时整体替换；展开/选择只改状态，不应重跑正则。
        self._code_lines = [line for line in self.lines if not _is_folded_label(line)]
        self.source_body = next((getattr(line, 'source_body', None) for line in self.lines
                                 if getattr(line, 'source_body', None) is not None), None)
        self._foldable = self.collapsible and (
            self.force_folded or len(self._code_lines) > _PREVIEW_LINES or len(self._code_lines) != len(self.lines))
        match = re.search(r"·\s*(\d+)\s*行$", _strip_ansi(self.header).strip())
        self.total_lines = int(match.group(1)) if match else len(self._code_lines)

    @property
    def code_lines(self) -> List[str]:
        return self._code_lines

    @property
    def foldable(self) -> bool:
        return self._foldable


@dataclass
class TuiMessage:
    message_id: Optional[int]
    blocks: List[Block]
    leading_blank: bool = True
    key: int = 0          # 模型内部唯一键：无 message_id 的消息（/getchat 历史）也能被选中/展开
    committed: bool = False  # 兼容旧滚动区接口；全屏 TUI 保留全部消息。
    attention: bool = False
    output_path: Optional[str] = None
    rows_key: Any = field(default=None, repr=False, compare=False)
    rows_cache: List[Tuple[str, ToggleTarget]] = field(default_factory=list, repr=False, compare=False)
    fold_counts: Tuple[int, int] = field(default=(0, 0), repr=False, compare=False)
    created_at: float = field(default_factory=lambda: time.time(), repr=False, compare=False)
    exec_kind: Optional[str] = field(default=None, repr=False, compare=False)
    exec_ops: int = field(default=0, repr=False, compare=False)
    exec_seconds: float = field(default=0.0, repr=False, compare=False)
    exec_label: str = field(default="", repr=False, compare=False)
    exec_media: List[str] = field(default_factory=list, repr=False, compare=False)
    exec_running: bool = field(default=False, repr=False, compare=False)
    exec_step_preview: str = field(default="", repr=False, compare=False)
    call_ops: List[Dict[str, Any]] = field(default_factory=list, repr=False, compare=False)
    has_ai_header: bool = field(default=False, repr=False, compare=False)


def _norm_op_kind(kind: str, label: str = "") -> str:
    k = str(kind or "").strip().lower()
    if k in ("run", "shell", "stdin", "shellkill"):
        return "run"
    if k in ("write", "file_base64"):
        return "write"
    if k in ("edit", "read", "media", "grep", "search", "fetch", "mcp"):
        return k
    lb = str(label or "")
    if any(w in lb for w in ("命令", "终端", "run-x", "shell-x")):
        return "run"
    if "写入" in lb or "write-x" in lb or "file-x" in lb:
        return "write"
    if "修改" in lb or "edit-x" in lb:
        return "edit"
    if "读取" in lb or "read-x" in lb:
        return "read"
    if "媒体" in lb or "生图" in lb:
        return "media"
    if "搜索内容" in lb or "grep" in lb:
        return "grep"
    if "搜索" in lb:
        return "search"
    if "抓取" in lb or "网页" in lb:
        return "fetch"
    return "other"


def _extract_call_ops(msg: TuiMessage) -> List[Dict[str, Any]]:
    """提取一条调用消息里的单步操作列表（优先结构化 data-ops，兼容无元数据旧块）。"""
    if msg.call_ops:
        return msg.call_ops
    ops: List[Dict[str, Any]] = []
    for blk in msg.blocks:
        if not blk.collapsible or _is_result_header(_strip_ansi(blk.header)):
            continue
        hdr = _clean_tui_title(_strip_ansi(blk.header))
        hdr = re.sub(r"\s*·\s*\d+\s*行$", "", hdr)
        code_plains = [_strip_ansi(ln).strip().lstrip("│").strip() for ln in blk.code_lines]
        numbered = [
            re.match(r"^\d+\.\s*([✓✗…·■])\s*([^()]+?)(?:\s*\(([^)]+)\))?(?:\s{2,}(.*))?$", ln)
            for ln in code_plains
        ]
        if len(code_plains) >= 2 and all(numbered):
            for m in numbered:
                badge = m.group(1)
                label = m.group(2).strip()
                state = (m.group(3) or "").strip()
                preview = (m.group(4) or "").strip()
                ops.append({
                    "kind": _norm_op_kind("", label),
                    "label": label,
                    "state": state,
                    "badge": badge,
                    "preview": preview,
                    "body": preview,
                    "path": "",
                })
        else:
            parts = [p.strip() for p in hdr.split(" · ") if p.strip()]
            label = parts[0] if parts else "工具调用"
            state = parts[1] if len(parts) > 1 and parts[1] in ("准备执行", "执行中", "已完成", "失败", "已停止") else ""
            preview = parts[2] if state and len(parts) > 2 else (parts[1] if not state and len(parts) > 1 else "")
            raw_body = blk.source_body if blk.source_body is not None else "\n".join(code_plains)
            if not preview and code_plains:
                preview = code_plains[0][:64]
            ops.append({
                "kind": _norm_op_kind("", label),
                "label": label,
                "state": state,
                "badge": "…" if state in ("执行中", "准备执行") else ("✗" if state == "失败" else "✓"),
                "preview": preview,
                "body": raw_body,
                "path": "",
            })
    return ops


def _result_msg_kind(msg: TuiMessage) -> str:
    if msg.exec_kind == "media":
        if any(re.search(r"\[(?:HTML|SVG|MERMAID)\]", ln, re.I) for ln in msg.exec_media):
            return "visual"
        return "media"
    for blk in msg.blocks:
        if blk.collapsible:
            return _norm_op_kind("", _strip_ansi(blk.header))
    for blk in msg.blocks:
        for ln in blk.lines:
            plain = _strip_ansi(ln).strip()
            if _COMPACT_WRITE_RE.match(plain):
                return "write"
    return "other"


def _extract_result_plain_lines(msg: TuiMessage) -> List[str]:
    if msg.exec_kind == "media":
        return list(msg.exec_media)
    out: List[str] = []
    for blk in msg.blocks:
        if blk.collapsible:
            continue
        for ln in blk.lines:
            plain = _strip_ansi(ln).strip()
            if not plain or plain == "命令":
                continue
            m_write = _COMPACT_WRITE_RE.match(plain)
            out.append("✓ " + m_write.group(1) if m_write else plain)
    return out


def _pair_round_ops(call_msg: TuiMessage, following: Sequence[TuiMessage]) -> Tuple[List[Dict[str, Any]], List[TuiMessage]]:
    """把一轮里的每个操作输入与该轮对应的输出/媒体消息做 1 对 1 配对。"""
    call_ops = _extract_call_ops(call_msg)
    outputs = [m for m in following if m.exec_kind in ("result", "media")]
    out_kinds = [_result_msg_kind(m) for m in outputs]
    used: set = set()
    matched_idx: List[Optional[int]] = [None] * len(call_ops)

    # Pass 1: 按工具类型顺序精确配对（跳过正文视觉预览卡片 visual，留作独立展示）
    for oi, op in enumerate(call_ops):
        op_kind = _norm_op_kind(op.get("kind", ""), op.get("label", ""))
        for ri, rk in enumerate(out_kinds):
            if ri in used or rk == "visual":
                continue
            if rk == op_kind:
                matched_idx[oi] = ri
                used.add(ri)
                break

    # Pass 2: 剩余未配对的非媒体结果按顺序兜底配对
    for oi, op in enumerate(call_ops):
        if matched_idx[oi] is not None:
            continue
        op_kind = _norm_op_kind(op.get("kind", ""), op.get("label", ""))
        for ri, rk in enumerate(out_kinds):
            if ri in used or rk in ("visual", "media"):
                continue
            if op_kind == "media":
                continue
            matched_idx[oi] = ri
            used.add(ri)
            break

    pairs: List[Dict[str, Any]] = []
    for oi, op in enumerate(call_ops):
        ri = matched_idx[oi]
        res_msg = outputs[ri] if ri is not None else None
        extra_media: List[str] = []
        # 生成媒体可能同时产出了 media（📎 文件）与 result 折叠块，附加上去
        if _norm_op_kind(op.get("kind", ""), op.get("label", "")) == "media":
            for ej, ek in enumerate(out_kinds):
                if ej not in used and ek == "media":
                    if res_msg is None:
                        res_msg = outputs[ej]
                        used.add(ej)
                    elif res_msg.exec_kind != "media":
                        extra_media.extend(outputs[ej].exec_media)
                        used.add(ej)
                    break

        res_block = next((b for b in res_msg.blocks if b.collapsible), None) if res_msg else None
        res_plain = _extract_result_plain_lines(res_msg) if res_msg else []
        if extra_media:
            res_plain.extend(extra_media)

        if res_block is not None:
            summary = f"{res_block.total_lines} 行"
        elif res_plain:
            first_plain = res_plain[0]
            if first_plain.startswith("✓ 已写入"):
                summary = "已写入"
            elif first_plain.startswith("📎 "):
                summary = first_plain
            else:
                summary = first_plain[:28] + ("…" if len(first_plain) > 28 else "")
        elif op.get("state") in ("执行中", "准备执行"):
            summary = op.get("state") or ""
        else:
            summary = ""

        pairs.append({
            "op": op,
            "target": (call_msg.key, -(oi + 2)),
            "call_msg": call_msg,
            "result_msg": res_msg,
            "result_block": res_block,
            "result_plain": res_plain,
            "output_summary": summary,
        })

    unmatched = [outputs[ri] for ri in range(len(outputs)) if ri not in used]
    return pairs, unmatched


def _split_group_rounds(items: Sequence[TuiMessage]) -> List[Tuple[TuiMessage, List[TuiMessage]]]:
    rounds: List[Tuple[TuiMessage, List[TuiMessage]]] = []
    cur_call: Optional[TuiMessage] = None
    cur_rest: List[TuiMessage] = []
    for msg in items:
        if msg.exec_kind in ("call", "prose_call"):
            if cur_call is not None:
                rounds.append((cur_call, cur_rest))
            cur_call = msg
            cur_rest = []
        elif cur_call is not None:
            cur_rest.append(msg)
    if cur_call is not None:
        rounds.append((cur_call, cur_rest))
    return rounds


def segment_lines(lines: Sequence[str]) -> List[Block]:
    """把渲染好的 ANSI 行切成 [散文 | 折叠块] 序列。

    折叠块 = 块头行 +（跳过空行）≥1 行代码条 +（跳过空行）可选「已折叠 K 行」。
    没有块头的代码条（普通 markdown 代码、折叠关）一律当散文原样显示。
    """
    blocks: List[Block] = []
    prose: List[str] = []

    def _flush() -> None:
        if prose:
            blocks.append(Block(list(prose), collapsible=False))
            prose.clear()

    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        hdr = _match_header(lines, i)
        if hdr is not None:
            line, j = hdr
            while j < n and not _strip_ansi(lines[j]).strip():
                j += 1
            if j < n and _is_code_bar(lines[j]):
                body: List[str] = []
                while j < n and _is_code_bar(lines[j]):
                    body.append(lines[j])
                    j += 1
                k = j
                while k < n and not _strip_ansi(lines[k]).strip():
                    k += 1
                if k < n and _is_folded_label(lines[k]):
                    body.append(lines[k])
                    j = k + 1
                _flush()
                blocks.append(Block(body, collapsible=True, header=line, force_folded=bool(getattr(line, 'force_folded', False))))
                i = j
                continue
            line = lines[i]
        prose.append(line)
        i += 1
    _flush()
    return blocks


class MessageModel:
    """全量消息 + 每个折叠块的展开态（以 message_id 为键，历史消息也能原地改）。"""

    def __init__(self, palette: Optional[Palette] = None, preview_lines: int = _PREVIEW_LINES) -> None:
        self.palette = palette or Palette(False)
        self.preview_lines = max(0, preview_lines)
        self.messages: List[TuiMessage] = []
        self._index: Dict[int, TuiMessage] = {}   # message_id → 消息
        self._keyed: Dict[int, TuiMessage] = {}   # 内部 key → 消息
        self._next_anon = -1
        self.revision = 0  # 每次变更自增，渲染层据此复用缓存
        self._counts_cache = (0, 0)
        self._targets_revision = -1
        self._targets_cache: List[Tuple[Any, int]] = []
        self._series_expanded: Dict[Any, bool] = {}
        self._pair_expanded: Dict[Tuple[Any, int], bool] = {}
        self._groups_revision = -1
        self._groups_cache: List[Tuple[str, Any, bool]] = []

    def _touch(self) -> None:
        self.revision += 1

    def _changed_message(self, msg: TuiMessage) -> None:
        folds = [block for block in msg.blocks if block.foldable]
        counts = (len(folds), sum(block.expanded for block in folds))
        self._counts_cache = tuple(
            old + new - previous
            for old, new, previous in zip(self._counts_cache, counts, msg.fold_counts))
        msg.fold_counts = counts
        (msg.exec_kind, msg.exec_ops, msg.exec_seconds,
         msg.exec_label, msg.exec_media, msg.exec_running, msg.exec_step_preview) = _classify_exec_message(msg)
        msg.has_ai_header = bool(
            msg.blocks and not msg.blocks[0].collapsible and msg.blocks[0].lines
            and _strip_ansi(msg.blocks[0].lines[0]).strip() == "XGent"
        )
        msg.rows_key = None
        msg.rows_cache = []

    def upsert(self, message_id: Optional[int], lines: Sequence[str],
               leading_blank: bool = True) -> None:
        """新增或原地替换；替换时按「第几个折叠块」保留展开态（流式编辑不把
        用户展开的块收回去）。message_id 为 None 一律追加。"""
        blocks = segment_lines(lines)
        attention = any(_strip_ansi(line).lstrip().startswith(("❌", "⚠")) for line in lines)
        output_path = next((getattr(line, 'output_path', None) for line in lines
                            if getattr(line, 'output_path', None)), None)
        call_ops = next((getattr(line, 'call_ops', None) for line in lines
                         if getattr(line, 'call_ops', None)), None) or []
        if not output_path:
            # 旧结果只有可见路径行；仍需通过 command_outputs 白名单才能读取。
            for line in lines:
                match = re.match(r'^\s*(?:完整输出|输出存档（已截断）):\s*`?(.+?)`?\s*$', _strip_ansi(line))
                if match and match[1].strip('`').endswith('.txt'):
                    output_path = match[1].strip('`')
                    break
        old = self._index.get(message_id) if message_id is not None else None
        if old is not None:
            old_folds = [b for b in old.blocks if b.foldable]
            new_folds = [b for b in blocks if b.foldable]
            for ob, nb in zip(old_folds, new_folds):
                if ob.force_folded == nb.force_folded:
                    nb.expanded = ob.expanded
            if attention and not old.attention:
                for block in new_folds:
                    block.expanded = True
            old.attention = attention
            old.output_path = output_path
            old.call_ops = list(call_ops)
            old.blocks = blocks
            old.leading_blank = leading_blank
            self._changed_message(old)
            if old.committed:
                # 已写进滚动区的消息又被编辑（少见：旧菜单被点）：滚动区改不了，
                # 挪到末尾重新进实时区，稍后作为新的一份写出。
                old.committed = False
                try:
                    self.messages.remove(old)
                except ValueError:
                    pass
                self.messages.append(old)
        else:
            if message_id is not None:
                key = message_id
            else:
                key, self._next_anon = self._next_anon, self._next_anon - 1
            msg = TuiMessage(
                message_id, blocks, leading_blank, key,
                attention=attention, output_path=output_path, call_ops=list(call_ops),
            )
            if attention:
                for block in blocks:
                    if block.foldable:
                        block.expanded = True
            self.messages.append(msg)
            self._changed_message(msg)
            self._keyed[key] = msg
            if message_id is not None:
                self._index[message_id] = msg
        self._touch()

    def has(self, message_id: int) -> bool:
        return message_id in self._index

    def remove(self, message_id: int) -> bool:
        msg = self._index.pop(message_id, None)
        if msg is None:
            return False
        self._keyed.pop(msg.key, None)
        self._series_expanded.pop(msg.key, None)
        self._pair_expanded = {k: v for k, v in self._pair_expanded.items() if k[0] != msg.key}
        self._counts_cache = tuple(a - b for a, b in zip(self._counts_cache, msg.fold_counts))
        try:
            self.messages.remove(msg)
        except ValueError:
            pass
        self._touch()
        return True

    def retain(self, ordered_keys):
        """Reconcile a history window while preserving blocks, expansion and caches."""
        items = [self._keyed[key] for key in ordered_keys if key in self._keyed]
        if [m.key for m in items] == [m.key for m in self.messages]:
            return
        self.messages = items
        self._keyed = {m.key: m for m in items}
        self._index = {m.message_id: m for m in items if m.message_id is not None}
        self._series_expanded = {k: v for k, v in self._series_expanded.items() if k in self._keyed}
        self._pair_expanded = {k: v for k, v in self._pair_expanded.items() if k[0] in self._keyed}
        self._counts_cache = tuple(sum(m.fold_counts[i] for m in items) for i in range(2))
        self._touch()

    def _build_render_groups(self, msgs: Sequence[TuiMessage]) -> List[Tuple[str, Any, bool]]:
        """把连续的纯工具调用轮合并为执行序列，把带中间文字的工具轮合并为紧凑回合步骤。"""
        groups: List[Tuple[str, Any, bool]] = []
        i, n = 0, len(msgs)
        prev_was_exec = False
        while i < n:
            msg = msgs[i]
            if msg.exec_kind == "call":
                j = i + 1
                while j < n and msgs[j].exec_kind in ("call", "result", "media", "round", "token", "thinking"):
                    j += 1
                chunk = list(msgs[i:j])
                if len(chunk) >= 2 or chunk[0].exec_running:
                    groups.append(("series", chunk, prev_was_exec))
                    prev_was_exec = True
                    i = j
                    continue
            if msg.exec_kind == "prose_call":
                j = i + 1
                while j < n and msgs[j].exec_kind in ("result", "media", "round", "token", "thinking"):
                    j += 1
                chunk = list(msgs[i:j])
                if len(chunk) >= 2:
                    groups.append(("turn_step", chunk, prev_was_exec))
                    prev_was_exec = True
                    i = j
                    continue
            if msg.exec_kind == "thinking":
                groups.append(("thinking", msg, prev_was_exec))
                prev_was_exec = True
                i += 1
                continue
            suppress_ai = prev_was_exec and msg.has_ai_header
            groups.append(("single", msg, suppress_ai))
            prev_was_exec = msg.exec_kind in ("call", "prose_call", "result", "media", "round", "thinking")
            i += 1
        return groups

    def _groups(self) -> List[Tuple[str, Any, bool]]:
        if self._groups_revision != self.revision:
            self._groups_cache = self._build_render_groups(self.messages)
            self._groups_revision = self.revision
        return self._groups_cache

    def _series_for_anchor(self, key: Any) -> Optional[List[TuiMessage]]:
        for kind, payload, _sup in self._groups():
            if kind in ("series", "turn_step") and payload[0].key == key:
                return payload
        return None

    def _block(self, target: ToggleTarget) -> Optional[Block]:
        if target is None or target[1] < 0:
            return None
        msg = self._keyed.get(target[0])
        if msg is None or not (0 <= target[1] < len(msg.blocks)):
            return None
        blk = msg.blocks[target[1]]
        return blk if blk.foldable else None

    def _pair_for_target(self, target: ToggleTarget) -> Optional[Dict[str, Any]]:
        if target is None or target[1] > -2:
            return None
        for kind, payload, _sup in self._groups():
            if kind not in ("series", "turn_step"):
                continue
            for call_msg, rest in _split_group_rounds(payload):
                if call_msg.key != target[0]:
                    continue
                pairs, _ = _pair_round_ops(call_msg, rest)
                for pair in pairs:
                    if pair["target"] == target:
                        return pair
        return None

    def toggle(self, message_id: Any, block_idx: int) -> bool:
        if block_idx == -1:
            if self._series_for_anchor(message_id) is None:
                return False
            self._series_expanded[message_id] = not self._series_expanded.get(message_id, False)
            self._touch()
            return True
        if block_idx <= -2:
            target = (message_id, block_idx)
            if self._pair_for_target(target) is None:
                return False
            self._pair_expanded[target] = not self._pair_expanded.get(target, False)
            self._touch()
            return True
        blk = self._block((message_id, block_idx))
        if blk is None:
            return False
        blk.expanded = not blk.expanded
        self._changed_message(self._keyed[message_id])
        self._touch()
        return True

    def is_expanded(self, target: ToggleTarget) -> bool:
        if target is not None and target[1] == -1:
            return bool(self._series_expanded.get(target[0], False))
        if target is not None and target[1] <= -2:
            return bool(self._pair_expanded.get(target, False))
        blk = self._block(target)
        return bool(blk and blk.expanded)

    def set_all_expanded(self, expanded: bool) -> None:
        for kind, payload, _sup in self._groups():
            if kind in ("series", "turn_step"):
                self._series_expanded[payload[0].key] = expanded
                for call_msg, rest in _split_group_rounds(payload):
                    pairs, _ = _pair_round_ops(call_msg, rest)
                    for pair in pairs:
                        self._pair_expanded[pair["target"]] = expanded
        for msg in self.messages:
            for blk in msg.blocks:
                if blk.foldable:
                    blk.expanded = expanded
            self._changed_message(msg)
        self._touch()

    def foldable_targets(self) -> List[Tuple[Any, int]]:
        """按显示顺序列出全部当前可见的折叠目标（收起的总览只暴露总览头）。"""
        if self._targets_revision == self.revision:
            return self._targets_cache
        out: List[Tuple[Any, int]] = []
        for kind, payload, _sup in self._groups():
            if kind in ("series", "turn_step"):
                anchor = payload[0].key
                out.append((anchor, -1))
                if self._series_expanded.get(anchor, False):
                    for call_msg, rest in _split_group_rounds(payload):
                        pairs, unmatched = _pair_round_ops(call_msg, rest)
                        for pair in pairs:
                            out.append(pair["target"])
                        for extra in unmatched:
                            if extra.exec_kind != "result":
                                continue
                            for bi, blk in enumerate(extra.blocks):
                                if blk.foldable:
                                    out.append((extra.key, bi))
            elif kind == "thinking":
                continue
            else:
                msg = payload
                for bi, blk in enumerate(msg.blocks):
                    if blk.foldable:
                        out.append((msg.key, bi))
        self._targets_revision = self.revision
        self._targets_cache = out
        return out

    def message_of(self, target: ToggleTarget) -> Optional[TuiMessage]:
        if not target:
            return None
        if target[1] == -1:
            series = self._series_for_anchor(target[0])
            if series:
                with_path = next((m for m in reversed(series) if m.output_path), None)
                return with_path or series[0]
        if target[1] <= -2:
            pair = self._pair_for_target(target)
            if pair is not None:
                res = pair.get("result_msg")
                if res is not None and res.output_path:
                    return res
                return res or pair.get("call_msg")
        return self._keyed.get(target[0])

    def copy_text_for(self, target: ToggleTarget) -> Optional[str]:
        """为选中的普通折叠块或配对操作生成剪贴板纯文本。"""
        if target is None:
            return None
        if target[1] <= -2:
            pair = self._pair_for_target(target)
            if pair is None:
                return None
            op = pair["op"]
            parts: List[str] = []
            in_body = str(op.get("body") or op.get("path") or op.get("preview") or "").strip()
            if in_body:
                parts.append("输入:\n" + in_body)
            res_block = pair.get("result_block")
            res_plain = pair.get("result_plain") or []
            if res_block is not None:
                parts.append("输出:\n" + block_text(res_block, whole=False))
            elif res_plain:
                parts.append("输出:\n" + "\n".join(res_plain))
            return "\n\n".join(parts) if parts else None
        blk = self._block(target)
        return block_text(blk, whole=False) if blk is not None else None

    def counts(self) -> Tuple[int, int]:
        """(折叠块总数, 已展开数)，给状态栏用。"""
        return self._counts_cache

    def _header_row(self, blk: Block, selected: bool, indent_override: Optional[str] = None) -> str:
        """单行块头：箭头 + 协议名 + 次要行数；不用背景色标签。"""
        pal = self.palette
        plain = _strip_ansi(blk.header)
        indent = indent_override if indent_override is not None else plain[:len(plain) - len(plain.lstrip(" "))]
        text = plain.strip()
        name, sep, rest = text.rpartition(" · ")
        if not sep:
            name, rest = text, ""
        if pal.enabled:
            name = _clean_tui_title(name)
            rest = _strip_vs16(rest)
            if rest and re.fullmatch(r"\d+\s*行", rest):
                if name.endswith("个操作") or (rest == "1 行" and " · " in name):
                    rest = ""
        arrow = ("▾" if blk.expanded else "▸") if blk.foldable else "■"
        lead = (indent[:-2] if len(indent) >= 2 else "") + pal.paint("❯ ", pal.accent, pal.bold) if selected else indent
        tag = pal.paint(name, pal.accent, pal.bold if selected else "") if pal.enabled else f"[{name}]"
        tail = pal.paint(f" · {rest}", pal.muted) if rest else ""
        mark = pal.paint(arrow, pal.accent, pal.bold) if selected else pal.paint(arrow, pal.accent)
        return f"{lead}{mark} {tag}{tail}"

    def _series_header_row(self, title: str, expanded: bool, selected: bool, *, running: bool = False) -> str:
        pal = self.palette
        arrow = "▾" if expanded else ("⠋" if running else "▸")
        lead = pal.paint("❯ ", pal.accent, pal.bold) if selected else "  "
        mark_style = pal.accent if (selected or running) else pal.muted
        mark = pal.paint(arrow, mark_style, pal.bold if selected else "")
        label = pal.paint(title, pal.accent if selected else pal.muted, pal.bold if selected else "") if pal.enabled else title
        return f"{lead}{mark} {label}"

    def _render_paired_op_rows(self, rail: str, pair: Dict[str, Any],
                               selected: ToggleTarget) -> List[Tuple[str, ToggleTarget]]:
        """单个配对操作：收起为「▸ 操作名  输入预览 · 输出摘要」，展开同屏显示「输入 + 输出」。"""
        pal = self.palette
        op = pair["op"]
        target: ToggleTarget = pair["target"]
        is_sel = (target == selected)
        expanded = bool(self._pair_expanded.get(target, False))
        state = str(op.get("state") or "")
        running = state in ("执行中", "准备执行")
        failed = state == "失败"

        arrow = "▾" if expanded else ("⠋" if running else "▸")
        lead = pal.paint("❯ ", pal.accent, pal.bold) if is_sel else "  "
        mark_color = pal.err if failed else (pal.accent if (is_sel or running) else pal.accent)
        mark = pal.paint(arrow, mark_color, pal.bold if is_sel else "")

        label = str(op.get("label") or "工具调用")
        elapsed = op.get("elapsed")
        dur_str = f" · {elapsed:.1f}s" if isinstance(elapsed, (int, float)) and elapsed >= 0 else ""
        state_str = f" · {state}" if state in ("执行中", "准备执行", "失败", "已停止") else ""
        head_tag = pal.paint(label + state_str + dur_str, pal.err if failed else pal.accent, pal.bold if is_sel else "") if pal.enabled else f"[{label}{state_str}{dur_str}]"

        preview = str(op.get("preview") or op.get("path") or "").strip()
        if len(preview) > 52:
            preview = preview[:51] + "…"
        preview_part = ("  " + preview) if preview else ""

        out_sum = str(pair.get("output_summary") or "").strip()
        if out_sum and out_sum == preview:
            out_sum = ""
        tail_part = pal.paint(f" · {out_sum}", pal.muted) if out_sum else ""

        rows: List[Tuple[str, ToggleTarget]] = [(f"{rail}{lead}{mark} {head_tag}{preview_part}{tail_part}", target)]
        if not expanded:
            return rows

        sub = rail + "    "
        bar = pal.paint("│", pal.muted)
        # 1) 输入段
        in_lines: List[str] = []
        op_path = str(op.get("path") or "").strip()
        op_body = str(op.get("body") or "").strip("\n")
        if op_path and op_path != op_body.strip():
            in_lines.append(op_path)
        if op_body:
            in_lines.extend(op_body.splitlines())
        elif not in_lines and preview:
            in_lines.append(preview)
        if in_lines:
            rows.append((sub + pal.paint("输入", pal.muted), target))
            for il in in_lines:
                rows.append((f"{sub}{bar} {pal.paint(il, pal.code) if pal.enabled else il}", target))

        # 2) 输出段
        res_block = pair.get("result_block")
        res_plain = pair.get("result_plain") or []
        if res_block is not None:
            out_hdr = f"输出 · {res_block.total_lines} 行"
            rows.append((sub + pal.paint(out_hdr, pal.muted), target))
            for ln in res_block.lines:
                if _is_folded_label(ln):
                    rows.append((sub + self._label_row(res_block, ln).lstrip(" "), None))
                else:
                    rows.append((sub + ln.lstrip(" "), target))
        elif res_plain:
            rows.append((sub + pal.paint("输出", pal.muted), target))
            for pl in res_plain:
                if pl.startswith("✓ ") and pal.enabled:
                    rows.append((f"{sub}{bar} {pal.paint('✓', pal.ok)} {pl[2:]}", target))
                else:
                    rows.append((f"{sub}{bar} {pl}", target))
        else:
            wait_txt = "等待输出…" if running else "(无输出)"
            rows.append((sub + pal.paint("输出", pal.muted), target))
            rows.append((f"{sub}{bar} {pal.paint(wait_txt, pal.muted)}", target))
        return rows

    def _render_timeline_items(self, items: Sequence[TuiMessage], selected: ToggleTarget,
                               *, show_round_headers: bool) -> List[Tuple[str, ToggleTarget]]:
        pal = self.palette
        rows: List[Tuple[str, ToggleTarget]] = []
        rail = "  " + pal.paint("│", pal.muted) + " "
        for round_no, (call_msg, rest) in enumerate(_split_group_rounds(items), start=1):
            if show_round_headers:
                r_dur = _format_exec_duration(call_msg.exec_seconds + sum(m.exec_seconds for m in rest))
                r_head = f"第 {round_no} 轮 · {call_msg.exec_ops} 个操作" + (f" · {r_dur}" if r_dur else "")
                rows.append((rail + pal.paint(r_head, pal.muted), None))
            pairs, unmatched = _pair_round_ops(call_msg, rest)
            for pair in pairs:
                rows.extend(self._render_paired_op_rows(rail, pair, selected))
            for extra in unmatched:
                if extra.exec_kind == "media":
                    for ml in extra.exec_media:
                        rows.append((rail + "  " + ml, None))
                elif extra.exec_kind == "result":
                    has_fold = any(b.collapsible for b in extra.blocks)
                    if has_fold:
                        for bi, blk in enumerate(extra.blocks):
                            if not blk.collapsible:
                                continue
                            target: ToggleTarget = (extra.key, bi) if blk.foldable else None
                            rows.append((rail + self._header_row(blk, target is not None and target == selected, indent_override="  "), target))
                            if blk.foldable and not blk.expanded:
                                for ln in blk.code_lines[:self.preview_lines]:
                                    rows.append((rail + "  " + ln.lstrip(" "), target))
                                continue
                            for ln in blk.lines:
                                if _is_folded_label(ln):
                                    rows.append((rail + self._label_row(blk, ln).lstrip(" "), None))
                                else:
                                    rows.append((rail + "  " + ln.lstrip(" "), target))
                    else:
                        for pl in _extract_result_plain_lines(extra):
                            if pl.startswith("✓ ") and pal.enabled:
                                rows.append((rail + "  " + pal.paint("✓", pal.ok) + " " + pl[2:], None))
                            else:
                                rows.append((rail + "  " + pl, None))
        return rows

    def _series_rows(self, group: List[TuiMessage], selected: ToggleTarget,
                     hint: Optional[str], *, is_tail: bool,
                     suppress_ai_header: bool) -> List[Tuple[str, ToggleTarget]]:
        pal = self.palette
        anchor = group[0]
        series_target: ToggleTarget = (anchor.key, -1)
        expanded = bool(self._series_expanded.get(anchor.key, False))
        call_msgs = [m for m in group if m.exec_kind == "call"]
        rounds = len(call_msgs)
        total_ops = sum(m.exec_ops for m in call_msgs)
        if total_ops <= 0:
            total_ops = max(1, sum(m.exec_ops for m in group if m.exec_kind == "round"))
        total_secs = sum(m.exec_seconds for m in group)
        dur = _format_exec_duration(total_secs)
        media_lines = [ln for m in group if m.exec_kind == "media" for ln in m.exec_media]
        last_call_idx = max((idx for idx, m in enumerate(group) if m.exec_kind == "call"), default=-1)
        has_after_last_call = any(
            m.exec_kind == "result" or (m.exec_kind == "round" and not m.exec_running)
            for m in group[last_call_idx + 1:]
        )
        tail_thinking = group[-1].exec_kind == "thinking"
        any_live_round = any(m.exec_kind == "round" and m.exec_running for m in group[last_call_idx + 1:])
        is_running = tail_thinking or any_live_round or any(m.exec_running for m in call_msgs[-1:]) or (is_tail and not has_after_last_call)
        live_preview = ""
        if is_running and not tail_thinking and call_msgs:
            live_preview = call_msgs[-1].exec_step_preview

        if is_running:
            phase = " · 思考中…" if tail_thinking else (f" · {call_msgs[-1].exec_label}" if call_msgs and call_msgs[-1].exec_label else "")
            summary = f"正在执行 · 第 {rounds} 轮，{total_ops} 个操作{phase}" + (f" · {dur}" if dur else "")
        else:
            verb = f" · {call_msgs[0].exec_label}" if rounds == 1 and call_msgs[0].exec_label else ""
            summary = f"共执行 {rounds} 轮，{total_ops} 个操作{verb}" + (f" · {dur}" if dur else "")

        rows: List[Tuple[str, ToggleTarget]] = []
        if not suppress_ai_header and any(m.has_ai_header for m in group):
            rows.append((pal.paint("XGent", pal.accent, pal.bold), None))
        rows.append((self._series_header_row(summary, expanded, selected == series_target, running=is_running), series_target))

        if not expanded:
            if is_running and live_preview:
                rows.append(("    " + pal.paint("└ " + live_preview, pal.muted), None))
            for ml in media_lines:
                rows.append(("  " + ml, None))
            return rows

        rows.extend(self._render_timeline_items(group, selected, show_round_headers=(rounds >= 2)))
        if is_running and tail_thinking:
            rail = "  " + pal.paint("│", pal.muted) + " "
            rows.append((rail + "  " + pal.paint("⠋ 思考中…", pal.muted), None))
        return rows

    def _turn_step_rows(self, group: List[TuiMessage], selected: ToggleTarget,
                        hint: Optional[str], *, is_tail: bool,
                        suppress_ai_header: bool) -> List[Tuple[str, ToggleTarget]]:
        """带中间散文的执行轮：保留散文和视觉摘要可见，将该轮工具调用+输出折成单行可展开时间线。"""
        pal = self.palette
        anchor = group[0]
        step_target: ToggleTarget = (anchor.key, -1)
        expanded = bool(self._series_expanded.get(anchor.key, False))
        ops = anchor.exec_ops or max(1, sum(m.exec_ops for m in group[1:] if m.exec_kind == "round"))
        total_secs = sum(m.exec_seconds for m in group)
        dur = _format_exec_duration(total_secs)
        media_lines = [ln for m in group[1:] if m.exec_kind == "media" for ln in m.exec_media]
        has_after = any(
            m.exec_kind == "result" or (m.exec_kind == "round" and not m.exec_running)
            for m in group[1:]
        )
        tail_thinking = group[-1].exec_kind == "thinking"
        any_live_round = any(m.exec_kind == "round" and m.exec_running for m in group[1:])
        is_running = tail_thinking or any_live_round or anchor.exec_running or (is_tail and not has_after)

        rows: List[Tuple[str, ToggleTarget]] = []
        if not suppress_ai_header and anchor.has_ai_header:
            rows.append((pal.paint("XGent", pal.accent, pal.bold), None))
        # 展示本轮散文与视觉摘要（跳过抬头 XGent 与中间轮次用量脚注）
        for bi, blk in enumerate(anchor.blocks):
            if blk.collapsible:
                continue
            in_usage = False
            for li, raw_ln in enumerate(blk.lines):
                plain = _strip_ansi(raw_ln).strip()
                if bi == 0 and li == 0 and plain == "XGent":
                    continue
                if _LIVE_HINT_LINE_RE.match(plain):
                    continue
                if not in_usage and plain and _USAGE_LINE_RE.match(plain):
                    in_usage = True
                if in_usage:
                    continue
                rows.append((raw_ln, None))
        while rows and not _strip_ansi(rows[-1][0]).strip():
            rows.pop()

        verb = f" · {anchor.exec_label}" if anchor.exec_label else ""
        if is_running:
            phase = " · 思考中…" if tail_thinking else verb
            summary = f"正在执行 · {ops} 个操作{phase}" + (f" · {dur}" if dur else "")
        else:
            summary = f"已执行 {ops} 个操作{verb}" + (f" · {dur}" if dur else "")
        rows.append((self._series_header_row(summary, expanded, selected == step_target, running=is_running), step_target))

        if not expanded:
            if is_running and not tail_thinking and anchor.exec_step_preview:
                rows.append(("    " + pal.paint("└ " + anchor.exec_step_preview, pal.muted), None))
            for ml in media_lines:
                rows.append(("  " + ml, None))
            return rows

        rows.extend(self._render_timeline_items(group, selected, show_round_headers=False))
        if is_running and tail_thinking:
            rail = "  " + pal.paint("│", pal.muted) + " "
            rows.append((rail + "  " + pal.paint("⠋ 思考中…", pal.muted), None))
        return rows

    def _label_row(self, blk: Block, ln: str) -> str:
        pal = self.palette
        indent = _strip_ansi(blk.header)[:2]
        return indent + pal.paint(f"┄┄ {_strip_ansi(ln).strip()} ┄┄", pal.muted, pal.italic)

    def _hidden_count(self, blk: Block) -> int:
        return max(0, blk.total_lines - self.preview_lines)

    def _message_rows(self, msg: TuiMessage, selected: ToggleTarget,
                      hint: Optional[str], *, suppress_ai_header: bool = False) -> List[Tuple[str, ToggleTarget]]:
        pal = self.palette
        rows: List[Tuple[str, ToggleTarget]] = []
        skip_first_ai = suppress_ai_header and msg.has_ai_header
        for bi, blk in enumerate(msg.blocks):
            if not blk.collapsible:
                lines = blk.lines[1:] if (skip_first_ai and bi == 0) else blk.lines
                rows.extend((ln, None) for ln in lines)
                continue
            target: ToggleTarget = (msg.key, bi) if blk.foldable else None
            rows.append((self._header_row(blk, target is not None and target == selected), target))
            if blk.foldable and not blk.expanded:
                rows.extend((ln, target) for ln in blk.code_lines[:self.preview_lines])
                if hint:
                    indent = _strip_ansi(blk.header)[:2]
                    rows.append((indent + pal.paint(
                        f"  … 还有 {self._hidden_count(blk)} 行 · {hint}", pal.muted, pal.italic), None))
                continue
            for ln in blk.lines:
                if _is_folded_label(ln):
                    rows.append((self._label_row(blk, ln), None))
                else:
                    rows.append((ln, target))
        return rows

    def render_rows(self, selected: ToggleTarget = None,
                    messages: Optional[Sequence[TuiMessage]] = None,
                    hint: Optional[str] = None) -> List[Tuple[str, ToggleTarget]]:
        """摊平成 (行文本, 折叠目标)。

        可折叠块：收起 = 块头 + 前 3 行预览（hint 给了就再加一行「… 还有 N 行 · hint」）；
        展开 = 块头 + 完整正文；旧预览的「已折叠 K 行」只作缺失说明。≤3 行的块整块显示、不带目标。
        「已折叠 K 行」只是文字，不带目标。连续的纯工具执行轮自动合并成一条总折叠。
        """
        groups = self._groups() if messages is None else self._build_render_groups(list(messages))
        rows: List[Tuple[str, ToggleTarget]] = []
        total_groups = len(groups)
        for gi, (kind, payload, suppress_ai) in enumerate(groups):
            if kind == "series":
                anchor = payload[0]
                if gi > 0 and anchor.leading_blank:
                    rows.append(("", None))
                rows.extend(self._series_rows(
                    payload, selected, hint,
                    is_tail=(gi == total_groups - 1),
                    suppress_ai_header=suppress_ai,
                ))
                continue
            if kind == "turn_step":
                anchor = payload[0]
                if gi > 0 and anchor.leading_blank:
                    rows.append(("", None))
                rows.extend(self._turn_step_rows(
                    payload, selected, hint,
                    is_tail=(gi == total_groups - 1),
                    suppress_ai_header=suppress_ai,
                ))
                continue
            if kind == "thinking":
                msg = payload
                pal = self.palette
                if gi > 0 and msg.leading_blank and not suppress_ai:
                    rows.append(("", None))
                if not suppress_ai and msg.has_ai_header:
                    rows.append((pal.paint("XGent", pal.accent, pal.bold), None))
                label = msg.exec_label or "思考中…"
                rows.append(("  " + pal.paint("⠋", pal.accent) + " " + pal.paint(label, pal.muted), None))
                continue
            msg = payload
            if gi > 0 and msg.leading_blank:
                rows.append(("", None))
            # 选中块只影响所在消息；流式更新也只使对应消息的布局失效。
            local_selected = selected if selected is not None and selected[0] == msg.key else None
            key = (local_selected, hint, suppress_ai)
            if msg.rows_key != key:
                msg.rows_cache = self._message_rows(msg, local_selected, hint, suppress_ai_header=suppress_ai)
                msg.rows_key = key
            rows.extend(msg.rows_cache)
        return rows

    def commit_rows(self, msg: TuiMessage, first: bool = False) -> List[str]:
        """写进终端滚动区的那几行（收起的块带「… 还有 N 行 · Ctrl+T 展开查看」）。"""
        rows = [t for t, _ in self._message_rows(msg, None, "Ctrl+T 展开查看")]
        return ([""] if (msg.leading_blank and not first) else []) + rows

    def live_messages(self) -> List[TuiMessage]:
        return [m for m in self.messages if not m.committed]



@lru_cache(maxsize=1024)
def _cached_paragraph(text: str, width: int) -> tuple:
    return tuple(wrap_line(text, width))


def _tui_wrap_text(text: str, width: int) -> Sequence[str]:
    # 累计流式文本的旧段落保持不变；只重排新段落。巨段落不进入缓存。
    return _cached_paragraph(text, width) if len(text) <= 2048 else wrap_line(text, width)


class _SourceCodeLine(str):
    def __new__(cls, text: str, source_body: str):
        value = super().__new__(cls, text)
        value.source_body = source_body
        return value


class _ArchiveLine(str):
    """Carry display-only archive / paired-op metadata through the existing list-of-lines API."""
    def __new__(cls, text: str, output_path: Optional[str] = None, call_ops: Optional[List[Dict[str, Any]]] = None):
        value = super().__new__(cls, text)
        value.output_path = output_path
        value.call_ops = call_ops or []
        return value


class TuiMessageRenderer(MessageRenderer):
    """只供全屏 TUI 使用：无双横线气泡/整行底色，legacy 和其他通道不变。"""
    interactive_folds = True

    def __init__(self, palette: Palette, width: int):
        super().__init__(palette, width, wrap_text=_tui_wrap_text)

    def _render_pre(self, raw: str, body_width: int) -> List[str]:
        lines = super()._render_pre(raw, body_width)
        if lines:
            lines[0] = _SourceCodeLine(lines[0], html.unescape(re.sub(r"<[^>]+>", "", raw)))
        return lines

    def _indent_pre_line(self, line: str, indent: str) -> str:
        if hasattr(line, 'source_body'):
            return _SourceCodeLine(indent + line, line.source_body)
        return indent + line

    def render_text(self, text: str, parse_mode: Any = None, indent: str = "  ") -> List[str]:
        lines = super().render_text(text, parse_mode, indent)
        if lines and self.palette.enabled:
            cleaned: List[str] = []
            for ln in lines:
                val = _strip_vs16(ln)
                if "◦" in val:
                    val = _NESTED_BULLET_RE.sub(r"\1·\2", val)
                if hasattr(ln, 'source_body'):
                    val = _SourceCodeLine(val, ln.source_body)
                elif getattr(ln, 'force_folded', False):
                    from .cli_render import CompactFoldHeader
                    val = CompactFoldHeader(val)
                cleaned.append(val)
            lines = cleaned
        if lines and parse_mode is not None and "html" in str(parse_mode).lower():
            raw_html = str(text)
            out_match = re.search(r'<blockquote\b[^>]*\bdata-output-path="([^"]+)"', raw_html)
            ops_match = re.search(r'<blockquote\b[^>]*\bdata-ops="([^"]+)"', raw_html)
            out_path = html.unescape(out_match[1]) if out_match else None
            parsed_ops: List[Dict[str, Any]] = []
            if ops_match:
                try:
                    loaded = json.loads(html.unescape(ops_match[1]))
                    if isinstance(loaded, list):
                        parsed_ops = [item for item in loaded if isinstance(item, dict)]
                except Exception:
                    parsed_ops = []
            if out_path or parsed_ops:
                line = _ArchiveLine(lines[0], output_path=out_path, call_ops=parsed_ops)
                line.force_folded = bool(getattr(lines[0], 'force_folded', False))
                if hasattr(lines[0], 'source_body'):
                    line.source_body = lines[0].source_body
                lines[0] = line
        return lines

    def render_message(self, text: str, buttons: Sequence[Tuple[str, str]] = (),
                       parse_mode: Any = None, title: str = "XGent",
                       marker: str = "◆", style: str = "ai") -> List[str]:
        lines = self.render_text(text, parse_mode, indent="  ")
        menu_buttons, _hints = split_control_buttons(buttons)
        button_lines = self.render_buttons(menu_buttons, indent="  ")
        if button_lines:
            if lines:
                lines.append("")
            lines.extend(button_lines)
        if not any(line.strip() for line in lines):
            return []
        pal = self.palette
        if style == "token":
            return [pal.paint(_strip_ansi(line), pal.muted) for line in lines]
        if not menu_buttons:
            if style == "system" and len(lines) == 1:
                sys_plain = _strip_ansi(lines[0]).strip()
                if _COMPACT_ROUND_RE.match(sys_plain) or (
                    _LIVE_ROUND_STATUS_RE.match(sys_plain)
                    and not any(w in sys_plain for w in ("停止", "失败", "超过", "超限"))
                ):
                    return ["  " + pal.paint("└ " + sys_plain, pal.muted)]
            if style == "cmd" and lines:
                if _is_fold_header(lines[0]):
                    return lines
                if len(lines) == 1:
                    m_write = _COMPACT_WRITE_RE.match(_strip_ansi(lines[0]).strip())
                    if m_write:
                        if pal.enabled:
                            return ["  " + pal.paint("✓", pal.ok) + " " + m_write.group(1)]
                        return lines
        if pal.enabled and style == "ai" and not menu_buttons:
            in_usage = False
            styled_lines: List[str] = []
            for ln in lines:
                plain = _strip_ansi(ln).strip()
                if not in_usage and plain and _USAGE_LINE_RE.match(plain):
                    in_usage = True
                if in_usage and plain:
                    indent = ln[:len(ln) - len(ln.lstrip(" "))]
                    styled_lines.append(indent + pal.paint(plain, pal.muted))
                else:
                    styled_lines.append(ln)
            lines = styled_lines
        color = pal.accent if style == "ai" else ""
        return [pal.paint(title, color, pal.bold)] + lines


class PtScreen:
    """与 `cli_render.TerminalScreen` 同接口，但写进 `MessageModel`。"""

    is_tui = True

    def __init__(self, palette: Optional[Palette] = None,
                 width: Optional[int] = None) -> None:
        self.palette = copy.copy(palette) if palette is not None else Palette(True)
        if self.palette.enabled:
            # 终端默认背景/正文色，只保留一个强调色和必要的成功/错误色。
            self.palette.accent = self.palette.ai = "\x1b[38;5;75m"
            self.palette.user = self.palette.code = ""
        self._forced_width = width
        self.model = MessageModel(self.palette, preview_lines=0)
        self.conversation_routing = False
        self.conversation_id = None
        self.generation = None
        self._models = {None: self.model}
        self._live_runs = {}
        self._history = {}
        self._menus = {}
        self._forms = {}
        self.flash_text = ''
        self.flash_until = 0.0
        self.on_conversations = lambda: None
        # 挂上 App 后指向重画回调；未挂时空操作，便于单测。
        self.on_change: Callable[[], None] = lambda: None

    def _target(self):
        if self.conversation_routing:
            from xgent_app.conversations import current_scope
            scope = current_scope(required=False)
            cid = scope.conversation_id if scope is not None else self.conversation_id
            if self.conversation_id is None and scope is not None and scope.origin == 'cli' and scope.purpose == 'management':
                cid = None
        else:
            cid = self.conversation_id
        return cid, self._models.setdefault(cid, MessageModel(self.palette, preview_lines=0))

    def select_conversation(self, cid, generation=None):
        changed = self.conversation_id != cid or self.generation != generation
        if changed:
            from .cli_bridge import dismiss_menu
            dismiss_menu()
        if self.conversation_id != cid:
            old = self._models.get(self.conversation_id)
            if old is not None:
                old.retain([m.key for m in old.messages if m.key not in self._menus.get(self.conversation_id, set())
                            or m.key in self._forms.get(self.conversation_id, {})])
            self.conversation_id = cid
            self.model = self._models.setdefault(cid, MessageModel(self.palette, preview_lines=0))
        self.generation = generation
        if changed and cid is not None:
            from .cli_bridge import _register_menu
            from .conversations import ConversationScope, bind_conversation
            for mid, (form_generation, buttons) in list(self._forms.get(cid, {}).items()):
                if form_generation != generation:
                    self.model.remove(mid)
                    self._forms[cid].pop(mid, None)
                else:
                    with bind_conversation(ConversationScope(cid, generation)):
                        _register_menu(mid, buttons)
        self.on_change()

    def adopt_draft(self, cid):
        """Keep the just-submitted home input in place when its identity is saved."""
        draft = self._models.pop(None, None)
        if draft is not None:
            self._models[cid] = draft
            self._models[None] = MessageModel(self.palette, preview_lines=0)

    def clear_draft(self):
        self._models[None] = MessageModel(self.palette, preview_lines=0)
        for values in (self._menus, self._forms, self._history, self._live_runs):
            values.pop(None, None)
        if self.conversation_id is None:
            self.model = self._models[None]
        self.on_change()

    def drop_conversations(self, existing):
        for cid in list(self._models):
            if cid is not None and cid not in existing:
                self._models.pop(cid, None)
                self._history.pop(cid, None)
                self._live_runs.pop(cid, None)
                self._menus.pop(cid, None)
                self._forms.pop(cid, None)

    def replace_history(self, cid, records):
        model = self._models.setdefault(cid, MessageModel(self.palette, preview_lines=0))
        known = self._history.setdefault(cid, {})
        keys = []
        for key, lines, fingerprint in records:
            if not lines:
                continue
            keys.append(key)
            if known.get(key) != fingerprint or not model.has(key):
                model.upsert(key, lines)
                try:
                    value = json.loads(fingerprint)
                    timestamp = value.get('timestamp') if isinstance(value, dict) else None
                except (TypeError, ValueError):
                    timestamp = None
                # Older callers without saved timestamps retain history order.
                model._keyed[key].created_at = timestamp if isinstance(timestamp, (int, float)) else float('-inf')
            known[key] = fingerprint
        local = [m.key for m in model.messages if m.key not in known]
        ordered = sorted(keys + local, key=lambda key: model._keyed[key].created_at)
        model.retain(ordered)
        self._history[cid] = {key: known[key] for key in keys}
        self.on_change()

    def finish_run(self, cid, run_id):
        model = self._models.get(cid)
        if model is None:
            return
        runs = self._live_runs.setdefault(cid, {})
        removed = {key for key, value in runs.items() if value == run_id}
        model.retain([m.key for m in model.messages if m.key not in removed or m.key in self._menus.get(cid, set())])
        for key in removed:
            runs.pop(key, None)
        self.on_change()

    def tag_menu(self, message_id, present, buttons=()):
        cid, _ = self._target()
        values = self._menus.setdefault(cid, set())
        (values.add if present else values.discard)(message_id)
        forms = self._forms.setdefault(cid, {})
        if not present:
            forms.pop(message_id, None)
        else:
            from .ui_history import resolve_callback
            from .conversations import current_scope
            for _, action in buttons:
                try:
                    action = resolve_callback(action)
                except Exception:
                    continue
                if str(action).split(':', 1)[0] in {'asks','askm','asko','askk','askd','askx'}:
                    scope = current_scope(required=False)
                    forms[message_id] = (scope.generation if scope else self.generation, tuple(buttons))
                    break

    def delete_block(self, message_id):
        _, model = self._target()
        removed = model.remove(message_id)
        if removed:
            self.on_change()
        return removed

    def flash(self, text, seconds=4):
        self.flash_text, self.flash_until = str(text), time.monotonic() + seconds
        self.on_change()

    @property
    def width(self) -> int:
        if self._forced_width:
            return self._forced_width
        # 右侧留 1 列给滚动条，免得每行都被软折一次。
        return max(20, terminal_size()[0] - 1)

    @property
    def height(self) -> int:
        return terminal_size()[1]

    def renderer(self) -> MessageRenderer:
        return TuiMessageRenderer(self.palette, content_width(self.width))

    def print_block(self, lines: Sequence[str], message_id: Optional[int] = None,
                    leading_blank: bool = True) -> None:
        cid, model = self._target()
        if leading_blank and lines and model.messages:
            first_plain = _strip_ansi(lines[0]).strip()
            if (first_plain.startswith("└ Agent 第 ") or _is_fold_header(lines[0])
                    or _COMPACT_WRITE_RE.match(first_plain)):
                leading_blank = False
        model.upsert(message_id, list(lines), leading_blank)
        if self.conversation_routing:
            from xgent_app.conversations import current_scope
            scope = current_scope(required=False)
            if scope is not None and scope.run_id:
                self._live_runs.setdefault(cid, {})[model.messages[-1].key if message_id is None else message_id] = scope.run_id
        self.on_change()

    def update_block(self, lines: Sequence[str], message_id: int) -> bool:
        _, model = self._target()
        if not model.has(message_id):
            return False
        self.print_block(lines, message_id)
        return True

    def print_plain(self, text: str = "") -> None:
        self.print_block([text], leading_blank=False)

    def notice(self, text: str, level: str = "info") -> None:
        pal = self.palette
        marker, style = {
            "info": ("ℹ", pal.muted),
            "ok": ("✓", pal.ok),
            "warn": ("!", pal.warn),
            "err": ("✗", pal.err),
        }.get(level, ("ℹ", pal.muted))
        self.print_plain(f"{pal.paint(marker, style)} {text}")

    def invalidate(self) -> None:
        self.on_change()


class TuiUnavailable(RuntimeError):
    """pt 不可用或 App 启动失败。调用方据此回退 legacy 行式渲染器。"""


@dataclass
class TuiHooks:
    """xgent_cli 注入的回调：路由/一轮处理仍归 xgent_cli，TUI 只管画屏与收键。"""

    dispatch: Callable[[str], Any]           # async (text) -> bool（True 表示退出）
    banner: Callable[[], None] = lambda: None
    prompt_text: Callable[[], str] = lambda: "❯ "
    command_names: Callable[[], Sequence[str]] = lambda: ()
    describe_command: Callable[[str], str] = lambda _n: ""
    turn_active: Callable[[], bool] = lambda: False
    request_stop: Callable[[], bool] = lambda: False
    remember_history: Callable[[str], None] = lambda _line: None
    history_file: Optional[str] = None
    status_text: Callable[[], str] = lambda: ""
    menu_message_id: Callable[[], Optional[int]] = lambda: None   # 当前菜单留在实时区原地更新
    conversation: Callable[[], dict] = lambda: {}
    conversation_items: Callable[[], Sequence[dict]] = lambda: ()
    manage_conversation: Optional[Callable[..., Any]] = None
    dispatch_scoped: Optional[Callable[..., Any]] = None
    allow_busy_input: Callable[[str], bool] = lambda _text: False
    load_older: Optional[Callable[[], Any]] = None
    running: Callable[[], dict] = lambda: {}
    runs: Callable[[], dict] = lambda: {}
    completed: Callable[[], dict] = lambda: {}
    queue_snapshot: Callable[[], dict] = lambda: {'items': []}
    queue_action: Optional[Callable[..., Any]] = None
    take_queue_edits: Callable[[], list] = lambda: []
    read_settings: Optional[Callable[[], Any]] = None
    write_setting: Optional[Callable[[str, Any], Any]] = None
    list_models: Optional[Callable[[], Any]] = None
    select_model: Optional[Callable[[str, str, str], Any]] = None
    search_history: Optional[Callable[[dict], Any]] = None
    read_usage: Optional[Callable[[str], Any]] = None


def fit_title(text, width):
    """One safe terminal line, measured in cells rather than Python characters."""
    from wcwidth import wcwidth
    clean = ''.join(ch for ch in _strip_ansi(str(text)) if ch.isprintable())
    if width <= 0:
        return ''
    used, result = 0, []
    for ch in clean:
        size = max(0, wcwidth(ch))
        if used + size > width:
            while result and used > width - 1:
                used -= max(0, wcwidth(result.pop()))
            return ''.join(result) + '…'
        used += size
        result.append(ch)
    return clean


def title_fragments(conversation, model, columns, busy=False, spinner_idx: int = 0):
    from wcwidth import wcswidth
    columns = max(1, int(columns))
    icon = _SPINNER[spinner_idx % len(_SPINNER)] if busy else '☰'
    overhead = max(0, wcswidth(' ' + icon + ' ')) + 2
    if columns <= overhead + 2:
        return [('class:title.name', fit_title(conversation or 'xgent', columns))]
    left_budget = max(1, (columns - overhead) // 2)
    right_budget = max(0, columns - left_budget - overhead)
    left = fit_title(conversation or '选择对话', left_budget)
    right = fit_title(model or '未设置模型', right_budget)
    prefix = ' ' + icon + ' ' + left
    gap = max(1, columns - max(0, wcswidth(prefix)) - max(0, wcswidth(right)) - 1)
    return [('class:title.name', prefix), ('class:title', ' ' * gap), ('class:title.model', right + ' ')]


def _env_truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _pt_available() -> bool:
    try:
        import prompt_toolkit  # noqa: F401
        return True
    except Exception:
        return False


def tui_enabled() -> bool:
    """该不该启用全屏 TUI：显式开关 + 没被 NO_TUI 否决 + 双向 TTY + pt 可用。"""
    if not _env_truthy(os.environ.get("XGENT_CLI_TUI")):
        return False
    if os.environ.get("XGENT_CLI_NO_TUI"):
        return False
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return False
    except Exception:
        return False
    return _pt_available()


def slash_completions(text: str, names: Sequence[str],
                      describe: Callable[[str], str]) -> List[Tuple[str, str]]:
    """`/` 前缀补全：整行以 / 开头且还没空格时按前缀筛命令 → [(补全, 说明)]。"""
    if not text.startswith("/") or " " in text:
        return []
    prefix = text[1:].lower()
    matches = [name for name in names if str(name).lower().startswith(prefix)]
    # /s、/st 等候选优先主菜单；裸 / 和其他候选的相对顺序保持不变。
    if prefix:
        matches.sort(key=lambda name: str(name).lower() != "start")
    return [("/" + name, describe(name)) for name in matches]


def _active_completion_index(complete_state: Any) -> Optional[int]:
    """补全菜单展开时默认选中第一项（索引 0），不篡改已键入前缀。"""
    if not complete_state or not getattr(complete_state, "completions", None):
        return None
    idx = complete_state.complete_index
    if idx is None or idx < 0 or idx >= len(complete_state.completions):
        return 0
    return idx


_TUI_STYLE_DICT: Dict[str, str] = {
    "title": "bg:#161b22 #8b949e",
    "title.name": "bg:#161b22 #79c0ff bold",
    "title.model": "bg:#161b22 #a5d6ff",
    "title.btn": "bg:#161b22 #8b949e",
    "title.ok": "bg:#161b22 #5faf87",
    "title.busy": "bg:#161b22 #d7af5f bold",
    "title.warn": "bg:#161b22 #d7af5f",
    "rule": "#3b4252",
    "rule.label": "#8b949e",
    "hint": "#808080",
    "hint.flash": "#d7af5f bold",
    "queue.action": "#79c0ff bold",
    "queue.warn": "#d7af5f",
    "scrollbar.background": "noinherit bg:default",
    "scrollbar.button": "noinherit bg:#444444",
    "completion-menu": "noinherit bg:#121212 #d0d0d0",
    "completion-menu.completion": "noinherit bg:#121212 #d0d0d0",
    "completion-menu.completion.current": "noinherit bg:#303030 #5fafff bold",
    "completion-menu.meta.completion": "noinherit bg:#121212 #8a8a8a",
    "completion-menu.meta.completion.current": "noinherit bg:#303030 #ffffff",
    "completion-menu.multi-column-meta": "noinherit bg:#121212 #8a8a8a",
    "completion-menu scrollbar.background": "noinherit bg:#121212",
    "completion-menu scrollbar.button": "noinherit bg:#444444",
    # Modern dark modal / dialog surface (eliminates prompt_toolkit's default white BIOS dialog)
    "shadow": "noinherit bg:#070a0f",
    "dialog": "noinherit bg:#161b22 #e6edf3",
    "dialog.body": "noinherit bg:#161b22 #e6edf3",
    "frame.border": "noinherit bg:#161b22 #3b4a5e",
    "frame.label": "noinherit bg:#161b22 #79c0ff bold",
    "modal": "noinherit bg:#161b22 #e6edf3",
    "modal.body": "noinherit bg:#161b22 #e6edf3",
    "modal.footer": "noinherit bg:#161b22 #c9d1d9",
    "modal.border": "noinherit bg:#161b22 #3b4a5e",
    "modal.divider": "noinherit bg:#161b22 #2a3340",
    "modal.title": "noinherit bg:#161b22 #79c0ff bold",
    "modal.subtitle": "noinherit bg:#161b22 #8b949e",
    "label": "bg:#161b22 #c9d1d9",
    "text-area": "noinherit bg:#0d1117 #e6edf3",
    "text-area.prompt": "noinherit bg:#0d1117 #79c0ff bold",
    "button": "noinherit bg:#21262d #c9d1d9",
    "button.focused": "noinherit bg:#1f6feb #ffffff bold",
    "button.arrow": "",
    "button.text": "",
    "panel.item": "noinherit bg:#161b22 #c9d1d9",
    "panel.item.selected": "noinherit bg:#1f3b5c #ffffff bold",
    "panel.item.active": "noinherit bg:#161b22 #7ee787",
    "panel.item.dim": "noinherit bg:#161b22 #7d8590",
    "panel.item.selected.dim": "noinherit bg:#1f3b5c #b6d4fe",
    "panel.section": "noinherit bg:#161b22 #79c0ff bold",
    "panel.badge.on": "noinherit bg:#161b22 #7ee787 bold",
    "panel.badge.off": "noinherit bg:#161b22 #7d8590",
    "panel.hint": "noinherit bg:#161b22 #8b949e",
    "panel.error": "noinherit bg:#161b22 #f85149 bold",
}


def copy_to_clipboard(text: str, write_raw: Optional[Callable[[str], None]] = None) -> bool:
    """复制到系统剪贴板：OSC 52（SSH/WSL/多数现代终端都认）+ 本机剪贴板命令兜底。"""
    import base64
    import shutil
    import subprocess

    ok = False
    if write_raw is not None:
        try:
            b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
            write_raw(f"\x1b]52;c;{b64}\x07")
            ok = True
        except Exception:
            pass
    candidates = []
    if sys.platform.startswith("win") or shutil.which("clip.exe"):
        candidates.append((["clip.exe"], "utf-16le"))
    candidates += [(["pbcopy"], "utf-8"), (["wl-copy"], "utf-8"),
                   (["xclip", "-selection", "clipboard"], "utf-8"),
                   (["xsel", "--clipboard", "--input"], "utf-8")]
    for cmd, enc in candidates:
        if not shutil.which(cmd[0]):
            continue
        try:
            subprocess.run(cmd, input=text.encode(enc), timeout=3, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            continue
    return ok


def read_from_clipboard() -> Optional[str]:
    """从系统剪贴板读取纯文本（兼容 Windows/WSL、macOS、Wayland、X11）。"""
    import shutil
    import subprocess

    candidates = []
    if shutil.which("win32yank.exe"):
        candidates.append(["win32yank.exe", "-o", "--lf"])
    if shutil.which("pbpaste"):
        candidates.append(["pbpaste"])
    if shutil.which("wl-paste"):
        candidates.append(["wl-paste", "--no-newline"])
    if shutil.which("xclip"):
        candidates.append(["xclip", "-selection", "clipboard", "-o"])
    if shutil.which("xsel"):
        candidates.append(["xsel", "--clipboard", "--output"])
    if sys.platform.startswith("win") or shutil.which("powershell.exe"):
        candidates.append([
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "$t=Get-Clipboard -Raw; if($null -ne $t){[Console]::Out.Write($t)}",
        ])
    for cmd in candidates:
        if not shutil.which(cmd[0]):
            continue
        try:
            proc = subprocess.run(
                cmd,
                timeout=3,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            text = proc.stdout.decode("utf-8", errors="replace")
            if text.startswith("\ufeff"):
                text = text[1:]
            return text.replace("\r\n", "\n").replace("\r", "\n")
        except Exception:
            continue
    return None


def block_text(blk: "Block", whole: bool = True) -> str:
    """折叠块可复制的纯文本：块头 + 代码，去掉竖条与缩进。"""
    if blk.source_body is not None:
        return (_strip_ansi(blk.header).strip() + "\n" if whole else "") + blk.source_body
    out = [_strip_ansi(blk.header).strip()] if whole else []
    for ln in blk.code_lines:
        plain = _strip_ansi(ln)
        idx = plain.find("│")
        out.append(plain[idx + 2:] if idx >= 0 else plain.strip())
    return "\n".join(out)


def hint_text(mode: str) -> str:
    """底栏按上下文给出「此刻能按什么」。纯函数便于单测。"""
    return {
        "browse": "Tab/Shift+Tab 换块 · Enter/空格 展开收起 · y 复制代码 · Y 复制整条消息 · a/z 全展开/全收起 · Esc 取消选中",
        "busy": "生成中 · Ctrl+C 中断 · 滚轮/PgUp/PgDn 滚动 · 可先打下一句",
        "exit": "再按一次 Ctrl+C 退出",
        "input": "直接打字或 ↑↓ 回到输入框 · 点击代码块展开/收起 · 拖选自动复制 · 滚轮/PgUp/PgDn 翻页"
                 " · Tab 选块 · F2 改用终端原生选择",
        "native": "终端原生拖选 · ↑↓ / PgUp / PgDn 翻页 · Ctrl+Home/End 首尾 · F2 恢复 TUI 鼠标",
        "typing": "Enter 发送 · Alt+Enter 换行 · ↑↓ 输入历史 · / 命令补全 · 滚轮/PgUp/PgDn 翻页"
                  " · 点击代码块展开 · 拖选自动复制",
    }.get(mode, "")


def compact_hint_text(mode: str) -> str:
    return {
        "archive": "F3 返回 · F5/F6 翻页 · y 复制本页",
        "browse": "Enter 展开 · y 复制 · F3 存档 · F1 帮助",
        "busy": "Ctrl+C 中断 · 可编辑草稿 · F1 帮助",
        "exit": "再按一次 Ctrl+C 退出",
        "native": "F2 恢复鼠标 · F1 帮助",
    }.get(mode, "Enter 发送 · Alt+Enter 换行 · F1 帮助")


async def run_tui(screen: "PtScreen", hooks: TuiHooks) -> None:
    """跑全屏 App。pt 导入或建 App 失败抛 `TuiUnavailable`（调用方回退 legacy）。"""
    try:
        import asyncio as _asyncio

        from prompt_toolkit.application import Application
        from prompt_toolkit.application.current import get_app
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.document import Document
        from prompt_toolkit.widgets import TextArea
        from prompt_toolkit.completion import Completer, Completion
        from prompt_toolkit.cursor_shapes import CursorShape
        from prompt_toolkit.filters import Condition, has_focus
        from prompt_toolkit.formatted_text import ANSI, to_formatted_text
        from prompt_toolkit.formatted_text.utils import fragment_list_width
        from prompt_toolkit.history import FileHistory, InMemoryHistory
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout
        from prompt_toolkit.layout.containers import (
            ConditionalContainer, Float, FloatContainer, HSplit, Window)
        from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, UIContent, UIControl
        from prompt_toolkit.layout.dimension import D
        from prompt_toolkit.layout.margins import ConditionalMargin, ScrollbarMargin
        from prompt_toolkit.layout.menus import CompletionsMenu, CompletionsMenuControl
        from prompt_toolkit.mouse_events import MouseButton, MouseEventType
        from prompt_toolkit.styles import Style
    except Exception as exc:  # pt 不在/装坏 → 回退 legacy
        raise TuiUnavailable(str(exc)) from exc

    model = screen.model
    app_ref: List[Any] = []
    state: Dict[str, Any] = {
        "sel": None,          # 浏览态选中的折叠块；None = 不在浏览态
        "busy": 0,            # In-flight local submissions; management can run beside one model turn.
        "exit_armed": 0.0,    # 空闲 Ctrl+C 第一次按下的时间
        "mouse": True,        # 接管鼠标：点击展开、滚轮滚动、自制拖选复制；F2 让给终端原生选择
        "flash": "",          # 底栏临时提示
        "flash_until": 0.0,
        "help": False,
        "archive": False,
        "spin": 0,
    }

    def _invalidate() -> None:
        if app_ref:
            app_ref[0].invalidate()

    def _flash(text: str, seconds: float = 2.5) -> None:
        state["flash"] = text
        state["flash_until"] = time.monotonic() + seconds
        _invalidate()

    def _busy() -> bool:
        try:
            return state["busy"] or bool(hooks.turn_active())
        except Exception:
            return state["busy"]

    copy_lock = _asyncio.Lock()
    paste_lock = _asyncio.Lock()
    last_copied: List[str] = [""]
    right_click_down: List[bool] = [False]

    def _copy(text: str, what: str) -> None:
        # Clipboard commands may block for seconds. Never run them on the input
        # event loop; serialize copies so the newest selection wins in order.
        last_copied[0] = text
        async def perform():
            import base64
            async with copy_lock:
                ok = False
                try:
                    encoded = await _asyncio.to_thread(
                        lambda: base64.b64encode(text.encode("utf-8")).decode("ascii"))
                    out = app_ref[0].output
                    out.write_raw(f"\x1b]52;c;{encoded}\x07")
                    out.flush()
                    ok = True
                except Exception:
                    pass
                try:
                    ok = await _asyncio.to_thread(copy_to_clipboard, text) or ok
                except Exception:
                    pass
                _flash(f"已复制{what}（{len(text)} 字）" if ok
                       else "复制失败：终端不支持 OSC52 且没有剪贴板命令")
        if app_ref:
            app_ref[0].create_background_task(perform())

    def _paste_to_input() -> None:
        """从系统剪贴板异步读取文本并粘贴到输入框光标处。"""
        if app_ref:
            state["sel"] = None
            app_ref[0].layout.focus(input_window)
            _invalidate()

        async def perform():
            async with paste_lock:
                text = await _asyncio.to_thread(read_from_clipboard)
                if text is None and last_copied[0]:
                    text = last_copied[0]
                if text is None:
                    _flash("未能读取系统剪贴板（可用 Shift+右键 或 Ctrl+Shift+V 粘贴）", 3.5)
                    return
                if not text:
                    _flash("剪贴板为空")
                    return
                if len(text) > 200_000:
                    text = text[:200_000]
                    _flash("剪贴板内容过长，已截取前 200,000 字粘贴", 3.5)
                if input_buffer.selection_state:
                    input_buffer.cut_selection()
                input_buffer.insert_text(text)
                if app_ref:
                    app_ref[0].layout.focus(input_window)
                _flash(f"已粘贴（{len(text)} 字）", 1.8)
                _invalidate()

        if app_ref:
            app_ref[0].create_background_task(perform())

    # -- 输出区：自管滚动的 Window ----------------------------------------
    class _ScrollWindow(Window):
        """滚动完全自管。pt 默认滚动要让「光标」可见，而输出区没有光标（恒为
        第 0 行），会把视口一直拽回顶部。这里只把 vertical_scroll（行号）夹进
        [0, max_top]，follow=True 时恒贴底。"""

        follow = True
        max_top = 0

        def _scroll(self, ui_content, width, height):
            self.horizontal_scroll = 0
            self.vertical_scroll_2 = 0
            used, top = 0, ui_content.line_count
            while top > 0:
                h = ui_content.get_height_for_line(top - 1, width, self.get_line_prefix)
                if used + h > height:
                    break
                used += h
                top -= 1
            self.max_top = top
            target = state.pop("reveal", None)
            if target is not None:
                # 展开/选块后让块头落在视口上 1/3 处（新高度这一帧才知道）
                idx = _row_of(target)
                cur = top if self.follow else self.vertical_scroll
                if idx >= 0 and not (cur <= idx < cur + height - 1):
                    self.follow = False
                    self.vertical_scroll = max(0, idx - height // 3)
            if self.follow:
                self.vertical_scroll = top
            else:
                self.vertical_scroll = max(0, min(self.vertical_scroll, top))
                if self.vertical_scroll >= top and not drag["active"]:
                    self.follow = True

        def scroll_by(self, delta: int) -> None:
            cur = self.max_top if self.follow else self.vertical_scroll
            new = max(0, cur + delta)
            if new >= self.max_top:
                self.follow = True
                self.vertical_scroll = self.max_top
            else:
                self.follow = False
                self.vertical_scroll = new

        def scroll_to(self, line: int) -> None:
            self.scroll_by(line - (self.max_top if self.follow else self.vertical_scroll))

        def _scroll_up(self) -> None:  # pt 自带滚轮路径也走我们的逻辑
            self.scroll_by(-3)

        def _scroll_down(self) -> None:
            self.scroll_by(3)

    # Cache only structural rows. Selection/spinner changes must not flatten
    # the entire conversation or split all its fragments for mouse hit testing.
    frag_cache: Dict[str, Any] = {"key": None, "rows": []}

    # 拖选：anchor/end 是 (内容行号, 行内字符下标)；pt 把点击位置换算成的正是这个坐标。
    drag: Dict[str, Any] = {"anchor": None, "end": None, "active": False,
                            "moved": False, "edge": 0}

    def _sel_range():
        a, b = drag["anchor"], drag["end"]
        if a is None or b is None or a == b:
            return None
        return (a, b) if a <= b else (b, a)

    def _visible_top_height():
        info = output_window.render_info
        top = output_window.max_top if output_window.follow else output_window.vertical_scroll
        return top, (info.window_height if info else 10)

    def _drag_edge(pos) -> int:
        # Mouse positions are logical (row, character), not physical screen
        # lines. A wrapped line can occupy the whole viewport: do not mistake
        # every move within it for a drag at the top/bottom edge.
        info = output_window.render_info
        if info is None:
            return 0
        candidates = [(column, screen_row)
                      for screen_row, (row, column) in info.visible_line_to_row_col.items()
                      if row == pos[0] and column <= pos[1]]
        if not candidates:
            return 0
        screen_row = max(candidates)[1]
        return -1 if screen_row <= 0 else (1 if screen_row >= info.window_height - 1 else 0)

    def _selected_text() -> str:
        rng = _sel_range()
        if rng is None:
            return ""
        (r0, c0), (r1, c1) = rng
        rows = _rows()["rows"]
        out: List[str] = []
        for r in range(r0, min(r1, len(rows) - 1) + 1):
            plain = _strip_ansi(rows[r][0])
            a = c0 if r == r0 else 0
            b = c1 + 1 if r == r1 else len(plain)
            if plain.lstrip().startswith("│"):
                # 代码行：界面装饰（缩进 + │ 竖条）不进剪贴板，只复制代码本身
                a = max(a, plain.index("│") + 2)
            out.append(plain[a:b].rstrip())
        return "\n".join(out)

    def _make_handler(target: ToggleTarget):
        def _mouse(ev):
            et = ev.event_type
            pos = (ev.position.y, ev.position.x)
            if et == MouseEventType.SCROLL_UP:
                output_window.scroll_by(-3)
            elif et == MouseEventType.SCROLL_DOWN:
                output_window.scroll_by(3)
            elif et == MouseEventType.MOUSE_DOWN and ev.button == MouseButton.RIGHT:
                right_click_down[0] = True
                drag.update(anchor=None, end=None, active=False, moved=False, edge=0)
            elif et == MouseEventType.MOUSE_DOWN and ev.button == MouseButton.LEFT:
                right_click_down[0] = False
                drag.update(anchor=pos, end=pos, active=True, moved=False, edge=0)
                if output_window.follow:
                    output_window.vertical_scroll = output_window.max_top
                    output_window.follow = False
                if app_ref:  # 点输出区 → 退出输入框（打字会自动回来）
                    app_ref[0].layout.focus(output_window)
            elif et == MouseEventType.MOUSE_MOVE and drag["active"]:
                if drag["end"] == pos:
                    return None
                drag["end"] = pos
                drag["moved"] = drag["moved"] or pos != drag["anchor"]
                drag["edge"] = _drag_edge(pos)
            elif et == MouseEventType.MOUSE_UP:
                if ev.button == MouseButton.RIGHT or right_click_down[0]:
                    right_click_down[0] = False
                    drag.update(anchor=None, end=None, active=False, moved=False, edge=0)
                    _paste_to_input()
                    return None
                was_drag = drag["active"] and drag["moved"] and _sel_range() is not None
                drag.update(active=False, edge=0)
                if was_drag:
                    text = _selected_text()
                    if text:
                        _copy(text, "选中内容")
                else:
                    drag.update(anchor=None, end=None)
                    if target is not None:          # 单击代码块任意行 → 原地展开/收起
                        model.toggle(*target)
                        if state["sel"] is not None:
                            state["sel"] = target
            else:
                return NotImplemented
            _invalidate()
            return None
        return _mouse

    def _edge_handler(direction: int):
        """拖选拖出输出区（到顶栏/输入框分隔线）：继续朝那个方向自动翻页。"""
        def _mouse(ev):
            if ev.event_type == MouseEventType.MOUSE_MOVE and drag["active"]:
                drag["edge"] = direction
                return None
            if ev.event_type == MouseEventType.MOUSE_UP and drag["active"]:
                drag.update(active=False, edge=0)
                text = _selected_text()
                if text:
                    _copy(text, "选中内容")
                _invalidate()
                return None
            if direction > 0 and not drag["active"]:
                btn = getattr(ev, "button", MouseButton.LEFT)
                if ev.event_type == MouseEventType.MOUSE_DOWN and btn == MouseButton.RIGHT:
                    right_click_down[0] = True
                    return None
                if ev.event_type == MouseEventType.MOUSE_UP and (btn == MouseButton.RIGHT or right_click_down[0]):
                    right_click_down[0] = False
                    _paste_to_input()
                    return None
                if ev.event_type == MouseEventType.MOUSE_DOWN and btn == MouseButton.LEFT and app_ref:
                    right_click_down[0] = False
                    state["sel"] = None
                    app_ref[0].layout.focus(input_window)
                    _invalidate()
                    return None
            return NotImplemented
        return _mouse

    plain_handler = _make_handler(None)
    handler_cache: Dict[Any, Any] = {}

    def _highlight(frags: list, a: int, b: int) -> list:
        """把一行 fragments 里 [a, b) 字符区间加反色（选区高亮）。"""
        out: list = []
        i = 0
        for style, text, *rest in frags:
            n = len(text)
            s0, s1 = max(a, i), min(b, i + n)
            if s0 >= s1:
                out.append((style, text, *rest))
            else:
                if s0 > i:
                    out.append((style, text[:s0 - i], *rest))
                out.append((style + " reverse", text[s0 - i:s1 - i], *rest))
                if s1 < i + n:
                    out.append((style, text[s1 - i:], *rest))
            i += n
        return out

    def _rows():
        new_conversation = bool(hooks.conversation().get('new_conversation'))
        key = (id(model), model.revision, state["sel"], new_conversation)
        if frag_cache["key"] != key:
            rows = model.render_rows(state["sel"])
            if not rows and screen.conversation_id is None and new_conversation:
                rows = [(text, None) for text in (
                    '', '  XGent', '', '  新对话', '',
                    '  直接输入消息开始，发送后才保存到对话列表。', '',
                    '  /start 设置菜单   /chats 或 F4 选择已有对话',
                    '  /update 更新   /help 帮助',
                )]
            elif not rows and screen.conversation_id is None:
                rows = [(text, None) for text in ('', '  当前没有选定对话', '',
                    '  /new 开始新对话   /chats 或 F4 选择已有对话')]
            frag_cache.update(key=key, rows=rows)
        return frag_cache

    class _OutputControl(UIControl):
        """Lazy rows and O(1) row hit testing instead of one huge fragment list."""

        def is_focusable(self):
            return True

        def create_content(self, width, height):
            rows = _rows()["rows"]
            count = len(rows)
            rng = _sel_range()

            def get_line(row):
                if row < 0:
                    return []
                if row >= count:
                    return []
                text = rows[row][0]
                if _busy() and "⠋" in text:
                    glyph = _SPINNER[state["spin"] % len(_SPINNER)]
                    if glyph != "⠋":
                        text = text.replace("⠋", glyph, 1)
                line = _line_fragments(text)
                if rng is not None and rng[0][0] <= row <= rng[1][0]:
                    a = rng[0][1] if row == rng[0][0] else 0
                    b = rng[1][1] + 1 if row == rng[1][0] else max(len(_strip_ansi(text)), 1)
                    return _highlight(line or (("", " "),), a, b)
                return list(line)

            return UIContent(get_line=get_line, line_count=max(1, count),
                             show_cursor=False)

        def preferred_height(self, width, max_available_height, wrap_lines, get_line_prefix):
            content = self.create_content(width, max_available_height)
            if not wrap_lines:
                return min(content.line_count, max_available_height)
            if width <= 0 or max_available_height <= 0:
                return 0
            height = 0
            for row in range(content.line_count):
                height += content.get_height_for_line(row, width, get_line_prefix)
                if height >= max_available_height:
                    return max_available_height
            return height

        def mouse_handler(self, ev):
            rows = _rows()["rows"]
            row = ev.position.y
            target = rows[row][1] if 0 <= row < len(rows) else None
            if target is None:
                return plain_handler(ev)
            handler = handler_cache.get(target)
            if handler is None:
                handler = handler_cache[target] = _make_handler(target)
            return handler(ev)

    output_window = _ScrollWindow(
        content=_OutputControl(),
        wrap_lines=True,
        right_margins=[ConditionalMargin(
            ScrollbarMargin(display_arrows=False),
            filter=Condition(lambda: output_window.max_top > 0),
        )],
        height=D(min=1, weight=1),
        dont_extend_height=False,
    )

    # -- 选块（浏览态） ----------------------------------------------------
    def _row_of(target: ToggleTarget) -> int:
        for idx, (_t, tgt) in enumerate(_rows()["rows"]):
            if tgt == target:
                return idx
        return -1

    def _reveal(target: ToggleTarget) -> None:
        # 下一帧（_ScrollWindow._scroll）按新内容高度定位
        if target is not None:
            state["reveal"] = target
            _invalidate()

    def _select(i: int) -> bool:
        targets = model.foldable_targets()
        if not targets:
            state["sel"] = None
            return False
        state["sel"] = targets[max(0, min(i, len(targets) - 1))]
        _reveal(state["sel"])
        return True

    def _sel_index() -> int:
        try:
            return model.foldable_targets().index(state["sel"])
        except ValueError:
            return -1

    # -- 输入区 ------------------------------------------------------------
    class _SlashCompleter(Completer):
        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            try:
                names = list(hooks.command_names() or ())
            except Exception:
                names = []
            for full, meta in slash_completions(text, names, hooks.describe_command):
                yield Completion(full, start_position=-len(text),
                                 display=full, display_meta=meta or "")

    try:
        history = (FileHistory(hooks.history_file)
                   if hooks.history_file else InMemoryHistory())
    except Exception:
        history = InMemoryHistory()

    input_buffer = Buffer(history=history, completer=_SlashCompleter(),
                          complete_while_typing=True, multiline=True)

    def _prompt_frags() -> list:
        try:
            return to_formatted_text(ANSI(hooks.prompt_text()))
        except Exception:
            return [("class:prompt", "❯ ")]

    def _prefix(line_number, wrap_count):
        frags = _prompt_frags()
        if line_number == 0 and not wrap_count:
            return frags
        return [("", " " * fragment_list_width(frags))]

    class _InputBufferControl(BufferControl):
        """支持单击立即聚焦并定位光标、以及鼠标右键直接粘贴。"""

        def mouse_handler(self, mouse_event):
            et = mouse_event.event_type
            btn = getattr(mouse_event, "button", MouseButton.LEFT)
            if et == MouseEventType.MOUSE_DOWN and btn == MouseButton.RIGHT:
                right_click_down[0] = True
                if app_ref:
                    state["sel"] = None
                    app_ref[0].layout.focus(input_window)
                _invalidate()
                return None
            if et == MouseEventType.MOUSE_UP and (btn == MouseButton.RIGHT or right_click_down[0]):
                right_click_down[0] = False
                _paste_to_input()
                return None
            if et == MouseEventType.MOUSE_DOWN and btn == MouseButton.LEFT:
                right_click_down[0] = False
                state["sel"] = None
                if app_ref and not app_ref[0].layout.has_focus(input_window):
                    app_ref[0].layout.focus(input_window)
                    _invalidate()
            return super().mouse_handler(mouse_event)

    input_window = Window(
        content=_InputBufferControl(buffer=input_buffer, focus_on_click=True),
        height=D(min=1, max=6), get_line_prefix=_prefix, wrap_lines=True,
        dont_extend_height=True)

    # Drafts and scroll belong to the selected view, not to the shared config.
    view = {'id': hooks.conversation().get('conversation_id'), 'binding': dict(hooks.conversation()), 'changing': False}
    drafts = {}
    scroll_positions = {}

    def _remember_draft(_=None):
        if view['changing']:
            return
        if not input_buffer.text:
            view['binding'] = dict(hooks.conversation())
        drafts[view['id']] = (input_buffer.text, input_buffer.cursor_position, dict(view['binding']))

    input_buffer.on_text_changed += _remember_draft
    input_buffer.on_cursor_position_changed += _remember_draft

    def _sync_view():
        nonlocal model
        snapshot = hooks.conversation()
        cid = snapshot.get('conversation_id')
        if cid == view['id'] and model is screen.model:
            if not input_buffer.text:
                view['binding'] = dict(snapshot)
            return
        _remember_draft()
        scroll_positions[view['id']] = (output_window.vertical_scroll, output_window.follow)
        view['changing'] = True
        try:
            view['id'] = cid
            text, cursor, binding = drafts.get(cid, ('', 0, dict(snapshot)))
            view['binding'] = dict(binding)
            input_buffer.set_document(Document(text, min(cursor, len(text))))
            model = screen.model
            state['sel'] = None
            state['archive'] = False
            archive_state['generation'] += 1
            drag.update(anchor=None, end=None, active=False, moved=False, edge=0)
            top, follow = scroll_positions.get(cid, (0, True))
            output_window.vertical_scroll = top
            output_window.follow = follow
            frag_cache['key'] = None
        finally:
            view['changing'] = False

    recovered_queue_edits = set()
    queue_requests = {}
    queue_expanded = [False]

    def _recover_queue_edit(cid, text, key):
        if key in recovered_queue_edits:
            return
        recovered_queue_edits.add(key)
        snapshot = dict(hooks.conversation())
        old = input_buffer.text if view['id'] == cid else drafts.get(cid, ('', 0, snapshot))[0]
        merged = text + ('\n\n' + old if old else '')
        drafts[cid] = (merged, len(text), snapshot)
        if view['id'] == cid:
            input_buffer.set_document(Document(merged, len(text)))
            if app_ref:
                app_ref[0].layout.focus(input_window)

    def _queue_click(action, item=None):
        def clicked(event):
            if event.event_type != MouseEventType.MOUSE_UP or not hooks.queue_action:
                return
            import uuid
            cid = item['conversation_id'] if item else hooks.conversation().get('conversation_id')
            key = (item.get('id', cid) if item else cid, action)
            pending = queue_requests.setdefault(key, {'busy': False, 'id': uuid.uuid4().hex})
            if pending['busy']:
                return
            pending['busy'] = True
            async def run():
                try:
                    result = await hooks.queue_action(action, item, pending['id'])
                    if action == 'edit':
                        _recover_queue_edit(cid, result['text'], pending['id'])
                    queue_requests.pop(key, None)
                except Exception as exc:
                    pending['busy'] = False
                    _flash(str(exc), 6)
                _invalidate()
            app_ref[0].create_background_task(run())
        return clicked

    def _queue_fragments():
        from .queue_store import REASONS
        data = hooks.queue_snapshot()
        items = data.get('items') or []
        result = [('class:hint', f' 待发 {len(items)} 条 · /queue 管理 ')]
        if data.get('paused') and data.get('reason') != 'ask':
            result.append(('class:queue.action', '[继续发送] ', _queue_click('resume', data)))
        def expand(event):
            if event.event_type == MouseEventType.MOUSE_UP:
                queue_expanded[0] = not queue_expanded[0]
                _invalidate()
        if len(items) > 3:
            result.append(('class:queue.action', '[收起]\n' if queue_expanded[0] else '[展开]\n', expand))
        else:
            result.append(('', '\n'))
        for item in items[:12 if queue_expanded[0] else 3]:
            preview = fit_title(item['text'], max(12, _columns() - 30))
            result += [('class:hint', f" {item['id'][:8]} {preview} "),
                       ('class:queue.warn', '[❌]', _queue_click('cancel', item)),
                       ('class:queue.action', ' [编辑]', _queue_click('edit', item)),
                       ('class:hint', '\n ' + REASONS.get(item['reason'], '排队中') + '\n')]
        return result[:-1] + [('class:hint', result[-1][1].rstrip('\n'))] if result else []

    queue_window = ConditionalContainer(Window(FormattedTextControl(_queue_fragments),
        height=D(min=1, max=9), wrap_lines=False), filter=Condition(lambda: bool(
            hooks.queue_snapshot().get('items'))))

    # -- 顶栏 / 分隔 / 底栏 ---------------------------------------------------
    def _columns() -> int:
        try:
            return app_ref[0].output.get_size().columns
        except Exception:
            return 80

    def _mode() -> str:
        if state["archive"]:
            return "archive"
        if state["exit_armed"] and time.monotonic() - state["exit_armed"] < 2.0:
            return "exit"
        if not state["mouse"]:
            return "native"
        if state["sel"] is not None:
            return "browse"
        if _busy():
            return "busy"
        if app_ref and app_ref[0].layout.has_focus(input_window):
            return "typing"
        return "input"

    def _hint_bar():
        cols = _columns()
        if screen.flash_text and time.monotonic() < screen.flash_until:
            return [('class:hint.flash', ' ' + fit_title(screen.flash_text, cols - 1))]
        if state["flash"] and time.monotonic() < state["flash_until"]:
            return [("class:hint.flash", " " + fit_title(state["flash"], cols - 1))]
        running = hooks.running() or {}
        current = hooks.conversation().get('conversation_id')
        if running and running.get('conversation_id') != current:
            return [('class:hint', ' ' + fit_title('后台：' + str(running.get('name') or '其他对话') + ' · 运行中 · F4 对话', cols - 1))]
        extra = 'Ctrl+K 面板 · F4 对话 · F7 模型 · ' if hooks.manage_conversation is not None else 'Ctrl+K 面板 · '
        return [("class:hint", " " + fit_title(extra + compact_hint_text(_mode()), cols - 1))]

    def _input_rule():
        typing = bool(app_ref) and app_ref[0].layout.has_focus(input_window)
        label = (" 消息草稿（F3 返回编辑） " if state["archive"] else
                 " 草稿（生成中） " if _busy() else (" 消息 " if typing else " 消息 · 直接打字即可 "))
        rest = max(0, _columns() - fragment_list_width([("", label)]) - 2)
        return [("class:rule", "──"), ("class:rule.label", label), ("class:rule", "─" * rest)]

    up_edge, down_edge = _edge_handler(-1), _edge_handler(1)
    panel_actions: Dict[str, Callable[[], None]] = {}
    panel_state: Dict[str, Callable[[], bool]] = {
        'any_active': lambda: False,
        'busy': lambda: False,
    }

    def _top_click(action_key: str):
        def _handle(ev):
            if drag['active']:
                return up_edge(ev)
            if ev.event_type == MouseEventType.MOUSE_UP and getattr(ev, 'button', MouseButton.LEFT) not in (MouseButton.RIGHT, MouseButton.MIDDLE):
                fn = panel_actions.get(action_key)
                if fn is not None:
                    fn()
                return None
            return up_edge(ev)
        return _handle

    def _interactive_status_bar():
        from wcwidth import wcswidth
        cols = _columns()
        try:
            snapshot = hooks.conversation()
            name = snapshot.get('name') or 'xgent'
            model_name = hooks.status_text()
        except Exception:
            name, model_name = 'xgent', ''
        if hooks.manage_conversation is None and hooks.list_models is None and hooks.read_settings is None:
            return [(st, t, _top_click('conversations')) for st, t, *_ in title_fragments(name, model_name, cols, _busy(), state["spin"])]

        icon = _SPINNER[state["spin"] % len(_SPINNER)] if _busy() else '☰'
        right_parts = []
        if cols >= 104:
            right_parts.append(('class:title.btn', ' ⌘K ', _top_click('palette')))
        if hooks.search_history is not None and cols >= 74:
            right_parts.append(('class:title.btn', ' ⌕ ', _top_click('search')))
        if (hooks.read_settings is not None or hooks.manage_conversation is not None) and cols >= 64:
            right_parts.append(('class:title.btn', ' ⚙ ', _top_click('settings')))

        right_fixed_w = sum(max(0, wcswidth(t)) for _, t, _ in right_parts)
        icon_prefix = ' ' + icon + ' '
        icon_w = max(0, wcswidth(icon_prefix))
        avail = max(4, cols - right_fixed_w - icon_w - 3)
        name_budget = max(4, int(avail * 0.56))
        model_budget = max(0, avail - name_budget)
        name_fit = fit_title(name or '选择对话', name_budget)
        model_raw = (model_name or '未设置模型') + (' ▾' if hooks.list_models is not None and model_budget >= 8 else '')
        model_fit = fit_title(model_raw, model_budget) if model_budget >= 4 else ''
        model_str = (model_fit + ' ') if model_fit else ''
        used = icon_w + max(0, wcswidth(name_fit)) + right_fixed_w + max(0, wcswidth(model_str))
        gap = max(1, cols - used)

        out = [
            ('class:title.busy' if _busy() else 'class:title.name', icon_prefix + name_fit, _top_click('conversations')),
            ('class:title', ' ' * gap, _top_click('conversations')),
        ]
        out.extend(right_parts)
        if model_str:
            out.append(('class:title.model', model_str, _top_click('models' if hooks.list_models is not None else 'palette')))
        return out

    status_window = Window(FormattedTextControl(_interactive_status_bar), height=1, style="class:title")
    rule_window = Window(FormattedTextControl(
        lambda: [(st, t, down_edge) for st, t, *_ in _input_rule()]), height=1)
    hint_window = Window(FormattedTextControl(_hint_bar), height=1, style="class:hint")
    help_window = ConditionalContainer(
        Window(FormattedTextControl(
            " 操作帮助 · F1 关闭\n"
            " Ctrl+K 命令面板 · F7 切换模型 · F6 快捷设置\n"
            " Ctrl+F 全局搜索 · F8 用量统计 · F4 对话管理\n"
            " F5 更早历史 · F3 输出存档 · F2 原生选择\n"
            " Enter 发送 · Alt+Enter 换行 · Ctrl+C 中断/退出\n"
            " Esc 浏览 · Tab 选块 · Enter 折叠 · y/Y 复制\n"
            " PgUp/PgDn 翻页 · Ctrl+O 最近工具\n"
            " 顶栏图标可直接点击 · 对话列表双击直接进入 · 右键直接粘贴"),
            height=D(min=1, max=9), dont_extend_height=True,
            wrap_lines=True, style="class:hint"),
        filter=Condition(lambda: state["help"]),
    )

    archive_state = {"path": "", "page": None, "previous": [], "loading": False, "generation": 0}
    archive_area = TextArea(text="", read_only=True, scrollbar=True, wrap_lines=True)
    viewing_archive = Condition(lambda: state["archive"])

    def archive_title():
        page = archive_state["page"]
        if archive_state["loading"]:
            return " 读取存档中… · F3 关闭"
        if not page:
            return " 输出存档 · F3 关闭"
        filename = page['filename']
        if len(filename) > 28:
            filename = filename[:12] + '…' + filename[-12:]
        return f" {filename} · {page['offset']}–{page['next_offset']}/{page['size']} bytes"

    archive_window = ConditionalContainer(HSplit([
        Window(FormattedTextControl(archive_title), height=1, style="class:hint"),
        archive_area,
    ]), filter=viewing_archive)

    def close_archive():
        state["archive"] = False
        state["sel"] = None
        archive_state["generation"] += 1
        archive_state.update(loading=False, page=None, previous=[])
        archive_area.buffer.set_document(Document(""), bypass_readonly=True)
        app_ref[0].layout.focus(input_window)
        _invalidate()

    def load_archive(offset, previous):
        if archive_state["loading"]:
            return
        archive_state["loading"] = True
        generation = archive_state["generation"]
        path = archive_state["path"]
        async def read():
            from .output_archive import read_output_page, OutputArchiveError
            try:
                page = await _asyncio.to_thread(read_output_page, path, offset)
                if generation != archive_state["generation"]:
                    return
                archive_state.update(page=page, previous=previous)
                archive_area.buffer.set_document(Document(page["text"]), bypass_readonly=True)
            except OutputArchiveError as exc:
                if generation == archive_state["generation"]:
                    _flash(str(exc))
            finally:
                if generation == archive_state["generation"]:
                    archive_state["loading"] = False
                    _invalidate()
        app_ref[0].create_background_task(read())
        _invalidate()

    # -- 键位 --------------------------------------------------------------
    # 默认聚焦输入框。TUI 鼠标模式下 ↑↓ 操作输入历史/光标，滚轮及 PgUp/PgDn 滚动输出。
    # F2 原生模式下终端可把滚轮转换为 ↑↓，因此该模式专门把 ↑↓ 路由到输出滚动。
    # Tab 选折叠块、Enter 展开/收起、y/Y 复制；浏览时直接打字仍会回到输入框。
    kb = KeyBindings()
    in_input = has_focus(input_window)
    in_out = has_focus(output_window)
    has_sel = Condition(lambda: state["sel"] is not None)
    has_menu = Condition(lambda: bool(
        input_buffer.complete_state and input_buffer.complete_state.completions
    ))
    no_modal = Condition(lambda: not panel_state['any_active']())
    not_modal_busy = Condition(lambda: not panel_state['busy']())
    in_input_has_trailing = Condition(
        lambda: bool(app_ref)
        and app_ref[0].layout.has_focus(input_window)
        and input_buffer.cursor_position < len(input_buffer.text)
    )

    def _move_completion(delta: int, *, wrap: bool = True) -> None:
        cs = input_buffer.complete_state
        if not cs or not cs.completions:
            return
        cur = _active_completion_index(cs) or 0
        count = len(cs.completions)
        nxt = (cur + delta) % count if wrap else max(0, min(count - 1, cur + delta))
        cs.go_to_index(nxt)
        _invalidate()

    def _apply_active_completion(buf: Buffer) -> Optional[str]:
        cs = buf.complete_state
        idx = _active_completion_index(cs)
        if idx is None:
            return None
        cs.go_to_index(idx)
        new_text, new_cursor = cs.new_text_and_position()
        buf.complete_state = None
        buf.set_document(Document(new_text, new_cursor), bypass_readonly=True)
        _invalidate()
        return new_text

    class _SlashCompletionsMenuControl(CompletionsMenuControl):
        """菜单弹出即默认高亮首项，不提前改写输入缓冲中的前缀。"""

        def create_content(self, width, height):
            complete_state = get_app().current_buffer.complete_state
            if complete_state and complete_state.completions:
                prev_index = complete_state.complete_index
                if prev_index is None:
                    complete_state.complete_index = 0
                try:
                    return super().create_content(width, height)
                finally:
                    complete_state.complete_index = prev_index
            return super().create_content(width, height)

        def mouse_handler(self, mouse_event):
            buf = get_app().current_buffer
            cs = buf.complete_state
            if not cs or not cs.completions:
                return None
            if mouse_event.event_type == MouseEventType.MOUSE_UP:
                row = mouse_event.position.y
                if 0 <= row < len(cs.completions):
                    cs.go_to_index(row)
                    _apply_active_completion(buf)
                return None
            if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
                _move_completion(3, wrap=False)
                return None
            if mouse_event.event_type == MouseEventType.SCROLL_UP:
                _move_completion(-3, wrap=False)
                return None
            return None

    def _to_input(event) -> None:
        state["sel"] = None
        event.app.layout.focus(input_window)
        _invalidate()

    def _to_output(event) -> None:
        event.app.layout.focus(output_window)
        _invalidate()

    pending_submissions = {}
    @kb.add("enter", filter=in_input)
    def _submit(event):
        _sync_view()
        buf = input_buffer
        if buf.complete_state and buf.complete_state.completions:
            _apply_active_completion(buf)
        text = buf.text
        if not text.strip():
            buf.reset()
            return
        if _busy() and not hooks.allow_busy_input(text):
            _flash("还在生成中：草稿已保留，F4 可切换对话，Ctrl+C 可停止")
            return
        snapshot = dict(view['binding'])
        submitted_cid = view['id']
        import uuid
        submission_key = (submitted_cid, snapshot.get('generation'), text)
        pending = pending_submissions.setdefault(submission_key, {'id': uuid.uuid4().hex, 'busy': False})
        if pending['busy']:
            _flash('正在接收这条消息，请勿重复提交')
            return
        pending['busy'] = True
        snapshot['queue_request_id'] = pending['id']
        accepted = False
        def admitted():
            nonlocal accepted
            if accepted:
                return
            accepted = True
            try:
                hooks.remember_history(text)
            except Exception:
                pass
            if view['id'] == submitted_cid and input_buffer.text == text:
                buf.append_to_history()
                buf.reset()
                if hooks.queue_action is None or not hooks.turn_active():
                    output_window.follow = True
            else:
                old = drafts.get(submitted_cid)
                if old and old[0] == text:
                    drafts[submitted_cid] = ('', 0, snapshot)
        state['busy'] += 1

        async def _go():
            should_exit = False
            try:
                if hooks.dispatch_scoped is not None:
                    result = await hooks.dispatch_scoped(text, snapshot, admitted)
                    should_exit = bool(result.get('exit'))
                    if not result.get('accepted'):
                        _flash(result.get('error') or '尚未提交，草稿保留', 6)
                        if result.get('reconfirm') and view['id'] == submitted_cid:
                            view['binding'] = dict(hooks.conversation())
                            _remember_draft()
                else:
                    admitted()
                    should_exit = bool(await hooks.dispatch(text))
            except Exception as exc:
                _flash(f'处理出错：{exc}', 6)
            finally:
                pending['busy'] = False
                if accepted:
                    pending_submissions.pop(submission_key, None)
                state['busy'] = max(0, state['busy'] - 1)
                _invalidate()
            if should_exit:
                event.app.exit()

        event.app.create_background_task(_go())

    @kb.add('f4')
    def _conversations(event):
        screen.on_conversations()

    # 弹窗打开时或主输入框光标后仍有字符时，保留 Emacs 的 Ctrl+K（删至行尾）与 Ctrl+F（右移）语义。
    @kb.add('c-k', filter=~viewing_archive & no_modal & ~in_input_has_trailing)
    def _open_palette(event):
        fn = panel_actions.get('palette')
        if fn is not None:
            fn()

    @kb.add('f7', filter=~viewing_archive & not_modal_busy)
    def _open_models(event):
        fn = panel_actions.get('models')
        if fn is not None:
            fn()

    @kb.add('f6', filter=~viewing_archive & not_modal_busy)
    def _open_settings(event):
        fn = panel_actions.get('settings')
        if fn is not None:
            fn()

    @kb.add('c-f', filter=~viewing_archive & no_modal & ~in_input_has_trailing)
    def _open_search(event):
        fn = panel_actions.get('search')
        if fn is not None:
            fn()

    @kb.add('f8', filter=~viewing_archive & not_modal_busy)
    def _open_usage(event):
        fn = panel_actions.get('usage')
        if fn is not None:
            fn()

    @kb.add('f5', filter=~viewing_archive & no_modal)
    def _older(event):
        if hooks.load_older is None:
            return
        async def load():
            output_window.follow = False
            before = len(model.render_rows(None))
            top = output_window.vertical_scroll
            cid = view['id']
            try:
                await hooks.load_older()
                if view['id'] == cid:
                    output_window.vertical_scroll = top + max(0, len(model.render_rows(None)) - before)
            except Exception as exc:
                _flash(str(exc), 5)
        event.app.create_background_task(load())

    @kb.add("escape", "enter", filter=in_input)
    @kb.add("c-j", filter=in_input)
    def _newline(event):
        input_buffer.insert_text("\n")

    @kb.add("tab", filter=in_input)
    def _tab(event):
        buf = input_buffer
        if buf.complete_state and buf.complete_state.completions:
            _apply_active_completion(buf)
        elif buf.text.startswith("/") and " " not in buf.text and "\n" not in buf.text:
            buf.start_completion(select_first=False)
        else:
            buf.insert_text("    ")

    @kb.add("s-tab", filter=in_input)
    def _stab(event):
        if input_buffer.complete_state and input_buffer.complete_state.completions:
            _move_completion(-1)

    @kb.add("backspace", filter=in_input)
    def _backspace(event):
        buf = input_buffer
        if buf.selection_state:
            buf.cut_selection()
        else:
            buf.delete_before_cursor(count=event.arg)
        if (buf.text.startswith("/") and " " not in buf.text
                and "\n" not in buf.text and buf.cursor_position == len(buf.text)):
            buf.start_completion(select_first=False)

    @kb.add("escape", filter=in_input & has_menu, eager=True)
    def _esc_menu(event):
        input_buffer.cancel_completion()

    @kb.add("escape", filter=in_input & ~has_menu)
    def _esc_input(event):
        _to_output(event)   # 草稿保留

    @kb.add("c-p", filter=in_input)
    def _hist_prev(event):
        input_buffer.history_backward()

    @kb.add("c-v", filter=in_input)
    def _ctrl_v_paste(event):
        _paste_to_input()

    @kb.add("c-n", filter=in_input)
    def _hist_next(event):
        input_buffer.history_forward()

    @kb.add("c-c")
    def _interrupt(event):
        if _busy():
            try:
                hooks.request_stop()
            except Exception:
                pass
            _flash("已请求中断当前回答…")
            return
        if state["sel"] is not None:
            state["sel"] = None
            _invalidate()
            return
        if input_buffer.text:
            input_buffer.reset()
            return
        now = time.monotonic()
        if state["exit_armed"] and now - state["exit_armed"] < 2.0:
            event.app.exit()
            return
        state["exit_armed"] = now
        _invalidate()

        async def _disarm():
            await _asyncio.sleep(2.1)
            _invalidate()
        event.app.create_background_task(_disarm())

    @kb.add("c-d")
    def _eof(event):
        if not input_buffer.text:
            event.app.exit()
        elif event.app.layout.has_focus(input_window):
            input_buffer.delete()

    @kb.add("c-o", filter=~viewing_archive & no_modal)
    def _toggle_latest(event):
        targets = model.foldable_targets()
        if not targets:
            _flash("当前没有可折叠的代码块")
            return
        tgt = targets[-1]
        model.toggle(*tgt)
        _reveal(tgt)
        _invalidate()

    @kb.add("c-l")
    def _redraw(event):
        event.app.renderer.clear()

    @kb.add("f3", eager=True)
    def open_archive(event):
        if state["archive"]:
            close_archive()
            return
        message = model.message_of(state["sel"])
        if message is None:
            message = next((msg for msg in reversed(model.messages) if msg.output_path), None)
        if message is None or not message.output_path:
            _flash("此结果没有输出存档；已截掉且未保存的旧内容无法恢复")
            return
        archive_state.update(path=message.output_path, page=None, previous=[], loading=False)
        archive_state["generation"] += 1
        state["archive"] = True
        event.app.layout.focus(archive_area)
        load_archive(0, [])

    @kb.add("y", filter=viewing_archive, eager=True)
    def copy_archive_page(event):
        if archive_state["page"]:
            _copy(archive_state["page"]["text"], "本页输出")

    @kb.add("f5", filter=viewing_archive, eager=True)
    def previous_archive_page(event):
        previous = archive_state["previous"]
        if previous:
            load_archive(previous[-1], previous[:-1])

    @kb.add("f6", filter=viewing_archive, eager=True)
    def next_archive_page(event):
        page = archive_state["page"]
        if page and not page["eof"]:
            load_archive(page["next_offset"], archive_state["previous"] + [page["offset"]])

    @kb.add("escape", filter=viewing_archive, eager=True)
    @kb.add("c-c", filter=viewing_archive, eager=True)
    @kb.add("c-d", filter=viewing_archive, eager=True)
    def exit_archive(event):
        close_archive()

    @kb.add("f1")
    def _toggle_help(event):
        state["help"] = not state["help"]
        _invalidate()

    @kb.add("f2", filter=~viewing_archive)
    def _mouse_toggle(event):
        state["mouse"] = not state["mouse"]
        drag.update(anchor=None, end=None, active=False, moved=False, edge=0)
        _alt_scroll(not state["mouse"])
        if not state["mouse"]:
            state["sel"] = None
            event.app.layout.focus(output_window)
        _flash("已接管鼠标：点击展开、滚轮滚动、拖选自动复制（F2 切到终端原生选择）"
               if state["mouse"] else "终端原生选择：↑↓/PgUp/PgDn 翻页；支持备用滚动的终端也可用滚轮（F2 切回）")

    # 滚动
    def _page() -> int:
        info = output_window.render_info
        return max(1, (info.window_height if info else 10) - 2)

    @kb.add("pageup")
    def _pgup(event):
        if state["archive"]:
            archive_area.buffer.cursor_up(count=_page())
        else:
            output_window.scroll_by(-_page())
        _invalidate()

    @kb.add("pagedown")
    def _pgdn(event):
        if state["archive"]:
            archive_area.buffer.cursor_down(count=_page())
        else:
            output_window.scroll_by(_page())
        _invalidate()

    # 默认 TUI 模式保持 ↑↓ 回输入框；下面的原生模式绑定具有更高优先级。
    @kb.add("up", filter=in_out)
    def _up_to_input(event):
        _to_input(event)
        input_buffer.auto_up()

    @kb.add("down", filter=in_out)
    def _down_to_input(event):
        _to_input(event)
        input_buffer.auto_down()

    # Native mouse selection disables mouse reports. Terminals supporting
    # DECSET 1007 translate the wheel to arrows; route these to output scrolling,
    # even after typing a draft, rather than unexpectedly changing input history.
    native_mouse = Condition(lambda: not state["mouse"] and not state["archive"])

    @kb.add("up", filter=in_input & has_menu & ~native_mouse)
    def _menu_up(event):
        _move_completion(-1)

    @kb.add("down", filter=in_input & has_menu & ~native_mouse)
    def _menu_down(event):
        _move_completion(1)

    @kb.add("up", filter=native_mouse)
    def _native_up(event):
        output_window.scroll_by(-1)
        _invalidate()

    @kb.add("down", filter=native_mouse)
    def _native_down(event):
        output_window.scroll_by(1)
        _invalidate()

    @kb.add("home", filter=in_out)
    @kb.add("c-home")
    def _top(event):
        if state["archive"]:
            archive_area.buffer.cursor_position = 0
            return
        output_window.scroll_to(0)
        _invalidate()

    @kb.add("end", filter=in_out)
    @kb.add("c-end")
    def _bottom(event):
        if state["archive"]:
            archive_area.buffer.cursor_position = len(archive_area.buffer.text)
            return
        output_window.follow = True
        _invalidate()

    # 折叠块：Tab/Shift+Tab 选块，Enter/空格 展开收起
    @kb.add("tab", filter=in_out)
    def _next(event):
        targets = model.foldable_targets()
        if not targets:
            _flash("当前没有可折叠的代码块")
            return
        i = _sel_index()
        _select(len(targets) - 1 if i < 0 else (i + 1) % len(targets))
        _invalidate()

    @kb.add("s-tab", filter=in_out)
    def _prev(event):
        targets = model.foldable_targets()
        if not targets:
            return
        i = _sel_index()
        _select(len(targets) - 1 if i <= 0 else i - 1)
        _invalidate()

    @kb.add("enter", filter=in_out)
    def _enter_out(event):
        if state["sel"] is not None:
            model.toggle(*state["sel"])
            _reveal(state["sel"])
            _invalidate()
        else:
            _to_input(event)

    @kb.add("space", filter=in_out & has_sel)
    def _space_toggle(event):
        model.toggle(*state["sel"])
        _reveal(state["sel"])
        _invalidate()

    @kb.add("escape", filter=in_out)
    def _esc_out(event):
        state["sel"] = None
        _invalidate()

    @kb.add("y", filter=in_out & has_sel)
    def _copy_block(event):
        copied = model.copy_text_for(state["sel"])
        if copied is not None:
            _copy(copied, "代码")

    @kb.add("Y", filter=in_out & has_sel)
    def _copy_message(event):
        msg = model.message_of(state["sel"])
        if msg is None:
            return
        parts: List[str] = []
        for blk in msg.blocks:
            if blk.collapsible:
                parts.append(block_text(blk))
            else:
                parts.extend(_strip_ansi(ln).strip() for ln in blk.lines)
        _copy("\n".join(parts).strip(), "整条消息")

    @kb.add("a", filter=in_out & has_sel)
    def _expand_all(event):
        model.set_all_expanded(True)
        _reveal(state["sel"])
        _invalidate()

    @kb.add("z", filter=in_out & has_sel)
    def _collapse_all(event):
        model.set_all_expanded(False)
        _reveal(state["sel"])
        _invalidate()

    # 浏览态直接打字 → 进入输入框并把这个字写进去
    from prompt_toolkit.keys import Keys

    @kb.add(Keys.Any, filter=in_out)
    def _type_to_input(event):
        data = event.data
        if not data or not data.isprintable():
            return
        _to_input(event)
        input_buffer.insert_text(data)

    # -- 布局 / App ---------------------------------------------------------
    completion_menu = CompletionsMenu(max_height=10, scroll_offset=1)
    completion_menu.content.content = _SlashCompletionsMenuControl()
    body = FloatContainer(
        HSplit([
            status_window,
            ConditionalContainer(output_window, filter=~viewing_archive),
            archive_window,
            help_window,
            rule_window,
            queue_window,
            input_window,
            hint_window,
        ]),
        floats=[Float(xcursor=True, ycursor=True, content=completion_menu)],
    )
    style = Style.from_dict(_TUI_STYLE_DICT)

    try:
        app = Application(
            layout=Layout(body, focused_element=input_window),   # 一进来就聚焦输入框
            key_bindings=kb, style=style, full_screen=True,
            cursor=CursorShape.BLINKING_BEAM,
            mouse_support=Condition(lambda: state["mouse"]),
            min_redraw_interval=1 / 30,
        )
    except Exception as exc:
        raise TuiUnavailable(str(exc)) from exc
    app_ref.append(app)

    from .tui_conversations import ConversationPanel
    from .tui_panels import (
        CommandPalettePanel,
        GlobalSearchPanel,
        ModelPickerPanel,
        PanelHost,
        QuickSettingsPanel,
        UsageDashboardPanel,
    )

    host = PanelHost(lambda: app, lambda: body, lambda: app.layout.focus(input_window), _flash)
    panel = ConversationPanel(
        lambda: app,
        lambda: body,
        hooks,
        lambda: app.layout.focus(input_window),
        on_before_open=lambda: host.close_all(restore_focus=False),
    )
    host.register_external(lambda: panel.active, lambda: panel.close(restore_focus=False))

    creating_conv = [False]

    def _create_conversation() -> None:
        if creating_conv[0] or hooks.manage_conversation is None:
            return
        creating_conv[0] = True

        async def _go():
            try:
                await hooks.manage_conversation('create', None)
            except Exception as exc:
                _flash(str(exc), 4)
            finally:
                creating_conv[0] = False
                _invalidate()

        app.create_background_task(_go())

    def _toggle_mouse_from_panel() -> None:
        state["mouse"] = not state["mouse"]
        drag.update(anchor=None, end=None, active=False, moved=False, edge=0)
        _alt_scroll(not state["mouse"])
        _invalidate()

    def _run_slash_from_palette(cmd: str) -> None:
        input_buffer.set_document(Document(cmd, len(cmd)))
        app.layout.focus(input_window)
        _submit(type('_Ev', (), {'app': app})())

    model_panel = ModelPickerPanel(host, hooks)
    search_panel = GlobalSearchPanel(host, hooks)
    usage_panel = UsageDashboardPanel(host, hooks, _copy)
    settings_panel = QuickSettingsPanel(
        host,
        hooks,
        {
            'get_mouse': lambda: state["mouse"],
            'toggle_mouse': _toggle_mouse_from_panel,
            'open_models': (lambda: host.open_panel(model_panel, 'chat')) if hooks.list_models is not None else None,
            'open_usage': (lambda: host.open_panel(usage_panel)) if hooks.read_usage is not None else None,
        },
    )

    def _palette_actions() -> list[dict]:
        items: list[dict] = []
        if hooks.manage_conversation is not None:
            items.append({'title': '对话记录与管理', 'desc': '切换、搜索、归档或删除对话', 'shortcut': 'F4', 'action': screen.on_conversations})
            items.append({'title': '新建对话', 'desc': '开启一段新的空对话', 'shortcut': '/new', 'action': _create_conversation})
        if hooks.list_models is not None:
            items.append({'title': '切换对话模型', 'desc': '图形化筛选并切换提供商与模型', 'shortcut': 'F7', 'action': lambda: host.open_panel(model_panel, 'chat')})
            items.append({'title': '切换媒体模型', 'desc': '选择生图 / 多模态媒体模型', 'shortcut': 'F7', 'action': lambda: host.open_panel(model_panel, 'media')})
        items.append({'title': '快捷设置与开关', 'desc': 'Agent / 思考强度 / 流式 / 深度实时开关', 'shortcut': 'F6', 'action': lambda: host.open_panel(settings_panel)})
        if hooks.search_history is not None:
            items.append({'title': '全局搜索历史消息', 'desc': '跨所有对话全文检索并跳转', 'shortcut': 'Ctrl+F', 'action': lambda: host.open_panel(search_panel)})
        if hooks.read_usage is not None:
            items.append({'title': '用量与费用统计', 'desc': 'Token 消耗、缓存命中率与柱状图', 'shortcut': 'F8', 'action': lambda: host.open_panel(usage_panel)})
        items.append({'title': '展开所有折叠块', 'desc': '展开当前对话全部工具与代码输出', 'shortcut': 'a', 'action': lambda: (model.set_all_expanded(True), _invalidate())})
        items.append({'title': '收起所有折叠块', 'desc': '收起当前对话全部工具与代码输出', 'shortcut': 'z', 'action': lambda: (model.set_all_expanded(False), _invalidate())})
        items.append({'title': '切换鼠标模式', 'desc': 'TUI 鼠标接管 / 终端原生选择', 'shortcut': 'F2', 'action': _toggle_mouse_from_panel})
        items.append({'title': '显示 / 隐藏操作帮助', 'desc': '查看全部快捷键说明', 'shortcut': 'F1', 'action': lambda: (state.__setitem__('help', not state['help']), _invalidate())})
        try:
            for name in hooks.command_names() or ():
                cmd = '/' + str(name).lstrip('/')
                items.append({'title': cmd, 'desc': str(hooks.describe_command(str(name)) or ''), 'shortcut': '', 'command': cmd})
        except Exception:
            pass
        return items

    palette_panel = CommandPalettePanel(host, _palette_actions, _run_slash_from_palette)

    screen.on_conversations = lambda: panel.close() if panel.active else panel.open()
    panel_state.update({
        'any_active': lambda: host.any_active,
        'busy': lambda: bool(
            panel.busy or (host._active is not None and getattr(host._active, 'busy', False))
        ),
    })
    panel_actions.update({
        'conversations': screen.on_conversations,
        'palette': lambda: host.open_panel(palette_panel),
        'models': lambda: host.open_panel(model_panel, 'chat'),
        'settings': lambda: host.open_panel(settings_panel),
        'search': lambda: host.open_panel(search_panel),
        'usage': lambda: host.open_panel(usage_panel),
    })

    def _on_change() -> None:
        _sync_view()
        for edit in hooks.take_queue_edits():
            _recover_queue_edit(edit['conversation_id'], edit['text'], edit['id'])
        app.invalidate()

    async def _ticker():
        # 拖到边缘时 30Hz 滚动；转圈仍为 10Hz，空闲不重绘。
        last_frame = None
        while True:
            await _asyncio.sleep(1 / 30)
            if drag["active"] and drag["edge"]:
                output_window.scroll_by(drag["edge"])
                top, height = _visible_top_height()
                last = max(0, len(_rows()["rows"]) - 1)
                row = max(0, top) if drag["edge"] < 0 else min(last, top + height - 1)
                drag["end"] = (row, 0 if drag["edge"] < 0 else 10 ** 6)
                app.invalidate()
            frame = int(time.monotonic() * 10)
            if (_busy() or state["flash"] or state["exit_armed"] or screen.flash_until > time.monotonic()) and frame != last_frame:
                last_frame = frame
                if _busy():
                    state["spin"] = (state["spin"] + 1) % len(_SPINNER)
                if state["flash"] and time.monotonic() >= state["flash_until"]:
                    state["flash"] = ""
                if state["exit_armed"] and time.monotonic() - state["exit_armed"] >= 2.0:
                    state["exit_armed"] = 0.0
                app.invalidate()

    def _alt_scroll(on: bool) -> None:
        try:
            app.output.write_raw("\x1b[?1007h" if on else "\x1b[?1007l")
            app.output.flush()
        except Exception:
            pass

    def _pre_run():
        output_window.follow = True
        # 默认由 TUI 接管鼠标；F2 原生模式才打开备用滚动，并专门路由 ↑↓。
        _alt_scroll(False)
        app.layout.focus(input_window)
        app.create_background_task(_ticker())

    screen.on_change = _on_change
    try:
        hooks.banner()
    except Exception:
        pass
    try:
        await app.run_async(pre_run=_pre_run)
    finally:
        _alt_scroll(False)
        screen.on_change = lambda: None
        screen.on_conversations = lambda: None
