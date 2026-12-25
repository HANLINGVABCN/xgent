"""Deferred MCP tool discovery to prevent schema bloat across large MCP catalogs.

When the total number of registered MCP tools exceeds ``DEFAULT_DEFERRED_THRESHOLD``
(default 24), ``should_defer_mcp_tools`` triggers compact discovery mode:
instead of injecting 50-200 raw JSON schemas into every model request, XGent
exposes ``mcp_search_tools`` + ``mcp_call_tool`` (or dynamically activates
discovered tools into the current session).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

DEFAULT_MCP_DEFERRED_THRESHOLD = 24
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def should_defer_mcp_tools(
    mcp_tools: Mapping[str, Any],
    *,
    threshold: int = DEFAULT_MCP_DEFERRED_THRESHOLD,
) -> bool:
    """Return True when MCP tool count exceeds the inline-schema threshold."""
    if threshold <= 0:
        return False
    return len(mcp_tools or {}) > int(threshold)


def search_mcp_catalog(
    mcp_tools: Mapping[str, Mapping[str, Any]],
    query: str = "",
    *,
    server: Optional[str] = None,
    limit: int = 12,
) -> List[Dict[str, Any]]:
    """Search available MCP tools by server, tool name, or description."""
    q = str(query or "").strip().casefold()
    q_tokens = {t.casefold() for t in _TOKEN_RE.findall(q)} if q else set()
    server_norm = str(server or "").strip().casefold()
    top_k = max(1, min(30, int(limit)))

    scored: List[Tuple[float, str, Dict[str, Any]]] = []
    for wire_name, spec in (mcp_tools or {}).items():
        srv = str(spec.get("server") or "")
        tool = str(spec.get("tool") or "")
        desc = str(spec.get("description") or "")
        if server_norm and srv.casefold() != server_norm:
            continue
        haystack = f"{wire_name} {srv} {tool} {desc}".casefold()
        score = 0.0
        if not q:
            score = 1.0
        else:
            if q in tool.casefold():
                score += 4.0
            if q in srv.casefold():
                score += 2.5
            if q in desc.casefold():
                score += 2.0
            if q_tokens:
                h_tokens = {t.casefold() for t in _TOKEN_RE.findall(haystack)}
                score += (len(q_tokens & h_tokens) / len(q_tokens)) * 2.0
            if score <= 0.0:
                continue
        scored.append(
            (
                score,
                wire_name,
                {
                    "wire_name": wire_name,
                    "server": srv,
                    "tool": tool,
                    "description": desc[:240],
                    "parameters": spec.get("parameters") or {},
                },
            )
        )

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [entry for _, _, entry in scored[:top_k]]


def summarize_deferred_servers(mcp_tools: Mapping[str, Mapping[str, Any]]) -> str:
    """Build a compact server-level summary for the system prompt when tools are deferred."""
    counts: Dict[str, int] = {}
    for spec in (mcp_tools or {}).values():
        srv = str(spec.get("server") or "unknown")
        counts[srv] = counts.get(srv, 0) + 1
    if not counts:
        return ""
    parts = [f"{srv}({cnt}个工具)" for srv, cnt in sorted(counts.items())]
    return (
        f"当前已接入 {len(mcp_tools)} 个 MCP 工具（分布：{', '.join(parts)}），"
        "已自动启用按需延迟加载以节省上下文 Token；"
        "请先调用 mcp_search_tools 检索目标工具与参数结构，再调用 mcp_call_tool 执行。"
    )


__all__ = [
    "DEFAULT_MCP_DEFERRED_THRESHOLD",
    "search_mcp_catalog",
    "should_defer_mcp_tools",
    "summarize_deferred_servers",
]
