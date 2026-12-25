"""Two-stage context auto-compaction (micro-compact + full compression trigger).

Stage 1 (Micro-compact):
  Zero-LLM-call pruning of oversized stale tool outputs in earlier turns while
  preserving recent turns, user messages, archive references, and saved full
  output file paths.

Stage 2 (Auto-compress policy):
  Evaluates token utilization against the model's context window and signals
  when full summary compaction should trigger automatically before hitting hard
  overflow errors.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from xgent_app.context_limits import DEFAULT_OUTPUT_RESERVE, estimate_input_tokens

DEFAULT_MICRO_COMPACT_RATIO = 0.72
DEFAULT_FULL_COMPRESS_RATIO = 0.85
DEFAULT_KEEP_RECENT_MESSAGES = 6
DEFAULT_STALE_TOOL_MAX_CHARS = 1200

_TOOL_RESULT_MARKERS = (
    "[run结果]",
    "[read结果]",
    "[grep结果]",
    "[intel结果]",
    "[search结果]",
    "[fetch结果]",
    "[mcp结果]",
    "[文件内容开始]",
    "[browse结果]",
    "完整原始输出",
)
_ARCHIVE_PATH_RE = re.compile(r"(?:完整(?:原始)?输出[^:\n：]*[:：]\s*|路径[:：]\s*)(\S+)")


@dataclass
class CompactionPlan:
    action: str  # 'none' | 'micro_compact' | 'auto_compress'
    estimated_tokens: int
    budget_tokens: int
    utilization: float


def _is_stale_tool_message(msg: Mapping[str, Any]) -> bool:
    if msg.get("_compressed_memory") or msg.get("_conversation_archive"):
        return False
    role = str(msg.get("role") or "")
    if role not in {"user", "tool"}:
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return any(marker in content for marker in _TOOL_RESULT_MARKERS)
    if isinstance(content, list):
        # Never drop pure image/binary attachment messages; only prune huge text blocks
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                text = str(part.get("text") or "")
                if any(marker in text for marker in _TOOL_RESULT_MARKERS):
                    return True
    return False


def _shrink_tool_text(text: str, max_chars: int) -> Tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    head_len = max(200, int(max_chars * 0.65))
    tail_len = max(120, max_chars - head_len - 120)
    paths = _ARCHIVE_PATH_RE.findall(text)
    path_hint = f"\n[保留原始路径引用: {', '.join(dict.fromkeys(paths[:3]))}]" if paths else ""
    omitted = len(text) - head_len - tail_len
    compacted = (
        f"{text[:head_len].rstrip()}\n"
        f"\n... [Micro-compact 已折叠早期工具输出 {omitted} 字符；如需全文请用 read_file 查阅原路径] ...{path_hint}\n"
        f"\n{text[-tail_len:].lstrip()}"
    )
    return compacted, True


def micro_compact_history(
    history: Sequence[Mapping[str, Any]],
    *,
    keep_recent: int = DEFAULT_KEEP_RECENT_MESSAGES,
    max_tool_chars: int = DEFAULT_STALE_TOOL_MAX_CHARS,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Shrink oversized stale tool outputs without mutating the input list.

    Returns ``(new_history, stats)`` where ``stats`` reports ``messages_compacted``
    and ``chars_saved``.
    """
    items = list(history)
    cutoff = max(0, len(items) - max(0, int(keep_recent)))
    new_history: List[Dict[str, Any]] = []
    messages_compacted = 0
    chars_saved = 0

    for idx, raw_msg in enumerate(items):
        msg = copy.deepcopy(dict(raw_msg))
        if idx < cutoff and _is_stale_tool_message(msg):
            content = msg.get("content")
            if isinstance(content, str):
                shrunk, changed = _shrink_tool_text(content, max_tool_chars)
                if changed:
                    chars_saved += len(content) - len(shrunk)
                    messages_compacted += 1
                    msg["content"] = shrunk
            elif isinstance(content, list):
                changed_any = False
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        orig = str(part.get("text") or "")
                        if any(m in orig for m in _TOOL_RESULT_MARKERS):
                            shrunk, changed = _shrink_tool_text(orig, max_tool_chars)
                            if changed:
                                chars_saved += len(orig) - len(shrunk)
                                part["text"] = shrunk
                                changed_any = True
                if changed_any:
                    messages_compacted += 1
        new_history.append(msg)

    return new_history, {
        "messages_compacted": messages_compacted,
        "chars_saved": chars_saved,
    }


def evaluate_compaction_need(
    history: Sequence[Mapping[str, Any]],
    system_prompt: str,
    limits: Mapping[str, Any],
    *,
    micro_ratio: float = DEFAULT_MICRO_COMPACT_RATIO,
    full_ratio: float = DEFAULT_FULL_COMPRESS_RATIO,
) -> CompactionPlan:
    """Decide whether a conversation needs micro-compaction or full compression."""
    lim = dict(limits or {})
    output_reserve = int(
        lim.get("output_reserve_tokens")
        or min(DEFAULT_OUTPUT_RESERVE, lim.get("max_output_tokens") or DEFAULT_OUTPUT_RESERVE)
    )
    budgets: List[int] = []
    if isinstance(lim.get("max_input_tokens"), int) and lim["max_input_tokens"] > 0:
        budgets.append(int(lim["max_input_tokens"]))
    if isinstance(lim.get("context_window"), int) and lim["context_window"] > output_reserve:
        budgets.append(int(lim["context_window"]) - output_reserve)
    if not budgets:
        return CompactionPlan("none", 0, 0, 0.0)

    budget = min(budgets)
    est = estimate_input_tokens(list(history), system_prompt or "", lim)
    ratio = est / budget if budget > 0 else 0.0
    if ratio >= full_ratio:
        return CompactionPlan("auto_compress", est, budget, round(ratio, 4))
    if ratio >= micro_ratio:
        return CompactionPlan("micro_compact", est, budget, round(ratio, 4))
    return CompactionPlan("none", est, budget, round(ratio, 4))


__all__ = [
    "CompactionPlan",
    "DEFAULT_FULL_COMPRESS_RATIO",
    "DEFAULT_KEEP_RECENT_MESSAGES",
    "DEFAULT_MICRO_COMPACT_RATIO",
    "DEFAULT_STALE_TOOL_MAX_CHARS",
    "evaluate_compaction_need",
    "micro_compact_history",
]
